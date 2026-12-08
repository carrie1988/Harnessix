"""按需加载的工具（ADR 0209）：内置`tool_search`的契约、加载结果与已加载集合。

宿主经`ToolGateway.deferred`声明哪些工具按需加载。这些工具已经登记、可以执行，只是加载之前不进模型
请求；模型调用`tool_search`按名称或关键词加载，加载了哪些工具写进这次调用的持久结果。已加载集合每次都
从Thread的持久结果推出，不另存状态，所以恢复、重试与Fork得到相同的集合。

本模块不负责：决定哪些工具按需加载（宿主）、把工具放进请求（`ToolCatalog`）、记录结果
（`ToolCallExecutor`）。
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import chain
from uuid import UUID

from pydantic import Field, JsonValue, ValidationError

from harnessix.agent.model_input_budget import tool_document
from harnessix.agent.tool_gateway import DeferredTools
from harnessix.context.engine import estimate_tokens
from harnessix.domain.errors import AgentFailure, KernelError
from harnessix.domain.models import ContractModel, EffectClass, RiskLevel, ToolDescriptor
from harnessix.thread.models import Item, Thread, ToolCallContent, ToolResultContent, Turn

# 内置工具名。
TOOL_SEARCH_TOOL = "tool_search"
# 内置工具的契约版本；参数或结果的结构变化时升版本。
TOOL_SEARCH_VERSION = "harnessix.tool-search/v1"
# 同时保持加载的按需工具个数上限：超过时最早加载的先卸下，请求里的工具数因此有上界。
MAX_LOADED_TOOLS = 64
# 一次按名称加载的上限，多出的名称不处理。
MAX_SELECTED_NAMES = 20
# 一次按关键词加载的上限：至多加载得分最高的5个。
MAX_KEYWORD_MATCHES = 5
# 结果里每个工具的说明：折叠空白后最多200个Unicode字符。
_MAX_RESULT_DESCRIPTION_CHARS = 200
# 按名称加载的写法：`select:名称1,名称2`。
_SELECT_PREFIX = "select:"
# 关键词之间的分隔：空白与常见标点；名称里的`_`、`.`、`-`不拆开，按子串匹配。
_KEYWORD_SEPARATORS = re.compile(r"[\s,;:/|()\[\]{}\"'`]+")
# 关键词个数上限：多出的关键词不参与打分。
_MAX_KEYWORDS = 16
# 关键词里有这些字符时，模型写的是名称的一部分（如`git_log`、`mcp__git__`），按整个名称的子串匹配。
_NAME_PUNCTUATION = re.compile(r"[_.\-]")
# 名称与说明按这些字符切成词，ASCII关键词按词匹配，避免`log`命中`catalog`这类词中间的字母。
_WORD_SPLIT = re.compile(r"[^0-9a-z]+")
# 关键词至少这么多个字符时，词以它开头也算命中（`log`命中`logs`）。
_MIN_PREFIX_CHARS = 3
# 关键词以词开头、只多出至多这么多个字符时也算命中（`commits`命中`commit`）。
_MAX_INFLECTION_CHARS = 2
# 关键词等于工具全名时的权重。
_FULL_NAME_POINTS = 10
# 关键词命中名称（名称的一个词，或含`_NAME_PUNCTUATION`时名称的子串）时的权重。
_NAME_POINTS = 3
# 关键词没命中名称、只命中说明时的权重。
_DESCRIPTION_POINTS = 1
# 限定名各段之间的分隔：宿主常把来源写成名称前缀（如`mcp__server__tool`），点名时只写了后面几段，
# 只要恰好对应一个按需工具，也按那个工具加载。
_QUALIFIER_SEPARATOR = "__"
# 每个没认出的名称至多附上几个名称相近的按需工具。
_MAX_SUGGESTIONS_PER_NAME = 3
# 名称相近的下限：`difflib`的相似度比值（0到1）。
_SUGGESTION_CUTOFF = 0.6

# 发给模型的工具说明（英文，属于发给模型的文字）。宿主列出按需加载的工具名称，这里不重复列出。
# 宿主的清单可能只列出一部分，也可能因窗口太小没有放进本步：只写“可能列出了一些”，并指明其余的用
# 关键词找。此前写成“这些工具在指令里按名字列出”，清单没放进来时模型会先去工作区找说明
# （2026-12-08 诊断，ADR 0209第2版）。
_DESCRIPTION = (
    "Load tools that are available on demand. They are not offered in the request, so they "
    "cannot be called until loaded. The instructions may list some of them by name; find "
    "the others with keywords. "
    'Use query "select:name1,name2" to load tools by exact name (at most 20), or give '
    "keywords to load the best matches (at most 5). Loaded tools are offered from the next "
    "step and stay available for the rest of the session, unless too many are loaded: then "
    "the earliest loaded ones are unloaded and can be loaded again."
)
# 结果里的下一步说明（英文，属于发给模型的文字），以下各句按情况拼接。这一句：加载了工具。
_LOADED_NOTE = "The loaded tools are offered from the next step; call them then."
# 没有加载任何工具。
_NOTHING_LOADED_NOTE = (
    "No tool available on demand matched. Try other keywords, or load by exact name with "
    '"select:name" using a name from the list of tools available on demand.'
)
# 点名的名称里有不是按需加载的工具。
_UNKNOWN_NOTE = (
    " Names in unknown are not tools available on demand; tools already offered in the "
    "request can be called directly."
)
# 有名称相近的按需工具可以建议。
_SUGGESTED_NOTE = (
    " Tools in suggested have similar names; load one by its exact name if it is the tool you need."
)
# 有点名只写了名称后段，已按唯一对应的完整名称加载。
_RESOLVED_NOTE = (
    " Names in resolved were completed to the full tool name; call the tools by their full names."
)
# 有工具因字节上限没有加载。
_OVER_LIMIT_NOTE = (
    " Tools in over_limit were not loaded because the loaded tool definitions would exceed "
    "the context limit; load fewer tools at a time."
)
# 有较早加载的工具因上限被卸下。
_UNLOADED_NOTE = " Tools in unloaded were loaded earlier and are no longer offered."
# 点名超过`MAX_SELECTED_NAMES`个，多出的没有处理。
_TRUNCATED_NOTE = f" Only the first {MAX_SELECTED_NAMES} names were used."


class ToolSearchInput(ContractModel):
    """`tool_search`的参数。"""

    # `select:名称1,名称2`按名称加载，其他文字按关键词搜索；1到1000个Unicode字符。
    query: str = Field(min_length=1, max_length=1000)


def tool_search_descriptor() -> ToolDescriptor:
    """返回内置`tool_search`工具的契约：只读、低风险、不需要审批、不并行。

    加载只改变本会话之后的请求里有哪些工具，不执行任何宿主工具，所以不需要审批。

    Returns:
        每次调用新建的契约，内容固定。
    """
    return ToolDescriptor(
        name=TOOL_SEARCH_TOOL,
        version=TOOL_SEARCH_VERSION,
        description=_DESCRIPTION,
        input_schema=ToolSearchInput.model_json_schema(),
        effect_class=EffectClass.READ_ONLY,
        risk_level=RiskLevel.LOW,
        requires_idempotency=False,
        requires_approval=False,
        supports_reconciliation=False,
        supports_parallel_calls=False,
    )


def deferred_tool_set(
    deferred: DeferredTools | None, host_definitions: Sequence[ToolDescriptor]
) -> DeferredToolSet | None:
    """核对宿主声明的按需加载，建成按需工具集合。

    名称必须非空、都是网关两层登记的工具（不能是内置工具），字节上限必须是至少为1的整数。

    Args:
        deferred: 宿主声明的按需加载；None表示没有。
        host_definitions: 网关两层登记的全部工具契约（不含内置工具），按登记顺序，名称已核对唯一。

    Returns:
        按需工具集合，工具按登记顺序；`deferred`为None时为None。

    Raises:
        KernelError: `tool_deferral_invalid`，以上任一条不满足。
    """
    if deferred is None:
        return None
    names, limit = deferred.names, deferred.max_loaded_bytes
    if (
        type(names) is not frozenset
        or not names
        or not names <= {definition.name for definition in host_definitions}
        or type(limit) is not int
        or limit < 1
    ):
        raise KernelError(
            "tool_deferral_invalid", "按需加载的工具必须是宿主工具网关登记的工具，字节上限至少为1"
        )
    return DeferredToolSet(
        [definition for definition in host_definitions if definition.name in names], limit
    )


@dataclass(frozen=True, slots=True)
class _Selection:
    """一次`tool_search`按查询选出的工具。

    Attributes:
        matched: 要加载的按需工具名，按选择顺序，互不相同。
        unknown: 点名但认不出是哪个按需工具的名称。
        resolved: 点名只写了名称后段的，从所写名称到唯一对应的完整名称。
        suggested: 与`unknown`里的名称相近、这次没有加载的按需工具名。
        truncated: 点名超过`MAX_SELECTED_NAMES`个，多出的没有处理。
    """

    matched: list[str]
    unknown: list[str] = field(default_factory=list)
    resolved: dict[str, str] = field(default_factory=dict)
    suggested: list[str] = field(default_factory=list)
    truncated: bool = False


class _DeferredNames:
    """按需工具的名称：认出点名对应哪个工具，认不出时找名称相近的。

    生命周期：随`DeferredToolSet`创建，构造后只读。

    Attributes:
        无公开属性。
    """

    def __init__(self, names: Sequence[str]) -> None:
        """记下按需工具名（按登记顺序）与各名称的后几段。

        Args:
            names: 按需工具名，按登记顺序，互不相同。
        """
        self._ordered = tuple(names)
        self._owned = frozenset(names)
        self._suffix_owners = _suffix_owners(names)

    def select(self, names: Sequence[str]) -> _Selection:
        """按点名选出要加载的按需工具。

        只处理前`MAX_SELECTED_NAMES`个名称。名称是按需工具时直接选中；不是时，若它是恰好一个按需工具
        名称的后几段（以`_QUALIFIER_SEPARATOR`分段），按那个工具选中并记入`resolved`；仍认不出的记入
        `unknown`，并为它附上名称相近的按需工具。

        Args:
            names: 点名的名称，去掉首尾空白，不为空，互不相同。

        Returns:
            选中的工具保持点名顺序、互不相同；`suggested`不含这次选中的工具。
        """
        matched: list[str] = []
        unknown: list[str] = []
        resolved: dict[str, str] = {}
        for name in names[:MAX_SELECTED_NAMES]:
            full = self._full_name(name)
            if full is None:
                unknown.append(name)
                continue
            if full != name:
                resolved[name] = full
            if full not in matched:
                matched.append(full)
        suggested = [name for name in self._suggestions(unknown) if name not in matched]
        return _Selection(
            matched=matched,
            unknown=unknown,
            resolved=resolved,
            suggested=suggested,
            truncated=len(names) > MAX_SELECTED_NAMES,
        )

    def _full_name(self, name: str) -> str | None:
        """点名对应的按需工具：名称本身，或以它为后几段的唯一一个按需工具。

        Args:
            name: 点名的名称。

        Returns:
            按需工具的完整名称；认不出或对应不止一个时为None。
        """
        if name in self._owned:
            return name
        owners = self._suffix_owners.get(name, ())
        return owners[0] if len(owners) == 1 else None

    def _suggestions(self, unknown: Sequence[str]) -> list[str]:
        """为认不出的名称找名称相近的按需工具。

        每个名称：以它为后几段的按需工具（对应不止一个时），加上`difflib`相似度不低于
        `_SUGGESTION_CUTOFF`的至多`_MAX_SUGGESTIONS_PER_NAME`个按需工具。

        Args:
            unknown: 认不出的名称，按点名顺序。

        Returns:
            建议的按需工具名，按名称与相似度排列，互不相同。
        """
        suggested: list[str] = []
        for name in unknown:
            suggested.extend(self._suffix_owners.get(name, ()))
            suggested.extend(
                difflib.get_close_matches(
                    name, self._ordered, n=_MAX_SUGGESTIONS_PER_NAME, cutoff=_SUGGESTION_CUTOFF
                )
            )
        return _unique(suggested)


class DeferredToolSet:
    """一个Runtime的按需加载工具：契约、每个定义的大小与已加载定义的上限。

    生命周期：`AgentRuntime`构造时由`ToolCatalog`创建，随Runtime存续。构造后只读，可在任意Task中调用。

    Attributes:
        names: 按需加载的工具名。
    """

    def __init__(self, definitions: Sequence[ToolDescriptor], max_loaded_bytes: int) -> None:
        """记下按需加载的工具契约（按登记顺序）与字节上限，并算好每个定义在请求里的大小。

        Args:
            definitions: 按需加载的工具契约，按登记顺序；名称已核对唯一。
            max_loaded_bytes: 已加载定义合计的上限（`tool_document`的UTF-8字节数）。
        """
        self._definitions = tuple(definitions)
        self._by_name: Mapping[str, ToolDescriptor] = {d.name: d for d in self._definitions}
        self._sizes = {d.name: estimate_tokens(tool_document(d)) for d in self._definitions}
        self._name_index = _DeferredNames(tuple(self._by_name))
        self._max_loaded_bytes = max_loaded_bytes
        self.names = frozenset(self._by_name)

    def loaded(self, thread: Thread, turn: Turn) -> frozenset[str]:
        """从Thread的持久结果推出当前已加载的按需工具。

        Args:
            thread: 当前Thread投影。
            turn: 正在准备模型步骤的Turn；可能比`thread`里的同一Turn更新。

        Returns:
            已加载的按需工具名：按最近加载的往前取，个数与定义合计都在上限之内。
        """
        return self._within_limits(self._recent_loads(thread, turn))

    def search(self, call: ToolCallContent, thread: Thread, turn: Turn) -> ToolResultContent:
        """执行一次`tool_search`：按名称或关键词选出要加载的工具，写成调用的结果。

        步骤：
        1. 解析参数；`query`去掉首尾空白后为空或不符合契约时返回失败结果。
        2. `select:`开头时按名称取（至多`MAX_SELECTED_NAMES`个，见`_select_names`），否则按关键词取
           得分最高的至多`MAX_KEYWORD_MATCHES`个。
        3. 按顺序放入本次加载，放不进字节上限的记入`over_limit`（第一个总能放入）。
        4. 与加载前的集合比较，得出因上限卸下的工具。

        Args:
            call: `tool_search`调用，契约已核对。
            thread: 当前Thread投影。
            turn: 调用所在的Turn。

        Returns:
            成功结果，`output`含`loaded`、`tools`（每个的名称与一行说明）、`unknown`、`resolved`、
            `suggested`、`over_limit`、`unloaded`与`note`（下一步怎么做）；参数无效时是失败结果，错误码
            `tool_invalid_arguments`。
        """
        query = _query(call)
        if not query:
            return ToolResultContent(
                call_id=call.call_id,
                outcome="failed",
                error=AgentFailure(code="tool_invalid_arguments", message="tool_search参数无效"),
            )
        selection = self._select(query)
        loaded, over_limit = self._fit(selection.matched)
        unloaded = self._unloaded_by(loaded, thread, turn)
        output: dict[str, JsonValue] = {
            "loaded": list(loaded),
            "tools": [
                {"name": name, "description": _one_line(self._by_name[name].description)}
                for name in loaded
            ],
            "unknown": list(selection.unknown),
            "resolved": {name: full for name, full in selection.resolved.items()},
            "suggested": list(selection.suggested),
            "over_limit": list(over_limit),
            "unloaded": list(unloaded),
            "note": _note(selection, loaded=loaded, over_limit=over_limit, unloaded=unloaded),
        }
        return ToolResultContent(call_id=call.call_id, outcome="succeeded", output=output)

    def _select(self, query: str) -> _Selection:
        """按查询选出要加载的按需工具。

        Args:
            query: 去掉首尾空白后的非空查询；`select:`开头（不区分大小写）时按名称，否则按关键词。

        Returns:
            按名称时：`_select_names`的结果；按关键词时：`_keyword_matches`的结果。
        """
        if not query.lower().startswith(_SELECT_PREFIX):
            return _Selection(matched=_keyword_matches(query, self._definitions))
        names = _unique(n.strip() for n in query[len(_SELECT_PREFIX) :].split(",") if n.strip())
        return self._name_index.select(names)

    def _unloaded_by(self, loaded: Sequence[str], thread: Thread, turn: Turn) -> list[str]:
        """这次加载`loaded`后因上限卸下的工具。

        Args:
            loaded: 这次加载的工具名，已在字节上限之内。
            thread: 当前Thread投影。
            turn: 调用所在的Turn。

        Returns:
            加载前在已加载集合里、加载后不在的工具名，按最近一次加载从早到晚排列。
        """
        recent = self._recent_loads(thread, turn)
        before = self._within_limits(recent)
        after = self._within_limits([name for name in recent if name not in loaded] + [*loaded])
        return [name for name in recent if name in before and name not in after]

    def _fit(self, matched: Sequence[str]) -> tuple[list[str], list[str]]:
        """按顺序把匹配的工具放进本次加载：合计不超过字节上限的放入，第一个总能放入。

        放入的工具都是最近加载的，`_within_limits`从最近的往前取时一定全部保留。

        Args:
            matched: 要加载的按需工具名，按选择顺序，互不相同。

        Returns:
            （放入的，放不进的），各自保持`matched`的顺序。
        """
        loaded: list[str] = []
        over_limit: list[str] = []
        total = 0
        for name in matched:
            size = self._sizes[name]
            if self._over_limit(len(loaded), total, size):
                over_limit.append(name)
                continue
            loaded.append(name)
            total += size
        return loaded, over_limit

    def _within_limits(self, recent: Sequence[str]) -> frozenset[str]:
        """从最近加载的往前取，直到再取一个就超过个数或字节上限；最近的一个总是保留。

        Args:
            recent: 已加载的名称，按最近一次加载从早到晚排列，互不相同。

        Returns:
            保留的名称。
        """
        kept: list[str] = []
        total = 0
        for name in reversed(recent):
            size = self._sizes[name]
            if self._over_limit(len(kept), total, size):
                break
            kept.append(name)
            total += size
        return frozenset(kept)

    def _over_limit(self, count: int, total: int, size: int) -> bool:
        """判断再加一个定义是否超过个数或字节上限；一个都没有时不超过。

        Args:
            count: 已有的定义个数。
            total: 已有定义合计的字节数。
            size: 要加的定义的字节数。

        Returns:
            超过上限时为True。
        """
        return count > 0 and (count == MAX_LOADED_TOOLS or total + size > self._max_loaded_bytes)

    def _recent_loads(self, thread: Thread, turn: Turn) -> list[str]:
        """Thread里成功的`tool_search`结果加载过的按需工具，按最近一次加载从早到晚排列，互不相同。

        依次读取Fork快照与各Turn（`turn`代替Thread里同一Turn的旧投影）的Item，只看仍是按需加载的名称。

        Args:
            thread: 当前Thread投影。
            turn: 正在准备模型步骤或执行调用的Turn。

        Returns:
            加载过的按需工具名。
        """
        search_calls: set[UUID] = set()
        # dict保持插入顺序；重新加载时先删后插，排到最后。
        recent: dict[str, None] = {}
        for item in _thread_items(thread, turn):
            content = item.content
            if isinstance(content, ToolCallContent) and content.tool == TOOL_SEARCH_TOOL:
                search_calls.add(content.call_id)
            elif (
                isinstance(content, ToolResultContent)
                and content.call_id in search_calls
                and content.outcome == "succeeded"
            ):
                for name in _loaded_names(content.output):
                    if name in self._by_name:
                        recent.pop(name, None)
                        recent[name] = None
        return list(recent)


def _query(call: ToolCallContent) -> str:
    """取`tool_search`调用的查询。

    Args:
        call: `tool_search`调用。

    Returns:
        去掉首尾空白的`query`；参数不符合契约时为空串。
    """
    try:
        return ToolSearchInput.model_validate(call.arguments).query.strip()
    except ValidationError:
        return ""


def _note(
    selection: _Selection,
    *,
    loaded: Sequence[str],
    over_limit: Sequence[str],
    unloaded: Sequence[str],
) -> str:
    """拼出结果里的下一步说明。

    Args:
        selection: 按查询选出的工具。
        loaded: 这次加载的工具名。
        over_limit: 因字节上限没有加载的工具名。
        unloaded: 因上限卸下的工具名。

    Returns:
        发给模型的英文说明。
    """
    note = _LOADED_NOTE if loaded else _NOTHING_LOADED_NOTE
    note += _RESOLVED_NOTE if selection.resolved else ""
    note += _UNKNOWN_NOTE if selection.unknown else ""
    note += _SUGGESTED_NOTE if selection.suggested else ""
    note += _OVER_LIMIT_NOTE if over_limit else ""
    note += _UNLOADED_NOTE if unloaded else ""
    return note + (_TRUNCATED_NOTE if selection.truncated else "")


def _thread_items(thread: Thread, turn: Turn) -> Iterable[Item]:
    """按持久顺序给出Fork快照与各Turn的Item。

    Args:
        thread: 当前Thread投影。
        turn: 代替Thread里同一Turn的投影；不在其中时排在最后。

    Returns:
        依次是Fork快照与各Turn的Item。
    """
    snapshot = thread.fork_snapshot.items if thread.fork_snapshot is not None else ()
    turns = [turn if existing.turn_id == turn.turn_id else existing for existing in thread.turns]
    if all(existing.turn_id != turn.turn_id for existing in thread.turns):
        turns.append(turn)
    return chain(snapshot, *(existing.items for existing in turns))


def _loaded_names(output: JsonValue) -> tuple[str, ...]:
    """取`tool_search`结果里`loaded`列出的名称。

    Args:
        output: 成功的`tool_search`结果的`output`。

    Returns:
        `loaded`里的字符串；结构不符时为空。
    """
    if not isinstance(output, dict):
        return ()
    loaded = output.get("loaded")
    if not isinstance(loaded, list):
        return ()
    return tuple(name for name in loaded if isinstance(name, str))


def _suffix_owners(names: Iterable[str]) -> dict[str, tuple[str, ...]]:
    """按需工具名称的后几段到拥有它的工具：`a__b__c`有后段`b__c`与`c`。

    Args:
        names: 按需工具名，按登记顺序。

    Returns:
        每个后段对应的工具名，按登记顺序；不含名称本身。
    """
    owners: dict[str, list[str]] = {}
    for name in names:
        parts = name.split(_QUALIFIER_SEPARATOR)
        for start in range(1, len(parts)):
            suffix = _QUALIFIER_SEPARATOR.join(parts[start:])
            if suffix:
                owners.setdefault(suffix, []).append(name)
    return {suffix: tuple(owned) for suffix, owned in owners.items()}


@dataclass(frozen=True, slots=True)
class _Searchable:
    """一个按需工具参与关键词匹配的文字，都已转成小写。

    Attributes:
        name: 工具全名。
        name_words: 全名按`_WORD_SPLIT`切出的词。
        description: 工具说明。
        description_words: 说明按`_WORD_SPLIT`切出的词。
    """

    name: str
    name_words: frozenset[str]
    description: str
    description_words: frozenset[str]

    @classmethod
    def of(cls, definition: ToolDescriptor) -> _Searchable:
        """取工具契约里参与匹配的文字。

        Args:
            definition: 按需加载的工具契约。

        Returns:
            小写的全名、说明与切出的词。
        """
        name, description = definition.name.lower(), definition.description.lower()
        return cls(
            name=name,
            name_words=frozenset(w for w in _WORD_SPLIT.split(name) if w),
            description=description,
            description_words=frozenset(w for w in _WORD_SPLIT.split(description) if w),
        )


def _keyword_matches(query: str, definitions: Sequence[ToolDescriptor]) -> list[str]:
    """按关键词选出要加载的按需工具。

    先比命中了几个关键词，再比权重（见`_keyword_points`），都相同按登记顺序；只取命中个数不少于最多者
    一半的，至多`MAX_KEYWORD_MATCHES`个。没有任何关键词命中的工具不返回。

    Args:
        query: 关键词文字。
        definitions: 按需加载的工具，按登记顺序。

    Returns:
        选中的工具名，按排序先后。
    """
    keywords = _unique(word for word in _KEYWORD_SEPARATORS.split(query.lower()) if word)
    keywords = keywords[:_MAX_KEYWORDS]
    scored: list[tuple[int, int, int, str]] = []
    for index, definition in enumerate(definitions):
        searchable = _Searchable.of(definition)
        points = [_keyword_points(word, searchable) for word in keywords]
        hits = sum(1 for point in points if point)
        if hits:
            scored.append((-hits, -sum(points), index, definition.name))
    scored.sort()
    most = -scored[0][0] if scored else 0
    return [name for hits, _, _, name in scored if -hits * 2 >= most][:MAX_KEYWORD_MATCHES]


def _keyword_points(word: str, tool: _Searchable) -> int:
    """一个关键词对一个工具的权重。

    等于全名得`_FULL_NAME_POINTS`。否则先看名称：含`_NAME_PUNCTUATION`或非ASCII的关键词按全名的子串，
    其余按名称的词（`_word_matches`），命中得`_NAME_POINTS`；名称没命中再看说明（非ASCII按子串，
    其余按词），命中得`_DESCRIPTION_POINTS`。

    Args:
        word: 小写关键词。
        tool: 工具参与匹配的文字。

    Returns:
        权重；都没命中时为0。
    """
    if word == tool.name:
        return _FULL_NAME_POINTS
    by_substring = not word.isascii() or _NAME_PUNCTUATION.search(word) is not None
    if by_substring:
        in_name = word in tool.name
    else:
        in_name = any(_word_matches(word, part) for part in tool.name_words)
    if in_name:
        return _NAME_POINTS
    if not word.isascii():
        return _DESCRIPTION_POINTS if word in tool.description else 0
    in_description = any(_word_matches(word, part) for part in tool.description_words)
    return _DESCRIPTION_POINTS if in_description else 0


def _word_matches(word: str, token: str) -> bool:
    """ASCII关键词是否命中名称或说明里的一个词。

    相同；或关键词至少`_MIN_PREFIX_CHARS`个字符、词以它开头（`log`命中`logs`）；或词至少
    `_MIN_PREFIX_CHARS`个字符、关键词以词开头且只多出至多`_MAX_INFLECTION_CHARS`个字符
    （`commits`命中`commit`）。

    Args:
        word: 小写关键词。
        token: 名称或说明里的小写词。

    Returns:
        命中时为True。
    """
    if word == token:
        return True
    if len(word) >= _MIN_PREFIX_CHARS and token.startswith(word):
        return True
    return (
        len(token) >= _MIN_PREFIX_CHARS
        and word.startswith(token)
        and len(word) - len(token) <= _MAX_INFLECTION_CHARS
    )


def _unique(values: Iterable[str]) -> list[str]:
    """去掉重复值，保持第一次出现的顺序。

    Args:
        values: 要去重的值。

    Returns:
        不重复的值。
    """
    return list(dict.fromkeys(values))


def _one_line(description: str) -> str:
    """把说明折叠空白为单行，最多`_MAX_RESULT_DESCRIPTION_CHARS`个字符。

    Args:
        description: 工具说明。

    Returns:
        单行说明。
    """
    return " ".join(description.split())[:_MAX_RESULT_DESCRIPTION_CHARS]
