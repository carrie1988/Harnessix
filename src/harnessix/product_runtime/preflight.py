"""启动前的检查，只读取信息，不修改任何文件，也不访问网络。

`harnessix code doctor` 显示全部结果，启动时有任何一项必需的检查没有通过就不继续。
"""

import hashlib
import importlib.util
import os
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.product_config.action_codec import load_product_action_config
from harnessix.product_config.action_contracts import (
    ProductActionConfigSnapshot,
    ProductActionConfigV1,
)
from harnessix.product_config.codec import load_product_config
from harnessix.product_config.contracts import (
    ConfigurationDiagnosticReport,
    ProductConfigSnapshot,
    ProfileSelection,
)
from harnessix.product_config.product_contracts import (
    PreflightCategory,
    PreflightMode,
    PreflightStatus,
    ProductPreflightCheck,
    ProductPreflightReport,
)
from harnessix.product_runtime.diagnosis import (
    DependencyFinder,
    diagnose_configuration,
    secret_values,
    select_profile,
)
from harnessix.product_state.version import require_current_state
from harnessix.sandbox.containers import container_problem
from harnessix.sandbox.probe import SandboxStatus, sandbox_status

# 本机沙箱检查的编号，界面据此显示沙箱状态。
NATIVE_SANDBOX_CHECK_ID = "product_native_sandbox"
# 自行部署的模型往往使用占位密钥，太短时会与正常内容相同而被当作泄露拦截。
_MIN_SELF_HOSTED_KEY_CHARS = 16
# 启动方用它声明整个进程已经在隔离的容器中，命令可以不经沙箱与审批直接执行。只有配置文件不够：
# 同一份配置在用户的电脑上使用时必须拒绝。
_IN_CONTAINER = "HARNESSIX_EXTERNAL_BOUNDARY"
# 处理建议与原因有关的情况，其他情况使用各项检查自己的建议。
_REMEDIES: Mapping[str, str] = {
    "product_config_missing": "run_configure",
    # 文件存在但这次没有读到，不需要重新配置。
    "product_config_unavailable": "retry_config_read",
    "product_config_changed": "retry_config_read",
    "product_config_size": "retry_config_read",
    "product_config_permissions": "retry_config_read",
    "product_config_version_unsupported": "regenerate_config",
    "native_backend_platform_mismatch": "use_supported_platform",
    "seatbelt_not_installed": "use_supported_platform",
    "seatbelt_nested_unavailable": "run_outside_sandboxed_parent",
    "seatbelt_preflight_failed": "inspect_seatbelt_policy",
    "bubblewrap_not_installed": "install_bubblewrap",
    "bubblewrap_namespaces_denied": "enable_unprivileged_user_namespaces",
    "bubblewrap_preflight_failed": "inspect_bubblewrap",
    "container_unavailable": "start_container_engine",
    "container_image_unavailable": "install_pinned_container_image",
}


@dataclass(frozen=True, slots=True)
class ProductPreflightRequest:
    """检查所需的内容，路径都是绝对路径。

    Attributes:
        mode: 启动时检查，或由 doctor 命令检查。
        config_path: 产品配置文件。
        action_config_path: 执行配置文件；None 表示没有。
        profile_id: 使用哪个模型配置；None 表示默认的。
        workspace: 工作区。
        state_directory: 状态目录。
        git_executable: 命令使用的 Git；None 表示没有指定。
        require_tui: 是否需要终端界面。
        zero_config_actions: 没有执行配置时，是否按本机情况自动选择。
        store_directory: 这个工作区的状态目录；None 表示与 `state_directory` 相同。
    """

    mode: PreflightMode
    config_path: Path
    action_config_path: Path | None
    profile_id: str | None
    workspace: Path
    state_directory: Path
    git_executable: Path | None
    require_tui: bool = True
    zero_config_actions: bool = False
    store_directory: Path | None = None


class _Skipped(Exception):
    """依赖的检查没有通过，本项无法进行，或用户没有使用这项功能。"""

    def __init__(self, code: str) -> None:
        """指定原因。

        Args:
            code: 稳定的原因码。
        """
        super().__init__(code)
        self.code = code


class _Checklist:
    """逐项执行检查并记录结果。"""

    def __init__(self) -> None:
        """创建空的清单。"""
        self.checks: dict[str, ProductPreflightCheck] = {}

    def run[T](
        self,
        check_id: str,
        category: PreflightCategory,
        inspect: Callable[[], T],
        *,
        ready: str,
        remedy: str,
        required: bool = True,
    ) -> T | None:
        """执行一项检查。

        Args:
            check_id: 编号。
            category: 类别。
            inspect: 检查；没有通过时抛出 `KernelError`，无法进行时抛出 `_Skipped`。
            ready: 通过时的结果码。
            remedy: 没有通过时的处理建议。
            required: 没有通过时是否禁止启动。

        Returns:
            检查得到的内容；没有通过时为 None。
        """
        began, found = time.monotonic(), None
        status: PreflightStatus = "passed"
        code = ready
        try:
            found = inspect()
        except _Skipped as skipped:
            status, code = "skipped", skipped.code
        except KernelError as error:
            status, code = "failed", error.code
        except Exception:  # noqa: BLE001 检查本身出错也要报告，不能让 doctor 命令退出
            status, code = "failed", "product_internal_failure"
        self.checks[check_id] = ProductPreflightCheck(
            check_id=check_id,
            category=category,
            requirement="required" if required else "advisory",
            status=status,
            code=code,
            remediation_id=None if status == "passed" else _REMEDIES.get(code, remedy),
            duration_ms=int((time.monotonic() - began) * 1000),
        )
        return found


def run_product_preflight(
    request: ProductPreflightRequest,
    *,
    dependency_finder: DependencyFinder = importlib.util.find_spec,
    environment: Mapping[str, str] | None = None,
    probe: Callable[[], SandboxStatus] = sandbox_status,
) -> ProductPreflightReport:
    """执行全部检查。

    Args:
        request: 要检查的内容。
        dependency_finder: 查找 Python 模块的函数。
        environment: 环境变量；None 表示当前进程的。
        probe: 检查本机沙箱的函数。

    Returns:
        报告，检查按编号排列。
    """
    checks = _Checklist()
    environ = os.environ if environment is None else environment
    diagnostics = _check_configuration(checks, request, dependency_finder, environ)
    actions = _check_actions(checks, request, probe, environ)
    _check_locations(checks, request)
    _check_programs(checks, request, dependency_finder)
    ordered = tuple(checks.checks[check_id] for check_id in sorted(checks.checks))
    return ProductPreflightReport(
        mode=request.mode,
        platform="windows" if os.name == "nt" else "posix",
        workspace_fingerprint=workspace_fingerprint(request.workspace),
        config_sha256=diagnostics.config_sha256 if diagnostics else None,
        selected_profile=diagnostics.selected_profile if diagnostics else None,
        configuration=diagnostics,
        action_config_sha256=actions.config_sha256 if actions else None,
        checks=ordered,
        ready=all(item.status == "passed" for item in ordered if item.requirement == "required"),
        generated_at=utc_now(),
    )


def workspace_fingerprint(path: Path) -> str:
    """计算工作区的标识，不泄露路径。

    Args:
        path: 工作区。

    Returns:
        摘要。
    """
    normalized = os.path.normcase(os.path.abspath(path))
    label = b"harnessix-product-preflight-workspace/v1\x00"
    return hashlib.sha256(label + normalized.encode(errors="surrogatepass")).hexdigest()


def _check_configuration(
    checks: _Checklist,
    request: ProductPreflightRequest,
    dependency_finder: DependencyFinder,
    environ: Mapping[str, str],
) -> ConfigurationDiagnosticReport | None:
    """检查产品配置，以及主模型与备用模型能否使用。

    Args:
        checks: 清单。
        request: 要检查的内容。
        dependency_finder: 查找 Python 模块的函数。
        environ: 环境变量。

    Returns:
        模型检查的结果；配置无效时为 None。
    """
    snapshot = checks.run(
        "product_config_file",
        "config",
        lambda: load_product_config(request.config_path),
        ready="product_config_file_ready",
        remedy="migrate_or_configure",
    )
    selection = checks.run(
        "product_profile_selection",
        "profile",
        lambda: select_profile(_given(snapshot), request.profile_id),
        ready="product_profile_ready",
        remedy="select_profile",
    )
    found = None
    if snapshot and selection:
        found = diagnose_configuration(
            snapshot, selection, dependency_finder=dependency_finder, environment=environ
        )

    def require(code: str, *scopes: str) -> None:
        """要求某几类检查全部通过。

        Args:
            code: 没有通过时的原因码。
            scopes: 检查的类别。
        """
        if any(item.status != "passed" for item in _given(found).checks if item.scope in scopes):
            raise KernelError(code, "模型配置检查未通过")

    checks.run(
        "product_provider_dependencies",
        "dependency",
        lambda: require("product_dependency_missing", "dependency"),
        ready="product_provider_dependencies_ready",
        remedy="install_provider_extra",
    )
    checks.run(
        "product_provider_secrets",
        "secret",
        lambda: require("secret_unavailable", "secret", "provider"),
        ready="product_provider_secrets_ready",
        remedy="set_environment_secret",
    )
    checks.run(
        "product_self_hosted_key_length",
        "secret",
        lambda: _require_long_keys(_given(snapshot), _given(selection), environ),
        ready="product_self_hosted_key_length_ready",
        remedy="use_long_self_hosted_key",
    )
    return found


def _given[T](value: T | None) -> T:
    """取得前面检查的结果。

    Args:
        value: 结果；None 表示前面的检查没有通过。

    Returns:
        结果。

    Raises:
        _Skipped: 前面的检查没有通过。
    """
    if value is None:
        raise _Skipped("product_config_prerequisite_failed")
    return value


def _require_long_keys(
    snapshot: ProductConfigSnapshot, selection: ProfileSelection, environ: Mapping[str, str]
) -> None:
    """要求自行部署的模型使用足够长的占位密钥。

    Args:
        snapshot: 产品配置。
        selection: 主模型与备用模型。
        environ: 环境变量。
    """
    keys = secret_values(snapshot.config, environ)
    for provider in snapshot.config.providers:
        key = keys.get(provider.credential.name)
        used = provider.provider_id in selection.provider_chain and provider.pricing == "free"
        if used and key and len(key) < _MIN_SELF_HOSTED_KEY_CHARS:
            raise KernelError("self_hosted_key_too_short", "自行部署的模型的密钥太短")


def _check_actions(
    checks: _Checklist,
    request: ProductPreflightRequest,
    probe: Callable[[], SandboxStatus],
    environ: Mapping[str, str],
) -> ProductActionConfigSnapshot | None:
    """检查执行配置，以及其中要用的沙箱能否使用。

    Args:
        checks: 清单。
        request: 要检查的内容。
        probe: 检查本机沙箱的函数。
        environ: 环境变量。

    Returns:
        执行配置；无效时为 None。
    """
    path, automatic = request.action_config_path, request.zero_config_actions
    sandbox = probe()
    if automatic:
        checks.run(
            NATIVE_SANDBOX_CHECK_ID,
            "action",
            lambda: _require_sandbox(sandbox),
            ready=f"native_sandbox_{sandbox.backend}",
            remedy="inspect_action_capability",
            required=False,
        )
    actions = checks.run(
        "product_action_config_source",
        "action",
        lambda: load_product_action_config(path, zero_config=automatic, sandbox=lambda: sandbox),
        ready="product_action_config_file_ready" if path else "product_action_config_builtin",
        remedy="fix_action_config",
    )

    def require_backends() -> None:
        """要求执行配置中指定的沙箱都能使用。"""
        for profile in _given(actions).config.native_process_profiles:
            if profile.sandboxed:
                _require_sandbox(sandbox, profile.backend)
            elif profile.backend == "external_boundary" and environ.get(_IN_CONTAINER) != "1":
                raise KernelError("external_boundary_unasserted", "没有声明本进程在隔离的容器中")

    checks.run(
        "product_action_capability_catalog",
        "action",
        require_backends,
        ready="product_action_capability_catalog_ready",
        remedy="inspect_action_capabilities",
    )
    if actions and actions.config.process_profiles:
        checks.run(
            "product_container_profiles",
            "action",
            lambda: _require_containers(actions.config),
            ready="product_container_profiles_ready",
            remedy="inspect_action_capability",
            required=False,
        )
    return actions


def _require_containers(actions: ProductActionConfigV1) -> None:
    """要求执行配置中的容器都能使用。不能使用时仍然启动，执行时把容器引擎的错误告诉模型。

    Args:
        actions: 执行配置。
    """
    problems = [
        container_problem(item.container_engine, item.image) for item in actions.process_profiles
    ]
    if problem := next(filter(None, problems), None):
        raise KernelError(problem, "容器引擎或镜像不可用")


def _require_sandbox(sandbox: SandboxStatus, backend: str | None = None) -> None:
    """要求沙箱可用。

    Args:
        sandbox: 本机沙箱的状态。
        backend: 必须是哪一种；None 表示不限。
    """
    problem = sandbox.problem
    if backend not in (None, sandbox.backend):
        problem = "native_backend_platform_mismatch"
    if problem:
        raise KernelError(problem, "本机沙箱不可用")


def _check_locations(checks: _Checklist, request: ProductPreflightRequest) -> None:
    """检查工作区与状态目录。

    Args:
        checks: 清单。
        request: 要检查的内容。
    """
    store = request.store_directory or request.state_directory
    workspace = checks.run(
        "product_workspace_binding",
        "workspace",
        lambda: _require_workspace(request),
        ready="product_workspace_ready",
        remedy="inspect_workspace",
    )

    def require_layout() -> None:
        """要求状态目录与工作区互不包含。"""
        if workspace is None:
            raise _Skipped("product_workspace_prerequisite_failed")
        state = request.state_directory.resolve()
        if state.is_relative_to(workspace) or workspace.is_relative_to(state):
            raise KernelError("product_state_overlap", "产品状态目录不能与Workspace互相包含")

    def require_private() -> None:
        """要求状态目录只有当前用户能访问。"""
        for directory in {request.state_directory, store}:
            if directory.is_symlink() or not directory.exists() or os.name == "nt":
                continue
            info = directory.stat()
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                raise KernelError("product_state_not_private", "产品状态目录对其他用户开放")

    for check_id, inspect, ready, remedy in (
        (
            "product_state_layout",
            require_layout,
            "product_state_layout_ready",
            "choose_state_directory",
        ),
        (
            "product_state_private",
            require_private,
            "product_state_private_ready",
            "use_private_state_directory",
        ),
        (
            "product_state_format",
            lambda: require_current_state(store),
            "product_state_format_current",
            "export_and_delete_old_state",
        ),
    ):
        checks.run(check_id, "state", inspect, ready=ready, remedy=remedy)


def _require_workspace(request: ProductPreflightRequest) -> Path:
    """要求工作区是可以读取的目录，并且不包含配置文件：模型可以修改工作区中的文件。

    Args:
        request: 要检查的内容。

    Returns:
        解析后的工作区。
    """
    root = request.workspace.resolve()
    if not root.is_dir() or not os.access(root, os.R_OK | os.X_OK):
        raise KernelError("product_workspace_invalid", "产品Workspace不可用")
    if request.config_path.resolve().is_relative_to(root):
        raise KernelError("product_config_overlap", "产品配置文件不能位于Workspace内")
    actions = request.action_config_path
    if actions and actions.resolve().is_relative_to(root):
        raise KernelError(
            "product_action_config_overlap", "Product Action配置文件不能位于Workspace内"
        )
    return root


def _check_programs(
    checks: _Checklist, request: ProductPreflightRequest, dependency_finder: DependencyFinder
) -> None:
    """检查终端界面的依赖，以及用户指定的 Git。

    Args:
        checks: 清单。
        request: 要检查的内容。
        dependency_finder: 查找 Python 模块的函数。
    """

    def require_tui() -> None:
        """要求安装了终端界面的依赖。"""
        if dependency_finder("textual") is None:
            if not request.require_tui:
                raise _Skipped("tui_dependency_missing")
            raise KernelError("tui_dependency_missing", "没有安装终端界面的依赖")

    def require_git() -> None:
        """要求用户指定的 Git 是可以执行的文件。"""
        git = request.git_executable
        if git is None:
            raise _Skipped("product_git_not_configured")
        if not git.is_file() or not os.access(git, os.X_OK):
            raise KernelError("product_git_invalid", "Git可执行文件不可用")

    checks.run(
        "product_tui_dependency",
        "tui",
        require_tui,
        ready="product_tui_dependency_ready",
        remedy="install_tui_extra",
        required=request.require_tui,
    )
    checks.run(
        "product_git_binding",
        "git",
        require_git,
        ready="product_git_binding_ready",
        remedy="omit_or_install_git",
        required=request.git_executable is not None,
    )
