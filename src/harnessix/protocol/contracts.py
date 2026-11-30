"""公共Agent Protocol的线上数据合同：JSON-RPC Envelope、握手、各方法的参数与结果、公开事件。

这里的模型就是协议本身：字段、取值范围与跨字段校验都进入生成的JSON Schema，改动即协议变更。
线上JSON使用camelCase，Python端使用snake_case（见`ProtocolModel`）。客户端（SDK、终端界面）与
App Server两端都只依赖本模块，不依赖对方的实现。

本模块不负责：把内部领域模型投影成公开视图（见`projection`）、帧的编解码（见`codec`）、
命令的幂等账本（见`requests`）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    StrictInt,
    StrictStr,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.alias_generators import to_camel

# 握手时双方必须一致的协议版本；不一致时`initialize`以`unsupported_protocol_version`拒绝。
# "1.0"等旧版本只保留Schema用于识别历史数据，服务端不再接受；SDK不自动回退到旧版本。
AGENT_PROTOCOL_VERSION: Literal["2.0"] = "2.0"
# JSON数值按IEEE 754双精度能精确表示的最大整数；整数型JSON-RPC id不得超出正负这个值。
MAX_SAFE_JSON_INTEGER = (1 << 53) - 1
# 单个文本字段（提示词、补充说明、Item正文、一条增量）的上限，单位是Unicode字符数：1000000个字符。
MAX_PROTOCOL_TEXT_CHARS = 1_000_000
# 入站JSON里单个对象的字段数、单个字段名的长度（Unicode字符数）与单个数组的长度的上限：8192；
# `codec`与SDK的Response解码共用。它也是错误字段路径里整数下标的上限。
MAX_PROTOCOL_COLLECTION = 8192


class ProtocolModel(BaseModel):
    """公共协议模型；线上JSON固定camelCase，Python端使用snake_case。"""

    model_config = ConfigDict(
        alias_generator=to_camel,
        extra="forbid",
        frozen=True,
        populate_by_name=True,
        serialize_by_alias=True,
        strict=True,
    )


# JSON-RPC请求身份：1到128字符的字符串，或安全整数范围内的整数；严格类型，不接受布尔值与浮点数。
type JsonRpcId = (
    Annotated[
        StrictStr,
        Field(min_length=1, max_length=128),
    ]
    | Annotated[
        StrictInt,
        Field(ge=-MAX_SAFE_JSON_INTEGER, le=MAX_SAFE_JSON_INTEGER),
    ]
)


# JSON-RPC 2.0请求Envelope：客户端发给App Server，每个请求恰有一个同id的Response。
# params在这一层只限定为JSON对象（最多256个字段），具体合同由App Server按method再校验。
class JsonRpcRequest(ProtocolModel):
    # JSON-RPC版本标记，只能是"2.0"。
    jsonrpc: Literal["2.0"] = "2.0"
    # 请求身份；App Server回复的Response带同一个`id`，客户端据此把Response与请求配对。
    id: JsonRpcId
    # 方法名，1到128字符；方法是否存在由App Server按握手公开的方法表判断，不存在时返回-32601。
    method: str = Field(min_length=1, max_length=128)
    # 方法参数，必须是JSON对象（最多256个字段）；省略时是空对象。
    params: dict[str, JsonValue] = Field(default_factory=dict, max_length=256)


# 不带id、没有Response的Envelope。客户端只用它发送`notifications/initialized`确认握手；
# App Server对其他方法名的通知既不响应也不报错。
class JsonRpcNotification(ProtocolModel):
    # JSON-RPC版本标记，只能是"2.0"。
    jsonrpc: Literal["2.0"] = "2.0"
    # 通知的方法名，1到128字符。
    method: str = Field(min_length=1, max_length=128)
    # 通知参数，必须是JSON对象（最多256个字段）；省略时是空对象。
    params: dict[str, JsonValue] = Field(default_factory=dict, max_length=256)


# 错误Response里的机器可读部分：由App Server生成，SDK据此构造`AgentSDKError`。
# code是稳定标识，调用方按它分支；retryable表示原样重试是否可能成功；
# path指出参数校验失败的字段位置，最多64段，校验器另限定每段的长度与下标范围。
class JsonRpcErrorData(ProtocolModel):
    # 稳定的错误标识（例如`invalid_params`、`idempotency_conflict`），1到128字符。
    code: str = Field(min_length=1, max_length=128)
    # 为真表示调用方原样重发同一请求可能成功；默认假。
    retryable: bool = False
    # 参数校验失败时出错字段的路径：字符串段是字段名，整数段是数组下标；其他错误为空元组。
    path: tuple[str | int, ...] = Field(default_factory=tuple, max_length=64)
    # 预留的事件续读位置（非负整数）；App Server当前构造错误时不填写，始终为`None`。
    cursor: int | None = Field(default=None, ge=0, strict=True)

    @field_validator("path")
    @classmethod
    def bounded_path(cls, value: tuple[str | int, ...]) -> tuple[str | int, ...]:
        """路径各段：字符串1到128字符，整数下标不超过MAX_PROTOCOL_COLLECTION，不接受布尔值。"""
        for part in value:
            if isinstance(part, bool):
                raise ValueError("错误字段路径不能包含布尔值")
            if isinstance(part, str) and (not part or len(part) > 128):
                raise ValueError("错误字段路径字符串长度无效")
            if isinstance(part, int) and not 0 <= part <= MAX_PROTOCOL_COLLECTION:
                raise ValueError("错误字段路径下标越界")
        return value


# JSON-RPC错误对象。code是数值错误码：-32700无法解析、-32600不是合法请求、-32601方法不存在、
# -32602参数无效、-32603内部错误；-32010业务失败或公开数据保护拒绝、-32011幂等冲突、
# -32012连接尚未初始化、-32015服务端正在关闭。message是可以展示的文案，稳定标识在data.code。
class JsonRpcError(ProtocolModel):
    # JSON-RPC数值错误码，取值见类注释；范围是有符号16位整数。
    code: int = Field(ge=-32768, le=32767, strict=True)
    # 可以直接展示给用户的错误文案，1到512字符；调用方不得按它分支。
    message: str = Field(min_length=1, max_length=512)
    # 机器可读的错误详情，见`JsonRpcErrorData`。
    data: JsonRpcErrorData


# 成功Response：id与请求相同，result是该方法结果合同序列化后的JSON。
class JsonRpcSuccessResponse(ProtocolModel):
    # JSON-RPC版本标记，只能是"2.0"。
    jsonrpc: Literal["2.0"] = "2.0"
    # 与所回应请求相同的`id`。
    id: JsonRpcId
    # 该方法结果合同（例如`ThreadResult`）按camelCase序列化后的JSON值。
    result: JsonValue


# 失败Response。id为null表示服务端给不出可信的请求身份：帧无法解析、id未通过公开数据保护，
# 或连接正在关闭。
class JsonRpcErrorResponse(ProtocolModel):
    # JSON-RPC版本标记，只能是"2.0"。
    jsonrpc: Literal["2.0"] = "2.0"
    # 所回应请求的`id`；为`None`的情形见类注释。
    id: JsonRpcId | None
    # 错误对象，见`JsonRpcError`。
    error: JsonRpcError


# 客户端自报的名称与版本，握手时随InitializeParams提交；name限定为字母或数字开头的短标识。
class ClientInfo(ProtocolModel):
    # 客户端名称：首字符是字母或数字，其后最多63个字母、数字、`_`、`.`或`-`；只作标识，不用于授权，
    # 不持久化。
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
    # 客户端版本文本，1到64字符；服务端不按它选择兼容行为。
    version: str = Field(min_length=1, max_length=64)


# 连接级资源上限。客户端在握手时提出期望值，服务端逐字段取双方较小者作为生效值，
# 在`InitializeResult`里返回。
# 生效值在stdio传输里的约束方式：`max_message_bytes`约束握手之后每一帧的入站解码与出站检查；
# `max_pending_requests`在握手完成后用来建立并发信号量，限制同时处理的请求数；
# `max_outbound_messages`限制出站队列里排队的帧数（队列的物理容量在握手前按服务端配置值建立，
# 握手后按生效值限制排队）；`max_replay_events`由客户端（SDK、终端界面）用来限制自己请求的`limit`，
# 服务端按请求的`limit`执行。
class ProtocolLimits(ProtocolModel):
    # 单帧（一行JSON）的最大字节数，请求与响应共用。
    max_message_bytes: int = Field(default=1_048_576, ge=4096, le=8_388_608, strict=True)
    # 同一连接上同时处理中的请求数上限。
    max_pending_requests: int = Field(default=64, ge=1, le=1024, strict=True)
    # 服务端排队等待写出的响应帧数上限。
    max_outbound_messages: int = Field(default=256, ge=8, le=4096, strict=True)
    # events/replay与events/next单页的事件条数上限；SDK在发送请求前按它核对limit。
    max_replay_events: int = Field(default=256, ge=1, le=1000, strict=True)


# 客户端在握手时声明自己能处理的可选内容。握手只读取三项增量开关：item_deltas（正文增量）、
# reasoning_deltas（思考预览）、generation_progress（生成进度）；后两项只有同时开启item_deltas
# 才生效。其余字段不改变服务端行为。
class ClientCapabilities(ProtocolModel):
    # 为真时`events/next`除持久事件外还返回实时正文增量；默认假。
    item_deltas: bool = False
    # 为真且`item_deltas`也为真时，实时增量里包含思考预览；默认假。
    reasoning_deltas: bool = False
    # 为真且`item_deltas`也为真时，实时增量里包含生成进度；默认假。
    generation_progress: bool = False
    # 声明客户端能处理服务端发起的请求；服务端当前不发起请求，不读取本字段。
    server_requests: bool = True
    # 声明客户端会分页读取Artifact；服务端是否公开`artifact/read`只取决于是否装配了Artifact读取，
    # 不读取本字段。
    artifact_pages: bool = True
    # 声明客户端会使用事件Replay；服务端始终开放Replay，不读取本字段。
    replay: bool = True
    # 声明客户端会忽略不认识的通知方法；服务端当前不推送通知，不读取本字段。
    ignored_notification_methods: bool = True


# initialize请求的参数。protocol_version必须等于AGENT_PROTOCOL_VERSION。
# client_instance_id是客户端自己保存的身份：命令的幂等账本按（client_instance_id，request_id）
# 记账，重新连接后沿用同一身份才能安全重发命令。
class InitializeParams(ProtocolModel):
    # 客户端要求的协议版本，严格字符串，1到32字符；
    # 结构合法但不等于"2.0"时以`unsupported_protocol_version`拒绝。
    protocol_version: StrictStr = Field(min_length=1, max_length=32)
    # 客户端名称与版本。
    client_info: ClientInfo
    # 客户端实例身份；服务端把它固定到本连接，作为命令幂等账本主键的一部分。
    client_instance_id: UUID
    # 客户端声明的可选能力；省略时全部取默认值。
    capabilities: ClientCapabilities = Field(default_factory=ClientCapabilities)
    # 客户端期望的连接上限；省略时全部取默认值。
    limits: ProtocolLimits = Field(default_factory=ProtocolLimits)


# 握手结果里的服务端名称与产品版本。
class ServerInfo(ProtocolModel):
    # 服务端产品名，固定为"harnessix-code"。
    name: Literal["harnessix-code"] = "harnessix-code"
    # 服务端产品版本文本，1到64字符。
    version: str = Field(min_length=1, max_length=64)


# 握手结果里服务端实际提供的能力。methods是本连接可以调用的全部方法名（没有装配Artifact读取时
# 不含artifact/read，此时artifact_pages为False）；三项增量开关是对客户端声明的回应。
# 校验器要求三个名称列表去重并按字典序稳定排列。
class ServerCapabilities(ProtocolModel):
    # 本连接可以调用的全部方法名，至少1个，最多128个。
    methods: tuple[str, ...] = Field(min_length=1, max_length=128)
    # 服务端会推送的通知方法名；服务端当前不推送通知，始终为空元组。
    notifications: tuple[str, ...] = Field(default_factory=tuple, max_length=128)
    # 服务端会发起的请求方法名；服务端当前不发起请求，始终为空元组。
    server_requests: tuple[str, ...] = Field(default_factory=tuple, max_length=32)
    # 服务端支持`events/replay`；当前始终为真。
    replay: bool = True
    # 服务端装配了Artifact读取、`methods`里包含`artifact/read`时为真。
    artifact_pages: bool = True
    # 回应客户端的`item_deltas`声明：为真时`events/next`会返回实时正文增量。
    item_deltas: bool = False
    # 为真时实时增量里包含思考预览；只有客户端同时声明了`item_deltas`与`reasoning_deltas`才为真。
    reasoning_deltas: bool = False
    # 为真时实时增量里包含生成进度；只有客户端同时声明了`item_deltas`与`generation_progress`才为真。
    generation_progress: bool = False

    @model_validator(mode="after")
    def stable_capabilities(self) -> ServerCapabilities:
        """三个名称列表都必须去重并按字典序排列，每个名称1到128字符。"""
        for values in (self.methods, self.notifications, self.server_requests):
            if values != tuple(sorted(set(values))):
                raise ValueError("协议能力必须去重并按字典序稳定排序")
            if any(not value or len(value) > 128 for value in values):
                raise ValueError("协议能力方法名长度无效")
        return self


# initialize的结果：协议版本、服务端信息、能力，以及取双方较小值后的生效上限。
# 客户端此后的请求大小、并发数与分页条数都以这里的limits为准。
class InitializeResult(ProtocolModel):
    # 本连接使用的协议版本，固定为`AGENT_PROTOCOL_VERSION`。
    protocol_version: Literal["2.0"] = AGENT_PROTOCOL_VERSION
    # 服务端名称与版本。
    server_info: ServerInfo
    # 服务端实际提供的能力。
    capabilities: ServerCapabilities
    # 逐字段取客户端期望值与服务端配置值中较小者后的生效上限。
    limits: ProtocolLimits


# `notifications/initialized`的参数：必须是空对象。
class InitializedParams(ProtocolModel):
    pass


# 全部命令（会改变持久状态的方法）参数的基类。request_id由调用方生成，是命令的幂等身份：
# 同一client_instance_id用同一request_id和相同参数重发，得到第一次的结果而不重复执行；
# 同一request_id配不同的方法或参数则以idempotency_conflict拒绝。
class CommandParams(ProtocolModel):
    # 命令的幂等身份，1到256字符，由调用方生成并在重发时保持不变。
    request_id: str = Field(min_length=1, max_length=256)


# thread/create：在给定Workspace上创建Thread。校验器要求workspace是App Server所在主机上的
# 绝对路径；服务端绑定了Workspace时还要求两者解析后相同，否则以workspace_not_configured拒绝。
class ThreadCreateParams(CommandParams):
    # Thread要操作的Workspace目录，App Server所在主机上的绝对路径，1到4096字符，不能含NUL字符。
    workspace: str = Field(min_length=1, max_length=4096)

    @field_validator("workspace")
    @classmethod
    def local_absolute_workspace(cls, value: str) -> str:
        """workspace必须是不含NUL字符的绝对路径（按App Server所在平台的规则判断）。"""
        if "\x00" in value or not Path(value).is_absolute():
            raise ValueError("Workspace必须是App Server宿主上的绝对路径")
        return value


# thread/get：读取一个Thread的当前快照。
class ThreadGetParams(ProtocolModel):
    # 要读取的Thread。
    thread_id: UUID


# thread/list：按thread_id升序分页列出Thread。cursor取上一页的next_cursor；
# archived为None时不按归档状态筛选，True或False时只返回已归档或未归档的Thread。
class ThreadListParams(ProtocolModel):
    # 上一页结果的`next_cursor`，1到512字符；为`None`时从第一页开始。
    cursor: str | None = Field(default=None, min_length=1, max_length=512)
    # 本页最多返回的Thread数，1到200，默认50。
    limit: int = Field(default=50, ge=1, le=200, strict=True)
    # 归档状态筛选；`None`不筛选，真只列已归档，假只列未归档。
    archived: bool | None = None


# thread/resume：重新附着到已持久化的Thread，并让服务端继续驱动它尚未结束的活动Turn。
# 它是查询而不是命令：没有request_id，可以重复调用；已归档的Thread不能恢复。
class ThreadResumeParams(ProtocolModel):
    # 要恢复的Thread。
    thread_id: UUID


# thread/fork：以源Thread的历史为起点创建一个独立的新Thread。through_turn_id指定历史截到
# 哪个已结束的Turn为止，省略时截到最后一个Turn；源Thread有活动Turn时以thread_busy拒绝。
class ThreadForkParams(CommandParams):
    # 作为历史来源的Thread。
    source_thread_id: UUID
    # 新Thread的历史截止到的源Thread里的已结束Turn；为`None`时截到最后一个Turn。
    through_turn_id: UUID | None = None


# thread/archive：把没有活动Turn的Thread标记为只读归档。用相同reason重复归档返回已有状态，
# reason不同则以thread_archive_conflict拒绝。
class ThreadArchiveParams(CommandParams):
    # 要归档的Thread。
    thread_id: UUID
    # 归档原因，1到1000字符；为`None`表示不写原因。
    reason: str | None = Field(default=None, min_length=1, max_length=1000)


# 一个Turn的资源上限，由客户端在turn/start或turn/retry时给出；省略时使用服务端内核的默认预算。
class PublicBudget(ProtocolModel):
    # 模型步骤数上限。
    max_steps: int = Field(ge=1, le=1000, strict=True)
    # 整个Turn累计的输入与输出Token上限，单位是Provider报告的Token数；达到后不再开始新的模型步骤。
    max_tokens: int = Field(ge=1, strict=True)
    # 墙钟时限，单位秒，从Turn创建时起算，大于0且不超过86400；等待审批与提问的时间也计入，
    # 重启不重置。
    timeout_seconds: float = Field(gt=0, le=86400, allow_inf_nan=False, strict=True)
    # 单个模型步骤的输出、以及单个工具结果序列化后的JSON的上限，单位是Unicode字符数，1到1000000。
    max_output_chars: int = Field(ge=1, le=1_000_000, strict=True)
    # 单个模型步骤里的工具调用数上限。
    max_tool_calls_per_step: int = Field(ge=1, le=128, strict=True)


# turn/start：在Thread上接受一条用户输入并开始新的Turn。Turn被持久接受后命令即返回，
# 执行在服务端后台继续，进展经events/next读取。
class TurnStartParams(CommandParams):
    # 接受这条输入的Thread；Thread已归档或已有活动Turn时命令被拒绝。
    thread_id: UUID
    # 用户输入的文本，1到`MAX_PROTOCOL_TEXT_CHARS`个Unicode字符。
    prompt: str = Field(min_length=1, max_length=MAX_PROTOCOL_TEXT_CHARS)
    # 新Turn的资源上限；为`None`时使用服务端内核的默认预算。
    budget: PublicBudget | None = None


# turn/retry：为source_turn_id新开一个重试Turn（其retry_of_turn_id指回来源），接受后即返回。
# 来源必须是Thread里最新的Turn，且状态为失败、取消或中断；含结果未知的工具调用时不允许重试。
class TurnRetryParams(CommandParams):
    # 来源Turn所在的Thread。
    thread_id: UUID
    # 要重试的Turn，必须是该Thread里最新的Turn。
    source_turn_id: UUID
    # 重试Turn的资源上限；为`None`时使用服务端内核的默认预算。
    budget: PublicBudget | None = None


# turn/resume：在本次请求内继续执行一个停在持久边界（已接受、等待审批等）的Turn，直到它结束或
# 再次停下来等待才返回；等待已超过Turn时限的，把它结算为time_budget_exceeded失败。
# 已结束的Turn原样返回；正由服务端后台任务执行的Turn以turn_busy拒绝。
class TurnResumeParams(CommandParams):
    # Turn所在的Thread。
    thread_id: UUID
    # 要继续执行的Turn。
    turn_id: UUID


# turn/cancel：请求取消一个Turn。正在执行的Turn收到取消信号后自行收尾；
# 没有在执行的未结束Turn（例如停在等待审批）直接结算为cancelled。
class TurnCancelParams(CommandParams):
    # Turn所在的Thread。
    thread_id: UUID
    # 要取消的Turn。
    turn_id: UUID


# turn/steer：向进行中的Turn追加一条用户补充说明。它作为持久的user_message进入对话，
# 不打断当前的模型调用，模型在下一步看到它；Turn已经关闭时以steering_closed拒绝。
class TurnSteerParams(CommandParams):
    # Turn所在的Thread。
    thread_id: UUID
    # 接收补充说明的进行中Turn。
    turn_id: UUID
    # 补充说明文本，1到`MAX_PROTOCOL_TEXT_CHARS`个Unicode字符。
    text: str = Field(min_length=1, max_length=MAX_PROTOCOL_TEXT_CHARS)


# 一次审批决定。actor标识作出决定的一方；客户端提交的actor不得使用系统保留前缀，
# 带该前缀的决定只能由宿主自己写入。reason是可选的说明。
class PublicApprovalDecision(ProtocolModel):
    # 审批结论："approved"批准执行，"rejected"拒绝执行。
    outcome: Literal["approved", "rejected"]
    # 作出决定的一方，1到256字符；客户端提交时不得以系统保留前缀`harnessix:`开头（ADR 0113）。
    actor: str = Field(min_length=1, max_length=256)
    # 决定的说明，最多2000字符；为`None`表示没有说明。
    reason: str | None = Field(default=None, max_length=2000)


# approval/respond：对一条待决审批作出决定。approval_id与fingerprint必须和审批请求Item里的
# approval_id、request_fingerprint一致，保证决定针对的正是用户看到的那次调用；
# 决定晚于Turn时限时以approval_expired拒绝。
class ApprovalRespondParams(CommandParams):
    # 审批所在的Thread。
    thread_id: UUID
    # 正在等待该审批的Turn。
    turn_id: UUID
    # 审批请求Item里的`approval_id`。
    approval_id: UUID
    # 审批请求Item里的`request_fingerprint`，64位小写十六进制SHA-256。
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 审批决定。
    decision: PublicApprovalDecision


# question/respond：回答Turn正在等待的一个提问。重复提交相同回答返回原结果，
# 回答不同则以question_conflict拒绝。
class QuestionRespondParams(CommandParams):
    # 提问所在的Thread。
    thread_id: UUID
    # 正在等待回答的Turn。
    turn_id: UUID
    # 提问Item里的`question_id`。
    question_id: UUID
    # 回答文本，1到4000字符。
    answer: str = Field(min_length=1, max_length=4000)


# events/replay：读取after_cursor之后的一页持久事件，立即返回，不等待新事件。
class EventsReplayParams(ProtocolModel):
    # 要读取事件的Thread。
    thread_id: UUID
    # 只返回序号大于它的事件；0表示从头读取。通常取上一页的`scanned_through`。
    after_cursor: int = Field(default=0, ge=0, strict=True)
    # 本页最多覆盖的持久事件数（含没有公开对应物而被跳过的事件），1到1000，默认256。
    limit: int = Field(default=256, ge=1, le=1000, strict=True)


# events/next：长轮询。after_cursor之后已有持久事件时立即返回；否则最多等待wait_ms毫秒，
# 其间出现新的持久事件或实时增量即返回，到时仍没有则返回timed_out。wait_ms为0时只查一次。
class EventsNextParams(ProtocolModel):
    # 要等待事件的Thread。
    thread_id: UUID
    # 只返回序号大于它的事件；0表示从头读取。通常取上一页的`replay.scanned_through`。
    after_cursor: int = Field(default=0, ge=0, strict=True)
    # 最长等待时间（毫秒）。
    wait_ms: int = Field(default=30_000, ge=0, le=30_000, strict=True)
    # 本页最多覆盖的持久事件数，同时是本次最多取走的实时增量数；1到1000，默认256。
    limit: int = Field(default=256, ge=1, le=1000, strict=True)


# artifact/read：按记录分页读取一个Artifact（例如整组修改的差异）。offset是起始记录序号，
# limit是本页最多返回的记录数；服务端另按字节数裁切，实际条数可能更少。
class ArtifactReadParams(ProtocolModel):
    # 引用该Artifact的Thread；服务端只在这个Thread与其Workspace的授权范围内读取。
    thread_id: UUID
    # 要读取的Artifact。
    artifact_id: UUID
    # 本页第一条记录的序号，从0开始，最大10000。
    offset: int = Field(default=0, ge=0, le=10000, strict=True)
    # 本页最多返回的记录数，1到200，默认100。
    limit: int = Field(default=100, ge=1, le=200, strict=True)


# 全部命令参数的联合：这些方法带request_id并经幂等账本执行。供生成参数JSON Schema使用。
type AgentCommandParams = (
    ThreadCreateParams
    | ThreadForkParams
    | ThreadArchiveParams
    | TurnStartParams
    | TurnRetryParams
    | TurnResumeParams
    | TurnCancelParams
    | TurnSteerParams
    | ApprovalRespondParams
    | QuestionRespondParams
)
# 全部查询参数的联合：这些方法不带request_id，可以重复调用。供生成参数JSON Schema使用。
type AgentQueryParams = (
    ThreadGetParams
    | ThreadListParams
    | ThreadResumeParams
    | EventsReplayParams
    | EventsNextParams
    | ArtifactReadParams
)


# 公开的失败记录：Turn、Item与工具结果的失败都用这一形状，由内部AgentFailure逐字段投影而来。
# code是稳定标识，category是粗分类（取值与内核的FailureCategory相同），message可以直接展示。
class PublicFailure(ProtocolModel):
    # 稳定的失败标识，1到128字符。
    code: str = Field(min_length=1, max_length=128)
    # 可以直接展示的失败说明，最多2000字符。
    message: str = Field(max_length=2000)
    # 为真表示重试（例如`turn/retry`）可能成功；默认假。
    retryable: bool = False
    # 失败的粗分类，取值与内核`FailureCategory`相同：input需调用方修正输入，provider来自模型服务，
    # tool来自工具执行，approval是审批结果，budget是预算或限额耗尽，cancelled是用户取消，
    # interrupted是进程中断或效果未知，storage是状态库失败，conflict是并发或顺序冲突，
    # internal是未归类的内部错误。
    category: Literal[
        "input",
        "provider",
        "tool",
        "approval",
        "budget",
        "cancelled",
        "interrupted",
        "storage",
        "conflict",
        "internal",
    ]


# Token用量。校验器要求total_tokens恰好等于input_tokens与output_tokens之和。
class PublicUsage(ProtocolModel):
    # 输入Token数，单位是Provider报告的Token数。
    input_tokens: int = Field(ge=0, strict=True)
    # 输出Token数，单位是Provider报告的Token数。
    output_tokens: int = Field(ge=0, strict=True)
    # 输入与输出Token数之和。
    total_tokens: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def exact_total(self) -> PublicUsage:
        """total_tokens必须等于input_tokens与output_tokens之和。"""
        if self.total_tokens != self.input_tokens + self.output_tokens:
            raise ValueError("协议用量总数与输入输出不一致")
        return self


# 对一个已存档Artifact的引用，随审批请求或工具结果出现；正文经artifact/read分页读取。
# sha256、size_bytes与records描述完整正文，读取方据此核对自己读到的内容。
class PublicArtifactRef(ProtocolModel):
    # Artifact身份，`artifact/read`按它读取。
    artifact_id: UUID
    # 完整正文的SHA-256，64位小写十六进制。
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 完整正文的字节数，0到1048576（1 MiB）。
    size_bytes: int = Field(ge=0, le=1_048_576, strict=True)
    # 正文的记录数；每条记录是一行JSON。
    records: int = Field(ge=0, le=10000, strict=True)
    # 正文格式，固定为"jsonl/v1"：每条记录是一行JSON。
    format: Literal["jsonl/v1"]
    # False表示存档的正文不完整；终端界面不把不完整的差异当作审批证据。
    complete: bool
    # 正文的过期时间（带时区）；过期后存储可以回收正文，此后无法再读取。
    expires_at: AwareDatetime


# 文本类Item的正文：用户消息、助手回复或推理摘要。origin只出现在user_message上，区分用户自己
# 输入的（user）与Harnessix自动补发的说明（harnessix）；其他文本不带这个字段，序列化时省略。
class PublicTextContent(ProtocolModel):
    # 正文种类：user_message用户消息，assistant_message助手回复，reasoning_summary推理摘要。
    kind: Literal["user_message", "assistant_message", "reasoning_summary"]
    # 正文文本，最多`MAX_PROTOCOL_TEXT_CHARS`个Unicode字符。
    text: str = Field(max_length=MAX_PROTOCOL_TEXT_CHARS)
    origin: Literal["user", "harnessix"] | None = None  # 仅user_message（ADR 0173）

    @model_serializer(mode="wrap")
    def _omit_absent_origin(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        """序列化时在`origin`为`None`时删除这个键，使非user_message文本的线上形状不出现`origin`。

        Args:
            handler: pydantic提供的默认序列化函数，返回包含全部字段的字典。

        Returns:
            默认序列化结果；`origin`为`None`时去掉`origin`键。
        """
        data: dict[str, object] = handler(self)  # 其他文本不带origin，线上形状不变
        if self.origin is None:
            data.pop("origin", None)
        return data


# 模型发起的一次工具调用。call_id把它与之后的审批请求、提问和工具结果关联起来。
# 只公开工具名、版本、效果分类与参数，不含供应商侧的调用标识与工具契约指纹。
class PublicToolCallContent(ProtocolModel):
    # 固定为"tool_call"。
    kind: Literal["tool_call"] = "tool_call"
    # 本次调用的身份。
    call_id: UUID
    # 工具名，1到256字符。
    tool: str = Field(min_length=1, max_length=256)
    # 工具版本，1到128字符。
    tool_version: str = Field(min_length=1, max_length=128)
    # 调用的副作用分类；destructive表示可能删除或覆盖数据。
    effect_class: Literal["read_only", "idempotent_write", "non_idempotent_write", "destructive"]
    # 模型给出的调用参数，JSON对象，最多256个字段。
    arguments: dict[str, JsonValue] = Field(default_factory=dict, max_length=256)
    # 为真表示执行前必须经过审批。
    requires_approval: bool


class PublicToolCallRejectionContent(ProtocolModel):
    """仅公开拒绝事实，不携带供应商身份、原参数或执行契约。

    reason与内部拒绝原因一一对应：未注册工具，或开启参数修复后仍不是JSON对象的调用。
    """

    # 固定为"tool_call_rejection"。
    kind: Literal["tool_call_rejection"] = "tool_call_rejection"
    # 被拒绝调用的身份。
    call_id: UUID
    # 发出这次调用的模型步骤序号，从1开始，最大1000。
    model_step: int = Field(ge=1, le=1000, strict=True)
    # 拒绝原因：unregistered_tool工具未注册，invalid_arguments_json参数修复后仍不是JSON对象。
    reason: Literal["unregistered_tool", "invalid_arguments_json"] = "unregistered_tool"


# 一次工具调用的结果，与同call_id的tool_call配对。outcome为unknown表示副作用可能已经发生
# 但无法确认。diff_artifact指向这次修改的差异存档（如有）。
class PublicToolResultContent(ProtocolModel):
    # 固定为"tool_result"。
    kind: Literal["tool_result"] = "tool_result"
    # 所对应工具调用的身份。
    call_id: UUID
    # 调用结局：succeeded成功，failed失败，cancelled被取消，unknown副作用可能已经发生但无法确认。
    outcome: Literal["succeeded", "failed", "cancelled", "unknown"]
    # 工具输出的JSON值；没有输出时为`None`。
    output: JsonValue = None
    # 失败原因；成功时为`None`。
    error: PublicFailure | None = None
    # 执行这次调用的受管动作（例如Trusted Action）的身份；没有受管动作的调用为`None`。
    action_id: UUID | None = None
    # 本次修改的差异存档引用；没有差异存档时为`None`。
    diff_artifact: PublicArtifactRef | None = None


# 一条审批请求；decision为None表示尚未决定。提交决定时必须原样带回approval_id与
# request_fingerprint。approval_type区分审批对象：一般工具、单文件修改、整组修改或命令；
# 整组修改的完整差异在diff_artifact里。
class PublicApprovalRequestContent(ProtocolModel):
    # 固定为"approval_request"。
    kind: Literal["approval_request"] = "approval_request"
    # 审批对象：tool一般工具调用，patch单文件修改，patch_batch整组修改，process命令。
    approval_type: Literal["tool", "patch", "patch_batch", "process"]
    # 审批身份，`approval/respond`必须原样带回。
    approval_id: UUID
    # 待审批的工具调用身份。
    call_id: UUID
    # 待审批调用内容的SHA-256指纹，64位小写十六进制；`approval/respond`的`fingerprint`必须与它相同。
    request_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 作出“需要审批”判断的策略版本，1到128字符。
    policy_version: str = Field(min_length=1, max_length=128)
    # 已记录的审批决定；为`None`表示尚未决定。
    decision: PublicApprovalDecision | None = None
    # 整组修改或Trusted Action的完整差异存档；其他审批对象为`None`。
    diff_artifact: PublicArtifactRef | None = None


# Agent向用户提出的一个问题。options是可选的备选答案，校验器要求互不相同、每个1到500字符；
# 回答时带回question_id。
class PublicQuestionRequestContent(ProtocolModel):
    # 固定为"question_request"。
    kind: Literal["question_request"] = "question_request"
    # 提问身份，回答时带回。
    question_id: UUID
    # 发起提问的工具调用身份。
    call_id: UUID
    # 问题文本，1到4000字符。
    question: str = Field(min_length=1, max_length=4000)
    # 备选答案，最多8个；空元组表示自由回答。
    options: tuple[str, ...] = Field(default_factory=tuple, max_length=8)

    @field_validator("options")
    @classmethod
    def valid_options(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """选项必须互不相同，每个1到500字符。"""
        if len(set(value)) != len(value) or any(
            not option or len(option) > 500 for option in value
        ):
            raise ValueError("提问选项必须唯一且长度有效")
        return value


# 用户对某个提问的回答，与同question_id、call_id的提问配对。
class PublicQuestionAnswerContent(ProtocolModel):
    # 固定为"question_answer"。
    kind: Literal["question_answer"] = "question_answer"
    # 所回答提问的身份。
    question_id: UUID
    # 发起该提问的工具调用身份。
    call_id: UUID
    # 回答文本，1到4000字符。
    answer: str = Field(min_length=1, max_length=4000)


# 受管进程动作的状态变化。origin区分状态来自正常执行（execution）还是重启后的恢复（recovery）。
class PublicProcessStateContent(ProtocolModel):
    # 固定为"process_action_state"。
    kind: Literal["process_action_state"] = "process_action_state"
    # 启动该进程动作的工具调用身份。
    call_id: UUID
    # 进程动作身份。
    action_id: UUID
    # 进程动作的状态值（内核进程动作状态枚举的取值），1到64字符。
    status: str = Field(min_length=1, max_length=64)
    # 状态来源：execution正常执行，recovery重启后的恢复。
    origin: Literal["execution", "recovery"]


# 计划里的一步及其进度。
class PublicPlanStep(ProtocolModel):
    # 步骤身份，在同一份计划内唯一，1到128字符。
    step_id: str = Field(min_length=1, max_length=128)
    # 步骤说明，1到2000字符。
    description: str = Field(min_length=1, max_length=2000)
    # 步骤进度：pending未开始，in_progress进行中（同一份计划至多一步），completed已完成。
    status: Literal["pending", "in_progress", "completed"]


# Agent当前的任务计划。supersedes是被这份计划取代的上一份计划的item_id，第一份计划为None。
class PublicPlanContent(ProtocolModel):
    # 固定为"plan"。
    kind: Literal["plan"] = "plan"
    # 计划步骤，按执行顺序排列，1到32步。
    steps: tuple[PublicPlanStep, ...] = Field(min_length=1, max_length=32)
    # 被取代的上一份计划的`item_id`；第一份计划为`None`。
    supersedes: UUID | None = None


# 一次上下文压缩的公开事实：压缩了多少个Item、压缩前后的Token数与所用的计数方式。
# 不含内部的摘要正文与来源Item身份。
class PublicCompactionContent(ProtocolModel):
    # 固定为"context_compaction"。
    kind: Literal["context_compaction"] = "context_compaction"
    # 被摘要代替的Item数，1到4096。
    source_items: int = Field(ge=1, le=4096, strict=True)
    # 压缩前的大小，单位由`tokenizer`标明的计数方式决定，至少1。
    tokens_before: int = Field(ge=1, strict=True)
    # 压缩后的大小，单位同`tokens_before`，必须小于`tokens_before`。
    tokens_after: int = Field(ge=0, strict=True)
    # 计算`tokens_before`与`tokens_after`所用的计数方式名称，1到128字符。
    tokenizer: str = Field(min_length=1, max_length=128)


# 以独立Item呈现的一条失败记录。
class PublicErrorContent(ProtocolModel):
    # 固定为"error"。
    kind: Literal["error"] = "error"
    # 失败原因。
    failure: PublicFailure


# Item正文的全部种类，按kind区分。
PublicItemContent = Annotated[
    PublicTextContent
    | PublicToolCallContent
    | PublicToolCallRejectionContent
    | PublicToolResultContent
    | PublicApprovalRequestContent
    | PublicQuestionRequestContent
    | PublicQuestionAnswerContent
    | PublicProcessStateContent
    | PublicPlanContent
    | PublicCompactionContent
    | PublicErrorContent,
    Field(discriminator="kind"),
]


# 对话里的一个条目：消息、工具调用与结果、审批、提问、计划、压缩或错误。
# 同一item_id先后出现在item_started与item_finished事件里；status是事件发生时的状态，
# 失败时error给出原因。
class PublicItem(ProtocolModel):
    # Item身份，在所属Thread内唯一。
    item_id: UUID
    # 事件发生时的Item状态：started进行中，completed完成，failed失败，cancelled被取消。
    status: Literal["started", "completed", "failed", "cancelled"]
    # Item正文，按`kind`区分种类。
    content: PublicItemContent
    # 失败原因；未失败时为`None`。
    error: PublicFailure | None = None


# 一个Turn的公开快照：状态、预算、累计用量、模型步骤数与失败原因；status取值与内核的TurnStatus
# 相同。不含Item，Item经events/replay或events/next读取。
class TurnView(ProtocolModel):
    # 本视图的格式版本，固定为"harnessix.agent-protocol-turn/v1"。
    spec_version: Literal["harnessix.agent-protocol-turn/v1"] = "harnessix.agent-protocol-turn/v1"
    # Turn身份。
    turn_id: UUID
    # 创建该Turn的命令的`request_id`。
    request_id: str = Field(min_length=1, max_length=256)
    # 被重试的来源Turn；不是重试Turn时为None。
    retry_of_turn_id: UUID | None = None
    # Turn状态，取值与内核`TurnStatus`相同（例如accepted、calling_model、waiting_approval、
    # completed、failed）。
    status: str = Field(min_length=1, max_length=64)
    # Turn的资源上限，创建后不再改变。
    budget: PublicBudget
    # 整个Turn累计的Token用量（含压缩摘要请求）。
    usage: PublicUsage
    # 已开始的模型步骤数，0到1000。
    model_steps: int = Field(ge=0, le=1000, strict=True)
    # Turn失败的原因；未失败时为`None`。
    error: PublicFailure | None = None
    # Turn被接受的时间（带时区）。
    created_at: AwareDatetime
    # Turn进入终态的时间；尚未结束时为`None`。
    completed_at: AwareDatetime | None = None


# Thread的归档信息；有它即表示该Thread已经只读。
class ThreadArchiveView(ProtocolModel):
    # 归档时间（带时区）。
    archived_at: AwareDatetime
    # 归档原因，最多1000字符；为`None`表示归档时没有写原因。
    reason: str | None = Field(default=None, max_length=1000)


# 一个Thread的公开快照。cursor是该Thread最新持久事件的序号；active_turn_id非空表示有尚未结束的
# Turn；latest_turn是最近一个Turn的快照，还没有Turn时为None。
class ThreadView(ProtocolModel):
    # 本视图的格式版本，固定为"harnessix.agent-protocol-thread/v1"。
    spec_version: Literal["harnessix.agent-protocol-thread/v1"] = (
        "harnessix.agent-protocol-thread/v1"
    )
    # Thread身份。
    thread_id: UUID
    # Thread绑定的Workspace目录（App Server所在主机上的绝对路径）。
    workspace: str = Field(min_length=1, max_length=4096)
    # Thread最新一条持久事件的序号；还没有事件时为0。
    cursor: int = Field(ge=0, strict=True)
    # 尚未结束的Turn；没有时为`None`。
    active_turn_id: UUID | None = None
    # Thread里Turn的总数。
    turn_count: int = Field(ge=0, strict=True)
    # 最近一个Turn的快照；还没有Turn时为`None`。
    latest_turn: TurnView | None = None
    # 本Thread由哪个Thread分叉而来；不是分叉创建的为`None`。
    forked_from_thread_id: UUID | None = None
    # 归档信息；未归档时为`None`。
    archive: ThreadArchiveView | None = None
    # Thread创建时间（带时区）。
    created_at: AwareDatetime
    # Thread最后一次写入事件的时间（带时区）。
    updated_at: AwareDatetime


# 返回单个Thread快照的方法结果（thread/create、get、resume、fork、archive）。
class ThreadResult(ProtocolModel):
    # Thread的当前快照。
    thread: ThreadView


# thread/list的一页结果；next_cursor为None表示没有下一页。
class ThreadListResult(ProtocolModel):
    # 本页的Thread快照，按`thread_id`升序，最多200个。
    threads: tuple[ThreadView, ...] = Field(max_length=200)
    # 下一页的起点，作为下一次`thread/list`的`cursor`；为`None`表示没有下一页。
    next_cursor: str | None = Field(default=None, min_length=1, max_length=512)


# 返回单个Turn快照的命令结果（turn/start、retry、resume、cancel、steer，approval/respond，
# question/respond）。
class TurnResult(ProtocolModel):
    # 命令执行后Turn的快照。
    turn: TurnView


# Thread生命周期事件：创建、分叉或归档。workspace出现在创建与分叉事件上，source_thread_id只出现在
# 分叉事件上，reason只出现在归档事件上。
class ThreadPublicEvent(ProtocolModel):
    # 事件种类：thread_created创建，thread_forked分叉，thread_archived归档。
    type: Literal["thread_created", "thread_forked", "thread_archived"]
    # 新Thread绑定的Workspace；只在创建与分叉事件上出现，否则为`None`。
    workspace: str | None = Field(default=None, min_length=1, max_length=4096)
    # 分叉来源Thread；只在分叉事件上出现，否则为`None`。
    source_thread_id: UUID | None = None
    # 归档原因；只在写了原因的归档事件上出现，否则为`None`。
    reason: str | None = Field(default=None, min_length=1, max_length=1000)


# 一个新Turn被接受；所属事件的turn_id即新Turn的身份。
class TurnStartedPublicEvent(ProtocolModel):
    # 固定为"turn_started"。
    type: Literal["turn_started"] = "turn_started"
    # 创建该Turn的命令的`request_id`。
    request_id: str = Field(min_length=1, max_length=256)
    # 被重试的来源Turn；不是重试Turn时为`None`。
    retry_of_turn_id: UUID | None = None
    # 新Turn的资源上限。
    budget: PublicBudget


# Turn状态变化；error在失败时给出原因。
class TurnStatePublicEvent(ProtocolModel):
    # 固定为"turn_state_changed"。
    type: Literal["turn_state_changed"] = "turn_state_changed"
    # Turn进入的新状态，取值与内核`TurnStatus`相同。
    status: str = Field(min_length=1, max_length=64)
    # 失败原因；不是失败时为`None`。
    error: PublicFailure | None = None


# Item开始或结束。item_started携带status为started的Item，item_finished携带它的终态；
# 两者以item_id对应，内容以结束事件为准。
class ItemPublicEvent(ProtocolModel):
    # 事件种类：item_started开始，item_finished结束。
    type: Literal["item_started", "item_finished"]
    # 事件发生时的Item。
    item: PublicItem


# 一个模型步骤结算后的用量。usage只是这一步的用量，Turn的累计值由读取方逐步相加。
class UsagePublicEvent(ProtocolModel):
    # 固定为"usage_updated"。
    type: Literal["usage_updated"] = "usage_updated"
    # 本次用量所属的模型步骤序号，从1开始，最大1000。
    step: int = Field(ge=1, le=1000, strict=True)
    # 这一步的Token用量，单位是Provider报告的Token数。
    usage: PublicUsage


# 公开事件的全部种类，按type区分。
PublicEventData = Annotated[
    ThreadPublicEvent
    | TurnStartedPublicEvent
    | TurnStatePublicEvent
    | ItemPublicEvent
    | UsagePublicEvent,
    Field(discriminator="type"),
]


# 一条持久的公开事件。cursor是它在所属Thread事件日志里的序号，也是events/replay与events/next的
# 续读位置。内部事件里没有公开对应物的不会出现，所以相邻公开事件的cursor可以不连续。
class PublicEvent(ProtocolModel):
    # 事件格式版本，固定为"harnessix.agent-protocol-event/v2"。
    spec_version: Literal["harnessix.agent-protocol-event/v2"] = "harnessix.agent-protocol-event/v2"
    # 事件身份。
    event_id: UUID
    # 事件所属的Thread。
    thread_id: UUID
    # 事件所属的Turn；Thread级事件（创建、分叉、归档）为`None`。
    turn_id: UUID | None = None
    # 事件在所属Thread事件日志里的序号，从1开始。
    cursor: int = Field(ge=1, strict=True)
    # 事件写入时间（带时区）。
    occurred_at: AwareDatetime
    # 事件内容，按`type`区分种类。
    data: PublicEventData


# 一页持久事件。scanned_through是服务端已经扫描到的事件序号，下一次读取以它作为after_cursor；
# 它可以大于本页最后一个事件的cursor，因为没有公开对应物的事件被跳过。has_more表示其后还有事件。
# 校验器要求事件按cursor严格递增且不超过scanned_through。
class EventsReplayResult(ProtocolModel):
    # 事件所属的Thread。
    thread_id: UUID
    # 本页的公开事件，按`cursor`严格递增，最多1000条。
    events: tuple[PublicEvent, ...] = Field(max_length=1000)
    # 服务端本次扫描到的事件序号，作为下一次读取的`after_cursor`。
    scanned_through: int = Field(ge=0, strict=True)
    # 为真表示`scanned_through`之后还有事件，可以立即再读。
    has_more: bool

    @model_validator(mode="after")
    def ordered_events(self) -> EventsReplayResult:
        """事件按cursor严格递增，且都不超过scanned_through。"""
        cursors = tuple(event.cursor for event in self.events)
        if cursors != tuple(sorted(set(cursors))):
            raise ValueError("Replay公开事件游标必须严格递增")
        if cursors and (cursors[-1] > self.scanned_through or cursors[0] < 1):
            raise ValueError("Replay公开事件游标超过扫描位置")
        return self


# 实时文本增量：只为低延迟显示，不持久化、可能丢失，最终正文以item_finished事件为准。
# 同一item_id的增量按stream_sequence从1起递增。思考预览与生成进度复用这一通道，
# 以由turn_id和model_step派生的item_id区分（见`delta_streams`与App Server的`preview_streams`）。
class PublicItemDelta(ProtocolModel):
    # 增量所属的Thread。
    thread_id: UUID
    # 增量所属的Turn。
    turn_id: UUID
    # 增量所属的Item；思考预览与生成进度使用由`turn_id`和`model_step`派生的身份。
    item_id: UUID
    # 产生增量的模型步骤序号，从1开始，最大1000。
    model_step: int = Field(ge=1, le=1000, strict=True)
    # 同一`item_id`内的增量序号，从1开始递增。
    stream_sequence: int = Field(ge=1, strict=True)
    # 新增的文本片段，最多`MAX_PROTOCOL_TEXT_CHARS`个Unicode字符。
    delta: str = Field(max_length=MAX_PROTOCOL_TEXT_CHARS)


# events/next的结果：一页持久事件，加上（协商了item_deltas时）一批实时增量。
# 恢复位置只看replay.scanned_through，增量不推进游标。校验器要求增量与replay同属一个Thread、
# 身份不重复，且timed_out的结果不携带任何事件或增量。
class EventsNextResult(ProtocolModel):
    # 一页持久事件，含续读位置。
    replay: EventsReplayResult
    # 本次取走的实时增量，最多1000条；客户端没有协商`item_deltas`时始终为空。
    deltas: tuple[PublicItemDelta, ...] = Field(default_factory=tuple, max_length=1000)
    # 服务端还有本次没有取走的增量。
    live_has_more: bool = False
    # 增量缓冲溢出、丢弃过较早的增量；读取方应等持久的item_finished事件补全正文。
    live_gap: bool = False
    # 等待期内没有任何新的事件或增量。
    timed_out: bool = False

    @model_validator(mode="after")
    def coherent_page(self) -> EventsNextResult:
        """增量与replay同属一个Thread且身份不重复；超时结果不得携带事件或增量。"""
        if any(delta.thread_id != self.replay.thread_id for delta in self.deltas):
            raise ValueError("实时Delta与Replay不属于同一Thread")
        identities = tuple((delta.item_id, delta.stream_sequence) for delta in self.deltas)
        if len(set(identities)) != len(identities):
            raise ValueError("实时Delta身份重复")
        if self.timed_out and _has_page_content(self):
            raise ValueError("超时结果不能同时携带事件或Delta")
        return self


def _has_page_content(page: EventsNextResult) -> bool:
    """判断一页长轮询结果是否带有任何内容：事件、后续事件、增量、后续增量或增量缺口。

    Args:
        page: 待校验的`events/next`结果；由`EventsNextResult.coherent_page`在校验`timed_out`时传入。

    Returns:
        `replay.events`非空、`replay.has_more`为真、`deltas`非空、`live_has_more`为真、
        `live_gap`为真，五项任一成立时返回真；五项都不成立时返回假。
    """
    return bool(
        page.replay.events
        or page.replay.has_more
        or page.deltas
        or page.live_has_more
        or page.live_gap
    )


# artifact/read的一页：text是若干条以换行结尾的记录，offset是本页第一条记录的序号，
# next_offset是下一页的起点，为None表示已到末尾。
class ArtifactPageResult(ProtocolModel):
    # 所读Artifact的引用，供读取方核对完整正文。
    artifact: PublicArtifactRef
    # 本页第一条记录的序号，从0开始，最大10000。
    offset: int = Field(ge=0, le=10000, strict=True)
    # 本页记录的文本，每条记录以换行结尾，最多24576个Unicode字符（24 × 1024）。
    text: str = Field(max_length=24 * 1024)
    # 下一页第一条记录的序号；为`None`表示已经读到末尾。
    next_offset: int | None = Field(default=None, ge=0, le=10000, strict=True)


def validate_server_output[ProtocolOutput: ProtocolModel](
    model: type[ProtocolOutput], value: object
) -> ProtocolOutput:
    """按合同解析服务端返回的结果：忽略合同里没有的字段，已知字段仍严格校验。

    供客户端一侧使用。忽略未知字段使旧客户端能读取新服务端增加了可选字段的结果。

    Args:
        model: 结果的合同类型。
        value: 已解析的JSON值（Response的`result`）。

    Returns:
        校验后的合同对象。

    Raises:
        pydantic.ValidationError: 已知字段不符合合同。
        TypeError、ValueError: `value`不能表示为JSON（含非有限数值）。
    """

    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return model.model_validate_json(encoded, extra="ignore")


def validate_protocol_input[ProtocolInput: ProtocolModel](
    model: type[ProtocolInput], value: object
) -> ProtocolInput:
    """按合同严格解析入站数据：不允许未知字段，按JSON语义校验。

    供App Server一侧使用。先序列化为JSON再校验：严格模式下，直接校验Python对象会拒绝本应由JSON
    字符串转换而来的UUID与时间，也会放过只有Python里才有的类型；经JSON一次即与线上行为一致。

    Args:
        model: 参数或结果的合同类型。
        value: 已解析的JSON值。

    Returns:
        校验后的合同对象。

    Raises:
        pydantic.ValidationError: 不符合合同（含出现未知字段）。
        TypeError、ValueError: `value`不能表示为JSON（含非有限数值）。
    """

    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return model.model_validate_json(encoded)
