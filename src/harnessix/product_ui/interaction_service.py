"""领域交互的执行：读取并核对审批证据，把审批、回答、取消与补充说明变成协议命令。

每个操作都先用当前视图复核身份（窗口打开之后状态可能已经变化）；复核不过就不分配命令身份、
不发送任何请求。命令发出之后重新读取Thread，返回最新视图。

本模块不负责：决定何时发起交互（Controller与界面）、自动审批规则（`approval_automation`）。
"""

from __future__ import annotations

import asyncio
import hashlib
from typing import Final
from uuid import UUID

from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.interactions import (
    ApprovalBinding,
    ApprovalEvidence,
    ApprovalEvidenceStatus,
    CancelTurnIntent,
    RespondApprovalIntent,
    RespondQuestionIntent,
    SteerTurnIntent,
    active_turn_control,
    approval_review,
    pending_question,
)
from harnessix.product_ui.projection import ProductViewState
from harnessix.product_ui.session import (
    ConnectionPhase,
    PreparedClientCommand,
    RecoverableAgentSession,
)
from harnessix.protocol.artifact_limits import (
    ARTIFACT_PAGE_LIMIT as ARTIFACT_PAGE_LIMIT,
)
from harnessix.protocol.artifact_limits import (
    ARTIFACT_READ_TIMEOUT_SECONDS as ARTIFACT_READ_TIMEOUT_SECONDS,
)
from harnessix.protocol.artifact_limits import (
    MAX_ARTIFACT_PAGES as MAX_ARTIFACT_PAGES,
)
from harnessix.protocol.contracts import (
    MAX_PROTOCOL_TEXT_CHARS,
    ApprovalRespondParams,
    PublicApprovalDecision,
    PublicArtifactRef,
    QuestionRespondParams,
)
from harnessix.sdk import AgentClient, AgentSDKError
from harnessix.sdk.approval_response import respond_approval_or_close_expired

# 终端界面提交审批决定时使用的审批人标识，写入审批记录的`actor`；对话记录据此与
# `harnessix:`开头的系统审批（沙箱策略自动放行）区分。
LOCAL_APPROVAL_ACTOR: Final = "harnessix-code-local-user"


class _EvidenceFailure(Exception):
    """读取差异证据时的失败，带稳定错误码；只在本模块内使用，最终转成“证据不可用”而不向上抛出。"""

    def __init__(self, code: str) -> None:
        """记下失败的稳定错误码。

        Args:
            code: 稳定错误码：`diff_unavailable`、`artifact_reference_changed`、
                `artifact_pagination_stalled`或`artifact_integrity_failed`。
        """
        self.code = code


def _validate_reference(reference: PublicArtifactRef) -> None:
    """只接受完整存档、格式为jsonl/v1的差异引用；其余按差异不可用处理。

    Args:
        reference: 审批请求里的差异Artifact引用。

    Raises:
        _EvidenceFailure: `diff_unavailable`——存档不完整，或格式不是`jsonl/v1`。
    """
    if not reference.complete or reference.format != "jsonl/v1":
        raise _EvidenceFailure("diff_unavailable")


async def _read_artifact(
    session: RecoverableAgentSession,
    thread_id: UUID,
    reference: PublicArtifactRef,
) -> tuple[str, int]:
    """把一个差异Artifact完整读出并逐项核对，任何不一致都拒绝使用。

    逐页核对：返回的引用与审批绑定的引用相同、偏移连贯、每页以换行结尾且条数不超限；读完后核对
    总记录数、UTF-8字节数与SHA-256都和引用一致。页数有上限，超过即视为分页没有推进。

    流程：
    1. 校验引用是完整的`jsonl/v1`存档；
    2. 确认服务端握手时声明了Artifact分页能力与`artifact/read`方法；
    3. 最多读`MAX_ARTIFACT_PAGES`页、每页`ARTIFACT_PAGE_LIMIT`条，逐页核对引用、偏移、
       换行结尾与累计条数和字节数；
    4. 读完后核对总记录数、UTF-8字节数与SHA-256。
    整个读取在一次`execute_query`里完成（持有Session的操作锁，不消费Command ID）；总时限
    由调用方`load_approval_evidence`用`ARTIFACT_READ_TIMEOUT_SECONDS`控制。

    Args:
        session: 已连接就绪的会话。
        thread_id: 审批所属的Thread。
        reference: 审批请求里的差异Artifact引用，核对以它为准。

    Returns:
        （完整正文，记录数）。

    Raises:
        _EvidenceFailure: `diff_unavailable`——引用不完整，或服务端没有提供Artifact分页；
            `artifact_reference_changed`、`artifact_pagination_stalled`、
            `artifact_integrity_failed`——核对不通过。
        AgentSDKError: 读取请求失败，原样抛出（连接类错误同时把连接记为BROKEN）。
    """
    # 1. 只读取完整的jsonl/v1存档。
    _validate_reference(reference)

    async def read(client: AgentClient) -> tuple[str, int]:
        """在Session操作锁内逐页读出并核对差异存档。

        Args:
            client: 当前就绪的SDK客户端。

        Returns:
            （完整正文，记录数）。

        Raises:
            _EvidenceFailure: 能力缺失或核对不通过，错误码同外层函数。
            AgentSDKError: 读取请求失败。
        """
        # 2. 服务端必须支持Artifact分页读取。
        initialized = client.initialized
        if (
            initialized is None
            or not initialized.capabilities.artifact_pages
            or "artifact/read" not in initialized.capabilities.methods
        ):
            raise _EvidenceFailure("diff_unavailable")
        # 下一页的起始记录序号；每页之后前进本页的记录数。
        offset = 0
        # 已读出的累计记录数与UTF-8字节数，随时与引用声明的总数比较，超出即拒绝。
        records = 0
        size_bytes = 0
        chunks: list[str] = []
        # 3. 逐页读取并核对；循环正常走完（没有break）表示页数超限。
        for _ in range(MAX_ARTIFACT_PAGES):
            page = await client.read_artifact(
                thread_id,
                reference.artifact_id,
                offset=offset,
                limit=ARTIFACT_PAGE_LIMIT,
            )
            if page.artifact != reference:
                raise _EvidenceFailure("artifact_reference_changed")
            if page.offset != offset:
                raise _EvidenceFailure("artifact_pagination_stalled")
            if page.text and not page.text.endswith("\n"):
                raise _EvidenceFailure("artifact_integrity_failed")
            page_records = page.text.count("\n")
            page_bytes = len(page.text.encode("utf-8"))
            chunks.append(page.text)
            records += page_records
            size_bytes += page_bytes
            if (
                page_records > ARTIFACT_PAGE_LIMIT
                or records > reference.records
                or size_bytes > reference.size_bytes
            ):
                raise _EvidenceFailure("artifact_integrity_failed")
            if page.next_offset is None:
                break
            if page_records == 0 or page.next_offset != offset + page_records:
                raise _EvidenceFailure("artifact_pagination_stalled")
            offset = page.next_offset
        else:
            raise _EvidenceFailure("artifact_pagination_stalled")
        # 4. 读完后核对总记录数、字节数与SHA-256。
        text = "".join(chunks)
        body = text.encode("utf-8")
        if (
            records != reference.records
            or len(body) != reference.size_bytes
            or hashlib.sha256(body).hexdigest() != reference.sha256
        ):
            raise _EvidenceFailure("artifact_integrity_failed")
        return text, records

    return await session.execute_query(read)


async def _respond_approval(
    session: RecoverableAgentSession,
    view: ProductViewState | None,
    evidence: ApprovalEvidence | None,
    intent: RespondApprovalIntent,
) -> ProductViewState:
    """复核身份与证据后提交一次审批决定，返回提交后的Thread视图。

    审批已经过期时由`respond_approval_or_close_expired`续跑同一Turn，使它以时限失败结束。

    流程：
    1. 用当前视图与证据生成审批视图（`approval_review`），完整身份必须与Intent相同；
    2. 校验决定只能是批准或拒绝，原因不超过2000个字符；
    3. 批准时证据必须允许批准（NOT_REQUIRED、INLINE或READY）；
    4. 前三步都通过后才分配Command ID，以`LOCAL_APPROVAL_ACTOR`为审批人发送决定；
    5. 从持久事实重新恢复Thread视图并返回。
    第1～3步失败时不分配Command ID、不发任何请求。

    Args:
        session: 已连接就绪的会话。
        view: 当前Thread视图。
        evidence: Controller快照里已读取的审批证据；None表示没有读取。
        intent: 审批窗口或自动审批给出的决定。

    Returns:
        提交之后恢复出的Thread视图。

    Raises:
        ProductUIError: `approval_stale`——审批身份已经变化；`approval_decision_invalid`——决定或
            原因不合法；`approval_evidence_required`——证据不完整时试图批准；
            `interaction_state_invalid`——待决审批无法唯一确定。
        AgentSDKError: 提交或恢复失败（`approval_expired`已在内部转为续跑，不会抛出）。
    """
    review = approval_review(view, evidence)
    if review.pending.binding != intent.binding:
        raise ProductUIError("approval_stale", "审批身份已经变化")
    if intent.outcome not in {"approved", "rejected"}:
        raise ProductUIError("approval_decision_invalid", "审批决定无效")
    if intent.reason is not None and len(intent.reason) > 2000:
        raise ProductUIError("approval_decision_invalid", "审批原因超过长度上限")
    if intent.outcome == "approved" and not review.approve_allowed:
        raise ProductUIError("approval_evidence_required", "批准前必须获得完整变更证据")
    command = session.prepare_command()

    async def respond(client: AgentClient, prepared: PreparedClientCommand) -> None:
        await respond_approval_or_close_expired(
            client,
            ApprovalRespondParams(
                request_id=prepared.request_id,
                thread_id=intent.binding.thread_id,
                turn_id=intent.binding.turn_id,
                approval_id=intent.binding.approval_id,
                fingerprint=intent.binding.fingerprint,
                decision=PublicApprovalDecision(
                    outcome=intent.outcome,
                    actor=LOCAL_APPROVAL_ACTOR,
                    reason=intent.reason,
                ),
            ),
        )

    await session.execute_prepared(command, respond)
    return await session.hydrate_thread(intent.binding.thread_id)


async def _respond_question(
    session: RecoverableAgentSession,
    view: ProductViewState | None,
    intent: RespondQuestionIntent,
) -> ProductViewState:
    """复核身份后提交回答（去掉首尾空白），返回提交后的Thread视图。

    复核或校验失败时不分配Command ID、不发任何请求；通过后分配Command ID、发送回答，再从持久
    事实恢复视图。

    Args:
        session: 已连接就绪的会话。
        view: 当前Thread视图。
        intent: 回答窗口给出的回答。

    Returns:
        提交之后恢复出的Thread视图。

    Raises:
        ProductUIError: `question_stale`——问题身份已经变化；`question_answer_invalid`——回答为空
            或超过4000字符。
        AgentSDKError: 提交或恢复失败。
    """
    pending = pending_question(view)
    if pending is None or pending.binding != intent.binding:
        raise ProductUIError("question_stale", "问题身份已经变化")
    if type(intent.answer) is not str or not intent.answer.strip() or len(intent.answer) > 4000:
        raise ProductUIError("question_answer_invalid", "回答为空或超过长度上限")
    command = session.prepare_command()

    async def respond(client: AgentClient, prepared: PreparedClientCommand) -> None:
        await client.respond_question(
            QuestionRespondParams(
                request_id=prepared.request_id,
                thread_id=intent.binding.thread_id,
                turn_id=intent.binding.turn_id,
                question_id=intent.binding.question_id,
                answer=intent.answer.strip(),
            )
        )

    await session.execute_prepared(command, respond)
    return await session.hydrate_thread(intent.binding.thread_id)


async def _cancel_turn(
    session: RecoverableAgentSession,
    view: ProductViewState | None,
    intent: CancelTurnIntent,
) -> ProductViewState:
    """复核身份后取消Turn，返回提交后的Thread视图。

    复核失败时不分配Command ID；通过后分配Command ID、发送`turn/cancel`，再从持久事实恢复视图。

    Args:
        session: 已连接就绪的会话。
        view: 当前Thread视图。
        intent: 要取消的Turn。

    Returns:
        提交之后恢复出的Thread视图。

    Raises:
        ProductUIError: `turn_control_stale`——Turn身份已经变化，或已经不可取消。
        AgentSDKError: 发送或恢复失败。
    """
    control = active_turn_control(view)
    if control is None or control.binding != intent.binding or not control.can_cancel:
        raise ProductUIError("turn_control_stale", "当前Turn已经不可取消")
    command = session.prepare_command()

    async def cancel(client: AgentClient, prepared: PreparedClientCommand) -> None:
        await client.cancel_turn(
            intent.binding.thread_id,
            intent.binding.turn_id,
            request_id=prepared.request_id,
        )

    await session.execute_prepared(command, cancel)
    return await session.hydrate_thread(intent.binding.thread_id)


async def _steer_turn(
    session: RecoverableAgentSession,
    view: ProductViewState | None,
    intent: SteerTurnIntent,
) -> ProductViewState:
    """复核身份后向Turn追加补充说明，返回提交后的Thread视图。

    复核或校验失败时不分配Command ID；通过后分配Command ID、原样发送说明（不去空白），再从
    持久事实恢复视图。

    Args:
        session: 已连接就绪的会话。
        view: 当前Thread视图。
        intent: 补充说明；一键收尾时正文是固定的收尾说明。

    Returns:
        提交之后恢复出的Thread视图。

    Raises:
        ProductUIError: `turn_control_stale`——Turn身份已经变化，或已经不接受补充说明；
            `steering_invalid`——说明为空或超过`MAX_PROTOCOL_TEXT_CHARS`个字符。
        AgentSDKError: 发送或恢复失败。
    """
    control = active_turn_control(view)
    if control is None or control.binding != intent.binding or not control.can_steer:
        raise ProductUIError("turn_control_stale", "当前Turn已经不可补充输入")
    if (
        type(intent.text) is not str
        or not intent.text.strip()
        or len(intent.text) > MAX_PROTOCOL_TEXT_CHARS
    ):
        raise ProductUIError("steering_invalid", "补充输入为空或超过长度上限")
    command = session.prepare_command()

    async def steer(client: AgentClient, prepared: PreparedClientCommand) -> None:
        await client.steer_turn(
            intent.binding.thread_id,
            intent.binding.turn_id,
            intent.text,
            request_id=prepared.request_id,
        )

    await session.execute_prepared(command, steer)
    return await session.hydrate_thread(intent.binding.thread_id)


class InteractionService:
    """领域交互的执行入口，由Controller在它的Actor任务里逐个调用。

    不保存状态：每次调用都由调用方传入当前视图。提交类的方法先复核、再向Session领取命令身份、
    然后发送；复核失败时不消耗命令身份。连接中断时`AgentSDKError`原样抛出，由Controller处理。
    """

    def __init__(self, session: RecoverableAgentSession) -> None:
        """创建交互服务；不做I/O。

        Args:
            session: 发送命令与查询所用的会话，由Controller持有并负责关闭。
        """
        self._session = session

    async def load_approval_evidence(
        self,
        view: ProductViewState | None,
        binding: ApprovalBinding,
    ) -> ApprovalEvidence:
        """为当前待决审批准备证据；需要差异存档时把它读出并核对。

        不需要读取时（证据是内联的、这类审批不要求证据，或本来就不可用）直接返回默认证据。读取超时、
        分页或完整性核对失败时，返回状态为UNAVAILABLE、带错误码的证据而不抛出：界面据此禁用批准，
        拒绝仍然可用。

        Args:
            view: 当前Thread视图。
            binding: 打开窗口时看到的审批身份。

        Returns:
            与`binding`绑定的证据。

        Raises:
            ProductUIError: `approval_stale`——当前没有待决审批，或它的身份已不是`binding`。
            AgentSDKError: 读取期间连接已经中断。
        """
        # 1. 复核身份；默认证据不需要读取时直接返回。
        review = approval_review(view, None)
        if review.pending.binding != binding:
            raise ProductUIError("approval_stale", "审批身份已经变化")
        current = review.evidence
        reference = review.pending.diff_artifact
        if current.status is not ApprovalEvidenceStatus.REQUIRED or reference is None:
            return current
        # 2. 在总时限内读取并核对差异存档；失败转成UNAVAILABLE证据，连接已断时才抛出。
        try:
            async with asyncio.timeout(ARTIFACT_READ_TIMEOUT_SECONDS):
                text, records = await _read_artifact(self._session, binding.thread_id, reference)
        except TimeoutError:
            return ApprovalEvidence(
                binding,
                ApprovalEvidenceStatus.UNAVAILABLE,
                artifact_id=reference.artifact_id,
                error_code="artifact_read_timeout",
            )
        except _EvidenceFailure as error:
            return ApprovalEvidence(
                binding,
                ApprovalEvidenceStatus.UNAVAILABLE,
                artifact_id=reference.artifact_id,
                error_code=error.code,
            )
        except AgentSDKError:
            if self._session.connection.phase is ConnectionPhase.BROKEN:
                raise
            return ApprovalEvidence(
                binding,
                ApprovalEvidenceStatus.UNAVAILABLE,
                artifact_id=reference.artifact_id,
                error_code="diff_unavailable",
            )
        return ApprovalEvidence(
            binding,
            ApprovalEvidenceStatus.READY,
            artifact_id=reference.artifact_id,
            text=text,
            sha256=reference.sha256,
            records=records,
        )

    async def respond_approval(
        self,
        view: ProductViewState | None,
        evidence: ApprovalEvidence | None,
        intent: RespondApprovalIntent,
    ) -> ProductViewState:
        """复核身份与证据后提交审批决定（见`_respond_approval`）。

        Args:
            view: 当前Thread视图。
            evidence: 已读取的审批证据；None表示没有读取。
            intent: 审批决定。

        Returns:
            提交之后恢复出的Thread视图。

        Raises:
            ProductUIError: 同`_respond_approval`。
            AgentSDKError: 同`_respond_approval`。
        """
        return await _respond_approval(self._session, view, evidence, intent)

    async def respond_question(
        self,
        view: ProductViewState | None,
        intent: RespondQuestionIntent,
    ) -> ProductViewState:
        """复核身份后提交对提问的回答（见`_respond_question`）。

        Args:
            view: 当前Thread视图。
            intent: 回答。

        Returns:
            提交之后恢复出的Thread视图。

        Raises:
            ProductUIError: 同`_respond_question`。
            AgentSDKError: 同`_respond_question`。
        """
        return await _respond_question(self._session, view, intent)

    async def cancel_turn(
        self,
        view: ProductViewState | None,
        intent: CancelTurnIntent,
    ) -> ProductViewState:
        """复核身份后取消Turn（见`_cancel_turn`）。

        Args:
            view: 当前Thread视图。
            intent: 要取消的Turn。

        Returns:
            提交之后恢复出的Thread视图。

        Raises:
            ProductUIError: 同`_cancel_turn`。
            AgentSDKError: 同`_cancel_turn`。
        """
        return await _cancel_turn(self._session, view, intent)

    async def steer_turn(
        self,
        view: ProductViewState | None,
        intent: SteerTurnIntent,
    ) -> ProductViewState:
        """复核身份后向Turn追加补充说明（见`_steer_turn`）。

        Args:
            view: 当前Thread视图。
            intent: 补充说明。

        Returns:
            提交之后恢复出的Thread视图。

        Raises:
            ProductUIError: 同`_steer_turn`。
            AgentSDKError: 同`_steer_turn`。
        """
        return await _steer_turn(self._session, view, intent)
