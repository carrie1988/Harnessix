"""对话记录用人话描述工具调用、结果和审批，不暴露内部标识或写给模型的提示。"""

from __future__ import annotations

from uuid import uuid4

import pytest

from harnessix.agent.tool_result_protection import OVERSIZED_RESULT_FEEDBACK
from harnessix.domain.errors import KernelError
from harnessix.product_ui.tool_summary import (
    _ERRORS,
    approval_text,
    call_result_text,
    tool_call_text,
    tool_result_text,
)
from harnessix.protocol.contracts import (
    PublicApprovalDecision,
    PublicApprovalRequestContent,
    PublicFailure,
    PublicToolCallContent,
    PublicToolResultContent,
)
from harnessix.skills.agent_tools import _FAILURE_MESSAGES
from harnessix.skills.agent_tools import _GENERIC_FAILURE_MESSAGE as _SKILL_GENERIC_MESSAGE
from harnessix.skills.runtime import MAX_RESOURCES, MAX_SKILL_RESOURCE_BYTES
from harnessix.thread.tool_rejections import rejection_result
from harnessix.trusted_actions.agent_gateway_output import (
    _FAILURE_MESSAGES as _GATEWAY_FAILURE_MESSAGES,
)
from harnessix.trusted_actions.public_errors import sanitize_plan_exception
from harnessix.trusted_actions.public_outcomes import _MCP_EXECUTE


def _call(tool: str, **arguments: object) -> PublicToolCallContent:
    return PublicToolCallContent(
        call_id=uuid4(),
        tool=tool,
        tool_version="harnessix.native-command/v2:7861fe42004dff141e9f9ec1",
        effect_class="non_idempotent_write",
        arguments=arguments,  # type: ignore[arg-type]
        requires_approval=True,
    )


@pytest.mark.parametrize(
    ("call", "text"),
    [
        (
            _call("exec_command.shell", cmd="python3 -m unittest\necho done"),
            "运行（沙箱内）：python3 -m unittest…",
        ),
        (
            _call("host_command.host-shell", cmd="git commit -m fix"),
            "运行（沙箱外）：git commit -m fix",
        ),
        (
            _call("apply_patch_batch", files=[{"path": "a.py"}, {"path": "b/c.py"}]),
            "修改文件：a.py, b/c.py",
        ),
        (
            _call("apply_patch_batch", files=[{"path": f"svc{i}/h.py"} for i in range(1, 9)]),
            "修改 8 个文件：svc1/h.py 等",
        ),
        (_call("read_file", path="src/app.py"), "读取 src/app.py"),
        (_call("grep", query="def main"), "搜索 “def main”"),
        (_call("git_review"), "查看 Git 状态和差异"),
        (_call("mcp.github.create_issue", title="x"), "调用 mcp.github.create_issue"),
    ],
)
def test_calls_read_as_what_the_agent_does(call: PublicToolCallContent, text: str) -> None:
    assert tool_call_text(call) == text
    assert "7861fe42" not in text


def test_plan_updates_are_left_to_the_plan_lines() -> None:
    assert tool_call_text(_call("update_plan", steps=[])) is None


@pytest.mark.parametrize(
    ("code", "hint", "shown"),
    [
        (
            "process_nonzero_exit",
            "The command ran and exited with a non-zero status; this is not a launch failure.",
            "失败：命令以非零状态退出",
        ),
        (
            "process_timeout",
            "The command reached the time limit and was terminated, so it did not finish.",
            "失败：命令超时",
        ),
        (
            "tool_invalid_arguments",
            "A plan needs 1 to 8 steps; this one has 9.",
            "失败：参数无效，Agent 会调整后重试",
        ),
        # 升级或工作区变化让批准失效：用户看到完整原因，不只看到模型侧的“工作区发生了变化”。
        (
            "execution_plan_stale",
            "批准后、执行前工作区发生了变化，本次操作没有执行，没有产生任何改动；"
            "请按当前内容重新发起这次操作（需要再次审批）",
            "失败：批准已过期，没有执行：批准后工作区文件、Harnessix 版本"
            "或沙箱与容器环境发生了变化，"
            "Agent 会重新发起，需要你再批准一次",
        ),
        # 目录拒绝的持久结果不变；给模型的英文反馈只在模型线协议视图里。
        (
            "unknown_tool",
            rejection_result(uuid4()).error.message,
            "失败：工具未注册（unknown_tool）",
        ),
    ],
)
def test_results_hide_model_facing_hints(code: str, hint: str, shown: str) -> None:
    failed = PublicToolResultContent(
        call_id=uuid4(),
        outcome="failed",
        error=PublicFailure(code=code, message=hint, retryable=False, category="tool"),
    )
    assert tool_result_text(failed) == shown


@pytest.mark.parametrize(
    ("code", "shown"),
    [
        ("skill_not_found", "失败：没有这个名称的 Skill"),
        (
            "skill_name_conflict",
            "失败：有多个同名的 Skill，Agent 需要用“user/名称”或“workspace/名称”指明",
        ),
        (
            "skill_content_changed",
            "失败：Skill 文件在本次启动后被修改，重新启动 Harnessix 后才能读取新内容",
        ),
        ("skill_resource_not_found", "失败：这个 Skill 里没有该资源文件，或该文件不提供给 Agent"),
        ("skill_resource_path_denied", "失败：这个路径不能作为 Skill 的资源文件读取"),
        ("skill_resource_limit", "失败：资源文件超过 64 KiB，或这个 Skill 的资源文件超过 64 个"),
        ("skill_resource_invalid_utf8", "失败：资源文件不是 UTF-8 文本"),
    ],
)
def test_skill_read_failures_say_why_instead_of_pointing_to_the_audit_log(
    code: str, shown: str
) -> None:
    """读取Skill失败时，用户看到的是按错误码写的中文原因，不是内部用语，也不是写给模型的英文。

    0.10.0b64及以前显示“失败：Trusted Action未成功；详细事实请查询审计记录（skill_not_found）”。
    """
    for message in ("Trusted Action未成功；详细事实请查询审计记录", _FAILURE_MESSAGES[code]):
        failed = PublicToolResultContent(
            call_id=uuid4(),
            outcome="failed",
            error=PublicFailure(code=code, message=message, retryable=False, category="tool"),
        )
        assert tool_result_text(failed) == shown


def test_every_skill_failure_explained_to_the_model_is_also_explained_to_the_user() -> None:
    """写给模型的固定说明与界面上的中文原因覆盖同一组Skill错误码，说明是英文。"""
    for_model = {code for code in _FAILURE_MESSAGES if code.startswith("skill_")}
    for_user = {code for code in _ERRORS if code.startswith("skill_")}
    assert for_model == for_user and len(for_model) == 7
    assert all(_FAILURE_MESSAGES[code].isascii() for code in for_model)


@pytest.mark.parametrize("code", ["skill_source_unavailable", "skill_content_limit"])
def test_other_skill_failures_read_as_a_chinese_reason_not_the_english_model_text(
    code: str,
) -> None:
    """没有专门原因的Skill失败，模型看到英文通用说明（ADR 0210第2版），用户看到中文原因与错误码。"""
    failed = PublicToolResultContent(
        call_id=uuid4(),
        outcome="failed",
        error=PublicFailure(
            code=code, message=_SKILL_GENERIC_MESSAGE, retryable=False, category="tool"
        ),
    )
    assert tool_result_text(failed) == f"失败：读取 Skill 没有成功（{code}）"


def test_an_oversized_read_result_says_it_was_not_given_to_the_agent() -> None:
    """只读结果超过单次上限时只这次调用失败（ADR 0213），界面说明结果没有交给Agent。"""
    failed = PublicToolResultContent(
        call_id=uuid4(),
        outcome="failed",
        error=PublicFailure(
            code="tool_output_too_large",
            message=OVERSIZED_RESULT_FEEDBACK.format(limit=65536),
            retryable=False,
            category="tool",
        ),
    )
    assert tool_result_text(failed) == "失败：结果超过单次结果的上限，没有交给 Agent"


def test_skill_resource_limits_shown_to_the_user_match_the_runtime() -> None:
    assert (MAX_SKILL_RESOURCE_BYTES, MAX_RESOURCES) == (64 * 1024, 64)


def test_successful_command_shows_its_exit_code() -> None:
    passed = PublicToolResultContent(
        call_id=uuid4(), outcome="succeeded", output={"returncode": 0, "state": "exited"}
    )
    assert tool_result_text(passed) == "完成（退出码 0）"


@pytest.mark.parametrize("code", [1, 2, 42])
def test_a_failed_command_shows_its_exit_code(code: int) -> None:
    """Beta Issue #13：退出1（测试失败、发现差异）与退出2（输入无效）此前都只显示同一句。"""
    failed = PublicToolResultContent(
        call_id=uuid4(),
        outcome="failed",
        output={"returncode": code, "state": "exited"},
        error=PublicFailure(
            code="process_nonzero_exit", message="非零退出", retryable=False, category="tool"
        ),
    )
    assert tool_result_text(failed) == f"失败（退出码 {code}）"


def test_a_command_the_user_cancelled_reads_as_cancelled_not_as_a_failure() -> None:
    cancelled = PublicToolResultContent(
        call_id=uuid4(),
        outcome="failed",
        error=PublicFailure(
            code="process_cancelled",
            message="Trusted Action未成功；详细事实请查询审计记录",
            retryable=False,
            category="tool",
        ),
    )
    assert tool_result_text(cancelled) == "已取消"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        # MCP调用超时或断开：结果未知，说明要用户做什么，不让用户去查审计记录。
        ("uncertain_external_effect", "可能已经在 Server 那边执行；Harnessix 不会自动重做"),
        ("action_manual_intervention", "请自己核对它的效果"),
        # 用户取消、执行超时时分别说明，不笼统地说“结果无法确认”。
        ("cancelled_write_effect_unknown", "执行途中被取消，这次操作可能已经执行了一部分"),
        ("write_effect_timeout_unknown", "执行超时，这次操作可能已经执行"),
        # 没有专门说明的结果未知：统一说明，不显示错误码。
        ("write_output_limit_unknown", "结果无法确认，这次操作可能已经执行"),
        ("host_interrupted", "结果无法确认，这次操作可能已经执行"),
        # Server的工具定义中途变了：说明这个Server本次会话停用、怎样恢复。
        ("mcp_tool_schema_changed", "这个 Server 本次会话不再使用，重新打开 Harnessix 即可再用"),
        ("mcp_connection_unavailable", "这个 MCP Server 本次会话已停用"),
    ],
)
def test_unsettled_or_stopped_mcp_calls_explain_what_happened(code: str, expected: str) -> None:
    result = PublicToolResultContent(
        call_id=uuid4(),
        outcome="unknown",
        error=PublicFailure(
            code=code,
            message="Trusted Action未成功；详细事实请查询审计记录",
            retryable=False,
            category="tool",
        ),
    )

    text = tool_result_text(result)

    assert text.startswith("失败：") and expected in text
    assert "审计记录" not in text and "Trusted Action" not in text and code not in text


@pytest.mark.parametrize("code", sorted(_MCP_EXECUTE))
def test_every_public_mcp_failure_is_explained(code: str) -> None:
    # MCP失败的公开消息都是同一句通用说明，每个公开码都必须有自己的中文原因。
    result = PublicToolResultContent(
        call_id=uuid4(),
        outcome="failed",
        error=PublicFailure(
            code=code,
            message="Trusted Action未成功；详细事实请查询审计记录",
            retryable=False,
            category="tool",
        ),
    )

    text = tool_result_text(result)

    assert text.startswith("失败：") and "MCP" in text
    assert "审计记录" not in text and code not in text


def _mcp_error(output: object) -> PublicToolResultContent:
    return PublicToolResultContent(
        call_id=uuid4(),
        outcome="failed",
        output=output,  # type: ignore[arg-type]
        error=PublicFailure(
            code="mcp_tool_error",
            message=_GATEWAY_FAILURE_MESSAGES["mcp_tool_error"],
            retryable=False,
            category="tool",
        ),
    )


def _mcp_text(*texts: str) -> dict[str, object]:
    return {
        "spec_version": "harnessix.mcp-tool-call-output/v1",
        "content": [{"type": "text", "text": text} for text in texts],
        "structured_content": None,
        "is_error": True,
    }


@pytest.mark.parametrize(
    ("output", "shown"),
    [
        # Server报错时把它的错误文字附在后面，用户不用猜为什么失败。
        (_mcp_text("branch main is protected"), "：branch main is protected"),
        # 多行文字折叠成一行；跳过只有空白的内容块。
        (_mcp_text("  ", "Validation failed:\n  title is required"), "：Validation failed: title"),
        # 终端转义等控制字符不原样显示。
        (_mcp_text("\x1b[2Jdenied\x07"), "：[2Jdenied"),
    ],
)
def test_mcp_server_errors_show_the_servers_own_words(output, shown) -> None:
    text = tool_result_text(_mcp_error(output))

    assert text.startswith("失败：MCP 工具返回了错误" + shown)
    assert "\x1b" not in text and "\n" not in text and "\x07" not in text


@pytest.mark.parametrize(
    "output",
    [
        None,
        {"content": [{"type": "image", "data": "AAAA", "mime_type": "image/png"}]},
        {"content": [{"type": "text", "text": 42}]},
        {"content": "not a list"},
    ],
)
def test_mcp_server_errors_without_text_keep_the_plain_reason(output) -> None:
    assert tool_result_text(_mcp_error(output)) == "失败：MCP 工具返回了错误"


def test_long_mcp_server_errors_are_shortened() -> None:
    text = tool_result_text(_mcp_error(_mcp_text("x" * 500)))

    assert text.endswith("…") and len(text) < 200


def _approval(actor: str | None, outcome: str = "approved", reason: str | None = None):
    decision = (
        None
        if actor is None
        else PublicApprovalDecision(outcome=outcome, actor=actor, reason=reason)  # type: ignore[arg-type]
    )
    return PublicApprovalRequestContent(
        approval_type="process",
        approval_id=uuid4(),
        call_id=uuid4(),
        request_fingerprint="b" * 64,
        policy_version="trusted-coding-action/v2",
        decision=decision,
    )


def test_sandbox_auto_approvals_are_hidden_and_user_decisions_are_explained() -> None:
    assert approval_text(_approval("harnessix:sandbox-policy")) is None
    assert approval_text(_approval(None)) == "等待你审批（Ctrl+A）"
    assert approval_text(_approval("harnessix-code-local-user")) == "已批准"
    rejected = _approval("harnessix-code-local-user", "rejected", "不要借用别人的身份")
    assert approval_text(rejected) == "已拒绝：不要借用别人的身份"


@pytest.mark.parametrize(
    ("code", "shown"),
    [
        (
            "workspace_wrong_file_type",
            "失败：路径中已有的父级不是目录，无法在其下创建文件（workspace_wrong_file_type）",
        ),
        ("workspace_parent_missing", "失败：缺失资源的父目录不存在（workspace_parent_missing）"),
    ],
)
def test_parent_path_rejections_show_the_reason_and_not_the_next_step_for_the_model(
    code: str, shown: str
) -> None:
    """父路径拒绝的固定说明（ADR 0137）首句是原因，其后写给模型的下一步不进入对话记录。"""
    message = sanitize_plan_exception(KernelError(code, "内部说明"), stage="resolve").message
    failed = PublicToolResultContent(
        call_id=uuid4(),
        outcome="failed",
        error=PublicFailure(code=code, message=message, retryable=False, category="tool"),
    )
    assert tool_result_text(failed) == shown


def _failed(code: str, message: str) -> PublicToolResultContent:
    return PublicToolResultContent(
        call_id=uuid4(),
        outcome="failed",
        error=PublicFailure(code=code, message=message, retryable=False, category="tool"),
    )


@pytest.mark.parametrize(
    ("code", "model_message", "shown"),
    [
        (
            "tool_not_found",
            "Path not found. Paths are relative to the workspace root; confirm the path with "
            "glob or list_files before retrying",
            "失败：路径不存在：先用glob或list_files确认相对工作区根的路径（tool_not_found）",
        ),
        (
            "patch_ambiguous_context",
            "files[1].edits[1]: old_text matches more than one place (lines 1, 3); add the line "
            "before or after the place you mean",
            "失败：编辑锚点不唯一，请提供更完整上下文（patch_ambiguous_context）",
        ),
        (
            "workspace_wrong_file_type",
            "A path in files passes through an existing entry that is not a directory",
            "失败：路径中已有的父级不是目录，无法在其下创建文件（workspace_wrong_file_type）",
        ),
        (
            "workspace_parent_missing",
            "A parent directory of a path in files does not exist, and on this platform "
            "apply_patch_batch does not create directories",
            "失败：缺失资源的父目录不存在（workspace_parent_missing）",
        ),
        (
            "workspace_patch_precondition_failed",
            "files[0]: expected_sha256 does not match the current file",
            "失败：expected_sha256不匹配；请重新调用目标文件的read_file，"
            "仅使用digest_status=complete时的content_sha256，禁止猜测摘要"
            "（workspace_patch_precondition_failed）",
        ),
        # ADR 0129第2版在已定位的拒绝后追加整批未应用的说明：只写给模型，界面文案不变。
        (
            "patch_context_not_found",
            "files[1].edits[0]: old_text was not found in the file, and neither was its first "
            "non-blank line; read_file the part you want to change and copy old_text from the "
            "current text. Nothing was written: the batch is atomic, so the other file entry was "
            "not applied either.",
            "失败：精确编辑锚点不存在（patch_context_not_found）",
        ),
        (
            "workspace_path_denied",
            "A path in files is not a workspace path. Nothing was written.",
            "失败：Workspace路径不允许访问（workspace_path_denied）",
        ),
    ],
)
def test_english_model_diagnostics_keep_the_reason_users_saw_before(
    code: str, model_message: str, shown: str
) -> None:
    """读取、搜索与修改文件的失败说明改为写给模型的英文后，对话记录里的原因不变（ADR 0129）。"""
    assert tool_result_text(_failed(code, model_message)) == shown


def test_failures_that_are_still_chinese_or_unknown_are_shown_as_before() -> None:
    # 同一错误码的其他来源仍是中文说明时照原样截取首句，不套用上表。
    legacy = _failed("patch_limit_exceeded", "Patch 完整前镜像超限")
    assert tool_result_text(legacy) == "失败：Patch 完整前镜像超限（patch_limit_exceeded）"
    other = _failed("file_missing", "目标文件不存在。请先创建")
    assert tool_result_text(other) == "失败：目标文件不存在（file_missing）"


def test_every_english_read_failure_has_a_user_reason() -> None:
    """读工具每条写给模型的英文说明都有对应的用户文案，不会把英文诊断直接显示给用户。"""
    from harnessix.product_ui import tool_summary
    from harnessix.tools import read_error_messages, runtime

    messages = {
        f"tool_{code}": text for code, text in read_error_messages.READ_ERROR_MESSAGES.items()
    }
    messages |= runtime._ARTIFACT_ERROR_MESSAGES
    assert messages.keys() <= tool_summary._USER_REASONS.keys()
    for code, message in messages.items():
        assert message.isascii(), code
        assert message[:24] not in tool_result_text(_failed(code, message))


def test_tool_search_calls_say_what_is_loaded_or_searched():
    """按需加载（ADR 0209）：点名加载写工具名，关键词写“查找”。"""
    select = _call("tool_search", query="select:mcp__github__list_issues, mcp__github__get_file")
    keywords = _call("tool_search", query="create issue")

    assert tool_call_text(select) == "加载工具 mcp__github__list_issues、mcp__github__get_file"
    assert tool_call_text(keywords) == "查找可加载的工具 “create issue”"


@pytest.mark.parametrize(
    ("output", "shown"),
    [
        ({"loaded": ["a", "b"], "over_limit": [], "unloaded": []}, "已加载 2 个：a、b"),
        ({"loaded": [], "over_limit": [], "unloaded": []}, "没有找到可加载的工具"),
        (
            {"loaded": ["a"], "over_limit": ["b"], "unloaded": ["c", "d"]},
            "已加载 1 个：a；超出上限未加载 1 个；卸下较早加载的 2 个",
        ),
        # 结构不符的结果不出错：不是列表的字段与列表里的非字符串都不计。
        ({"loaded": 1.5, "over_limit": "ab", "unloaded": [1, None]}, "没有找到可加载的工具"),
    ],
)
def test_tool_search_results_list_the_loaded_tools(output, shown):
    result = PublicToolResultContent(call_id=uuid4(), outcome="succeeded", output=output)

    assert call_result_text("tool_search", result) == shown
    assert call_result_text("read_file", result) == tool_result_text(result) == "完成"
