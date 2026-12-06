"""Textual产品壳：只处理布局、把按键与输入变成Intent，以及渲染Controller发布的不可变快照。

领域操作全部经`ProductController`串行执行；弹窗的编排在`interaction_presenter`，任务节奏
（一键收尾、运行时间检查点）在`turn_pacing`。

本模块不负责：协议与连接、本地状态文件、审批与提问的校验。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.message import Message
from textual.widgets import Footer, Header, Input, ListView

from harnessix.product_ui.controller import (
    CloseReport,
    ControllerPhase,
    CreateThreadIntent,
    ProductController,
    ProductControllerState,
    ProductIntent,
    ReconnectIntent,
    SelectThreadIntent,
    StartRequest,
    SubmitPromptIntent,
)
from harnessix.product_ui.controller_startup import ControllerStartup
from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.interaction_presenter import InteractionPresenter
from harnessix.product_ui.interactions import (
    active_turn_control,
    pending_approval,
    pending_question,
)
from harnessix.product_ui.main_view import ProductMainView
from harnessix.product_ui.paste_input import clear_input, submitted_text
from harnessix.product_ui.turn_pacing import TurnPacing

# 退出时留给Controller排空操作并关闭连接的时间，单位秒；Controller接受的上限是30秒。
# 取20秒是为了高于SDK子进程默认的10秒优雅退出加5秒终止收尾，Ctrl+Q与卸载共用这一期限。
PRODUCT_QUIT_DEADLINE_SECONDS = 20.0


class ControllerUpdated(Message):
    """把Controller快照送回Textual消息循环。

    由`ProductApp._watch_controller`为每份快照创建并`post_message`；在消息循环里由
    `_controller_updated`处理，所以渲染总在Textual的事件循环任务里进行。
    """

    def __init__(self, state: ProductControllerState) -> None:
        """包装一份快照。

        Args:
            state: Controller发布的不可变快照，存为`self.state`。
        """
        super().__init__()
        self.state = state


# 主界面的快捷键：键、动作名（对应`action_<名字>`）、快捷键栏文字。
# 输入框自带Ctrl+A/E/U/X（行首、行尾、删除、剪切）；设为优先，输入框有焦点时界面快捷键照样生效。
# 弹窗打开时Textual只把按键交给弹窗，应用级快捷键里只有优先的还能响应：退出必须是优先的。
_BINDINGS: list[Binding | tuple[str, str] | tuple[str, str, str]] = [
    Binding("ctrl+a", "approval", "审批", priority=True),
    Binding("ctrl+u", "question", "回答", priority=True),
    Binding("ctrl+x", "cancel_turn", "取消任务", priority=True),
    Binding("ctrl+s", "steer_turn", "补充说明"),
    Binding("ctrl+f", "wrap_up_turn", "让它收尾", priority=True),
    Binding("ctrl+r", "reconnect", "重新连接"),
    Binding("ctrl+n", "new_thread", "新建会话"),
    Binding("ctrl+e", "toggle_auto_accept", "自动接受修改", priority=True),
    Binding("f1", "error_help", "帮助"),
    Binding("ctrl+q", "quit_product", "退出", priority=True),
]
# 只属于主界面的操作：有弹窗打开时停用，快捷键栏也不再显示。弹窗期间只有退出仍然可用。
_MAIN_SCREEN_ACTIONS = frozenset(
    {
        "approval",
        "toggle_auto_accept",
        "question",
        "cancel_turn",
        "steer_turn",
        "wrap_up_turn",
        "reconnect",
        "new_thread",
        "error_help",
    }
)
# 只在可用时显示和响应的操作，底部快捷键栏随状态变化。
_CONTEXTUAL_ACTIONS = frozenset(
    {
        "approval",
        "question",
        "cancel_turn",
        "steer_turn",
        "wrap_up_turn",
        "reconnect",
        "new_thread",
        "toggle_auto_accept",
    }
)
# Controller还没有启动完的阶段：此时它不接收任何操作，新建会话与自动接受修改暂不可用。
_STARTUP_PHASES = frozenset({ControllerPhase.CREATED, ControllerPhase.STARTING})


def available_actions(state: ProductControllerState) -> frozenset[str]:
    """算出当前状态下可用的情境操作。

    Args:
        state: Controller最近发布的快照。

    Returns:
        `_CONTEXTUAL_ACTIONS`的子集：有待决审批时含`approval`，有待答问题时含`question`，当前
        Turn可取消时含`cancel_turn`，可补充说明时含`steer_turn`与`wrap_up_turn`，控制器为
        BROKEN时含`reconnect`，控制器启动完之后含`new_thread`与`toggle_auto_accept`。
        交互状态无法唯一确定时返回全部情境操作，打开后显示具体错误。
    """

    view = state.thread_view
    try:
        approval, question = pending_approval(view), pending_question(view)
        control = active_turn_control(view)
    except ProductUIError:
        # 交互状态异常时保留入口，打开后显示具体错误。
        return _CONTEXTUAL_ACTIONS
    available = {
        name
        for name, present in (
            ("approval", approval is not None),
            ("question", question is not None),
            ("cancel_turn", control is not None and control.can_cancel),
            ("steer_turn", control is not None and control.can_steer),
            ("wrap_up_turn", control is not None and control.can_steer),
            ("reconnect", state.phase is ControllerPhase.BROKEN),
            ("new_thread", state.phase not in _STARTUP_PHASES),
            ("toggle_auto_accept", state.phase not in _STARTUP_PHASES),
        )
        if present
    }
    return frozenset(available)


def action_enabled(action: str, state: ProductControllerState, *, modal_open: bool) -> bool:
    """判断一个界面动作现在是否可用：弹窗打开时停用主界面操作；情境操作只在可用时显示和响应。

    Args:
        action: 动作名，例如`approval`、`quit_product`。
        state: Controller最近发布的快照。
        modal_open: 屏幕栈上是否有弹窗。

    Returns:
        可用时为True；不属于情境操作、也不只属于主界面的动作（退出）总是可用。
    """

    if action in _MAIN_SCREEN_ACTIONS and modal_open:
        return False
    return action not in _CONTEXTUAL_ACTIONS or action in available_actions(state)


class ProductApp(TurnPacing, App[CloseReport]):
    """Harnessix Code的全屏终端应用。

    生命周期：挂载时启动Controller并开始监听它发布的快照；每份快照经消息循环渲染；Ctrl+Q有界
    关闭Controller后退出，`run()`返回关闭报告（`CloseReport`）。同一时刻只允许一个操作在进行
    （`_intent_in_flight`）：期间输入框停用，新的按键操作被丢弃。构造参数见`__init__`。
    """

    # 页眉的标题与副标题。
    TITLE, SUB_TITLE = "Harnessix Code", "生产级 Coding Agent"
    # 主界面的快捷键，见`_BINDINGS`。
    BINDINGS = _BINDINGS
    # 关闭Textual自带的命令面板：产品操作都经快捷键与弹窗。
    ENABLE_COMMAND_PALETTE = False

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Textual在显示快捷键栏与执行动作之前调用：按当前状态与是否有弹窗决定动作是否可用。

        Args:
            action: 动作名。
            parameters: 动作参数；这里不使用。

        Returns:
            可用时为True，不可用时为False（快捷键栏隐藏它，按键不响应）。
        """
        return action_enabled(action, self.controller.state, modal_open=len(self.screen_stack) > 1)

    def __init__(self, controller: ProductController, request: StartRequest) -> None:
        """创建应用与主视图、弹窗编排器；不启动Controller（挂载时才启动）。

        Args:
            controller: 尚未启动的Controller；应用负责启动与关闭它。
            request: 启动请求：工作区与要恢复的会话。
        """
        super().__init__()
        self.controller = controller
        self.request = request
        self._main_view = ProductMainView(request.connecting_note)
        self._presenter = InteractionPresenter(self, controller)
        # 把Controller快照转成消息的后台任务；挂载前为None，卸载时取消。
        self._watch_task: asyncio.Task[None] | None = None
        # Controller的后台启动；退出时若还在启动，先取消它再关闭Controller。
        self._startup = ControllerStartup(self, controller, request, self._render_state)
        # 交互门闩：为真表示已有一个Intent或弹窗交互在进行，期间输入框停用、新的操作被丢弃。
        self._intent_in_flight = False
        # 不能叫_closing：那是Textual消息泵的内部属性，设为True后应用丢弃全部消息，退出时卡死。
        self._quitting = False

    def compose(self) -> ComposeResult:
        """Textual在挂载时调用：页眉、主视图与底部快捷键栏。

        Yields:
            页眉、主视图与快捷键栏。
        """
        yield Header()
        yield self._main_view
        yield Footer()

    async def on_mount(self) -> None:
        """Textual在挂载后调用：开始监听Controller的快照，并在后台启动Controller。

        启动不在这里等待（见`ControllerStartup`）：挂载处理完界面才画第一帧。
        """
        self._watch_task = asyncio.create_task(
            self._watch_controller(), name="harnessix-product-view-updates"
        )
        self._startup.begin()

    async def _watch_controller(self) -> None:
        """把Controller发布的每份快照转成消息送回Textual的消息循环。"""
        try:
            while True:
                self.post_message(ControllerUpdated(await self.controller.next_update()))
        except asyncio.CancelledError:
            raise

    @on(ControllerUpdated)
    async def _controller_updated(self, message: ControllerUpdated) -> None:
        """消息循环收到一份Controller快照：应用还在运行时渲染它。

        Args:
            message: 携带快照的消息。
        """
        if self.is_running:
            await self._render_state(message.state)

    async def _render_state(self, state: ProductControllerState) -> None:
        """渲染一份快照；只有确实渲染了（快照比已显示的新）才刷新输入框、快捷键栏并处理审批弹窗。

        渲染之后：关闭已不再等待用户决定的审批窗口，并安排约2秒后自动弹出新的审批或提问（届时
        没有操作在进行、不在退出、没有其他弹窗才弹出）。

        Args:
            state: 要渲染的快照；Revision不大于已渲染的快照时被主视图忽略。
        """
        if await self._main_view.render_state(state):
            self._update_composer(state)
            self.refresh_bindings()
            self._presenter.close_resolved_approval()
            self._presenter.prompt_later(
                lambda: not (self._intent_in_flight or self._quitting or len(self.screen_stack) > 1)
            )

    def _update_composer(self, state: ProductControllerState) -> None:
        """按快照、交互门闩与是否在退出决定输入框是否可用。

        Args:
            state: Controller最近发布的快照。
        """
        self._main_view.update_composer(
            state,
            intent_in_flight=self._intent_in_flight,
            closing=self._quitting,
        )

    async def _dispatch(self, intent: ProductIntent) -> None:
        """把一个Intent交给Controller并等它结算；期间停用输入框，失败显示在状态栏。

        已有操作在进行或正在退出时，这次请求被丢弃。

        Args:
            intent: 要执行的Intent。
        """
        if self._intent_in_flight or self._quitting:
            return
        self._intent_in_flight = True
        self.query_one("#composer", Input).disabled = True
        try:
            await self.controller.dispatch(intent)
        except ProductUIError as error:
            self._main_view.show_error(error)
        finally:
            self._intent_in_flight = False
            state = self.controller.state
            await self._render_state(state)
            # Controller快照可能已由watcher先渲染；revision未变化时仍需根据
            # 本地in-flight门闩重算输入状态，避免Composer保持禁用。
            self._update_composer(state)

    async def _run_interaction(self, operation: Callable[[], Awaitable[None]]) -> None:
        """运行一次弹窗交互（审批、提问等）；与`_dispatch`共用同一个“操作进行中”门闩。

        已有操作在进行或正在退出时直接返回；交互抛出的`ProductUIError`显示在状态栏，其他异常
        原样上抛（由工作线程组吞掉，不让应用退出）。

        Args:
            operation: 弹窗交互的协程函数，例如`InteractionPresenter.approval`。
        """
        if self._intent_in_flight or self._quitting:
            return
        self._intent_in_flight = True
        self._update_composer(self.controller.state)
        try:
            await operation()
        except ProductUIError as error:
            self._main_view.show_error(error)
        finally:
            self._intent_in_flight = False
            await self._render_state(self.controller.state)
            self._update_composer(self.controller.state)

    @on(Input.Submitted, "#composer")
    async def _submit_prompt(self, event: Input.Submitted) -> None:
        """输入框回车：把内容作为新任务提交（多行粘贴还原成原文），并清空输入框。

        已有操作在进行或内容全是空白时什么也不做。

        Args:
            event: 输入框的提交事件。
        """
        if self._intent_in_flight or not (text := submitted_text(event)).strip():
            return
        clear_input(event.input)
        self.run_worker(
            self._dispatch(SubmitPromptIntent(text)),
            name="submit-prompt",
            group="local-intent-waiter",
        )

    @on(ListView.Selected, "#threads")
    async def _select_thread(self, event: ListView.Selected) -> None:
        """会话列表里选中一项：从条目id取出Thread身份并切换到它。

        条目id的格式是`thread-<Thread ID的32位十六进制>`；不符合时忽略。

        Args:
            event: 列表的选中事件。
        """
        if self._intent_in_flight or event.item.id is None:
            return
        prefix = "thread-"
        if not event.item.id.startswith(prefix):
            return
        self.run_worker(
            self._dispatch(SelectThreadIntent(UUID(hex=event.item.id[len(prefix) :]))),
            name="select-thread",
            group="local-intent-waiter",
        )

    def action_new_thread(self) -> None:
        """Ctrl+N：新建并选中一个会话。"""
        self.run_worker(
            self._dispatch(CreateThreadIntent()),
            name="new-thread",
            group="local-intent-waiter",
        )

    def action_reconnect(self) -> None:
        """Ctrl+R：重新建立与Agent Server的连接，并恢复当前会话。"""
        self.run_worker(
            self._dispatch(ReconnectIntent()),
            name="reconnect",
            group="local-intent-waiter",
        )

    def _start_interaction(self, operation: Callable[[], Awaitable[None]], name: str) -> None:
        """在工作线程组里启动一次弹窗交互；交互失败不让应用退出。

        Args:
            operation: 弹窗交互的协程函数。
            name: 工作线程名，便于诊断。
        """
        self.run_worker(
            self._run_interaction(operation),
            name=name,
            group="product-interaction",
            exit_on_error=False,
        )

    def action_approval(self) -> None:
        """Ctrl+A：打开当前待决审批的窗口。"""
        self._start_interaction(self._presenter.approval, "approval")

    def action_toggle_auto_accept(self) -> None:
        """Ctrl+E：开关“本会话自动接受修改”。"""
        self._start_interaction(self._presenter.toggle_auto_accept, "toggle-auto-accept")

    def action_question(self) -> None:
        """Ctrl+U：打开当前待回答问题的窗口。"""
        self._start_interaction(self._presenter.question, "question")

    def action_cancel_turn(self) -> None:
        """Ctrl+X：取消当前任务。"""
        self._start_interaction(self._presenter.cancel, "cancel-turn")

    def action_steer_turn(self) -> None:
        """Ctrl+S：打开补充说明窗口，把输入追加给当前任务。"""
        self._start_interaction(self._presenter.steer, "steer-turn")

    def action_error_help(self) -> None:
        """F1：显示最近一次错误的原因与处理办法；没有错误时显示使用说明。"""
        self._start_interaction(
            lambda: self._presenter.help(self._main_view.error_code),
            "error-help",
        )

    def action_quit_product(self) -> None:
        """Ctrl+Q：有界关闭Controller后退出应用；重复按键不会重复关闭。"""
        if self._quitting:
            return
        self._quitting = True
        self.run_worker(
            self._close_and_exit(),
            name="close-product",
            group="product-lifecycle",
            exit_on_error=False,
        )

    async def _close_and_exit(self) -> None:
        """先停下还在进行的启动，再在退出期限内关闭Controller，然后以关闭报告退出应用。

        关闭报告是`run()`的返回值。
        """
        await self._startup.cancel()
        report = await self.controller.close(deadline_seconds=PRODUCT_QUIT_DEADLINE_SECONDS)
        self.exit(report)

    async def on_unmount(self) -> None:
        """Textual在卸载时调用：停止监听；Controller还没有关闭（不是经Ctrl+Q退出）时在这里关闭。"""
        if self._watch_task is not None:
            self._watch_task.cancel()
            await asyncio.gather(self._watch_task, return_exceptions=True)
        if self.controller.state.phase is not ControllerPhase.CLOSED:
            await self._startup.cancel()
            await self.controller.close(deadline_seconds=PRODUCT_QUIT_DEADLINE_SECONDS)
