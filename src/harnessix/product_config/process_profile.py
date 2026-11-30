"""固定Product Process Profile的容器、镜像、Owner与Secret能力探测。"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import cast

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import (
    ExecutionCapabilityEvidenceV2,
    SandboxBindingV2,
    SecretVersionBinding,
    canonical_digest,
)
from harnessix.execution.planner import build_capability_evidence_v2
from harnessix.processes.supervision_contracts import ProcessCapabilityProbe
from harnessix.sandbox.capabilities import (
    ContainerEngineKind,
    ContainerEngineProbe,
    probe_container_engine,
)
from harnessix.sandbox.container import ContainerCommandBuilder, InspectRunner
from harnessix.sandbox.contracts import (
    DEFAULT_CONTAINER_WORKSPACE,
    ContainerSandboxProfile,
    NetworkPolicy,
    SandboxResourceLimits,
)
from harnessix.sandbox.network import resolve_network_policy
from harnessix.sandbox.planner import build_container_sandbox_profile
from harnessix.sandbox.process_runtime import ContainerProcessRuntime, ProcessSupervisor
from harnessix.secrets.provider import SecretProvider

from .action_contracts import (
    ProductProcessImageReferenceType,
    ProductProcessProfile,
    SelectorPolicy,
    product_process_image_reference_type,
)

# 运行探测命令的函数：（argv，超时秒数）到已完成的进程；测试用它换掉真实的容器引擎。
ProfileProbeRunner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]
_ENVIRONMENT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
# 一次`image inspect`的时限。
_IMAGE_PROBE_TIMEOUT_SECONDS = 15.0
# `image inspect`的输出格式：JSON数组`[镜像ID, [仓库摘要...]]`。
_IMAGE_INSPECT_FORMAT = "[{{json .Id}},{{json .RepoDigests}}]"
# `image inspect`输出的上限：标准输出超过 64 KiB、标准错误超过 16 KiB时不再解析，镜像视为不可证明。
_MAX_INSPECT_STDOUT_BYTES = 64 * 1024
_MAX_INSPECT_STDERR_BYTES = 16 * 1024


def process_tool_name(profile_id: str, selector_policy: SelectorPolicy = "none") -> str:
    """容器Profile对应的模型工具名。

    通用命令Profile是`exec_command.<id>`，其余是`run_profile.<id>`。
    """
    prefix = "exec_command" if selector_policy == "shell_command" else "run_profile"
    return f"{prefix}.{profile_id}"


def process_executor_id(profile: ProductProcessProfile) -> str:
    """容器Profile在Binding里的执行器标识。

    通用命令Profile是`product.command-profile.<id>`，其余是`product.process-profile.<id>`。
    启动恢复按这两个前缀识别命令类Route，改动格式会让已有的在途Route无法归类。
    """
    prefix = "command-profile" if profile.selector_policy == "shell_command" else "process-profile"
    return f"product.{prefix}.{profile.profile_id}"


def _run_probe(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """运行一条探测命令；环境只有系统默认PATH，不继承进程环境。"""
    return subprocess.run(
        argv,
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout,
        env={"PATH": os.defpath},
    )


def _engine(path: Path) -> ContainerEngineKind:
    """按可执行文件名认出容器引擎；只支持docker与podman，否则报`container_engine_unsupported`。"""
    name = path.name.casefold()
    if name.endswith(".exe"):
        name = name[:-4]
    if name not in {"docker", "podman"}:
        raise KernelError("container_engine_unsupported", "Process Profile容器引擎不受支持")
    return cast(ContainerEngineKind, name)


def _attest_image(
    path: Path,
    image: str,
    runner: ProfileProbeRunner,
) -> str:
    """向容器引擎核实镜像确实以Profile声明的不可变引用存在于本机，返回核实事实的摘要。

    步骤：
    1. 判断`image`是本机镜像ID还是仓库摘要（按标签引用时抛出`ValueError`）；
    2. 运行`<引擎> image inspect`，读出引擎报告的镜像ID与全部仓库摘要（`_read_inspected_image`）；
    3. 按镜像ID引用时，引擎报告的ID必须就是`image`；按仓库摘要引用时，`image`必须在引擎报告的
       仓库摘要里。
    本函数不拉取镜像。任何一步失败（含命令无法运行、超时、输出超限或格式不对）都抛出
    `KernelError("container_image_unavailable")`。

    Returns:
        引用种类、镜像引用、镜像ID与排序去重后的仓库摘要四项的规范摘要。
    """
    try:
        reference_type = product_process_image_reference_type(image)
        image_id, repo_digests = _read_inspected_image(path, image, runner)
        if not _matches_declared_reference(reference_type, image, image_id, repo_digests):
            raise ValueError
    except (OSError, UnicodeError, ValueError, TypeError, subprocess.SubprocessError):
        raise KernelError(
            "container_image_unavailable", "Process Profile镜像摘要不可证明"
        ) from None
    return canonical_digest(
        {
            "reference_type": reference_type,
            "image": image,
            "image_id": image_id,
            "repo_digests": repo_digests,
        }
    )


def _read_inspected_image(
    path: Path, image: str, runner: ProfileProbeRunner
) -> tuple[str, tuple[str, ...]]:
    """运行`image inspect`并读出引擎报告的镜像ID与仓库摘要。

    命令以`_IMAGE_INSPECT_FORMAT`输出一个JSON数组`[镜像ID, [仓库摘要...]]`。退出码不为 0、标准
    输出超过`_MAX_INSPECT_STDOUT_BYTES`、标准错误超过`_MAX_INSPECT_STDERR_BYTES`、输出不是这个
    形状、镜像ID不是本机镜像ID格式或某个仓库摘要不是仓库摘要格式时，抛出`ValueError`。

    Returns:
        镜像ID，以及排序并去重后的仓库摘要。
    """
    completed = runner(
        (
            str(path),
            "image",
            "inspect",
            "--format",
            _IMAGE_INSPECT_FORMAT,
            image,
        ),
        _IMAGE_PROBE_TIMEOUT_SECONDS,
    )
    if completed.returncode != 0:
        raise ValueError
    is_stdout_oversized = len(completed.stdout.encode("utf-8")) > _MAX_INSPECT_STDOUT_BYTES
    if is_stdout_oversized or len(completed.stderr.encode("utf-8")) > _MAX_INSPECT_STDERR_BYTES:
        raise ValueError
    values = json.loads(completed.stdout)
    if not _is_inspect_output_shape(values):
        raise ValueError
    image_id, repo_digests = values
    if product_process_image_reference_type(image_id) != "local_image_id":
        raise ValueError
    if any(product_process_image_reference_type(item) != "repo_digest" for item in repo_digests):
        raise ValueError
    return image_id, tuple(sorted(set(repo_digests)))


def _is_inspect_output_shape(values: object) -> bool:
    """判断`image inspect`的JSON输出是否是`[字符串, [字符串...]]`形状的二元数组。"""
    return (
        isinstance(values, list)
        and len(values) == 2
        and isinstance(values[0], str)
        and isinstance(values[1], list)
        and all(isinstance(item, str) for item in values[1])
    )


def _matches_declared_reference(
    reference_type: ProductProcessImageReferenceType,
    image: str,
    image_id: str,
    repo_digests: tuple[str, ...],
) -> bool:
    """判断引擎报告的镜像是否就是Profile按`reference_type`声明的那个镜像。

    按本机镜像ID声明时比较镜像ID是否相同；按仓库摘要声明时看`image`是否在报告的仓库摘要里。
    """
    if reference_type == "local_image_id":
        return image_id == image
    return image in repo_digests


def _probe_secrets(profile: ProductProcessProfile, provider: SecretProvider) -> None:
    """确认Profile声明的每份凭据现在可解析、版本没变，且名称可以直接用作环境变量名。

    读出的凭据只用于核对，随即清零。
    """
    for reference in profile.secret_refs:
        if _ENVIRONMENT_NAME.fullmatch(reference.name) is None:
            raise KernelError("secret_target_invalid", "Process Profile Secret不能作为环境变量")
        material = provider.resolve(reference.name)
        try:
            if material.name != reference.name or material.version != reference.version:
                raise KernelError("secret_version_changed", "Process Profile Secret版本已经变化")
        finally:
            material.clear()


@dataclass(frozen=True, slots=True)
class AttestedProductProcessProfile:
    """不创建Process Store即可证明的Profile执行边界；不保存Secret明文。"""

    profile: ProductProcessProfile
    engine: ContainerEngineProbe
    image_attestation_sha256: str
    capabilities: ExecutionCapabilityEvidenceV2
    sandbox: SandboxBindingV2
    sandbox_profile: ContainerSandboxProfile
    environment: Mapping[str, str]
    secret_bindings: tuple[SecretVersionBinding, ...]
    executor_evidence_sha256: str


@dataclass(frozen=True, slots=True)
class VerifiedProductProcessProfile(AttestedProductProcessProfile):
    """一次启动内已绑定持久Process Owner的可执行Profile能力。"""

    runtime: ContainerProcessRuntime


@dataclass(frozen=True, slots=True)
class ProductProcessProfileProbeResult:
    """能力可用或诚实省略的互斥探测结果。"""

    profile: ProductProcessProfile
    reason_code: str
    verified: VerifiedProductProcessProfile | None = None


@dataclass(frozen=True, slots=True)
class ProductProcessProfileAttestationResult:
    """Doctor使用的无状态Profile能力证明或稳定省略原因。"""

    profile: ProductProcessProfile
    reason_code: str
    attested: AttestedProductProcessProfile | None = None


def _attested_product_process_profile(
    profile: ProductProcessProfile,
    owner_capability: ProcessCapabilityProbe,
    secrets: SecretProvider,
    *,
    probe_runner: ProfileProbeRunner | None,
) -> AttestedProductProcessProfile:
    """只读证明Profile、引擎、镜像、Sandbox、Owner实现和Secret版本。

    步骤（任何一步失败都抛出`KernelError`，由`probe_product_process_profile_attestation`归并成
    省略原因码）：
    1. Profile的内存上限不低于`_MIN_PROFILE_MEMORY_BYTES`、进程数上限不低于
       `_MIN_PROFILE_PROCESS_COUNT`，否则抛出`profile_limits_unenforceable`；
    2. 探测容器引擎（只支持docker与podman），引擎平台与Process Owner平台不同时抛出
       `process_owner_mismatch`；
    3. 核实镜像以声明的不可变引用存在于本机（`_attest_image`）；
    4. 核对每份凭据仍可解析且版本未变（`_probe_secrets`）；
    5. 构造无网络的容器Sandbox Profile、能力证据与Sandbox绑定；
    6. 把以上事实连同命令环境与凭据绑定汇总成执行器证据摘要。
    第 2 至 4 步会运行容器引擎命令、解析凭据，但不创建Process Store，也不启动容器。
    """

    _require_enforceable_limits(profile)
    path = Path(profile.container_engine)
    engine = _probe_engine(path, probe_runner)
    if engine.platform != owner_capability.platform:
        raise KernelError("process_owner_mismatch", "容器引擎与Process Owner平台不一致")
    image_attestation = _attest_image(path, profile.image, probe_runner or _run_probe)
    _probe_secrets(profile, secrets)
    sandbox_profile = _build_sandbox_profile(profile)
    capabilities = build_capability_evidence_v2(
        platform=engine.platform,
        provider=engine.engine,
        provider_version=engine.server_version,
        sandbox_levels=("container_strong",),
        network_modes=("none",),
        supports_pty=False,
        supports_background=True,
        supports_process_tree=True,
        provider_evidence_digest=engine.digest,
    )
    sandbox = SandboxBindingV2(
        level="container_strong",
        backend=engine.engine,
        backend_version=engine.server_version,
        network="none",
        capability_digest=capabilities.evidence_digest,
        profile_digest=sandbox_profile.digest,
    )
    bindings = _secret_bindings(profile)
    environment = _command_environment(profile)
    evidence = canonical_digest(
        {
            "spec_version": "harnessix.product-process-executor-evidence/v1",
            "profile_sha256": profile.profile_sha256,
            "engine_probe_sha256": engine.digest,
            "image_attestation_sha256": image_attestation,
            "owner_capability_sha256": owner_capability.digest,
            "sandbox_profile_sha256": sandbox_profile.digest,
            "environment": environment,
            "secrets": [item.model_dump(mode="json") for item in bindings],
        }
    )
    return AttestedProductProcessProfile(
        profile=profile,
        engine=engine,
        image_attestation_sha256=image_attestation,
        capabilities=capabilities,
        sandbox=sandbox,
        sandbox_profile=sandbox_profile,
        environment=MappingProxyType(environment),
        secret_bindings=bindings,
        executor_evidence_sha256=evidence,
    )


# Profile资源限制的下限：内存上限低于 64 MiB或进程数上限低于 16 时，限制视为无法执行。
_MIN_PROFILE_MEMORY_BYTES = 64 * 1024 * 1024
_MIN_PROFILE_PROCESS_COUNT = 16
# Profile未声明`tmpfs_bytes`时，容器临时文件系统的大小：64 MiB。
_DEFAULT_TMPFS_BYTES = 64 * 1024 * 1024


def _require_enforceable_limits(profile: ProductProcessProfile) -> None:
    """要求Profile的内存与进程数上限不低于下限，否则抛出`profile_limits_unenforceable`。"""
    if profile.memory_bytes < _MIN_PROFILE_MEMORY_BYTES:
        raise KernelError("profile_limits_unenforceable", "Process Profile资源限制无法执行")
    if profile.process_limit < _MIN_PROFILE_PROCESS_COUNT:
        raise KernelError("profile_limits_unenforceable", "Process Profile资源限制无法执行")


def _probe_engine(path: Path, probe_runner: ProfileProbeRunner | None) -> ContainerEngineProbe:
    """按可执行文件名认出容器引擎并探测它；`probe_runner`为`None`时使用默认的探测方式。

    Raises:
        KernelError: `container_engine_unsupported`，文件名不是docker或podman；以及
            `probe_container_engine`抛出的探测错误。
    """
    engine_kind = _engine(path)
    if probe_runner is None:
        return probe_container_engine(path, engine=engine_kind)
    return probe_container_engine(path, engine=engine_kind, runner=probe_runner)


def _build_sandbox_profile(profile: ProductProcessProfile) -> ContainerSandboxProfile:
    """按Profile声明的资源限制、工作区方式与环境构造容器Sandbox Profile；网络固定为`none`。"""
    limits = SandboxResourceLimits(
        cpus=profile.cpu_limit,
        memory_bytes=profile.memory_bytes,
        pids=profile.process_limit,
        tmpfs_bytes=profile.tmpfs_bytes or _DEFAULT_TMPFS_BYTES,
    )
    network = resolve_network_policy(NetworkPolicy(mode="none"))
    return build_container_sandbox_profile(
        image=profile.image,
        workspace_mode=profile.workspace_mode,
        network=network,
        limits=limits,
        task_dependencies=profile.persistent_dependencies,
        workspace_path=profile.workspace_path or DEFAULT_CONTAINER_WORKSPACE,
        environment=profile.environment,
    )


def _secret_bindings(profile: ProductProcessProfile) -> tuple[SecretVersionBinding, ...]:
    """把Profile声明的每份凭据绑定为同名环境变量，记下名称与版本；不含凭据的值。"""
    return tuple(
        SecretVersionBinding(name=reference.name, version=reference.version, target=reference.name)
        for reference in profile.secret_refs
    )


def _command_environment(profile: ProductProcessProfile) -> dict[str, str]:
    """返回容器内命令的固定环境变量。

    `LANG`与`LC_ALL`都为`C`；Profile启用持久依赖时再加`HARNESSIX_DEPENDENCIES=/harnessix/deps`。
    """
    environment = {"LANG": "C", "LC_ALL": "C"}
    if profile.persistent_dependencies:
        environment["HARNESSIX_DEPENDENCIES"] = "/harnessix/deps"
    return environment


def _profile_probe_reason(error: KernelError) -> str:
    """把探测过程的错误码归并成能力报告里稳定的省略原因码；未列出的一律是`profile_probe_failed`。"""
    reasons = {
        "container_engine_unsupported": "container_engine_unsupported",
        "sandbox_unavailable": "container_unavailable",
        "sandbox_resources_unavailable": "profile_limits_unenforceable",
        "sandbox_binding_invalid": "container_unavailable",
        "container_image_unavailable": "container_image_unavailable",
        "profile_limits_unenforceable": "profile_limits_unenforceable",
        "process_owner_mismatch": "process_owner_unavailable",
        "process_capability_unavailable": "process_owner_unavailable",
        "process_platform_unsupported": "process_owner_unavailable",
        "secret_target_invalid": "secret_target_invalid",
        "secret_unavailable": "secret_unavailable",
        "secret_version_changed": "secret_version_changed",
        "secret_provider_invalid": "secret_unavailable",
    }
    return reasons.get(error.code, "profile_probe_failed")


def probe_product_process_profile_attestation(
    profile: ProductProcessProfile,
    owner_capability: ProcessCapabilityProbe,
    secrets: SecretProvider,
    *,
    probe_runner: ProfileProbeRunner | None = None,
) -> ProductProcessProfileAttestationResult:
    """为Doctor执行无状态只读证明，不创建Lease Store或启动容器。

    会运行容器引擎的命令行（引擎探测与`image inspect`）并解析一次凭据；任何一步失败都不抛出，
    结果里给出省略原因码。

    Args:
        profile: 要证明的容器Profile。
        owner_capability: Process Owner的能力探测结果；平台须与容器引擎一致。
        secrets: 核对凭据版本的Secret Provider。
        probe_runner: 运行探测命令的函数，测试时替换。
    """

    try:
        attested = _attested_product_process_profile(
            profile,
            owner_capability,
            secrets,
            probe_runner=probe_runner,
        )
    except KernelError as error:
        return ProductProcessProfileAttestationResult(
            profile=profile,
            reason_code=_profile_probe_reason(error),
        )
    return ProductProcessProfileAttestationResult(
        profile=profile,
        reason_code="verified",
        attested=attested,
    )


def probe_product_process_profile(
    profile: ProductProcessProfile,
    supervisor: ProcessSupervisor,
    secrets: SecretProvider,
    *,
    probe_runner: ProfileProbeRunner | None = None,
    inspect_runner: InspectRunner | None = None,
    snapshot_root: Path | None = None,
) -> ProductProcessProfileProbeResult:
    """只有全部强能力证明成立才返回可执行Owner；失败不创建Host降级路径。

    快照模式Profile需要宿主快照目录；未提供时该Profile不可执行。

    Args:
        profile: 要探测的容器Profile。
        supervisor: 本次启动的Process Owner；探测通过后命令都经它运行。
        secrets: 核对凭据版本的Secret Provider。
        probe_runner: 运行探测命令的函数，测试时替换。
        inspect_runner: 容器命令构造器用的inspect函数，测试时替换。
        snapshot_root: 存放工作区一次性快照的宿主目录。

    Returns:
        探测结果：通过时带可执行的Profile，否则只有省略原因码；探测失败不抛出。
    """

    attestation = probe_product_process_profile_attestation(
        profile,
        supervisor.capability,
        secrets,
        probe_runner=probe_runner,
    )
    if attestation.attested is None:
        return ProductProcessProfileProbeResult(
            profile=profile,
            reason_code=attestation.reason_code,
        )
    attested = attestation.attested
    if profile.workspace_mode == "snapshot" and snapshot_root is None:
        return ProductProcessProfileProbeResult(
            profile=profile, reason_code="snapshot_root_unavailable"
        )
    path = Path(profile.container_engine)
    builder = (
        ContainerCommandBuilder(path, attested.engine, snapshot_root=snapshot_root)
        if inspect_runner is None
        else ContainerCommandBuilder(
            path, attested.engine, inspect_runner=inspect_runner, snapshot_root=snapshot_root
        )
    )
    verified = VerifiedProductProcessProfile(
        profile=attested.profile,
        engine=attested.engine,
        image_attestation_sha256=attested.image_attestation_sha256,
        capabilities=attested.capabilities,
        sandbox=attested.sandbox,
        sandbox_profile=attested.sandbox_profile,
        environment=attested.environment,
        secret_bindings=attested.secret_bindings,
        executor_evidence_sha256=attested.executor_evidence_sha256,
        runtime=ContainerProcessRuntime(builder, supervisor),
    )
    return ProductProcessProfileProbeResult(
        profile=profile,
        reason_code="verified",
        verified=verified,
    )
