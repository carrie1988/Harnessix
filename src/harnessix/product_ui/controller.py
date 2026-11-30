"""终端界面的控制器：一个后台任务串行执行界面发来的Intent、定时轮询当前Thread，并发布状态快照。

界面只做两件事：用`dispatch`交来一个Intent，用`next_update`取下一份不可变快照。协议I/O、
命令身份与Thread投影都经`RecoverableAgentSession`；审批、提问等领域交互的校验在
`interaction_service`。

本模块不负责：渲染与按键（`app`）、弹窗（`interaction_presenter`）、连接与事件重放（`session`）。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Literal, cast
from uuid import UUID

from harnessix.product_ui.approval_automation import ApprovalAutomation, auto_approve_pending
from harnessix.product_ui.cost_estimate import ListPrice
from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.interaction_service import InteractionService
from harnessix.product_ui.interactions import (
    ACTIVE_TURN_STATES,
    ApprovalEvidence,
    CancelTurnIntent,
    InteractionIntent,
    LoadApprovalEvidenceIntent,
    RespondApprovalIntent,
    RespondQuestionIntent,
    SteerTurnIntent,
    pending_approval,
    retained_approval_evidence,
)
from harnessix.product_ui.projection import ProductViewState
from harnessix.product_ui.session import (
    ConnectionPhase,
    PreparedClientCommand,
    RecoverableAgentSession,
)
from harnessix.product_ui.thread_selection import (
    _read_all_threads,
    _select_optional_thread,
    _select_thread,
)
from harnessix.product_ui.turn_budget import interactive_turn_budget
from harnessix.protocol.contracts import MAX_PROTOCOL_TEXT_CHARS, ThreadView
from harnessix.sdk import AgentClient, AgentSDKError

# 排队等待执行的Intent上限；队列满时`dispatch`以controller_busy拒绝。
MAX_PENDING_INTENTS: Final = 64
# `close`允许的最长时限。
_MAX_CLOSE_DEADLINE_SECONDS: Final = 30
# 关闭的每一步至少给这么长的时限：整体时限已经用完时，这一步立即超时。
_MIN_CLOSE_STEP_SECONDS: Final = 0.001


# 控制器的生命周期阶段：CREATED→STARTING→READY；启动失败或运行中连接中断时为BROKEN，
# 运行中的中断经ReconnectIntent重新连接成功后回到READY；close()经CLOSING到CLOSED。
class ControllerPhase(StrEnum):
    CREATED = "created"
    STARTING = "starting"
    READY = "ready"
    BROKEN = "broken"
    CLOSING = "closing"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class ProductNotice:
    """允许进入UI的稳定、脱敏错误信息。"""

    code: str
    message: str
    retryable: bool


@dataclass(frozen=True, slots=True)
class ProductControllerState:
    """TUI消费的不可变工作区级视图，不复制Transcript持久事实。"""

    phase: ControllerPhase = ControllerPhase.CREATED
    workspace: str | None = None
    # 连接代际：每次（重新）建立连接加一。
    connection_generation: int = 0
    threads: tuple[ThreadView, ...] = ()
    selected_thread_id: UUID | None = None
    thread_view: ProductViewState | None = None
    approval_evidence: ApprovalEvidence | None = None
    # 最近一次失败的说明；之后成功的操作、或带来变化的轮询会清掉它。
    last_notice: ProductNotice | None = None
    # 每发布一份快照加一；界面据此丢弃过期的快照。
    revision: int = 0
    # 活动Profile链的计价：free表示全部为本地自托管端点，界面显示本地0元。
    pricing: Literal["free", "unknown"] = "unknown"
    # 已核对牌价的模型用于估算费用；其他情况显示费用未知。
    list_price: ListPrice | None = None
    # 零配置时启动预检得出的一行沙箱状态（ADR 0113）；显式Action配置时为None。
    sandbox: str | None = None
    # 本会话是否自动接受修改；只在内存中，重启后恢复为关闭。
    auto_accept_edits: bool = False
    # 活动Profile的首选模型名，状态栏显示。
    model: str | None = None


@dataclass(frozen=True, slots=True)
class StartRequest:
    """固定单个Workspace并可显式指定恢复会话。"""

    workspace: str
    resume_thread_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class CreateThreadIntent:
    """为固定Workspace创建并选择一个新Thread。"""

    pass


@dataclass(frozen=True, slots=True)
class SelectThreadIntent:
    """选择列表中已经验证属于当前Workspace的Thread。"""

    thread_id: UUID


@dataclass(frozen=True, slots=True)
class SubmitPromptIntent:
    """向当前无活动Turn的Thread提交一条用户输入。"""

    prompt: str


@dataclass(frozen=True, slots=True)
class RefreshThreadsIntent:
    """重新读取未归档Thread列表，不改变当前领域状态。"""

    pass


@dataclass(frozen=True, slots=True)
class ReconnectIntent:
    """显式建立新连接代际并从持久事实恢复当前Thread。"""

    pass


@dataclass(frozen=True, slots=True)
class ToggleAutoAcceptIntent:
    """切换本会话是否自动接受修改。"""

    pass


# 界面可以交给Controller的全部操作。
type ProductIntent = (
    CreateThreadIntent
    | SelectThreadIntent
    | SubmitPromptIntent
    | RefreshThreadsIntent
    | ReconnectIntent
    | LoadApprovalEvidenceIntent
    | RespondApprovalIntent
    | RespondQuestionIntent
    | CancelTurnIntent
    | SteerTurnIntent
    | ToggleAutoAcceptIntent
)


@dataclass(frozen=True, slots=True)
class CloseReport:
    """`ProductController.close`的结果。

    Attributes:
        clean: Actor在时限内退出，且连接正常关闭。
        processed_intents: 运行期间成功执行的Intent数。
        abandoned_intents: 关闭时还在排队、没有执行的Intent数。
        error_code: `controller_close_timeout`（Actor没有在时限内退出）、
            `controller_connection_close_failed`（连接没有正常关闭）；正常关闭时为`None`。
    """

    clean: bool
    processed_intents: int
    abandoned_intents: int
    error_code: str | None = None


@dataclass(slots=True)
class _QueuedIntent:
    """排队中的Intent，以及执行完毕后用来通知`dispatch`调用方的Future。"""

    intent: ProductIntent
    completion: asyncio.Future[None]


class _Stop:
    """放进Intent队列的结束标记：Actor取到它即退出。"""

    pass


_STOP = _Stop()


def _product_error(error: BaseException) -> ProductUIError:
    """把任意异常归一成可以进入界面的`ProductUIError`；不认识的异常只给固定文案，不带原始内容。"""
    if isinstance(error, ProductUIError):
        return error
    if isinstance(error, AgentSDKError):
        return ProductUIError(error.code, error.message, retryable=error.retryable)
    return ProductUIError("controller_internal_failure", "产品控制器发生内部错误")


async def _execute_interaction(
    service: InteractionService,
    view: ProductViewState | None,
    evidence: ApprovalEvidence | None,
    intent: InteractionIntent,
) -> ProductViewState:
    """按Intent的种类调用`InteractionService`的对应方法，返回操作后的Thread视图。"""
    if isinstance(intent, RespondApprovalIntent):
        return await service.respond_approval(view, evidence, intent)
    if isinstance(intent, RespondQuestionIntent):
        return await service.respond_question(view, intent)
    if isinstance(intent, CancelTurnIntent):
        return await service.cancel_turn(view, intent)
    if isinstance(intent, SteerTurnIntent):
        return await service.steer_turn(view, intent)
    raise ProductUIError("controller_intent_invalid", "领域交互类型无效")


def _resolved_workspace(value: str) -> str:
    """把工作区解析成真实存在的目录路径文本。

    Raises:
        ProductUIError: `product_workspace_invalid`——路径不存在、无法解析或不是目录。
    """
    try:
        workspace = Path(value).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise ProductUIError("product_workspace_invalid", "产品Workspace不可用") from None
    if not workspace.is_dir() or "\0" in str(workspace):
        raise ProductUIError("product_workspace_invalid", "产品Workspace不可用")
    return str(workspace)


def _poll_interval(state: ProductControllerState) -> float:
    """轮询间隔：当前Turn在进行时0.1秒，空闲时1秒。"""
    turn = state.thread_view.current_turn if state.thread_view else None
    return 0.1 if turn is not None and turn.status in ACTIVE_TURN_STATES else 1.0


class ProductController:
    """串行执行UI Intent，并作为协议I/O与产品状态的唯一任务所有者。

    生命周期：`start()`建立连接、恢复会话并启动Actor任务；之后界面用`dispatch()`提交操作、
    用`next_update()`取快照；`close()`排空已接纳的操作并关闭连接。`start()`只能调用一次。

    并发：所有状态变更都发生在Actor任务里，一次只执行一个Intent；没有Intent时Actor定时轮询
    当前Thread，并按本会话的规则自动处理待决审批。`dispatch`可以从多个协程调用，按到达顺序排队。
    状态以不可变快照发布，读取`state`不需要加锁。
    """

    def __init__(
        self,
        session: RecoverableAgentSession,
        *,
        pricing: Literal["free", "unknown"] = "unknown",
        sandbox: str | None = None,
        list_price: ListPrice | None = None,
        model: str | None = None,
        automation: ApprovalAutomation | None = None,
    ) -> None:
        """创建控制器；不做I/O。

        Args:
            session: 可重连的Agent会话；控制器负责关闭它。
            pricing: 活动Profile链的计价：`free`表示全部是本地自托管端点。
            sandbox: 启动预检得出的一行沙箱状态，显示在状态栏。
            list_price: 活动模型已核对的牌价；没有时界面显示费用未知。
            model: 活动Profile的首选模型名，显示在状态栏。
            automation: 审批自动化规则；省略时没有任何规则。
        """
        self._session = session
        self._interactions = InteractionService(session)
        self._automation = automation or ApprovalAutomation()
        self.rule_offer = self._automation.rule_offer
        self._state = ProductControllerState(
            pricing=pricing, sandbox=sandbox, list_price=list_price, model=model
        )
        self._intents: asyncio.Queue[_QueuedIntent | _Stop] = asyncio.Queue(
            maxsize=MAX_PENDING_INTENTS
        )
        self._updates: asyncio.Queue[ProductControllerState] = asyncio.Queue(maxsize=1)
        self._actor: asyncio.Task[None] | None = None
        self._accepting = False
        self._processed_intents = 0
        self._close_report: CloseReport | None = None

    @property
    def state(self) -> ProductControllerState:
        """最近发布的状态快照。"""
        return self._state

    def _publish(self, **changes: object) -> ProductControllerState:
        """合成并发布一份新快照：Revision加一，队列里还没被取走的旧快照被它替换。

        更换`thread_view`而没有同时给出审批证据时，只保留仍与当前待决审批身份一致的证据。
        """
        if "thread_view" in changes and "approval_evidence" not in changes:
            changes["approval_evidence"] = retained_approval_evidence(
                cast(ProductViewState | None, changes["thread_view"]),
                self._state.approval_evidence,
            )
        self._state = replace(
            self._state,
            **cast(Any, changes),
            revision=self._state.revision + 1,
        )
        if self._updates.full():
            self._updates.get_nowait()
        self._updates.put_nowait(self._state)
        return self._state

    async def next_update(self) -> ProductControllerState:
        """等待下一份合并后的状态；慢View最多积压一份快照。"""

        return await self._updates.get()

    async def start(self, request: StartRequest) -> ProductControllerState:
        """建立连接并恢复显式或最近选择的Thread，然后启动单写者Actor。

        显式要恢复的会话不在当前工作区时报错；上次选中的会话已经不在时只清除本地记录。
        失败时控制器进入BROKEN并记下原因，Actor不会启动。

        Returns:
            启动完成后的状态快照。

        Raises:
            ProductUIError: `controller_already_started`——已经调用过；
                `product_workspace_invalid`；`controller_thread_missing`——要恢复的会话不属于
                当前工作区；连接与读取会话的失败以其错误码抛出。
        """

        if self._state.phase is not ControllerPhase.CREATED:
            raise ProductUIError("controller_already_started", "产品控制器已经启动")
        workspace = await asyncio.to_thread(_resolved_workspace, request.workspace)
        self._publish(phase=ControllerPhase.STARTING, workspace=workspace, last_notice=None)
        try:
            connection = await self._session.connect()
            threads = await _read_all_threads(self._session)
            saved = self._session.client_state().selected_thread_id
            selected = request.resume_thread_id or saved
            if selected is not None and selected not in {thread.thread_id for thread in threads}:
                if request.resume_thread_id is not None:
                    raise ProductUIError("controller_thread_missing", "恢复会话不属于当前Workspace")
                self._session.clear_selected_thread()
                selected = None
            view = await _select_optional_thread(self._session, threads, selected)
        except Exception as error:
            normalized = _product_error(error)
            self._publish(
                phase=ControllerPhase.BROKEN,
                connection_generation=self._session.connection.generation,
                last_notice=ProductNotice(
                    normalized.code, normalized.message, normalized.retryable
                ),
            )
            raise normalized from None
        self._publish(
            phase=ControllerPhase.READY,
            connection_generation=connection.generation,
            threads=threads,
            selected_thread_id=selected,
            thread_view=view,
            last_notice=None,
        )
        self._accepting = True
        self._actor = asyncio.create_task(self._run(), name="harnessix-product-controller")
        return self._state

    async def dispatch(self, intent: ProductIntent) -> None:
        """排队一个Intent并等它执行完；取消调用者只停止等待，不取消已接纳的领域操作。

        Raises:
            ProductUIError: `controller_not_ready`——控制器没有在接收操作（尚未启动成功或正在
                关闭）；`controller_busy`——队列已满；`controller_operation_unknown`——关闭时
                操作没有得到确定结果；其余为操作本身的失败。
        """

        if not self._accepting or self._actor is None or self._actor.done():
            raise ProductUIError("controller_not_ready", "产品控制器未接收新操作")
        completion = asyncio.get_running_loop().create_future()
        completion.add_done_callback(
            lambda future: None if future.cancelled() else future.exception()
        )
        try:
            self._intents.put_nowait(_QueuedIntent(intent, completion))
        except asyncio.QueueFull:
            raise ProductUIError("controller_busy", "产品操作队列已满", retryable=True) from None
        await asyncio.shield(completion)

    async def _run(self) -> None:
        """Actor主循环：有Intent时执行它，否则到轮询间隔时轮询一次；取到结束标记即退出。

        Intent失败时发布带原因的快照，并把同一错误交给`dispatch`的调用方；连接已断时阶段转为BROKEN。
        """
        while True:
            try:
                queued = await asyncio.wait_for(
                    self._intents.get(), timeout=_poll_interval(self._state)
                )
            except TimeoutError:
                await self._poll_once()
                continue
            if isinstance(queued, _Stop):
                return
            try:
                await self._apply(queued.intent)
            except asyncio.CancelledError:
                if not queued.completion.done():
                    queued.completion.set_exception(
                        ProductUIError(
                            "controller_operation_unknown",
                            "产品操作在关闭时未获得确定结果",
                            retryable=True,
                        )
                    )
                raise
            except Exception as error:
                normalized = _product_error(error)
                phase = (
                    ControllerPhase.BROKEN
                    if self._session.connection.phase is ConnectionPhase.BROKEN
                    else ControllerPhase.READY
                )
                self._publish(
                    phase=phase,
                    connection_generation=self._session.connection.generation,
                    last_notice=ProductNotice(
                        normalized.code, normalized.message, normalized.retryable
                    ),
                )
                queued.completion.set_exception(normalized)
            else:
                self._processed_intents += 1
                queued.completion.set_result(None)

    async def _apply(self, intent: ProductIntent) -> None:
        """执行一个Intent并发布结果；失败以异常抛出，由`_run`统一处理。"""
        if isinstance(intent, RefreshThreadsIntent):
            self._publish(threads=await _read_all_threads(self._session), last_notice=None)
            return
        if isinstance(intent, ReconnectIntent):
            connection = await self._session.connect()
            threads = await _read_all_threads(self._session)
            selected = self._state.selected_thread_id
            if selected is not None and selected not in {item.thread_id for item in threads}:
                self._session.clear_selected_thread()
                selected = None
            view = await _select_optional_thread(self._session, threads, selected)
            self._publish(
                phase=ControllerPhase.READY,
                connection_generation=connection.generation,
                threads=threads,
                selected_thread_id=selected,
                thread_view=view,
                last_notice=None,
            )
            return
        if isinstance(intent, CreateThreadIntent):
            await self._create_thread()
            return
        if isinstance(intent, SelectThreadIntent):
            view = await _select_thread(self._session, self._state.threads, intent.thread_id)
            self._publish(
                selected_thread_id=intent.thread_id,
                thread_view=view,
                last_notice=None,
            )
            return
        if isinstance(intent, SubmitPromptIntent):
            await self._submit_prompt(intent.prompt)
            return
        if isinstance(intent, LoadApprovalEvidenceIntent):
            evidence = await self._interactions.load_approval_evidence(
                self._state.thread_view, intent.binding
            )
            self._publish(approval_evidence=evidence, last_notice=None)
            return
        if isinstance(intent, ToggleAutoAcceptIntent):
            self._automation.auto_accept_edits = not self._automation.auto_accept_edits
            self._publish(auto_accept_edits=self._automation.auto_accept_edits, last_notice=None)
            return
        if isinstance(intent, InteractionIntent):
            await self._apply_interaction(intent)
            return
        raise ProductUIError("controller_intent_invalid", "产品操作类型无效")

    async def _apply_interaction(self, intent: InteractionIntent) -> None:
        """提交一次审批、提问或Action的答复，并发布答复后的会话列表与Thread视图。

        批准时勾选了“本会话不再询问”，则先在提交前取出这条待决审批，提交成功后才记入本会话
        规则；提交失败时规则不变，异常原样上抛。
        """
        remembered = (
            pending_approval(self._state.thread_view)
            if isinstance(intent, RespondApprovalIntent)
            and intent.remember_for_session
            and intent.outcome == "approved"
            else None
        )
        updated = await _execute_interaction(
            self._interactions,
            self._state.thread_view,
            self._state.approval_evidence,
            intent,
        )
        if remembered is not None:
            self._automation.remember(remembered)
        self._publish(
            threads=await _read_all_threads(self._session),
            thread_view=updated,
            approval_evidence=None,
            last_notice=None,
            auto_accept_edits=self._automation.auto_accept_edits,
        )

    async def _auto_approve(self) -> None:
        """按本会话规则处理待决审批；任何失败都退回人工审批，不中断轮询。"""

        try:
            updated = await auto_approve_pending(
                self._interactions, self._state.thread_view, self._automation
            )
            if updated is None:
                return
            threads = await _read_all_threads(self._session)
        except Exception as error:
            normalized = _product_error(error)
            self._publish(
                last_notice=ProductNotice(normalized.code, normalized.message, normalized.retryable)
            )
            return
        self._publish(
            threads=threads, thread_view=updated, approval_evidence=None, last_notice=None
        )

    async def _create_thread(self) -> tuple[UUID, ProductViewState]:
        """在当前工作区创建Thread并选中它；返回新Thread的身份与冷启动视图。"""
        workspace = self._state.workspace
        assert workspace is not None
        command = self._session.prepare_command()

        async def create(client: AgentClient, prepared: PreparedClientCommand) -> ThreadView:
            return await client.create_thread(workspace, request_id=prepared.request_id)

        thread = await self._session.execute_prepared(command, create)
        threads = await _read_all_threads(self._session)
        view = await self._session.hydrate_thread(thread.thread_id)
        self._publish(
            threads=threads,
            selected_thread_id=thread.thread_id,
            thread_view=view,
            last_notice=None,
        )
        return thread.thread_id, view

    async def _submit_prompt(self, prompt: str) -> None:
        """提交用户输入：没有选中的会话时先新建；当前会话已有活动Turn时拒绝。

        Raises:
            ProductUIError: `controller_prompt_invalid`——输入为空或超长；`controller_turn_active`。
        """
        if type(prompt) is not str or not prompt.strip() or len(prompt) > MAX_PROTOCOL_TEXT_CHARS:
            raise ProductUIError("controller_prompt_invalid", "输入内容为空或超过长度上限")
        thread_id, view = self._state.selected_thread_id, self._state.thread_view
        if thread_id is None or view is None:
            thread_id, view = await self._create_thread()  # 首条输入即开启会话，不必先按Ctrl+N
        if view.current_turn is not None and view.current_turn.status in ACTIVE_TURN_STATES:
            raise ProductUIError("controller_turn_active", "当前会话已有活动Turn")
        command = self._session.prepare_command()

        async def submit(client: AgentClient, prepared: PreparedClientCommand) -> None:
            await client.start_turn(
                thread_id,
                prompt,
                request_id=prepared.request_id,
                budget=interactive_turn_budget(
                    self._state.pricing, cost_visible=self._state.list_price is not None
                ),
            )

        await self._session.execute_prepared(command, submit)
        hydrated = await self._session.hydrate_thread(thread_id)
        self._publish(
            threads=await _read_all_threads(self._session),
            thread_view=hydrated,
            last_notice=None,
        )

    async def _poll_once(self) -> None:
        """轮询当前Thread一次并发布变化，然后尝试自动处理待决审批。

        轮询失败只发布原因，不中断Actor；Turn结束后的那次轮询顺便刷新会话列表。
        """
        if self._state.phase is not ControllerPhase.READY:
            return
        thread_id = self._state.selected_thread_id
        if thread_id is None or self._state.thread_view is None:
            return
        try:
            view = await self._session.poll_thread(thread_id, wait_ms=0)
        except Exception as error:
            normalized = _product_error(error)
            phase = (
                ControllerPhase.BROKEN
                if self._session.connection.phase is ConnectionPhase.BROKEN
                else ControllerPhase.READY
            )
            self._publish(
                phase=phase,
                connection_generation=self._session.connection.generation,
                last_notice=ProductNotice(
                    normalized.code, normalized.message, normalized.retryable
                ),
            )
            return
        if view != self._state.thread_view:
            turn = view.current_turn
            threads = (
                self._state.threads
                if turn is not None and turn.status in ACTIVE_TURN_STATES
                else await _read_all_threads(self._session)
            )
            self._publish(threads=threads, thread_view=view, last_notice=None)
        await self._auto_approve()

    async def close(self, *, deadline_seconds: float = 10.0) -> CloseReport:
        """停止接收新操作，等Actor做完手头的操作，再关闭连接；可以重复调用。

        Actor没有在时限内退出时取消它：被打断的操作与仍在排队的操作都以
        `controller_operation_unknown`结束——它们可能已经生效，不能当作失败。

        步骤：

        1. 不再接收新操作，发布`CLOSING`。
        2. 请Actor做完手头的操作后退出；时限内没有退出就取消它（见`_stop_actor`）。
        3. 把仍在排队的操作以`controller_operation_unknown`结束（见`_abandon_queued_intents`）。
        4. 在剩余时限内关闭Session连接。
        5. 发布`CLOSED`并记下关闭报告：Actor被取消时错误码为`controller_close_timeout`；否则连接
           没有在时限内关闭或关闭出错时为`controller_connection_close_failed`。

        Args:
            deadline_seconds: 整个关闭过程的时限，大于0且不超过30秒。

        Returns:
            关闭报告；重复调用返回第一次的报告。

        Raises:
            ValueError: `deadline_seconds`不在允许范围内。
        """

        if not 0 < deadline_seconds <= _MAX_CLOSE_DEADLINE_SECONDS:
            raise ValueError("关闭时限必须在0到30秒之间")
        if self._state.phase is ControllerPhase.CLOSED:
            assert self._close_report is not None
            return self._close_report
        self._accepting = False
        self._publish(phase=ControllerPhase.CLOSING)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + deadline_seconds
        forced = await self._stop_actor(loop, deadline)
        abandoned = _abandon_queued_intents(self._intents)
        error_code = "controller_close_timeout" if forced else None
        try:
            async with asyncio.timeout(max(_MIN_CLOSE_STEP_SECONDS, deadline - loop.time())):
                await self._session.close()
        except (TimeoutError, AgentSDKError, ProductUIError):
            error_code = error_code or "controller_connection_close_failed"
        clean = error_code is None
        notice = (
            None
            if error_code is None
            else ProductNotice(error_code, "产品客户端未能在时限内安全关闭", True)
        )
        self._publish(
            phase=ControllerPhase.CLOSED,
            last_notice=notice,
        )
        self._close_report = CloseReport(
            clean,
            self._processed_intents,
            abandoned,
            error_code,
        )
        return self._close_report

    async def _stop_actor(self, loop: asyncio.AbstractEventLoop, deadline: float) -> bool:
        """请Actor在`deadline`（事件循环时钟）之前做完手头的操作后退出；返回是否不得不取消它。

        放入停止标记后在`asyncio.shield`里等待Actor：时限到了只停止等待，不会因为超时把Actor
        本身取消在半途；随后显式取消Actor，并等它真正结束。Actor不存在或已经结束时直接返回False。
        """
        actor = self._actor
        if actor is None or actor.done():
            return False
        try:
            async with asyncio.timeout(max(_MIN_CLOSE_STEP_SECONDS, deadline - loop.time())):
                await self._intents.put(_STOP)
                await asyncio.shield(actor)
        except TimeoutError:
            actor.cancel()
            await asyncio.gather(actor, return_exceptions=True)
            return True
        return False


def _abandon_queued_intents(intents: asyncio.Queue[_QueuedIntent | _Stop]) -> int:
    """清空Intent队列，返回其中被放弃的操作个数。

    每个尚未结束的操作都以`controller_operation_unknown`（可重试）结束：它们可能已经生效，
    不能当作失败。队列里的停止标记不计入个数。
    """
    abandoned = 0
    closed_error = ProductUIError(
        "controller_operation_unknown",
        "产品操作未能在关闭时限内结算",
        retryable=True,
    )
    while not intents.empty():
        pending = intents.get_nowait()
        if isinstance(pending, _QueuedIntent):
            abandoned += 1
            if not pending.completion.done():
                pending.completion.set_exception(closed_error)
    return abandoned
