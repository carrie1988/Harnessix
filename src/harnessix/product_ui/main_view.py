"""Textual主视图：渲染不可变产品快照，不执行领域操作。"""

from __future__ import annotations

from typing import Final

from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.widget import Widget
from textual.widgets import Label, ListItem, ListView, Static

from harnessix.product_ui.activity_indicator import ActivityIndicator
from harnessix.product_ui.controller import ControllerPhase, ProductControllerState
from harnessix.product_ui.cost_estimate import cost_upper_bound
from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.generation_estimate import (
    InFlightRequest,
    approximate,
    compacting,
    in_flight_request,
)
from harnessix.product_ui.interactions import (
    ACTIVE_TURN_STATES,
    UsageCostView,
    pending_approval,
    pending_question,
    usage_cost_view,
)
from harnessix.product_ui.paste_input import PasteAwareInput
from harnessix.product_ui.rendering import thread_label, transcript_lines, turn_status_label
from harnessix.product_ui.transcript_pane import TranscriptPane
from harnessix.product_ui.turn_budget import UNCAPPED_TOKENS

# 窄于此宽度时收起会话列表，把空间留给对话。
NARROW_WIDTH: Final = 90
_PHASE_LABELS: Final = {
    ControllerPhase.CREATED: "正在启动…",
    ControllerPhase.STARTING: "正在连接…",
    ControllerPhase.BROKEN: "连接中断，按 Ctrl+R 重新连接",
    ControllerPhase.CLOSING: "正在退出…",
    ControllerPhase.CLOSED: "已退出",
}
_STATUS_KEYS: Final = {"waiting_approval": "（Ctrl+A）", "waiting_input": "（Ctrl+U）"}


def _interaction_label(state: ProductControllerState, turn_status: str | None) -> str:
    """Turn状态已提示按键时不再重复。"""

    try:
        if pending_approval(state.thread_view) is not None and turn_status != "waiting_approval":
            return " · 待审批 Ctrl+A"
        if pending_question(state.thread_view) is not None and turn_status != "waiting_input":
            return " · 待回答 Ctrl+U"
    except ProductUIError:
        return " · 交互状态异常 F1"
    return ""


def _activity_text(state: ProductControllerState) -> str:
    """状态栏开头的活动说明：未就绪时是阶段文案，否则是当前Turn正在做什么。"""
    if state.phase is not ControllerPhase.READY:
        return _PHASE_LABELS.get(state.phase, state.phase.value)
    turn = state.thread_view.current_turn if state.thread_view is not None else None
    if turn is None:
        return "就绪"
    in_flight = in_flight_request(state.thread_view)
    if in_flight is not None:
        return in_flight.phase_label
    if compacting(state.thread_view):
        return "正在压缩较早的对话"
    return turn_status_label(turn.status) + _STATUS_KEYS.get(turn.status, "")


def _cost_text(
    state: ProductControllerState, usage: UsageCostView, in_flight: InFlightRequest | None
) -> str:
    """费用栏：本地端点显示0元，没有牌价显示未知，否则按牌价估算本轮的费用上限。"""
    if state.pricing == "free":
        return "本地 0 元"
    if state.list_price is None:
        return "费用未知"
    # 请求进行中时加上这次请求的估算，写“≈”；请求结束后换回服务商报回的用量。
    extra_input, extra_output = (
        (0, 0) if in_flight is None else (in_flight.input_tokens, in_flight.output_tokens)
    )
    bound = cost_upper_bound(
        state.list_price,
        input_tokens=usage.input_tokens + extra_input,
        output_tokens=usage.output_tokens + extra_output,
    ).text(estimated=in_flight is not None)
    # 中断的请求用量服务商未报告，“≤”只对已报告部分成立，不能当作本轮上限。
    return f"已知{bound} · 另有中断的请求可能已计费" if usage.interrupted_model_call else bound


def _tokens_text(usage: UsageCostView, in_flight: InFlightRequest | None) -> str:
    """已结算的用量照实显示；请求进行中时加上这次请求的估算并标明“约”。"""

    if in_flight is None:
        used = f"{usage.total_tokens:,}"
    else:
        used = f"约 {approximate(usage.total_tokens + in_flight.total_tokens):,}"
    if usage.max_tokens is None or usage.max_tokens >= UNCAPPED_TOKENS:
        return f"{used} tokens"
    return f"{used}/{usage.max_tokens:,} tokens"


def _status_text(state: ProductControllerState) -> str:
    """状态栏整行：活动、模型与沙箱、本轮用量与费用、待处理的交互、最近一次错误。"""
    turn = state.thread_view.current_turn if state.thread_view is not None else None
    usage = usage_cost_view(state.thread_view)
    usage_text = ""
    if usage is not None:
        in_flight = in_flight_request(state.thread_view)
        tokens = _tokens_text(usage, in_flight)
        usage_text = f" · 本轮 {tokens} · {_cost_text(state, usage, in_flight)}"
    sandbox = "" if state.model is None else f" · {state.model}"
    sandbox += "" if state.sandbox is None else f" · {state.sandbox}"
    if state.auto_accept_edits:
        sandbox += " · 自动接受修改"
    notice = (
        ""
        if state.last_notice is None
        else f" · {state.last_notice.message}（{state.last_notice.code}）"
    )
    interaction = _interaction_label(state, None if turn is None else turn.status)
    return f"{_activity_text(state)}{sandbox}{usage_text}{interaction}{notice}"


class ThreadList(ListView):
    """会话列表，标签为创建时间、状态和轮数。"""

    def __init__(self) -> None:
        super().__init__(id="threads")
        self._labels: tuple[tuple[str, str], ...] = ()

    async def show(self, state: ProductControllerState) -> bool:
        """只在标签变化时重建列表；选中会话用当前Turn的实时状态。"""

        turn = state.thread_view.current_turn if state.thread_view is not None else None
        labels = tuple(
            (
                f"thread-{thread.thread_id.hex}",
                thread_label(
                    thread,
                    turn.status
                    if turn is not None and thread.thread_id == state.selected_thread_id
                    else None,
                ),
            )
            for thread in state.threads
        )
        if labels != self._labels:
            await self.clear()
            if not self.is_attached:
                return False
            await self.extend(
                ListItem(Label(label, markup=False), id=item_id) for item_id, label in labels
            )
            self._labels = labels
        if not self.is_attached:
            return False
        if state.selected_thread_id is not None:
            self.index = next(
                (
                    index
                    for index, thread in enumerate(state.threads)
                    if thread.thread_id == state.selected_thread_id
                ),
                None,
            )
        return True


class ProductMainView(Widget):
    """拥有基础Widget及其已渲染Revision，协议与Controller对其不可见。"""

    DEFAULT_CSS = """
    ProductMainView { height: 1fr; layout: vertical; }
    #workspace { height: 1fr; }
    #threads { width: 28; min-width: 20; border-right: solid $primary; }
    #status { height: auto; min-height: 1; padding: 0 1; color: $text-muted; }
    #composer { dock: bottom; }
    """

    def __init__(self) -> None:
        super().__init__()
        self._rendered_revision = -1
        self._threads = ThreadList()
        self._conversation = TranscriptPane()
        self._last_state: ProductControllerState | None = None
        self._status = Static("正在启动…", id="status")
        self.error_code: str | None = None  # 状态栏上正显示的操作错误；重画状态栏时清除，F1据此说明
        self._activity = ActivityIndicator()
        self._composer = PasteAwareInput(
            placeholder="输入任务，Enter发送",
            id="composer",
            max_length=1_000_000,
            disabled=True,
        )

    def compose(self) -> ComposeResult:
        """Textual在挂载时调用：会话列表与对话区并排，下面依次是运行指示、状态栏与输入框。"""
        with Horizontal(id="workspace"):
            yield self._threads
            yield self._conversation
        yield self._activity
        yield self._status
        yield self._composer

    async def render_state(self, state: ProductControllerState) -> bool:
        """渲染一份快照：会话列表、对话、运行指示与状态栏。

        Returns:
            是否渲染了。视图没有挂载、快照不比已渲染的新，或渲染途中视图被卸载时为`False`。
        """
        if not self.is_attached:
            return False
        if state.revision <= self._rendered_revision:
            return False
        self._rendered_revision = state.revision
        self._last_state = state
        if not await self._threads.show(state):
            return False
        self._render_transcript(state)
        self._activity.follow(state)
        self._status.update(_status_text(state))
        self.error_code = None
        return True

    def on_resize(self, event: events.Resize) -> None:
        """Textual在尺寸变化时调用：窄于`NARROW_WIDTH`时收起会话列表，并按新宽度重新折行对话。"""
        self._threads.display = event.size.width >= NARROW_WIDTH
        # 布局更新后按新宽度重新折行，并回到最新内容。
        self.call_after_refresh(self._rewrap)

    def _rewrap(self) -> None:
        if self._last_state is not None and self.is_attached:
            self._render_transcript(self._last_state, rewrap=True)

    def _render_transcript(self, state: ProductControllerState, *, rewrap: bool = False) -> None:
        lines = transcript_lines(state.thread_view)
        self._conversation.show(lines, state.selected_thread_id, rewrap=rewrap)

    def update_composer(
        self,
        state: ProductControllerState,
        *,
        intent_in_flight: bool,
        closing: bool,
    ) -> None:
        """决定输入框是否可用，并在它恢复可用时把焦点交还给它。

        未就绪、当前Turn在进行、有操作在进行或正在退出时停用。

        Args:
            state: 当前快照。
            intent_in_flight: 界面是否有操作正在进行。
            closing: 应用是否正在退出。
        """
        if not self.is_attached:
            return
        turn = state.thread_view.current_turn if state.thread_view is not None else None
        was_disabled = self._composer.disabled
        self._composer.disabled = (
            state.phase is not ControllerPhase.READY
            or (turn is not None and turn.status in ACTIVE_TURN_STATES)
            or intent_in_flight
            or closing
        )
        if was_disabled and not self._composer.disabled:
            # 禁用期间焦点会移到会话列表；恢复可输入时交还输入框，新建会话或Turn结束后可直接打字。
            self._composer.focus()

    def show_error(self, error: ProductUIError) -> None:
        """在状态栏显示一条错误与F1提示；下一次渲染快照时被状态文字覆盖。"""
        if self.is_attached:
            self.error_code = error.code
            self._status.update(f"{error.code}：{error.message} · F1查看帮助")
