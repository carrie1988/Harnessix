"""审批的答复：核对审批身份与请求指纹后，把唯一的决定写入Session。

`ApprovalReplies`承担`AgentRuntime.reply_approval`公共入口；宿主应答器（`AutomaticApprovals`）的系统
决定也经同一入口落账，人工与系统的决定因此遵守同一套核对。答复只记录决定，不继续执行被审批的调用。

安全边界：审批ID与请求指纹共同绑定当次请求，任一不符都不能记录决定；同一审批只有一个决定，重复
提交相同的决定是幂等的，提交不同的决定被拒绝。

本模块不负责：查找与核对审批的纯函数（`interaction_replies`）、Trusted Action审批的跨账本记录
（`trusted_action_runtime`）、决定之后的续跑（`turn_running.TurnResumer`、`automatic_approvals`）。
"""

from __future__ import annotations

from uuid import UUID

from harnessix.agent.interaction_replies import (
    find_approval,
    require_open_approval,
)
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.public_boundary import PublicBoundary
from harnessix.agent.runtime_state import RuntimeState
from harnessix.agent.trusted_action_runtime import (
    record_trusted_action_decision,
)
from harnessix.domain.errors import KernelError
from harnessix.domain.models import (
    ApprovalDecision,
    ApprovalRecord,
    utc_now,
)
from harnessix.thread.approvals import (
    approval_was_decided,
)
from harnessix.thread.models import (
    EventDraft,
    ItemFinished,
    ItemStatus,
    Turn,
)
from harnessix.thread.reducer import get_turn


class ApprovalReplies:
    """持久化审批请求的唯一决定。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类没有状态。
    并发：核对与提交在Thread锁内完成；答复不登记为正在执行的Turn，Runtime关闭时由
    `RuntimeLifetime`等待仍持锁的答复提交完。调用方不得已持有该Thread的锁（锁不可重入）。
    """

    def __init__(
        self, services: KernelServices, state: RuntimeState, boundary: PublicBoundary
    ) -> None:
        """记下共用依赖、调度状态与入站保护。

        Args:
            services: Runtime的共用依赖；本类用到其中的Session、工具目录、Trusted Action协调器、
                故障注入点与遥测。
            state: Runtime的调度状态；本类用它核对Runtime已经打开并取得Thread锁。
            boundary: 公共边界的保护检查；写入之前检查请求指纹与决定。
        """
        self._services = services
        self._state = state
        self._boundary = boundary

    async def reply_approval(
        self,
        thread_id: UUID,
        turn_id: UUID,
        approval_id: UUID,
        *,
        fingerprint: str,
        decision: ApprovalDecision,
    ) -> Turn:
        """答复一个审批请求：核对身份与请求指纹后持久化唯一决定。

        流程：
        1. 把`decision`经JSON往返重新校验，得到与调用方对象无关的独立副本；对指纹与决定做入站
           保护检查。
        2. 读取Turn以取得Trace Context，在`approval`遥测区间内执行`_reply_approval`，以决定的
           结论（批准或拒绝）结束遥测。

        本方法只记录决定，不继续执行被审批的调用；之后由调用方以`resume_turn`续跑（宿主应答器
        的决定由`AutomaticApprovals.settle`续跑）。

        Args:
            thread_id: 见`AgentRuntime.reply_approval`的同名参数。
            turn_id: 见`AgentRuntime.reply_approval`的同名参数。
            approval_id: 见`AgentRuntime.reply_approval`的同名参数。
            fingerprint: 见`AgentRuntime.reply_approval`的同名参数。
            decision: 见`AgentRuntime.reply_approval`的同名参数。

        Returns:
            见`AgentRuntime.reply_approval`。

        Raises:
            KernelError: 见`AgentRuntime.reply_approval`。
        """
        self._state.ensure_open()
        decision = ApprovalDecision.model_validate_json(decision.model_dump_json())
        await self._boundary.validate_input(
            {"fingerprint": fingerprint, "decision": decision.model_dump(mode="json")}
        )
        turn = get_turn(await self._services.store.get_thread(thread_id), turn_id)
        with self._services.telemetry.operation(
            "approval",
            thread_id=thread_id,
            turn_id=turn_id,
            trace_context=turn.trace_context,
        ) as operation:
            result = await self._reply_approval(
                thread_id,
                turn_id,
                approval_id,
                fingerprint=fingerprint,
                decision=decision,
            )
            operation.finish(decision.outcome.value)
            return result

    async def _reply_approval(
        self,
        thread_id: UUID,
        turn_id: UUID,
        approval_id: UUID,
        *,
        fingerprint: str,
        decision: ApprovalDecision,
    ) -> Turn:
        """核对审批身份和请求指纹后持久化唯一决定，再恢复或终止对应执行流。

        步骤（全部在Thread锁内）：
        1. 找到审批（`find_approval`）并核对请求指纹；同一决定已经落账时原样返回Turn（重复答复）。
        2. 核对审批仍可决定（`require_open_approval`）与工具契约。
        3. Trusted Action的审批交给其协调器记录决定（`record_trusted_action_decision`），返回它
           给出的Turn。
        4. 其余审批（只读审批）：经过`runtime.before_approval_decision`故障注入点后以CAS提交审批
           Item的结束事件（附决定），再经过`runtime.after_approval_decision`。

        第 1、2 步与第 4 步的核对失败时不写入事件，Turn保持`waiting_approval`。Trusted Action
        审批的记录失败语义见`record_trusted_action_decision`。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 停在`waiting_approval`的Turn。
            approval_id: 审批请求的ID。
            fingerprint: 调用方给出的请求指纹，必须等于审批请求记录的`request_fingerprint`。
            decision: 已经重新校验的决定副本（见`reply_approval`）。

        Returns:
            记录决定之后的Turn；同一决定已经落账时为当前Turn。

        Raises:
            KernelError: `runtime_closed`、`turn_not_found`、`approval_not_found`、
                `approval_mismatch`、`approval_conflict`（已记录不同的决定）、`approval_closed`、
                `approval_expired`、`trusted_action_not_enabled`、`tool_contract_changed`，或提交
                失败。
        """
        self._state.ensure_open()
        async with self._state.lock(thread_id):
            thread = await self._services.store.get_thread(thread_id)
            turn = get_turn(thread, turn_id)
            # 第 1 步：审批ID与请求指纹共同绑定当次请求，任一不符都不能记录决定。
            item, content = find_approval(turn, approval_id)
            if fingerprint != content.request_fingerprint:
                raise KernelError("approval_mismatch", "审批指纹不匹配")
            if approval_was_decided(content, decision):
                return turn
            call = require_open_approval(thread, turn, item, content)
            self._services.catalog.validate_contract(call)
            trusted_result = await record_trusted_action_decision(
                self._services.trusted_actions, thread, turn, call, item.item_id, content, decision
            )
            if trusted_result is not None:
                return trusted_result
            record = ApprovalRecord(
                **decision.model_dump(),
                request_fingerprint=fingerprint,
                decided_at=utc_now(),
            )
            self._services.fault("runtime.before_approval_decision")
            updated = await self._services.store.append(
                thread_id,
                [
                    EventDraft(
                        turn_id=turn_id,
                        occurred_at=record.decided_at,
                        payload=ItemFinished(
                            item_id=item.item_id,
                            status=ItemStatus.COMPLETED,
                            content=content.model_copy(update={"decision": record}),
                        ),
                    )
                ],
                expected_sequence=thread.sequence,
            )
            self._services.fault("runtime.after_approval_decision")
            return get_turn(updated, turn_id)
