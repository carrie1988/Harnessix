"""把工具调用、结果和审批记录转成用户能直接看懂的一行说明。

内部工具名、版本、效果分类和写给模型的诊断提示不进入对话记录；审计细节仍在会话数据与导出中。
"""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import JsonValue

from harnessix.protocol.contracts import (
    PublicApprovalRequestContent,
    PublicToolCallContent,
    PublicToolResultContent,
)
from harnessix.thread.approvals import SYSTEM_APPROVAL_ACTOR_PREFIX

# 一行说明里引用文字的最大长度，单位是Unicode字符；超出时截断并加省略号。
_MAX_TEXT = 160
# 不需要看参数的工具到固定说明。
_FIXED = {
    "git_status": "查看 Git 状态",
    "git_diff": "查看 Git 差异",
    "git_review": "查看 Git 状态和差异",
    "rollback_workspace_patch": "撤销之前的一次修改",
}
# 结论为`unknown`（可能已经产生效果）、错误码又没有专门说明时的统一说明。
_UNKNOWN_EFFECT = "结果无法确认，这次操作可能已经执行；Harnessix 不会自动重做，请自己核对它的效果"
# 常见失败错误码到简短中文原因；显示为“失败：<原因>”，不附错误码。
_ERRORS = {
    "process_nonzero_exit": "命令以非零状态退出",
    "process_timeout": "命令超时",
    "approval_rejected": "已拒绝",
    "tool_invalid_arguments": "参数无效，Agent 会调整后重试",
    # Trusted Action没有登记专门文案的失败，公开消息都是同一句“Trusted Action未成功；详细事实请
    # 查询审计记录”，而用户没有查看审计记录的命令；下面逐个说明发生了什么、要用户做什么。
    # 结果没有确定下来、可能已经产生效果的操作。结论为`unknown`但不在表里的码按`_UNKNOWN_EFFECT`
    # 说明（见`tool_result_text`）。
    "cancelled_write_effect_unknown": (
        "执行途中被取消，这次操作可能已经执行了一部分；Harnessix 不会自动重做，请自己核对它的效果"
    ),
    "write_effect_timeout_unknown": (
        "执行超时，这次操作可能已经执行；Harnessix 不会自动重做，请自己核对它的效果"
    ),
    "unexpected_write_error": (
        "执行时出错，这次操作可能已经执行；Harnessix 不会自动重做，请自己核对它的效果"
    ),
    # 只有MCP执行器报告这个码：调用已发给Server，之后超时、连接中断，或结果太大、不合格式。产品把
    # MCP工具都按有副作用处理，这些情况在产品里都是这个码。Server明确报告的错误不在其中，是
    # `mcp_tool_error`（ADR 0127第3版）。
    "uncertain_external_effect": (
        "MCP 工具没有给出可用的结果（超时、连接中断，或结果太大、格式不对），这次操作"
        "可能已经在 Server 那边执行；Harnessix 不会自动重做，请到对应的服务里核对它的效果"
    ),
    "action_manual_intervention": (
        "结果无法确认，这次操作可能已经执行了一部分；Harnessix 不会自动重做，请自己核对它的效果"
    ),
    # 只读或确定没有效果的失败。
    "executor_cancelled": "执行途中被取消",
    "executor_timeout": "执行超时",
    "executor_error": "执行时出错",
    "executor_output_invalid": "工具返回的结果无效，没有交给 Agent",
    "executor_output_limit": "工具返回的结果超过上限，没有交给 Agent",
    "executor_output_timeout": "检查工具返回的结果超时，没有交给 Agent",
    # 只读结果超过单个工具结果的上限：只这次调用失败，Agent会缩小范围重试或说明无法读取
    # （ADR 0213）。
    "tool_output_too_large": "结果超过单次结果的上限，没有交给 Agent",
    "action_failed": "执行没有成功",
    # MCP执行阶段可公开的失败码（`trusted_actions.public_outcomes`的MCP一组）。这些失败的公开消息
    # 都是同一句通用说明，必须在这里逐个给出原因。
    # 调用在发出之前就被拒绝：Server没有收到这次调用。工具定义变化、调用前连接失败或核对工具列表
    # 失败时，连接被记为不可用，这个Server本次会话不再使用。
    "mcp_tool_schema_changed": (
        "这个 MCP 工具的定义在会话中途变了，没有执行；为安全起见这个 Server 本次会话不再使用，"
        "重新打开 Harnessix 即可再用"
    ),
    "mcp_tool_contract_changed": (
        "这个 MCP 工具与批准时的定义不一致，没有执行；重新打开 Harnessix 即可再用"
    ),
    "mcp_connection_unavailable": (
        "这个 MCP Server 本次会话已停用（它的工具定义中途变了，或连接出了问题），没有执行；"
        "重新打开 Harnessix 即可再用"
    ),
    "mcp_connection_closed": "这个 MCP Server 的连接已关闭，没有执行；重新打开 Harnessix 即可再用",
    "mcp_connection_failed": (
        "调用前连接 MCP Server 失败，没有执行；这个 Server 本次会话已停用，"
        "重新打开 Harnessix 即可再用"
    ),
    "mcp_catalog_timeout": (
        "调用前核对 MCP Server 的工具列表超时，没有执行；这个 Server 本次会话已停用，"
        "重新打开 Harnessix 即可再用"
    ),
    "mcp_catalog_invalid": (
        "MCP Server 返回的工具列表无效（例如名字重复或工具太多），没有执行；"
        "这个 Server 本次会话已停用"
    ),
    "mcp_tool_not_found": "这个 MCP 工具已不在 Server 的工具列表里，没有执行",
    "mcp_sandbox_binding_changed": "这个 MCP Server 的沙箱设置与它启动时不一致，没有执行",
    # 只读工具已经执行，但结果没有交给Agent（有副作用的工具出现同样情况时按结果未知处理）。
    # 产品把MCP工具都按有副作用处理，这几个码只在声明了只读工具的其他宿主里出现。
    "mcp_tool_timeout": "MCP 工具超时没有返回结果",
    "mcp_tool_connection_lost": (
        "调用途中与 MCP Server 的连接断了；这个 Server 本次会话已停用，重新打开 Harnessix 即可再用"
    ),
    # Server明确报告了错误，错误结果已交给Agent，本轮继续；有错误文字时`tool_result_text`附上它。
    "mcp_tool_error": "MCP 工具返回了错误",
    "mcp_result_too_large": "MCP 工具返回的结果超过 1 MB 上限，没有交给 Agent",
    "mcp_result_schema_invalid": "MCP 工具返回的结果不符合它自己声明的格式，没有交给 Agent",
    "mcp_result_invalid": "MCP 工具返回的结果无效，没有交给 Agent",
    "mcp_input_required_unsupported": "MCP 工具要求补充输入，Harnessix 暂不支持这种交互",
    # 批准后、执行前，这次批准所依据的条件变了：工作区文件被改动，或升级了 Harnessix、沙箱与容器
    # 环境。命令确定没有执行；模型侧说明只提工作区，这里给用户列全原因（ADR 0142 第 2 版）。
    "execution_plan_stale": (
        "批准已过期，没有执行：批准后工作区文件、Harnessix 版本或沙箱与容器环境发生了变化，"
        "Agent 会重新发起，需要你再批准一次"
    ),
    # 读取Skill失败：工具结果里的说明是写给模型的英文（`skills.agent_tools._FAILURE_MESSAGES`；
    # 0.10.0b64及以前是一句通用说明“Trusted Action未成功；详细事实请查询审计记录”），这里按错误码
    # 给用户写出中文原因。
    "skill_not_found": "没有这个名称的 Skill",
    "skill_name_conflict": "有多个同名的 Skill，Agent 需要用“user/名称”或“workspace/名称”指明",
    "skill_content_changed": "Skill 文件在本次启动后被修改，重新启动 Harnessix 后才能读取新内容",
    "skill_resource_not_found": "这个 Skill 里没有该资源文件，或该文件不提供给 Agent",
    "skill_resource_path_denied": "这个路径不能作为 Skill 的资源文件读取",
    "skill_resource_limit": "资源文件超过 64 KiB，或这个 Skill 的资源文件超过 64 个",
    "skill_resource_invalid_utf8": "资源文件不是 UTF-8 文本",
}
# 其余读取Skill的失败（来源不可用、文件过大等少见情况）：写给模型的是一句英文通用说明
# （ADR 0210第2版），界面统一显示这句中文原因并附错误码。
_SKILL_FALLBACK = "读取 Skill 没有成功"
# 读取、搜索与修改文件的失败说明已改为写给模型的英文（ADR 0129）；这里保留用户此前看到的原因，
# 界面只在收到英文说明时改用它，仍是中文的说明照原样截取首句。
_USER_REASONS = {
    "tool_anchor_not_found": "文件中没有该字面锚点；核对文件或改用窄范围grep定位",
    "tool_anchor_ambiguous": "字面锚点不唯一；使用更具体的锚点或grep返回的行号",
    "tool_anchor_outside_page": "文本页未覆盖锚点；减小lines_before或增大页容量",
    "tool_limit_exceeded": (
        "扫描超过工具上限（条目、字节或深度），未返回结果；不要原样重试，请把path缩小到更具体的"
        "子目录，或先用glob定位候选文件再grep"
    ),
    "tool_path_denied": (
        "路径不可读：读工具只读工作区内的文件，路径相对工作区根（如src/app.py）；工作区以外的"
        "路径（如临时目录）只能用命令工具访问；部分敏感路径始终不可读"
    ),
    "tool_not_found": "路径不存在：先用glob或list_files确认相对工作区根的路径",
    "tool_timeout": (
        "读取或搜索超时，未返回结果；不要原样重试，请把path缩小到具体子目录、收窄include，"
        "或先用glob定位候选文件"
    ),
    "tool_expected_revision_required": (
        "list_files后续页必须携带上一成功结果的revision作为expected_revision"
    ),
    "tool_regex_invalid": (
        "表达式不是受支持的RE2模式或超过编译内存上限；请修正语法、移除反向引用/"
        "前后查找断言、简化表达式，或显式使用match_mode=literal查找字面量"
    ),
    "tool_no_files_searched": "没有文件匹配include，未搜索任何文件",
    **dict.fromkeys(
        (
            "tool_wrong_file_type",
            "tool_invalid_utf8",
            "tool_binary_file",
            "tool_offset_out_of_range",
            "tool_page_changed",
            "tool_workspace_changed",
            "tool_io_failed",
        ),
        "工作区读取未完成",
    ),
    **dict.fromkeys(
        ("artifact_not_found", "artifact_expired", "artifact_invalid_cursor"),
        "Artifact 读取未完成",
    ),
    "patch_context_not_found": "精确编辑锚点不存在",
    "patch_ambiguous_context": "编辑锚点不唯一，请提供更完整上下文",
    "patch_overlapping_edits": "编辑区间重叠",
    "patch_limit_exceeded": "Patch 完整后镜像超限",
    "patch_no_change": "Patch 未产生内容变化",
    "delivery_no_change": "Workspace事务包含无变化文件",
    "delivery_metadata_unsupported": "Windows事务不模拟POSIX可执行模式",
    "delivery_path_denied": "Workspace Patch路径不允许写入",
    "workspace_path_denied": "Workspace路径不允许访问",
    "workspace_parent_missing": "缺失资源的父目录不存在",
    "workspace_wrong_file_type": "路径中已有的父级不是目录，无法在其下创建文件",
    "workspace_patch_cwd_unsupported": "Workspace Patch只支持根级cwd",
    "workspace_platform_unsupported": "Workspace平台不受支持",
    "workspace_patch_precondition_failed": (
        "expected_sha256不匹配；请重新调用目标文件的read_file，"
        "仅使用digest_status=complete时的content_sha256，禁止猜测摘要"
    ),
    "workspace_patch_target_exists": "create目标已存在；请read_file后用edit或replace，或先delete",
    "workspace_patch_target_missing": "目标不是现有普通文件；新文件请用create",
    "workspace_patch_unsafe_full_replace": (
        "完整替换会删除现有文件超过四分之一；请改用唯一锚定的edit或显式delete"
    ),
    "workspace_patch_edit_source_invalid": "edit目标不是受支持的UTF-8文本",
    "workspace_patch_preparation_timeout": (
        "审批预览准备超时（工作区较大或磁盘繁忙）；本次Patch未执行，工作区没有变化，"
        "可重试或拆成更小的修改"
    ),
}


def tool_call_text(content: PublicToolCallContent) -> str | None:
    """返回调用说明；计划更新另有计划行展示，返回None。

    `tool_search`不需要审批，只出现在对话记录里，所以在这里说明，不经`describe_tool`。

    Args:
        content: 工具调用正文。

    Returns:
        `tool_search`写要加载的工具名或查找的关键词；其余是`describe_tool`的说明，`update_plan`为None。
    """

    if content.tool == "tool_search":
        return _describe_tool_search(content.arguments)
    return describe_tool(content.tool, content.arguments)


def describe_tool(tool: str, arguments: Mapping[str, JsonValue]) -> str | None:
    """用一句话说明工具调用要做什么，供对话记录与审批窗口共用。

    Args:
        tool: 工具名，例如`exec_command.run`、`apply_patch_batch`、`read_file`。
        arguments: 工具调用参数。

    Returns:
        按工具种类得到的说明：命令写明在沙箱内还是沙箱外并附命令首行；修改写涉及的文件；读、
        搜索、查找写目标；不认识的工具为“调用 <工具名>”。`update_plan`返回None（计划行另行展示）。
    """

    if tool == "update_plan":
        return None
    if tool in _FIXED:
        return _FIXED[tool]
    if tool.startswith(("exec_command.", "host_command.")):
        where = "沙箱内" if tool.startswith("exec_command.") else "沙箱外"
        return f"运行（{where}）：{_short(_text(arguments, 'cmd', 'command'))}"
    if tool.startswith("run_profile."):
        return f"运行检查：{tool.removeprefix('run_profile.')}"
    if tool == "apply_patch_batch":
        return _patch_summary(_patch_paths(arguments))
    if tool == "read_file":
        return f"读取 {_text(arguments, 'path')}"
    if tool == "grep":
        return f"搜索 “{_short(_text(arguments, 'query', 'pattern'))}”"
    if tool in {"glob", "list_files"}:
        return f"查找文件 {_text(arguments, 'pattern', 'path') or '.'}"
    if tool.startswith("skill."):
        return f"读取 Skill {_text(arguments, 'name', 'skill')}"
    return f"调用 {tool}"


def tool_result_text(content: PublicToolResultContent) -> str:
    """成功只说完成（命令附退出码）；失败给出简短原因，不转述写给模型的提示。

    规则（按顺序）：
    1. 成功：“完成”，结果里有`returncode`时附“（退出码 N）”；
    2. 未成功且没有错误：“未完成（<outcome>）”；
    3. `process_cancelled`：“已取消”；
    4. `process_nonzero_exit`且有整数退出码：“失败（退出码 N）”；
    5. 错误码在`_ERRORS`里：“失败：<原因>”；`mcp_tool_error`的结果里有错误文字时附上
       “：<文字>”（截短）；
    6. 结论为`unknown`：“失败：<_UNKNOWN_EFFECT>”，不附错误码；
    7. 其余：错误说明是英文（全ASCII）时，`_USER_REASONS`有该码用其中文原因，`skill_`开头的码用
       `_SKILL_FALLBACK`；否则取说明的首句；截短后显示为“失败：<原因>（<错误码>）”。

    Args:
        content: 工具结果正文。

    Returns:
        一行结果说明。
    """

    returncode = content.output.get("returncode") if isinstance(content.output, dict) else None
    if content.outcome == "succeeded":
        return "完成" if returncode is None else f"完成（退出码 {returncode}）"
    if content.error is None:
        return f"未完成（{content.outcome}）"
    code = content.error.code
    if code == "process_cancelled":
        # 用户取消了正在运行的命令：这是他要的结果，不是需要解释的失败。
        return "已取消"
    if code == "process_nonzero_exit" and type(returncode) is int:
        # 退出1（测试失败、发现差异）与退出2（参数或输入无效）要不同处理（Beta Issue #13）。
        return f"失败（退出码 {returncode}）"
    if (known := _known_reason(code, content.output)) is not None:
        return f"失败：{known}"
    if content.outcome == "unknown":
        return f"失败：{_UNKNOWN_EFFECT}"
    return f"失败：{_short(_fallback_reason(code, content.error.message))}（{code}）"


def _fallback_reason(code: str, message: str) -> str:
    """给出`tool_result_text`规则 7 的原因：英文说明换成中文原因，其余取说明的首句。

    Args:
        code: 结果的错误码，不在`_ERRORS`里。
        message: 结果的错误说明。

    Returns:
        说明是英文（全ASCII）时：`_USER_REASONS`有该码用其中文原因，`skill_`开头的码用
        `_SKILL_FALLBACK`；否则为说明按“。”切开的首句（未截短）。
    """
    reason = _USER_REASONS.get(code) or (_SKILL_FALLBACK if code.startswith("skill_") else None)
    if reason is None or not message.isascii():
        return message.split("。", 1)[0]
    return reason


def _known_reason(code: str, output: JsonValue) -> str | None:
    """给出`_ERRORS`里登记的中文原因；MCP Server报错且有错误文字时附上“：<文字>”（截短）。

    Args:
        code: 结果的错误码。
        output: 结果正文，只在`mcp_tool_error`时读取其中的错误文字。

    Returns:
        原因文字；错误码没有登记时为None。
    """
    reason = _ERRORS.get(code)
    detail = _mcp_error_text(output) if code == "mcp_tool_error" else ""
    return f"{reason}：{_short(detail)}" if reason is not None and detail else reason


def _mcp_error_text(output: JsonValue) -> str:
    """取出MCP错误结果里的第一段文字，放进一行说明。

    文字来自第三方Server，不可信：换行、终端转义等不可打印字符都换成空格，再把空白折叠成单个
    空格，避免改动用户的终端显示。

    Args:
        output: 工具结果正文；MCP错误结果是`content`为内容块列表的对象。

    Returns:
        第一个清理后非空的`text`内容块文字；正文不是这种结构或没有文字时为空字符串。
    """
    blocks = output.get("content") if isinstance(output, dict) else None
    for block in blocks if isinstance(blocks, list) else ():
        text = block.get("text") if isinstance(block, dict) else None
        if not isinstance(text, str):
            continue
        printable = "".join(ch if ch.isprintable() else " " for ch in text)
        if shown := " ".join(printable.split()):
            return shown
    return ""


def call_result_text(tool: str, content: PublicToolResultContent) -> str:
    """与调用合成一行时的结果说明：`tool_search`成功时写加载了哪些工具，其余同`tool_result_text`。

    Args:
        tool: 结果所属调用的工具名。
        content: 工具结果正文。

    Returns:
        一行结果说明。
    """
    output = content.output
    if tool != "tool_search" or content.outcome != "succeeded" or not isinstance(output, dict):
        return tool_result_text(content)
    loaded = _string_list(output, "loaded")
    parts = [
        f"已加载 {len(loaded)} 个：{_short('、'.join(loaded))}"
        if loaded
        else "没有找到可加载的工具"
    ]
    for key, label in (("over_limit", "超出上限未加载"), ("unloaded", "卸下较早加载的")):
        count = len(_string_list(output, key))
        if count:
            parts.append(f"{label} {count} 个")
    return "；".join(parts)


def _describe_tool_search(arguments: Mapping[str, JsonValue]) -> str:
    """说明一次`tool_search`调用：点名加载时列出名称，否则给出查找的关键词。

    Args:
        arguments: `tool_search`的调用参数。

    Returns:
        “加载工具 a、b”或“查找可加载的工具 “关键词””。
    """
    query = _text(arguments, "query").strip()
    if not query.lower().startswith("select:"):
        return f"查找可加载的工具 “{_short(query)}”"
    names = (name.strip() for name in query[len("select:") :].split(","))
    return f"加载工具 {_short('、'.join(name for name in names if name))}"


def _string_list(output: Mapping[str, JsonValue], key: str) -> list[str]:
    """取结果里某个字段列出的字符串。

    Args:
        output: 工具结果的`output`对象。
        key: 字段名。

    Returns:
        字段是列表时其中的字符串；字段不存在或不是列表时为空。
    """
    value = output.get(key)
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def approval_text(content: PublicApprovalRequestContent) -> str | None:
    """系统策略自动放行的审批不展示；其余说明审批的当前决定。

    Args:
        content: 审批请求正文。

    Returns:
        还没有决定时为“等待你审批（Ctrl+A）”；决定者以`SYSTEM_APPROVAL_ACTOR_PREFIX`开头时为
        None；否则为“已批准”或“已拒绝”，有原因时附“：<原因>”（截短）。
    """

    decision = content.decision
    if decision is None:
        return "等待你审批（Ctrl+A）"
    if decision.actor.startswith(SYSTEM_APPROVAL_ACTOR_PREFIX):
        return None
    verb = "已批准" if decision.outcome == "approved" else "已拒绝"
    return verb if not decision.reason else f"{verb}：{_short(decision.reason)}"


def _text(arguments: Mapping[str, JsonValue], *keys: str) -> str:
    """按顺序取第一个值为非空字符串的参数。

    Args:
        arguments: 工具调用参数。
        *keys: 候选参数名，按优先顺序给出（不同工具用不同的名字表示同一含义）。

    Returns:
        第一个非空字符串值；都没有时为空字符串。
    """
    for key in keys:
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _patch_paths(arguments: Mapping[str, JsonValue]) -> list[str]:
    """从`apply_patch_batch`的参数里取出各文件的路径。

    Args:
        arguments: 工具调用参数，文件列表在`files`里。

    Returns:
        各文件条目的`path`，保持原顺序；`files`不是列表时为空列表，没有`path`的条目被跳过。
    """
    files = arguments.get("files")
    if not isinstance(files, list):
        return []
    return [str(item["path"]) for item in files if isinstance(item, dict) and "path" in item]


def _patch_summary(paths: list[str]) -> str:
    """一两个文件全部列出；更多时只给数量和第一个路径，完整清单在审批窗口和差异中。

    Args:
        paths: 修改涉及的文件路径。

    Returns:
        0～2个文件时为“修改文件：<路径, 路径>”（没有路径时写“（无）”）；3个及以上为
        “修改 N 个文件：<第一个路径> 等”。
    """

    if len(paths) <= 2:
        return "修改文件：" + _short(", ".join(paths) or "（无）")
    return f"修改 {len(paths)} 个文件：{_short(paths[0])} 等"


def _short(text: str) -> str:
    """取第一行并截到`_MAX_TEXT`个字符；被截断或原文不止一行时加省略号。

    Args:
        text: 任意文字，例如命令或原因。

    Returns:
        去掉首尾空白后的第一行，最多`_MAX_TEXT`个字符，必要时以“…”结尾；全是空白时为空字符串。
    """
    line = text.strip().splitlines()[0] if text.strip() else ""
    more = len(line) > _MAX_TEXT or "\n" in text.strip()
    return line[:_MAX_TEXT] + ("…" if more else "")
