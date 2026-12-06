"""Trusted Action的默认风险策略：按宿主绑定、规范资源、Sandbox与Secret绑定判定拒绝、审批或放行。

策略只在规划时运行一次，结论冻结进Execution Plan；之后的审批与执行都只读这份结论，
策略版本升级不会改写已记录的计划。
"""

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
# 本机沙箱的后端：macOS的Seatbelt与Linux的Bubblewrap。
_NATIVE_SANDBOX_BACKENDS = frozenset({"seatbelt", "bubblewrap"})
# 沙箱内命令允许声明的资源种类；声明了`secret`或`git_ref`资源的命令不走自动批准。
_SANDBOXED_COMMAND_RESOURCES = frozenset({"process", "workspace", "external", "network"})
# 产品命令Profile执行器的`executor_id`前缀；只有这类执行器可能被标记为沙箱内命令。
_COMMAND_EXECUTOR_PREFIX = "product.command-profile."
# 沙箱内命令的策略ID；`product_actions/sandbox_approval.py`据此识别可由宿主以系统身份批准的审批。
SANDBOXED_COMMAND_POLICY_ID = "default.approve-sandboxed-command"


class DefaultCodingRiskPolicy:
    """仅基于宿主绑定和规范资源决策，不读取调用方自报风险。

    v2只新增“本机沙箱内的命令可由宿主自动批准”一条标记规则，其余判定与v1相同；
    已记录的v1计划保持原决策。

    无状态，可在多个Router之间共享；`TrustedActionRouter`未指定策略时创建一个实例。

    Attributes:
        version: 策略版本，写入`ExecutionPolicyBinding.version`与每条审计事件的`policy_version`。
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
        """构造冻结进Execution Plan的策略绑定，版本取本策略的`version`。

        Args:
            decision: 拒绝、需要审批或放行。
            policy_id: 命中规则的策略ID，例如`default.deny-critical`。
            reason_code: 命中规则的原因码；决定为拒绝时它成为Route首条事件的错误码。

        Returns:
            策略绑定。
        """
        return ExecutionPolicyBinding(
            version=self.version,
            decision=decision,
            policy_id=policy_id,
            reason_code=reason_code,
        )


# 有副作用的资源种类与访问方式：只读Tool声明其中任何一项即拒绝，有副作用的Tool一项都不声明也拒绝。
_EFFECT_RESOURCE_KINDS = frozenset({"process", "network", "secret"})
# 有副作用的访问方式；任一资源的访问方式在其中，即视为声明了有副作用的资源。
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

    第3条只比较“是否存在”，不核对每个网络目标或Secret名称与资源摘要一一对应。

    Args:
        binding: Tool绑定，提供效果类别与风险等级。
        resources: 规范资源。
        sandbox: Sandbox绑定；`network`为`none`表示不放开网络。
        secrets: 注入的Secret版本；空表示不注入。

    Returns:
        第一条命中规则的(策略ID, 原因码)；都不命中时为None。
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

    Args:
        binding: Tool绑定。
        sandbox: Sandbox绑定。
        secrets: 注入的Secret版本。

    Returns:
        需要人工审批时为True；为False时调用是低风险只读调用，策略放行。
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
    """判断调用是否是本机沙箱内的命令（`evaluate`的规则4）。

    全部条件成立才是：Sandbox级别为`host_sandboxed`且后端是Seatbelt或Bubblewrap；执行器是产品
    命令Profile执行器；不注入Secret；资源种类都在`_SANDBOXED_COMMAND_RESOURCES`内；network资源
    的访问方式只能是`connect`。

    Args:
        binding: Tool绑定，提供`executor_id`。
        resources: 规范资源。
        sandbox: Sandbox绑定，提供级别与后端。
        secrets: 注入的Secret版本。

    Returns:
        全部条件成立时为True。
    """

    return (
        sandbox.level == "host_sandboxed"
        and sandbox.backend in _NATIVE_SANDBOX_BACKENDS
        and binding.executor_id.startswith(_COMMAND_EXECUTOR_PREFIX)
        and not secrets
        and {item.kind for item in resources} <= _SANDBOXED_COMMAND_RESOURCES
        and all(item.kind != "network" or item.access == "connect" for item in resources)
    )
