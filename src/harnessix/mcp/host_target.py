"""本机stdio MCP目标（ADR 0127）：以用户本人权限启动，只接受已解析的绝对命令与最小环境。"""

from __future__ import annotations

import os
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path

from mcp import Client, StdioServerParameters, stdio_client

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import canonical_digest
from harnessix.mcp.contracts import McpTransportKind
from harnessix.mcp.runtime import (
    DEFAULT_MCP_CALL_TIMEOUT_SECONDS,
    DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS,
    _validate_server_id,
    _validate_timeout,
)


@dataclass(frozen=True, slots=True)
class McpHostStdioTarget:
    """用户已信任的本机Server；目标摘要即信任指纹，定义变化后不能复用旧目录与绑定。

    产品里由`product_actions.mcp_composition.mcp_host_target`按已解析的配置创建；服务端进程以
    用户本人权限运行，不在Sandbox里。`environment`与`secret_values`不出现在`repr`里，防止秘密值
    进入日志。

    Attributes:
        server_id: 宿主配置的服务端标识，格式同`McpContainerStdioTarget.server_id`。
        command: 已解析的可执行文件绝对路径。
        arguments: 传给命令的参数，按原样传递。
        working_directory: 服务端进程的工作目录，绝对路径；产品里固定为工作区根。
        definition_sha256: 配置定义的信任指纹，长度必须是 64 个字符；定义变化时随之变化。
        environment: 服务端进程的完整环境变量（最小环境加配置声明的变量）。
        secret_values: 配置里声明的秘密值明文，用于抹去调用结果里的回显；空字符串被忽略。
        startup_timeout_seconds: 建立连接与首次目录发现各自的时限，单位秒，0.1 到 3600。
        call_timeout_seconds: 单次Tool调用与调用前目录刷新的时限，单位秒，0.1 到 3600。
        transport: 传输方式，固定为`host_stdio`。
    """

    server_id: str
    command: Path
    arguments: tuple[str, ...]
    working_directory: Path
    definition_sha256: str
    environment: Mapping[str, str] = field(repr=False)
    secret_values: tuple[str, ...] = field(default=(), repr=False)
    startup_timeout_seconds: float = DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS
    call_timeout_seconds: float = DEFAULT_MCP_CALL_TIMEOUT_SECONDS
    transport: McpTransportKind = "host_stdio"

    def __post_init__(self) -> None:
        """校验服务端标识、命令与工作目录、信任指纹和两个时限。

        Raises:
            KernelError: 服务端标识不合规时为`mcp_server_id_invalid`；命令或工作目录不是绝对路径、
                或信任指纹长度不是 64 时为`mcp_target_invalid`；时限超出范围时为
                `mcp_startup_timeout_invalid`或`mcp_call_timeout_invalid`。
        """
        _validate_server_id(self.server_id)
        if not self.command.is_absolute() or not self.working_directory.is_absolute():
            raise KernelError("mcp_target_invalid", "MCP本机命令与工作目录必须是绝对路径")
        if len(self.definition_sha256) != 64:
            raise KernelError("mcp_target_invalid", "MCP本机定义摘要无效")
        _validate_timeout(self.startup_timeout_seconds, "mcp_startup_timeout_invalid")
        _validate_timeout(self.call_timeout_seconds, "mcp_call_timeout_invalid")

    @property
    def target_sha256(self) -> str:
        """目标摘要：由服务端标识与配置定义的摘要构成，配置有变化即不同。"""
        return canonical_digest(
            {
                "kind": self.transport,
                "server_id": self.server_id,
                "definition": self.definition_sha256,
            }
        )

    @property
    def sandbox_profile_digest(self) -> None:
        """本机目标不在Sandbox里运行，恒为`None`。"""
        return None

    @property
    def sandbox_network(self) -> None:
        """本机目标不在Sandbox里运行，恒为`None`。"""
        return None

    def build_client(self, stack: AsyncExitStack) -> Client:
        """以配置的绝对命令、参数、工作目录与给定的环境经stdio启动服务端。

        Args:
            stack: 连接的退出栈；本方法把打开的`os.devnull`登记在上面，随连接关闭。

        Returns:
            尚未进入上下文的MCP Client；进入上下文时才启动子进程。读超时等于
            `call_timeout_seconds`，不使用客户端缓存。
        """
        # Server的stderr常含调试信息，可能带出配置值；丢弃而不转给终端或日志。
        stderr = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
        parameters = StdioServerParameters(
            command=str(self.command),
            args=list(self.arguments),
            env=dict(self.environment),
            cwd=self.working_directory,
        )
        return Client(
            stdio_client(parameters, errlog=stderr),
            mode="auto",
            read_timeout_seconds=self.call_timeout_seconds,
            cache=None,
        )

    async def cleanup(self) -> None:
        """没有额外的资源需要清理。"""
        # SDK退出stdio上下文时已终止子进程（Windows经Job Object回收进程树）。
        return None

    def redaction_values(self) -> tuple[bytes, ...]:
        """配置里声明的秘密值（UTF-8字节），用来抹去调用结果里的回显。

        Returns:
            每个非空秘密值的UTF-8字节；没有声明时为空元组。
        """
        return tuple(value.encode() for value in self.secret_values if value)
