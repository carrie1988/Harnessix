"""Product Action无状态能力诊断：复用正式Binding与执行证明但不创建运行状态。"""

from __future__ import annotations

import os
from pathlib import Path

from harnessix.delivery.rollback_action import WORKSPACE_ROLLBACK_TOOL, workspace_rollback_binding
from harnessix.delivery.trusted_action import (
    WORKSPACE_PATCH_TOOL,
    workspace_patch_binding,
    workspace_patch_executor_evidence,
    workspace_patch_supported,
)
from harnessix.domain.errors import KernelError
from harnessix.processes.supervisor_capabilities import (
    probe_posix_process_capability,
    probe_windows_process_capability,
)
from harnessix.product_config.action_contracts import (
    ProductActionCapabilityEvidence,
    ProductActionCapabilityReport,
    ProductActionConfigV1,
    build_product_action_capability,
    build_product_action_capability_report,
)
from harnessix.product_config.native_process import (
    attest_native_process_profile,
    native_process_binding,
    native_tool_name,
)
from harnessix.product_config.native_sandbox import NativeSandboxSite
from harnessix.product_config.process_action import product_process_binding
from harnessix.product_config.process_profile import (
    probe_product_process_profile_attestation,
    process_tool_name,
)
from harnessix.secrets.provider import SecretProvider
from harnessix.workspace.contracts import PlatformKind


def diagnose_product_actions(
    config: ProductActionConfigV1,
    *,
    platform: PlatformKind,
    secrets: SecretProvider,
    workspace: Path | None = None,
) -> ProductActionCapabilityReport:
    """生成Doctor可公开的同源能力报告；Process探测只读且不创建Lease Store。

    与启动时的装配用同一套Binding与探测证据，但不打开任何Store、不注册Router、不启动进程。
    单个能力不可用不抛出，在报告里记为省略并给出原因码。

    Args:
        config: 要诊断的Action配置。
        platform: 诊断所针对的平台；与本机不一致时工作区Patch记为不支持。
        secrets: 核对容器Profile凭据版本的Secret Provider。
        workspace: 工作区根；提供时用于判断Patch在该位置是否受支持，并作为原生沙箱的站点。
    """

    patch = _diagnose_patch(config, platform, workspace)
    rollback = build_product_action_capability(
        capability_id=WORKSPACE_ROLLBACK_TOOL,
        kind="workspace_patch",
        status=patch.status,
        reason_code=patch.reason_code,
        platform=platform,
        binding_digest=workspace_rollback_binding().binding_digest
        if patch.status == "verified"
        else None,
        executor_evidence_digest=patch.executor_evidence_digest,
    )
    evidence: list[ProductActionCapabilityEvidence] = [patch, rollback]
    owner_capability = None
    if config.process_profiles or config.native_process_profiles:
        try:
            owner_capability = (
                probe_windows_process_capability()
                if platform == "windows"
                else probe_posix_process_capability()
            )
        except KernelError:
            owner_capability = None
    for profile in config.process_profiles:
        tool = process_tool_name(profile.profile_id, profile.selector_policy)
        if owner_capability is None:
            evidence.append(
                build_product_action_capability(
                    capability_id=tool,
                    kind="process_profile",
                    status="omitted",
                    reason_code="process_owner_unavailable",
                    platform=platform,
                )
            )
            continue
        result = probe_product_process_profile_attestation(
            profile,
            owner_capability,
            secrets,
        )
        if result.attested is None:
            evidence.append(
                build_product_action_capability(
                    capability_id=tool,
                    kind="process_profile",
                    status="omitted",
                    reason_code=result.reason_code,
                    platform=platform,
                )
            )
            continue
        binding = product_process_binding(profile)
        evidence.append(
            build_product_action_capability(
                capability_id=tool,
                kind="process_profile",
                status="verified",
                reason_code="verified",
                platform=platform,
                binding_digest=binding.binding_digest,
                executor_evidence_digest=result.attested.executor_evidence_sha256,
            )
        )
    for native in config.native_process_profiles:
        reason, attested = attest_native_process_profile(
            native,
            owner_capability,
            environ=os.environ,
            site=NativeSandboxSite(workspace_root=workspace) if workspace is not None else None,
        )
        evidence.append(
            build_product_action_capability(
                capability_id=native_tool_name(native),
                kind="process_profile",
                status="verified" if attested is not None else "omitted",
                reason_code=reason,
                platform=platform,
                binding_digest=native_process_binding(native).binding_digest
                if attested is not None
                else None,
                executor_evidence_digest=attested.executor_evidence_sha256
                if attested is not None
                else None,
            )
        )
    return build_product_action_capability_report(
        config,
        tuple(sorted(evidence, key=lambda item: item.capability_id)),
    )


def _diagnose_patch(
    config: ProductActionConfigV1,
    platform: PlatformKind,
    workspace: Path | None,
) -> ProductActionCapabilityEvidence:
    """工作区Patch能力的证据：配置关闭、平台不符或该位置不支持时为省略，否则为已验证。"""
    reason = (
        "disabled"
        if not config.workspace_patch_enabled
        else "verified"
        if platform == ("windows" if os.name == "nt" else "posix")
        and workspace_patch_supported(workspace)
        else "platform_not_supported"
    )
    if reason != "verified":
        return build_product_action_capability(
            capability_id=WORKSPACE_PATCH_TOOL,
            kind="workspace_patch",
            status="omitted",
            reason_code=reason,
            platform=platform,
        )
    binding = workspace_patch_binding()
    return build_product_action_capability(
        capability_id=WORKSPACE_PATCH_TOOL,
        kind="workspace_patch",
        status="verified",
        reason_code="verified",
        platform=platform,
        binding_digest=binding.binding_digest,
        executor_evidence_digest=workspace_patch_executor_evidence(),
    )
