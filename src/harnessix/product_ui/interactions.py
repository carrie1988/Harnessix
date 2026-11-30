"""领域交互的数据与纯函数：从产品视图推导出待决审批、待答问题与Turn控制能力。

这里的类型把一次交互绑定到完整身份（Thread、Turn、Call、审批或问题）：界面打开窗口时拿到的
身份与提交时的身份必须逐字段相等，否则操作作废。全部是没有I/O的纯函数；发送命令在
`interaction_service`。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal
from uuid import UUID

from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.projection import ProductViewState
from harnessix.protocol.contracts import (
    PublicApprovalRequestContent,
    PublicArtifactRef,
    PublicQuestionAnswerContent,
    PublicQuestionRequestContent,
    PublicToolCallContent,
)

# Turn尚未结束的状态；界面在这些状态下不接受新任务，并以较短的间隔轮询。
ACTIVE_TURN_STATES: Final = frozenset(
    {
        "accepted",
        "preparing_context",
        "calling_model",
        "executing_tools",
        "waiting_approval",
        "waiting_action",
        "waiting_input",
        "finalizing",
        "cancelling",
    }
)
# 可以取消的状态：尚未结束，且不是已经在取消中。
_CANCELLABLE_TURN_STATES: Final = ACTIVE_TURN_STATES - {"cancelling"}
# 可以补充说明的状态，与内核接受Steering的状态相同：进入收尾或取消之后不再接受。
_STEERABLE_TURN_STATES: Final = frozenset(
    {
        "accepted",
        "preparing_context",
        "calling_model",
        "executing_tools",
        "waiting_approval",
        "waiting_action",
        "waiting_input",
    }
)


@dataclass(frozen=True, slots=True)
class TurnBinding:
    """把Turn控制动作（取消、补充说明）绑定到唯一的Thread与Turn。

    由`active_turn_control`从当前视图创建；界面打开操作时保存它，提交时
    `interaction_service`用当前视图重新推导并逐字段比较，不相等即以`turn_control_stale`作废。

    Attributes:
        thread_id: Turn所属的Thread。
        turn_id: 被控制的Turn。
    """

    thread_id: UUID
    turn_id: UUID


@dataclass(frozen=True, slots=True)
class ApprovalBinding(TurnBinding):
    """审批提交所需的完整安全身份：继承的Thread、Turn，加上工具调用、审批与请求指纹。

    由`pending_approval`创建；提交审批前五项都必须与当前待决审批相等，否则以`approval_stale`
    拒绝。指纹原样提交给服务端，客户端不重新计算。

    Attributes:
        call_id: 请求审批的工具调用。
        approval_id: 审批请求的ID。
        fingerprint: 审批请求的指纹（`request_fingerprint`，64 位小写十六进制），服务端据此
            确认决定针对的是同一请求内容。
    """

    call_id: UUID
    approval_id: UUID
    fingerprint: str


@dataclass(frozen=True, slots=True)
class QuestionBinding(TurnBinding):
    """问题回答所需的完整交互身份：继承的Thread、Turn，加上提问的工具调用与问题ID。

    由`pending_question`创建；提交回答前必须与当前待答问题相等，否则以`question_stale`拒绝。

    Attributes:
        call_id: 发出提问的工具调用。
        question_id: 问题的ID。
    """

    call_id: UUID
    question_id: UUID


@dataclass(frozen=True, slots=True)
class PendingApproval:
    """由当前公开Item唯一推导出的待决审批，供审批窗口、对话记录与自动审批使用。

    由`pending_approval`创建，只在内存中，不写入客户端状态。

    Attributes:
        binding: 审批的完整身份。
        approval_type: 审批类别：`patch`为单文件修改，`patch_batch`为一组修改，`process`为
            进程（命令）执行，`tool`为其他工具调用。
        policy_version: 做出“需要审批”判断的策略版本，审批窗口底部弱化显示。
        tool: 工具名，例如`apply_patch_batch`。
        tool_version: 工具版本。
        effect_class: 工具调用声明的效果类别：只读、幂等写、非幂等写或破坏性操作。
        arguments_json: 工具调用参数的JSON文本（键排序、缩进2格、保留非ASCII字符）；单文件
            修改时它本身就是审批证据。
        diff_artifact: 服务端为这次审批存档的差异Artifact引用；没有存档时为None。
    """

    binding: ApprovalBinding
    approval_type: Literal["tool", "patch", "patch_batch", "process"]
    policy_version: str
    tool: str
    tool_version: str
    effect_class: Literal["read_only", "idempotent_write", "non_idempotent_write", "destructive"]
    arguments_json: str
    diff_artifact: PublicArtifactRef | None


@dataclass(frozen=True, slots=True)
class PendingQuestion:
    """由当前公开Item唯一推导出的待回答问题，供回答窗口使用。

    由`pending_question`创建，只在内存中。

    Attributes:
        binding: 问题的完整身份。
        question: 问题正文，原样来自公开Item。
        options: 问题给出的候选答案，保持原顺序；可以为空元组。回答窗口里输入的数字只在窗口内
            换成对应选项的正文。
    """

    binding: QuestionBinding
    question: str
    options: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ActiveTurnControl:
    """当前Turn可执行的取消与补充说明（Steer）能力。

    由`active_turn_control`按状态白名单创建；Turn已经结束时也会返回这个对象（两项能力都为假），
    所以判断Turn是否仍在运行要用`ACTIVE_TURN_STATES`，不能看它是否为None。

    Attributes:
        binding: 当前Turn的身份。
        status: 当前Turn的状态值，例如`calling_model`、`completed`。
        can_cancel: 状态属于`_CANCELLABLE_TURN_STATES`时为真。
        can_steer: 状态属于`_STEERABLE_TURN_STATES`时为真。
    """

    binding: TurnBinding
    status: str
    can_cancel: bool
    can_steer: bool


@dataclass(frozen=True, slots=True)
class UsageCostView:
    """当前Turn的公开Token用量与明确未知的费用语义。

    由`usage_cost_view`从当前Turn的投影创建；Token为0表示公开累计用量为0，不表示费用为0。

    Attributes:
        input_tokens: 本轮累计的输入用量，单位是Provider报告的Token数；还没有用量时为0。
        output_tokens: 本轮累计的输出用量（含思考），单位是Provider报告的Token数。
        total_tokens: 本轮累计的总用量，单位是Provider报告的Token数。
        max_tokens: 本轮预算的累计Token上限（`PublicBudget.max_tokens`）；没有预算时为None。
        interrupted_model_call: 本轮有模型请求中途结束（用量未报告，但可能已计费）时为真；
            界面据此把费用写成“已知费用≤… · 另有中断的请求可能已计费”。
        cost_status: 固定为`unknown`：协议不提供价格与金额。
        cost_reason: 固定为`price_not_exposed`，说明费用未知的原因。
    """

    input_tokens: int
    output_tokens: int
    total_tokens: int
    max_tokens: int | None
    interrupted_model_call: bool = False
    cost_status: Literal["unknown"] = "unknown"
    cost_reason: Literal["price_not_exposed"] = "price_not_exposed"


# 审批证据的状态。NOT_REQUIRED：这类审批不需要差异证据；INLINE：单文件修改，调用参数本身就是
# 证据；REQUIRED：有差异存档但还没有读取；READY：已经读取并核对；UNAVAILABLE：读取或核对失败，
# 或整组修改没有差异存档。只有NOT_REQUIRED、INLINE与READY允许批准。
class ApprovalEvidenceStatus(StrEnum):
    # 这类审批（非修改类）不需要差异证据，可以直接批准。
    NOT_REQUIRED = "not_required"
    # 单文件修改：调用参数本身就是证据，可以直接批准。
    INLINE = "inline"
    # 有差异存档但还没有读取；此时不允许批准，`load_approval_evidence`读取后变为READY或UNAVAILABLE。
    REQUIRED = "required"
    # 差异存档已完整读出，记录数、UTF-8字节数与SHA-256都与引用一致；允许批准。
    READY = "ready"
    # 读取或核对失败，或整组修改没有差异存档；永远不允许批准，拒绝与重新读取仍可用。
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class ApprovalEvidence:
    """只在内存保存并与审批完整身份绑定的证据，决定审批窗口显示什么、能否批准。

    由`default_approval_evidence`（不做I/O）或`InteractionService.load_approval_evidence`
    （读取差异存档）创建，保存在`ProductControllerState.approval_evidence`；审批完整身份变化时
    被`retained_approval_evidence`丢弃。不写入日志、通知或状态文件。

    Attributes:
        binding: 证据所属审批的完整身份。
        status: 证据状态，见`ApprovalEvidenceStatus`。
        artifact_id: 差异存档的ID；没有存档（INLINE、NOT_REQUIRED、整组修改无存档）时为None。
        text: READY时为差异存档的完整正文（逐行JSON），INLINE时为调用参数的JSON文本，
            其余状态为空字符串。
        sha256: READY时为已核对的正文SHA-256（小写十六进制）；其余状态为None。
        records: READY时为正文的记录（行）数；其余状态为0。
        error_code: UNAVAILABLE时的稳定原因码，例如`diff_unavailable`、`artifact_read_timeout`、
            `artifact_integrity_failed`；其余状态为None。
    """

    binding: ApprovalBinding
    status: ApprovalEvidenceStatus
    artifact_id: UUID | None = None
    text: str = ""
    sha256: str | None = None
    records: int = 0
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class ApprovalReview:
    """审批窗口要显示的内容及其批准准入结论，由`approval_review`创建。

    Attributes:
        pending: 当前待决审批。
        evidence: 采用的证据：身份一致的已有证据，否则是按审批类型得出的默认证据。
        approve_allowed: 证据状态为NOT_REQUIRED、INLINE或READY时为真；为假时窗口禁用“批准”，
            `interaction_service`也以`approval_evidence_required`拒绝批准。
    """

    pending: PendingApproval
    evidence: ApprovalEvidence
    approve_allowed: bool


@dataclass(frozen=True, slots=True)
class InteractionSnapshot:
    """单个产品快照中可见的全部领域交互，由`interaction_snapshot`创建，界面据此启用快捷键与弹窗。

    Attributes:
        approval: 当前待决审批；Turn不在等待审批时为None。
        question: 当前待答问题；Turn不在等待回答时为None。
        turn_control: 当前Turn的取消与补充说明能力；没有当前Turn时为None。
        usage_cost: 当前Turn的用量与费用语义；没有当前Turn时为None。
        approval_evidence: 与当前待决审批身份一致的已读证据；没有或身份不一致时为None。
    """

    approval: PendingApproval | None
    question: PendingQuestion | None
    turn_control: ActiveTurnControl | None
    usage_cost: UsageCostView | None
    approval_evidence: ApprovalEvidence | None


class InteractionIntent:
    """领域交互Intent的共同基类，只作标记：Controller用`isinstance`把它们交给`InteractionService`。

    子类都是冻结数据类，携带打开交互时看到的完整身份；Controller提交前会用当前视图重新复核。
    """


@dataclass(frozen=True, slots=True)
class LoadApprovalEvidenceIntent(InteractionIntent):
    """为当前审批读取只读证据；读取不消费Command ID。

    Attributes:
        binding: 打开审批窗口时看到的审批身份；与当前待决审批不一致时以`approval_stale`失败。
    """

    binding: ApprovalBinding


@dataclass(frozen=True, slots=True)
class RespondApprovalIntent(InteractionIntent):
    """提交一次批准或拒绝决定。

    由审批窗口（经`InteractionPresenter`）或自动审批（`approval_automation`）创建；字段说明写在
    各字段上方的注释里。
    """

    # 打开审批窗口时看到的审批身份。
    binding: ApprovalBinding
    # 决定：批准或拒绝；其他值以`approval_decision_invalid`拒绝。
    outcome: Literal["approved", "rejected"]
    # 决定的原因，随决定写入审批记录；None表示不写原因；超过2000个字符时以
    # `approval_decision_invalid`拒绝。
    reason: str | None = None
    # 批准时同时记住本会话的自动批准规则，见approval_automation。
    remember_for_session: bool = False


@dataclass(frozen=True, slots=True)
class RespondQuestionIntent(InteractionIntent):
    """回答当前Turn正在等待的问题。

    Attributes:
        binding: 打开回答窗口时看到的问题身份。
        answer: 回答正文；去掉首尾空白后不能为空、原文不超过4000个字符，提交时去掉首尾空白。
    """

    binding: QuestionBinding
    answer: str


@dataclass(frozen=True, slots=True)
class CancelTurnIntent(InteractionIntent):
    """显式取消绑定的活动Turn（`Ctrl+X`）；退出界面不会产生这个Intent。

    Attributes:
        binding: 要取消的Turn；与当前Turn不一致或已不可取消时以`turn_control_stale`失败。
    """

    binding: TurnBinding


@dataclass(frozen=True, slots=True)
class SteerTurnIntent(InteractionIntent):
    """向绑定的活动Turn追加用户要求（补充说明，`Ctrl+S`；一键收尾也经这条通道）。

    Attributes:
        binding: 要补充说明的Turn；与当前Turn不一致或已不接受补充说明时以`turn_control_stale`失败。
        text: 补充说明正文；去掉首尾空白后不能为空，不超过`MAX_PROTOCOL_TEXT_CHARS`个字符。
    """

    binding: TurnBinding
    text: str


def _current_items(view: ProductViewState) -> tuple[object, ...]:
    """取出当前Turn里全部Item的正文，按出现顺序。

    Args:
        view: 当前Thread视图。

    Returns:
        属于当前Turn的各Item的`content`；没有当前Turn时为空元组。
    """
    turn = view.current_turn
    if turn is None:
        return ()
    return tuple(entry.item.content for entry in view.items if entry.turn_id == turn.turn_id)


def pending_approval(view: ProductViewState | None) -> PendingApproval | None:
    """推导当前Turn唯一的待决审批；Turn不在等待审批时返回`None`。

    流程：
    1. 没有视图、没有当前Turn或Turn状态不是`waiting_approval`时返回None；
    2. 在当前Turn的Item里找出还没有决定的审批请求，必须恰好一条；
    3. 找出与它同一`call_id`的工具调用，必须恰好一个；
    4. 用两者组成完整身份与展示字段。

    Args:
        view: 当前Thread视图；None表示没有选中会话。

    Returns:
        唯一的待决审批；Turn不在等待审批时为None。

    Raises:
        ProductUIError: `interaction_state_invalid`——Turn在等待审批，但未决的审批请求不是恰好
            一条，或它对应不到唯一的工具调用。宁可报错，也不猜测该批准哪一条。
    """

    # 1. 只有等待审批的Turn才有待决审批。
    if view is None or view.current_turn is None or view.current_turn.status != "waiting_approval":
        return None
    contents = _current_items(view)
    # 2. 未决的审批请求必须唯一。
    approvals = tuple(
        value
        for value in contents
        if isinstance(value, PublicApprovalRequestContent) and value.decision is None
    )
    if len(approvals) != 1:
        raise ProductUIError("interaction_state_invalid", "当前Turn的待审批事实不唯一")
    approval = approvals[0]
    # 3. 对应的工具调用必须唯一。
    calls = tuple(
        value
        for value in contents
        if isinstance(value, PublicToolCallContent) and value.call_id == approval.call_id
    )
    if len(calls) != 1:
        raise ProductUIError("interaction_state_invalid", "审批与公开Tool Call无法唯一关联")
    call = calls[0]
    # 4. 组成完整身份与展示字段。
    return PendingApproval(
        binding=ApprovalBinding(
            view.thread.thread_id,
            view.current_turn.turn_id,
            call.call_id,
            approval.approval_id,
            approval.request_fingerprint,
        ),
        approval_type=approval.approval_type,
        policy_version=approval.policy_version,
        tool=call.tool,
        tool_version=call.tool_version,
        effect_class=call.effect_class,
        arguments_json=json.dumps(
            call.arguments,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        ),
        diff_artifact=approval.diff_artifact,
    )


def pending_question(view: ProductViewState | None) -> PendingQuestion | None:
    """推导当前Turn唯一的未回答问题；Turn不在等待回答时返回`None`。

    流程：
    1. 没有视图、没有当前Turn或Turn状态不是`waiting_input`时返回None；
    2. 收集当前Turn里已有回答的（问题ID，调用ID）；
    3. 其余问题请求必须恰好一条。

    Args:
        view: 当前Thread视图；None表示没有选中会话。

    Returns:
        唯一的待答问题；Turn不在等待回答时为None。

    Raises:
        ProductUIError: `interaction_state_invalid`——Turn在等待回答，但未回答的问题不是恰好一条。
    """

    if view is None or view.current_turn is None or view.current_turn.status != "waiting_input":
        return None
    contents = _current_items(view)
    answered = {
        (value.question_id, value.call_id)
        for value in contents
        if isinstance(value, PublicQuestionAnswerContent)
    }
    questions = tuple(
        value
        for value in contents
        if isinstance(value, PublicQuestionRequestContent)
        and (value.question_id, value.call_id) not in answered
    )
    if len(questions) != 1:
        raise ProductUIError("interaction_state_invalid", "当前Turn的待回答问题不唯一")
    question = questions[0]
    return PendingQuestion(
        binding=QuestionBinding(
            view.thread.thread_id,
            view.current_turn.turn_id,
            question.call_id,
            question.question_id,
        ),
        question=question.question,
        options=question.options,
    )


def active_turn_control(view: ProductViewState | None) -> ActiveTurnControl | None:
    """按Runtime显式状态白名单投影Turn控制能力。

    Args:
        view: 当前Thread视图；None表示没有选中会话。

    Returns:
        当前Turn的控制能力；没有视图或没有当前Turn时为None。Turn已结束时仍返回对象，两项能力都为假。
    """

    if view is None or view.current_turn is None:
        return None
    turn = view.current_turn
    return ActiveTurnControl(
        binding=TurnBinding(view.thread.thread_id, turn.turn_id),
        status=turn.status,
        can_cancel=turn.status in _CANCELLABLE_TURN_STATES,
        can_steer=turn.status in _STEERABLE_TURN_STATES,
    )


def usage_cost_view(view: ProductViewState | None) -> UsageCostView | None:
    """投影公开Token用量，费用保持不可推断的未知状态。

    Args:
        view: 当前Thread视图；None表示没有选中会话。

    Returns:
        当前Turn的用量视图，Turn还没有用量时三项Token都为0；没有视图或没有当前Turn时为None。
    """

    if view is None or view.current_turn is None:
        return None
    usage = view.current_turn.usage
    return UsageCostView(
        input_tokens=0 if usage is None else usage.input_tokens,
        output_tokens=0 if usage is None else usage.output_tokens,
        total_tokens=0 if usage is None else usage.total_tokens,
        max_tokens=None
        if view.current_turn.budget is None
        else view.current_turn.budget.max_tokens,
        interrupted_model_call=view.current_turn.interrupted_model_call,
    )


def default_approval_evidence(pending: PendingApproval) -> ApprovalEvidence:
    """按审批类型生成尚未执行I/O的默认证据状态。

    Args:
        pending: 当前待决审批。

    Returns:
        有差异存档时为REQUIRED（等待读取）；单文件修改（`patch`）为INLINE，正文是调用参数；
        整组修改（`patch_batch`）没有存档时为UNAVAILABLE（`diff_unavailable`），不允许盲批；
        其余审批为NOT_REQUIRED。
    """

    reference = pending.diff_artifact
    if reference is not None:
        return ApprovalEvidence(
            pending.binding,
            ApprovalEvidenceStatus.REQUIRED,
            artifact_id=reference.artifact_id,
        )
    if pending.approval_type == "patch":
        return ApprovalEvidence(
            pending.binding,
            ApprovalEvidenceStatus.INLINE,
            text=pending.arguments_json,
        )
    if pending.approval_type == "patch_batch":
        return ApprovalEvidence(
            pending.binding,
            ApprovalEvidenceStatus.UNAVAILABLE,
            error_code="diff_unavailable",
        )
    return ApprovalEvidence(pending.binding, ApprovalEvidenceStatus.NOT_REQUIRED)


def retained_approval_evidence(
    view: ProductViewState | None,
    evidence: ApprovalEvidence | None,
) -> ApprovalEvidence | None:
    """只保留与当前完整审批身份逐字段相等的内存证据。

    Args:
        view: 新的Thread视图。
        evidence: 已有的证据；None表示没有。

    Returns:
        `evidence`的身份与新视图中待决审批的完整身份相等时原样返回；没有证据、没有待决审批、
        身份不同或待决审批无法唯一确定（`interaction_state_invalid`被吞掉）时返回None。
    """

    if evidence is None:
        return None
    try:
        pending = pending_approval(view)
    except ProductUIError:
        return None
    return evidence if pending is not None and pending.binding == evidence.binding else None


def interaction_snapshot(
    view: ProductViewState | None,
    evidence: ApprovalEvidence | None = None,
) -> InteractionSnapshot:
    """从公开产品视图纯函数生成领域交互快照。

    Args:
        view: 当前Thread视图；None表示没有选中会话。
        evidence: Controller快照里已读取的审批证据；None表示没有。

    Returns:
        当前可见的全部领域交互。

    Raises:
        ProductUIError: `interaction_state_invalid`——待决审批或待答问题无法唯一确定。
    """

    approval = pending_approval(view)
    retained = retained_approval_evidence(view, evidence)
    return InteractionSnapshot(
        approval=approval,
        question=pending_question(view),
        turn_control=active_turn_control(view),
        usage_cost=usage_cost_view(view),
        approval_evidence=retained,
    )


def approval_review(
    view: ProductViewState | None,
    evidence: ApprovalEvidence | None,
) -> ApprovalReview:
    """生成审批窗口要显示的内容，并给出是否允许批准。

    证据只在与当前审批身份逐字段相同时采用，否则换成按审批类型得出的默认证据。

    Args:
        view: 当前Thread视图。
        evidence: Controller快照里已读取的审批证据；None表示没有。

    Returns:
        待决审批、采用的证据与是否允许批准。

    Raises:
        ProductUIError: `approval_stale`——当前没有待决审批；`interaction_state_invalid`——
            待决审批无法唯一确定。
    """

    pending = pending_approval(view)
    if pending is None:
        raise ProductUIError("approval_stale", "当前没有可处理的审批")
    selected = retained_approval_evidence(view, evidence) or default_approval_evidence(pending)
    return ApprovalReview(
        pending=pending,
        evidence=selected,
        approve_allowed=selected.status
        in {
            ApprovalEvidenceStatus.NOT_REQUIRED,
            ApprovalEvidenceStatus.INLINE,
            ApprovalEvidenceStatus.READY,
        },
    )
