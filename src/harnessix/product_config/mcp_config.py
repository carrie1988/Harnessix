"""用户级MCP配置（ADR 0127）：解析`~/.harnessix/mcp.json`、解析命令并计算信任指纹。

格式沿用通行的`{"mcpServers": {"<id>": {"command", "args", "env"}}}`。
值里的`${NAME}`启动时从用户环境读取，不写入任何持久文件。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from harnessix.execution.contracts import canonical_digest

# 用户级MCP配置的文件名，位于`~/.harnessix/`下（见`mcp_config_path`）。
MCP_CONFIG_FILENAME = "mcp.json"
# 配置文件大小上限；超过时整个文件按不可用处理（mcp_config_too_large），不读入内存。
_MAX_CONFIG_BYTES = 64 * 1024
# 计算信任指纹时读取的可执行文件大小上限；超过时该Server按命令不可读处理。
_MAX_EXECUTABLE_BYTES = 512 * 1024 * 1024
# Server标识的格式（整体匹配）：字母开头，其后是字母、数字、`_`、`.`或`-`，总长 1～64 个字符。
_SERVER_ID = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
# `env`里环境变量名的格式（整体匹配）：字母或下划线开头，总长 1～128 个字符。
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# 值里引用用户环境变量的写法`${NAME}`；第 1 组是变量名，格式同`_ENV_NAME`。
_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]{0,127})\}")
# 一个Server定义里允许出现的键；出现其他键时该Server报`mcp_server_field_unsupported`。
_SERVER_KEYS = frozenset({"command", "args", "env", "type"})
# 代理变量（ADR 0127第2版）。不同程序读大写或小写的写法，两种都继承；Windows的环境变量不分大小写，
# 那里只出现大写的一份。
_PROXY_VARIABLES = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    }
)
# 启动时从用户环境继承给Server的变量：语言、临时目录（ADR 0127）与代理（第2版）。MCP SDK自己只继承
# PATH、HOME等几个变量：没有语言变量时Server按C语言环境处理非ASCII文字，临时文件也写不到用户的临时
# 目录；没有代理变量时，靠环境变量走代理的用户`npx`、`uvx`下载不了包，联网的Server也连不出去。
# 配置里声明了同名变量时以声明的为准；用户环境里没有的变量不传。模型Key等其他变量都不传。
_INHERITED_VARIABLES = (
    frozenset({"LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TMPDIR"}) | _PROXY_VARIABLES
)


@dataclass(frozen=True, slots=True)
class McpServerDefinition:
    """配置文件里写下的原样定义；尚未解析命令与环境。

    由`load_mcp_config`为每个形状合格的Server创建，交给`resolve_mcp_server`解析。

    Attributes:
        server_id: `mcpServers`里的键，格式见`_SERVER_ID`。
        command: `command`的原文，可以含`${NAME}`引用。
        arguments: `args`的原文，缺省时为空元组。
        environment: `env`的（变量名，原文值）对，按变量名排序；缺省时为空元组。
    """

    server_id: str
    command: str
    arguments: tuple[str, ...]
    environment: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class McpConfigReport:
    """整个文件不可用时只有file_problem；单个Server的问题不影响其他Server。

    Attributes:
        servers: 形状合格的Server定义，按Server标识排序。
        problems: （Server标识，问题码）对，按Server标识排序；问题码见`_entry_problem`。
        file_problem: 整个文件不可用时的问题码（`mcp_config_too_large`、`mcp_config_unreadable`、
            `mcp_config_invalid_json`或`mcp_config_servers_missing`），此时前两项为空；文件可用或
            不存在时为`None`。
    """

    servers: tuple[McpServerDefinition, ...]
    problems: tuple[tuple[str, str], ...]
    file_problem: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedMcpServer:
    """可以启动的Server：绝对命令、展开后的参数与环境，以及据原样定义计算的指纹。

    由`resolve_mcp_server`创建；其中含展开后的环境值，只在内存里使用，不写入持久文件。

    Attributes:
        definition: 原样定义。
        command: 命令的绝对路径（不解析符号链接，启动时用它）。
        arguments: 展开`${NAME}`之后的参数。
        environment: 交给Server进程的环境变量：从用户环境继承的语言、临时目录与代理变量，
            加上配置声明、展开`${NAME}`之后的变量（同名时以声明的为准）。MCP SDK另外还会补上
            PATH、HOME等几个变量。
        secret_values: `env`里引用到的环境变量的非空值，去重排序，用于输出脱敏。
        fingerprint: 信任指纹（见`mcp_definition_fingerprint`）。
    """

    definition: McpServerDefinition
    command: Path
    arguments: tuple[str, ...]
    environment: Mapping[str, str]
    secret_values: tuple[str, ...]
    fingerprint: str


def mcp_config_path(home: Path | None = None) -> Path:
    """用户级MCP配置文件的位置：用户主目录下的`.harnessix/mcp.json`；不创建文件。

    Args:
        home: 用户主目录；`None`表示取`Path.home()`。

    Returns:
        配置文件路径。
    """
    return (home or Path.home()) / ".harnessix" / MCP_CONFIG_FILENAME


def load_mcp_config(path: Path) -> McpConfigReport:
    """读取并解析MCP配置文件；文件不存在时返回空报告：没有MCP配置时产品行为不变。

    流程：
    1. 文件超过 64 KiB时报`mcp_config_too_large`，不读入；不存在时返回空报告；其他读取错误报
       `mcp_config_unreadable`；
    2. 按JSON解析，对象里有重复键也算不合法，报`mcp_config_invalid_json`；
    3. 顶层不是对象或没有对象形式的`mcpServers`时报`mcp_config_servers_missing`；
    4. 按Server标识排序，逐个检查形状：有问题的记入`problems`，其余成为定义。
    不抛出异常，全部问题都体现在报告里。

    Args:
        path: 配置文件路径。

    Returns:
        解析报告。
    """

    try:
        if path.stat().st_size > _MAX_CONFIG_BYTES:
            return McpConfigReport((), (), "mcp_config_too_large")
        body = path.read_bytes()
    except FileNotFoundError:
        return McpConfigReport((), ())
    except OSError:
        # 没有读权限、路径是目录等：内容本身没有问题，不能报成“不是合法JSON”。
        return McpConfigReport((), (), "mcp_config_unreadable")
    try:
        document = json.loads(body, object_pairs_hook=_unique_object)
    except ValueError:
        return McpConfigReport((), (), "mcp_config_invalid_json")
    servers = document.get("mcpServers") if isinstance(document, dict) else None
    if not isinstance(servers, dict):
        return McpConfigReport((), (), "mcp_config_servers_missing")
    definitions: list[McpServerDefinition] = []
    problems: list[tuple[str, str]] = []
    for server_id, entry in sorted(servers.items()):
        problem = _entry_problem(server_id, entry)
        if problem is not None:
            problems.append((server_id, problem))
            continue
        definitions.append(
            McpServerDefinition(
                server_id=server_id,
                command=entry["command"],
                arguments=tuple(entry.get("args", ())),
                environment=tuple(sorted(entry.get("env", {}).items())),
            )
        )
    return McpConfigReport(tuple(definitions), tuple(problems))


def resolve_mcp_server(
    definition: McpServerDefinition, environ: Mapping[str, str]
) -> tuple[ResolvedMcpServer | None, str | None]:
    """返回（可启动的Server，问题码）；任一引用的环境变量缺失或命令找不到都不启动。

    流程：
    1. 展开命令、参数与环境里的`${NAME}`；引用的变量不存在时问题码为`mcp_env_missing:<NAME>`；
    2. 解析命令的绝对路径，找不到时为`mcp_command_not_found`；
    3. 计算解析符号链接后的可执行文件的SHA-256，读不了或超过 512 MiB时为`mcp_command_unreadable`；
    4. 收集`env`里引用到的非空值作为脱敏值，计算信任指纹；
    5. 环境取继承的语言、临时目录与代理变量，再叠上配置声明的变量。继承的变量不进指纹；其中带
       用户名或密码的代理地址（含`@`）也作为脱敏值，从工具结果里抹去。

    Args:
        definition: 原样定义。
        environ: 用户环境，提供`${NAME}`的值、`PATH`与要继承的语言、临时目录、代理变量。

    Returns:
        成功时为（Server，`None`）；失败时为（`None`，问题码）。
    """

    # 只把env里引用的值当作秘密做输出脱敏；命令与参数里的引用多是路径，脱敏会误伤正常输出。
    references: set[str] = set()
    try:
        command_text = _expand(definition.command, environ, set())
        arguments = tuple(_expand(item, environ, set()) for item in definition.arguments)
        environment = {
            name: _expand(value, environ, references) for name, value in definition.environment
        }
    except KeyError as missing:
        return None, f"mcp_env_missing:{missing.args[0]}"
    command = _resolve_command(command_text, environ)
    if command is None:
        return None, "mcp_command_not_found"
    executable = _file_digest(command.resolve())
    if executable is None:
        return None, "mcp_command_unreadable"
    inherited, proxy_credentials = _inherited_environment(environ)
    referenced = {environ[name] for name in references if environ[name]}
    secrets = tuple(sorted(referenced | proxy_credentials))
    return (
        ResolvedMcpServer(
            definition=definition,
            command=command,
            arguments=arguments,
            environment=inherited | environment,
            secret_values=secrets,
            fingerprint=mcp_definition_fingerprint(definition, command, executable),
        ),
        None,
    )


def _inherited_environment(environ: Mapping[str, str]) -> tuple[dict[str, str], set[str]]:
    """取出要继承给Server的变量，以及其中需要从工具结果里抹去的代理地址。

    按环境里实际的键名匹配：Windows的`os.environ`只给出大写的键，不会同时出现大小写两份。

    Args:
        environ: 用户环境。

    Returns:
        （继承的变量，带用户名或密码、即含`@`的代理地址）。
    """
    inherited = {name: value for name, value in environ.items() if name in _INHERITED_VARIABLES}
    credentials = {
        value for name, value in inherited.items() if name in _PROXY_VARIABLES and "@" in value
    }
    return inherited, credentials


def mcp_definition_fingerprint(
    definition: McpServerDefinition, command: Path, executable_sha256: str
) -> str:
    """覆盖原样定义、解析后的命令路径与可执行文件字节；环境值只取摘要，不落明文。

    定义、命令解析结果或可执行文件内容任一变化都会得到不同的指纹，已有的信任随之失效。

    Args:
        definition: 原样定义（环境值是未展开的原文）。
        command: 命令的绝对路径；计算时解析符号链接。
        executable_sha256: 可执行文件内容的SHA-256。

    Returns:
        64 位小写十六进制的规范摘要。
    """

    return canonical_digest(
        {
            "spec_version": "harnessix.mcp-server-definition/v1",
            "server_id": definition.server_id,
            "command": definition.command,
            "resolved_command": str(command.resolve()),
            "executable_sha256": executable_sha256,
            "arguments": list(definition.arguments),
            "environment": {
                name: hashlib.sha256(value.encode()).hexdigest()
                for name, value in definition.environment
            },
        }
    )


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """JSON对象里出现重复字段时拒绝整个文件：否则后一个定义会悄悄覆盖前一个。

    Args:
        pairs: `json.loads`交来的一个对象的（键，值）对，按出现顺序。

    Returns:
        由这些键值对组成的字典。

    Raises:
        ValueError: 有重复键时抛出，`load_mcp_config`据此报`mcp_config_invalid_json`。
    """
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate key")
        value[key] = item
    return value


def _entry_problem(server_id: str, entry: object) -> str | None:
    """一个Server定义的第一个问题码；定义可用时为None。只看形状，不解析命令与环境。

    检查顺序：标识格式（`mcp_server_id_invalid`）；定义是对象（`mcp_server_entry_invalid`）；
    没有`url`且`type`缺省或为`stdio`（`mcp_remote_unsupported`）；没有多余的键
    （`mcp_server_field_unsupported`）；启动字段（见`_launch_fields_problem`）。

    Args:
        server_id: `mcpServers`里的键。
        entry: 对应的值。

    Returns:
        第一个问题码；定义可用时返回`None`。
    """
    if not _SERVER_ID.fullmatch(server_id):
        return "mcp_server_id_invalid"
    if not isinstance(entry, dict):
        return "mcp_server_entry_invalid"
    if "url" in entry or entry.get("type", "stdio") != "stdio":
        return "mcp_remote_unsupported"
    if set(entry) - _SERVER_KEYS:
        return "mcp_server_field_unsupported"
    return _launch_fields_problem(entry)


def _launch_fields_problem(entry: dict[str, object]) -> str | None:
    """启动字段的第一个问题码：`command`须是非空白文本，`args`须是文本列表，`env`须是
    变量名合规、值为文本的对象；`args`与`env`缺省时分别视为空列表与空对象。

    Args:
        entry: 一个Server定义对象。

    Returns:
        `mcp_command_missing`、`mcp_args_invalid`或`mcp_env_invalid`；都合格时返回`None`。
    """
    command = entry.get("command")
    arguments, environment = entry.get("args", []), entry.get("env", {})
    if not isinstance(command, str) or not command.strip():
        return "mcp_command_missing"
    if not isinstance(arguments, list) or not all(isinstance(item, str) for item in arguments):
        return "mcp_args_invalid"
    if not _is_environment_mapping(environment):
        return "mcp_env_invalid"
    return None


def _is_environment_mapping(environment: object) -> bool:
    """判断`env`是否是对象，且每个键都是合规的环境变量名（`_ENV_NAME`）、每个值都是文本。

    Args:
        environment: `env`的值。

    Returns:
        合格时返回真（空对象也合格），否则返回假。
    """
    return isinstance(environment, dict) and all(
        isinstance(name, str) and _ENV_NAME.fullmatch(name) is not None and isinstance(value, str)
        for name, value in environment.items()
    )


def _expand(value: str, environ: Mapping[str, str], references: set[str]) -> str:
    """把`${NAME}`换成环境里的值，并把引用到的变量名记入references；变量不存在时抛KeyError。

    Args:
        value: 含引用的原文。
        environ: 用户环境。
        references: 收集引用变量名的集合，就地修改。

    Returns:
        替换后的文本；替换结果不再展开。

    Raises:
        KeyError: 引用的变量不在`environ`里，异常参数是变量名。
    """

    def substitute(match: re.Match[str]) -> str:
        """返回一处引用对应的环境变量值，并记下变量名。

        Args:
            match: `_REFERENCE`的一次匹配。

        Returns:
            环境变量的值。

        Raises:
            KeyError: 变量不在`environ`里。
        """
        name = match.group(1)
        references.add(name)
        return environ[name]

    return _REFERENCE.sub(substitute, value)


def _resolve_command(command: str, environ: Mapping[str, str]) -> Path | None:
    """命令的绝对路径：绝对路径须是可执行文件，命令名在PATH里查找；相对路径与找不到时为None。

    Args:
        command: 展开`${NAME}`后的命令；开头的`~`会展开为主目录。
        environ: 用户环境，只使用其中的`PATH`（缺失时视为空，命令名查不到）。

    Returns:
        命令的绝对路径（不解析符号链接）；含路径分隔符的相对路径、不可执行或找不到时返回`None`。
    """
    candidate = Path(command).expanduser()
    if candidate.is_absolute():
        found = str(candidate) if os.access(candidate, os.X_OK) and candidate.is_file() else None
    elif os.sep in command or (os.altsep is not None and os.altsep in command):
        # 相对路径会随工作区变化，信任无法绑定到固定程序。
        return None
    else:
        found = shutil.which(command, path=environ.get("PATH", ""))
    # 启动沿用原路径（npx等通常是符号链接）；指纹按链接指向的真实文件计算。
    return Path(found).absolute() if found else None


def _file_digest(path: Path) -> str | None:
    """按 1 MiB分块计算文件内容的SHA-256。

    Args:
        path: 已解析符号链接的可执行文件路径。

    Returns:
        64 位小写十六进制摘要；文件超过 512 MiB或读取出现`OSError`时返回`None`。
    """
    try:
        if path.stat().st_size > _MAX_EXECUTABLE_BYTES:
            return None
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None
