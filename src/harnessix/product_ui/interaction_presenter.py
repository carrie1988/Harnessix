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
from harnessix.product_ui.projection import ProductViewState
from harnessix.product_ui.turn_pacing import wrap_up

# 自动弹窗的种类；取值同时是打开它的应用动作名。
PromptKind = Literal["approval", "question"]
# 审批出现后等待片刻再弹窗：沙箱策略或“自动接受修改”通常在这之前就已决定，避免弹窗一闪而过。
AUTO_PROMPT_DELAY_SECONDS = 2.0


async def _apply_approval_reply(
    controller: ProductController,
    binding: ApprovalBinding,
    reply: ApprovalScreenResult | WrapUpFromApproval | None,
    wrap_up_turn: Callable[[], Awaitable[None]],
) -> None:
    """审批窗口的结果：收尾、批准或拒绝；关闭窗口不产生结果。"""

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
        self._controller = controller
        self._wrapping_up: set[UUID] = set()

    def _wrap_up_requested(self, view: ProductViewState | None) -> bool:
        turn = None if view is None else view.current_turn
        return wrap_up_requested(view) or (turn is not None and turn.turn_id in self._wrapping_up)

    def next_prompt(self) -> tuple[PromptKind, ApprovalBinding | QuestionBinding] | None:
        """下一个该请用户处理的弹窗及其身份：审批优先于提问；没有时返回`None`。

        本轮已要求收尾时不再返回审批；交互状态暂时不一致（事件分页之间）时也返回`None`，
        等下一次更新再判断。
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
        """这条审批仍是当前待决的审批，本轮也没有要求收尾。"""

        view = self._controller.state.thread_view
        try:
            pending = pending_approval(view)
        except ProductUIError:
            return True  # 事件分页间的瞬时状态，下一次更新再判断。
        return (
            pending is not None and pending.binding == binding and not self._wrap_up_requested(view)
        )

    async def wrap_up(self) -> None:
        """一键收尾：先记下本轮已要求收尾，再发送收尾说明；同一轮只发一次，没有送达时撤销记录。"""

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
    """读取Controller快照并驱动一次性Modal，不持有协议或持久化端口。"""

    def __init__(self, app: App[Any], controller: ProductController) -> None:
        self._app = app
        self._controller = controller
        self._decisions = PendingDecisions(controller)
        # 已经弹出过（自动或用户手动打开）的审批与提问；每项只自动弹出一次。
        self._prompted: set[ApprovalBinding | QuestionBinding] = set()
        self._prompt_timer: Timer | None = None

    def prompt_later(self, can_open: Callable[[], bool]) -> None:
        """有尚未弹出过的审批或提问时稍后自动弹窗；届时仍在等待且界面空闲才打开。"""

        pending = self._decisions.next_prompt()
        if self._prompt_timer is None and pending is not None and pending[1] not in self._prompted:
            self._prompt_timer = self._app.set_timer(
                AUTO_PROMPT_DELAY_SECONDS, lambda: self._prompt_now(can_open)
            )

    async def _prompt_now(self, can_open: Callable[[], bool]) -> None:
        """定时器到点：仍有同一项待处理、此前没有弹过、界面空闲时，执行对应的应用动作打开它。"""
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
        """有错误时显示原因和处理办法（含本会话最近一轮的任务失败），否则显示使用说明。"""

        state = self._controller.state
        turn = None if state.thread_view is None else state.thread_view.current_turn
        notice = None if state.last_notice is None else state.last_notice.code
        # 显式给出的错误码与连接通知同样优先于本轮失败。
        item = current_error_help(
            code if code is not None else notice,
            None if turn is None else turn.status,
            None if turn is None or turn.error is None else turn.error.code,
        )
        await self._app.push_screen_wait(HelpScreen(item))
