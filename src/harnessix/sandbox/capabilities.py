"""Sandbox与网络隔离：探测并摘要宿主与Container执行能力。

探测都真实运行受信的可执行文件，再把结论冻结为带摘要的合同：容器引擎（版本、是否Rootless、
资源限制能否生效）、可执行文件身份，以及第一版宿主沙箱探测`HostSandboxProbe`。探测子进程只带
最小的PATH环境、有超时、不重试；无法证明的能力一律按不可用处理。

本模块不负责：原生沙箱的现行探测（`native_probe.py`，产出`HostSandboxProbeV2`）、核对镜像、
启动或清理容器。
"""

from __future__ import annotations

import json
import os
import platform as host_platform
import stat
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, model_validator

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import canonical_digest
from harnessix.sandbox.contracts import SandboxContract
from harnessix.tools.contracts import Revision
from harnessix.workspace.contracts import PlatformKind

# 受支持的容器引擎：`docker`或`podman`；决定`info`查询的模板与输出的解析方式。
ContainerEngineKind = Literal["docker", "podman"]
# 每条引擎探测命令的超时；超时按探测失败处理，不重试。
_CONTAINER_ENGINE_PROBE_TIMEOUT_SECONDS = 15.0
# 版本与资源探测命令的stdout上限、资源探测命令的stderr上限，以及安全能力查询的stdout上限；
# 超过时按探测失败处理。
_MAX_PROBE_STDOUT_BYTES = 4096
# 资源探测命令的stderr上限，单位字节：16384（16 KiB）。
_MAX_PROBE_STDERR_BYTES = 16384
# 安全能力查询的stdout上限，单位字节：16384（16 KiB）。
_MAX_SECURITY_STDOUT_BYTES = 16384
# `version`命令的输出模板：`<客户端版本>|<服务端版本>`。
_VERSION_TEMPLATE = "{{.Client.Version}}|{{.Server.Version}}"
# 安全能力查询的输出模板：Docker取`SecurityOptions`的JSON数组，Podman取Rootless标志。
_DOCKER_SECURITY_TEMPLATE = "{{json .SecurityOptions}}"
# Podman的安全能力查询模板，输出`true`或`false`。
_PODMAN_SECURITY_TEMPLATE = "{{.Host.Security.Rootless}}"
# 原生后端预检命令的超时；超时按预检失败处理。
_PREFLIGHT_TIMEOUT_SECONDS = 5.0
# Seatbelt预检的最小Profile：拒绝一切，只允许进程操作，足以运行`/usr/bin/true`。
_SEATBELT_PREFLIGHT_PROFILE = "(version 1)(deny default)(allow process*)"
# bubblewrap预检参数：只读绑定根目录，挂载`/dev`与`/proc`，断开网络，运行`/bin/true`。
_BUBBLEWRAP_PREFLIGHT_ARGUMENTS = (
    "--ro-bind",
    "/",
    "/",
    "--dev",
    "/dev",
    "--proc",
    "/proc",
    "--unshare-net",
    "--",
    "/bin/true",
)


# 一次容器引擎探测的结论：引擎种类、客户端与服务端版本、CLI文件身份、是否Rootless。
# 由`probe_container_engine`产生；`ContainerCommandBuilder`用它固定引擎CLI的身份与版本，
# Execution Plan的能力证明以`digest`引用它。探测失败时抛错而不产生实例，所以available恒为True。
# 不变量：摘要与内容一致。
class ContainerEngineProbe(SandboxContract):
    # 合同版本，固定为`harnessix.container-engine-probe/v1`。
    spec_version: Literal["harnessix.container-engine-probe/v1"] = (
        "harnessix.container-engine-probe/v1"
    )
    # 探测所在的宿主平台，`posix`或`windows`。
    platform: PlatformKind
    # 被探测的引擎种类。
    engine: ContainerEngineKind
    # 引擎CLI报告的客户端版本，1 到 128 个字符。
    client_version: str = Field(min_length=1, max_length=128)
    # 引擎服务端报告的版本，1 到 128 个字符；服务端不可达时探测失败，不产生实例。
    server_version: str = Field(min_length=1, max_length=128)
    # 引擎CLI文件的身份摘要，见`executable_identity_digest`。
    executable_identity: Revision
    # 恒为`True`：探测失败时抛错而不产生实例。
    available: Literal[True] = True
    # 引擎是否以Rootless模式运行（Docker的`SecurityOptions`含`rootless`，或Podman报告`true`）。
    rootless: bool
    digest: Revision

    @model_validator(mode="after")
    def self_digest(self) -> Self:
        """校验摘要与内容一致。"""
        if self.digest != container_engine_probe_digest(self):
            raise ValueError("容器引擎能力摘要不一致")
        return self


def container_engine_probe_digest(probe: ContainerEngineProbe) -> str:
    """重算引擎探测结论的内容摘要（不含`digest`字段本身）。

    Args:
        probe: 引擎探测结论；可以是尚未校验的候选。

    Returns:
        64 位小写十六进制摘要。

    Raises:
        PydanticSerializationError: 导出时出现序列化警告（`warnings="error"`）。
    """
    return canonical_digest(probe.model_dump(mode="json", exclude={"digest"}, warnings="error"))


def native_platform() -> PlatformKind:
    """按`os.name`返回当前进程所在的平台种类：`windows`或`posix`。

    Returns:
        `os.name`为`nt`时返回`windows`，为`posix`时返回`posix`。

    Raises:
        KernelError: `sandbox_platform_unsupported`，`os.name`不是这两者之一。
    """
    if os.name == "nt":
        return "windows"
    if os.name == "posix":
        return "posix"
    raise KernelError("sandbox_platform_unsupported", "当前平台不受Sandbox支持")


def executable_identity_digest(path: Path) -> str:
    """为一个可执行文件算出身份摘要，供之后复核它没有被替换或改动。

    摘要只取`stat`信息（设备号、inode、大小、修改与状态变更时间、权限位），不读文件内容：
    原地改写、换成另一个文件或改权限都会得到不同的摘要。

    Args:
        path: 可执行文件路径；符号链接按其目标取值，需要固定目标的调用方应先解析再传入。

    Returns:
        上述六项`stat`信息的规范JSON摘要，64 位小写十六进制。

    Raises:
        OSError: 文件不存在或无法访问。
        ValueError: 不是普通文件，或当前用户对它没有执行权限。
    """
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not os.access(path, os.X_OK):
        raise ValueError
    return canonical_digest(
        {
            "device": info.st_dev,
            "inode": info.st_ino,
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
            "ctime_ns": info.st_ctime_ns,
            "mode": info.st_mode,
        }
    )


# 执行一条探测命令的函数：参数是（argv，超时秒数），返回以文本捕获输出的执行结果；
# 超时时抛出`subprocess.TimeoutExpired`。缺省实现是`_run_probe`，测试用它替换真实的引擎。
ProbeRunner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]


def _run_probe(argv: Sequence[str], timeout_seconds: float) -> subprocess.CompletedProcess[str]:
    """默认的探测执行器：环境里只有系统默认PATH，调用方环境中的代理与凭据不会传给被探测的程序。

    Args:
        argv: 要运行的命令，`argv[0]`是可执行文件路径；不经shell解释。
        timeout_seconds: 超时，单位秒；超时后子进程被终止。

    Returns:
        执行结果，stdout与stderr以文本捕获；非零退出码不抛错，由调用方判断。

    Raises:
        subprocess.TimeoutExpired: 超时。
        OSError: 可执行文件无法运行。
    """
    return subprocess.run(
        argv,
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout_seconds,
        env={"PATH": os.defpath},
    )


def container_resource_probe_command(
    executable: str | Path, *, engine: ContainerEngineKind
) -> tuple[str, ...]:
    """构造资源能力查询命令：只查询资源强制所需字段，避免读取可能携带代理配置的完整`info`。

    Docker查询内存限制、CPU周期、CPU配额与进程数限制四个布尔值，输出JSON数组；Podman查询cgroup
    版本与控制器清单，输出JSON对象。

    Args:
        executable: 引擎CLI的路径（调用方已解析为绝对路径）。
        engine: 引擎种类，决定查询模板。

    Returns:
        `(<可执行文件>, "info", "--format", <模板>)`。
    """

    template = (
        "[{{json .MemoryLimit}},{{json .CPUCfsPeriod}},{{json .CPUCfsQuota}},{{json .PidsLimit}}]"
        if engine == "docker"
        else '{"version":{{json .Host.CgroupVersion}},'
        '"controllers":{{json .Host.CgroupControllers}}}'
    )
    return (str(executable), "info", "--format", template)


def verify_container_resource_support(
    engine: ContainerEngineKind,
    completed: subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes],
) -> None:
    """严格验证受信引擎报告；参数被接受不等于内核资源限制可用。

    Docker须对内存、CPU周期、CPU配额和进程数限制四项全部报告`true`；Podman须报告cgroup v2且
    控制器包含cpu、memory与pids。命令失败、输出超限或不是预期的JSON形状都视为不能证明。

    Args:
        engine: 引擎种类，决定输出的解析方式。
        completed: `container_resource_probe_command`那条命令的执行结果，文本或字节输出均可。

    Raises:
        KernelError: `sandbox_resources_unavailable`，引擎没有证明全部必需的资源限制可用；
            错误信息不带引擎的输出。
    """

    # 先核对输出类型、退出码与大小，再按引擎解析；任何一步失败都统一报不能证明。
    try:
        if type(completed.stdout) not in {str, bytes} or type(completed.stderr) not in {str, bytes}:
            raise ValueError
        output = _encode_probe_output(completed.stdout)
        errors = _encode_probe_output(completed.stderr)
        if (
            completed.returncode != 0
            or len(output) > _MAX_PROBE_STDOUT_BYTES
            or len(errors) > _MAX_PROBE_STDERR_BYTES
        ):
            raise ValueError
        report = json.loads(output.decode("utf-8"))
        if engine == "docker":
            is_supported = _docker_resources_supported(report)
        else:
            is_supported = _podman_resources_supported(report)
        if not is_supported:
            raise ValueError
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise KernelError(
            "sandbox_resources_unavailable", "容器引擎无法证明必需资源限制能力"
        ) from None


def _encode_probe_output(output: str | bytes) -> bytes:
    """把探测命令的输出统一成字节：文本按UTF-8编码，字节原样返回。

    Args:
        output: 探测命令的stdout或stderr。

    Returns:
        字节形式的输出。

    Raises:
        UnicodeEncodeError: 文本里有无法编码为UTF-8的字符。
    """
    return output.encode("utf-8") if isinstance(output, str) else output


def _docker_resources_supported(report: object) -> bool:
    """判断Docker的资源报告是否证明四项限制都可用。

    报告来自`container_resource_probe_command`的模板，必须恰好是四个`true`组成的JSON数组，
    依次对应内存限制、CPU周期、CPU配额与进程数限制；任何一项不是`true`（包括`false`与缺失）
    都视为不能证明。

    Args:
        report: 解析后的JSON值。

    Returns:
        四项都是`true`时返回真，否则返回假。
    """
    return type(report) is list and len(report) == 4 and all(item is True for item in report)


def _podman_resources_supported(value: object) -> bool:
    """判断Podman的资源报告是否证明cgroup v2且启用了cpu、memory、pids控制器。

    只接受有界的v2控制器证明，不把Rootless或宿主CPU数量当作限制能力：报告必须恰好有`version`
    与`controllers`两个键，版本是`v2`，控制器是至多 32 项、每项 1 到 64 个字符的字符串列表，
    且包含`cpu`、`memory`、`pids`。

    Args:
        value: 解析后的JSON值。

    Returns:
        满足上述全部条件时返回真，否则返回假。
    """

    if (
        type(value) is not dict
        or set(value) != {"version", "controllers"}
        or value["version"] != "v2"
    ):
        return False
    controllers = value["controllers"]
    if type(controllers) is not list or len(controllers) > 32:
        return False
    return all(type(item) is str and 1 <= len(item) <= 64 for item in controllers) and {
        "cpu",
        "memory",
        "pids",
    }.issubset(controllers)


def probe_container_engine(
    executable: str | Path,
    *,
    engine: ContainerEngineKind,
    runner: ProbeRunner = _run_probe,
) -> ContainerEngineProbe:
    """运行容器引擎CLI，证明引擎可用并返回带摘要的探测结论。

    依次执行三条只读命令，各有15秒超时且不重试：`version`取客户端与服务端版本
    （服务端不可达即失败），`info`取安全选项以判断是否Rootless，`info`取资源限制能力。

    流程：
    1. 路径必须是绝对路径，解析符号链接后记下文件身份；
    2. 运行版本与安全能力两条命令；退出码非零、输出超过上限时失败；
    3. 解析版本与Rootless标志；
    4. 运行资源能力查询并严格核对；
    5. 组装带自摘要的结论。

    Args:
        executable: 引擎CLI的绝对路径；先解析符号链接，再记录解析后文件的身份。
        engine: 引擎种类，决定`info`的查询模板与解析方式。
        runner: 执行探测命令的函数；测试用它注入假的引擎。

    Returns:
        探测结论，`digest`覆盖其余全部字段。

    Raises:
        KernelError: `sandbox_unavailable`（路径无效、命令失败或超时、响应超限或无法解析）；
            `sandbox_resources_unavailable`（资源探测命令失败，或引擎不能证明内存、CPU
            与进程数限制可用）；`sandbox_platform_unsupported`（当前平台不受支持）。
    """
    path = Path(executable)
    # 第1、2步：解析路径并记录身份，运行版本与安全能力查询。
    try:
        if not path.is_absolute():
            raise ValueError
        path = path.resolve(strict=True)
        identity = executable_identity_digest(path)
        version_command = (str(path), "version", "--format", _VERSION_TEMPLATE)
        security_template = (
            _DOCKER_SECURITY_TEMPLATE if engine == "docker" else _PODMAN_SECURITY_TEMPLATE
        )
        security_command = (str(path), "info", "--format", security_template)
        completed = runner(version_command, _CONTAINER_ENGINE_PROBE_TIMEOUT_SECONDS)
        security_completed = runner(security_command, _CONTAINER_ENGINE_PROBE_TIMEOUT_SECONDS)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise KernelError("sandbox_unavailable", "容器引擎探测失败") from None
    if (
        completed.returncode != 0
        or security_completed.returncode != 0
        or len(completed.stdout.encode("utf-8")) > _MAX_PROBE_STDOUT_BYTES
        or len(security_completed.stdout.encode("utf-8")) > _MAX_SECURITY_STDOUT_BYTES
    ):
        raise KernelError("sandbox_unavailable", "容器引擎服务不可用")
    # 第3步：解析版本与Rootless标志。
    client, server = _parse_engine_versions(completed.stdout)
    rootless = _parse_rootless(engine, security_completed.stdout)
    # 第4步：资源能力查询；命令无法运行与输出不能证明分别报告。
    try:
        resources = runner(
            container_resource_probe_command(path, engine=engine),
            _CONTAINER_ENGINE_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        raise KernelError("sandbox_resources_unavailable", "容器引擎资源能力探测失败") from None
    verify_container_resource_support(engine, resources)
    return _build_container_engine_probe(engine, client, server, identity, rootless)


def _parse_engine_versions(stdout: str) -> tuple[str, str]:
    """从`version`命令的输出`<客户端版本>|<服务端版本>`里取出两个版本号。

    服务端不可达时引擎输出的服务端版本为空，因此两段都必须非空才算引擎可用。

    Args:
        stdout: `version`命令的标准输出（首尾空白会被去掉）。

    Returns:
        （客户端版本，服务端版本）。

    Raises:
        KernelError: `sandbox_unavailable`，输出不是两段，或任一段为空。
    """
    parts = stdout.strip().split("|", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise KernelError("sandbox_unavailable", "容器引擎版本响应无效")
    client, server = parts
    return client, server


def _parse_rootless(engine: ContainerEngineKind, stdout: str) -> bool:
    """从安全能力查询的输出判断引擎是否以Rootless模式运行。

    Docker输出`SecurityOptions`的JSON字符串数组，任一项（不区分大小写）含`rootless`即为
    Rootless；Podman输出`true`或`false`（不区分大小写，忽略首尾空白）。

    Args:
        engine: 引擎种类，决定输出的解析方式。
        stdout: 安全能力查询的标准输出。

    Returns:
        以Rootless模式运行时返回真，否则返回假。

    Raises:
        KernelError: `sandbox_unavailable`，输出不是上述形状。
    """
    try:
        if engine == "docker":
            security = json.loads(stdout)
            if not isinstance(security, list) or not all(
                isinstance(item, str) for item in security
            ):
                raise ValueError
            return any("rootless" in item.casefold() for item in security)
        value = stdout.strip().casefold()
        if value not in {"true", "false"}:
            raise ValueError
        return value == "true"
    except (json.JSONDecodeError, ValueError, TypeError):
        raise KernelError("sandbox_unavailable", "容器引擎安全能力响应无效") from None


def _build_container_engine_probe(
    engine: ContainerEngineKind, client: str, server: str, identity: str, rootless: bool
) -> ContainerEngineProbe:
    """把各项探测结果冻结成带自摘要的`ContainerEngineProbe`；平台取当前进程所在平台。

    Args:
        engine: 引擎种类。
        client: 客户端版本。
        server: 服务端版本。
        identity: 引擎CLI文件的身份摘要。
        rootless: 是否Rootless。

    Returns:
        探测结论；`digest`由与合同字段相同的载荷计算，与合同的自摘要校验一致。

    Raises:
        KernelError: `sandbox_platform_unsupported`，当前平台不受支持。
        ValidationError: 版本文本超过 128 个字符等字段校验失败。
    """
    platform_kind = native_platform()
    # 摘要载荷与合同字段一一对应（不含`digest`），与合同的自摘要校验一致。
    payload = {
        "spec_version": "harnessix.container-engine-probe/v1",
        "platform": platform_kind,
        "engine": engine,
        "client_version": client,
        "server_version": server,
        "executable_identity": identity,
        "available": True,
        "rootless": rootless,
    }
    return ContainerEngineProbe(
        platform=platform_kind,
        engine=engine,
        client_version=client,
        server_version=server,
        executable_identity=identity,
        available=True,
        rootless=rootless,
        digest=canonical_digest(payload),
    )


# 第一版宿主沙箱探测结论：本机是否有通过预检的原生隔离后端（Seatbelt或bubblewrap）及其身份。
# 由`probe_host_sandbox`产生。原生沙箱现行的探测合同是`native_contracts.HostSandboxProbeV2`。
# 不变量：声明后端可用时必须同时给出后端名与后端身份，不可用时两者都为None；摘要与内容一致。
class HostSandboxProbe(SandboxContract):
    # 合同版本，固定为`harnessix.host-sandbox-probe/v1`。
    spec_version: Literal["harnessix.host-sandbox-probe/v1"] = "harnessix.host-sandbox-probe/v1"
    # 探测所在的宿主平台，`posix`或`windows`。
    platform: PlatformKind
    # 恒为`True`：依靠审批、最小环境与Process Owner的`host_guarded`执行总是可用，它不是OS强隔离。
    guarded_available: Literal[True] = True
    # 通过预检的原生后端；没有可用后端时为`None`。
    sandboxed_backend: Literal["seatbelt", "bubblewrap"] | None
    # 是否有通过预检的原生后端；必须与`sandboxed_backend`、`backend_identity`是否为`None`一致。
    sandboxed_available: bool
    # 后端可执行文件的身份摘要，见`executable_identity_digest`。
    backend_identity: Revision | None
    # 探测结论的稳定原因码，例如seatbelt_preflight_passed、native_strong_unavailable。
    reason_code: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,127}$")
    # 除本字段以外全部内容的规范摘要。
    digest: Revision

    @model_validator(mode="after")
    def self_digest(self) -> Self:
        """校验可用性声明与后端名、后端身份一致，且摘要与内容一致。"""
        if self.sandboxed_available != (self.sandboxed_backend is not None):
            raise ValueError("Host Sandbox能力声明矛盾")
        if self.sandboxed_available != (self.backend_identity is not None):
            raise ValueError("Host Sandbox身份声明矛盾")
        expected = canonical_digest(
            self.model_dump(mode="json", exclude={"digest"}, warnings="error")
        )
        if self.digest != expected:
            raise ValueError("Host Sandbox能力摘要不一致")
        return self


def probe_host_sandbox(*, runner: ProbeRunner = _run_probe) -> HostSandboxProbe:
    """探测本机是否有可用的原生隔离后端，返回第一版探测结论。

    macOS查`/usr/bin/sandbox-exec`，其余POSIX平台取`PATH`中第一个`bwrap`；
    找到后真实运行一次最小沙箱（5秒超时），退出码为0才声明后端可用。找不到、预检失败或超时不抛错，
    而是返回一份“不可用”的结论和相应原因码。Windows没有原生后端，
    原因码是`native_strong_unavailable`。

    Args:
        runner: 执行预检命令的函数；测试用它注入结果。

    Returns:
        第一版探测结论；`guarded_available`恒为真。

    Raises:
        KernelError: `sandbox_platform_unsupported`，当前平台既不是POSIX也不是Windows。
        ValidationError: 预检命令成功、但随后读取后端身份失败时，预检结论带后端名却没有身份，
            合同校验拒绝它（见`_preflight_seatbelt`中的注释）。
    """
    # 按平台选择预检：macOS是Seatbelt，其他POSIX是bubblewrap，Windows没有原生后端。
    platform_kind = native_platform()
    if platform_kind == "posix" and host_platform.system() == "Darwin":
        preflight = _preflight_seatbelt(runner)
    elif platform_kind == "posix":
        preflight = _preflight_bubblewrap(runner)
    else:
        preflight = (None, None, "native_strong_unavailable")
    backend, backend_identity, reason = preflight
    # 摘要载荷与合同字段一一对应（不含`digest`）。
    payload = {
        "spec_version": "harnessix.host-sandbox-probe/v1",
        "platform": platform_kind,
        "guarded_available": True,
        "sandboxed_backend": backend,
        "sandboxed_available": backend is not None,
        "backend_identity": backend_identity,
        "reason_code": reason,
    }
    return HostSandboxProbe(
        platform=platform_kind,
        guarded_available=True,
        sandboxed_backend=backend,
        sandboxed_available=backend is not None,
        backend_identity=backend_identity,
        reason_code=reason,
        digest=canonical_digest(payload),
    )


# 一次原生后端预检的结论：(后端名, 后端可执行文件的身份摘要, 原因码)；后端不可用时前两项为None。
_BackendPreflight = tuple[Literal["seatbelt", "bubblewrap"] | None, str | None, str]


def _preflight_seatbelt(runner: ProbeRunner) -> _BackendPreflight:
    """在macOS上用`/usr/bin/sandbox-exec`运行一次最小沙箱，退出码为 0 才声明Seatbelt可用。

    最小沙箱的Profile拒绝一切、只允许进程操作，在其中运行`/usr/bin/true`。`sandbox-exec`
    不存在或不可执行时返回`native_strong_unavailable`；预检命令失败、超时或无法运行时返回
    `seatbelt_preflight_failed`。

    Args:
        runner: 执行预检命令的函数。

    Returns:
        （后端名，后端身份摘要，原因码）：通过时为（`seatbelt`，
        身份，`seatbelt_preflight_passed`）；其他情况前两项为`None`，
        唯一例外是预检通过后取身份失败，此时为（`seatbelt`，`None`，`seatbelt_preflight_failed`）。
    """
    candidate = Path("/usr/bin/sandbox-exec")
    if not (candidate.is_file() and os.access(candidate, os.X_OK)):
        return None, None, "native_strong_unavailable"
    backend: Literal["seatbelt"] | None = None
    try:
        completed = runner(
            (str(candidate), "-p", _SEATBELT_PREFLIGHT_PROFILE, "/usr/bin/true"),
            _PREFLIGHT_TIMEOUT_SECONDS,
        )
        if completed.returncode != 0:
            return None, None, "seatbelt_preflight_failed"
        # 先记后端名再取身份，保持原有顺序：取身份失败时返回的结论带有后端名却没有身份，
        # `HostSandboxProbe`的校验会拒绝这样的结论并抛出`ValidationError`。
        backend = "seatbelt"
        return backend, executable_identity_digest(candidate), "seatbelt_preflight_passed"
    except (OSError, ValueError, subprocess.SubprocessError):
        return backend, None, "seatbelt_preflight_failed"


def _preflight_bubblewrap(runner: ProbeRunner) -> _BackendPreflight:
    """用`PATH`中第一个可执行的`bwrap`运行一次最小沙箱，退出码为 0 才声明bubblewrap可用。

    最小沙箱只读绑定根目录、挂载`/dev`与`/proc`、断开网络，在其中运行`/bin/true`。
    只预检找到的第一个`bwrap`，不再尝试后面的候选。`PATH`里没有可执行的`bwrap`
    时返回`native_strong_unavailable`；预检命令失败、超时或无法运行时返回
    `bubblewrap_preflight_failed`。后端身份取解析符号链接后的文件。

    Args:
        runner: 执行预检命令的函数。

    Returns:
        （后端名，后端身份摘要，原因码），各情况与`_preflight_seatbelt`相同，后端名为`bubblewrap`。
    """
    for directory in os.environ.get("PATH", os.defpath).split(os.pathsep):
        candidate = Path(directory) / "bwrap"
        if not (candidate.is_file() and os.access(candidate, os.X_OK)):
            continue
        backend: Literal["bubblewrap"] | None = None
        try:
            completed = runner(
                (str(candidate), *_BUBBLEWRAP_PREFLIGHT_ARGUMENTS), _PREFLIGHT_TIMEOUT_SECONDS
            )
            if completed.returncode != 0:
                return None, None, "bubblewrap_preflight_failed"
            # 与Seatbelt预检相同：先记后端名再取身份。
            backend = "bubblewrap"
            identity = executable_identity_digest(candidate.resolve())
            return backend, identity, "bubblewrap_preflight_passed"
        except (OSError, ValueError, subprocess.SubprocessError):
            return backend, None, "bubblewrap_preflight_failed"
    return None, None, "native_strong_unavailable"
