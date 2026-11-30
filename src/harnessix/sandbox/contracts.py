"""Sandbox与网络隔离：定义版本化数据合同及其跨字段一致性校验。

这里是容器Sandbox一侧的合同：网络策略与其DNS快照、资源上限、Sandbox Profile、容器命令与执行身份。
带`digest`字段的合同在校验时重算自身摘要（除`digest`外全部字段的规范JSON的SHA-256），不一致即拒绝；
因此下游只比较摘要就能确认内容没有变化。

本模块不负责：探测容器引擎（`capabilities.py`）、DNS解析与目标授权（`network.py`）、生成引擎argv
（`container.py`）；原生沙箱（Seatbelt、bubblewrap）的合同在`native_contracts.py`。
"""

from __future__ import annotations

import ipaddress
import re
from datetime import datetime
from typing import Literal, Self

from pydantic import ConfigDict, Field, model_validator

from harnessix.domain.models import ContractModel
from harnessix.execution.contracts import NetworkMode, canonical_digest
from harnessix.processes.supervision_contracts import ProcessSpec
from harnessix.tools.contracts import Revision

DestinationKind = Literal["domain", "cidr"]
# 域名规则只能用https，出口网关会核对其TLS SNI；CIDR规则可用https或tcp，都只按地址与端口放行。
DestinationProtocol = Literal["https", "tcp"]
# snapshot：每次执行把工作区写时复制为一次性可写副本挂入容器，结束即丢弃；真实工作区只读取。
WorkspaceMountMode = Literal["read_only", "read_write", "snapshot"]

# 工作区在容器内的默认挂载点；Profile取这个值时不序列化该字段。
DEFAULT_CONTAINER_WORKSPACE = "/workspace"
# 容器工作区路径的一段：只允许字母、数字、点、下划线和连字符，最长64个字符。
_CONTAINER_PATH_SEGMENT = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
# 宿主受管挂载与内核伪文件系统；工作区不能覆盖或嵌套在它们之下。
_RESERVED_CONTAINER_ROOTS = ("/tmp", "/harnessix", "/proc", "/sys", "/dev")


def container_workspace_path_problem(path: str) -> str | None:
    """返回容器内工作区路径的违规原因；合法时返回None。"""

    segments = path.split("/")[1:]
    if (
        not path.startswith("/")
        or len(path) > 256
        or not segments
        or any(
            segment in {".", ".."} or _CONTAINER_PATH_SEGMENT.fullmatch(segment) is None
            for segment in segments
        )
    ):
        return "容器工作区路径必须是规范的绝对路径"
    if any(path == root or path.startswith(root + "/") for root in _RESERVED_CONTAINER_ROOTS):
        return "容器工作区路径不能位于受管或系统保留目录"
    return None


_ENVIRONMENT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
# 受管网络、凭据与平台身份变量不能由环境预设覆盖。
_RESERVED_ENVIRONMENT = frozenset(
    {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "FTP_PROXY"}
)


def container_environment_problem(environment: tuple[tuple[str, str], ...]) -> str | None:
    """容器环境预设须按名称排序且唯一、名称合法、值为有界单行文本；返回违规原因。"""

    names = [name for name, _ in environment]
    if len(environment) > 32 or names != sorted(names) or len(set(names)) != len(names):
        return "容器环境预设必须按名称排序、唯一且不超过32项"
    for name, value in environment:
        if (
            _ENVIRONMENT_NAME.fullmatch(name) is None
            or name.upper() in _RESERVED_ENVIRONMENT
            or name.upper().startswith("HARNESSIX_")
        ):
            return "容器环境预设名称无效或为受管保留名称"
        if len(value.encode("utf-8")) > 1024 or any(char in value for char in "\0\r\n"):
            return "容器环境预设值必须是不超过1024字节的单行文本"
    return None


# 域名的一段：小写字母、数字与连字符，1至63个字符，首尾不能是连字符。
_DOMAIN_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


# 本包全部合同的基类：拒绝未知字段、实例不可变、不做隐式类型转换、不接受NaN与无穷大。
class SandboxContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


def canonical_domain(value: str) -> str:
    """返回域名的规范形式；合同校验与出口网关用“输入等于返回值”判断一个主机名是否规范。

    规范形式是IDNA编码后的小写ASCII：不带结尾的点，至少两段，每段符合`_DOMAIN_LABEL`，
    总长不超过253。IP地址字面量不是域名，必须改用CIDR规则。

    Raises:
        ValueError: 不是规范域名，或传入的是IP地址字面量。
    """
    if type(value) is not str or not value or value.endswith("."):
        raise ValueError("域名不是规范形式")
    try:
        normalized = value.encode("idna").decode("ascii").lower()
        ipaddress.ip_address(normalized)
    except ValueError:
        pass
    except UnicodeError:
        raise ValueError("域名编码无效") from None
    else:
        raise ValueError("IP地址必须使用CIDR规则")
    labels = normalized.split(".")
    if (
        len(normalized) > 253
        or len(labels) < 2
        or any(not _DOMAIN_LABEL.fullmatch(label) for label in labels)
    ):
        raise ValueError("域名不是规范形式")
    return normalized


# 一条出口放行规则：一个域名或一个CIDR网段，加协议与端口集合。写网络策略的一方构造它，
# `network.authorized_addresses`按它匹配连接目标。
# 不变量：端口唯一、升序、在1–65535内；域名规则的值必须已是规范域名且协议只能是https；
# CIDR必须写成带前缀长度的网络地址（主机位为0）。
class NetworkDestination(SandboxContract):
    kind: DestinationKind
    # 规范域名或CIDR文本，取决于kind。
    value: str = Field(min_length=1, max_length=253)
    protocol: DestinationProtocol
    ports: tuple[int, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def canonical_destination(self) -> Self:
        """校验端口集合与目标写法都是规范形式；域名规则只接受https。"""
        if self.ports != tuple(sorted(set(self.ports))) or any(
            type(port) is not int or not 1 <= port <= 65535 for port in self.ports
        ):
            raise ValueError("网络端口必须唯一有序且位于有效范围")
        if self.kind == "domain":
            if self.value != canonical_domain(self.value) or self.protocol != "https":
                raise ValueError("域名规则仅支持规范HTTPS目标")
        else:
            try:
                network = ipaddress.ip_network(self.value, strict=True)
            except ValueError:
                raise ValueError("CIDR不是规范网络") from None
            if self.value != network.with_prefixlen:
                raise ValueError("CIDR必须使用规范网络地址")
        return self


# 一类执行允许的网络出口：`none`断网，`full`不设目标限制，`limited`与`restricted`只放行列出的
# 目标（合称选择性模式）。它还没有解析DNS，经`network.resolve_network_policy`冻结为快照后才能使用。
# 不变量：目标唯一并按(kind, value, protocol, ports)升序；none/full不能带目标，选择性模式必须带；
# 只有restricted可以显式允许非公网地址。
class NetworkPolicy(SandboxContract):
    spec_version: Literal["harnessix.network-policy/v1"] = "harnessix.network-policy/v1"
    mode: NetworkMode
    destinations: tuple[NetworkDestination, ...] = Field(default=(), max_length=64)
    # 是否放行回环、私网等非公网地址（域名解析结果与IP目标都适用）。
    allow_private_addresses: bool = False
    # 快照中DNS解析结果的有效期；过期后域名目标不再被授权。
    resolution_ttl_seconds: int = Field(default=60, ge=1, le=300)

    @model_validator(mode="after")
    def policy_shape(self) -> Self:
        """校验目标有序唯一，且目标与非公网授权同网络模式相容。"""
        keys = [(item.kind, item.value, item.protocol, item.ports) for item in self.destinations]
        if keys != sorted(keys) or len(set(keys)) != len(keys):
            raise ValueError("网络目标必须唯一并按规范顺序排列")
        if self.mode in {"none", "full"} and self.destinations:
            raise ValueError("none/full网络模式不能携带选择性目标")
        if self.mode in {"limited", "restricted"} and not self.destinations:
            raise ValueError("选择性网络模式必须声明目标")
        if self.mode != "restricted" and self.allow_private_addresses:
            raise ValueError("私有地址只能在restricted模式显式授权")
        return self


# 一个域名在冻结快照时的DNS解析结果及有效期，由`network.resolve_network_policy`产生。
# 出口授权只认这里列出的地址，执行期间不再重新解析。
# 不变量：主机名是规范域名；地址去重、取压缩写法并升序；两个时间都带时区，过期晚于解析。
class NetworkResolution(SandboxContract):
    hostname: str = Field(min_length=1, max_length=253)
    addresses: tuple[str, ...] = Field(min_length=1, max_length=16)
    resolved_at: datetime
    expires_at: datetime

    @model_validator(mode="after")
    def canonical_resolution(self) -> Self:
        """校验主机名与地址是规范写法、时间带时区且有效期为正。"""
        try:
            addresses = tuple(
                sorted({ipaddress.ip_address(value).compressed for value in self.addresses})
            )
        except ValueError:
            raise ValueError("DNS解析包含非法IP地址") from None
        if (
            self.hostname != canonical_domain(self.hostname)
            or self.addresses != addresses
            or self.resolved_at.tzinfo is None
            or self.expires_at.tzinfo is None
            or self.expires_at <= self.resolved_at
        ):
            raise ValueError("DNS解析快照不规范")
        return self


# 网络策略连同其全部域名目标的DNS解析，冻结为一个带摘要的整体。它嵌入Sandbox Profile，
# 审批与执行绑定的是这份快照，而不是会随DNS变化的策略本身。
# 不变量：解析记录的主机名恰好等于策略中域名目标的升序列表，且互不重复；摘要与内容一致。
class NetworkPolicySnapshot(SandboxContract):
    spec_version: Literal["harnessix.network-policy-snapshot/v1"] = (
        "harnessix.network-policy-snapshot/v1"
    )
    policy: NetworkPolicy
    resolutions: tuple[NetworkResolution, ...] = Field(default=(), max_length=64)
    digest: Revision

    @model_validator(mode="after")
    def complete_snapshot(self) -> Self:
        """校验每个域名目标恰有一条解析记录，且摘要与内容一致。"""
        hosts = [item.hostname for item in self.resolutions]
        expected = sorted(item.value for item in self.policy.destinations if item.kind == "domain")
        if hosts != expected or len(set(hosts)) != len(hosts):
            raise ValueError("网络策略没有绑定完整且唯一的DNS解析")
        if self.digest != network_policy_snapshot_digest(self):
            raise ValueError("网络策略快照摘要不一致")
        return self


# 一个容器的资源上限；`ContainerCommandBuilder.prepare`把各项原样写成引擎参数。
class SandboxResourceLimits(SandboxContract):
    # CPU核数，可以是小数（--cpus）。
    cpus: float = Field(default=2.0, gt=0, le=32)
    # 内存上限（--memory），默认1 GiB，至少64 MiB。
    memory_bytes: int = Field(default=1024 * 1024 * 1024, ge=64 * 1024 * 1024, le=64 * 1024**3)
    # 容器内进程与线程总数上限（--pids-limit）。
    pids: int = Field(default=256, ge=16, le=4096)
    # 容器内/tmp这块tmpfs的大小，默认256 MiB。
    tmpfs_bytes: int = Field(default=256 * 1024 * 1024, ge=16 * 1024 * 1024, le=4 * 1024**3)


# 选择性网络模式下容器实际接入的出口：一个Docker内部网络，加上面唯一的出口代理。
# 由`network_isolation.attest_internal_network`核对`docker network inspect`结果后产生，
# `ContainerCommandBuilder`据它设置`--network`与代理环境变量。
# 不变量：网络名与代理地址符合受管命名，代理端口不超过65535。
class ManagedEgressBinding(SandboxContract):
    network_name: str = Field(pattern=r"^harnessix-internal-[a-z0-9]{12,64}$")
    proxy_url: str = Field(pattern=r"^http://harnessix-egress:[1-9][0-9]{0,4}$")
    # 该内部网络标签上声明的网络策略快照摘要。
    policy_digest: Revision
    # 该内部网络标签上声明的出口网关摘要（网关实现版本、策略与限额）。
    gateway_digest: Revision
    # 整份`network inspect`结果的摘要；网络有任何变化它都会不同，启动前的复核据此发现。
    internal_network_attestation: Revision

    @model_validator(mode="after")
    def valid_proxy_port(self) -> Self:
        """校验代理端口不超过65535；字段的正则只限制了位数。"""
        if int(self.proxy_url.rsplit(":", 1)[1]) > 65535:
            raise ValueError("受管出口代理端口超出有效范围")
        return self


# 一类容器执行的固定边界：镜像、工作区挂载方式、运行身份、资源上限、网络快照与环境预设。
# 由`planner.build_container_sandbox_profile`构造；Execution Plan的Sandbox绑定与容器命令都以
# `digest`引用它，`ContainerCommandBuilder.prepare`把它翻译成引擎argv。不含宿主路径与Secret。
# 不变量：镜像以`@sha256:<64位十六进制>`固定；选择性网络必须带出口网关摘要，其余模式不能带；
# 任务依赖挂载不能与read_write工作区同用；环境预设与工作区路径通过本模块的两个`*_problem`检查；
# 摘要与内容一致。
class ContainerSandboxProfile(SandboxContract):
    spec_version: Literal["harnessix.container-sandbox-profile/v1"] = (
        "harnessix.container-sandbox-profile/v1"
    )
    image: str = Field(min_length=71, max_length=512)
    workspace_mode: WorkspaceMountMode
    # 是否另挂一个宿主绑定的任务依赖目录（容器内/harnessix/deps）；为False时不序列化，
    # 旧Profile摘要不变。
    task_dependencies: bool = Field(default=False, exclude_if=lambda value: not value)
    # 默认/workspace时不序列化，旧Profile摘要不变；镜像约定其他源码路径时由宿主显式设置。
    workspace_path: str = Field(
        default=DEFAULT_CONTAINER_WORKSPACE,
        exclude_if=lambda value: value == DEFAULT_CONTAINER_WORKSPACE,
    )
    # 容器内进程的`uid:gid`；两者都不能是0，即不以root运行。
    run_as: str = Field(default="65532:65532", pattern=r"^[1-9][0-9]{0,9}:[1-9][0-9]{0,9}$")
    # 宿主固定的容器环境预设（非Secret）；为空时不序列化，旧Profile摘要不变。
    environment: tuple[tuple[str, str], ...] = Field(default=(), exclude_if=lambda value: not value)
    limits: SandboxResourceLimits = Field(default_factory=SandboxResourceLimits)
    network: NetworkPolicySnapshot
    # 选择性网络所用出口网关的摘要；none与full模式下必须为None。
    egress_gateway_digest: Revision | None = None
    digest: Revision

    @model_validator(mode="after")
    def immutable_image_and_digest(self) -> Self:
        """校验镜像固定到摘要、网关绑定与网络模式相符、挂载与环境预设合规，且摘要与内容一致。"""
        image_digest = self.image.rsplit("@", 1)[-1]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest):
            raise ValueError("容器镜像必须固定到SHA-256摘要")
        selective = self.network.policy.mode in {"limited", "restricted"}
        if selective != (self.egress_gateway_digest is not None):
            raise ValueError("选择性网络必须绑定出口网关实现")
        if self.task_dependencies and self.workspace_mode == "read_write":
            raise ValueError("任务依赖挂载必须使用只读或快照Workspace")
        problem = container_environment_problem(self.environment)
        if problem is not None:
            raise ValueError(problem)
        problem = container_workspace_path_problem(self.workspace_path)
        if problem is not None:
            raise ValueError(problem)
        if self.digest != container_sandbox_profile_digest(self):
            raise ValueError("容器Sandbox Profile摘要不一致")
        return self


# 要在容器内执行的argv，绑定到一个Sandbox Profile的摘要。由`planner.build_container_command`构造；
# argv[0]成为容器的entrypoint，其余各项是它的参数。
# 不变量：每项非空、不含NUL、是合法UTF-8；全部参数连同各自的结尾分隔符不超过65536字节；
# 摘要与内容一致。
class ContainerCommandSpec(SandboxContract):
    spec_version: Literal["harnessix.container-command/v1"] = "harnessix.container-command/v1"
    argv: tuple[str, ...] = Field(min_length=1, max_length=128)
    profile_digest: Revision
    digest: Revision

    @model_validator(mode="after")
    def command_digest(self) -> Self:
        """校验argv各项与总字节数在限内，且摘要与内容一致。"""
        try:
            size = sum(len(value.encode("utf-8")) + 1 for value in self.argv)
        except UnicodeError:
            raise ValueError("容器命令不是有效UTF-8") from None
        if any(not value or "\0" in value for value in self.argv) or size > 65536:
            raise ValueError("容器命令为空、包含NUL或超过字节上限")
        if self.digest != container_command_digest(self):
            raise ValueError("容器命令摘要不一致")
        return self


# 一次容器执行的完整身份：容器命令、进程规格（process_id、超时、输入输出上限）与拉起它的
# Process Owner能力摘要。由`planner.build_container_execution`构造。容器名取自process_id，
# `digest`写入容器标签；清理与崩溃恢复靠这两项确认查到的容器就是这一次执行。
# 不变量：进程规格是argv调用、不带终端，且argv与容器命令相同；摘要与内容一致。
class ContainerExecutionSpec(SandboxContract):
    spec_version: Literal["harnessix.container-execution/v1"] = "harnessix.container-execution/v1"
    command: ContainerCommandSpec
    # 容器内命令的进程规格；实际交给Process Owner的是把它的argv换成引擎argv后的另一份规格。
    process: ProcessSpec
    owner_capability_digest: Revision
    digest: Revision

    @model_validator(mode="after")
    def complete_execution(self) -> Self:
        """校验进程规格与容器命令是同一条非终端argv调用，且摘要与内容一致。"""
        if (
            self.process.invocation != "argv"
            or self.process.argv != self.command.argv
            or self.process.terminal != "pipe"
        ):
            raise ValueError("Container执行只能绑定相同argv的非终端Process")
        if self.digest != container_execution_digest(self):
            raise ValueError("Container执行摘要不一致")
        return self


def network_policy_snapshot_digest(snapshot: NetworkPolicySnapshot) -> str:
    """重算快照的内容摘要：策略与全部解析记录（不含`digest`字段本身）的规范JSON的SHA-256。"""
    return canonical_digest(snapshot.model_dump(mode="json", exclude={"digest"}, warnings="error"))


def container_sandbox_profile_digest(profile: ContainerSandboxProfile) -> str:
    """重算Profile的内容摘要；取默认值而不序列化的字段不参与，所以旧Profile的摘要保持不变。"""
    return canonical_digest(profile.model_dump(mode="json", exclude={"digest"}, warnings="error"))


def container_command_digest(command: ContainerCommandSpec) -> str:
    """重算容器命令的内容摘要，覆盖argv与所绑定的Profile摘要。"""
    return canonical_digest(command.model_dump(mode="json", exclude={"digest"}, warnings="error"))


def container_execution_digest(execution: ContainerExecutionSpec) -> str:
    """重算执行合同的内容摘要，覆盖命令、进程规格与Owner能力摘要；它也是容器标签里的执行身份。"""
    return canonical_digest(execution.model_dump(mode="json", exclude={"digest"}, warnings="error"))
