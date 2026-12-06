"""Sandbox与网络隔离：把网络策略冻结为带摘要的快照。"""

from __future__ import annotations

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import canonical_digest
from harnessix.sandbox.contracts import NetworkPolicy, NetworkPolicySnapshot


def resolve_network_policy(policy: NetworkPolicy) -> NetworkPolicySnapshot:
    """把`none`或`full`网络策略冻结成带摘要的快照；选择性模式的策略被拒绝。

    `none`与`full`策略没有目标，所以快照的解析记录为空，摘要只由策略内容决定：同一份策略
    每次得到相同的快照。`limited`与`restricted`（选择性模式）没有可执行的后端（ADR 0204），
    本函数不为这两种模式生成快照。

    Args:
        policy: 要冻结的网络策略。

    Returns:
        快照，其摘要覆盖策略与空的解析记录。

    Raises:
        KernelError: `network_policy_unenforceable`，策略是`limited`或`restricted`模式；
            `network_policy_invalid`，结果不符合快照合同。
    """
    if policy.mode in {"limited", "restricted"}:
        raise KernelError("network_policy_unenforceable", "当前版本不支持选择性网络模式")
    try:
        # 摘要载荷与快照合同字段一一对应（不含`digest`）。
        payload = {
            "spec_version": "harnessix.network-policy-snapshot/v1",
            "policy": policy.model_dump(mode="json", warnings="error"),
            "resolutions": [],
        }
        return NetworkPolicySnapshot(
            policy=policy, resolutions=(), digest=canonical_digest(payload)
        )
    except (ValidationError, ValueError, TypeError):
        raise KernelError("network_policy_invalid", "网络策略快照不符合契约") from None
