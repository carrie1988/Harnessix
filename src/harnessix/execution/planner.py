"""可信执行计划的构建与核对：把执行事实冻结成带指纹的计划，或确认计划仍与当前事实一致。

全部是纯函数：不读取Workspace、不探测执行器、不解析Secret、不访问存储，这些事实由调用方取得后传入。
构建失败统一转成`KernelError`，不向上泄露pydantic的校验细节。

三个代际的构建函数只有合同类型与`spec_version`不同。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from uuid import UUID, uuid4

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import (
    EnvironmentBinding,
    ExecutionCapabilityEvidence,
    ExecutionCapabilityEvidenceV2,
    ExecutionIntent,
    ExecutionPlan,
    ExecutionPlanV2,
    ExecutionPolicyBinding,
    NetworkMode,
    SandboxBinding,
    SandboxBindingV2,
    SandboxLevel,
    SecretVersionBinding,
    canonical_digest,
    execution_plan_fingerprint,
)
from harnessix.execution.versioned_contracts import ExecutionPlanV3
from harnessix.workspace.contracts import PlatformKind, WorkspaceSnapshot
from harnessix.workspace.snapshot_contracts import WorkspaceSnapshotV2


def build_capability_evidence(
    *,
    platform: PlatformKind,
    provider: str,
    provider_version: str,
    sandbox_levels: tuple[SandboxLevel, ...],
    network_modes: tuple[NetworkMode, ...],
    supports_pty: bool,
    supports_background: bool,
    supports_process_tree: bool,
) -> ExecutionCapabilityEvidence:
    """构建v1执行器能力证据，并按合同的规范摘要填好`evidence_digest`。

    摘要输入是除`evidence_digest`外的全部字段，与`capability_evidence_digest`对同一证据的计算
    结果相同；合同校验会再算一次并比较。

    Args:
        platform: 执行器所在平台，`posix`或`windows`。
        provider: 执行器提供方名称，小写，1～64 个字符。
        provider_version: 提供方版本文本，1～128 个字符。
        sandbox_levels: 支持的隔离级别，必须已按字典序排列且不重复。
        network_modes: 支持的网络模式，要求同上。
        supports_pty: 是否支持伪终端。
        supports_background: 是否支持后台生命周期的进程。
        supports_process_tree: 是否能管理并清理整个进程树。

    Returns:
        通过合同校验、`evidence_digest`已填好的v1能力证据。

    Raises:
        KernelError: `execution_capability_invalid`，任一字段不符合合同（含未排序或重复）。
    """
    # 摘要输入：与合同按JSON模式导出、去掉`evidence_digest`后的内容相同。
    payload = {
        "platform": platform,
        "provider": provider,
        "provider_version": provider_version,
        "sandbox_levels": list(sandbox_levels),
        "network_modes": list(network_modes),
        "supports_pty": supports_pty,
        "supports_background": supports_background,
        "supports_process_tree": supports_process_tree,
    }
    try:
        return ExecutionCapabilityEvidence(
            platform=platform,
            provider=provider,
            provider_version=provider_version,
            sandbox_levels=sandbox_levels,
            network_modes=network_modes,
            supports_pty=supports_pty,
            supports_background=supports_background,
            supports_process_tree=supports_process_tree,
            evidence_digest=canonical_digest(payload),
        )
    except ValidationError:
        raise KernelError("execution_capability_invalid", "执行器能力证据无效") from None


def build_capability_evidence_v2(
    *,
    platform: PlatformKind,
    provider: str,
    provider_version: str,
    sandbox_levels: tuple[SandboxLevel, ...],
    network_modes: tuple[NetworkMode, ...],
    supports_pty: bool,
    supports_background: bool,
    supports_process_tree: bool,
    provider_evidence_digest: str,
) -> ExecutionCapabilityEvidenceV2:
    """构建v2执行器能力证据：在v1之上绑定提供方自己的探测摘要，并填好`evidence_digest`。

    Args:
        platform: 执行器所在平台，`posix`或`windows`。
        provider: 执行器提供方名称，小写，1～64 个字符。
        provider_version: 提供方版本文本，1～128 个字符。
        sandbox_levels: 支持的隔离级别，必须已按字典序排列且不重复。
        network_modes: 支持的网络模式，要求同上。
        supports_pty: 是否支持伪终端。
        supports_background: 是否支持后台生命周期的进程。
        supports_process_tree: 是否能管理并清理整个进程树。
        provider_evidence_digest: 提供方探测结果的SHA-256摘要；执行前由执行方与当前探测结果比对。

    Returns:
        通过合同校验、`evidence_digest`已填好的v2能力证据。

    Raises:
        KernelError: `execution_capability_invalid`，任一字段不符合合同。
    """
    # 摘要输入：v2多出`spec_version`与`provider_evidence_digest`两项。
    payload = {
        "spec_version": "harnessix.execution-capability/v2",
        "platform": platform,
        "provider": provider,
        "provider_version": provider_version,
        "sandbox_levels": list(sandbox_levels),
        "network_modes": list(network_modes),
        "supports_pty": supports_pty,
        "supports_background": supports_background,
        "supports_process_tree": supports_process_tree,
        "provider_evidence_digest": provider_evidence_digest,
    }
    try:
        return ExecutionCapabilityEvidenceV2(
            platform=platform,
            provider=provider,
            provider_version=provider_version,
            sandbox_levels=sandbox_levels,
            network_modes=network_modes,
            supports_pty=supports_pty,
            supports_background=supports_background,
            supports_process_tree=supports_process_tree,
            provider_evidence_digest=provider_evidence_digest,
            evidence_digest=canonical_digest(payload),
        )
    except ValidationError:
        raise KernelError("execution_capability_invalid", "执行器能力证据无效") from None


def bind_environment(
    values: Mapping[str, str], *, platform: PlatformKind
) -> tuple[EnvironmentBinding, ...]:
    """把一组环境变量转成计划里的绑定：按平台规则排序，每个值只留SHA-256。

    计划构建和执行前的核对都调用它，对同一组变量的结果相同，所以两边可以直接比较元组。Windows上变量
    名不区分大小写：按`casefold`后的名称排序，仅大小写不同的两个名称视为重复。

    Args:
        values: 变量名到明文值的映射；明文不会出现在返回值里。
        platform: 决定名称比较规则的目标平台。

    Returns:
        按名称排序的绑定元组；`values`为空时是空元组。

    Raises:
        KernelError: `execution_environment_denied`。原因包括：变量超过128个；名称不符合合同或在
            平台规则下重复；值不是`str`、含NUL或无法编码为UTF-8；名称与值的总字节数（每项另计2字
            节）超过32768。
    """
    # 1. 数量上限。
    if len(values) > 128:
        raise KernelError("execution_environment_denied", "执行环境变量超过上限")
    bindings: list[EnvironmentBinding] = []
    # 已计入的字节数：每个变量计名称与值的UTF-8字节数之和再加 2。
    total = 0
    try:
        # 2. 按平台规则排序并查重（Windows按`casefold`后的名称）。
        key = (lambda item: item[0].casefold()) if platform == "windows" else lambda item: item[0]
        items = sorted(values.items(), key=key)
        comparison_names = [name.casefold() if platform == "windows" else name for name, _ in items]
        if len(set(comparison_names)) != len(comparison_names):
            raise ValueError
        # 3. 逐个校验值并只保留摘要；名称格式由`EnvironmentBinding`合同校验。
        for name, value in items:
            if type(value) is not str or "\0" in value:
                raise ValueError
            encoded = value.encode("utf-8")
            total += len(name.encode()) + len(encoded) + 2
            bindings.append(
                EnvironmentBinding(
                    name=name,
                    value_sha256=hashlib.sha256(encoded).hexdigest(),
                )
            )
    except (UnicodeError, ValidationError, ValueError):
        raise KernelError("execution_environment_denied", "执行环境不符合契约") from None
    # 4. 总字节上限 32768（32 KiB）。
    if total > 32768:
        raise KernelError("execution_environment_denied", "执行环境超过字节上限")
    return tuple(bindings)


def build_execution_plan(
    intent: ExecutionIntent,
    workspace: WorkspaceSnapshot,
    *,
    environment: Mapping[str, str],
    secrets: Sequence[SecretVersionBinding],
    sandbox: SandboxBinding,
    policy: ExecutionPolicyBinding,
    capabilities: ExecutionCapabilityEvidence,
    plan_id: UUID | None = None,
) -> ExecutionPlan:
    """构建v1执行计划：规范化环境与Secret的顺序，计算指纹并通过合同的全部一致性校验。

    流程：
    1. 按Workspace平台绑定环境变量（只留值摘要）；
    2. Secret绑定按`(名称, 注入目标)`排序，Windows上注入目标按`casefold`比较；
    3. 确定计划标识；
    4. 对除指纹外的全部字段的JSON形式求规范摘要，作为指纹；
    5. 构造计划，触发合同的全部一致性校验。
    第1步失败报`execution_environment_denied`，第5步失败报`execution_plan_invalid`。

    Args:
        intent: 要执行的动作。
        workspace: 规划时冻结的Workspace快照；它的平台决定环境变量名的比较规则。
        environment: 将注入进程的环境变量明文；计划里只保存各值的摘要。
        secrets: Secret版本绑定，顺序任意，这里按（名称，目标）排序。
        sandbox: 选定的v1沙箱绑定，必须绑定`capabilities`的摘要。
        policy: 策略决定。
        capabilities: v1执行器能力证据。
        plan_id: 计划标识；省略时随机生成。核对时传入原标识以便重建出可比较的计划。

    Returns:
        通过合同全部校验的v1计划；相同输入与相同`plan_id`总是得到相等的计划。

    Raises:
        KernelError: `execution_environment_denied`，环境变量不被接受（见`bind_environment`）；
            `execution_plan_invalid`，各部分互相不一致，例如沙箱级别超出能力证据或环境变量与
            Secret目标重名。
    """
    # 1～2. 环境与Secret按平台规则规范化顺序，同一组事实只有一种排列。
    environment_binding = bind_environment(environment, platform=workspace.platform)
    secret_binding = tuple(
        sorted(
            secrets,
            key=lambda item: (
                item.name,
                item.target.casefold() if workspace.platform == "windows" else item.target,
            ),
        )
    )
    # 3～4. 指纹输入与`execution_plan_fingerprint`对同一计划的导出内容相同。
    identifier = plan_id or uuid4()
    payload = {
        "spec_version": "harnessix.execution-plan/v1",
        "plan_id": str(identifier),
        "intent": intent.model_dump(mode="json", warnings="error"),
        "workspace": workspace.model_dump(mode="json", warnings="error"),
        "environment": [item.model_dump(mode="json") for item in environment_binding],
        "secrets": [item.model_dump(mode="json") for item in secret_binding],
        "sandbox": sandbox.model_dump(mode="json", warnings="error"),
        "policy": policy.model_dump(mode="json", warnings="error"),
        "capabilities": capabilities.model_dump(mode="json", warnings="error"),
    }
    fingerprint = canonical_digest(payload)
    # 5. 构造即校验；pydantic的校验细节不向上传出。
    try:
        return ExecutionPlan(
            plan_id=identifier,
            intent=intent,
            workspace=workspace,
            environment=environment_binding,
            secrets=secret_binding,
            sandbox=sandbox,
            policy=policy,
            capabilities=capabilities,
            fingerprint=fingerprint,
        )
    except ValidationError:
        raise KernelError("execution_plan_invalid", "执行计划绑定不符合契约") from None


def verify_execution_plan(
    plan: ExecutionPlan,
    *,
    intent: ExecutionIntent,
    workspace: WorkspaceSnapshot,
    environment: Mapping[str, str],
    secrets: Sequence[SecretVersionBinding],
    sandbox: SandboxBinding,
    policy: ExecutionPolicyBinding,
    capabilities: ExecutionCapabilityEvidence,
) -> None:
    """确认一份v1计划仍然对应当前事实；一致时静默返回。

    做法是用当前事实和原计划标识重新构建一份计划，再与原计划整体比较，因此参数、环境、Workspace、
    策略或能力中任何一项变化都会被发现。

    流程：
    1. 把`plan`经JSON往返按v1合同重新校验（v2、v3计划在这一步因`spec_version`不符失败）；
    2. 用当前事实与原计划标识重建计划；
    3. 重建结果必须与原计划相等，原计划的指纹必须等于按其内容重算的指纹。

    Args:
        plan: 待核对的v1计划，通常由存储读出。
        intent: 当前的执行意图。
        workspace: 执行前重新取得的Workspace快照。
        environment: 将要注入进程的环境变量明文。
        secrets: 当前的Secret版本绑定，顺序任意。
        sandbox: 当前的沙箱绑定。
        policy: 当前的策略决定。
        capabilities: 当前探测得到的能力证据。

    Raises:
        KernelError: `execution_plan_mismatch`，传入的计划对象自身无法重新通过合同校验；
            `execution_plan_stale`，计划与按当前事实重建的结果不同；重建过程的错误同
            `build_execution_plan`。
    """
    # 1. 计划自身校验，防止调用方传入绕过校验构造的对象。
    try:
        checked = ExecutionPlan.model_validate_json(plan.model_dump_json(warnings="error"))
    except (ValidationError, ValueError):
        raise KernelError("execution_plan_mismatch", "执行计划自身校验失败") from None
    # 2～3. 按当前事实重建并整体比较。
    rebuilt = build_execution_plan(
        intent,
        workspace,
        environment=environment,
        secrets=secrets,
        sandbox=sandbox,
        policy=policy,
        capabilities=capabilities,
        plan_id=checked.plan_id,
    )
    if rebuilt != checked or execution_plan_fingerprint(checked) != checked.fingerprint:
        raise KernelError("execution_plan_stale", "执行计划绑定事实已经变化")


def build_execution_plan_v2(
    intent: ExecutionIntent,
    workspace: WorkspaceSnapshot,
    *,
    environment: Mapping[str, str],
    secrets: Sequence[SecretVersionBinding],
    sandbox: SandboxBindingV2,
    policy: ExecutionPolicyBinding,
    capabilities: ExecutionCapabilityEvidenceV2,
    plan_id: UUID | None = None,
) -> ExecutionPlanV2:
    """构建v2执行计划；与`build_execution_plan`相同，只是沙箱绑定和能力证据使用v2合同。

    流程与`build_execution_plan`的五步相同，指纹输入里的`spec_version`是
    `harnessix.execution-plan/v2`。

    Args:
        intent: 要执行的动作。
        workspace: 规划时冻结的Workspace快照；它的平台决定环境变量名的比较规则。
        environment: 将注入进程的环境变量明文；计划里只保存各值的摘要。
        secrets: Secret版本绑定，顺序任意。
        sandbox: v2沙箱绑定（带`profile_digest`），必须绑定`capabilities`的摘要。
        policy: 策略决定。
        capabilities: v2执行器能力证据（带`provider_evidence_digest`）。
        plan_id: 计划标识；省略时随机生成，核对时传入原标识。

    Returns:
        通过合同全部校验的v2计划。

    Raises:
        KernelError: `execution_environment_denied`或`execution_plan_invalid`，
            含义同`build_execution_plan`。
    """
    # 1～2. 环境与Secret按平台规则规范化顺序。
    environment_binding = bind_environment(environment, platform=workspace.platform)
    secret_binding = tuple(
        sorted(
            secrets,
            key=lambda item: (
                item.name,
                item.target.casefold() if workspace.platform == "windows" else item.target,
            ),
        )
    )
    # 3～4. 标识与指纹输入。
    identifier = plan_id or uuid4()
    payload = {
        "spec_version": "harnessix.execution-plan/v2",
        "plan_id": str(identifier),
        "intent": intent.model_dump(mode="json", warnings="error"),
        "workspace": workspace.model_dump(mode="json", warnings="error"),
        "environment": [item.model_dump(mode="json") for item in environment_binding],
        "secrets": [item.model_dump(mode="json") for item in secret_binding],
        "sandbox": sandbox.model_dump(mode="json", warnings="error"),
        "policy": policy.model_dump(mode="json", warnings="error"),
        "capabilities": capabilities.model_dump(mode="json", warnings="error"),
    }
    try:
        return ExecutionPlanV2(
            plan_id=identifier,
            intent=intent,
            workspace=workspace,
            environment=environment_binding,
            secrets=secret_binding,
            sandbox=sandbox,
            policy=policy,
            capabilities=capabilities,
            fingerprint=canonical_digest(payload),
        )
    except ValidationError:
        raise KernelError("execution_plan_invalid", "执行计划绑定不符合v2契约") from None


def verify_execution_plan_v2(
    plan: ExecutionPlanV2,
    *,
    intent: ExecutionIntent,
    workspace: WorkspaceSnapshot,
    environment: Mapping[str, str],
    secrets: Sequence[SecretVersionBinding],
    sandbox: SandboxBindingV2,
    policy: ExecutionPolicyBinding,
    capabilities: ExecutionCapabilityEvidenceV2,
) -> None:
    """确认一份v2计划仍然对应当前事实；做法与错误同`verify_execution_plan`。

    Args:
        plan: 待核对的v2计划；v1或v3计划在合同自身校验一步失败。
        intent: 当前的执行意图。
        workspace: 执行前重新取得的Workspace快照。
        environment: 将要注入进程的环境变量明文。
        secrets: 当前的Secret版本绑定，顺序任意。
        sandbox: 当前的v2沙箱绑定。
        policy: 当前的策略决定。
        capabilities: 当前探测得到的v2能力证据。

    Raises:
        KernelError: `execution_plan_mismatch`、`execution_plan_stale`，或重建过程中的
            `execution_environment_denied`、`execution_plan_invalid`。
    """
    try:
        checked = ExecutionPlanV2.model_validate_json(plan.model_dump_json(warnings="error"))
    except (ValidationError, ValueError):
        raise KernelError("execution_plan_mismatch", "执行计划v2自身校验失败") from None
    rebuilt = build_execution_plan_v2(
        intent,
        workspace,
        environment=environment,
        secrets=secrets,
        sandbox=sandbox,
        policy=policy,
        capabilities=capabilities,
        plan_id=checked.plan_id,
    )
    if rebuilt != checked or execution_plan_fingerprint(checked) != checked.fingerprint:
        raise KernelError("execution_plan_stale", "执行计划v2绑定事实已经变化")


def build_execution_plan_v3(
    intent: ExecutionIntent,
    workspace: WorkspaceSnapshotV2,
    *,
    environment: Mapping[str, str],
    secrets: Sequence[SecretVersionBinding],
    sandbox: SandboxBindingV2,
    policy: ExecutionPolicyBinding,
    capabilities: ExecutionCapabilityEvidenceV2,
    plan_id: UUID | None = None,
) -> ExecutionPlanV3:
    """构建v3执行计划：冻结完整父引用，沿用原平台环境排序和 v2 能力约束。

    流程与`build_execution_plan`的五步相同，指纹输入里的`spec_version`是
    `harnessix.execution-plan/v3`。父目录历史本身在这里不读取，由`store`保存与读出时验真。

    Args:
        intent: 要执行的动作。
        workspace: 带完整父目录历史引用的v2 Workspace快照。
        environment: 将注入进程的环境变量明文；计划里只保存各值的摘要。
        secrets: Secret版本绑定，顺序任意。
        sandbox: v2沙箱绑定，必须绑定`capabilities`的摘要。
        policy: 策略决定。
        capabilities: v2执行器能力证据。
        plan_id: 计划标识；省略时随机生成。

    Returns:
        通过合同全部校验的v3计划。

    Raises:
        KernelError: `execution_environment_denied`，环境变量不被接受；`execution_plan_invalid`，
            各部分互相不一致。
    """
    # 1～2. 环境与Secret按平台规则规范化顺序。
    environment_binding = bind_environment(environment, platform=workspace.platform)
    secret_binding = tuple(
        sorted(
            secrets,
            key=lambda item: (
                item.name,
                item.target.casefold() if workspace.platform == "windows" else item.target,
            ),
        )
    )
    # 3～4. 标识与指纹输入。
    identifier = plan_id or uuid4()
    payload = {
        "spec_version": "harnessix.execution-plan/v3",
        "plan_id": str(identifier),
        "intent": intent.model_dump(mode="json", warnings="error"),
        "workspace": workspace.model_dump(mode="json", warnings="error"),
        "environment": [item.model_dump(mode="json") for item in environment_binding],
        "secrets": [item.model_dump(mode="json") for item in secret_binding],
        "sandbox": sandbox.model_dump(mode="json", warnings="error"),
        "policy": policy.model_dump(mode="json", warnings="error"),
        "capabilities": capabilities.model_dump(mode="json", warnings="error"),
    }
    try:
        return ExecutionPlanV3(
            plan_id=identifier,
            intent=intent,
            workspace=workspace,
            environment=environment_binding,
            secrets=secret_binding,
            sandbox=sandbox,
            policy=policy,
            capabilities=capabilities,
            fingerprint=canonical_digest(payload),
        )
    except ValidationError:
        raise KernelError("execution_plan_invalid", "执行计划绑定不符合v3契约") from None
