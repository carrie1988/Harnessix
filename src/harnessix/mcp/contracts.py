"""MCP工具接入：定义版本化数据合同及其跨字段一致性校验。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Self

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from harnessix.execution.contracts import ExecutionContract, canonical_digest
from harnessix.execution.public_tool_contracts import McpToolCallOutput as McpToolCallOutput
from harnessix.tools.contracts import Revision

# 研究与合同所针对的MCP规范版本；只作为导出常量，运行时不要求协商结果等于它（`_capture_catalog`
# 原样保存SDK协商出的版本，见`docs/modules/mcp.md`）。
MCP_PROTOCOL_VERSION = "2026-07-28"
# 连接目标的传输方式：`container_stdio`（强Container里的stdio进程）、`host_stdio`（本机stdio
# 进程）、`in_process`（宿主进程内的Server对象）、`streamable_http`（只是合同枚举，没有实现）。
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
    # 合同版本标识，固定为v1。
    spec_version: Literal["harnessix.mcp-server-identity/v1"] = "harnessix.mcp-server-identity/v1"
    # 宿主配置的服务端标识，ASCII字母开头，最长 256 个字符。
    server_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,255}$")
    # 目标的传输方式。
    transport: McpTransportKind
    # 目标定义的摘要（`McpClientTarget.target_sha256`）；目标的启动命令或实现变化时随之变化。
    target_sha256: Revision
    # SDK握手协商出的协议版本，1 到 64 个字符。
    protocol_version: str = Field(min_length=1, max_length=64)
    # 服务端自报的名称，最长 256 个字符；没有报告时为`None`。
    reported_name: str | None = Field(default=None, max_length=256)
    # 服务端自报的版本，最长 128 个字符；没有报告时为`None`。
    reported_version: str | None = Field(default=None, max_length=128)
    # 服务端自报能力对象（有界JSON）的规范摘要；没有报告能力时是空对象的摘要。
    capabilities_sha256: Revision


# 目录里一个Tool的冻结定义：服务端的原名（raw_name）、提供给模型的唯一名称（model_name）、输入与
# 输出Schema、Annotation，以及服务端原始定义的摘要（definition_sha256）。由目录捕获产生。
# tool_sha256是除自身之外全部字段的规范摘要，由校验器核对；计划与执行凭它发现Tool定义的变化。
class McpToolSnapshot(ExecutionContract):
    # 合同版本标识，固定为v1。
    spec_version: Literal["harnessix.mcp-tool-snapshot/v1"] = "harnessix.mcp-tool-snapshot/v1"
    # Tool在服务端的原名，1 到 256 个字符；调用服务端时使用。
    raw_name: str = Field(min_length=1, max_length=256)
    # 提供给模型的唯一名称，形如`mcp__<server>__<tool>`，ASCII字母开头，最长 256 个字符。
    model_name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,255}$")
    # 服务端给出的标题，最长 1024 个字符；没有时为`None`。
    title: str | None = Field(default=None, max_length=1024)
    # 服务端给出的描述，最长 16384 个字符；没有时为`None`。不可信，只供展示与选择。
    description: str | None = Field(default=None, max_length=16384)
    # 经`validate_mcp_input_schema`校验并规范化的输入JSON Schema。
    input_schema: dict[str, JsonValue]
    # 经同样校验的输出JSON Schema；服务端没有声明或声明的不合规时为`None`，此时不校验结构化输出
    # （ADR 0127第3版）。
    output_schema: dict[str, JsonValue] | None = None
    # 服务端自报的Annotation（规范化JSON对象），最多 64 个键；不作为宿主风险判断的依据。
    annotations: dict[str, JsonValue] = Field(default_factory=dict, max_length=64)
    # 服务端原始Tool定义的规范JSON字节的SHA-256。
    definition_sha256: Revision
    # 除本字段之外全部字段的规范JSON摘要，由`valid_digest`核对。
    tool_sha256: Revision

    @model_validator(mode="after")
    def valid_digest(self) -> Self:
        """`tool_sha256`必须等于其余字段的规范摘要，否则以“MCP Tool快照摘要不一致”拒绝。"""
        if self.tool_sha256 != mcp_tool_snapshot_digest(self):
            raise ValueError("MCP Tool快照摘要不一致")
        return self


def mcp_tool_snapshot_digest(tool: McpToolSnapshot) -> str:
    """Tool快照的摘要：除`tool_sha256`之外全部字段的规范JSON摘要。

    Args:
        tool: Tool快照；可以是`tool_sha256`尚为占位值的候选对象。

    Returns:
        64 位小写十六进制的SHA-256摘要。
    """
    return canonical_digest(tool.model_dump(mode="json", exclude={"tool_sha256"}, warnings="error"))


# 一个服务端在某一代（generation）的完整Tool目录，不可变。连接在建立时和每次调用前各捕获一份，
# 由SQLiteMcpStore入库。catalog_sha256只覆盖服务端身份与Tool列表，不含代次与捕获时间：内容相同的
# 两次捕获摘要相同。校验器要求Tool按原名升序、原名与模型名各不重复、摘要与内容一致。
class McpCatalogSnapshot(ExecutionContract):
    # 合同版本标识，固定为v1。
    spec_version: Literal["harnessix.mcp-catalog-snapshot/v1"] = "harnessix.mcp-catalog-snapshot/v1"
    # 捕获时的服务端身份。
    server: McpServerIdentity
    # 该服务端的目录代次，从 1 起，每次入库加 1；不计入`catalog_sha256`。
    generation: int = Field(ge=1)
    # 捕获完成的时刻（带时区）；不计入`catalog_sha256`。
    captured_at: AwareDatetime
    # 全部Tool快照，按原名升序，最多 2048 个。
    tools: tuple[McpToolSnapshot, ...] = Field(max_length=2048)
    # 服务端身份与Tool列表的规范JSON摘要；计划用它绑定目录。
    catalog_sha256: Revision

    @model_validator(mode="after")
    def canonical_catalog(self) -> Self:
        """Tool按原名升序、原名与模型名各不重复，且`catalog_sha256`与内容一致。

        任何一项不满足时以“MCP目录快照不规范”拒绝。
        """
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
    """目录的摘要：只覆盖服务端身份与Tool列表，不含代次与捕获时间。

    排除代次与捕获时间，使服务端没有变化时，调用前重新捕获的目录与计划绑定的摘要相同。

    Args:
        snapshot: 目录快照；可以是`catalog_sha256`尚为占位值的候选对象。

    Returns:
        64 位小写十六进制的SHA-256摘要。
    """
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
    # 合同版本标识，固定为v1。
    spec_version: Literal["harnessix.mcp-connection-event/v1"] = "harnessix.mcp-connection-event/v1"
    # 事件所属的服务端标识；每个服务端一条Hash链。
    server_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,255}$")
    # 链内序号，从 1 起连续递增。
    sequence: int = Field(ge=1)
    # 迁移前的状态；第 1 条事件为`None`。
    from_state: McpConnectionState | None
    # 迁移后的状态。
    to_state: McpConnectionState
    # 迁移后连接引用的目录摘要；还没有目录时为`None`，`connected`时必须有。
    catalog_sha256: Revision | None = None
    # 错误码，小写字母开头，最长 128 个字符；只有`failed`与`schema_changed`带，其余为`None`。
    error_code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,127}$")
    # 上一条事件的`digest`；第 1 条为`None`。
    previous_digest: Revision | None = None
    # 迁移时刻（带时区）。
    occurred_at: AwareDatetime
    # 除本字段之外全部字段的规范JSON摘要。
    digest: Revision

    @model_validator(mode="after")
    def valid_event(self) -> Self:
        """核对前序摘要、目录摘要与错误码同序号、目标状态的搭配，以及`digest`与内容一致。

        不满足时的错误消息依次为“MCP连接事件前序摘要无效”“MCP已连接事件缺少目录摘要”
        “MCP失败事件缺少错误码”“MCP非失败事件不能携带错误码”“MCP连接事件摘要不一致”。
        """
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
    """事件的摘要：除`digest`之外全部字段的规范JSON摘要。

    Args:
        event: 连接事件；可以是`digest`尚为占位值的候选对象。

    Returns:
        64 位小写十六进制的SHA-256摘要。
    """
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
    """构造一条连接事件并填入它的摘要；字段不满足事件合同时抛出pydantic的`ValidationError`。

    Args:
        server_id: 服务端标识。
        sequence: 链内序号，从 1 起。
        from_state: 迁移前的状态；`sequence`为 1 时为`None`。
        to_state: 迁移后的状态。
        previous_digest: 上一条事件的摘要；`sequence`为 1 时必须为`None`。
        occurred_at: 迁移时刻，必须带时区。
        catalog_sha256: 迁移后引用的目录摘要；没有目录时为`None`。
        error_code: `failed`与`schema_changed`时的错误码；其他目标状态必须为`None`。

    Returns:
        已填入`digest`并通过合同校验的事件。

    Raises:
        pydantic.ValidationError: 字段格式或搭配不满足`McpConnectionEvent`的校验规则时抛出。
    """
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
    # 合同版本标识，固定为v1。
    spec_version: Literal["harnessix.mcp-connection-snapshot/v1"] = (
        "harnessix.mcp-connection-snapshot/v1"
    )
    # 服务端标识。
    server_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,255}$")
    # 当前状态。
    state: McpConnectionState
    # 最后一条事件的序号，等于事件链长度。
    sequence: int = Field(ge=1)
    # 当前引用的目录代次；0 表示还没有目录。
    generation: int = Field(ge=0)
    # 当前引用的目录摘要；`generation`为 0 时为`None`。
    catalog_sha256: Revision | None = None
    # 最后一条事件的`digest`。
    last_event_digest: Revision
    # `failed`与`schema_changed`时的错误码；其他状态为`None`。
    error_code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,127}$")
    # 最后一次迁移的时刻（带时区）。
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def consistent_state(self) -> Self:
        """核对目录代次与目录摘要同有同无，以及目录、错误码同状态的搭配。

        不满足时的错误消息依次为“MCP连接快照目录代次不一致”“MCP已连接快照缺少目录”
        “MCP失败快照缺少错误码”“MCP非失败快照不能携带错误码”。
        """
        if (self.generation == 0) != (self.catalog_sha256 is None):
            raise ValueError("MCP连接快照目录代次不一致")
        if self.state == "connected" and self.catalog_sha256 is None:
            raise ValueError("MCP已连接快照缺少目录")
        if self.state in {"failed", "schema_changed"} and self.error_code is None:
            raise ValueError("MCP失败快照缺少错误码")
        if self.state not in {"failed", "schema_changed"} and self.error_code is not None:
            raise ValueError("MCP非失败快照不能携带错误码")
        return self
