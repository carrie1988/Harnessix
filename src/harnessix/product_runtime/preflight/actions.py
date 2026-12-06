"""Product Action配置与无状态能力的Preflight/Doctor检查。"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.product_actions.action_diagnostics import diagnose_product_actions
from harnessix.product_config.action_codec import load_product_action_config
from harnessix.product_config.action_contracts import (
    ProductActionCapabilityReport,
    ProductActionConfigSnapshot,
)
from harnessix.product_config.contracts import ProductConfigSnapshot
from harnessix.product_config.product_contracts import PreflightPlatform
from harnessix.product_runtime.preflight.support import PreflightRecorder
from harnessix.product_runtime.provider_bundle import environment_secret_provider
from harnessix.sandbox.native_contracts import HostSandboxProbeV2
from harnessix.sandbox.native_probe import probe_native_sandbox

# 零配置时记录本机沙箱状态（ADR 0113第2.3节）；启动界面与Doctor据此提示。
NATIVE_SANDBOX_CHECK_ID = "product_native_sandbox"


@dataclass(frozen=True, slots=True)
class ActionPreflight:
    """供最终Preflight报告和启动重新加载使用的Action配置检查结果。

    Attributes:
        snapshot: 加载出的Action配置快照；加载失败时为None。
        capabilities: Action能力报告；配置或模型配置不可用、或诊断出现内部错误时为None。
    """

    snapshot: ProductActionConfigSnapshot | None
    capabilities: ProductActionCapabilityReport | None


def inspect_product_actions(
    path: Path | None,
    product_snapshot: ProductConfigSnapshot | None,
    *,
    platform: PreflightPlatform,
    environment: Mapping[str, str] | None,
    recorder: PreflightRecorder,
    workspace: Path | None = None,
    zero_config: bool = False,
    sandbox_probe: Callable[[], HostSandboxProbeV2] = probe_native_sandbox,
) -> ActionPreflight:
    """安全加载Action配置并生成脱敏能力报告；不创建State Root。

    流程：
    1. 加载Action配置（`_load`）；失败时把能力目录检查记为跳过并返回；
    2. 没有模型配置快照时同样把能力目录检查记为跳过（凭据来源来自模型配置）；
    3. 诊断全部Action能力，登记`product_action_capability_catalog`；诊断抛出异常时记为内部失败；
    4. 每项能力登记一条建议项检查：`verified`为通过，否则带原因码与修复建议。

    Args:
        path: Action配置文件路径；None表示没有配置文件。
        product_snapshot: 模型配置快照；None表示模型配置不可用。
        platform: 产品运行平台。
        environment: 读取凭据用的环境；None表示进程环境。
        recorder: 登记检查结果的记录器。
        workspace: Workspace根路径，供本机沙箱推导策略；None表示未知。
        zero_config: 没有配置文件时是否使用零配置（按本机沙箱探测结果生成）。
        sandbox_probe: 探测本机沙箱后端的函数，测试时替换。

    Returns:
        Action配置快照与能力报告；各自不可用时为None。
    """

    # 1、2. 加载Action配置；它或模型配置不可用时把能力目录记为跳过。
    snapshot = _load(path, recorder, zero_config=zero_config, sandbox_probe=sandbox_probe)
    if snapshot is None:
        _record_catalog_prerequisite(recorder, "product_action_config_prerequisite_failed")
        return ActionPreflight(None, None)
    if product_snapshot is None:
        _record_catalog_prerequisite(recorder, "product_config_prerequisite_failed")
        return ActionPreflight(snapshot, None)
    # 3. 诊断全部Action能力。
    began = recorder.started()
    try:
        capabilities = diagnose_product_actions(
            snapshot.config,
            platform=platform,
            secrets=environment_secret_provider(product_snapshot.config, environment=environment),
            workspace=workspace,
        )
    except Exception:
        recorder.record(
            "product_action_capability_catalog",
            "action",
            "required",
            "failed",
            "product_internal_failure",
            "inspect_action_capabilities",
            began,
        )
        return ActionPreflight(snapshot, None)
    recorder.record(
        "product_action_capability_catalog",
        "action",
        "required",
        "passed",
        "product_action_capability_catalog_ready",
        None,
        began,
    )
    # 4. 每项能力登记一条建议项检查。
    for evidence in capabilities.capabilities:
        verified = evidence.status == "verified"
        recorder.record(
            _capability_check_id(evidence.capability_id),
            "action",
            "advisory",
            "passed" if verified else "failed",
            "product_action_capability_ready" if verified else evidence.reason_code,
            None if verified else _remediation(evidence.reason_code),
            began,
        )
    return ActionPreflight(snapshot, capabilities)


def _load(
    path: Path | None,
    recorder: PreflightRecorder,
    *,
    zero_config: bool = False,
    sandbox_probe: Callable[[], HostSandboxProbeV2] = probe_native_sandbox,
) -> ProductActionConfigSnapshot | None:
    """加载Action配置并登记`product_action_config_source`检查；失败时登记原因并返回None。

    没有配置文件且请求了零配置时，使用按本机沙箱探测结果生成的零配置。成功时原因码为
    `product_action_config_builtin`（没有配置文件）或`product_action_config_file_ready`。

    Args:
        path: Action配置文件路径；None表示没有配置文件。
        recorder: 登记检查结果的记录器。
        zero_config: 没有配置文件时是否使用零配置。
        sandbox_probe: 探测本机沙箱后端的函数，测试时替换。

    Returns:
        Action配置快照；加载失败时为None。
    """
    began = recorder.started()
    try:
        snapshot = (
            _load_zero_config(recorder, sandbox_probe)
            if zero_config and path is None
            else load_product_action_config(path)
        )
        recorder.record(
            "product_action_config_source",
            "action",
            "required",
            "passed",
            (
                "product_action_config_builtin"
                if path is None
                else "product_action_config_file_ready"
            ),
            None,
            began,
        )
        return snapshot
    except KernelError as error:
        recorder.record(
            "product_action_config_source",
            "action",
            "required",
            "failed",
            error.code,
            "fix_action_config",
            began,
        )
    except Exception:
        recorder.record(
            "product_action_config_source",
            "action",
            "required",
            "failed",
            "product_internal_failure",
            "fix_action_config",
            began,
        )
    return None


def _load_zero_config(
    recorder: PreflightRecorder, sandbox_probe: Callable[[], HostSandboxProbeV2]
) -> ProductActionConfigSnapshot:
    """生成零配置的Action配置；POSIX上同时登记本机沙箱状态检查。

    零配置的命令工具与沙箱状态检查来自同一次探测，两者不会互相矛盾。非POSIX平台不探测沙箱、
    不登记该检查。

    Args:
        recorder: 登记检查结果的记录器。
        sandbox_probe: 探测本机沙箱后端的函数，测试时替换。

    Returns:
        零配置的Action配置快照。

    Raises:
        KernelError: 生成零配置失败。
    """

    if os.name != "posix":
        return load_product_action_config(None, zero_config=True)
    began = recorder.started()
    probe = sandbox_probe()
    recorder.record(
        NATIVE_SANDBOX_CHECK_ID,
        "action",
        "advisory",
        "passed" if probe.available else "failed",
        f"native_sandbox_{probe.backend}" if probe.available else probe.reason_code,
        None if probe.available else _remediation(probe.reason_code),
        began,
    )
    return load_product_action_config(None, zero_config=True, sandbox_probe=lambda: probe)


def _record_catalog_prerequisite(recorder: PreflightRecorder, code: str) -> None:
    """前置条件不满足时，把能力目录检查登记为跳过，`code`指明缺的是哪个前置。

    Args:
        recorder: 登记检查结果的记录器。
        code: 原因码：`product_action_config_prerequisite_failed`或
            `product_config_prerequisite_failed`。
    """
    recorder.record(
        "product_action_capability_catalog",
        "action",
        "required",
        "skipped",
        code,
        "inspect_action_capabilities",
        recorder.started(),
    )


def _capability_check_id(capability_id: str) -> str:
    """由能力ID派生检查ID：可读部分（至多72个字符）加能力ID的SHA-256前8位以避免重名。

    可读部分是能力ID折叠大小写后、把每段非`[a-z0-9]`字符换成`_`并去掉首尾`_`的结果。

    Args:
        capability_id: Action能力ID。

    Returns:
        `product_action_<可读部分>_<8 位摘要>`，满足`ProductPreflightCheck.check_id`的格式。
    """
    readable = re.sub(r"[^a-z0-9]+", "_", capability_id.casefold()).strip("_")[:72]
    suffix = hashlib.sha256(capability_id.encode("utf-8")).hexdigest()[:8]
    return f"product_action_{readable}_{suffix}"


# 能力不可用的原因码 → 修复建议的标识；未列出的原因统一给inspect_action_capability。
_REMEDIATIONS: Mapping[str, str] = {
    "disabled": "enable_action_capability",
    "platform_not_supported": "use_supported_platform",
    "container_engine_unsupported": "install_supported_container_engine",
    "container_unavailable": "start_container_engine",
    "container_image_unavailable": "install_pinned_container_image",
    "profile_limits_unenforceable": "fix_action_profile_limits",
    "process_owner_unavailable": "repair_process_owner",
    "secret_target_invalid": "fix_action_secret_target",
    "secret_unavailable": "set_environment_secret",
    "secret_version_changed": "update_action_secret_version",
    "profile_probe_failed": "inspect_action_profile",
    # 本机沙箱（ADR 0111第2.8节）。
    "native_backend_platform_mismatch": "use_supported_platform",
    "native_sandbox_site_unavailable": "specify_workspace",
    "seatbelt_not_installed": "use_supported_platform",
    "seatbelt_nested_unavailable": "run_outside_sandboxed_parent",
    "seatbelt_preflight_failed": "inspect_seatbelt_policy",
    "bubblewrap_not_installed": "install_bubblewrap",
    "bubblewrap_namespaces_denied": "enable_unprivileged_user_namespaces",
    "bubblewrap_preflight_failed": "inspect_bubblewrap",
    "sandbox_root_overlaps_denied": "move_workspace_out_of_protected_paths",
    "sandbox_policy_too_large": "reduce_sandbox_write_roots",
    "sandbox_path_invalid": "fix_sandbox_paths",
}


def _remediation(reason_code: str) -> str:
    """查出能力不可用原因对应的修复建议标识。

    Args:
        reason_code: 能力或沙箱探测给出的原因码。

    Returns:
        `_REMEDIATIONS`里的建议标识；未列出时为`inspect_action_capability`。
    """
    return _REMEDIATIONS.get(reason_code, "inspect_action_capability")
