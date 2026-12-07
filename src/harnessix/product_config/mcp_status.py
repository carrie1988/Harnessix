"""汇总每个MCP Server能否启动：配置、命令、环境与信任状态；列表、诊断和会话启动共用。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from harnessix.product_config.mcp_config import (
    ResolvedMcpServer,
    load_mcp_config,
    mcp_config_path,
    resolve_mcp_server,
)
from harnessix.product_config.mcp_trust import load_mcp_trust, mcp_trust_path, mcp_trust_state

# 信任状态之外多一种unavailable：定义有问题、引用的环境变量缺失或命令不可用，无从计算指纹。
McpServerState = Literal["trusted", "untrusted", "changed", "unavailable"]

# 问题码到用户可读说明；`mcp_env_missing:<变量名>`带参数，由mcp_problem_text单独处理。
_PROBLEM_TEXT = {
    "mcp_config_too_large": "mcp.json 超过 64 KiB",
    "mcp_config_unreadable": "mcp.json 无法读取（请检查文件权限，以及它是不是普通文件）",
    "mcp_config_invalid_json": "mcp.json 不是合法 JSON（或有重复字段）",
    "mcp_config_servers_missing": "mcp.json 缺少 mcpServers 对象",
    "mcp_server_id_invalid": "名称只能用字母开头，含字母、数字、下划线、点和连字符",
    "mcp_server_entry_invalid": "定义必须是对象",
    "mcp_remote_unsupported": "暂不支持远端 MCP（url 或非 stdio 类型）",
    "mcp_server_field_unsupported": "只支持 command、args、env、type 字段",
    "mcp_command_missing": "缺少 command",
    "mcp_args_invalid": "args 必须是字符串数组",
    "mcp_env_invalid": "env 必须是“变量名: 字符串”",
    "mcp_command_not_found": "找不到命令（相对路径不支持，请用命令名或绝对路径）",
    "mcp_command_unreadable": "命令文件无法读取",
    # 会话启动时连接失败的原因（握手结果里的`unavailable_mcp_servers`）。120秒与
    # `product_actions.mcp_composition`里的启动期限一致。
    "mcp_startup_timeout": "120 秒内没有完成启动（第一次运行 npx、uvx 要先下载包时常见）",
    "mcp_connection_failed": "启动或握手失败（命令报错退出，或输出了不是 MCP 协议的内容）",
    "mcp_catalog_invalid": "返回的工具列表无效（例如名字重复或工具太多）",
    # 单个工具被跳过的原因（握手结果里的`skipped_mcp_tools`，ADR 0127第3版）；Server的其他工具照常。
    "mcp_tool_schema_invalid": "参数格式的定义没有通过安全检查",
    "mcp_tool_definition_invalid": "工具定义不合规（太大，或说明、标注等字段不合规）",
    "mcp_startup_cancelled": "启动被取消",
    "mcp_process_cleanup_failed": "启动失败，进程也没能正常结束",
}
# 已信任的Server在会话开始时才启动，doctor与`mcp list`都不试运行；这句话告诉用户结果在哪里看
# （没连上的Server见ADR 0127第2版，跳过的工具见第3版）。
MCP_SESSION_NOTICE_HINT = "启动失败或有工具被跳过时，界面底部会提示，按 F1 看原因"
# 启动提示里最多列出几个Server的名字；更多时以“等”带过，一行放得下。
_MAX_LISTED_SERVERS = 3


@dataclass(frozen=True, slots=True)
class McpServerStatus:
    """一个MCP Server此刻能否启动。

    Attributes:
        server_id: 配置文件里的Server名称。
        state: 信任状态，或`unavailable`。
        resolved: 可启动的Server；`unavailable`时为None。
        problem: `unavailable`的问题码（可交给`mcp_problem_text`），其余状态为None。
    """

    server_id: str
    state: McpServerState
    resolved: ResolvedMcpServer | None
    problem: str | None = None


@dataclass(frozen=True, slots=True)
class McpStatusReport:
    """全部已配置Server的状态，按名称排序。

    整个配置文件不可用时`servers`为空，只有`file_problem`这一个问题码。

    Attributes:
        servers: 每个已配置Server一项（含形状不合格的），按Server标识排序。
        file_problem: 整个配置文件不可用时的问题码；文件可用或不存在时为`None`。
    """

    servers: tuple[McpServerStatus, ...]
    file_problem: str | None = None


def mcp_server_statuses(environ: Mapping[str, str], *, home: Path | None = None) -> McpStatusReport:
    """读取用户的MCP配置与信任记录，给出每个Server的状态；只读，不启动任何Server。

    每次调用都重新读文件、解析命令并计算可执行文件摘要，结果反映调用时刻的磁盘与环境。

    Args:
        environ: 展开`${NAME}`引用和查找命令（PATH）所用的环境。
        home: 用户主目录；默认取当前用户的主目录。

    Returns:
        状态报告；配置文件不存在时`servers`为空且`file_problem`为`None`。
    """
    report = load_mcp_config(mcp_config_path(home))
    if report.file_problem is not None:
        return McpStatusReport((), report.file_problem)
    records = load_mcp_trust(mcp_trust_path(home))
    statuses = [
        McpServerStatus(server_id, "unavailable", None, problem)
        for server_id, problem in report.problems
    ]
    for definition in report.servers:
        resolved, problem = resolve_mcp_server(definition, environ)
        if resolved is None:
            statuses.append(McpServerStatus(definition.server_id, "unavailable", None, problem))
            continue
        state = mcp_trust_state(definition.server_id, resolved.fingerprint, records)
        statuses.append(McpServerStatus(definition.server_id, state, resolved))
    return McpStatusReport(tuple(sorted(statuses, key=lambda item: item.server_id)))


def trusted_mcp_servers(
    environ: Mapping[str, str], *, home: Path | None = None
) -> tuple[ResolvedMcpServer, ...]:
    """会话启动时要连接的Server：配置完整、命令可用、且指纹与信任记录一致。

    Args:
        environ: 展开`${NAME}`引用和查找命令所用的环境。
        home: 用户主目录；`None`表示取当前用户的主目录。

    Returns:
        状态为`trusted`的已解析Server，按Server标识排序；没有时为空元组。
    """

    report = mcp_server_statuses(environ, home=home)
    return tuple(
        status.resolved
        for status in report.servers
        if status.state == "trusted" and status.resolved is not None
    )


def mcp_startup_line(servers: tuple[ResolvedMcpServer, ...]) -> str | None:
    """打开会话时界面显示的一句话：正在启动哪些MCP Server。

    会话要等这些Server逐个启动完才能用，这句话让用户知道启动慢是在等什么。

    Args:
        servers: 本次会话要启动的Server（`trusted_mcp_servers`的结果）。

    Returns:
        例如“正在启动 2 个 MCP Server（git、time）”；超过3个时只列前3个名字，写成
        “正在启动 5 个 MCP Server（a、b、c 等）”。没有要启动的Server时为None。
    """
    if not servers:
        return None
    names = [server.definition.server_id for server in servers]
    listed = "、".join(names[:_MAX_LISTED_SERVERS])
    more = " 等" if len(names) > _MAX_LISTED_SERVERS else ""
    return f"正在启动 {len(names)} 个 MCP Server（{listed}{more}）"


def mcp_doctor_lines(environ: Mapping[str, str], *, home: Path | None = None) -> list[str]:
    """`code doctor`的MCP小节；没有配置时不输出。

    Args:
        environ: 展开`${NAME}`引用和查找命令所用的环境。
        home: 用户主目录；`None`表示取当前用户的主目录。

    Returns:
        每个Server一行中文说明；配置文件整体不可用时只有一行；没有配置时为空列表。
    """

    report = mcp_server_statuses(environ, home=home)
    if report.file_problem is not None:
        return [f"- MCP：{mcp_problem_text(report.file_problem)}"]
    lines = []
    for status in report.servers:
        if status.state == "trusted":
            # 这里没有试运行它：能不能连上、有没有工具被跳过，要到会话启动时才知道。
            lines.append(
                f"- MCP {status.server_id}：已信任，会话开始时启动"
                f"（这里没有试运行；{MCP_SESSION_NOTICE_HINT}）"
            )
        elif status.state == "unavailable":
            lines.append(
                f"- MCP {status.server_id}：不可用（{mcp_problem_text(status.problem or '')}）"
            )
        else:
            hint = "定义已变化，" if status.state == "changed" else ""
            lines.append(
                f"- MCP {status.server_id}：{hint}未信任，不会启动；"
                f"运行 harnessix mcp trust {status.server_id}"
            )
    return lines


def mcp_problem_text(code: str) -> str:
    """把MCP配置的问题码转成给用户看的中文说明；不认识的问题码原样返回。

    Args:
        code: 问题码；`mcp_env_missing:<变量名>`带变量名参数。

    Returns:
        中文说明，或原样的问题码。
    """
    if code.startswith("mcp_env_missing:"):
        return f"环境变量 {code.split(':', 1)[1]} 未设置"
    return _PROBLEM_TEXT.get(code, code)
