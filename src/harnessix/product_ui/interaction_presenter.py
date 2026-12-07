"""Textual交互编排：决定何时打开哪个弹窗，并把弹窗返回的选择交给Controller。

弹窗（`interaction_screens`）只返回值；批准、回答、取消与补充说明都作为Intent经Controller执行。
这里另外负责两件界面层的事：审批与提问出现后自动弹窗（每项只弹一次），以及本轮要求收尾之后
不再请用户审批。

本模块不负责：领域校验与协议命令（`interaction_service`）、自动审批规则（`approval_automation`）。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal
from uuid import UUID

from textual.app import App
from textual.timer import Timer

from harnessix.product_ui.approval_automation import wrap_up_requested
from harnessix.product_ui.controller import ProductController, ToggleAutoAcceptIntent
from harnessix.product_ui.error_help import current_error_help
from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.interaction_screens import (
    ApprovalScreen,
    ApprovalScreenResult,
    HelpScreen,
    QuestionScreen,
    SteerScreen,
    WrapUpFromApproval,
)
from harnessix.product_ui.interactions import (
    ApprovalBinding,
    CancelTurnIntent,
    LoadApprovalEvidenceIntent,
    QuestionBinding,
    RespondApprovalIntent,
    RespondQuestionIntent,
    SteerTurnIntent,
    active_turn_control,
    approval_review,
    pending_approval,
    pending_question,
)
from harnessix.product_ui.mcp_notice import mcp_startup_help
from harnessix.product_ui.projection import ProductViewState
from harnessix.product_ui.turn_pacing import wrap_up

# 自动弹窗的种类；取值同时是打开它的应用动作名。
PromptKind = Literal["approval", "question"]
# 审批出现后等待片刻（单位秒）再弹窗：沙箱策略或“自动接受修改”通常在这之前就已决定，避免弹窗
# 一闪而过。
AUTO_PROMPT_DELAY_SECONDS = 2.0


async def _apply_approval_reply(
    controller: ProductController,
    binding: ApprovalBinding,
    reply: ApprovalScreenResult | WrapUpFromApproval | None,
    wrap_up_turn: Callable[[], Awaitable[None]],
) -> None:
    """执行审批窗口的结果：收尾、批准或拒绝；关闭窗口不产生结果。

    Args:
        controller: 产品控制器，审批决定经它提交。
        binding: 打开窗口时的审批身份；提交时Controller会再与当前审批比对。
        reply: 窗口返回值：`WrapUpFromApproval`表示收尾，`ApprovalScreenResult`表示批准或拒绝，
            None表示用户关闭了窗口。
        wrap_up_turn: 发送收尾说明的协程函数（`PendingDecisions.wrap_up`）。

    Raises:
        ProductUIError: Controller执行审批或收尾的失败（如`approval_stale`、`turn_control_stale`）。
    """

    if isinstance(reply, WrapUpFromApproval):
        # 窗口本身就在一次交互里，再经应用动作会被“交互进行中”挡掉；与主界面Ctrl+F共用同一发送。
        await wrap_up_turn()
    elif reply is not None:
        await controller.dispatch(
            RespondApprovalIntent(
                binding,
                outcome=reply.outcome,
                reason=reply.reason,
                remember_for_session=reply.remember,
            )
        )


class PendingDecisions:
    """哪条审批或提问还在等用户决定（ADR 0148第6版）。

    以Controller快照为准，再加上本界面已经发出收尾的Turn：收尾说明回到界面之前，也不再为这些Turn
    请用户批准；Controller随后按收尾规则拒绝它们的审批。
    """

    def __init__(self, controller: ProductController) -> None:
        """创建判定器。

        Args:
            controller: 产品控制器，读取它最近发布的快照。
        """
        self._controller = controller
        # 本界面已发出（或正在发出）收尾说明的Turn；发送失败时撤销。只在内存中。
        self._wrapping_up: set[UUID] = set()

    def _wrap_up_requested(self, view: ProductViewState | None) -> bool:
        """判断当前Turn是否已要求收尾：会话记录里已有收尾说明，或本界面已经发出。

        Args:
            view: 当前Thread视图。

        Returns:
            已要求收尾时为True。
        """
        turn = None if view is None else view.current_turn
        return wrap_up_requested(view) or (turn is not None and turn.turn_id in self._wrapping_up)

    def next_prompt(self) -> tuple[PromptKind, ApprovalBinding | QuestionBinding] | None:
        """下一个该请用户处理的弹窗及其身份：审批优先于提问；没有时返回`None`。

        本轮已要求收尾时不再返回审批；交互状态暂时不一致（事件分页之间）时也返回`None`，
        等下一次更新再判断。

        Returns:
            （种类，身份）：种类是`approval`或`question`，同时是打开它的应用动作名；没有时为None。
        """
        view = self._controller.state.thread_view
        try:
            approval, question = pending_approval(view), pending_question(view)
        except ProductUIError:
            return None
        # 收尾之后的审批由Controller直接拒绝，不再弹窗请用户批准（Beta Issue #4）。
        if approval is not None and not self._wrap_up_requested(view):
            return "approval", approval.binding
        if question is not None:
            return "question", question.binding
        return None

    def awaits_decision(self, binding: ApprovalBinding) -> bool:
        """判断这条审批是否仍在等用户决定：它仍是当前待决的审批，本轮也没有要求收尾。

        Args:
            binding: 审批窗口打开时的审批身份。

        Returns:
            仍在等待时为True；交互状态暂时无法唯一确定时也返回True，等下一次更新再判断。
        """

        view = self._controller.state.thread_view
        try:
            pending = pending_approval(view)
        except ProductUIError:
            return True  # 事件分页间的瞬时状态，下一次更新再判断。
        return (
            pending is not None and pending.binding == binding and not self._wrap_up_requested(view)
        )

    async def wrap_up(self) -> None:
        """一键收尾：先记下本轮已要求收尾，再发送收尾说明；同一轮只发一次，没有送达时撤销记录。

        先记录再发送，是为了在收尾说明回到界面之前就不再为这一轮弹审批窗口。

        Raises:
            ProductUIError: `turn_control_stale`——当前没有可以补充说明的Turn；以及发送失败。
        """

        control = active_turn_control(self._controller.state.thread_view)
        if control is None:
            await wrap_up(self._controller)  # 照原样说明当前没有可以收尾的任务。
            return
        turn_id = control.binding.turn_id
        if turn_id in self._wrapping_up:
            return
        self._wrapping_up.add(turn_id)
        try:
            await wrap_up(self._controller)
        except BaseException:
            self._wrapping_up.discard(turn_id)
            raise


class InteractionPresenter:
    """读取Controller快照并驱动一次性Modal，不持有协议或持久化端口。

    由`ProductApp`创建并持有；它的方法在应用的交互工作线程里运行，同一时刻只有一个交互（由
    应用的交互门闩保证）。
    """

    def __init__(self, app: App[Any], controller: ProductController) -> None:
        """创建编排器。

        Args:
            app: 主应用，用来推入弹窗、设置定时器与执行应用动作。
            controller: 产品控制器，弹窗的结果作为Intent交给它。
        """
        self._app = app
        self._controller = controller
        self._decisions = PendingDecisions(controller)
        # 已经弹出过（自动或用户手动打开）的审批与提问；每项只自动弹出一次。
        self._prompted: set[ApprovalBinding | QuestionBinding] = set()
        # 已安排的自动弹窗定时器；没有安排时为None。同一时刻最多安排一个。
        self._prompt_timer: Timer | None = None

    def prompt_later(self, can_open: Callable[[], bool]) -> None:
        """有尚未弹出过的审批或提问时稍后自动弹窗；届时仍在等待且界面空闲才打开。

        已经安排了定时器时不重复安排。

        Args:
            can_open: 定时器到点时调用，返回界面是否空闲（没有操作在进行、不在退出、没有弹窗）。
        """

        pending = self._decisions.next_prompt()
        if self._prompt_timer is None and pending is not None and pending[1] not in self._prompted:
            self._prompt_timer = self._app.set_timer(
                AUTO_PROMPT_DELAY_SECONDS, lambda: self._prompt_now(can_open)
            )

    async def _prompt_now(self, can_open: Callable[[], bool]) -> None:
        """定时器到点：仍有待处理项、它此前没有弹过、界面空闲时，执行对应的应用动作打开它。

        Args:
            can_open: 判断界面是否空闲的函数。
        """
        self._prompt_timer = None
        pending = self._decisions.next_prompt()
        if pending is None or pending[1] in self._prompted or not can_open():
            return
        # 领取后不再自动弹出，选“暂不处理”不会反复打扰。
        self._prompted.add(pending[1])
        await self._app.run_action(pending[0])

    async def approval(self) -> None:
        """打开当前待决审批的窗口，把用户的选择（批准、拒绝或收尾）交给Controller。

        先经Controller读取差异证据；读取期间审批已被处理（按收尾拒绝或规则放行）时不再打开窗口。
        用户关闭窗口不产生决定。

        Raises:
            ProductUIError: `approval_stale`——当前没有待决审批；以及Controller执行操作的失败。
        """
        pending = pending_approval(self._controller.state.thread_view)
        if pending is None:
            raise ProductUIError("approval_stale", "当前没有可处理的审批")
        self._prompted.add(pending.binding)
        await self._controller.dispatch(LoadApprovalEvidenceIntent(pending.binding))
        if not self._decisions.awaits_decision(pending.binding):
            return  # 读取证据期间已按收尾拒绝或已自动处理，结果见对话记录。
        state = self._controller.state
        review = approval_review(state.thread_view, state.approval_evidence)
        screen = ApprovalScreen(review, self._controller.rule_offer)
        reply = await self._app.push_screen_wait(screen)
        await _apply_approval_reply(
            self._controller, review.pending.binding, reply, self._decisions.wrap_up
        )

    def close_resolved_approval(self) -> None:
        """审批窗口所对应的审批已不再等用户决定（收尾拒绝、规则批准、本轮结束）时关闭，不产生结果。"""

        screen = self._app.screen
        if isinstance(screen, ApprovalScreen):
            if not self._decisions.awaits_decision(screen.review.pending.binding):
                screen.dismiss(None)

    async def wrap_up(self) -> None:
        """一键收尾：让当前任务停止追加工作并给出总结（见`PendingDecisions.wrap_up`）。"""
        await self._decisions.wrap_up()

    async def toggle_auto_accept(self) -> None:
        """开关本会话的“自动接受修改”。"""
        await self._controller.dispatch(ToggleAutoAcceptIntent())

    async def question(self) -> None:
        """打开当前待回答问题的窗口并提交回答；用户关闭窗口时不提交。

        Raises:
            ProductUIError: `question_stale`——当前没有待回答的问题；以及Controller执行操作的失败。
        """
        pending = pending_question(self._controller.state.thread_view)
        if pending is None:
            raise ProductUIError("question_stale", "当前没有可回答的问题")
        self._prompted.add(pending.binding)
        answer = await self._app.push_screen_wait(QuestionScreen(pending))
        if answer is not None:
            await self._controller.dispatch(RespondQuestionIntent(pending.binding, answer))

    async def cancel(self) -> None:
        """取消当前任务。

        Raises:
            ProductUIError: `turn_control_stale`——当前没有可以取消的Turn。
        """
        control = active_turn_control(self._controller.state.thread_view)
        if control is None or not control.can_cancel:
            raise ProductUIError("turn_control_stale", "当前Turn已经不可取消")
        await self._controller.dispatch(CancelTurnIntent(control.binding))

    async def steer(self) -> None:
        """打开补充说明窗口，把输入追加给当前任务；用户关闭窗口时不发送。

        Raises:
            ProductUIError: `turn_control_stale`——当前Turn已经不接受补充说明。
        """
        control = active_turn_control(self._controller.state.thread_view)
        if control is None or not control.can_steer:
            raise ProductUIError("turn_control_stale", "当前Turn已经不可补充输入")
        text = await self._app.push_screen_wait(SteerScreen(control))
        if text is not None:
            await self._controller.dispatch(SteerTurnIntent(control.binding, text))

    async def help(self, code: str | None = None) -> None:
        """有错误时显示原因和处理办法（含本会话最近一轮的任务失败），否则显示使用说明。

        选条目的顺序：显式给出的错误码（状态栏上正显示的操作错误），否则Controller的最近通知；
        都没有时看当前Turn是否以失败或中断结束（见`current_error_help`）；再没有时说明启动时
        没连上的MCP Server与被跳过的MCP工具（`mcp_startup_help`）。

        Args:
            code: 状态栏上正显示的错误码（`ProductMainView.error_code`）；None表示没有。
        """

        state = self._controller.state
        turn = None if state.thread_view is None else state.thread_view.current_turn
        notice = None if state.last_notice is None else state.last_notice.code
        # 显式给出的错误码与连接通知同样优先于本轮失败。
        item = current_error_help(
            code if code is not None else notice,
            None if turn is None else turn.status,
            None if turn is None or turn.error is None else turn.error.code,
        ) or mcp_startup_help(state.unavailable_mcp_servers, state.skipped_mcp_tools)
        await self._app.push_screen_wait(HelpScreen(item))
