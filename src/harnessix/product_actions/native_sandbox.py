"""原生沙箱Profile的证明与启动准备（ADR 0111）：探测后端、推导策略、绑定执行计划、生成argv。

与外部边界（ADR 0121）共用原生命令的工具身份与宿主执行器；本模块只负责沙箱后端特有的部分。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import (
    ExecutionCapabilityEvidenceV2,
    NetworkMode,
    SandboxBindingV2,
    canonical_digest,
)
from harnessix.execution.planner import build_capability_evidence_v2
from harnessix.processes.supervision_contracts import ProcessCapabilityProbe
from harnessix.product_config.action_contracts import ProductNativeProcessProfile
from harnessix.sandbox.bubblewrap import (
    bubblewrap_argv,
    denied_path_masks,
    hidden_runtime_roots,
    prepare_private_directories,
    workspace_env_files,
)
from harnessix.sandbox.capabilities import ProbeRunner, executable_identity_digest
from harnessix.sandbox.native_contracts import (
    HostSandboxProbeV2,
    NativeSandboxBackend,
    NativeSandboxPolicy,
)
from harnessix.sandbox.native_policy import (
    NativeSandboxFacts,
    build_native_sandbox_policy,
    darwin_user_temp_dir,
    environment_proxy_urls,
    loopback_proxy_ports,
    macos_system_proxy_urls,
    resolved_directory,
    sandbox_environment,
    workspace_git_directories,
)
from harnessix.sandbox.native_probe import native_sandbox_platform, probe_native_sandbox
from harnessix.sandbox.seatbelt import seatbelt_argv

# 实际生效位置可经环境变量改到默认目录之外，必须一并拒读（ADR 0111第2.3节）。
_CONFIGURED_STATE_VARIABLES = ("HARNESSIX_PRODUCT_CONFIG", "HARNESSIX_PRODUCT_STATE_DIRECTORY")
# bubblewrap查找工作区`.env`文件时使用的Git可执行文件，按顺序取第一个存在的；都不存在时为None。
_GIT_CANDIDATES = (Path("/usr/bin/git"), Path("/usr/local/bin/git"), Path("/opt/homebrew/bin/git"))
# 探测本机沙箱后端的函数；测试用它换掉真实探测。
SandboxProbe = Callable[[], HostSandboxProbeV2]
# macOS读取系统代理设置的命令（`scutil --proxy`）的绝对路径。
_SCUTIL = "/usr/sbin/scutil"
# 启动时两条预检命令（读取系统代理设置、Seatbelt空命令）各自的时限。
_PREFLIGHT_TIMEOUT_SECONDS = 10.0


def _run_quietly(argv: Sequence[str], timeout_seconds: float) -> subprocess.CompletedProcess[str]:
    """运行一条预检命令并收集输出；环境只有固定的PATH与LANG，不继承进程环境。

    Args:
        argv: 预检命令的完整argv。
        timeout_seconds: 时限，单位是秒；超时由`subprocess.run`抛出`TimeoutExpired`。

    Returns:
        已结束的进程结果，标准输出与标准错误按文本收集；非零退出码不抛出。
    """
    return subprocess.run(
        argv,
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout_seconds,
        env={"PATH": "/usr/bin:/bin:/usr/sbin", "LANG": "C"},
    )


@dataclass(frozen=True, slots=True)
class NativeSandboxSite:
    """沙箱所需的宿主位置；state_root未知（如无状态诊断）时只拒读默认与环境变量指定的位置。

    Attributes:
        workspace_root: Workspace根目录；沙箱内命令从这里开始运行。
        state_root: Harnessix状态目录，沙箱内必须拒读；None表示未知。
        protected_paths: 调用方另外指定的、沙箱内必须拒读的宿主位置。
    """

    workspace_root: Path
    state_root: Path | None = None
    protected_paths: tuple[Path, ...] = ()


@dataclass(frozen=True, slots=True)
class NativeSandboxBinding:
    """一次启动内固定的沙箱事实：探测结果、策略与启动所需的宿主参数。

    Attributes:
        probe: 启动时的后端探测结果，含后端可执行文件路径与身份摘要。
        policy: 推导出的沙箱策略（读写范围、拒读位置、私有目录、网络）。
        hidden_roots: bubblewrap里要隐藏的宿主运行时目录（`hidden_runtime_roots`的结果）。
        git_executable: 查找工作区`.env`文件用的Git；None表示`_GIT_CANDIDATES`都不存在。
    """

    probe: HostSandboxProbeV2
    policy: NativeSandboxPolicy
    hidden_roots: tuple[str, ...]
    git_executable: Path | None


@dataclass(frozen=True, slots=True)
class AttestedNativeSandbox:
    """沙箱后端证明成立后的结果，交给`native_process`并入原生Profile的证明。

    Attributes:
        capabilities: 执行能力证据，级别为`host_sandboxed`。
        sandbox: 写入执行计划的沙箱绑定；Seatbelt的网络如实记为`full`，bubblewrap为`none`。
        environment: 沙箱内命令得到的环境。
        binding: 每条命令启动前生成argv所需的探测结果与策略。
    """

    capabilities: ExecutionCapabilityEvidenceV2
    sandbox: SandboxBindingV2
    environment: Mapping[str, str]
    binding: NativeSandboxBinding


def workspace_sandbox_root(home: Path, workspace: Path, environ: Mapping[str, str]) -> Path:
    """计算按工作区隔离、跨会话保留的私有目录根；位于用户缓存目录，不在Harnessix状态目录内。

    目录名是“域前缀 + 工作区路径字节”的SHA-256前 32 个十六进制字符：同一工作区每次得到同一个
    目录，不同工作区互不共用。macOS上位于`~/Library/Caches`，其他平台位于`XDG_CACHE_HOME`
    （必须是绝对路径），否则`~/.cache`。

    Args:
        home: 用户主目录的真实路径。
        workspace: 工作区根目录的真实路径。
        environ: App Server的环境，只读取`XDG_CACHE_HOME`。

    Returns:
        `<缓存目录>/harnessix/sandbox/<摘要>`；本函数不创建目录。
    """

    digest = hashlib.sha256(
        b"harnessix-native-sandbox-workspace/v1\0" + os.fsencode(workspace)
    ).hexdigest()[:32]
    if native_sandbox_platform() == "macos":
        cache = home / "Library/Caches"
    else:
        configured = environ.get("XDG_CACHE_HOME", "")
        cache = Path(configured) if configured.startswith("/") else home / ".cache"
    return cache / "harnessix" / "sandbox" / digest


def attest_native_sandbox(
    profile: ProductNativeProcessProfile,
    owner_capability: ProcessCapabilityProbe,
    *,
    environ: Mapping[str, str],
    site: NativeSandboxSite,
    secret_names: Iterable[str] = (),
    probe: SandboxProbe = probe_native_sandbox,
    runner: ProbeRunner = _run_quietly,
) -> tuple[str, AttestedNativeSandbox | None]:
    """探测后端并推导策略；任何一步不成立都返回原因码，不降级为其他执行方式。

    不启动用户命令。Seatbelt后端会读取系统代理设置，并用推导出的策略运行一次空命令预检。

    步骤：
    1. 探测本机沙箱后端；后端与Profile声明的不同时返回`native_backend_platform_mismatch`，
       后端不可用时返回探测给出的原因码；
    2. 收集本机事实（`_sandbox_facts`）并推导沙箱策略；其中任一步抛出`KernelError`时返回它的
       错误码；
    3. Seatbelt后端用推导出的策略运行一次空命令，失败时返回`seatbelt_preflight_failed`；
    4. 生成沙箱内的命令环境、执行能力证据、沙箱绑定（含Profile摘要）与启动参数，返回`verified`。

    Args:
        profile: 沙箱后端的原生Profile；它声明的后端必须就是本机探测到的后端。
        owner_capability: 实际拉起进程的Process Owner的能力探测结果。
        environ: App Server的环境：HOME、缓存目录、代理与状态目录位置由它得出。
        site: 工作区根，以及必须拒读的状态目录与其他受保护位置。
        secret_names: 不得传入沙箱环境的凭据变量名。
        probe: 探测本机沙箱后端的函数，测试时替换。
        runner: 运行预检命令的函数，测试时替换。

    Returns:
        （原因码，证明）：成立时原因码是`verified`，否则证明为None。
    """

    result = probe()
    if result.backend != profile.backend:
        return "native_backend_platform_mismatch", None
    if not result.available or result.backend is None:
        return result.reason_code, None
    seatbelt = result.backend == "seatbelt"
    try:
        facts = _sandbox_facts(profile, result.backend, environ, site, runner)
        policy = build_native_sandbox_policy(facts)
    except KernelError as error:
        return error.code, None
    if seatbelt and not _seatbelt_policy_runs(policy, result, runner):
        return "seatbelt_preflight_failed", None
    # Seatbelt放行宿主回环，Harnessix不能证明断网，如实记为full（ADR 0111第2.4节）。
    network: NetworkMode = "full" if seatbelt else "none"
    environment = sandbox_environment(
        environ,
        private_tmp=facts.private_tmp,
        private_cache=facts.private_cache,
        presets=profile.environment,
        secret_names=secret_names,
        jvm_temporary_directory=seatbelt,
    )
    capabilities = _sandbox_capability_evidence(result.backend, result, network, owner_capability)
    sandbox = SandboxBindingV2(
        level="host_sandboxed",
        backend=result.backend,
        backend_version=result.backend_version or "unknown",
        network=network,
        capability_digest=capabilities.evidence_digest,
        profile_digest=canonical_digest(
            {
                "spec_version": "harnessix.native-sandbox-profile/v1",
                "profile_sha256": profile.profile_sha256,
                "policy_sha256": policy.digest,
                "probe_sha256": result.digest,
                "owner_capability_sha256": owner_capability.digest,
                "environment": dict(environment),
            }
        ),
    )
    binding = NativeSandboxBinding(
        probe=result,
        policy=policy,
        hidden_roots=hidden_runtime_roots(),
        git_executable=next((path for path in _GIT_CANDIDATES if path.is_file()), None),
    )
    return "verified", AttestedNativeSandbox(capabilities, sandbox, environment, binding)


def _sandbox_facts(
    profile: ProductNativeProcessProfile,
    backend: NativeSandboxBackend,
    environ: Mapping[str, str],
    site: NativeSandboxSite,
    runner: ProbeRunner,
) -> NativeSandboxFacts:
    """收集推导沙箱策略所需的本机事实；路径都先解析符号链接。

    事实包括：HOME与工作区的真实路径；按工作区隔离的私有`tmp`与`cache`目录
    （`workspace_sandbox_root`）；工作区里的Git目录；Profile声明的可写目录（Seatbelt再加用户临时
    目录，见`_seatbelt_user_temp`）；必须拒读的受保护位置；Seatbelt下还要封锁的本机代理端口
    （读取系统代理设置时会运行`runner`）。

    Args:
        profile: 沙箱后端的原生Profile，提供工作区模式、可写目录与`.env`设置。
        backend: 探测到的后端。
        environ: App Server的环境。
        site: 工作区根与受保护位置。
        runner: 运行预检命令的函数。

    Returns:
        推导沙箱策略的输入事实。

    Raises:
        KernelError: 某个目录无法解析或不安全，以及收集事实的其他错误。
    """
    seatbelt = backend == "seatbelt"
    home = resolved_directory(environ.get("HOME") or Path.home())
    workspace = resolved_directory(site.workspace_root)
    root = workspace_sandbox_root(home, workspace, environ)
    protected = _protected_paths(site, environ)
    return NativeSandboxFacts(
        backend=backend,
        home=home,
        workspace=workspace,
        workspace_mode=profile.workspace_mode,
        private_tmp=root / "tmp",
        private_cache=root / "cache",
        git_directories=workspace_git_directories(workspace),
        write_roots=(
            *(resolved_directory(item) for item in profile.write_roots),
            *_seatbelt_user_temp(seatbelt, (home, workspace, *protected)),
        ),
        protected_paths=protected,
        allow_workspace_env_files=profile.allow_workspace_env_files,
        blocked_loopback_ports=configured_proxy_ports(environ, runner) if seatbelt else (),
    )


def _sandbox_capability_evidence(
    backend: NativeSandboxBackend,
    result: HostSandboxProbeV2,
    network: NetworkMode,
    owner_capability: ProcessCapabilityProbe,
) -> ExecutionCapabilityEvidenceV2:
    """构造沙箱后端的执行能力证据：级别`host_sandboxed`，不支持PTY与后台进程，支持进程树。

    Args:
        backend: 探测到的后端，作为证据里的Provider。
        result: 后端探测结果，提供版本（缺失时记为`unknown`）。
        network: 网络模式：Seatbelt为`full`，bubblewrap为`none`。
        owner_capability: 实际拉起进程的Process Owner的能力探测结果。

    Returns:
        执行能力证据。
    """
    return build_capability_evidence_v2(
        platform="posix",
        provider=backend,
        provider_version=result.backend_version or "unknown",
        sandbox_levels=("host_sandboxed",),
        network_modes=(network,),
        supports_pty=False,
        supports_background=False,
        supports_process_tree=True,
        # 启动绑定要求它等于实际拉起进程的POSIX Owner能力；沙箱探测摘要计入profile_digest。
        provider_evidence_digest=owner_capability.digest,
    )


def prepare_sandboxed_argv(
    binding: NativeSandboxBinding, command: tuple[str, ...]
) -> tuple[str, ...]:
    """启动前复核后端身份、清空私有TMPDIR并生成argv；bubblewrap另需查找并遮盖`.env`。

    每条命令启动前调用一次。

    Args:
        binding: 启动时固定的探测结果与策略。
        command: 要在沙箱里运行的argv（Shell、固定参数与命令正文）。

    Returns:
        以沙箱启动器开头的完整argv。

    Raises:
        KernelError: `sandbox_backend_changed`，沙箱后端的可执行文件缺失或与启动时不是同一个；
            以及准备私有目录、生成策略argv的错误。
    """

    probe = binding.probe
    if probe.executable is None or probe.executable_identity is None:
        raise KernelError("sandbox_backend_changed", "沙箱后端身份缺失")
    try:
        identity = executable_identity_digest(Path(probe.executable))
    except (OSError, ValueError):
        raise KernelError("sandbox_backend_changed", "沙箱后端可执行文件已不可用") from None
    if identity != probe.executable_identity:
        raise KernelError("sandbox_backend_changed", "沙箱后端可执行文件已变化")
    policy = binding.policy
    prepare_private_directories(policy)
    if policy.backend == "seatbelt":
        return seatbelt_argv(policy, command=command, executable=probe.executable)
    env_files = (
        workspace_env_files(Path(policy.workspace), git=binding.git_executable)
        if policy.deny_workspace_env_files
        else ()
    )
    return bubblewrap_argv(
        policy,
        executable=probe.executable,
        command=command,
        masks=denied_path_masks(policy),
        env_files=env_files,
        hidden_roots=binding.hidden_roots,
    )


def configured_proxy_ports(environ: Mapping[str, str], runner: ProbeRunner) -> tuple[int, ...]:
    """收集App Server环境与macOS系统设置中指向本机回环的代理端口（ADR 0111第2.4节）。

    Seatbelt放行宿主回环，这些端口要在策略里单独封锁，防止沙箱内命令经本机代理联网。
    `scutil --proxy`运行失败或退出码非零时只用环境变量里的代理。

    Args:
        environ: App Server的环境，读取其中的代理变量。
        runner: 运行`scutil --proxy`的函数，时限`_PREFLIGHT_TIMEOUT_SECONDS`。

    Returns:
        指向本机回环地址的代理端口（`loopback_proxy_ports`的结果）。
    """

    urls = list(environment_proxy_urls(environ))
    try:
        completed = runner((_SCUTIL, "--proxy"), _PREFLIGHT_TIMEOUT_SECONDS)
    except (OSError, ValueError, subprocess.SubprocessError):
        completed = None
    if completed is not None and completed.returncode == 0:
        urls.extend(macos_system_proxy_urls(completed.stdout))
    return loopback_proxy_ports(urls)


def _seatbelt_policy_runs(
    policy: NativeSandboxPolicy, probe: HostSandboxProbeV2, runner: ProbeRunner
) -> bool:
    """用将要执行的同一份策略运行/usr/bin/true；系统拒绝策略时整体省略工具，而不是每条命令失败。

    Args:
        policy: 推导出的Seatbelt策略。
        probe: 后端探测结果，提供`sandbox-exec`的路径。
        runner: 运行预检命令的函数，时限`_PREFLIGHT_TIMEOUT_SECONDS`。

    Returns:
        空命令以退出码 0 结束时为真；生成argv或运行失败、超时、退出码非零时为假。
    """

    try:
        argv = seatbelt_argv(policy, command=("/usr/bin/true",), executable=probe.executable or "")
        completed = runner(argv, _PREFLIGHT_TIMEOUT_SECONDS)
    except (KernelError, OSError, ValueError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _protected_paths(site: NativeSandboxSite, environ: Mapping[str, str]) -> tuple[Path, ...]:
    """沙箱必须拒读的宿主位置：调用方指定的、状态目录，以及环境变量把配置或状态改到的位置。

    路径逐个解析链接；解析失败时保留原路径，宁可多拒读也不漏掉。只有以`/`开头的环境变量值
    才计入。

    Args:
        site: 调用方指定的受保护位置与状态目录。
        environ: App Server的环境，读取`_CONFIGURED_STATE_VARIABLES`列出的变量。

    Returns:
        受保护位置，顺序为：调用方指定的、状态目录、环境变量指定的位置。
    """
    paths = [*site.protected_paths]
    if site.state_root is not None:
        paths.append(site.state_root)
    paths.extend(
        Path(environ[name])
        for name in _CONFIGURED_STATE_VARIABLES
        if environ.get(name, "").startswith("/")
    )
    resolved = []
    for path in paths:
        try:
            resolved.append(path.resolve())
        except (OSError, RuntimeError):
            resolved.append(path)
    return tuple(resolved)


def _seatbelt_user_temp(seatbelt: bool, inside: Iterable[Path]) -> tuple[Path, ...]:
    """Seatbelt下另放行macOS给当前用户的临时目录：自带mktemp不读TMPDIR（Beta Issue #44）。

    HOME、工作区或受保护的状态目录位于其中时不放行（可写目录不能包含它们），保持此前的策略。

    Args:
        seatbelt: 后端是否为Seatbelt；为假时不放行任何目录。
        inside: 不能被可写目录包含的路径：HOME、工作区与受保护位置。

    Returns:
        要额外放行写入的目录：放行时是只含用户临时目录的一元组，否则为空元组。
    """
    found = darwin_user_temp_dir() if seatbelt else None
    if found is None or any(path.is_relative_to(found) for path in inside):
        return ()
    return (found,)
