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
    _open_threads,
    _read_all_threads,
    _select_thread,
)
from harnessix.product_ui.turn_budget import interactive_turn_budget
from harnessix.protocol.contracts import (
    MAX_PROTOCOL_TEXT_CHARS,
    SkippedMcpTool,
    ThreadView,
    UnavailableMcpServer,
)
from harnessix.sdk import AgentClient, AgentSDKError

# 排队等待执行的Intent上限；队列满时`dispatch`以controller_busy拒绝。
MAX_PENDING_INTENTS: Final = 64
# `close`的`deadline_seconds`允许的最大值，单位秒；超过时`close`抛出`ValueError`。
_MAX_CLOSE_DEADLINE_SECONDS: Final = 30
# 关闭的每一步至少给这么长的时限，单位秒（1 毫秒）：整体时限已经用完时，这一步立即超时，
# 而不是把非正数交给`asyncio.timeout`。
_MIN_CLOSE_STEP_SECONDS: Final = 0.001


# 控制器的生命周期阶段：CREATED→STARTING→READY；启动失败或运行中连接中断时为BROKEN，
# 运行中的中断经ReconnectIntent重新连接成功后回到READY；close()经CLOSING到CLOSED。
class ControllerPhase(StrEnum):
    # 刚构造，`start`尚未调用；只有这一阶段允许调用`start`。
    CREATED = "created"
    # `start`正在建立连接、列举Thread并恢复选中的Thread。
    STARTING = "starting"
    # 连接就绪：Actor执行Intent，空闲时轮询当前Thread（只有这一阶段才轮询）。
    READY = "ready"
    # 启动失败（此后只接受`ReconnectIntent`），或Session连接已进入`ConnectionPhase.BROKEN`。
    BROKEN = "broken"
    # `close`已停止接收Intent，正在停止Actor并关闭连接。
    CLOSING = "closing"
    # `close`已完成；再次调用`close`直接返回第一次的关闭报告。
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class ProductNotice:
    """允许进入界面的一条稳定错误信息，作为`ProductControllerState.last_notice`显示在状态栏。

    由Controller从`ProductUIError`（`AgentSDKError`先经`_product_error`转换）生成；不认识的异常
    只得到`controller_internal_failure`和固定文案，不携带异常原文。

    Attributes:
        code: 稳定错误码，例如`controller_busy`、`connection_not_ready`；F1帮助按它选条目。
        message: 错误对象的`message`，可以直接显示给用户。
        retryable: 为真表示原样重试同一操作在技术上可能成功；它不授权自动重放领域命令。
    """

    code: str
    message: str
    retryable: bool


@dataclass(frozen=True, slots=True)
class ProductControllerState:
    """终端界面消费的不可变工作区级快照，不复制Transcript持久事实。

    只由`ProductController._publish`创建（每次发布`revision`加一）；界面经`next_update`取得，
    按`revision`丢弃过期快照。字段说明写在各字段上方的注释里。
    """

    # 控制器的生命周期阶段，见`ControllerPhase`。
    phase: ControllerPhase = ControllerPhase.CREATED
    # `start`解析出的工作区绝对路径（`Path.resolve(strict=True)`的结果）；`start`之前为None。
    # 只在内存中，不写入客户端状态文件。
    workspace: str | None = None
    # 连接代际：每次（重新）建立连接加一。
    connection_generation: int = 0
    # 当前工作区全部未归档的Thread，按更新时间与Thread ID倒序；最多`MAX_PRODUCT_THREADS`个。
    threads: tuple[ThreadView, ...] = ()
    # 当前选中的Thread；None表示还没有选中任何会话（首条输入会先新建一个）。
    selected_thread_id: UUID | None = None
    # 选中Thread的完整投影；没有选中时为None。
    thread_view: ProductViewState | None = None
    # 当前待决审批已读取的证据；只在内存中，待决审批的完整身份变化时由`_publish`清除。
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
    # 当前连接的服务端启动时没连上的MCP Server；状态栏提示，F1看原因。每次（重新）连接时更新。
    unavailable_mcp_servers: tuple[UnavailableMcpServer, ...] = ()
    # 当前连接的服务端启动时，连上的MCP Server跳过的工具（ADR 0127第3版）；与上一项同样提示、更新。
    skipped_mcp_tools: tuple[SkippedMcpTool, ...] = ()


@dataclass(frozen=True, slots=True)
class StartRequest:
    """`ProductController.start`的输入：固定单个Workspace，并可显式指定要恢复的会话。

    由`cli.code_main`按命令行参数创建；启动失败时Controller保留它，`ReconnectIntent`按它重试。

    Attributes:
        workspace: 工作区目录的路径文本；`start`在后台线程里把它解析成真实存在的目录。
        resume_thread_id: `--resume`给出的Thread；None表示恢复客户端状态里上次选中的会话。
            给出的Thread不在当前工作区时`start`以`controller_thread_missing`失败。
        connecting_note: 这次启动连接Agent Server要等什么的一句话（例如正在启动哪些MCP
            Server），界面在连接期间显示；None表示没有特别要等的事。Controller不使用它。
    """

    workspace: str
    resume_thread_id: UUID | None = None
    connecting_note: str | None = None


@dataclass(frozen=True, slots=True)
class CreateThreadIntent:
    """为固定Workspace创建并选择一个新Thread。"""

    pass


@dataclass(frozen=True, slots=True)
class SelectThreadIntent:
    """选择列表中已经验证属于当前Workspace的Thread。

    Attributes:
        thread_id: 要选中的Thread；不在`ProductControllerState.threads`里时以
            `controller_thread_missing`失败。
    """

    thread_id: UUID


@dataclass(frozen=True, slots=True)
class SubmitPromptIntent:
    """向当前无活动Turn的Thread提交一条用户输入。

    Attributes:
        prompt: 用户输入的原文；去掉首尾空白后不能为空，长度不超过`MAX_PROTOCOL_TEXT_CHARS`
            个Unicode字符，否则以`controller_prompt_invalid`失败。
    """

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
    """排队中的Intent，以及执行完毕后用来通知`dispatch`调用方的Future。

    由`dispatch`创建并放入Intent队列；Actor执行后设置`completion`的结果或异常，关闭时
    `_abandon_queued_intents`以`controller_operation_unknown`结束仍在排队的项。

    Attributes:
        intent: 界面交来的操作。
        completion: 操作结束的通知：成功时结果为None，失败时携带归一后的`ProductUIError`。
    """

    intent: ProductIntent
    completion: asyncio.Future[None]


class _Stop:
    """放进Intent队列的结束标记：Actor取到它即退出。"""

    pass


# 唯一的结束标记实例；`close`把它排在已接纳的Intent之后，Actor取到它时退出主循环。
_STOP = _Stop()


def _product_error(error: BaseException) -> ProductUIError:
    """把任意异常归一成可以进入界面的`ProductUIError`；不认识的异常只给固定文案，不带原始内容。

    Args:
        error: Intent执行、轮询或启动过程中捕获的异常。

    Returns:
        `ProductUIError`原样返回；`AgentSDKError`转换为同码、同说明、同可重试标志的
        `ProductUIError`；其他异常一律返回`controller_internal_failure`。
    """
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
    """按Intent的种类调用`InteractionService`的对应方法，返回操作后的Thread视图。

    Args:
        service: 执行审批、回答、取消与补充说明的交互服务。
        view: 当前选中Thread的投影；None表示没有选中会话，由服务以对应的过期错误拒绝。
        evidence: 当前待决审批已读取的证据，只有审批答复使用；None表示还没有读取。
        intent: 领域交互Intent：审批答复、问题回答、取消Turn或补充说明之一。

    Returns:
        交互命令提交并重新恢复之后的Thread视图。

    Raises:
        ProductUIError: `controller_intent_invalid`——Intent不是上述四类之一（例如
            `LoadApprovalEvidenceIntent`，它由`_apply`单独处理）；其余错误来自交互服务。
        AgentSDKError: 交互命令发送失败。
    """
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

    会访问文件系统，`start`在后台线程里调用它，避免阻塞事件循环。

    Args:
        value: 用户给出的工作区路径，相对路径按当前目录解析，符号链接解析到最终目标。

    Returns:
        解析后的绝对路径文本。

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


def _poll_interval_seconds(state: ProductControllerState) -> float:
    """给出Actor下一次等待Intent的时限，也就是没有Intent时的轮询间隔。

    Args:
        state: 当前发布的快照；只看选中Thread的当前Turn。

    Returns:
        当前Turn处于`ACTIVE_TURN_STATES`时为0.1秒，让运行中的进度及时显示；没有Turn或
        Turn已结束时为1秒，减少空闲时的请求。
    """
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
        self._unstarted: StartRequest | None = None  # 启动失败后只接受重连，按此请求再试

    @property
    def state(self) -> ProductControllerState:
        """最近发布的状态快照。"""
        return self._state

    def _publish(self, **changes: object) -> ProductControllerState:
        """合成并发布一份新快照：Revision加一，队列里还没被取走的旧快照被它替换。

        流程：
        1. 更换`thread_view`而没有同时给出审批证据时，经`retained_approval_evidence`只保留
           仍与新视图中待决审批完整身份一致的证据，其余清除；
        2. 用`changes`替换当前快照的对应字段，`revision`加一；
        3. 更新队列（容量1）里还有未取走的旧快照时先丢弃它，再放入新快照，所以慢界面最多
           积压一份。

        Args:
            **changes: 要替换的`ProductControllerState`字段及新值；字段名必须存在，否则
                `dataclasses.replace`抛出`TypeError`。

        Returns:
            新发布的快照，同时也是`self.state`的新值。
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
        """等待下一份合并后的状态；慢View最多积压一份快照。

        Returns:
            最近发布、尚未被取走的快照；中间被覆盖的Revision不会再送达。
        """

        return await self._updates.get()

    async def start(self, request: StartRequest) -> ProductControllerState:
        """建立连接并恢复显式或最近选择的Thread，然后启动单写者Actor。

        流程：
        1. 只允许在`CREATED`阶段调用一次，否则抛出`controller_already_started`；
        2. 在后台线程里解析工作区，失败时抛出`product_workspace_invalid`（此时阶段仍为
           `CREATED`，Actor不启动）；
        3. 发布`STARTING`，经`_open`连接、列举Thread并恢复显式或上次选中的Thread，成功后为
           `READY`；显式要恢复的会话不在当前工作区时失败，上次选中的会话已经不在时只清除本地记录；
        4. 第3步失败时发布`BROKEN`与失败说明，并记下本次请求（`_unstarted`）；
        5. 无论第3步成败都开始接收Intent并启动Actor：失败后界面提示按Ctrl+R重连，Actor此时
           只接受`ReconnectIntent`，它按同一请求重试；
        6. 第3步失败时把归一后的错误抛给调用方，否则返回`READY`快照。

        Args:
            request: 工作区与可选的要恢复的Thread。

        Returns:
            启动完成后的状态快照。

        Raises:
            ProductUIError: `controller_already_started`——已经调用过；
                `product_workspace_invalid`——工作区不存在或不是目录；`controller_thread_missing`
                ——要恢复的会话不属于当前工作区；连接与读取会话的失败以其错误码抛出（`AgentSDKError`
                已转换为同码的`ProductUIError`）。
        """

        # 1. 只能启动一次。
        if self._state.phase is not ControllerPhase.CREATED:
            raise ProductUIError("controller_already_started", "产品控制器已经启动")
        # 2. 解析工作区（访问文件系统，放到后台线程）。
        workspace = await asyncio.to_thread(_resolved_workspace, request.workspace)
        self._publish(phase=ControllerPhase.STARTING, workspace=workspace, last_notice=None)
        # 3～4. 连接并恢复会话；失败时记下错误，稍后在Actor启动之后再抛出。
        failure: ProductUIError | None = None
        try:
            await self._open(request.resume_thread_id)
        except Exception as error:
            failure = _product_error(error)
            self._publish(
                phase=ControllerPhase.BROKEN,
                connection_generation=self._session.connection.generation,
                last_notice=ProductNotice(failure.code, failure.message, failure.retryable),
            )
            self._unstarted = request  # 界面提示按Ctrl+R重连：照样启动Actor，重连按同一请求再试
        # 5. 成败都启动Actor，失败后它只接受重连。
        self._accepting = True
        self._actor = asyncio.create_task(self._run(), name="harnessix-product-controller")
        if failure is not None:
            raise failure from None
        return self._state

    async def _open(self, resume_thread_id: UUID | None) -> None:
        """建立新一代连接、读出会话列表并恢复要选中的Thread，成功后发布`READY`快照。

        启动与`ReconnectIntent`共用这一步；成功时清除`_unstarted`，此后Actor接受全部Intent。
        失败时异常原样上抛，不发布快照，`_unstarted`保持原值。

        Args:
            resume_thread_id: 显式要恢复的Thread；None表示恢复客户端状态里上次选中的会话
                （没有记录或它已不在列表里时不选中任何会话）。

        Raises:
            ProductUIError: `controller_thread_missing`——显式要恢复的Thread不在当前工作区；
                以及`_open_threads`传出的连接、分页与投影错误。
            AgentSDKError: 握手或读取失败。
        """
        opened = await _open_threads(self._session, resume_thread_id)
        self._unstarted = None
        self._publish(phase=ControllerPhase.READY, last_notice=None, **opened)

    async def dispatch(self, intent: ProductIntent) -> None:
        """排队一个Intent并等它执行完；取消调用者只停止等待，不取消已接纳的领域操作。

        流程：
        1. 控制器没有在接收Intent（未启动、正在关闭或Actor已结束）时拒绝；
        2. 创建完成通知Future，并挂一个回调读取它的异常，避免调用方已取消等待时事件循环
           报告“异常从未被读取”；
        3. 不等待地放入容量为`MAX_PENDING_INTENTS`的队列，满了立即拒绝，不分配Command ID；
        4. 在`asyncio.shield`里等待完成通知：调用方被取消时只停止等待，Actor照常执行这个Intent。

        Args:
            intent: 界面交来的操作，必须是`ProductIntent`中的一类。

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

        流程（每一轮）：
        1. 按`_poll_interval_seconds`等待下一个Intent；等待超时则轮询一次当前Thread并进入下一轮；
        2. 取到`_STOP`时退出循环；
        3. 执行Intent：成功时累计`processed_intents`并通知调用方；
        4. 执行失败时发布带原因的快照，并把归一后的同一错误交给`dispatch`的调用方；Session连接
           已是`BROKEN`、或启动尚未成功（`_unstarted`不为None）时阶段为`BROKEN`，否则保持`READY`；
        5. 执行中被取消（`close`超时取消Actor）时，把这个Intent以`controller_operation_unknown`
           结束后继续向上抛出取消，Actor随之结束。
        """
        while True:
            # 1. 等待Intent，超时即轮询。
            try:
                queued = await asyncio.wait_for(
                    self._intents.get(), timeout=_poll_interval_seconds(self._state)
                )
            except TimeoutError:
                await self._poll_once()
                continue
            # 2. 结束标记。
            if isinstance(queued, _Stop):
                return
            # 3～5. 执行一个Intent并结算它的完成通知。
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
                    or self._unstarted is not None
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
        """执行一个Intent并发布结果；失败以异常抛出，由`_run`统一处理。

        分派规则：
        1. `RefreshThreadsIntent`与`ReconnectIntent`在任何阶段都执行；重连在启动失败后按启动
           请求重试，否则恢复上次选中的会话；
        2. 启动尚未成功（`_unstarted`不为None）时，其余Intent一律以`controller_not_ready`拒绝；
        3. 新建、选择、提交输入、读取审批证据、切换自动接受修改各自执行并发布快照；
        4. 审批答复、回答、取消与补充说明经`_apply_interaction`提交。

        Args:
            intent: 从队列取出的操作。

        Raises:
            ProductUIError: `controller_not_ready`——启动尚未成功时收到重连以外的Intent；
                `controller_intent_invalid`——Intent类型不在`ProductIntent`之内；其余为各操作
                自身的失败。
            AgentSDKError: 协议请求失败。
        """
        if isinstance(intent, RefreshThreadsIntent):
            self._publish(threads=await _read_all_threads(self._session), last_notice=None)
            return
        if isinstance(intent, ReconnectIntent):
            # 启动失败后按启动请求重试；此后恢复上次选中的会话（打开成功时已写入客户端状态）。
            await self._open(None if self._unstarted is None else self._unstarted.resume_thread_id)
            return
        if self._unstarted is not None:
            raise ProductUIError("controller_not_ready", "产品控制器未接收新操作")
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
        """提交一次审批答复、问题回答、取消或补充说明，并发布之后的会话列表与Thread视图。

        流程：
        1. 批准且勾选了“记住”（`remember_for_session`）时，在提交前从当前视图取出这条待决审批；
        2. 经`_execute_interaction`提交并重新恢复Thread视图；
        3. 提交成功后才把第1步取出的审批交给`ApprovalAutomation.remember`（本会话规则或长期
           保存的命令前缀）；提交失败时规则不变，异常原样上抛；
        4. 发布新的会话列表与视图，清除已用过的审批证据。

        Args:
            intent: 领域交互Intent（审批答复、问题回答、取消Turn、补充说明之一）。

        Raises:
            ProductUIError: 交互服务的发送前校验失败（如`approval_stale`、`turn_control_stale`）。
            AgentSDKError: 交互命令发送失败。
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
        """在当前工作区创建Thread并选中它，然后发布包含它的会话列表与视图。

        流程：
        1. 先持久分配一个Command ID（`prepare_command`），再发送`thread/create`；
        2. 重新读出会话列表，并从游标0恢复新Thread的视图（恢复时它被记为选中）；
        3. 发布新列表、选中的Thread与视图。
        任何一步失败时异常原样上抛；第1步之后失败时，已分配的Command ID保持消费。

        Returns:
            新Thread的ID与恢复出的视图（`_submit_prompt`据此继续提交首条输入）。

        Raises:
            ProductUIError: `connection_not_ready`、客户端状态写入失败或投影错误。
            AgentSDKError: 创建或读取失败。
        """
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

        流程：
        1. 校验输入，非法时拒绝且不分配Command ID；
        2. 没有选中的会话时先按`_create_thread`新建并选中一个（首条输入即开始会话）；
        3. 当前Turn仍处于`ACTIVE_TURN_STATES`时拒绝；
        4. 分配Command ID后发送`turn/start`，预算由`interactive_turn_budget`按计价与费用是否
           可见给出；
        5. 重新恢复Thread视图，发布新的会话列表与视图。

        Args:
            prompt: 用户输入原文。

        Raises:
            ProductUIError: `controller_prompt_invalid`——输入不是字符串、去掉空白后为空或超过
                `MAX_PROTOCOL_TEXT_CHARS`个字符；`controller_turn_active`——当前会话已有活动Turn；
                以及连接与投影错误。
            AgentSDKError: 发送或读取失败。
        """
        # 1. 校验输入。
        if type(prompt) is not str or not prompt.strip() or len(prompt) > MAX_PROTOCOL_TEXT_CHARS:
            raise ProductUIError("controller_prompt_invalid", "输入内容为空或超过长度上限")
        thread_id, view = self._state.selected_thread_id, self._state.thread_view
        if thread_id is None or view is None:
            thread_id, view = await self._create_thread()  # 首条输入即开启会话，不必先按Ctrl+N
        # 3. 同一会话同一时刻只能有一个活动Turn。
        if view.current_turn is not None and view.current_turn.status in ACTIVE_TURN_STATES:
            raise ProductUIError("controller_turn_active", "当前会话已有活动Turn")
        # 4. 先持久分配Command ID，再发送。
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
        # 5. 从持久事实恢复视图并发布。
        hydrated = await self._session.hydrate_thread(thread_id)
        self._publish(
            threads=await _read_all_threads(self._session),
            thread_view=hydrated,
            last_notice=None,
        )

    async def _poll_once(self) -> None:
        """轮询当前Thread一次并发布变化，然后尝试自动处理待决审批。

        流程：
        1. 阶段不是`READY`、没有选中会话或视图尚未恢复时什么也不做；
        2. 以`wait_ms=0`读取一页事件；失败时只发布原因（连接已断时阶段转为`BROKEN`），
           不中断Actor，也不尝试自动审批；
        3. 视图有变化时发布；当前Turn已不在运行时顺便重新读取会话列表（列表里的状态与轮数随之
           更新），运行中则沿用原列表以减少请求；
        4. 按本会话规则自动处理待决审批（`_auto_approve`）。
        """
        # 1. 只在就绪且有已恢复的选中会话时轮询。
        if self._state.phase is not ControllerPhase.READY:
            return
        thread_id = self._state.selected_thread_id
        if thread_id is None or self._state.thread_view is None:
            return
        # 2. 读取一页事件；失败只发布原因。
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
        # 3. 发布变化；Turn不在运行时刷新会话列表。
        if view != self._state.thread_view:
            turn = view.current_turn
            threads = (
                self._state.threads
                if turn is not None and turn.status in ACTIVE_TURN_STATES
                else await _read_all_threads(self._session)
            )
            self._publish(threads=threads, thread_view=view, last_notice=None)
        # 4. 自动处理待决审批。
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
        # 重复调用直接返回第一次的报告。
        if self._state.phase is ControllerPhase.CLOSED:
            assert self._close_report is not None
            return self._close_report
        # 1. 停止接收新操作。
        self._accepting = False
        self._publish(phase=ControllerPhase.CLOSING)
        loop = asyncio.get_running_loop()
        # 整个关闭过程的绝对截止时刻，单位是事件循环时钟的秒；后续每一步只用剩余时间。
        deadline = loop.time() + deadline_seconds
        # 2. 停止Actor；forced为真表示时限内没有退出、被取消了。
        forced = await self._stop_actor(loop, deadline)
        # 3. 结束仍在排队的操作。
        abandoned = _abandon_queued_intents(self._intents)
        error_code = "controller_close_timeout" if forced else None
        # 4. 在剩余时限内关闭连接。
        try:
            async with asyncio.timeout(max(_MIN_CLOSE_STEP_SECONDS, deadline - loop.time())):
                await self._session.close()
        except (TimeoutError, AgentSDKError, ProductUIError):
            error_code = error_code or "controller_connection_close_failed"
        # 5. 发布CLOSED并记下报告。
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
        停止标记排在已接纳的Intent之后，所以时限足够时这些Intent都会执行完。

        Args:
            loop: 当前事件循环，用它的时钟计算剩余时间。
            deadline: 绝对截止时刻，单位是`loop.time()`的秒。

        Returns:
            True表示Actor没有在时限内退出、已被取消；False表示Actor自行退出或本来就没有运行。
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

    Args:
        intents: Controller的Intent队列；调用时Actor已经退出或被取消，不会再并发取出。

    Returns:
        被放弃的`_QueuedIntent`个数，写入`CloseReport.abandoned_intents`。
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
