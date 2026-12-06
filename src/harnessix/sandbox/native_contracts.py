"""原生进程沙箱（ADR 0111）：探测结果与单次装配的沙箱策略合同。"""

from __future__ import annotations

import posixpath
from typing import Literal, Self

from pydantic import Field, model_validator

from harnessix.execution.contracts import canonical_digest
from harnessix.sandbox.contracts import SandboxContract
from harnessix.tools.contracts import Revision

# 原生沙箱后端：`seatbelt`是macOS的`sandbox-exec`，`bubblewrap`是Linux的`bwrap`（ADR 0111第2.1节）。
NativeSandboxBackend = Literal["seatbelt", "bubblewrap"]
# 探测时识别的宿主平台：`macos`、`linux`，以及没有原生沙箱后端的`other`（含Windows）。
NativeSandboxPlatform = Literal["macos", "linux", "other"]
# 工作区模式（ADR 0112）：`read_write`时命令可以写工作区（`.git`除外），`read_only`时工作区只读。
NativeWorkspaceMode = Literal["read_only", "read_write"]
# 保证清单的条目（ADR 0111第2.7节）；每个后端实际生效的条目见`NATIVE_GUARANTEES`。
# - `credential_paths_denied`：凭据、命令历史与Harnessix状态拒读；
# - `writes_confined`：写入只限工作区、私有临时与缓存目录、`write_roots`；
# - `git_metadata_read_only`：可写范围内的`.git`只读；
# - `workspace_env_files_denied`：`.env`、`.env.*`一律拒读（Seatbelt，按文件名匹配，不限位置）；
# - `workspace_env_files_masked_at_start`：工作区内启动前已存在且被查到的`.env*`
#   被遮盖（bubblewrap）；
# - `external_network_blocked`：不能直接访问外网；
# - `host_loopback_isolated`：命令的回环网络是私有的，碰不到宿主上的服务（bubblewrap）；
# - `configured_proxy_ports_blocked`：已配置的本机代理端口被拦截（Seatbelt）；
# - `host_unix_sockets_blocked`：只能连接私有临时目录内的Unix套接字（Seatbelt）；
# - `common_host_unix_sockets_hidden`：`/run`、`/tmp`等常见位置的宿主套接字被私有目录遮盖
#   （bubblewrap）；
# - `harnessix_process_isolated`：看不见、不能向Harnessix进程发信号或读取其信息；
# - `descendants_terminated`：命令结束时PID命名空间内的全部后代一并终止（bubblewrap）；
# - `process_group_terminated`：命令结束时终止其进程组（Seatbelt；`setsid`脱离者不清理）。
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
# 探测原因码的格式：小写字母开头，后接小写字母、数字、`_`、`.`、`-`，总长 1 到 128 个字符。
# 可用时固定为`verified`，不可用时是失败原因（例如`bubblewrap_not_installed`）。
_REASON_CODE = r"^[a-z][a-z0-9_.-]{0,127}$"
# 合同里每条路径的UTF-8字节上限。
_MAX_PATH_BYTES = 4096


def native_backend_for_platform(platform: NativeSandboxPlatform) -> NativeSandboxBackend | None:
    """返回该平台唯一对应的原生沙箱后端：macOS是Seatbelt，Linux是bubblewrap，其余平台为None。

    Args:
        platform: 探测识别的宿主平台。

    Returns:
        `seatbelt`、`bubblewrap`，或`None`（该平台没有原生沙箱）。
    """
    return _PLATFORM_BACKEND[platform]


def canonical_absolute_path_problem(path: str) -> str | None:
    """检查路径是否是规范的绝对路径。

    规范的含义：以单个`/`开头；没有`.`、`..`段，没有重复或结尾的斜杠（`posixpath.normpath`
    不改变它）；不含NUL、回车与换行；UTF-8编码不超过 4096 字节。策略的包含判断（`path_within`）
    按字符串前缀进行，只有规范路径才能保证“字符串前缀相同”等价于“位于目录之内”；
    控制字符会破坏后端规则文本。

    Args:
        path: 要检查的路径；不是`str`时也判为不规范。

    Returns:
        不规范时返回固定的问题说明，规范时返回`None`。
    """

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
    """判断`path`是否等于`root`或位于`root`之下；两者必须都是规范绝对路径。

    比较带上分隔符（`root`加`/`作为前缀），因此`/a/b`不会被误判为位于`/a/bc`之内。

    Args:
        path: 被判断的路径。
        root: 目录路径；`/`包含一切路径。

    Returns:
        相等、`root`是`/`、或`path`以`root/`开头时返回真，否则返回假。
    """

    return path == root or root == "/" or path.startswith(root + "/")


# 由`native_probe.probe_native_sandbox`产生。产品配置据它决定原生沙箱Profile是否可用，
# 每条命令启动前再按`executable_identity`复核后端文件没有变化。
# 不变量：后端与平台对应；可用时原因码是verified，并带完整身份与该后端的保证清单；不可用时
# 不带保证项；可执行文件路径规范；摘要与内容一致。
class HostSandboxProbeV2(SandboxContract):
    """一次探测的结果：后端是否可用、身份、原因码与实际生效的保证项。"""

    # 合同版本，固定为`harnessix.host-sandbox-probe/v2`；v1合同保持不变（ADR 0111第2.7节）。
    spec_version: Literal["harnessix.host-sandbox-probe/v2"] = "harnessix.host-sandbox-probe/v2"
    # 探测时识别的宿主平台。
    platform: NativeSandboxPlatform
    # 该平台对应的后端；`other`平台为`None`。
    backend: NativeSandboxBackend | None
    # 后端是否通过全部检查（可执行文件存在、版本可读、预检运行成功）。
    available: bool
    # 后端可执行文件的规范绝对路径；找不到时为`None`。
    executable: str | None = None
    # 后端可执行文件的身份摘要（`capabilities.executable_identity_digest`），每条命令启动前复核；
    # 未能读取时为`None`。
    executable_identity: Revision | None = None
    # 后端报告的版本文本，1 到 128 个字符；未能读取时为`None`。
    backend_version: str | None = Field(default=None, min_length=1, max_length=128)
    # 可用时为`verified`，不可用时是失败原因码。
    reason_code: str = Field(pattern=_REASON_CODE)
    # 可用时恰好是该后端的`NATIVE_GUARANTEES`；不可用时为空。
    guarantees: tuple[NativeGuarantee, ...] = ()
    # 除本字段以外全部内容的规范摘要（`host_sandbox_probe_v2_digest`）。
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

    可用的探测必须同时带可执行文件路径、文件身份与后端版本，原因码是`verified`，
    并且保证项恰好是该后端的完整清单（`NATIVE_GUARANTEES`），不能多也不能少；
    不可用的探测不能带任何保证项，原因码也不能是`verified`，
    否则读取方可能把一个没有通过验证的后端当作可用。

    Args:
        probe: 待校验的探测结果（字段已通过类型校验）。

    Raises:
        ValueError: 可用探测缺少身份、原因码不是`verified`或保证清单不完整；
            不可用探测声明了保证项或`verified`原因码。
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
    """重算探测结果的内容摘要（不含`digest`字段本身）。

    Args:
        probe: 探测结果。

    Returns:
        按JSON模式导出、排除`digest`后的规范摘要（`execution.contracts.canonical_digest`）。

    Raises:
        PydanticSerializationError: 导出时出现序列化警告（`warnings="error"`）。
    """
    return canonical_digest(probe.model_dump(mode="json", exclude={"digest"}, warnings="error"))


# 由`native_policy.build_native_sandbox_policy`从本机事实推导；`seatbelt.py`与`bubblewrap.py`
# 各自把它翻译成后端参数。
# 不变量：全部路径是规范绝对路径，四个路径集合各自去重并升序；可写目录包含两个私有目录，
# 读写模式下还包含工作区，只读模式下不含；可写目录不能是根目录、HOME或HOME的上级，
# 也不能落在拒读路径之内；只读可见目录都严格位于某条拒读路径之内、里面没有别的拒读路径；
# 拦截端口只用于Seatbelt；
# 摘要与内容一致。
class NativeSandboxPolicy(SandboxContract):
    """一个工作区、一个后端的完整文件与网络边界；后端只把它翻译成各自的参数。

    读：整机可读，denied_paths优先，其中read_only_visible_paths列出的目录例外、保持可读；
    写：只限writable_roots，read_only_roots优先于写，denied_paths之内（含例外目录）一律不可写。
    """

    # 合同版本，固定为`harnessix.native-sandbox-policy/v1`。
    spec_version: Literal["harnessix.native-sandbox-policy/v1"] = (
        "harnessix.native-sandbox-policy/v1"
    )
    # 把本策略翻译成参数的后端。
    backend: NativeSandboxBackend
    # 真实HOME目录；整机可读，HOME及其上级不能可写。
    home: str
    # 工作区根目录（已解析符号链接）。
    workspace: str
    # 工作区模式；决定工作区是否在`writable_roots`里。
    workspace_mode: NativeWorkspaceMode
    # 按工作区隔离的私有临时目录与缓存目录；沙箱内命令的TMPDIR与各类缓存变量指向它们。
    private_tmp: str
    # 私有缓存目录（按工作区隔离、跨会话保留）。
    private_cache: str
    # 可写目录，2 到 16 项、去重升序：至少含两个私有目录，读写模式下还含工作区。
    writable_roots: tuple[str, ...] = Field(min_length=2, max_length=16)
    # 必须保持只读的路径：位于可写目录之内的Git目录，以及只读模式下的工作区。
    read_only_roots: tuple[str, ...] = Field(default=(), max_length=8)
    # 读写都拒绝的路径：凭据、命令历史、Harnessix自身的状态等。
    denied_paths: tuple[str, ...] = Field(max_length=128)
    # 拒读路径之内仍然只读可见的目录（ADR 0205），至多 4 项、去重升序；目前只有工作区的
    # `.harnessix/skills`：仓库Skill自带的脚本要能在沙箱内运行，已提交的Skill在沙箱内的Git里也
    # 不能显示为已删除。这些目录在沙箱内可读、不可写，所在拒读路径的其余内容仍然读不到。
    read_only_visible_paths: tuple[str, ...] = Field(default=(), max_length=4)
    # 是否拒绝访问工作区内的`.env`与`.env.*`文件。
    deny_workspace_env_files: bool
    # 仅Seatbelt：放行宿主回环时单独拒绝的已配置代理端口（ADR 0111第2.4节）。
    blocked_loopback_ports: tuple[int, ...] = Field(default=(), max_length=16)
    # 除本字段以外全部内容的规范摘要（`native_sandbox_policy_digest`）。
    digest: Revision

    @model_validator(mode="after")
    def consistent_policy(self) -> Self:
        """校验路径规范有序、可写范围不越界也不与拒读路径重叠、拦截端口合法，且摘要与内容一致。

        检查按固定顺序进行，第一项不满足的检查决定错误消息：路径规范且集合有序
        （`_require_canonical_policy_paths`）；可写目录的范围（`_require_bounded_writable_roots`）；
        只读可见目录位于拒读路径之内（`_require_visible_paths_inside_denied`）；
        拦截端口（`_require_valid_blocked_ports`）；摘要。
        """
        _require_canonical_policy_paths(self)
        _require_bounded_writable_roots(self)
        _require_visible_paths_inside_denied(self)
        _require_valid_blocked_ports(self.backend, self.blocked_loopback_ports)
        if self.digest != native_sandbox_policy_digest(self):
            raise ValueError("沙箱策略摘要不一致")
        return self


def _require_canonical_policy_paths(policy: NativeSandboxPolicy) -> None:
    """要求策略里的每条路径都是规范绝对路径，四个路径集合各自去重并升序。

    规范写法让后端翻译出的规则只有一种形式，也让下面基于字符串前缀的包含判断（`path_within`）成立。

    Args:
        policy: 待校验的策略。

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
        *policy.read_only_visible_paths,
    )
    if any(canonical_absolute_path_problem(path) for path in paths):
        raise ValueError("沙箱策略路径必须是规范的绝对路径")
    for values in (
        policy.writable_roots,
        policy.read_only_roots,
        policy.denied_paths,
        policy.read_only_visible_paths,
    ):
        if values != tuple(sorted(set(values))):
            raise ValueError("沙箱策略路径集合必须唯一且有序")


def _require_bounded_writable_roots(policy: NativeSandboxPolicy) -> None:
    """要求可写目录恰好覆盖需要写的位置，并且不越出安全边界。

    规则依次是：可写目录包含两个私有目录，读写模式下还包含工作区；只读模式下工作区不在可写目录里；
    每个可写目录都不是根目录，也不是HOME或HOME的上级（否则命令能改写`~/.zshrc`、`~/.gitconfig`
    一类文件，见ADR 0111）；每个可写目录都不位于拒读路径之内（否则拒读路径之内的内容可以被改写）。

    Args:
        policy: 待校验的策略。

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


def _require_visible_paths_inside_denied(policy: NativeSandboxPolicy) -> None:
    """要求每个只读可见目录都严格位于某条拒读路径之内，并且它里面没有别的拒读路径。

    只读可见目录是拒读路径的例外，只能放开拒读路径的一部分：
    - 它不在任何拒读路径之内时没有意义；
    - 它等于某条拒读路径，或者里面还有别的拒读路径时，例外会把那条拒读路径整个放开；要放开
      一条拒读路径必须改拒读清单本身，不能借例外放开。

    Args:
        policy: 待校验的策略。

    Raises:
        ValueError: 某个只读可见目录不在任何拒读路径之内；或者它等于某条拒读路径、里面还有
            别的拒读路径。
    """
    for visible in policy.read_only_visible_paths:
        if any(path_within(denied, visible) for denied in policy.denied_paths):
            raise ValueError("只读可见目录不能等于或包含拒读路径")
        if not any(path_within(visible, denied) for denied in policy.denied_paths):
            raise ValueError("只读可见目录必须位于某条拒读路径之内")


def _require_valid_blocked_ports(
    backend: NativeSandboxBackend, blocked_loopback_ports: tuple[int, ...]
) -> None:
    """要求拦截端口只用于Seatbelt，并且去重、升序、都是 1 到 65535 之间的`int`。

    bubblewrap给命令一个私有的回环网络，宿主回环上的端口本来就不可达，所以不带拦截端口。

    Args:
        backend: 策略的后端。
        blocked_loopback_ports: 策略的拦截端口。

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
    """重算沙箱策略的内容摘要（不含`digest`字段本身）。

    Args:
        policy: 沙箱策略；可以是`model_construct`构造、尚未校验的候选。

    Returns:
        按JSON模式导出、排除`digest`后的规范摘要。

    Raises:
        PydanticSerializationError: 导出时出现序列化警告（`warnings="error"`）。
    """
    return canonical_digest(policy.model_dump(mode="json", exclude={"digest"}, warnings="error"))
