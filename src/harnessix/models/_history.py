"""模型历史到线协议的共用映射：工具名别名、目录与预算说明，以及规范化的消息序列。

两个适配器都先用`messages_for`把历史Item转成中立的消息列表（user、assistant及其tool_calls、tool），
再各自转成服务的格式。工具名在线上使用可读别名（服务限制名称字符与长度），别名只由目录内的名称集合
决定；目录拒绝的调用以固定哨兵名回放。

不负责：具体服务的请求体格式（`_chat_mapping`、`_anthropic_mapping`）。
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any, Literal
from uuid import UUID

from harnessix.agent.completion_guard import without_non_answers
from harnessix.domain.errors import KernelError
from harnessix.models.contracts import ModelRequest

# encode_json在tool_result_text中定义，此处显式再导出供既有调用方使用。
from harnessix.models.tool_result_text import encode_json as encode_json
from harnessix.models.tool_result_text import tool_result_text
from harnessix.thread.models import (
    Item,
    ItemStatus,
    TextContent,
    ToolCallContent,
    ToolCallRejectionContent,
    ToolResultContent,
)
from harnessix.thread.tool_rejections import (
    RejectionReason,
    rejection_feedback,
    require_rejection_result,
)


class InvalidModelRequest(ValueError):
    """模型请求无法映射为合法的线上请求（历史不闭合、目录无效、请求过大等）；适配器映射为invalid_request。"""

    pass


# 目录拒绝的调用回放给模型时使用的工具名；与它同名的真实工具总是加摘要后缀，不会混淆。
REJECTED_TOOL_SENTINEL = "harnessix_rejected_tool_v1"
# 线上工具名的长度上限，单位字符；服务限制工具名的字符与长度，别名因此只用`[A-Za-z0-9_-]`且不超过
# 64 个字符。
_MAX_WIRE_NAME_CHARS = 64
# 名称冲突时附加的SHA-256摘要十六进制位数（8 位，即 32 比特）。
_SUFFIX_HEX_DIGITS = 8


def _readable(name: str, limit: int) -> str:
    """把工具名中`[A-Za-z0-9_-]`以外的字符逐个换成下划线，再截到`limit`个字符。

    Args:
        name: 原工具名。
        limit: 结果的最大字符数。

    Returns:
        可读片段；原名为空时为`tool`。
    """
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)[:limit] or "tool"


def _suffixed(name: str) -> str:
    """可读片段加原名精确UTF-8字节摘要的前8位；摘要不做Unicode规范化。

    结果形如`<可读片段>_<8位十六进制>`，可读片段截到 64 − 8 − 1 = 55 个字符，总长不超过 64。

    Args:
        name: 原工具名。

    Returns:
        带摘要后缀的线上别名。
    """
    stem = _readable(name, _MAX_WIRE_NAME_CHARS - _SUFFIX_HEX_DIGITS - 1)
    return f"{stem}_{hashlib.sha256(name.encode()).hexdigest()[:_SUFFIX_HEX_DIGITS]}"


def tool_alias(name: str) -> str:
    """单个工具名的可读线协议别名，不作为持久身份或执行权限。

    合法原名不变，其余字符逐个替换为下划线并截到64字符；模型照着工具名即可写对，
    不必抄写摘要。不同原名可能得到同一别名，目录内的一一对应由tool_aliases保证。
    拒绝哨兵只表达历史，别名与它相同的工具恒加后缀。

    Args:
        name: 原工具名。

    Returns:
        线上别名；与`REJECTED_TOOL_SENTINEL`相同时为带摘要后缀的形式。
    """
    alias = _readable(name, _MAX_WIRE_NAME_CHARS)
    return _suffixed(name) if alias == REJECTED_TOOL_SENTINEL else alias


def tool_aliases(names: Iterable[str]) -> dict[str, str]:
    """一份目录内原名到别名的一一映射，只由目录内的名字集合决定，与顺序无关。

    可读别名互不相同时直接使用；多个原名替换后相同时，本身就是该别名的合法原名保留它，
    其余加摘要后缀。加后缀后仍相同的目录由调用方整体拒绝。

    Args:
        names: 一份目录内的原工具名；重复的名字只算一次。

    Returns:
        原名到线上别名的映射。
    """
    readable = {name: tool_alias(name) for name in names}
    shared = {alias for alias, count in Counter(readable.values()).items() if count > 1}
    return {
        name: alias if alias not in shared or alias == name else _suffixed(name)
        for name, alias in readable.items()
    }


def wire_aliases(request: ModelRequest) -> dict[str, str]:
    """本次请求线上目录的原名到别名映射；工具定义、强制选择与历史投影共用。

    Args:
        request: 本次模型请求；目录取`request.wire_tools`。

    Returns:
        原名到线上别名的映射。
    """
    return tool_aliases(definition.name for definition in request.wire_tools)


def wire_directory(request: ModelRequest) -> dict[str, str]:
    """本次线上目录的别名到原名反向映射，顺序同目录；名称、Schema或别名冲突时整体拒绝。

    Args:
        request: 本次模型请求；目录取`request.wire_tools`。

    Returns:
        线上别名到原工具名的映射，按目录顺序；流解析用它把模型给出的名称还原为原名。

    Raises:
        InvalidModelRequest: 某个工具名为空或超过 256 个字符、两个工具得到同一别名，或输入
            Schema的`type`不是`object`。
    """
    aliases = wire_aliases(request)
    names: dict[str, str] = {}
    for definition in request.wire_tools:
        alias = aliases[definition.name]
        if (
            not definition.name
            or len(definition.name) > 256
            or alias in names
            or definition.input_schema.get("type") != "object"
        ):
            raise InvalidModelRequest("工具名称或输入 Schema 无效")
        names[alias] = definition.name
    return names


def callable_aliases(request: ModelRequest, names: dict[str, str]) -> list[str]:
    """按线上目录顺序列出本步可执行工具的别名；`names`是`wire_directory`返回的别名到原名映射。

    稳定目录下线上目录可以比本步可执行的工具多，目录说明只列出可执行的那些；未设稳定目录时两者相同。

    Args:
        request: 本次模型请求。
        names: `wire_directory`返回的别名到原名映射。

    Returns:
        可执行工具的别名，按目录顺序。
    """
    callable_names = {definition.name for definition in request.tools}
    return [alias for alias, name in names.items() if name in callable_names]


def require_tool_support(request: ModelRequest, *, supports_tool_calls: bool) -> None:
    """Provider不支持工具调用时，请求不能带工具，历史里也不能有工具调用、目录拒绝或工具结果。

    Args:
        request: 本次模型请求。
        supports_tool_calls: Provider是否支持工具调用。

    Raises:
        InvalidModelRequest: 不支持工具调用却有工具或工具历史。
    """
    if not supports_tool_calls and (
        request.tools
        or any(
            isinstance(i.content, ToolCallContent | ToolCallRejectionContent | ToolResultContent)
            for i in request.history
        )
    ):
        raise InvalidModelRequest("当前 Provider 不支持工具调用")


def _history_alias(tool: str, aliases: Mapping[str, str]) -> str:
    """历史调用沿用本次目录的别名；目录外的旧工具若与目录别名相同则加后缀，不让旧调用看似指向当前工具。

    Args:
        tool: 历史调用记录的原工具名。
        aliases: 本次线上目录的原名到别名映射。

    Returns:
        这次历史调用在线上消息里使用的工具名。
    """
    alias = aliases.get(tool)
    if alias is None:
        alias = tool_alias(tool)
        if alias in aliases.values():
            alias = _suffixed(tool)
    return alias


def current_tool_catalog_instruction(request: ModelRequest, aliases: Iterable[str]) -> str | None:
    """仅用本次广告别名澄清历史边界，不复制历史名称、参数或执行权限。

    说明已随历史持久化时（notes_in_history）不逐请求附加。历史里没有任何工具调用或目录拒绝时也
    不附加：没有旧调用需要与当前目录区分。

    Args:
        request: 本次模型请求。
        aliases: 本步可执行工具的线上别名，按目录顺序（`callable_aliases`的结果）。

    Returns:
        英文的目录说明文本（发给模型，内容必须逐字节稳定）；不需要附加时为None。
    """
    if request.notes_in_history or not any(
        isinstance(item.content, ToolCallContent | ToolCallRejectionContent)
        for item in request.history
    ):
        return None
    current = tuple(aliases)
    return (
        f"Current request tool catalog (wire aliases): {encode_json(current)}\n"
        "Only these aliases are callable in this request; historical tool calls do not grant "
        "current permission. "
    ) + _catalog_rules(
        current,
        request.tool_choice,
        None if request.forced_tool is None else wire_aliases(request)[request.forced_tool],
        request.tool_notice,
    )


def tool_catalog_update(
    names: Iterable[str],
    *,
    tool_choice: Literal["auto", "required"],
    forced_tool: str | None,
    notice: str | None,
) -> str:
    """持久目录说明的正文：自这一条起生效，直到更新的一条替换它。

    names是本步可执行工具的原名，只以线上别名出现；不复制历史名称、参数或执行权限。
    `agent.request_notes`在`notes_in_history`模式下把它写成历史Item。

    Args:
        names: 本步可执行工具的原名，按目录顺序。
        tool_choice: 本步的工具选择。
        forced_tool: 必须调用的工具原名；None表示不强制。
        notice: 目录受限的原因与解锁条件；None表示没有。

    Returns:
        英文的目录说明正文。
    """
    callable_names = tuple(names)
    # 与请求映射同一套别名规则（替换后相同的名字加后缀），说明里的名字才与模型看到的工具名一致。
    aliases = tool_aliases((*callable_names, *((forced_tool,) if forced_tool else ())))
    current = tuple(aliases[name] for name in callable_names)
    return (
        f"Callable tools from now on (wire aliases): {encode_json(current)}\n"
        "Only these aliases are callable until a newer host notice replaces this list; earlier "
        "tool calls in the history do not grant permission. "
    ) + _catalog_rules(
        current, tool_choice, None if forced_tool is None else aliases[forced_tool], notice
    )


def _catalog_rules(
    current: tuple[str, ...],
    tool_choice: Literal["auto", "required"],
    forced_alias: str | None,
    notice: str | None,
) -> str:
    """两种目录说明共用的后半段：拒绝标记、受限原因与选择约束；强制工具以线上别名给出。

    依次写出：拒绝哨兵不是可调用工具；目录为空时说明没有可调用工具；有受限原因时附上原因；最后按
    强制、`required`、`auto`三种情况之一写出工具选择约束（强制优先）。

    Args:
        current: 本步可执行工具的线上别名。
        tool_choice: 本步的工具选择。
        forced_alias: 必须调用的工具的线上别名；None表示不强制。
        notice: 目录受限的原因；None表示没有。

    Returns:
        英文的说明文本。
    """
    note = "harnessix_rejected_tool_v1 is a history-only rejection sentinel, not a callable tool. "
    if not current:
        note += "No tools are callable. "
    if notice is not None:
        note += f"Why the catalog is restricted now: {notice} "
    if forced_alias is not None:
        return note + (
            f"Tool choice: forced ({encode_json(forced_alias)}). You must "
            "call this tool; a text-only completion does not satisfy forced tool choice."
        )
    if tool_choice == "required":
        return note + (
            "Tool choice: required. You must call at least one tool from this catalog; "
            "a text-only completion does not satisfy required tool choice."
        )
    return note + (
        "Tool choice: auto. Tool use is optional; if available tools cannot provide enough "
        "evidence, end honestly with the limitation rather than inventing tools or results."
    )


def budget_instruction(request: ModelRequest) -> str | None:
    """宿主账本的当前事实，不替代 Runtime 的预算准入或实际用量核验。

    预算关口已随历史持久化时（notes_in_history）不逐请求附加。

    说明由三段组成：
    1. 总是给出剩余Token = max(0, `Budget.max_tokens` − 已记账的输入加输出Token)，以及剩余模型调用
       次数（`remaining_calls`；没有时为 max(0, `Budget.max_steps` − `step` + 1)）；
    2. `input_tokens_upper_bound`不为None时，给出本次请求的保守输入上界；
    3. `affordable_requests`不为None时，给出按上一请求大小估算还能负担的请求数。

    Args:
        request: 本次模型请求。

    Returns:
        英文的预算说明（发给模型）；`consumed_usage`为None或`notes_in_history`为真时为None。
    """
    if request.consumed_usage is None or request.notes_in_history:
        return None
    # 第 1 段：剩余Token（不小于 0）与剩余模型调用次数。
    remaining = max(0, request.budget.max_tokens - request.consumed_usage.total_tokens)
    steps = (
        request.remaining_calls
        if request.remaining_calls is not None
        else max(0, request.budget.max_steps - request.step + 1)
    )
    note = (
        f"Runtime budget: {remaining} cumulative input+output tokens and {steps} model calls "
        "remain, including this request and repeated history. Use the current catalog only. "
        "Budget investigation, patch, validation, possible repair and review together; batch "
        "independent reads and avoid repeated no-match searches."
    )
    # 第 2 段：本次请求的保守输入上界。
    if request.input_tokens_upper_bound is not None:
        note += (
            f" This request's conservative input bound is {request.input_tokens_upper_bound} "
            "tokens, not observed usage. Repeated input can exhaust the turn before the call "
            "limit; reserve input and output for validation, repair and final review. "
            "Narrow investigation when needed; never patch without source evidence."
        )
    # 第 3 段：按上一请求大小估算的可负担请求数。
    if request.affordable_requests is not None:
        note += (
            f" At the size of the last request about {request.affordable_requests} requests fit, "
            "including this one; patch, run_profile and review need at least three, so patch as "
            "soon as observed source shows the cause."
        )
    return note


def _public_result(content: ToolResultContent, rejection: RejectionReason | None) -> dict[str, Any]:
    """工具结果发给模型的公开字段；目录拒绝的固定结果只把说明换成给模型的英文反馈。

    持久结果、回放校验与界面不变；反馈由拒绝原因唯一确定，不随当前目录变化，历史前缀保持稳定。

    Args:
        content: 工具结果。
        rejection: 这次调用的目录拒绝原因；None表示是真实调用的结果。

    Returns:
        只含`outcome`、`output`、`error`、`diff_artifact`的JSON字典；拒绝结果的`error.message`
        换成`rejection_feedback`给出的英文反馈。

    Raises:
        InvalidModelRequest: 拒绝结果不符合固定合同（`require_rejection_result`拒绝）。
    """
    fields = {"outcome", "output", "error", "diff_artifact"}
    if rejection is None:
        return content.model_dump(mode="json", include=fields)
    # 先核对固定合同再序列化：不符合合同的拒绝结果不进入任何线上正文。
    try:
        require_rejection_result(content)
    except KernelError:
        raise InvalidModelRequest("拒绝工具结果不符合固定合同") from None
    public = content.model_dump(mode="json", include=fields)
    public["error"]["message"] = rejection_feedback(rejection)
    return public


def messages_for(
    request: ModelRequest, *, tool_result_format: Literal["json", "text"] = "json"
) -> list[dict[str, Any]]:
    """私有规范化视图：完成消息、工具组及配对；不包含任何 SDK 对象。

    工具结果默认为规范JSON；text只改变发给模型的正文，持久结果与回放不变。转换规则见
    `_MessageBuilder`。

    Args:
        request: 本次模型请求。
        tool_result_format: 工具结果正文格式：`json`或`text`。

    Returns:
        规范化的消息列表。

    Raises:
        InvalidModelRequest: 历史含未完成或不支持的Item、调用与结果没有一一配对、结果组被打断、
            拒绝结果不符合固定合同，或历史为空。
    """
    builder = _MessageBuilder(wire_aliases(request), tool_result_format)
    for item in without_non_answers(request.history):
        builder.add(item)
    return builder.finish()


class _MessageBuilder:
    """把模型历史Item按顺序转换成Chat风格的消息列表。

    - 用户消息成为`user`消息；连续的助手文本与工具调用合并进同一条`assistant`消息，调用放在
      `tool_calls`里，ID为`call_`加调用ID的十六进制串。
    - 目录拒绝也作为调用出现，名称是`REJECTED_TOOL_SENTINEL`，参数为`{}`。
    - 每个结果成为一条`tool`消息，正文是公开字段的规范JSON（`tool_result_format`为`text`时是文本）。
    - 结果组开始后，在全部调用配对结果之前不能插入其他消息；用户消息之前不能有未配对的调用。
    """

    def __init__(
        self, aliases: dict[str, str], tool_result_format: Literal["json", "text"]
    ) -> None:
        """建立空的转换状态。

        Args:
            aliases: 本次线上目录的原名到别名映射，用于历史调用的名称。
            tool_result_format: 工具结果正文的格式：`json`为规范JSON，`text`为紧凑文本
                （`tool_result_text`）。
        """
        self._aliases = aliases
        self._encode_result = tool_result_text if tool_result_format == "text" else encode_json
        # 已完成的消息，按历史顺序。
        self._messages: list[dict[str, Any]] = []
        # 正在累积的助手消息（连续的助手文本与工具调用合并进这一条）；None表示当前没有。
        self._assistant: dict[str, Any] | None = None
        # 已出现调用、还没有配对结果的调用ID。
        self._pending_call_ids: set[UUID] = set()
        # 目录拒绝的调用ID到拒绝原因；它们的结果换成固定的英文反馈。
        self._rejections: dict[UUID, RejectionReason] = {}
        # 历史里出现过的全部调用ID，用于拒绝重复的调用身份。
        self._seen_call_ids: set[UUID] = set()
        # 为真表示正处在一组工具结果之中：在全部调用配对之前不能插入其他消息。
        self._is_taking_results = False

    def add(self, item: Item) -> None:
        """按Item类型转换下一条历史Item。

        工具结果交给`_add_result`；其他Item先检查没有打断未配对完的结果组，然后：用户消息要求之前的
        调用都已配对并结束当前助手消息；助手文本并入当前助手消息；工具调用与目录拒绝交给`_add_call`。

        Args:
            item: 下一条历史Item。

        Raises:
            InvalidModelRequest: Item未完成、打断了结果组、用户消息前有未配对的调用、Item类型不受
                支持，或`_add_result`、`_add_call`拒绝。
        """
        if item.status != ItemStatus.COMPLETED:
            raise InvalidModelRequest("History 含未完成 Item")
        content = item.content
        if isinstance(content, ToolResultContent):
            self._add_result(content)
            return
        if self._is_taking_results and self._pending_call_ids:
            raise InvalidModelRequest("工具结果组不可被其他消息打断")
        self._is_taking_results = False
        if isinstance(content, TextContent) and content.kind == "user_message":
            if self._pending_call_ids:
                raise InvalidModelRequest("工具调用缺少结果")
            self._flush_assistant()
            self._messages.append({"role": "user", "content": content.text})
        elif isinstance(content, TextContent) and content.kind == "assistant_message":
            self._open_assistant()["content"] += content.text
        elif isinstance(content, ToolCallContent | ToolCallRejectionContent):
            self._add_call(content)
        else:
            raise InvalidModelRequest("History 含不支持的 Item 类型")

    def finish(self) -> list[dict[str, Any]]:
        """结束转换：不能留下未配对的调用，最后一条助手消息照常加入，结果不能为空。

        Returns:
            完整的消息列表。

        Raises:
            InvalidModelRequest: 还有调用没有结果，或历史转换后没有任何消息。
        """
        if self._pending_call_ids:
            raise InvalidModelRequest("工具调用缺少结果")
        self._flush_assistant()
        if not self._messages:
            raise InvalidModelRequest("History 不能为空")
        return self._messages

    def _add_result(self, content: ToolResultContent) -> None:
        """工具结果必须对应一个尚未配对的调用；先结束当前助手消息，再加入`tool`消息。

        Args:
            content: 工具结果内容。

        Raises:
            InvalidModelRequest: 结果没有对应的未配对调用，或拒绝结果不符合固定合同。
        """
        if content.call_id not in self._pending_call_ids:
            raise InvalidModelRequest("工具结果缺少唯一配对调用")
        public = _public_result(content, self._rejections.get(content.call_id))
        self._flush_assistant()
        self._is_taking_results = True
        self._pending_call_ids.remove(content.call_id)
        self._messages.append(
            {
                "role": "tool",
                "tool_call_id": "call_" + content.call_id.hex,
                "content": self._encode_result(public),
            }
        )

    def _add_call(self, content: ToolCallContent | ToolCallRejectionContent) -> None:
        """把工具调用或目录拒绝加进当前助手消息的`tool_calls`；调用ID在历史内唯一。

        Args:
            content: 工具调用或目录拒绝内容。

        Raises:
            InvalidModelRequest: 调用ID在历史里已经出现过。
        """
        if content.call_id in self._seen_call_ids:
            raise InvalidModelRequest("工具调用身份重复")
        self._pending_call_ids.add(content.call_id)
        self._seen_call_ids.add(content.call_id)
        if isinstance(content, ToolCallRejectionContent):
            self._rejections[content.call_id] = content.reason
        self._open_assistant().setdefault("tool_calls", []).append(
            {
                "id": "call_" + content.call_id.hex,
                "type": "function",
                "function": {
                    # 拒绝标记仅表达闭合历史，不参与广告或重新计算别名。
                    "name": _history_alias(content.tool, self._aliases)
                    if isinstance(content, ToolCallContent)
                    else REJECTED_TOOL_SENTINEL,
                    "arguments": encode_json(content.arguments)
                    if isinstance(content, ToolCallContent)
                    else "{}",
                },
            }
        )

    def _open_assistant(self) -> dict[str, Any]:
        """返回当前的助手消息；还没有时新建一条正文为空的助手消息。

        Returns:
            当前助手消息。
        """
        if self._assistant is None:
            self._assistant = {"role": "assistant", "content": ""}
        return self._assistant

    def _flush_assistant(self) -> None:
        """把当前的助手消息（如有）加入消息列表。"""
        if self._assistant is not None:
            self._messages.append(self._assistant)
            self._assistant = None
