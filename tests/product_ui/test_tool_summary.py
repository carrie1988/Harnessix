"""工具调用、结果与审批在界面上的一行说明。"""

from uuid import uuid4

import pytest

from harnessix.product_ui.tool_summary import approval_text, tool_call_text, tool_result_text
from harnessix.protocol.contracts import (
    PublicApprovalDecision,
    PublicApprovalRequestContent,
    PublicFailure,
    PublicToolCallContent,
    PublicToolResultContent,
)


def _call(tool: str, **arguments: object) -> PublicToolCallContent:
    return PublicToolCallContent(
        call_id=uuid4(),
        tool=tool,
        tool_version="dcode",
        effect_class="non_idempotent_write",
        arguments=arguments,
        requires_approval=True,
    )


@pytest.mark.parametrize(
    ("call", "text"),
    [
        (
            _call("execute", command="python3 -m unittest\necho done"),
            "运行（沙箱内）：python3 -m unittest…",
        ),
        (
            _call("run_on_host", command="git commit -m fix", reason="提交"),
            "运行（沙箱外）：git commit -m fix",
        ),
        (_call("write_file", file_path="a.py", content="x"), "写入文件：a.py"),
        (_call("edit_file", file_path="b/c.py", old_string="x"), "修改文件：b/c.py"),
        (_call("delete", file_path="old.py"), "删除：old.py"),
        (_call("read_file", file_path="src/app.py"), "读取 src/app.py"),
        (_call("ls", path="src"), "查看目录 src"),
        (_call("glob", pattern="**/*.py"), "查找文件 **/*.py"),
        (_call("grep", pattern="def main"), "搜索 “def main”"),
        (_call("fetch_url", url="https://example.com"), "打开网页 https://example.com"),
        (_call("web_search", query="kahn"), "搜索网页 “kahn”"),
        (_call("task", description="找出调用方"), "交给子 Agent：找出调用方"),
        (_call("github_create_issue", title="x"), "调用 github_create_issue"),
    ],
)
def test_calls_read_as_what_the_agent_does(call: PublicToolCallContent, text: str) -> None:
    assert tool_call_text(call) == text


def test_plan_updates_are_left_to_the_plan_lines() -> None:
    assert tool_call_text(_call("write_todos", todos=[])) is None


def _failed(code: str, message: str = "", **details: object) -> PublicToolResultContent:
    details.setdefault("outcome", "failed")
    return PublicToolResultContent(
        call_id=uuid4(),
        error=PublicFailure(code=code, message=message, category="tool"),
        **details,
    )


@pytest.mark.parametrize(
    ("result", "shown"),
    [
        (_failed("process_timeout", "timed out"), "失败：命令超时"),
        (_failed("approval_rejected", "用户拒绝了这次调用"), "失败：已拒绝"),
        (_failed("stale_edit"), "失败：文件在审批期间被修改过，Agent 会重新读取再修改"),
        # 没有专门说明的失败：显示工具给出的第一行与原因码。
        (
            _failed("tool_failed", "Error: no match\nmore"),
            "失败：Error: no match more（tool_failed）",
        ),
        (_failed("process_cancelled", outcome="cancelled"), "已取消"),
    ],
)
def test_failures_say_what_went_wrong(result: PublicToolResultContent, shown: str) -> None:
    assert tool_result_text(result) == shown


def test_an_unknown_outcome_tells_the_user_to_check() -> None:
    text = tool_result_text(_failed("unknown", outcome="unknown"))
    assert "可能已经执行" in text and "不会自动重做" in text and "请自己核对" in text


def test_successful_command_shows_its_exit_code() -> None:
    passed = PublicToolResultContent(
        call_id=uuid4(), outcome="succeeded", output={"returncode": 0, "output": "ok"}
    )
    assert tool_result_text(passed) == "完成（退出码 0）"


@pytest.mark.parametrize("code", [1, 2, 42])
def test_a_failed_command_shows_its_exit_code(code: int) -> None:
    """Beta Issue #13：退出1（测试失败、发现差异）与退出2（输入无效）此前都只显示同一句。"""
    output = {"returncode": code, "output": "boom"}
    assert tool_result_text(_failed("process_nonzero_exit", output=output)) == (
        f"失败（退出码 {code}）"
    )


@pytest.mark.parametrize(
    ("message", "shown"),
    [
        # Server报错时把它的错误文字附在后面，用户不用猜为什么失败。
        ("branch main is protected", "branch main is protected"),
        # 多行文字折叠成一行。
        ("Validation failed:\n  title is required", "Validation failed: title is required"),
        # 终端转义等控制字符不原样显示。
        ("\x1b[2Jdenied\x07", "[2Jdenied"),
    ],
)
def test_mcp_server_errors_show_the_servers_own_words(message: str, shown: str) -> None:
    assert tool_result_text(_failed("mcp_tool_error", message)) == (
        f"失败：MCP 工具返回了错误：{shown}"
    )


def test_long_mcp_server_errors_are_shortened() -> None:
    text = tool_result_text(_failed("mcp_tool_error", "x" * 500))
    assert text.endswith("…") and len(text) < 200


def _approval(outcome: str | None, reason: str | None = None) -> PublicApprovalRequestContent:
    decision = (
        PublicApprovalDecision(outcome=outcome, actor="local-user", reason=reason)
        if outcome
        else None
    )
    return PublicApprovalRequestContent(
        approval_type="process",
        approval_id=uuid4(),
        call_id=uuid4(),
        request_fingerprint="b" * 64,
        policy_version="v1",
        decision=decision,
    )


def test_user_decisions_are_explained() -> None:
    assert approval_text(_approval(None)) == "等待你审批（Ctrl+A）"
    assert approval_text(_approval("approved")) == "已批准"
    assert approval_text(_approval("rejected", "先不要提交")) == "已拒绝：先不要提交"
