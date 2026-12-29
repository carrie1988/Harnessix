"""产品Action配置与能力报告：定义不含Secret值的版本化严格合同。"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import AwareDatetime, Field, field_validator, model_validator

from harnessix.domain.digests import Revision, digest
from harnessix.domain.profile_environment import (
    absolute_path_problem,
    container_workspace_path_problem,
    environment_problem,
    sandbox_environment_problem,
)
from harnessix.product_config.contracts import ProductConfigContract, SecretReference
from harnessix.product_config.native_shells import NATIVE_PROGRAM_PATTERN, fixed_shell

# 模型可以给容器Profile的固定命令追加什么：none什么都不能加；bounded_test_selector只能加受限的
# 相对测试选择器；shell_command由模型给出整条Shell命令（此时Profile固定的程序必须是Shell）。
SelectorPolicy = Literal["none", "bounded_test_selector", "shell_command"]
# Action配置的来源：builtin是程序内建（含零配置生成），file是用户提供的配置文件。
ProductActionConfigSource = Literal["builtin", "file"]
# 原生进程后端：外部边界（ADR 0121）、本机沙箱（ADR 0111）与逐条批准的沙箱外命令（ADR 0113）。
NativeProcessBackend = Literal["external_boundary", "seatbelt", "bubblewrap", "host"]
# 本机沙箱后端（macOS Seatbelt、Linux bubblewrap）：只有它们能强制只读工作区、额外可写
# 目录与`.env`放行这类沙箱专属设置（见`_native_scope_problem`）。
NATIVE_SANDBOX_BACKENDS = frozenset({"seatbelt", "bubblewrap"})
# 沙箱后端下命令能否写工作区（ADR 0112）。
NativeWorkspaceMode = Literal["read_only", "read_write"]

# Profile ID的格式：小写字母开头，其后是小写字母、数字、`_`或`-`，总长 1～64 个字符。
_IDENTIFIER = r"^[a-z][a-z0-9_-]{0,63}$"
# 本机镜像ID：`sha256:`加 64 位小写十六进制。
_LOCAL_IMAGE_ID = r"sha256:[0-9a-f]{64}"
# 仓库摘要：仓库名（小写字母或数字开头，1～256 个字符）加`@sha256:`与 64 位小写十六进制。
_REPOSITORY_IMAGE_DIGEST = r"[a-z0-9][a-z0-9._/-]{0,255}@sha256:[0-9a-f]{64}"
# 容器Profile允许的镜像引用：上面两种不可变引用之一；按标签引用（如`python:3.12`）不接受。
_IMAGE_REFERENCE = rf"^(?:{_LOCAL_IMAGE_ID}|{_REPOSITORY_IMAGE_DIGEST})$"
# 容器内程序路径：以`/`开头的绝对路径，只含字母、数字与`._/+:-`，不含空白与Shell元字符。
_CONTAINER_PROGRAM = r"^/[A-Za-z0-9._/+:-]+(?:/[A-Za-z0-9._+:-]+)*$"


def sealed_digest(contract: ProductConfigContract, field: str) -> str:
    """计算一份配置的摘要，不包括保存摘要的字段。

    Args:
        contract: 配置。
        field: 保存摘要的字段。

    Returns:
        摘要。
    """
    return digest(contract.model_dump(mode="json", exclude={field}, warnings="error"))


def _sealed[T: ProductConfigContract](
    contract: type[T], field: str, values: Mapping[str, Any]
) -> T:
    """创建一份带摘要的配置。

    Args:
        contract: 配置的类型。
        field: 保存摘要的字段。
        values: 其他字段的内容。

    Returns:
        通过校验的配置。
    """
    values = {**values, field: "0" * 64}
    if "environment" in values:
        values["environment"] = tuple(sorted(values["environment"]))
    draft = contract.model_construct(**values)
    return contract(**{**values, field: sealed_digest(draft, field)})


def _single_line(value: str) -> str:
    """要求Profile的文本字段是非空白的单行文本。

    Args:
        value: 版本、说明或引擎路径等文本字段的值。

    Returns:
        原样返回`value`。

    Raises:
        ValueError: 全是空白，或含NUL、回车、换行时抛出，消息`Process Profile文本必须是非空单行`。
    """
    if not value.strip() or "\x00" in value or "\r" in value or "\n" in value:
        raise ValueError("Process Profile文本必须是非空单行")
    return value


def _bounded_arguments(value: tuple[str, ...]) -> tuple[str, ...]:
    """Profile固定参数的边界：每项是非空单行字符串，不含NUL，UTF-8不超过4096字节。

    Args:
        value: Profile固定的参数列表（个数上限由字段约束另行检查）。

    Returns:
        原样返回`value`。

    Raises:
        ValueError: 任一项不是`str`、为空、UTF-8编码超过 4096 字节或含NUL、回车、换行时抛出，
            消息`Process Profile参数不符合边界`。
    """
    if any(
        type(item) is not str
        or not item
        or len(item.encode("utf-8")) > 4096
        or "\x00" in item
        or "\r" in item
        or "\n" in item
        for item in value
    ):
        raise ValueError("Process Profile参数不符合边界")
    return value


# 容器命令Profile：Action配置（`ProductActionConfigV1.process_profiles`）里的一项，随Action
# 配置文件读入、随配置快照存入状态库。启动时由`process_profile`探测，通过后成为模型可用的
# `run_profile.<id>`或`exec_command.<id>`工具。`profile_sha256`覆盖其余全部字段，取默认值
# 而不序列化的字段不影响已有Profile的摘要。类文档字符串已存在，按规则不改动。
class ProductProcessProfile(ProductConfigContract):
    """宿主持有的固定容器进程Profile；模型只能选择，不能改写执行边界。"""

    # 合同版本，固定值。
    spec_version: Literal["harnessix.product-process-profile/v1"] = (
        "harnessix.product-process-profile/v1"
    )
    # Profile ID，决定工具名的后半段；同一份Action配置内唯一。
    profile_id: str = Field(pattern=_IDENTIFIER)
    # Profile自己的版本文本（1～128 个字符的单行），写进工具说明。
    version: str = Field(min_length=1, max_length=128)
    # 给模型看的用途说明（1～500 个字符的单行），写进工具说明。
    description: str = Field(min_length=1, max_length=500)
    # 容器引擎可执行文件的宿主绝对路径（docker或podman），不经PATH查找。
    container_engine: str = Field(min_length=1, max_length=4096)
    # 镜像的不可变引用：本机镜像ID或仓库摘要（见`_IMAGE_REFERENCE`）。
    image: str = Field(pattern=_IMAGE_REFERENCE)
    # 容器内要运行的程序的绝对路径；通用命令Profile必须是固定的POSIX Shell。
    program: str = Field(pattern=_CONTAINER_PROGRAM)
    # 程序的固定参数，最多 128 项，每项的边界见`_bounded_arguments`；模型参数追加在其后。
    arguments: tuple[str, ...] = Field(default=(), max_length=128)
    # 模型可以追加什么（见`SelectorPolicy`）；默认`none`。
    selector_policy: SelectorPolicy = "none"
    # 是否为每个会话挂载跨命令保留的可写依赖目录`/harnessix/deps`；只允许通用命令Profile，
    # 且不能与凭据注入并用。默认关闭，关闭时不序列化。
    persistent_dependencies: bool = Field(default=False, exclude_if=lambda value: value is False)
    # 一次命令的时限，单位秒，1～3600，默认 300。
    timeout_seconds: int = Field(default=300, ge=1, le=3600, strict=True)
    # 一次命令保留的输出上限，单位字节，1 KiB～8 MiB，默认 1 MiB。
    max_output_bytes: int = Field(default=1_048_576, ge=1024, le=8_388_608, strict=True)
    # 容器网络方式；本版本合同只接受`none`（见`valid_profile`）。
    network_mode: Literal["none"] = "none"
    # 容器可用的CPU数，大于 0 且不超过 32，可以是小数，默认 1.0。
    cpu_limit: float = Field(default=1.0, gt=0, le=32, allow_inf_nan=False, strict=True)
    # 容器内存上限，单位字节，16 MiB～64 GiB，默认 512 MiB；探测时还要求不低于 64 MiB。
    memory_bytes: int = Field(
        default=512 * 1024 * 1024,
        ge=16 * 1024 * 1024,
        le=64 * 1024 * 1024 * 1024,
        strict=True,
    )
    # 容器内进程数上限（`pids`），1～4096，默认 128；探测时还要求不低于 16。
    process_limit: int = Field(default=128, ge=1, le=4096, strict=True)
    # 注入为同名环境变量的凭据引用（名称与版本，不含值），最多 16 项，按（名称，版本）排序且唯一。
    secret_refs: tuple[SecretReference, ...] = Field(default=(), max_length=16)
    # 显式更大的/tmp tmpfs（仍noexec、计入内存上限）；未配置时不序列化，旧Profile摘要不变。
    tmpfs_bytes: int | None = Field(
        default=None,
        ge=64 * 1024 * 1024,
        le=8 * 1024 * 1024 * 1024,
        strict=True,
        exclude_if=lambda value: value is None,
    )
    # 镜像约定的源码路径（如可编辑安装指向的目录）；未配置时挂载到/workspace且不序列化。
    workspace_path: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # snapshot：每次命令在工作区的一次性可写写时复制副本中运行，结束即丢弃；源码仍只经补丁修改。
    workspace_mode: Literal["read_only", "snapshot"] = Field(
        default="read_only", exclude_if=lambda value: value == "read_only"
    )
    # 宿主固定的非Secret环境预设，按名称排序；进入Profile摘要，模型不能改写。
    environment: tuple[tuple[str, str], ...] = Field(default=(), exclude_if=lambda value: not value)
    # 除本字段外全部内容的规范摘要，校验时必须相符。
    profile_sha256: Revision

    @field_validator("version", "description", "container_engine")
    @classmethod
    def bounded_single_line(cls, value: str) -> str:
        """版本、说明与引擎路径必须是非空的单行文本。

        拒绝时的消息是`Process Profile文本必须是非空单行`。
        """
        return _single_line(value)

    @field_validator("container_engine")
    @classmethod
    def absolute_engine(cls, value: str) -> str:
        """容器引擎按宿主绝对路径指定，不经PATH查找。

        不是绝对路径时拒绝，消息`Container Engine必须是宿主绝对路径`。
        """
        if not Path(value).is_absolute():
            raise ValueError("Container Engine必须是宿主绝对路径")
        return value

    @field_validator("arguments")
    @classmethod
    def bounded_arguments(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """固定参数逐项符合长度与字符边界。

        拒绝时的消息是`Process Profile参数不符合边界`（见`_bounded_arguments`）。
        """
        return _bounded_arguments(value)

    @field_validator("secret_refs")
    @classmethod
    def canonical_secrets(cls, value: tuple[SecretReference, ...]) -> tuple[SecretReference, ...]:
        """凭据引用按（名称，版本）排序且唯一。

        未排序或有重复时拒绝，消息`Process Profile Secret引用必须排序且唯一`。
        """
        identities = [(item.name, item.version) for item in value]
        if identities != sorted(identities) or len(set(identities)) != len(identities):
            raise ValueError("Process Profile Secret引用必须排序且唯一")
        return value

    @model_validator(mode="after")
    def valid_profile(self) -> Self:
        """核对容器Profile各字段之间的约束，以及摘要与内容相符。

        要求：持久依赖目录只给通用命令Profile且不与凭据注入并用；通用命令Profile固定
        POSIX Shell加`-c`或`-lc`；tmpfs小于内存上限；容器内工作区路径与环境预设合规。

        按上述顺序检查，第一处不合规即拒绝，消息见`_validate_command_options`与
        `_validate_container_layout`；摘要不符时消息`Process Profile摘要不一致`。
        """
        _validate_command_options(self)
        _validate_container_layout(self)
        if self.profile_sha256 != sealed_digest(self, "profile_sha256"):
            raise ValueError("Process Profile摘要不一致")
        return self


def _validate_command_options(profile: ProductProcessProfile) -> None:
    """校验持久依赖目录与命令形态的约束，按以下顺序报告第一处不合规。

    1. 持久依赖目录只给通用命令Profile（`selector_policy == "shell_command"`）；
    2. 持久依赖目录不能与凭据注入（`secret_refs`）并用；
    3. 通用命令Profile的程序与参数必须是固定的POSIX Shell加`-c`或`-lc`（见`fixed_shell`）。

    Args:
        profile: 正在校验的容器Profile（字段已各自通过校验）。

    Raises:
        ValueError: 不合规的那一项。
    """
    if profile.persistent_dependencies and profile.selector_policy != "shell_command":
        raise ValueError("持久依赖目录仅允许通用命令Profile")
    if profile.persistent_dependencies and profile.secret_refs:
        raise ValueError("持久依赖目录不能与显式Secret注入组合")
    if profile.selector_policy == "shell_command" and not fixed_shell(
        profile.program, profile.arguments, "container"
    ):
        raise ValueError("Command Profile必须固定POSIX Shell及-c或-lc参数")


def _validate_container_layout(profile: ProductProcessProfile) -> None:
    """校验容器内的空间布局：tmpfs小于内存上限，工作区路径与环境预设合规。

    检查顺序：`tmpfs_bytes`（声明时）小于`memory_bytes`；`workspace_path`（声明时）通过
    `container_workspace_path_problem`；`environment`通过`environment_problem`。

    Args:
        profile: 正在校验的容器Profile（字段已各自通过校验）。

    Raises:
        ValueError: 不合规的那一项；路径与环境的消息由对应检查函数给出。
    """
    if profile.tmpfs_bytes is not None and profile.tmpfs_bytes >= profile.memory_bytes:
        raise ValueError("Process Profile tmpfs必须小于内存上限")
    if profile.workspace_path is not None:
        problem = container_workspace_path_problem(profile.workspace_path)
        if problem is not None:
            raise ValueError(problem)
    problem = environment_problem(profile.environment)
    if problem is not None:
        raise ValueError(problem)


def build_product_process_profile(**fields: Any) -> ProductProcessProfile:
    """按给定的字段创建容器 Profile，自动排列环境变量并计算摘要。

    Args:
        fields: `ProductProcessProfile` 的字段。

    Returns:
        容器 Profile。
    """
    return _sealed(ProductProcessProfile, "profile_sha256", fields)


# 原生命令Profile：Action配置（`ProductActionConfigV1.native_process_profiles`）里的一项，
# 随Action配置文件读入、随配置快照存入状态库；零配置时由`zero_config`生成。启动时由
# `native_process`探测，通过后成为模型可用的命令工具。`profile_sha256`覆盖其余全部字段，
# 取默认值而不序列化的字段不影响已有Profile的摘要。类文档字符串已存在，按规则不改动。
class ProductNativeProcessProfile(ProductConfigContract):
    """不经容器直接执行命令的Profile；隔离由声明的后端提供（ADR 0111、0113、0121）。"""

    # 合同版本，固定值。
    spec_version: Literal["harnessix.product-native-process-profile/v1"] = (
        "harnessix.product-native-process-profile/v1"
    )
    # Profile ID，决定工具名的后半段；与容器Profile的ID也不能重复。
    profile_id: str = Field(pattern=_IDENTIFIER)
    # Profile自己的版本文本（1～128 个字符的单行）。
    version: str = Field(min_length=1, max_length=128)
    # 给模型看的用途说明（1～500 个字符的单行）。
    description: str = Field(min_length=1, max_length=500)
    # 隔离由谁提供（见`NativeProcessBackend`）。
    backend: NativeProcessBackend
    # 要运行的Shell程序；格式见`NATIVE_PROGRAM_PATTERN`，与`arguments`一起必须通过
    # `fixed_shell`对该后端的检查。
    program: str = Field(pattern=NATIVE_PROGRAM_PATTERN)
    # Shell的固定参数，最多 128 项，每项的边界见`_bounded_arguments`。
    arguments: tuple[str, ...] = Field(default=(), max_length=128)
    # read_write：命令直接读写工作区并保留改动；read_only只有沙箱后端能强制（ADR 0112）。
    workspace_mode: NativeWorkspaceMode = "read_write"
    # 以下两项仅沙箱后端可用；取默认值时不序列化，已有Profile摘要不变（ADR 0111第2.2节）。
    # `write_roots`：工作区之外额外可写的宿主目录，最多 8 个，须是唯一有序的规范绝对路径且
    # 不能是根目录。
    write_roots: tuple[str, ...] = Field(
        default=(), max_length=8, exclude_if=lambda value: not value
    )
    # `allow_workspace_env_files`：为真时沙箱策略的`deny_workspace_env_files`为假，不再拒绝访问
    # 工作区里的`.env`类文件；默认拒绝。
    allow_workspace_env_files: bool = Field(default=False, exclude_if=lambda value: not value)
    # 一次命令的时限，单位秒，1～3600，默认 300。
    timeout_seconds: int = Field(default=300, ge=1, le=3600, strict=True)
    # 一次命令保留的输出上限，单位字节，1 KiB～8 MiB，默认 1 MiB。
    max_output_bytes: int = Field(default=1_048_576, ge=1024, le=8_388_608, strict=True)
    # 宿主固定的非Secret环境预设，按名称排序；命令只得到这些变量，不继承App Server环境。
    environment: tuple[tuple[str, str], ...] = Field(default=(), exclude_if=lambda value: not value)
    # 除本字段外全部内容的规范摘要，校验时必须相符。
    profile_sha256: Revision

    @property
    def sandboxed(self) -> bool:
        """命令是否在本机沙箱中执行。"""
        return self.backend in NATIVE_SANDBOX_BACKENDS

    @field_validator("version", "description")
    @classmethod
    def bounded_single_line(cls, value: str) -> str:
        """版本与说明必须是非空的单行文本。

        拒绝时的消息是`Process Profile文本必须是非空单行`。
        """
        return _single_line(value)

    @field_validator("arguments")
    @classmethod
    def bounded_arguments(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """固定参数逐项符合长度与字符边界。

        拒绝时的消息是`Process Profile参数不符合边界`（见`_bounded_arguments`）。
        """
        return _bounded_arguments(value)

    @model_validator(mode="after")
    def valid_profile(self) -> Self:
        """程序与参数是该后端允许的固定Shell，环境预设与沙箱专属字段合规，摘要与内容相符。

        按顺序检查，第一处不合规即拒绝：Shell不合规时消息
        `Command Profile必须固定POSIX Shell及-c/-lc，或沙箱外PowerShell及固定参数`；环境预设与
        沙箱专属字段的消息由`environment_problem`与`_native_scope_problem`给出；
        摘要不符时消息`Native Process Profile摘要不一致`。
        """
        if not fixed_shell(self.program, self.arguments, self.backend):
            raise ValueError(
                "Command Profile必须固定POSIX Shell及-c/-lc，或沙箱外PowerShell及固定参数"
            )
        problem = environment_problem(self.environment) or _native_scope_problem(self)
        if problem is not None:
            raise ValueError(problem)
        if self.profile_sha256 != sealed_digest(self, "profile_sha256"):
            raise ValueError("Native Process Profile摘要不一致")
        return self


def _native_scope_problem(profile: ProductNativeProcessProfile) -> str | None:
    """沙箱专属字段只给沙箱后端；Harnessix管理的环境变量不得由预设覆盖。

    依次检查：
    1. 非沙箱后端不能设置只读工作区、额外可写目录或`.env`放行；
    2. 额外可写目录必须唯一、有序、是规范绝对路径，且不是`/`；
    3. 除`external_boundary`外的后端，环境预设不能使用沙箱保留的变量名。

    Args:
        profile: 正在校验的原生Profile。

    Returns:
        第一处不合规的说明文字（作为校验错误消息）；全部合规时返回`None`。
    """

    if not profile.sandboxed and (
        profile.workspace_mode != "read_write"
        or profile.write_roots
        or profile.allow_workspace_env_files
    ):
        return "只有沙箱后端支持只读工作区、额外可写目录与.env放行"
    if profile.write_roots != tuple(sorted(set(profile.write_roots))) or any(
        absolute_path_problem(root) or root == "/" for root in profile.write_roots
    ):
        return "额外可写目录必须是唯一有序的规范绝对路径，且不能是根目录"
    if profile.backend != "external_boundary":
        for name, _ in profile.environment:
            problem = sandbox_environment_problem(name)
            if problem is not None:
                return problem
    return None


def build_product_native_process_profile(**fields: Any) -> ProductNativeProcessProfile:
    """按给定的字段创建原生 Profile，自动排列环境变量与可写目录并计算摘要。

    Args:
        fields: `ProductNativeProcessProfile` 的字段。

    Returns:
        原生 Profile。
    """
    if roots := fields.get("write_roots"):
        fields["write_roots"] = tuple(sorted(set(roots)))
    return _sealed(ProductNativeProcessProfile, "profile_sha256", fields)


# Action配置：由`action_codec`从用户的Action配置文件读入，或在省略路径时取内建配置；
# 每次启动作为候选配置，恢复完在途Action后由`action_store`激活并存入状态库
# （`product_action_config_snapshots`）。`config_sha256`覆盖其余全部字段。
# 类文档字符串已存在，按规则不改动。
class ProductActionConfigV1(ProductConfigContract):
    """独立于Product Config v2的Action功能门与固定Process Profile。"""

    # 合同版本，固定值。
    spec_version: Literal["harnessix.product-action-config/v1"] = (
        "harnessix.product-action-config/v1"
    )
    # 是否提供工作区Patch工具；默认开启。
    workspace_patch_enabled: bool = True
    # 容器命令Profile，最多 32 个，按`profile_id`排序且唯一。
    process_profiles: tuple[ProductProcessProfile, ...] = Field(default=(), max_length=32)
    # 未配置时不序列化，已有Action配置摘要不变。
    native_process_profiles: tuple[ProductNativeProcessProfile, ...] = Field(
        default=(), max_length=32, exclude_if=lambda value: not value
    )
    # 除本字段外全部内容的规范摘要，校验时必须相符。
    config_sha256: Revision

    @model_validator(mode="after")
    def canonical_config(self) -> Self:
        """两类Profile各按标识排序且唯一，彼此之间标识也不重复，摘要与内容相符。

        拒绝时的消息依次是`Process Profile必须按ID排序且唯一`、
        `原生与容器Process Profile的ID不能重复`与`Product Action配置摘要不一致`。
        """
        for profiles in (self.process_profiles, self.native_process_profiles):
            identities = [item.profile_id for item in profiles]
            if identities != sorted(identities) or len(set(identities)) != len(identities):
                raise ValueError("Process Profile必须按ID排序且唯一")
        if {item.profile_id for item in self.process_profiles} & {
            item.profile_id for item in self.native_process_profiles
        }:
            raise ValueError("原生与容器Process Profile的ID不能重复")
        if self.config_sha256 != sealed_digest(self, "config_sha256"):
            raise ValueError("Product Action配置摘要不一致")
        return self


def build_product_action_config(**fields: Any) -> ProductActionConfigV1:
    """按给定的字段创建执行配置并计算摘要；没有字段时只能修改文件，不能执行命令。

    Args:
        fields: `ProductActionConfigV1` 的字段。

    Returns:
        执行配置。
    """
    return _sealed(ProductActionConfigV1, "config_sha256", fields)


# Action配置快照：由`action_codec.product_action_config_snapshot`构造，`action_store`以
# `config_sha256`为键存入状态库表`product_action_config_snapshots`，激活与恢复时按摘要读回。
# 类文档字符串已存在，按规则不改动。
class ProductActionConfigSnapshot(ProductConfigContract):
    """绑定安全读取来源、原始字节摘要与规范Action配置的不可变快照。"""

    # 合同版本，固定值。
    spec_version: Literal["harnessix.product-action-config-snapshot/v1"] = (
        "harnessix.product-action-config-snapshot/v1"
    )
    # 配置来自程序内建还是用户文件。
    source_kind: ProductActionConfigSource
    # 来源原始字节的SHA-256：文件来源是文件原字节，内建来源是配置的规范JSON。
    source_sha256: Revision
    # 配置的规范摘要，必须等于`config.config_sha256`。
    config_sha256: Revision
    # 构造快照的时间（带时区）。
    loaded_at: AwareDatetime
    # 规范化后的Action配置。
    config: ProductActionConfigV1

    @model_validator(mode="after")
    def valid_snapshot(self) -> Self:
        """快照的config_sha256必须等于配置自身的规范摘要。

        不相等时拒绝，消息`Product Action配置快照摘要不一致`。
        """
        if self.config_sha256 != self.config.config_sha256:
            raise ValueError("Product Action配置快照摘要不一致")
        return self
