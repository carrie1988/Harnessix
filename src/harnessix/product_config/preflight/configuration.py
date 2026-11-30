"""产品预检的配置、Profile、Provider依赖与凭据引用检查。"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.product_config.codec import decode_product_config_bytes, read_product_config_bytes
from harnessix.product_config.contracts import (
    ConfigurationDiagnosticReport,
    ProductConfigSnapshot,
    ProductConfigV1,
    ProfileSelection,
    product_config_digest,
)
from harnessix.product_config.preflight.support import PreflightRecorder
from harnessix.product_config.product_contracts import PreflightCategory
from harnessix.product_config.runtime import (
    DependencyFinder,
    diagnose_configuration,
    environment_secret_provider,
    select_profile,
)

# 本地端点的占位Key同样按机密保护；local这类短值会命中普通提示词，使整个Turn被拒绝。
# 单位是字节；短于它的Key由预检`product_self_hosted_key_length`报告。
_MIN_SELF_HOSTED_KEY_BYTES = 16


@dataclass(frozen=True, slots=True)
class ConfigurationPreflight:
    """供后续环境检查和最终报告使用的配置检查结果。

    Attributes:
        snapshot: 解析出的配置快照；配置文件读不到、不合法或仍是v1时为None。
        diagnostics: 配置诊断报告；快照或Profile选择不可用、或诊断出现内部错误时为None。
    """

    snapshot: ProductConfigSnapshot | None
    diagnostics: ConfigurationDiagnosticReport | None


def _read(path: Path, recorder: PreflightRecorder) -> bytes | None:
    """读取配置文件的原字节并登记`product_config_file`检查；失败时返回None。

    失败时的修复建议：配置文件不存在（`product_config_missing`）为`run_configure`，其他读取
    失败为`retry_config_read`。

    Args:
        path: 产品配置文件路径。
        recorder: 登记检查结果的记录器。

    Returns:
        配置文件的原字节；读取失败时为None。
    """
    began = recorder.started()
    try:
        body = read_product_config_bytes(path)
        recorder.record(
            "product_config_file",
            "config",
            "required",
            "passed",
            "product_config_file_ready",
            None,
            began,
        )
        return body
    except KernelError as error:
        # 只有确实没有配置文件才是“还没有配置模型”；读不到（例如几个进程同时启动时的共享冲突）
        # 另行说明，不让用户去重新配置（0.10.0b39 Windows，发布会话复测#15时约1/9出现）。
        missing = error.code == "product_config_missing"
        remediation = "run_configure" if missing else "retry_config_read"
        recorder.record(
            "product_config_file", "config", "required", "failed", error.code, remediation, began
        )
    except Exception:
        recorder.record(
            "product_config_file",
            "config",
            "required",
            "failed",
            "product_internal_failure",
            "retry_config_read",
            began,
        )
    return None


def _decode(body: bytes | None, recorder: PreflightRecorder) -> ProductConfigSnapshot | None:
    """解析配置并登记`product_config_contract`检查；成功时返回带摘要的快照。

    v1配置能被识别，但要求先迁移，记为失败（`product_config_migration_required`）；其他版本的配置
    记为失败（`product_config_version_unsupported`，修复标识`regenerate_config`）。

    Args:
        body: 配置文件原字节；None表示读取已失败，本检查记为跳过。
        recorder: 登记检查结果的记录器。

    Returns:
        配置快照；跳过或失败时为None。
    """
    began = recorder.started()
    if body is None:
        recorder.record(
            "product_config_contract",
            "config",
            "required",
            "skipped",
            "product_config_prerequisite_failed",
            "run_configure",
            began,
        )
        return None
    try:
        document = decode_product_config_bytes(body, allow_legacy=True)
        if isinstance(document, ProductConfigV1):
            raise KernelError("product_config_migration_required", "产品配置必须先迁移到v2")
        snapshot = ProductConfigSnapshot(
            source_sha256=hashlib.sha256(body).hexdigest(),
            config_sha256=product_config_digest(document),
            loaded_at=utc_now(),
            config=document,
        )
        recorder.record(
            "product_config_contract",
            "config",
            "required",
            "passed",
            "product_config_contract_ready",
            None,
            began,
        )
        return snapshot
    except KernelError as error:
        # 其他版本写下的配置给出“重新生成”的专门说明，其余合同错误沿用通用说明。
        remediation = (
            "regenerate_config"
            if error.code == "product_config_version_unsupported"
            else "migrate_or_configure"
        )
        recorder.record(
            "product_config_contract",
            "config",
            "required",
            "failed",
            error.code,
            remediation,
            began,
        )
    except Exception:
        recorder.record(
            "product_config_contract",
            "config",
            "required",
            "failed",
            "product_internal_failure",
            "migrate_or_configure",
            began,
        )
    return None


def _select(
    snapshot: ProductConfigSnapshot | None,
    profile_id: str | None,
    recorder: PreflightRecorder,
) -> ProfileSelection | None:
    """选择Profile并登记`product_profile_selection`检查；配置不可用时记为跳过。

    Args:
        snapshot: 配置快照；None表示配置不可用。
        profile_id: 命令行指定的Profile；None表示活动Profile。
        recorder: 登记检查结果的记录器。

    Returns:
        Profile选择；跳过或失败时为None。
    """
    began = recorder.started()
    if snapshot is None:
        recorder.record(
            "product_profile_selection",
            "profile",
            "required",
            "skipped",
            "product_config_prerequisite_failed",
            "select_profile",
            began,
        )
        return None
    try:
        selection = select_profile(snapshot, profile_id)
        recorder.record(
            "product_profile_selection",
            "profile",
            "required",
            "passed",
            "product_profile_ready",
            None,
            began,
        )
        return selection
    except KernelError as error:
        recorder.record(
            "product_profile_selection",
            "profile",
            "required",
            "failed",
            error.code,
            "select_profile",
            began,
        )
    except Exception:
        recorder.record(
            "product_profile_selection",
            "profile",
            "required",
            "failed",
            "product_internal_failure",
            "select_profile",
            began,
        )
    return None


def _provider_check(
    recorder: PreflightRecorder,
    diagnostics: ConfigurationDiagnosticReport | None,
    internal_failure: bool,
    *,
    check_id: str,
    category: PreflightCategory,
    scopes: frozenset[str],
    failure_code: str,
    remediation_id: str,
) -> None:
    """把配置诊断里属于`scopes`的各项汇总成一项检查。

    至少有一项且全部通过才算通过；没有诊断结果时记为跳过，诊断自身出错时记为内部失败。
    通过时原因码为`<check_id>_ready`。

    Args:
        recorder: 登记检查结果的记录器。
        diagnostics: 配置诊断报告；None表示没有诊断结果。
        internal_failure: 诊断过程是否抛出了异常。
        check_id: 要登记的检查标识。
        category: 检查类别。
        scopes: 汇总哪些诊断对象种类，例如`{"dependency"}`或`{"secret", "provider"}`。
        failure_code: 未通过时的原因码。
        remediation_id: 未通过或跳过时的修复建议标识。
    """
    began = recorder.started()
    if internal_failure:
        recorder.record(
            check_id,
            category,
            "required",
            "failed",
            "product_internal_failure",
            remediation_id,
            began,
        )
        return
    if diagnostics is None:
        recorder.record(
            check_id,
            category,
            "required",
            "skipped",
            "product_config_prerequisite_failed",
            remediation_id,
            began,
        )
        return
    selected = [item for item in diagnostics.checks if item.scope in scopes]
    passed = bool(selected) and all(item.status == "passed" for item in selected)
    recorder.record(
        check_id,
        category,
        "required",
        "passed" if passed else "failed",
        f"{check_id}_ready" if passed else failure_code,
        None if passed else remediation_id,
        began,
    )


def _self_hosted_key_is_short(
    snapshot: ProductConfigSnapshot,
    selection: ProfileSelection,
    environment: Mapping[str, str] | None,
) -> bool:
    """判断回退链上计价为`free`的端点是否使用了过短的占位Key；值只比较长度，用后清零。

    计价为`free`的端点只能是本机回环或已声明的内网自托管端点（见`ProviderDefinition`）。
    Key少于`_MIN_SELF_HOSTED_KEY_BYTES`字节时，它作为机密会命中普通提示词而使整个Turn被拒绝。

    Args:
        snapshot: 配置快照。
        selection: Profile选择，提供回退链上各Profile引用的端点。
        environment: 读取凭据用的环境；None表示进程环境。

    Returns:
        链上有一个`free`端点的Key短于 16 字节时为真。

    Raises:
        KernelError: 某个凭据无法解析（例如环境变量缺失）。
    """

    config = snapshot.config
    secrets = environment_secret_provider(config, environment=environment)
    providers = {item.provider_id: item for item in config.providers}
    for provider_id in selection.provider_chain:
        provider = providers[provider_id]
        if provider.pricing != "free":
            continue
        material = secrets.resolve(provider.credential.name)
        try:
            if len(material.value) < _MIN_SELF_HOSTED_KEY_BYTES:
                return True
        finally:
            material.clear()
    return False


def _self_hosted_key_check(
    recorder: PreflightRecorder,
    snapshot: ProductConfigSnapshot | None,
    selection: ProfileSelection | None,
    environment: Mapping[str, str] | None,
) -> None:
    """登记自托管端点占位Key的长度检查；配置、Profile或Secret不可用时记为跳过。

    Args:
        recorder: 登记检查结果的记录器。
        snapshot: 配置快照；None表示配置不可用。
        selection: Profile选择；None表示选择失败。
        environment: 读取凭据用的环境；None表示进程环境。
    """
    check_id = "product_self_hosted_key_length"
    remediation_id = "use_long_self_hosted_key"
    began = recorder.started()
    try:
        if snapshot is None or selection is None:  # 前置检查失败，本项跳过
            raise KernelError("product_config_prerequisite_failed", "配置或Profile不可用")
        short = _self_hosted_key_is_short(snapshot, selection, environment)
    except KernelError:
        # 配置或Secret缺失已由各自的检查报告，这里不重复判定。
        recorder.record(
            check_id,
            "secret",
            "required",
            "skipped",
            "product_config_prerequisite_failed",
            remediation_id,
            began,
        )
        return
    recorder.record(
        check_id,
        "secret",
        "required",
        "failed" if short else "passed",
        "self_hosted_key_too_short" if short else f"{check_id}_ready",
        remediation_id if short else None,
        began,
    )


def inspect_configuration(
    path: Path,
    profile_id: str | None,
    *,
    dependency_finder: DependencyFinder,
    environment: Mapping[str, str] | None,
    recorder: PreflightRecorder,
) -> ConfigurationPreflight:
    """检查配置读取、合同、Profile和Provider运行前依赖。

    各项结果登记到`recorder`；前一步失败时，依赖它的后续检查记为跳过而不是中止。

    流程：读取配置文件 → 解析为快照 → 选择Profile → 离线诊断（依赖与凭据）→ 登记依赖、凭据
    两项汇总检查 → 登记自托管端点Key长度检查。

    Args:
        path: 产品配置文件路径。
        profile_id: 命令行指定的Profile；None表示活动Profile。
        dependency_finder: 查找SDK模块的函数。
        environment: 读取凭据用的环境；None表示进程环境。
        recorder: 登记检查结果的记录器。

    Returns:
        解析出的配置快照与配置诊断报告；对应步骤没有成功时为None。
    """

    # 读取、解析配置并选择Profile；前一步失败时后一步记为跳过。
    snapshot = _decode(_read(path, recorder), recorder)
    selection = _select(snapshot, profile_id, recorder)
    diagnostics: ConfigurationDiagnosticReport | None = None
    internal_failure = False
    # 离线诊断；诊断自身抛出异常时记为内部失败，不中止预检。
    if snapshot is not None and selection is not None:
        try:
            diagnostics = diagnose_configuration(
                snapshot,
                selection,
                environment_secret_provider(snapshot.config, environment=environment),
                dependency_finder=dependency_finder,
            )
        except Exception:
            internal_failure = True
    # 把诊断结果汇总成依赖与凭据两项检查，再检查自托管端点的Key长度。
    _provider_check(
        recorder,
        diagnostics,
        internal_failure,
        check_id="product_provider_dependencies",
        category="dependency",
        scopes=frozenset({"dependency"}),
        failure_code="product_dependency_missing",
        remediation_id="install_provider_extra",
    )
    _provider_check(
        recorder,
        diagnostics,
        internal_failure,
        check_id="product_provider_secrets",
        category="secret",
        scopes=frozenset({"secret", "provider"}),
        failure_code="secret_unavailable",
        remediation_id="set_environment_secret",
    )
    _self_hosted_key_check(recorder, snapshot, selection, environment)
    return ConfigurationPreflight(snapshot=snapshot, diagnostics=diagnostics)
