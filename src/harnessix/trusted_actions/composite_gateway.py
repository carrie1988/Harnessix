"""按Tool名称把Agent调用分派给互不相交的Trusted Action Gateway。"""

from __future__ import annotations

from harnessix.agent.ports import TrustedActionGateway
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ApprovalDecision, ToolDescriptor
from harnessix.thread.models import (
    Thread,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
)


class CompositeAgentActionGateway:
    """让不同来源的Gateway共用Agent唯一入口；每个调用只属于一个来源。

    Tool的归属在构造时按各成员当时的目录确定，此后不再刷新。组合网关不增加任何语义：
    每个方法都原样转给拥有该Tool的成员。
    """

    def __init__(self, *gateways: TrustedActionGateway) -> None:
        """按Tool名称建立归属表。

        Raises:
            KernelError: `trusted_action_gateway_invalid`，没有成员，或两个成员提供同名Tool。
        """
        if not gateways:
            raise KernelError("trusted_action_gateway_invalid", "组合Gateway至少需要一个来源")
        owners: dict[str, TrustedActionGateway] = {}
        for gateway in gateways:
            for definition in gateway.definitions():
                if definition.name in owners:
                    raise KernelError("trusted_action_gateway_invalid", "Gateway Tool名称重复")
                owners[definition.name] = gateway
        self._gateways = gateways
        self._owners = owners

    def definitions(self) -> tuple[ToolDescriptor, ...]:
        """返回全部成员网关的Tool描述，按名称排序。"""
        return tuple(
            sorted(
                (item for gateway in self._gateways for item in gateway.definitions()),
                key=lambda item: item.name,
            )
        )

    async def prepare(
        self, thread: Thread, turn: Turn, call: ToolCallContent, cancel: CancelToken
    ) -> TrustedActionApprovalRequestContent | ToolResultContent:
        """转给拥有该Tool的成员的`prepare`；Tool不属于任何成员时拒绝。"""
        return await self._owner(call).prepare(thread, turn, call, cancel)

    def decide(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent,
        decision: ApprovalDecision,
    ) -> TrustedActionApprovalRequestContent:
        """转给拥有该Tool的成员的`decide`。"""
        return self._owner(call).decide(thread, turn, call, approval, decision)

    def sync_decision(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent,
    ) -> TrustedActionApprovalRequestContent | None:
        """转给拥有该Tool的成员的`sync_decision`。"""
        return self._owner(call).sync_decision(thread, turn, call, approval)

    async def execute(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent,
        cancel: CancelToken,
    ) -> ToolResultContent:
        """转给拥有该Tool的成员的`execute`。"""
        return await self._owner(call).execute(thread, turn, call, approval, cancel)

    async def recover(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent | None,
        cancel: CancelToken,
    ) -> ToolResultContent | None:
        """转给拥有该Tool的成员的`recover`。"""
        return await self._owner(call).recover(thread, turn, call, approval, cancel)

    def close(self) -> None:
        """依次关闭全部成员网关。"""
        for gateway in self._gateways:
            gateway.close()

    def _owner(self, call: ToolCallContent) -> TrustedActionGateway:
        """返回拥有该Tool的成员；没有时以`trusted_action_not_registered`拒绝。"""
        try:
            return self._owners[call.tool]
        except KeyError:
            raise KernelError("trusted_action_not_registered", "调用不属于Gateway目录") from None
