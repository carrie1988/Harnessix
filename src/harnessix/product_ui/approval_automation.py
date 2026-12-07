"""审批自动化：本会话规则只保存在内存，重启即失效；沙箱外命令另有工作区规则（ADR 0128）。

修改类审批可整体自动接受；其他审批只允许与用户批准过的调用完全相同的调用。沙箱外命令先看内置
只读命令和用户保存的“以后不再询问”前缀（见approval_rules），这些规则跨会话保留。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final, Literal
from uuid import UUID

from harnessix.product_actions.command_rules import rule_label
from harnessix.product_runtime.wrap_up import WRAP_UP_TEXTS
from harnessix.product_ui.approval_rules import CommandRules, host_command
from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.interaction_service import InteractionService
from harnessix.product_ui.interactions import (
    PendingApproval,
    RespondApprovalIntent,
    approval_arguments_json,
    approval_review,
    pending_approval,
)
from harnessix.product_ui.projection import ProductViewState
from harnessix.protocol.contracts import (
    PublicTextContent,
    PublicToolCallContent,
    PublicToolResultContent,
)

# 修改文件类的审批：可以整体“自动接受修改”，不按具体调用逐条记忆。
EDIT_APPROVAL_TYPES: Final = frozenset({"patch_batch"})
# 自动作出的决定写入审批记录的原因。
AUTO_APPROVAL_REASON: Final = "用户已选择在本会话自动批准此类操作"
# 本轮已要求收尾后，界面自动拒绝仍在等待的审批时写入审批记录的原因（ADR 0148第3版）。
WRAP_UP_REJECTION_REASON: Final = "你已要求收尾，这次操作不再执行"
# MCP Server明确报告错误时工具结果的公开错误码（与`trusted_actions.public_outcomes`一致）。
MCP_ERROR_RESULT_CODE: Final = "mcp_tool_error"


@dataclass(slots=True)
class ApprovalAutomation:
    """记录本会话的自动批准规则，以及已经尝试过的审批，避免对同一审批重复尝试。

    由`cli._open_interface`创建并交给Controller；只在Controller的Actor任务里读写，不加锁。
    除`command_rules`背后的规则文件外，状态只在内存中，重启后恢复为空。

    Attributes:
        auto_accept_edits: 是否自动接受修改文件类的审批。
        command_rules: 工作区的命令免询问规则；为`None`时沙箱外命令一律不按规则放行。
        _allowed_exact: 本会话允许的完全相同调用：（工具名，参数JSON文本）。
        _attempted: 已经自动尝试过的审批ID；同一审批只自动尝试一次。
        _handled_errors: 已经处理过的MCP报错结果所属的调用ID；每条只撤一次放行规则。
    """

    auto_accept_edits: bool = False
    command_rules: CommandRules | None = None
    _allowed_exact: set[tuple[str, str]] = field(default_factory=set)
    _attempted: set[UUID] = field(default_factory=set)
    _handled_errors: set[UUID] = field(default_factory=set)

    def forget_failed_calls(self, view: ProductViewState | None) -> None:
        """MCP Server报错后，撤掉对这次调用的“本会话允许”：完全相同的重试要再经用户批准。

        个别Server可能做了一部分才报错，模型原样重试时不能在用户不知情的情况下再执行一次
        （ADR 0127第3版）。每条报错结果只处理一次：用户之后再次选择“本会话允许”，规则照常生效。

        Args:
            view: 当前Thread视图；None表示没有选中会话。
        """
        if view is None:
            return
        contents = [entry.item.content for entry in view.items]
        calls = {item.call_id: item for item in contents if isinstance(item, PublicToolCallContent)}
        for item in contents:
            if (
                not isinstance(item, PublicToolResultContent)
                or item.error is None
                or item.error.code != MCP_ERROR_RESULT_CODE
                or item.call_id in self._handled_errors
            ):
                continue
            self._handled_errors.add(item.call_id)
            call = calls.get(item.call_id)
            if call is not None:
                self._allowed_exact.discard((call.tool, approval_arguments_json(call.arguments)))

    def rule_offer(self, pending: PendingApproval) -> str | None:
        """给出批准时可以保存的“以后不再询问”规则文案；没有可保存的规则时返回None。

        Args:
            pending: 当前待决审批。

        Returns:
            规则文案，例如“python -m unittest *”；不是沙箱外命令、没有规则文件或命令不能保存
            前缀（复合命令、危险命令）时为None。
        """

        prefix = self._offer(pending)
        return None if prefix is None else rule_label(prefix)

    def remember(self, pending: PendingApproval) -> None:
        """记住用户“批准并以后不再询问”的选择。

        修改类整体自动接受；命令能保存前缀规则时长期保存（写入规则文件），否则只记住本会话的
        相同调用。

        Args:
            pending: 用户刚批准的审批。

        Raises:
            OSError: 保存前缀规则时写文件失败。
        """

        prefix = self._offer(pending)
        if pending.approval_type in EDIT_APPROVAL_TYPES:
            self.auto_accept_edits = True
        elif prefix is not None and self.command_rules is not None:
            self.command_rules.remember(prefix)
        else:
            self._allowed_exact.add((pending.tool, pending.arguments_json))

    def reason(self, pending: PendingApproval) -> str | None:
        """规则允许自动批准时返回写入审批记录的原因；否则返回None，留给用户。

        判定顺序：修改类只看“自动接受修改”开关；其余先看本会话的完全相同调用；再看沙箱外命令
        的工作区规则（内置只读命令、用户保存的前缀）。

        Args:
            pending: 当前待决审批。

        Returns:
            写入审批记录的原因；不允许自动批准时为None。
        """

        if pending.approval_type in EDIT_APPROVAL_TYPES:
            return AUTO_APPROVAL_REASON if self.auto_accept_edits else None
        if (pending.tool, pending.arguments_json) in self._allowed_exact:
            return AUTO_APPROVAL_REASON
        cmd = host_command(pending)
        if cmd is None or self.command_rules is None:
            return None
        return self.command_rules.reason(cmd)

    def allows(self, pending: PendingApproval) -> bool:
        """判断规则是否允许自动批准这条审批。

        Args:
            pending: 当前待决审批。

        Returns:
            `reason`给出原因时为True。
        """
        return self.reason(pending) is not None

    def _offer(self, pending: PendingApproval) -> tuple[str, ...] | None:
        """取出可保存的命令前缀。

        Args:
            pending: 当前待决审批。

        Returns:
            这条审批是沙箱外命令且有可保存的前缀时返回该前缀（至多3个词）；否则返回`None`。
        """
        cmd = host_command(pending)
        if cmd is None or self.command_rules is None:
            return None
        return self.command_rules.offer(cmd)

    def claim_attempt(self, pending: PendingApproval) -> bool:
        """领取对一条审批的自动尝试；同一审批只自动尝试一次，失败后交还给用户人工处理。

        Args:
            pending: 当前待决审批。

        Returns:
            第一次领取时为True（并记下）；已经尝试过时为False。
        """

        if pending.binding.approval_id in self._attempted:
            return False
        self._attempted.add(pending.binding.approval_id)
        return True


async def auto_approve_pending(
    service: InteractionService,
    view: ProductViewState | None,
    automation: ApprovalAutomation,
) -> ProductViewState | None:
    """规则命中且证据完整时批准当前审批并返回新视图；否则返回None，留给人工处理。

    流程：
    0. 先撤掉MCP报错调用的“本会话允许”（`forget_failed_calls`），报错后的原样重试交给用户；
    1. 推导当前待决审批；交互状态暂时无法唯一确定时返回None，下一轮轮询再判断；
    2. 本轮已要求收尾时，原因换成`WRAP_UP_REJECTION_REASON`，决定是拒绝；否则按规则取原因；
    3. 没有待决审批、没有原因或这条审批已经自动尝试过时返回None；
    4. 读取证据；不是收尾且证据不允许批准时返回None（领取已记下，不再自动尝试）；
    5. 提交批准或拒绝并返回新视图。

    Args:
        service: 交互服务，读取证据并提交决定。
        view: 当前Thread视图。
        automation: 本会话的自动审批规则。

    Returns:
        提交之后的Thread视图；没有自动处理时为None。

    Raises:
        ProductUIError: 读取证据或提交决定的失败（Controller把它显示为通知，审批交还给用户）。
        AgentSDKError: 连接中断。
    """

    # 0. 报错调用的放行规则在判断本次审批之前撤掉。
    automation.forget_failed_calls(view)
    # 1. 推导待决审批。
    try:
        pending = pending_approval(view)
    except ProductUIError:
        # 事件分页间的瞬时状态，下一轮轮询再判断，不打扰用户。
        return None
    # 收尾之后还在等审批的操作直接拒绝（Beta Issue #4）：Ctrl+F时调用已经提出、审批窗口还没弹出。
    # 2～3. 收尾优先于规则；同一审批只自动尝试一次。
    wrap_up = wrap_up_requested(view)
    reason = None if pending is None else automation.reason(pending)
    reason = WRAP_UP_REJECTION_REASON if wrap_up and pending is not None else reason
    if pending is None or reason is None or not automation.claim_attempt(pending):
        return None
    # 4. 批准前证据必须完整；拒绝不需要。
    evidence = await service.load_approval_evidence(view, pending.binding)
    if not wrap_up and not approval_review(view, evidence).approve_allowed:
        return None
    outcome: Literal["approved", "rejected"] = "rejected" if wrap_up else "approved"
    return await service.respond_approval(
        view, evidence, RespondApprovalIntent(pending.binding, outcome=outcome, reason=reason)
    )


def wrap_up_requested(view: ProductViewState | None) -> bool:
    """判断当前这一轮是否已记入收尾说明（与宿主的判定同一份文本）。

    Args:
        view: 当前Thread视图；None表示没有选中会话。

    Returns:
        当前Turn里有正文属于`WRAP_UP_TEXTS`的用户消息时为True；没有视图或没有Turn时为False。
    """

    if view is None or view.current_turn is None:
        return False
    turn = view.current_turn
    return any(
        entry.turn_id == turn.turn_id
        and isinstance(entry.item.content, PublicTextContent)
        and entry.item.content.kind == "user_message"
        and entry.item.content.text in WRAP_UP_TEXTS
        for entry in view.items
    )
