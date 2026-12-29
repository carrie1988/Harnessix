"""离线检查模型配置：依赖是否安装，密钥是否可用。"""

import importlib.util
import os
from collections.abc import Callable, Mapping

from agentweft.adapters.redaction import MIN_LENGTH

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.models.config import ProviderKind, provider_kind_traits
from harnessix.product_config.contracts import (
    ConfigurationDiagnostic,
    ConfigurationDiagnosticReport,
    DiagnosticScope,
    ProductConfigSnapshot,
    ProductConfigV2,
    ProfileSelection,
    build_profile_selection,
    diagnostic_report_digest,
)

# 密钥的字节数上限，防止把别的内容误当作密钥。
_MAX_KEY_BYTES = 16 * 1024

# 查找 Python 模块的函数，找不到时返回 None；测试时替换。
DependencyFinder = Callable[[str], object | None]


def select_profile(snapshot: ProductConfigSnapshot, profile_id: str | None) -> ProfileSelection:
    """选择要使用的模型配置。

    Args:
        snapshot: 产品配置。
        profile_id: 用户指定的配置；None 表示使用默认的。

    Returns:
        主模型与备用模型。
    """
    try:
        return build_profile_selection(snapshot.config, snapshot.config_sha256, profile_id)
    except ValueError:
        message = "Profile不存在或Fallback图无效"
        raise KernelError("product_profile_not_found", message) from None


def secret_values(
    config: ProductConfigV2, environment: Mapping[str, str] | None = None
) -> dict[str, str]:
    """从环境变量读取密钥。

    Args:
        config: 产品配置。
        environment: 环境变量；None 表示当前进程的。

    Returns:
        密钥名称到内容，不含没有设置的。
    """
    environ = os.environ if environment is None else environment
    found = {
        item.secret.name: environ.get(item.environment_variable) for item in config.secret_sources
    }
    return {name: value for name, value in found.items() if value}


def is_usable_key(key: str, kind: ProviderKind, environment: Mapping[str, str]) -> bool:
    """检查密钥能否放进请求头。

    Args:
        key: 密钥。
        kind: 模型服务的种类。
        environment: 环境变量。

    Returns:
        格式有效，长度足以安全遮盖，且没有设置会改写请求头的环境变量时为 True。
    """
    printable = all(33 <= ord(character) <= 126 for character in key)
    overridden = environment.get(provider_kind_traits(kind).custom_headers_env)
    return printable and MIN_LENGTH <= len(key) <= _MAX_KEY_BYTES and not overridden


def diagnose_configuration(
    snapshot: ProductConfigSnapshot,
    selection: ProfileSelection,
    *,
    dependency_finder: DependencyFinder = importlib.util.find_spec,
    environment: Mapping[str, str] | None = None,
) -> ConfigurationDiagnosticReport:
    """检查主模型与备用模型能否使用，不访问网络。

    Args:
        snapshot: 产品配置。
        selection: 主模型与备用模型。
        dependency_finder: 查找 Python 模块的函数。
        environment: 环境变量；None 表示当前进程的。

    Returns:
        各项检查的结果。
    """
    config, environ = snapshot.config, os.environ if environment is None else environment
    profiles = {item.profile_id: item for item in config.profiles}
    providers = {item.provider_id: item for item in config.providers}
    secrets = secret_values(config, environ)
    results: dict[tuple[DiagnosticScope, str, str], bool] = {
        ("config", "product", "config_contract_valid"): True
    }
    required = profiles[selection.selected_profile].required_capabilities
    for profile_id in selection.profile_chain:
        profile = profiles[profile_id]
        provider = providers[profile.provider_id]
        module = provider_kind_traits(provider.kind).sdk_module
        key = secrets.get(provider.credential.name, "")
        results |= {
            ("profile", profile_id, "config_capabilities_satisfied"): (
                profile.capabilities.satisfies(required)
            ),
            ("dependency", provider.provider_id, "config_dependency_available"): (
                dependency_finder(module) is not None
            ),
            ("secret", provider.credential.name, "config_secret_version_available"): bool(key),
            ("provider", provider.provider_id, "config_provider_auth_usable"): (
                bool(key) and is_usable_key(key, provider.kind, environ)
            ),
        }
    checks = tuple(
        ConfigurationDiagnostic(
            scope=scope, subject_id=subject, code=code, status="passed" if passed else "failed"
        )
        for (scope, subject, code), passed in sorted(results.items())
    )
    return _report(snapshot, selection, checks)


def _report(
    snapshot: ProductConfigSnapshot,
    selection: ProfileSelection,
    checks: tuple[ConfigurationDiagnostic, ...],
) -> ConfigurationDiagnosticReport:
    """汇总检查结果。

    Args:
        snapshot: 产品配置。
        selection: 主模型与备用模型。
        checks: 各项检查。

    Returns:
        报告。
    """
    candidate = ConfigurationDiagnosticReport.model_construct(
        config_sha256=snapshot.config_sha256,
        selection_sha256=selection.selection_sha256,
        selected_profile=selection.selected_profile,
        ready=all(item.status == "passed" for item in checks),
        checks=checks,
        generated_at=utc_now(),
        report_sha256="0" * 64,
    )
    return ConfigurationDiagnosticReport(
        **candidate.model_dump(exclude={"report_sha256"}),
        report_sha256=diagnostic_report_digest(candidate),
    )
