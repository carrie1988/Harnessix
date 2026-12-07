"""产品启动预检：编排配置与环境检查并生成共享只读事实报告。"""

from __future__ import annotations

import importlib.util
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from harnessix.domain.models import utc_now
from harnessix.product_config.product_contracts import (
    PreflightMode,
    PreflightPlatform,
    ProductPreflightCheck,
    ProductPreflightReport,
    product_preflight_report_digest,
)
from harnessix.product_runtime.preflight.actions import ActionPreflight, inspect_product_actions
from harnessix.product_runtime.preflight.configuration import (
    ConfigurationPreflight,
    inspect_configuration,
)
from harnessix.product_runtime.preflight.environment import (
    WorkspaceProbe,
    default_workspace_probe,
    inspect_environment,
)
from harnessix.product_runtime.preflight.state_format import check_state_format
from harnessix.product_runtime.preflight.state_privacy import check_state_privacy
from harnessix.product_runtime.preflight.support import (
    MonotonicClock,
    PreflightRecorder,
    native_platform,
    workspace_fingerprint,
)
from harnessix.product_runtime.provider_bundle import DependencyFinder
from harnessix.sandbox.native_contracts import HostSandboxProbeV2
from harnessix.sandbox.native_probe import probe_native_sandbox


@dataclass(frozen=True, slots=True)
class ProductPreflightRequest:
    """一次离线产品检查所需的全部显式路径、选择和能力要求。

    Attributes:
        mode: `startup`是启动前检查，`doctor`是用户主动诊断；只写入报告，不改变检查内容。
        config_path: 产品配置文件。
        action_config_path: Action配置文件；None时使用内置配置。
        profile_id: 要使用的模型Profile；None时用配置里的默认Profile。
        workspace: 工作区目录。
        state_directory: 产品状态目录；只检查位置与权限，不创建。
        git_executable: Git可执行文件；None时跳过Git检查。
        require_tui: 是否把TUI依赖当作必备项；无头入口传False。
        zero_config_actions: 没有Action配置文件时，是否启用零配置的命令工具。
        store_directory: 产品各Store所在的目录（`harnessix code`状态目录下的`runtime`），给出时
            检查其中已有的数据是不是由当前格式写成；None时不做这项检查。
    """

    mode: PreflightMode
    config_path: Path
    action_config_path: Path | None
    profile_id: str | None
    workspace: Path
    state_directory: Path
    git_executable: Path | None
    require_tui: bool = True
    # 用户入口未指定Action配置时请求零配置命令工具（ADR 0111第2.2节）。
    zero_config_actions: bool = False
    # 旧数据检查的目录（ADR 0200）；用户入口传状态目录下的`runtime`。`agent-server`不传：它在取得
    # 状态目录独占锁之后另行检查，并以带Store名的错误拒绝启动。
    store_directory: Path | None = None


def run_product_preflight(
    request: ProductPreflightRequest,
    *,
    dependency_finder: DependencyFinder = importlib.util.find_spec,
    environment: Mapping[str, str] | None = None,
    workspace_probe: WorkspaceProbe = default_workspace_probe,
    platform_name: str | None = None,
    monotonic_clock: MonotonicClock = time.monotonic,
    sandbox_probe: Callable[[], HostSandboxProbeV2] = probe_native_sandbox,
) -> ProductPreflightReport:
    """执行离线只读检查；预期失败转为稳定Check并继续独立检查。

    依次检查配置、Action能力、宿主环境与状态目录里已有数据的格式，汇总成一份带摘要的报告。报告的`ready`为True当且
    仅当配置诊断就绪，并且全部`required`检查都通过。报告只含稳定的标识与原因码，工作区
    以不可逆的指纹表示。

    Args:
        request: 要检查的路径与选择。
        dependency_finder: 查找Python依赖是否已安装的函数。
        environment: 读取Secret的环境映射；None时用进程环境。
        workspace_probe: 绑定工作区并返回其规范根路径的函数。
        platform_name: 覆盖宿主平台名。
        monotonic_clock: 计量各项检查耗时的时钟。
        sandbox_probe: 探测本机沙箱可用性的函数。
        （`request`之外的参数都有产品默认值，主要供测试替换。）

    Returns:
        不可变的检查报告，`report_sha256`绑定其余全部字段。

    Raises:
        KernelError: `product_tools_platform_unsupported`，宿主平台既不是POSIX也不是Windows。
    """

    platform = native_platform(platform_name)
    recorder = PreflightRecorder(monotonic_clock)
    configuration = inspect_configuration(
        request.config_path,
        request.profile_id,
        dependency_finder=dependency_finder,
        environment=environment,
        recorder=recorder,
    )
    actions = inspect_product_actions(
        request.action_config_path,
        configuration.snapshot,
        zero_config=request.zero_config_actions,
        sandbox_probe=sandbox_probe,
        platform=platform,
        environment=environment,
        recorder=recorder,
        workspace=request.workspace,
    )
    inspect_environment(
        workspace=request.workspace,
        config_path=request.config_path,
        config_loaded=configuration.snapshot is not None,
        action_config_path=request.action_config_path,
        action_config_loaded=actions.snapshot is not None,
        state_directory=request.state_directory,
        git_executable=request.git_executable,
        require_tui=request.require_tui,
        platform=platform,
        platform_name=platform_name,
        workspace_probe=workspace_probe,
        dependency_finder=dependency_finder,
        recorder=recorder,
    )
    check_state_privacy(request.state_directory, request.store_directory, recorder)
    check_state_format(request.store_directory, recorder)
    return _build_preflight_report(request, platform, configuration, actions, recorder.ordered())


def _build_preflight_report(
    request: ProductPreflightRequest,
    platform: PreflightPlatform,
    configuration: ConfigurationPreflight,
    actions: ActionPreflight,
    checks: tuple[ProductPreflightCheck, ...],
) -> ProductPreflightReport:
    """把各项检查结果汇总成带摘要的报告。

    就绪的条件：有配置诊断、诊断就绪，并且每项`required`检查都通过。配置摘要与所选Profile取自
    配置诊断，Action配置摘要取自已加载的Action配置；没有时为`None`。工作区只以指纹出现。

    Args:
        request: 本次预检的请求，提供模式与Workspace路径。
        platform: 归一化后的运行平台。
        configuration: 配置检查结果。
        actions: Action配置检查结果。
        checks: 按`check_id`升序排列的全部检查结果。

    Returns:
        已通过校验、生成时间为当前UTC时间的预检报告。
    """
    diagnostics = configuration.diagnostics
    ready = (
        diagnostics is not None
        and diagnostics.ready
        and all(item.status == "passed" for item in checks if item.requirement == "required")
    )
    candidate = ProductPreflightReport.model_construct(
        mode=request.mode,
        platform=platform,
        workspace_fingerprint=workspace_fingerprint(request.workspace),
        config_sha256=diagnostics.config_sha256 if diagnostics is not None else None,
        selected_profile=diagnostics.selected_profile if diagnostics is not None else None,
        configuration=diagnostics,
        action_config_sha256=(
            actions.snapshot.config_sha256 if actions.snapshot is not None else None
        ),
        actions=actions.capabilities,
        checks=checks,
        ready=ready,
        generated_at=utc_now(),
        report_sha256="0" * 64,
    )
    return ProductPreflightReport(
        **candidate.model_dump(exclude={"report_sha256"}),
        report_sha256=product_preflight_report_digest(candidate),
    )
