"""产品Action配置与能力报告：定义不含Secret值的版本化严格合同。"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, Self

from pydantic import AwareDatetime, Field, field_validator, model_validator

from harnessix.domain.models import utc_now
from harnessix.execution.contracts import NetworkMode, canonical_digest
from harnessix.product_config.contracts import ProductConfigContract, SecretReference
from harnessix.product_config.native_shells import NATIVE_PROGRAM_PATTERN, fixed_shell
from harnessix.sandbox.contracts import (
    container_environment_problem,
    container_workspace_path_problem,
)
from harnessix.sandbox.native_contracts import (
    NativeWorkspaceMode,
    canonical_absolute_path_problem,
)
from harnessix.sandbox.native_policy import sandbox_reserved_environment_problem
from harnessix.tools.contracts import Revision
from harnessix.workspace.contracts import PlatformKind

ActionCapabilityKind = Literal["artifact", "workspace_patch", "process_profile"]
# verified：能力已探测通过，对应工具提供给模型；omitted：没有提供，原因见reason_code。
ActionCapabilityStatus = Literal["verified", "omitted"]
# 模型可以给容器Profile的固定命令追加什么：none什么都不能加；bounded_test_selector只能加受限的
# 相对测试选择器；shell_command由模型给出整条Shell命令（此时Profile固定的程序必须是Shell）。
SelectorPolicy = Literal["none", "bounded_test_selector", "shell_command"]
# Action配置的来源：builtin是程序内建（含零配置生成），file是用户提供的配置文件。
ProductActionConfigSource = Literal["builtin", "file"]
ProductActionConfigOperation = Literal["loaded", "activated"]
# 镜像的两种不可变引用：本机镜像ID（sha256:…），或仓库摘要（名称@sha256:…）。
ProductProcessImageReferenceType = Literal["local_image_id", "repo_digest"]
# 原生进程后端：外部边界（ADR 0121）、本机沙箱（ADR 0111）与逐条批准的沙箱外命令（ADR 0113）。
NativeProcessBackend = Literal["external_boundary", "seatbelt", "bubblewrap", "host"]
NATIVE_SANDBOX_BACKENDS = frozenset({"seatbelt", "bubblewrap"})

_IDENTIFIER = r"^[a-z][a-z0-9_-]{0,63}$"
_EXECUTOR_ID = r"^[a-z][a-z0-9_.-]{0,127}$"
_LOCAL_IMAGE_ID = r"sha256:[0-9a-f]{64}"
_REPOSITORY_IMAGE_DIGEST = r"[a-z0-9][a-z0-9._/-]{0,255}@sha256:[0-9a-f]{64}"
_IMAGE_REFERENCE = rf"^(?:{_LOCAL_IMAGE_ID}|{_REPOSITORY_IMAGE_DIGEST})$"
_CONTAINER_PROGRAM = r"^/[A-Za-z0-9._/+:-]+(?:/[A-Za-z0-9._+:-]+)*$"


def _single_line(value: str) -> str:
    if not value.strip() or "\x00" in value or "\r" in value or "\n" in value:
        raise ValueError("Process Profile文本必须是非空单行")
    return value


def _bounded_arguments(value: tuple[str, ...]) -> tuple[str, ...]:
    """Profile固定参数的边界：每项是非空单行字符串，不含NUL，UTF-8不超过4096字节。"""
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


def product_process_image_reference_type(image: str) -> ProductProcessImageReferenceType:
    """判断镜像引用是本机镜像ID还是仓库摘要。

    Raises:
        ValueError: 两者都不是，例如按标签引用；Profile只接受不可变的SHA-256引用。
    """
    if re.fullmatch(_LOCAL_IMAGE_ID, image):
        return "local_image_id"
    if re.fullmatch(_REPOSITORY_IMAGE_DIGEST, image):
        return "repo_digest"
    raise ValueError("容器镜像引用不是不可变SHA-256引用")


class ProductProcessProfile(ProductConfigContract):
    """宿主持有的固定容器进程Profile；模型只能选择，不能改写执行边界。"""

    spec_version: Literal["harnessix.product-process-profile/v1"] = (
        "harnessix.product-process-profile/v1"
    )
    profile_id: str = Field(pattern=_IDENTIFIER)
    version: str = Field(min_length=1, max_length=128)
    description: str = Field(min_length=1, max_length=500)
    container_engine: str = Field(min_length=1, max_length=4096)
    image: str = Field(pattern=_IMAGE_REFERENCE)
    program: str = Field(pattern=_CONTAINER_PROGRAM)
    arguments: tuple[str, ...] = Field(default=(), max_length=128)
    selector_policy: SelectorPolicy = "none"
    persistent_dependencies: bool = Field(default=False, exclude_if=lambda value: value is False)
    timeout_seconds: int = Field(default=300, ge=1, le=3600, strict=True)
    max_output_bytes: int = Field(default=1_048_576, ge=1024, le=8_388_608, strict=True)
    network_mode: NetworkMode = "none"
    cpu_limit: float = Field(default=1.0, gt=0, le=32, allow_inf_nan=False, strict=True)
    memory_bytes: int = Field(
        default=512 * 1024 * 1024,
        ge=16 * 1024 * 1024,
        le=64 * 1024 * 1024 * 1024,
        strict=True,
    )
    process_limit: int = Field(default=128, ge=1, le=4096, strict=True)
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
    profile_sha256: Revision

    @field_validator("version", "description", "container_engine")
    @classmethod
    def bounded_single_line(cls, value: str) -> str:
        """版本、说明与引擎路径必须是非空的单行文本。"""
        return _single_line(value)

    @field_validator("container_engine")
    @classmethod
    def absolute_engine(cls, value: str) -> str:
        """容器引擎按宿主绝对路径指定，不经PATH查找。"""
        if not Path(value).is_absolute():
            raise ValueError("Container Engine必须是宿主绝对路径")
        return value

    @field_validator("arguments")
    @classmethod
    def bounded_arguments(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """固定参数逐项符合长度与字符边界。"""
        return _bounded_arguments(value)

    @field_validator("secret_refs")
    @classmethod
    def canonical_secrets(cls, value: tuple[SecretReference, ...]) -> tuple[SecretReference, ...]:
        """凭据引用按（名称，版本）排序且唯一。"""
        identities = [(item.name, item.version) for item in value]
        if identities != sorted(identities) or len(set(identities)) != len(identities):
            raise ValueError("Process Profile Secret引用必须排序且唯一")
        return value

    @model_validator(mode="after")
    def valid_profile(self) -> Self:
        """核对容器Profile各字段之间的约束，以及摘要与内容相符。

        要求：无网络；持久依赖目录只给通用命令Profile且不与凭据注入并用；通用命令Profile固定
        POSIX Shell加`-c`或`-lc`；tmpfs小于内存上限；容器内工作区路径与环境预设合规。
        """
        if self.network_mode != "none":
            raise ValueError("Product Action v1只允许无网络Process Profile")
        _validate_command_options(self)
        _validate_container_layout(self)
        if self.profile_sha256 != product_process_profile_digest(self):
            raise ValueError("Process Profile摘要不一致")
        return self


def _validate_command_options(profile: ProductProcessProfile) -> None:
    """校验持久依赖目录与命令形态的约束，按以下顺序报告第一处不合规。

    1. 持久依赖目录只给通用命令Profile（`selector_policy == "shell_command"`）；
    2. 持久依赖目录不能与凭据注入（`secret_refs`）并用；
    3. 通用命令Profile的程序与参数必须是固定的POSIX Shell加`-c`或`-lc`（见`fixed_shell`）。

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
    `container_workspace_path_problem`；`environment`通过`container_environment_problem`。

    Raises:
        ValueError: 不合规的那一项；路径与环境的消息由对应检查函数给出。
    """
    if profile.tmpfs_bytes is not None and profile.tmpfs_bytes >= profile.memory_bytes:
        raise ValueError("Process Profile tmpfs必须小于内存上限")
    if profile.workspace_path is not None:
        problem = container_workspace_path_problem(profile.workspace_path)
        if problem is not None:
            raise ValueError(problem)
    problem = container_environment_problem(profile.environment)
    if problem is not None:
        raise ValueError(problem)


def product_process_profile_digest(profile: ProductProcessProfile) -> str:
    """容器Profile除`profile_sha256`外全部内容的规范摘要。"""
    return canonical_digest(
        profile.model_dump(mode="json", exclude={"profile_sha256"}, warnings="error")
    )


def build_product_process_profile(
    *,
    profile_id: str,
    version: str,
    description: str,
    container_engine: str,
    image: str,
    program: str,
    arguments: tuple[str, ...] = (),
    selector_policy: SelectorPolicy = "none",
    persistent_dependencies: bool = False,
    timeout_seconds: int = 300,
    max_output_bytes: int = 1_048_576,
    network_mode: NetworkMode = "none",
    cpu_limit: float = 1.0,
    memory_bytes: int = 512 * 1024 * 1024,
    process_limit: int = 128,
    secret_refs: tuple[SecretReference, ...] = (),
    tmpfs_bytes: int | None = None,
    workspace_path: str | None = None,
    workspace_mode: Literal["read_only", "snapshot"] = "read_only",
    environment: tuple[tuple[str, str], ...] = (),
) -> ProductProcessProfile:
    """按给定字段生成带摘要的容器Profile；环境预设按名称排序后写入，其余字段原样。

    各参数的含义与取值范围见`ProductProcessProfile`的同名字段。

    Raises:
        pydantic.ValidationError: 字段或字段间的约束不满足。
    """
    candidate = ProductProcessProfile.model_construct(
        _fields_set=None,
        profile_id=profile_id,
        version=version,
        description=description,
        container_engine=container_engine,
        image=image,
        program=program,
        arguments=arguments,
        selector_policy=selector_policy,
        persistent_dependencies=persistent_dependencies,
        timeout_seconds=timeout_seconds,
        max_output_bytes=max_output_bytes,
        network_mode=network_mode,
        cpu_limit=cpu_limit,
        memory_bytes=memory_bytes,
        process_limit=process_limit,
        secret_refs=secret_refs,
        tmpfs_bytes=tmpfs_bytes,
        workspace_path=workspace_path,
        workspace_mode=workspace_mode,
        environment=tuple(sorted(environment)),
        profile_sha256="0" * 64,
    )
    return ProductProcessProfile(
        **candidate.model_dump(exclude={"profile_sha256"}),
        profile_sha256=product_process_profile_digest(candidate),
    )


class ProductNativeProcessProfile(ProductConfigContract):
    """不经容器直接执行命令的Profile；隔离由声明的后端提供（ADR 0111、0113、0121）。"""

    spec_version: Literal["harnessix.product-native-process-profile/v1"] = (
        "harnessix.product-native-process-profile/v1"
    )
    profile_id: str = Field(pattern=_IDENTIFIER)
    version: str = Field(min_length=1, max_length=128)
    description: str = Field(min_length=1, max_length=500)
    backend: NativeProcessBackend
    program: str = Field(pattern=NATIVE_PROGRAM_PATTERN)
    arguments: tuple[str, ...] = Field(default=(), max_length=128)
    # read_write：命令直接读写工作区并保留改动；read_only只有沙箱后端能强制（ADR 0112）。
    workspace_mode: NativeWorkspaceMode = "read_write"
    # 以下两项仅沙箱后端可用；取默认值时不序列化，已有Profile摘要不变（ADR 0111第2.2节）。
    write_roots: tuple[str, ...] = Field(
        default=(), max_length=8, exclude_if=lambda value: not value
    )
    allow_workspace_env_files: bool = Field(default=False, exclude_if=lambda value: not value)
    timeout_seconds: int = Field(default=300, ge=1, le=3600, strict=True)
    max_output_bytes: int = Field(default=1_048_576, ge=1024, le=8_388_608, strict=True)
    # 宿主固定的非Secret环境预设，按名称排序；命令只得到这些变量，不继承App Server环境。
    environment: tuple[tuple[str, str], ...] = Field(default=(), exclude_if=lambda value: not value)
    profile_sha256: Revision

    @field_validator("version", "description")
    @classmethod
    def bounded_single_line(cls, value: str) -> str:
        """版本与说明必须是非空的单行文本。"""
        return _single_line(value)

    @field_validator("arguments")
    @classmethod
    def bounded_arguments(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """固定参数逐项符合长度与字符边界。"""
        return _bounded_arguments(value)

    @model_validator(mode="after")
    def valid_profile(self) -> Self:
        """程序与参数是该后端允许的固定Shell，环境预设与沙箱专属字段合规，摘要与内容相符。"""
        if not fixed_shell(self.program, self.arguments, self.backend):
            raise ValueError(
                "Command Profile必须固定POSIX Shell及-c/-lc，或沙箱外PowerShell及固定参数"
            )
        problem = container_environment_problem(self.environment) or _native_scope_problem(self)
        if problem is not None:
            raise ValueError(problem)
        if self.profile_sha256 != product_native_process_profile_digest(self):
            raise ValueError("Native Process Profile摘要不一致")
        return self


def _native_scope_problem(profile: ProductNativeProcessProfile) -> str | None:
    """沙箱专属字段只给沙箱后端；Harnessix管理的环境变量不得由预设覆盖。"""

    sandboxed = profile.backend in NATIVE_SANDBOX_BACKENDS
    if not sandboxed and (
        profile.workspace_mode != "read_write"
        or profile.write_roots
        or profile.allow_workspace_env_files
    ):
        return "只有沙箱后端支持只读工作区、额外可写目录与.env放行"
    if profile.write_roots != tuple(sorted(set(profile.write_roots))) or any(
        canonical_absolute_path_problem(root) or root == "/" for root in profile.write_roots
    ):
        return "额外可写目录必须是唯一有序的规范绝对路径，且不能是根目录"
    if profile.backend != "external_boundary":
        for name, _ in profile.environment:
            problem = sandbox_reserved_environment_problem(name)
            if problem is not None:
                return problem
    return None


def product_native_process_profile_digest(profile: ProductNativeProcessProfile) -> str:
    """原生Profile除`profile_sha256`外全部内容的规范摘要。"""
    return canonical_digest(
        profile.model_dump(mode="json", exclude={"profile_sha256"}, warnings="error")
    )


def build_product_native_process_profile(
    *,
    profile_id: str,
    version: str,
    description: str,
    backend: NativeProcessBackend,
    program: str,
    arguments: tuple[str, ...],
    timeout_seconds: int = 300,
    max_output_bytes: int = 1_048_576,
    environment: tuple[tuple[str, str], ...] = (),
    workspace_mode: NativeWorkspaceMode = "read_write",
    write_roots: tuple[str, ...] = (),
    allow_workspace_env_files: bool = False,
) -> ProductNativeProcessProfile:
    """按给定字段生成带摘要的原生Profile；环境预设排序、额外可写目录去重排序后写入。

    各参数的含义与取值范围见`ProductNativeProcessProfile`的同名字段。

    Raises:
        pydantic.ValidationError: 字段或字段间的约束不满足。
    """
    candidate = ProductNativeProcessProfile.model_construct(
        _fields_set=None,
        profile_id=profile_id,
        version=version,
        description=description,
        backend=backend,
        program=program,
        arguments=arguments,
        workspace_mode=workspace_mode,
        write_roots=tuple(sorted(set(write_roots))),
        allow_workspace_env_files=allow_workspace_env_files,
        timeout_seconds=timeout_seconds,
        max_output_bytes=max_output_bytes,
        environment=tuple(sorted(environment)),
        profile_sha256="0" * 64,
    )
    return ProductNativeProcessProfile(
        **candidate.model_dump(exclude={"profile_sha256"}),
        profile_sha256=product_native_process_profile_digest(candidate),
    )


class ProductActionConfigV1(ProductConfigContract):
    """独立于Product Config v2的Action功能门与固定Process Profile。"""

    spec_version: Literal["harnessix.product-action-config/v1"] = (
        "harnessix.product-action-config/v1"
    )
    workspace_patch_enabled: bool = True
    process_profiles: tuple[ProductProcessProfile, ...] = Field(default=(), max_length=32)
    # 未配置时不序列化，已有Action配置摘要不变。
    native_process_profiles: tuple[ProductNativeProcessProfile, ...] = Field(
        default=(), max_length=32, exclude_if=lambda value: not value
    )
    config_sha256: Revision

    @model_validator(mode="after")
    def canonical_config(self) -> Self:
        """两类Profile各按标识排序且唯一，彼此之间标识也不重复，摘要与内容相符。"""
        for profiles in (self.process_profiles, self.native_process_profiles):
            identities = [item.profile_id for item in profiles]
            if identities != sorted(identities) or len(set(identities)) != len(identities):
                raise ValueError("Process Profile必须按ID排序且唯一")
        if {item.profile_id for item in self.process_profiles} & {
            item.profile_id for item in self.native_process_profiles
        }:
            raise ValueError("原生与容器Process Profile的ID不能重复")
        if self.config_sha256 != product_action_config_digest(self):
            raise ValueError("Product Action配置摘要不一致")
        return self


def product_action_config_digest(config: ProductActionConfigV1) -> str:
    """Action配置除`config_sha256`外全部内容的规范摘要。"""
    return canonical_digest(
        config.model_dump(mode="json", exclude={"config_sha256"}, warnings="error")
    )


def build_product_action_config(
    *,
    workspace_patch_enabled: bool = True,
    process_profiles: tuple[ProductProcessProfile, ...] = (),
    native_process_profiles: tuple[ProductNativeProcessProfile, ...] = (),
) -> ProductActionConfigV1:
    """生成带摘要的Action配置；不带参数时是只开启工作区Patch、没有命令Profile的内建配置。

    两组Profile须已各按标识排序，本函数不排序。

    Raises:
        pydantic.ValidationError: Profile未排序、标识重复或不满足合同。
    """
    candidate = ProductActionConfigV1.model_construct(
        _fields_set=None,
        workspace_patch_enabled=workspace_patch_enabled,
        process_profiles=process_profiles,
        native_process_profiles=native_process_profiles,
        config_sha256="0" * 64,
    )
    return ProductActionConfigV1(
        **candidate.model_dump(exclude={"config_sha256"}),
        config_sha256=product_action_config_digest(candidate),
    )


class ProductActionConfigSnapshot(ProductConfigContract):
    """绑定安全读取来源、原始字节摘要与规范Action配置的不可变快照。"""

    spec_version: Literal["harnessix.product-action-config-snapshot/v1"] = (
        "harnessix.product-action-config-snapshot/v1"
    )
    source_kind: ProductActionConfigSource
    source_sha256: Revision
    config_sha256: Revision
    loaded_at: AwareDatetime
    config: ProductActionConfigV1

    @model_validator(mode="after")
    def valid_snapshot(self) -> Self:
        """快照的config_sha256必须等于配置自身的规范摘要。"""
        if self.config_sha256 != product_action_config_digest(self.config):
            raise ValueError("Product Action配置快照摘要不一致")
        return self


class ProductActionConfigAuditEvent(ProductConfigContract):
    """Action配置加载与激活的连续Hash链事件。"""

    spec_version: Literal["harnessix.product-action-config-audit-event/v1"] = (
        "harnessix.product-action-config-audit-event/v1"
    )
    sequence: int = Field(ge=1)
    operation: ProductActionConfigOperation
    config_sha256: Revision
    previous_active_sha256: Revision | None = None
    previous_digest: Revision | None = None
    occurred_at: AwareDatetime
    digest: Revision

    @model_validator(mode="after")
    def valid_event(self) -> Self:
        """链位置与前驱摘要一致，`loaded`事件不带切换前的活动配置，摘要与内容相符。"""
        if (
            (self.sequence == 1) != (self.previous_digest is None)
            or (self.operation == "loaded" and self.previous_active_sha256 is not None)
            or self.digest != product_action_config_audit_event_digest(self)
        ):
            raise ValueError("Product Action配置审计事件不一致")
        return self


def product_action_config_audit_event_digest(event: ProductActionConfigAuditEvent) -> str:
    """Action配置审计事件除`digest`外全部内容的规范摘要。"""
    return canonical_digest(event.model_dump(mode="json", exclude={"digest"}, warnings="error"))


class ProductActionStartupRecoveryReport(ProductConfigContract):
    """一次冷启动Action恢复的脱敏汇总；逐Plan事实保留在Action Audit中。"""

    spec_version: Literal["harnessix.product-action-startup-recovery/v1"] = (
        "harnessix.product-action-startup-recovery/v1"
    )
    candidate_config_sha256: Revision
    recovery_config_sha256: Revision
    scanned_routes: int = Field(ge=0)
    interrupted_routes: int = Field(ge=0)
    reconciled_routes: int = Field(ge=0)
    succeeded_routes: int = Field(ge=0)
    failed_routes: int = Field(ge=0)
    manual_intervention_routes: int = Field(ge=0)
    unresolved_routes: int = Field(ge=0)
    pending_approval_routes: int = Field(ge=0)
    ready_routes: int = Field(ge=0)
    created_at: AwareDatetime
    report_sha256: Revision

    @model_validator(mode="after")
    def valid_report(self) -> Self:
        """各计数相互一致：对账结果之和等于对账数，各分项不超过扫描总数，摘要与内容相符。"""
        terminal = self.succeeded_routes + self.failed_routes + self.manual_intervention_routes
        if (
            self.interrupted_routes > self.scanned_routes
            or self.reconciled_routes > self.scanned_routes
            or terminal + self.unresolved_routes != self.reconciled_routes
            or self.pending_approval_routes + self.ready_routes > self.scanned_routes
            or self.report_sha256 != product_action_startup_recovery_report_digest(self)
        ):
            raise ValueError("Product Action启动恢复报告不一致")
        return self


def product_action_startup_recovery_report_digest(
    report: ProductActionStartupRecoveryReport,
) -> str:
    """启动恢复报告除`report_sha256`外全部内容的规范摘要。"""
    return canonical_digest(
        report.model_dump(
            mode="json",
            exclude={"report_sha256"},
            warnings="error",
        )
    )


class ProductActionCapabilityEvidence(ProductConfigContract):
    """一次有时效的能力证明或诚实省略事实。"""

    spec_version: Literal["harnessix.product-action-capability/v1"] = (
        "harnessix.product-action-capability/v1"
    )
    capability_id: str = Field(pattern=_EXECUTOR_ID)
    kind: ActionCapabilityKind
    status: ActionCapabilityStatus
    reason_code: str = Field(pattern=r"^[a-z][a-z0-9_]{0,127}$")
    platform: PlatformKind
    binding_digest: Revision | None = None
    executor_evidence_digest: Revision | None = None
    probed_at: AwareDatetime
    expires_at: AwareDatetime
    evidence_sha256: Revision

    @model_validator(mode="after")
    def complete_evidence(self) -> Self:
        """verified必须带Binding与执行器两个摘要、omitted都不带；有效期为正且不超过10分钟。"""
        verified = self.status == "verified"
        if (
            verified != (self.binding_digest is not None)
            or verified != (self.executor_evidence_digest is not None)
            or self.expires_at <= self.probed_at
            or self.expires_at - self.probed_at > timedelta(minutes=10)
            or self.evidence_sha256 != product_action_capability_digest(self)
        ):
            raise ValueError("Product Action能力证据不完整")
        return self


def product_action_capability_digest(evidence: ProductActionCapabilityEvidence) -> str:
    """能力证据除`evidence_sha256`外全部内容的规范摘要。"""
    return canonical_digest(
        evidence.model_dump(mode="json", exclude={"evidence_sha256"}, warnings="error")
    )


def build_product_action_capability(
    *,
    capability_id: str,
    kind: ActionCapabilityKind,
    status: ActionCapabilityStatus,
    reason_code: str,
    platform: PlatformKind,
    binding_digest: str | None = None,
    executor_evidence_digest: str | None = None,
    probed_at: datetime | None = None,
    ttl_seconds: int = 300,
) -> ProductActionCapabilityEvidence:
    """生成一条带摘要、带有效期的能力证据。

    Args:
        capability_id: 能力标识，即对应工具的名称。
        kind: 能力种类。
        status: 已验证或省略。
        reason_code: 结论的原因码；已验证时为`verified`。
        platform: 探测所在的平台。
        binding_digest: 工具Binding的摘要；仅已验证时提供。
        executor_evidence_digest: 执行器探测证据的摘要；仅已验证时提供。
        probed_at: 探测时间；None表示现在。
        ttl_seconds: 证据有效期，1到600秒。

    Raises:
        ValueError: `ttl_seconds`越界。
        pydantic.ValidationError: 状态与两个摘要的有无不相符。
    """
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 600:
        raise ValueError("Product Action能力证据TTL必须为1至600秒")
    now = probed_at or utc_now()
    candidate = ProductActionCapabilityEvidence.model_construct(
        _fields_set=None,
        capability_id=capability_id,
        kind=kind,
        status=status,
        reason_code=reason_code,
        platform=platform,
        binding_digest=binding_digest,
        executor_evidence_digest=executor_evidence_digest,
        probed_at=now,
        expires_at=now + timedelta(seconds=ttl_seconds),
        evidence_sha256="0" * 64,
    )
    return ProductActionCapabilityEvidence(
        **candidate.model_dump(exclude={"evidence_sha256"}),
        evidence_sha256=product_action_capability_digest(candidate),
    )


class ProductActionCapabilityReport(ProductConfigContract):
    """产品启动时唯一的Action能力广告与省略事实。"""

    spec_version: Literal["harnessix.product-action-capability-report/v1"] = (
        "harnessix.product-action-capability-report/v1"
    )
    config_sha256: Revision
    capabilities: tuple[ProductActionCapabilityEvidence, ...] = Field(max_length=64)
    created_at: AwareDatetime
    report_sha256: Revision

    @model_validator(mode="after")
    def canonical_report(self) -> Self:
        """能力按标识排序且唯一，报告生成时刻落在每条证据的有效期内，摘要与内容相符。"""
        identities = [item.capability_id for item in self.capabilities]
        if identities != sorted(identities) or len(set(identities)) != len(identities):
            raise ValueError("Product Action能力必须排序且唯一")
        if any(
            self.created_at < item.probed_at or self.created_at >= item.expires_at
            for item in self.capabilities
        ):
            raise ValueError("Product Action能力报告时间不在证据有效期内")
        if self.report_sha256 != product_action_capability_report_digest(self):
            raise ValueError("Product Action能力报告摘要不一致")
        return self


def product_action_capability_report_digest(report: ProductActionCapabilityReport) -> str:
    """能力报告除`report_sha256`外全部内容的规范摘要。"""
    return canonical_digest(
        report.model_dump(mode="json", exclude={"report_sha256"}, warnings="error")
    )


def build_product_action_capability_report(
    config: ProductActionConfigV1,
    capabilities: tuple[ProductActionCapabilityEvidence, ...],
    *,
    created_at: datetime | None = None,
) -> ProductActionCapabilityReport:
    """把一组能力证据汇成绑定到该Action配置的带摘要报告。

    Args:
        config: 证据所针对的Action配置；报告记下它的摘要。
        capabilities: 能力证据，须已按能力标识排序。
        created_at: 报告时间；None表示现在。

    Raises:
        pydantic.ValidationError: 证据未排序、重复，或报告时间不在某条证据的有效期内。
    """
    candidate = ProductActionCapabilityReport.model_construct(
        _fields_set=None,
        config_sha256=config.config_sha256,
        capabilities=capabilities,
        created_at=created_at or utc_now(),
        report_sha256="0" * 64,
    )
    return ProductActionCapabilityReport(
        **candidate.model_dump(exclude={"report_sha256"}),
        report_sha256=product_action_capability_report_digest(candidate),
    )
