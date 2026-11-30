"""MCP客户端目标的统一接口：容器、本机stdio与进程内目标都满足它。"""

from __future__ import annotations

from contextlib import AsyncExitStack
from typing import Protocol

from mcp import Client

from harnessix.mcp.contracts import McpTransportKind


class McpClientTarget(Protocol):
    """各目标都是不可变的：成员只读，属性或冻结字段均可满足。"""

    @property
    def server_id(self) -> str:
        """宿主配置的服务端标识。"""
        ...

    @property
    def transport(self) -> McpTransportKind:
        """传输方式。"""
        ...

    @property
    def target_sha256(self) -> str:
        """目标定义的摘要；定义有任何变化摘要即不同，旧目录与绑定不能沿用。"""
        ...

    @property
    def startup_timeout_seconds(self) -> float:
        """建立连接与首次目录发现各自的时限（秒）。"""
        ...

    @property
    def call_timeout_seconds(self) -> float:
        """单次Tool调用的时限（秒）；调用前的目录刷新也用它。"""
        ...

    @property
    def sandbox_profile_digest(self) -> str | None:
        """服务端所在Sandbox的Profile摘要；不在Sandbox里运行的目标为`None`。"""
        ...

    @property
    def sandbox_network(self) -> str | None:
        """Sandbox的网络模式；不在Sandbox里运行的目标为`None`。"""
        ...

    def build_client(self, stack: AsyncExitStack) -> Client:
        """构造尚未连接的MCP Client；须随Client一起释放的资源登记到`stack`上。"""
        ...

    async def cleanup(self) -> None:
        """连接关闭之后清理目标自己的外部资源（如容器）；没有时什么都不做。"""
        ...

    def redaction_values(self) -> tuple[bytes, ...]:
        """必须从调用结果里抹去的秘密值。"""
        ...
