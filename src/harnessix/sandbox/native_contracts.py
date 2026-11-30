"""原生进程沙箱（ADR 0111）：探测结果与单次装配的沙箱策略合同。"""

from __future__ import annotations

import posixpath
from typing import Literal, Self

from pydantic import Field, model_validator

from harnessix.execution.contracts import canonical_digest
from harnessix.sandbox.contracts import SandboxContract
from harnessix.tools.contracts import Revision

NativeSandboxBackend = Literal["seatbelt", "bubblewrap"]
NativeSandboxPlatform = Literal["macos", "linux", "other"]
NativeWorkspaceMode = Literal["read_only", "read_write"]
# 保证清单的条目；每个后端实际生效的条目见 NATIVE_GUARANTEES。
NativeGuarantee = Literal[
    "credential_paths_denied",
    "writes_confined",
    "git_metadata_read_only",
    "workspace_env_files_denied",
    "workspace_env_files_masked_at_start",
    "external_network_blocked",
    "host_loopback_isolated",
    "configured_proxy_ports_blocked",
    "host_unix_sockets_blocked",
    "common_host_unix_sockets_hidden",
    "harnessix_process_isolated",
    "descendants_terminated",
    "process_group_terminated",
]

# 每个后端在探测通过后声明的保证清单，按字母序排列；可用的`HostSandboxProbeV2`必须带的正是
# 对应后端的这一份。
NATIVE_GUARANTEES: dict[NativeSandboxBackend, tuple[NativeGuarantee, ...]] = {
    "seatbelt": (
        "configured_proxy_ports_blocked",
        "credential_paths_denied",
        "external_network_blocked",
        "git_metadata_read_only",
        "harnessix_process_isolated",
        "host_unix_sockets_blocked",
        "process_group_terminated",
        "workspace_env_files_denied",
        "writes_confined",
    ),
    "bubblewrap": (
        "common_host_unix_sockets_hidden",
        "credential_paths_denied",
        "descendants_terminated",
        "external_network_blocked",
        "git_metadata_read_only",
        "harnessix_process_isolated",
        "host_loopback_isolated",
        "workspace_env_files_masked_at_start",
        "writes_confined",
    ),
}
# 每个平台唯一对应的后端；其余平台没有原生沙箱。
_PLATFORM_BACKEND: dict[NativeSandboxPlatform, NativeSandboxBackend | None] = {
    "macos": "seatbelt",
    "linux": "bubblewrap",
    "other": None,
}
_REASON_CODE = r"^[a-z][a-z0-9_.-]{0,127}$"
# 合同里每条路径的UTF-8字节上限。
_MAX_PATH_BYTES = 4096


def native_backend_for_platform(platform: NativeSandboxPlatform) -> NativeSandboxBackend | None:
    """返回该平台唯一对应的原生沙箱后端：macOS是Seatbelt，Linux是bubblewrap，其余平台为None。"""
    return _PLATFORM_BACKEND[platform]


def canonical_absolute_path_problem(path: str) -> str | None:
    """路径必须是规范绝对路径：无`.`/`..`段、无重复或结尾斜杠、无NUL或换行。"""

    if (
        type(path) is not str
        or not path.startswith("/")
        or len(path.encode("utf-8", "surrogatepass")) > _MAX_PATH_BYTES
        or any(char in path for char in "\0\r\n")
        or posixpath.normpath(path) != path
        or path.startswith("//")
    ):
        return "沙箱路径必须是规范的绝对路径"
    return None


def path_within(path: str, root: str) -> bool:
    """path等于root或位于root之下（两者均为规范绝对路径）。"""

    return path == root or root == "/" or path.startswith(root + "/")


# 由`native_probe.probe_native_sandbox`产生。产品配置据它决定原生沙箱Profile是否可用，
# 每条命令启动前再按`executable_identity`复核后端文件没有变化。
# 不变量：后端与平台对应；可用时原因码是verified，并带完整身份与该后端的保证清单；不可用时
# 不带保证项；可执行文件路径规范；摘要与内容一致。
class HostSandboxProbeV2(SandboxContract):
    """一次探测的结果：后端是否可用、身份、原因码与实际生效的保证项。"""

    spec_version: Literal["harnessix.host-sandbox-probe/v2"] = "harnessix.host-sandbox-probe/v2"
    platform: NativeSandboxPlatform
    backend: NativeSandboxBackend | None
    available: bool
    executable: str | None = None
    executable_identity: Revision | None = None
    backend_version: str | None = Field(default=None, min_length=1, max_length=128)
    reason_code: str = Field(pattern=_REASON_CODE)
    guarantees: tuple[NativeGuarantee, ...] = ()
    digest: Revision

    @model_validator(mode="after")
    def consistent_probe(self) -> Self:
        """校验后端与平台对应、可用性同身份和保证清单相符，且摘要与内容一致。"""
        if self.backend != native_backend_for_platform(self.platform):
            raise ValueError("沙箱后端与平台不一致")
        _require_availability_claims(self)
        if self.executable is not None and canonical_absolute_path_problem(self.executable):
            raise ValueError("沙箱可执行文件路径不规范")
        if self.digest != host_sandbox_probe_v2_digest(self):
            raise ValueError("沙箱探测摘要不一致")
        return self


def _require_availability_claims(probe: HostSandboxProbeV2) -> None:
    """要求探测结果的可用性声明与它给出的身份、原因码和保证项相符。

    可用的探测必须同时带可执行文件路径、文件身份与后端版本，原因码是`verified`，并且保证项
    恰好是该后端的完整清单（`NATIVE_GUARANTEES`），不能多也不能少；不可用的探测不能带任何保证项，
    原因码也不能是`verified`，否则读取方可能把一个没有通过验证的后端当作可用。

    Raises:
        ValueError: 可用探测缺少身份、原因码不是`verified`或保证清单不完整；不可用探测声明了
            保证项或`verified`原因码。
    """
    is_identified = (
        probe.executable is not None
        and probe.executable_identity is not None
        and probe.backend_version is not None
    )
    if probe.available:
        if (
            not is_identified
            or probe.reason_code != "verified"
            or probe.backend is None
            or probe.guarantees != NATIVE_GUARANTEES[probe.backend]
        ):
            raise ValueError("可用的沙箱探测必须带完整身份与该后端的保证清单")
    elif probe.guarantees or probe.reason_code == "verified":
        raise ValueError("不可用的沙箱探测不能声明保证项")


def host_sandbox_probe_v2_digest(probe: HostSandboxProbeV2) -> str:
    """重算探测结果的内容摘要（不含`digest`字段本身）。"""
    return canonical_digest(probe.model_dump(mode="json", exclude={"digest"}, warnings="error"))


# 由`native_policy.build_native_sandbox_policy`从本机事实推导；`seatbelt.py`与`bubblewrap.py`
# 各自把它翻译成后端参数。
# 不变量：全部路径是规范绝对路径，三个路径集合各自去重并升序；可写目录包含两个私有目录，
# 读写模式下还包含工作区，只读模式下不含；可写目录不能是根目录、HOME或HOME的上级，
# 也不能落在拒读路径之内；拦截端口只用于Seatbelt；摘要与内容一致。
class NativeSandboxPolicy(SandboxContract):
    """一个工作区、一个后端的完整文件与网络边界；后端只把它翻译成各自的参数。

    读：整机可读，denied_paths优先；写：只限writable_roots，read_only_roots优先于写。
    """

    spec_version: Literal["harnessix.native-sandbox-policy/v1"] = (
        "harnessix.native-sandbox-policy/v1"
    )
    backend: NativeSandboxBackend
    home: str
    workspace: str
    workspace_mode: NativeWorkspaceMode
    # 按工作区隔离的私有临时目录与缓存目录；沙箱内命令的TMPDIR与各类缓存变量指向它们。
    private_tmp: str
    private_cache: str
    writable_roots: tuple[str, ...] = Field(min_length=2, max_length=16)
    # 必须保持只读的路径：位于可写目录之内的Git目录，以及只读模式下的工作区。
    read_only_roots: tuple[str, ...] = Field(default=(), max_length=8)
    # 读写都拒绝的路径：凭据、命令历史、Harnessix自身的状态等。
    denied_paths: tuple[str, ...] = Field(max_length=128)
    # 是否拒绝访问工作区内的`.env`与`.env.*`文件。
    deny_workspace_env_files: bool
    # 仅Seatbelt：放行宿主回环时单独拒绝的已配置代理端口（ADR 0111第2.4节）。
    blocked_loopback_ports: tuple[int, ...] = Field(default=(), max_length=16)
    digest: Revision

    @model_validator(mode="after")
    def consistent_policy(self) -> Self:
        """校验路径规范有序、可写范围不越界也不与拒读路径重叠、拦截端口合法，且摘要与内容一致。

        检查按固定顺序进行，第一项不满足的检查决定错误消息：路径规范且集合有序
        （`_require_canonical_policy_paths`）；可写目录的范围（`_require_bounded_writable_roots`）；
        拦截端口（`_require_valid_blocked_ports`）；摘要。
        """
        _require_canonical_policy_paths(self)
        _require_bounded_writable_roots(self)
        _require_valid_blocked_ports(self.backend, self.blocked_loopback_ports)
        if self.digest != native_sandbox_policy_digest(self):
            raise ValueError("沙箱策略摘要不一致")
        return self


def _require_canonical_policy_paths(policy: NativeSandboxPolicy) -> None:
    """要求策略里的每条路径都是规范绝对路径，三个路径集合各自去重并升序。

    规范写法让后端翻译出的规则只有一种形式，也让下面基于字符串前缀的包含判断（`path_within`）成立。

    Raises:
        ValueError: 某条路径不规范，或某个集合有重复、没有升序。
    """
    paths = (
        policy.home,
        policy.workspace,
        policy.private_tmp,
        policy.private_cache,
        *policy.writable_roots,
        *policy.read_only_roots,
        *policy.denied_paths,
    )
    if any(canonical_absolute_path_problem(path) for path in paths):
        raise ValueError("沙箱策略路径必须是规范的绝对路径")
    for values in (policy.writable_roots, policy.read_only_roots, policy.denied_paths):
        if values != tuple(sorted(set(values))):
            raise ValueError("沙箱策略路径集合必须唯一且有序")


def _require_bounded_writable_roots(policy: NativeSandboxPolicy) -> None:
    """要求可写目录恰好覆盖需要写的位置，并且不越出安全边界。

    规则依次是：可写目录包含两个私有目录，读写模式下还包含工作区；只读模式下工作区不在可写目录
    里；每个可写目录都不是根目录，也不是HOME或HOME的上级（否则命令能改写`~/.zshrc`、
    `~/.gitconfig`一类文件，见ADR 0111）；每个可写目录都不位于拒读路径之内（否则拒读路径之内的
    内容可以被改写）。

    Raises:
        ValueError: 违反上述任一条规则；按规则顺序报告第一条。
    """
    expected_writable = {policy.private_tmp, policy.private_cache}
    if policy.workspace_mode == "read_write":
        expected_writable.add(policy.workspace)
    if not expected_writable.issubset(policy.writable_roots):
        raise ValueError("沙箱可写目录缺少私有目录或工作区")
    if policy.workspace_mode == "read_only" and policy.workspace in policy.writable_roots:
        raise ValueError("只读工作区不能出现在可写目录中")
    for root in policy.writable_roots:
        if root == "/" or path_within(policy.home, root):
            raise ValueError("可写目录不能是根目录、HOME或HOME的上级")
        if any(path_within(root, denied) for denied in policy.denied_paths):
            raise ValueError("可写目录不能位于拒读路径之内")


def _require_valid_blocked_ports(
    backend: NativeSandboxBackend, blocked_loopback_ports: tuple[int, ...]
) -> None:
    """要求拦截端口只用于Seatbelt，并且去重、升序、都是 1 到 65535 之间的`int`。

    bubblewrap给命令一个私有的回环网络，宿主回环上的端口本来就不可达，所以不带拦截端口。

    Raises:
        ValueError: bubblewrap带了拦截端口；或端口有重复、没有升序、不是有效端口号。
    """
    if backend == "bubblewrap" and blocked_loopback_ports:
        raise ValueError("bubblewrap使用私有回环，不拦截宿主端口")
    if blocked_loopback_ports != tuple(sorted(set(blocked_loopback_ports))) or any(
        type(port) is not int or not 1 <= port <= 65535 for port in blocked_loopback_ports
    ):
        raise ValueError("拦截端口必须唯一有序且有效")


def native_sandbox_policy_digest(policy: NativeSandboxPolicy) -> str:
    """重算沙箱策略的内容摘要（不含`digest`字段本身）。"""
    return canonical_digest(policy.model_dump(mode="json", exclude={"digest"}, warnings="error"))
