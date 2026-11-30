"""统一可信Action路由：评估统一Action的资源、风险与审批要求。"""

from __future__ import annotations

from collections.abc import Sequence

from harnessix.domain.models import EffectClass, PolicyDecisionKind, RiskLevel
from harnessix.execution.contracts import (
    ExecutionPolicyBinding,
    SandboxBindingV2,
    SecretVersionBinding,
)
from harnessix.trusted_actions.contracts import (
    CanonicalActionResource,
    TrustedToolBinding,
)

# 本机沙箱内的命令自动执行，越出沙箱才询问（ADR 0113第2.1节）。
# Agent内核要求写调用成功前必有已批准的审批项，所以这类命令仍走审批，但以专门的策略ID标记，
# 由宿主以系统身份立即批准；其余写调用的人工审批不变。
_NATIVE_SANDBOX_BACKENDS = frozenset({"seatbelt", "bubblewrap"})
_SANDBOXED_COMMAND_RESOURCES = frozenset({"process", "workspace", "external", "network"})
_COMMAND_EXECUTOR_PREFIX = "product.command-profile."
SANDBOXED_COMMAND_POLICY_ID = "default.approve-sandboxed-command"


class DefaultCodingRiskPolicy:
    """仅基于宿主绑定和规范资源决策，不读取调用方自报风险。

    v2只新增“本机沙箱内的命令可由宿主自动批准”一条标记规则，其余判定与v1相同；
    已记录的v1计划保持原决策。
    """

    version = "trusted-coding-action/v2"

    def evaluate(
        self,
        binding: TrustedToolBinding,
        resources: Sequence[CanonicalActionResource],
        sandbox: SandboxBindingV2,
        secrets: Sequence[SecretVersionBinding],
    ) -> ExecutionPolicyBinding:
        """判定一次调用是拒绝、需要审批还是直接放行；无副作用，不读Workspace与模型参数。

        规则自上而下，先命中者生效：

        1. 破坏性Tool或CRITICAL风险：拒绝。
        2. 只读Tool声明了有副作用的资源，或有副作用的Tool一项这样的资源都没声明：拒绝。
        3. network资源与Sandbox是否放开网络不一致，或secret资源与是否注入Secret不一致：拒绝。
        4. 本机沙箱内的命令：需要审批，策略ID为`SANDBOXED_COMMAND_POLICY_ID`，
           由宿主以系统身份立即批准。
        5. 其余有副作用、中高风险、联网、使用Secret或靠外部对账的Tool：需要人工审批。
        6. 余下的低风险只读调用：放行。

        Args:
            binding: 宿主签发的Tool绑定；效果类别与风险等级只取自这里。
            resources: Resolver为本次调用声明的规范资源。
            sandbox: 本次执行使用的Sandbox绑定。
            secrets: 本次执行注入的Secret版本。

        Returns:
            冻结进Execution Plan的策略绑定：决定、策略ID、原因码与本策略的版本。
        """
        denial = _denial_reason(binding, resources, sandbox, secrets)
        if denial is not None:
            policy_id, reason_code = denial
            return self._build_decision(PolicyDecisionKind.DENY, policy_id, reason_code)
        if _is_sandboxed_command(binding, resources, sandbox, secrets):
            return self._build_decision(
                PolicyDecisionKind.REQUIRE_APPROVAL,
                SANDBOXED_COMMAND_POLICY_ID,
                "sandboxed_command",
            )
        if _requires_human_approval(binding, sandbox, secrets):
            return self._build_decision(
                PolicyDecisionKind.REQUIRE_APPROVAL,
                "default.approve-canonical-effect",
                "canonical_effect_requires_approval",
            )
        return self._build_decision(
            PolicyDecisionKind.ALLOW,
            "default.allow-bounded-read",
            "bounded_read",
        )

    def _build_decision(
        self,
        decision: PolicyDecisionKind,
        policy_id: str,
        reason_code: str,
    ) -> ExecutionPolicyBinding:
        """构造冻结进Execution Plan的策略绑定，版本取本策略的`version`。"""
        return ExecutionPolicyBinding(
            version=self.version,
            decision=decision,
            policy_id=policy_id,
            reason_code=reason_code,
        )


# 有副作用的资源种类与访问方式：只读Tool声明其中任何一项即拒绝，有副作用的Tool一项都不声明也拒绝。
_EFFECT_RESOURCE_KINDS = frozenset({"process", "network", "secret"})
_EFFECT_RESOURCE_ACCESSES = frozenset({"write", "execute", "connect", "use", "update"})


def _denial_reason(
    binding: TrustedToolBinding,
    resources: Sequence[CanonicalActionResource],
    sandbox: SandboxBindingV2,
    secrets: Sequence[SecretVersionBinding],
) -> tuple[str, str] | None:
    """按`evaluate`的规则1到3找出第一条命中的拒绝规则，返回(策略ID, 原因码)；都不命中时返回None。

    规则依次是：
    1. 破坏性Tool或`CRITICAL`风险：`default.deny-critical`。
    2. 只读Tool声明了有副作用的资源：`default.deny-effect-mismatch`；有副作用的Tool一项这样的资源
       都没声明：`default.deny-resource-missing`。
    3. 声明了network资源与Sandbox是否放开网络不一致：`default.deny-network-mismatch`；声明了secret
       资源与是否注入Secret不一致：`default.deny-secret-mismatch`。
    """
    kinds = {item.kind for item in resources}
    accesses = {item.access for item in resources}
    has_effect_resource = bool(
        kinds & _EFFECT_RESOURCE_KINDS or accesses & _EFFECT_RESOURCE_ACCESSES
    )
    is_read_only = binding.effect_class is EffectClass.READ_ONLY
    if binding.effect_class is EffectClass.DESTRUCTIVE or binding.risk_level is RiskLevel.CRITICAL:
        return "default.deny-critical", "critical_or_destructive"
    if is_read_only and has_effect_resource:
        return "default.deny-effect-mismatch", "readonly_resource_mismatch"
    if not is_read_only and not has_effect_resource:
        return "default.deny-resource-missing", "write_resource_missing"
    if ("network" in kinds) != (sandbox.network != "none"):
        return "default.deny-network-mismatch", "network_resource_mismatch"
    if ("secret" in kinds) != bool(secrets):
        return "default.deny-secret-mismatch", "secret_resource_mismatch"
    return None


def _requires_human_approval(
    binding: TrustedToolBinding,
    sandbox: SandboxBindingV2,
    secrets: Sequence[SecretVersionBinding],
) -> bool:
    """判断调用是否落入`evaluate`的规则5，需要人工审批。

    命中任一条件即需要审批：Tool有副作用；风险等级为`MEDIUM`或`HIGH`；Sandbox放开了网络；
    注入了Secret；Tool靠外部对账（`external_reconcile`）恢复。
    """
    return bool(
        binding.effect_class is not EffectClass.READ_ONLY
        or binding.risk_level in {RiskLevel.MEDIUM, RiskLevel.HIGH}
        or sandbox.network != "none"
        or secrets
        or binding.recovery_mode == "external_reconcile"
    )


def _is_sandboxed_command(
    binding: TrustedToolBinding,
    resources: Sequence[CanonicalActionResource],
    sandbox: SandboxBindingV2,
    secrets: Sequence[SecretVersionBinding],
) -> bool:
    """命令执行器在已证明的本机沙箱内运行，且只声明沙箱边界内的资源、不注入Secret。"""

    return (
        sandbox.level == "host_sandboxed"
        and sandbox.backend in _NATIVE_SANDBOX_BACKENDS
        and binding.executor_id.startswith(_COMMAND_EXECUTOR_PREFIX)
        and not secrets
        and {item.kind for item in resources} <= _SANDBOXED_COMMAND_RESOURCES
        and all(item.kind != "network" or item.access == "connect" for item in resources)
    )
