"""把公开协议的持久事件与实时增量投影成单个Thread的产品视图；全部是没有I/O的纯函数。

视图有三部分：按事件重建的持久Item、还没有被持久事件确认的实时文本流、当前Turn的摘要。
持久事件是唯一的事实来源，也只有它推进游标；实时增量只供显示，出现缺口时等持久Item覆盖。
事件与视图对不上（身份冲突、游标回退）时抛出`ProductUIError`，不做猜测性的修复。

本模块不负责：读取事件（`session`）、把视图变成展示行（`rendering`）。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from uuid import UUID

from harnessix.agent.generation_progress import (
    compaction_progress_item_id,
    generation_progress_item_id,
)
from harnessix.agent.reasoning_preview import reasoning_item_id
from harnessix.product_ui.errors import ProductUIError
from harnessix.protocol.contracts import (
    EventsNextResult,
    EventsReplayResult,
    ItemPublicEvent,
    PublicBudget,
    PublicEvent,
    PublicFailure,
    PublicItem,
    PublicItemDelta,
    PublicUsage,
    ThreadView,
    TurnStartedPublicEvent,
    TurnStatePublicEvent,
    UsagePublicEvent,
)

# 记住最近多少个已应用事件的游标与身份，用来发现重读的页里同一游标对应了不同的事件。
MAX_RECENT_EVENT_CHECKPOINTS = 256


@dataclass(frozen=True, slots=True)
class ProjectedItem:
    """按首次出现位置稳定排序的持久Item。

    Attributes:
        item: 最近一条事件给出的Item内容。
        turn_id: 所属的Turn。
        first_cursor: 首次出现时的事件游标，决定它在对话里的位置。
        last_cursor: 最近一条相关事件的游标。
        final: 是否已经收到`item_finished`；之后内容不再变化。
    """

    item: PublicItem
    turn_id: UUID
    first_cursor: int
    last_cursor: int
    final: bool


@dataclass(frozen=True, slots=True)
class TransientItemStream:
    """尚未由持久item_finished确认的流式文本。"""

    item_id: UUID
    turn_id: UUID
    model_step: int
    last_sequence: int
    text: str
    gap: bool = False
    # 思考预览流（条目身份由reasoning_preview约定）：不会有持久Item覆盖，步骤结束即清除。
    reasoning: bool = False
    # 生成进度流（条目身份由generation_progress约定）：只有最近一行的累计字节数，不进入对话。
    progress: bool = False
    # 压缩摘要请求的进度流（ADR 0167）：只在准备上下文期间保留，界面据此说明正在压缩较早的对话。
    compaction: bool = False


@dataclass(frozen=True, slots=True)
class TurnProjection:
    """由Thread Snapshot和增量Turn事件共同维护的当前Turn摘要。"""

    turn_id: UUID
    request_id: str | None
    status: str
    budget: PublicBudget | None
    usage: PublicUsage | None
    model_step: int
    error: PublicFailure | None = None
    # usage已计入到哪个事件游标：快照含其游标前的全部用量，之后的逐步用量事件累加。
    usage_cursor: int = 0
    # 模型调用中途结束（失败、中断或取消）：该次请求的用量服务商未报告，可能已计费却无法计入。
    interrupted_model_call: bool = False


@dataclass(frozen=True, slots=True)
class ReplayCheckpoint:
    """一个已应用事件的游标与事件身份。"""

    cursor: int
    event_id: UUID


@dataclass(frozen=True, slots=True)
class ProductViewState:
    """无I/O、可逐字段比较的单Thread产品投影视图。"""

    thread: ThreadView
    durable_cursor: int
    items: tuple[ProjectedItem, ...] = ()
    streams: tuple[TransientItemStream, ...] = ()
    current_turn: TurnProjection | None = None
    recent_events: tuple[ReplayCheckpoint, ...] = ()
    live_gap: bool = False
    # 最近一次已结算的模型请求的Token数：下一次请求的输入大致是它，供请求进行中的估算使用。
    last_request_tokens: int | None = None

    def item_for(self, item_id: UUID) -> ProjectedItem | None:
        """按身份查找持久Item；没有时返回`None`。"""
        return next((entry for entry in self.items if entry.item.item_id == item_id), None)

    def stream_for(self, item_id: UUID) -> TransientItemStream | None:
        """按身份查找实时文本流；没有时返回`None`。"""
        return next((entry for entry in self.streams if entry.item_id == item_id), None)


# Turn从“调用模型中”直接进入这些状态，说明那一次模型请求是中途结束的。
_ENDED_DURING_MODEL_CALL = frozenset({"failed", "interrupted", "cancelling", "cancelled"})
# HTTP错误响应不计费（ADR 0123第6节）：鉴权失败与限流可以确定；其他服务错误可能发生在流中途。
_KNOWN_UNBILLED_CODES = frozenset({"provider_authentication", "provider_rate_limit"})


def _known_unbilled(error: PublicFailure | None) -> bool:
    """判断错误是否属于可以确定未计费的服务商错误（鉴权失败或限流）。"""
    return error is not None and error.code in _KNOWN_UNBILLED_CODES


def _is_model_call_cut_short(
    previous_status: str, status: str, error: PublicFailure | None
) -> bool:
    """判断Turn是否从`calling_model`直接进入结束类状态，且不能确定那次模型请求未计费。

    这时服务商没有报告那次请求的用量，请求却可能已经计费，费用栏需要提示另有未计入的费用。
    """
    return (
        previous_status == "calling_model"
        and status in _ENDED_DURING_MODEL_CALL
        and not _known_unbilled(error)
    )


def _turn_from_snapshot(thread: ThreadView) -> TurnProjection | None:
    """由Thread快照里最近的一个Turn生成摘要；快照里的用量已经包含快照游标之前的全部步骤。"""
    turn = thread.latest_turn
    if turn is None:
        return None
    return TurnProjection(
        turn_id=turn.turn_id,
        request_id=turn.request_id,
        status=turn.status,
        budget=turn.budget,
        usage=turn.usage,
        model_step=turn.model_steps,
        error=turn.error,
        usage_cursor=thread.cursor,
        # 重新打开时只有终态错误：模型服务失败（确定未计费的除外）同样按可能另有计费处理。
        interrupted_model_call=turn.status in {"failed", "interrupted"}
        and turn.error is not None
        and turn.error.code.startswith("provider_")
        and not _known_unbilled(turn.error),
    )


def cold_product_view(thread: ThreadView) -> ProductViewState:
    """创建冷启动视图；Thread Snapshot的cursor不能替代从0重建Transcript。"""

    return ProductViewState(
        thread=thread,
        durable_cursor=0,
        current_turn=_turn_from_snapshot(thread),
    )


def refresh_thread_snapshot(state: ProductViewState, thread: ThreadView) -> ProductViewState:
    """暖重连刷新元数据，但保留同进程完整投影和已确认游标。"""

    if thread.thread_id != state.thread.thread_id:
        raise ProductUIError("projection_thread_mismatch", "Thread投影身份不匹配")
    if thread.cursor < state.durable_cursor:
        raise ProductUIError("projection_cursor_rollback", "Thread持久游标发生回退")
    return replace(state, thread=thread, current_turn=_carry_interruption(state, thread))


def _carry_interruption(state: ProductViewState, thread: ThreadView) -> TurnProjection | None:
    """快照换下同一Turn时保留“模型请求中途结束”：与按事件投影同一规则。

    取消后界面暖刷新，快照里的已取消Turn不带这个标记，随后的状态事件又是从已取消开始，
    费用栏丢掉“另有中断的请求可能已计费”；重新打开从头重放才有（Beta Issue #42）。
    """
    refreshed, previous = _turn_from_snapshot(thread), state.current_turn
    if refreshed is None or previous is None or previous.turn_id != refreshed.turn_id:
        return refreshed
    interrupted = previous.interrupted_model_call or _is_model_call_cut_short(
        previous.status, refreshed.status, refreshed.error
    )
    return replace(
        refreshed, interrupted_model_call=refreshed.interrupted_model_call or interrupted
    )


def _replace_item(
    entries: tuple[ProjectedItem, ...],
    event: PublicEvent,
    data: ItemPublicEvent,
) -> tuple[ProjectedItem, ...]:
    """应用一条Item事件：内容以最新事件为准，位置保持首次出现时的游标。

    Raises:
        ProductUIError: `projection_event_invalid`——事件没有Turn，或事件类型与Item状态不一致；
            `projection_item_conflict`——已经结束的Item又收到事件。
    """
    if event.turn_id is None:
        raise ProductUIError("projection_event_invalid", "Item事件缺少Turn ID")
    if (data.type == "item_started") != (data.item.status == "started"):
        raise ProductUIError("projection_event_invalid", "Item事件类型与状态不一致")
    existing = next((entry for entry in entries if entry.item.item_id == data.item.item_id), None)
    final = data.type == "item_finished"
    if existing is not None and existing.final:
        raise ProductUIError("projection_item_conflict", "终态Item收到冲突的持久事件")
    projected = ProjectedItem(
        item=data.item,
        turn_id=event.turn_id,
        first_cursor=event.cursor if existing is None else existing.first_cursor,
        last_cursor=event.cursor,
        final=final,
    )
    updated = tuple(entry for entry in entries if entry.item.item_id != data.item.item_id)
    return tuple(
        sorted(
            (*updated, projected), key=lambda entry: (entry.first_cursor, str(entry.item.item_id))
        )
    )


def _added_usage(total: PublicUsage | None, step: PublicUsage) -> PublicUsage:
    """用量事件只带本步用量；Turn用量是各步之和。"""

    if total is None:
        return step
    return PublicUsage(
        input_tokens=total.input_tokens + step.input_tokens,
        output_tokens=total.output_tokens + step.output_tokens,
        total_tokens=total.total_tokens + step.total_tokens,
    )


def _apply_event(state: ProductViewState, event: PublicEvent) -> ProductViewState:
    """把一条持久事件应用到视图：Item事件更新条目并清掉对应的实时流，Turn与用量事件更新摘要。

    其余类型的事件不影响产品视图，原样返回`state`。

    Raises:
        ProductUIError: `projection_event_invalid`、`projection_item_conflict`、
            `projection_turn_conflict`——事件不属于当前Turn；`projection_usage_rollback`。
    """
    data = event.data
    if isinstance(data, ItemPublicEvent):
        return _apply_item_event(state, event, data)
    if isinstance(data, TurnStartedPublicEvent):
        return _apply_turn_started(state, event, data)
    if isinstance(data, TurnStatePublicEvent):
        return _apply_turn_state(state, event, data)
    if isinstance(data, UsagePublicEvent):
        return _apply_usage(state, event, data)
    return state


def _apply_item_event(
    state: ProductViewState, event: PublicEvent, data: ItemPublicEvent
) -> ProductViewState:
    """更新持久Item；Item结束时删除同一Item的实时文本流，结束后的内容以持久Item为准。"""
    items = _replace_item(state.items, event, data)
    streams = state.streams
    if data.type == "item_finished":
        streams = tuple(entry for entry in streams if entry.item_id != data.item.item_id)
    return replace(state, items=items, streams=streams)


def _apply_turn_started(
    state: ProductViewState, event: PublicEvent, data: TurnStartedPublicEvent
) -> ProductViewState:
    """以新Turn替换当前Turn摘要：状态为`accepted`，还没有用量，用量从这条事件的游标之后累计。"""
    turn_id = _require_turn_id(event, "Turn事件缺少Turn ID")
    return replace(
        state,
        current_turn=TurnProjection(
            turn_id=turn_id,
            request_id=data.request_id,
            status="accepted",
            budget=data.budget,
            usage=None,
            model_step=0,
            usage_cursor=event.cursor,
        ),
    )


def _apply_turn_state(
    state: ProductViewState, event: PublicEvent, data: TurnStatePublicEvent
) -> ProductViewState:
    """更新当前Turn的状态与错误；“模型请求中途结束”的标记一旦置上，同一Turn后续的状态事件不会清除它。"""
    turn_id = _require_turn_id(event, "Turn事件缺少Turn ID")
    current = _require_current_turn(state, turn_id, "Turn状态事件与当前Turn不匹配")
    interrupted = current.interrupted_model_call or _is_model_call_cut_short(
        current.status, data.status, data.error
    )
    return replace(
        state,
        current_turn=replace(
            current, status=data.status, error=data.error, interrupted_model_call=interrupted
        ),
    )


def _apply_usage(
    state: ProductViewState, event: PublicEvent, data: UsagePublicEvent
) -> ProductViewState:
    """把一步的用量累加进当前Turn，并记下这一步的Token数供下一次请求的估算使用。

    步骤号不得回退（否则抛出`projection_usage_rollback`）。事件游标不大于`usage_cursor`时，
    Thread快照已经包含这一步的用量：重放时只更新步骤号，不再累加。
    """
    turn_id = _require_turn_id(event, "Usage事件缺少Turn ID")
    current = _require_current_turn(state, turn_id, "Usage事件与当前Turn不匹配")
    if data.step < current.model_step:
        raise ProductUIError("projection_usage_rollback", "Usage步骤发生回退")
    if event.cursor <= current.usage_cursor:
        return replace(state, current_turn=replace(current, model_step=data.step))
    return replace(
        state,
        last_request_tokens=data.usage.total_tokens,
        current_turn=replace(
            current,
            usage=_added_usage(current.usage, data.usage),
            usage_cursor=event.cursor,
            model_step=data.step,
        ),
    )


def _require_turn_id(event: PublicEvent, message: str) -> UUID:
    """返回事件所属的Turn；事件没有Turn时以`message`抛出`projection_event_invalid`。"""
    if event.turn_id is None:
        raise ProductUIError("projection_event_invalid", message)
    return event.turn_id


def _require_current_turn(state: ProductViewState, turn_id: UUID, message: str) -> TurnProjection:
    """返回当前Turn摘要；没有当前Turn或它不是`turn_id`时以`message`抛出`projection_turn_conflict`。"""
    current = state.current_turn
    if current is None or current.turn_id != turn_id:
        raise ProductUIError("projection_turn_conflict", message)
    return current


def apply_replay_page(state: ProductViewState, page: EventsReplayResult) -> ProductViewState:
    """应用一页持久事件，返回新视图；任何一条失败则整页不生效（原视图不变）。

    游标不大于已确认位置的事件被跳过，所以重读同一页是幂等的；被跳过的事件若与近期记下的
    同游标事件身份不同，则报错。

    Raises:
        ProductUIError: `projection_thread_mismatch`——页面或事件属于其他Thread；
            `projection_cursor_rollback`——扫描位置倒退；`projection_event_conflict`——同一游标
            对应了不同的事件；以及应用单条事件时的错误。
    """

    if page.thread_id != state.thread.thread_id:
        raise ProductUIError("projection_thread_mismatch", "Replay与Thread投影身份不匹配")
    if page.scanned_through < state.durable_cursor:
        raise ProductUIError("projection_cursor_rollback", "Replay扫描游标发生回退")
    checkpoints = {entry.cursor: entry.event_id for entry in state.recent_events}
    updated = state
    new_checkpoints = list(state.recent_events)
    for event in page.events:
        if event.thread_id != page.thread_id:
            raise ProductUIError("projection_thread_mismatch", "Replay事件属于其他Thread")
        if event.cursor <= state.durable_cursor:
            known = checkpoints.get(event.cursor)
            if known is not None and known != event.event_id:
                raise ProductUIError("projection_event_conflict", "相同Replay游标对应不同事件")
            continue
        updated = _apply_event(updated, event)
        new_checkpoints.append(ReplayCheckpoint(cursor=event.cursor, event_id=event.event_id))
    return replace(
        updated,
        durable_cursor=page.scanned_through,
        recent_events=tuple(new_checkpoints[-MAX_RECENT_EVENT_CHECKPOINTS:]),
    )


def apply_item_delta(state: ProductViewState, delta: PublicItemDelta) -> ProductViewState:
    """把一条实时增量追加到对应的文本流，返回新视图。

    序号必须逐一递增：重复或过期的增量被忽略；跳号时把这条流标记为有缺口，此后不再追加，等持久
    Item覆盖。对应的Item已经结束时增量被丢弃。生成进度与压缩进度是累计值，只保留最近一行。

    Raises:
        ProductUIError: `projection_thread_mismatch`——增量属于其他Thread；
            `projection_delta_conflict`——同一条流的Turn或步骤变了。
    """

    if delta.thread_id != state.thread.thread_id:
        raise ProductUIError("projection_thread_mismatch", "Delta与Thread投影身份不匹配")
    if delta.item_id == generation_progress_item_id(delta.turn_id, delta.model_step):
        return _with_progress(state, delta)
    if delta.item_id == compaction_progress_item_id(delta.turn_id, delta.model_step):
        return _with_progress(state, delta, compaction=True)
    persisted = state.item_for(delta.item_id)
    if persisted is not None and persisted.final:
        # Item已经结束，持久内容就是最终文本，迟到的增量直接丢弃。
        return state
    current = state.stream_for(delta.item_id)
    if current is None:
        return _with_stream(state, _start_stream(delta))
    advanced = _advance_stream(current, delta)
    return state if advanced is None else _with_stream(state, advanced)


def _start_stream(delta: PublicItemDelta) -> TransientItemStream:
    """为一个Item收到的第一条增量创建文本流。

    序号为1时文本就是这条增量；序号大于1说明前面的增量没有收到，流从一开始就标记为有缺口，
    文本留空，等持久Item覆盖。
    """
    is_first_delta = delta.stream_sequence == 1
    return TransientItemStream(
        item_id=delta.item_id,
        turn_id=delta.turn_id,
        model_step=delta.model_step,
        last_sequence=delta.stream_sequence if is_first_delta else 0,
        text=delta.delta if is_first_delta else "",
        gap=not is_first_delta,
        reasoning=delta.item_id == reasoning_item_id(delta.turn_id, delta.model_step),
    )


def _advance_stream(
    current: TransientItemStream, delta: PublicItemDelta
) -> TransientItemStream | None:
    """把一条增量接到已有的文本流上，返回更新后的流；增量应当忽略时返回None。

    若增量序号不大于已接收的最大序号（重复或过期），或这条流已经有缺口，则忽略增量；若序号跳过了
    下一个，则只把流标记为有缺口；否则把增量文本追加到流末尾。

    Raises:
        ProductUIError: `projection_delta_conflict`——同一条流的Turn或模型步骤变了。
    """
    if current.turn_id != delta.turn_id or current.model_step != delta.model_step:
        raise ProductUIError("projection_delta_conflict", "Delta流身份发生变化")
    if delta.stream_sequence <= current.last_sequence or current.gap:
        return None
    if delta.stream_sequence != current.last_sequence + 1:
        return replace(current, gap=True)
    return replace(
        current,
        last_sequence=delta.stream_sequence,
        text=current.text + delta.delta,
    )


def _with_stream(state: ProductViewState, stream: TransientItemStream) -> ProductViewState:
    """用`stream`替换视图里同一Item的文本流（没有则加入），文本流按Item身份的字符串排序。"""
    others = tuple(entry for entry in state.streams if entry.item_id != stream.item_id)
    return replace(
        state, streams=tuple(sorted((*others, stream), key=lambda entry: str(entry.item_id)))
    )


def _with_progress(
    state: ProductViewState, delta: PublicItemDelta, *, compaction: bool = False
) -> ProductViewState:
    """生成进度流每行都是累计值：只保留最近到达的一行。

    不比较序号：增量按到达顺序交付，序号有缺口不影响；同一步骤的请求重试后序号从1重新开始，
    按序号取舍会让界面一直停在上一次尝试的数字上。
    """

    stream = TransientItemStream(
        item_id=delta.item_id,
        turn_id=delta.turn_id,
        model_step=delta.model_step,
        last_sequence=delta.stream_sequence,
        text=delta.delta,
        progress=True,
        compaction=compaction,
    )
    return _with_stream(state, stream)


def apply_events_next(state: ProductViewState, page: EventsNextResult) -> ProductViewState:
    """应用一次`events/next`的结果：先是持久事件，再是不推进游标的实时增量。

    之后清掉已经过期的思考预览与进度流；`live_gap`一旦出现就保留在视图上。

    Raises:
        ProductUIError: 见`apply_replay_page`与`apply_item_delta`。
    """

    updated = apply_replay_page(state, page.replay)
    for delta in page.deltas:
        updated = apply_item_delta(updated, delta)
    return replace(_without_stale_previews(updated), live_gap=updated.live_gap or page.live_gap)


def _without_stale_previews(state: ProductViewState) -> ProductViewState:
    """思考预览与生成进度只属于正在调用模型、尚未结算用量的当前步骤；步骤结算或轮次结束后清除。

    压缩进度只属于这一步之前的准备上下文阶段：开始调用模型后清除。
    """

    turn = state.current_turn
    kept = tuple(
        stream
        for stream in state.streams
        if not (stream.reasoning or stream.progress)
        or (
            turn is not None
            and turn.status == ("preparing_context" if stream.compaction else "calling_model")
            and stream.turn_id == turn.turn_id
            and stream.model_step > turn.model_step
        )
    )
    return state if kept == state.streams else replace(state, streams=kept)
