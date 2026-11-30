"""MCP工具接入：定义版本化数据合同及其跨字段一致性校验。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Self

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from harnessix.execution.contracts import ExecutionContract, canonical_digest
from harnessix.execution.public_tool_contracts import McpToolCallOutput as McpToolCallOutput
from harnessix.tools.contracts import Revision

MCP_PROTOCOL_VERSION = "2026-07-28"
# 连接目标的传输方式。
McpTransportKind = Literal["container_stdio", "host_stdio", "in_process", "streamable_http"]
# 连接状态机：connecting成功后是connected；connected发现服务端目录变化时转为schema_changed；
# 活动状态都可以转为failed；connected、schema_changed、failed可以closed；failed、closed、
# schema_changed可以重新connecting。
McpConnectionState = Literal[
    "connecting",
    "connected",
    "schema_changed",
    "failed",
    "closed",
]


# 一个MCP服务端在一次目录捕获时的身份，由目录捕获写入McpCatalogSnapshot。
# server_id、transport与target_sha256来自宿主的配置；协议版本、名称、版本与能力摘要是服务端自报的，
# 不作信任依据，只让目录摘要随它们变化。
class McpServerIdentity(ExecutionContract):
    spec_version: Literal["harnessix.mcp-server-identity/v1"] = "harnessix.mcp-server-identity/v1"
    server_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,255}$")
    transport: McpTransportKind
    target_sha256: Revision
    protocol_version: str = Field(min_length=1, max_length=64)
    reported_name: str | None = Field(default=None, max_length=256)
    reported_version: str | None = Field(default=None, max_length=128)
    capabilities_sha256: Revision


# 目录里一个Tool的冻结定义：服务端的原名（raw_name）、提供给模型的唯一名称（model_name）、输入与
# 输出Schema、Annotation，以及服务端原始定义的摘要（definition_sha256）。由目录捕获产生。
# tool_sha256是除自身之外全部字段的规范摘要，由校验器核对；计划与执行凭它发现Tool定义的变化。
class McpToolSnapshot(ExecutionContract):
    spec_version: Literal["harnessix.mcp-tool-snapshot/v1"] = "harnessix.mcp-tool-snapshot/v1"
    raw_name: str = Field(min_length=1, max_length=256)
    model_name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,255}$")
    title: str | None = Field(default=None, max_length=1024)
    description: str | None = Field(default=None, max_length=16384)
    input_schema: dict[str, JsonValue]
    output_schema: dict[str, JsonValue] | None = None
    annotations: dict[str, JsonValue] = Field(default_factory=dict, max_length=64)
    definition_sha256: Revision
    tool_sha256: Revision

    @model_validator(mode="after")
    def valid_digest(self) -> Self:
        """`tool_sha256`必须等于其余字段的规范摘要。"""
        if self.tool_sha256 != mcp_tool_snapshot_digest(self):
            raise ValueError("MCP Tool快照摘要不一致")
        return self


def mcp_tool_snapshot_digest(tool: McpToolSnapshot) -> str:
    """Tool快照的摘要：除`tool_sha256`之外全部字段的规范JSON摘要。"""
    return canonical_digest(tool.model_dump(mode="json", exclude={"tool_sha256"}, warnings="error"))


# 一个服务端在某一代（generation）的完整Tool目录，不可变。连接在建立时和每次调用前各捕获一份，
# 由SQLiteMcpStore入库。catalog_sha256只覆盖服务端身份与Tool列表，不含代次与捕获时间：内容相同的
# 两次捕获摘要相同。校验器要求Tool按原名升序、原名与模型名各不重复、摘要与内容一致。
class McpCatalogSnapshot(ExecutionContract):
    spec_version: Literal["harnessix.mcp-catalog-snapshot/v1"] = "harnessix.mcp-catalog-snapshot/v1"
    server: McpServerIdentity
    generation: int = Field(ge=1)
    captured_at: AwareDatetime
    tools: tuple[McpToolSnapshot, ...] = Field(max_length=2048)
    catalog_sha256: Revision

    @model_validator(mode="after")
    def canonical_catalog(self) -> Self:
        """Tool按原名升序、原名与模型名各不重复，且`catalog_sha256`与内容一致。"""
        raw_names = [tool.raw_name for tool in self.tools]
        model_names = [tool.model_name for tool in self.tools]
        if (
            raw_names != sorted(raw_names)
            or len(set(raw_names)) != len(raw_names)
            or len(set(model_names)) != len(model_names)
            or self.catalog_sha256 != mcp_catalog_snapshot_digest(self)
        ):
            raise ValueError("MCP目录快照不规范")
        return self


def mcp_catalog_snapshot_digest(snapshot: McpCatalogSnapshot) -> str:
    """目录的摘要：只覆盖服务端身份与Tool列表，不含代次与捕获时间。"""
    return canonical_digest(
        {
            "server": snapshot.server.model_dump(mode="json", warnings="error"),
            "tools": [tool.model_dump(mode="json", warnings="error") for tool in snapshot.tools],
        }
    )


# 连接状态的一次迁移，由SQLiteMcpStore在迁移的事务内写入，按服务端形成Hash链：sequence从1起连续，
# previous_digest指向上一条事件，digest覆盖除自身之外的全部字段。
# 校验器：首条事件没有前序摘要；connected必须带目录摘要；failed与schema_changed必须带错误码，其余
# 状态不得带；digest与内容一致。
class McpConnectionEvent(ExecutionContract):
    spec_version: Literal["harnessix.mcp-connection-event/v1"] = "harnessix.mcp-connection-event/v1"
    server_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,255}$")
    sequence: int = Field(ge=1)
    from_state: McpConnectionState | None
    to_state: McpConnectionState
    catalog_sha256: Revision | None = None
    error_code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,127}$")
    previous_digest: Revision | None = None
    occurred_at: AwareDatetime
    digest: Revision

    @model_validator(mode="after")
    def valid_event(self) -> Self:
        """核对前序摘要、目录摘要与错误码同序号、目标状态的搭配，以及`digest`与内容一致。"""
        if (self.sequence == 1) != (self.previous_digest is None):
            raise ValueError("MCP连接事件前序摘要无效")
        if self.to_state == "connected" and self.catalog_sha256 is None:
            raise ValueError("MCP已连接事件缺少目录摘要")
        if self.to_state in {"failed", "schema_changed"} and self.error_code is None:
            raise ValueError("MCP失败事件缺少错误码")
        if self.to_state not in {"failed", "schema_changed"} and self.error_code is not None:
            raise ValueError("MCP非失败事件不能携带错误码")
        if self.digest != mcp_connection_event_digest(self):
            raise ValueError("MCP连接事件摘要不一致")
        return self


def mcp_connection_event_digest(event: McpConnectionEvent) -> str:
    """事件的摘要：除`digest`之外全部字段的规范JSON摘要。"""
    return canonical_digest(event.model_dump(mode="json", exclude={"digest"}, warnings="error"))


def build_mcp_connection_event(
    *,
    server_id: str,
    sequence: int,
    from_state: McpConnectionState | None,
    to_state: McpConnectionState,
    previous_digest: str | None,
    occurred_at: datetime,
    catalog_sha256: str | None = None,
    error_code: str | None = None,
) -> McpConnectionEvent:
    """构造一条连接事件并填入它的摘要；字段不满足事件合同时抛出pydantic的`ValidationError`。"""
    candidate = McpConnectionEvent.model_construct(
        _fields_set=None,
        server_id=server_id,
        sequence=sequence,
        from_state=from_state,
        to_state=to_state,
        catalog_sha256=catalog_sha256,
        error_code=error_code,
        previous_digest=previous_digest,
        occurred_at=occurred_at,
        digest="0" * 64,
    )
    return McpConnectionEvent(
        **candidate.model_dump(exclude={"digest"}),
        digest=mcp_connection_event_digest(candidate),
    )


# 一个服务端连接的当前投影：状态、事件序号、所引用目录的代次与摘要、最后一条事件的摘要、错误码。
# 由SQLiteMcpStore随事件在同一事务里更新，读取时与事件链和目录交叉核对。
# 校验器：generation为0当且仅当没有目录；connected必须有目录；错误码只在failed与schema_changed出现。
class McpConnectionSnapshot(ExecutionContract):
    spec_version: Literal["harnessix.mcp-connection-snapshot/v1"] = (
        "harnessix.mcp-connection-snapshot/v1"
    )
    server_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,255}$")
    state: McpConnectionState
    sequence: int = Field(ge=1)
    generation: int = Field(ge=0)
    catalog_sha256: Revision | None = None
    last_event_digest: Revision
    error_code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,127}$")
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def consistent_state(self) -> Self:
        """核对目录代次与目录摘要同有同无，以及目录、错误码同状态的搭配。"""
        if (self.generation == 0) != (self.catalog_sha256 is None):
            raise ValueError("MCP连接快照目录代次不一致")
        if self.state == "connected" and self.catalog_sha256 is None:
            raise ValueError("MCP已连接快照缺少目录")
        if self.state in {"failed", "schema_changed"} and self.error_code is None:
            raise ValueError("MCP失败快照缺少错误码")
        if self.state not in {"failed", "schema_changed"} and self.error_code is not None:
            raise ValueError("MCP非失败快照不能携带错误码")
        return self
