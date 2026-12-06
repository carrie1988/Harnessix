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
from harnessix.product_config.action_contracts import (
    ProductProcessImageReferenceType,
    ProductProcessProfile,
    SelectorPolicy,
    product_process_image_reference_type,
)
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

# 运行探测命令的函数：（argv，超时秒数）到已完成的进程；测试用它换掉真实的容器引擎。
ProfileProbeRunner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]
# 凭据名必须能直接用作环境变量名：字母或下划线开头，其后只有字母、数字、下划线，
# 总长 1～128 个字符；`_probe_secrets`据此拒绝不能注入为环境变量的凭据。
_ENVIRONMENT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
# 一次`image inspect`的时限。
_IMAGE_PROBE_TIMEOUT_SECONDS = 15.0
# `image inspect`的输出格式：JSON数组`[镜像ID, [仓库摘要...]]`。
_IMAGE_INSPECT_FORMAT = "[{{json .Id}},{{json .RepoDigests}}]"
# `image inspect`输出的上限：标准输出超过 64 KiB、标准错误超过 16 KiB时不再解析，镜像视为不可证明。
_MAX_INSPECT_STDOUT_BYTES = 64 * 1024
# `image inspect`标准错误的UTF-8字节上限：16 KiB，超过时镜像视为不可证明。
_MAX_INSPECT_STDERR_BYTES = 16 * 1024


def process_tool_name(profile_id: str, selector_policy: SelectorPolicy = "none") -> str:
    """容器Profile对应的模型工具名。

    通用命令Profile是`exec_command.<id>`，其余是`run_profile.<id>`。

    Args:
        profile_id: Profile ID。
        selector_policy: Profile的选择器策略；只有`shell_command`得到`exec_command`前缀，
            默认`none`得到`run_profile`前缀。

    Returns:
        `<前缀>.<profile_id>`形式的工具名。
    """
    prefix = "exec_command" if selector_policy == "shell_command" else "run_profile"
    return f"{prefix}.{profile_id}"


def process_executor_id(profile: ProductProcessProfile) -> str:
    """容器Profile在Binding里的执行器标识。

    通用命令Profile是`product.command-profile.<id>`，其余是`product.process-profile.<id>`。
    启动恢复按这两个前缀识别命令类Route，改动格式会让已有的在途Route无法归类。

    Args:
        profile: 容器Profile。

    Returns:
        `product.command-profile.<id>`或`product.process-profile.<id>`。
    """
    prefix = "command-profile" if profile.selector_policy == "shell_command" else "process-profile"
    return f"product.{prefix}.{profile.profile_id}"


def _run_probe(argv: Sequence[str], timeout_seconds: float) -> subprocess.CompletedProcess[str]:
    """运行一条探测命令；环境只有系统默认PATH，不继承进程环境。

    Args:
        argv: 完整的命令行，第一项是容器引擎可执行文件的路径。
        timeout_seconds: 超时，单位秒；超时由`subprocess.run`抛出`subprocess.TimeoutExpired`。

    Returns:
        已结束进程的退出码与文本形式的标准输出、标准错误；退出码非 0 不抛出。
    """
    return subprocess.run(
        argv,
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout_seconds,
        env={"PATH": os.defpath},
    )


def _engine(path: Path) -> ContainerEngineKind:
    """按可执行文件名认出容器引擎；只支持docker与podman，否则报`container_engine_unsupported`。

    文件名不区分大小写，并去掉Windows的`.exe`后缀后再比较。

    Args:
        path: Profile声明的容器引擎可执行文件路径。

    Returns:
        `docker`或`podman`。

    Raises:
        KernelError: `container_engine_unsupported`，文件名不是这两者之一。
    """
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

    Args:
        path: 容器引擎可执行文件路径。
        image: Profile声明的镜像引用，必须是本机镜像ID或仓库摘要。
        runner: 运行`image inspect`的函数。

    Returns:
        引用种类、镜像引用、镜像ID与排序去重后的仓库摘要四项的规范摘要。

    Raises:
        KernelError: `container_image_unavailable`，见上。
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

    Args:
        path: 容器引擎可执行文件路径。
        image: 要检查的镜像引用。
        runner: 运行命令的函数，超时取`_IMAGE_PROBE_TIMEOUT_SECONDS`。

    Returns:
        镜像ID，以及排序并去重后的仓库摘要。

    Raises:
        ValueError: 见上；JSON解析失败时`json.JSONDecodeError`也是`ValueError`。
        subprocess.SubprocessError: 命令超时等运行错误，由`runner`抛出。
        OSError: 引擎可执行文件无法运行，由`runner`抛出。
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
    """判断`image inspect`的JSON输出是否是`[字符串, [字符串...]]`形状的二元数组。

    Args:
        values: `json.loads`解析出的任意值。

    Returns:
        是二元列表、第一项是字符串、第二项是全部元素为字符串的列表（可以为空）时返回真，
        否则返回假。
    """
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

    Args:
        reference_type: Profile声明的引用种类，`local_image_id`或`repo_digest`。
        image: Profile声明的镜像引用。
        image_id: 引擎报告的镜像ID。
        repo_digests: 引擎报告的全部仓库摘要。

    Returns:
        引擎报告的镜像与声明一致时返回真，否则返回假。
    """
    if reference_type == "local_image_id":
        return image_id == image
    return image in repo_digests


def _probe_secrets(profile: ProductProcessProfile, provider: SecretProvider) -> None:
    """确认Profile声明的每份凭据现在可解析、版本没变，且名称可以直接用作环境变量名。

    读出的凭据只用于核对，随即清零。按Profile声明的顺序逐份检查，遇到第一份不合格的
    凭据即抛出。

    Args:
        profile: 声明凭据引用的容器Profile。
        provider: 解析凭据的Secret Provider。

    Raises:
        KernelError: `secret_target_invalid`，凭据名不能用作环境变量名；
            `secret_version_changed`，解析出的名称或版本与声明不同；以及
            `provider.resolve`抛出的错误（例如凭据不存在）。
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
    """不创建Process Store即可证明的Profile执行边界；不保存Secret明文。

    由`_attested_product_process_profile`创建，供Doctor展示与`probe_product_process_profile`
    继续绑定Process Owner；创建后不可变。

    Attributes:
        profile: 被证明的容器Profile。
        engine: 容器引擎的探测结果（种类、平台、服务端版本与探测摘要）。
        image_attestation_sha256: 镜像核实事实的规范摘要（见`_attest_image`）。
        capabilities: 执行能力证据：强容器沙箱、只允许无网络、不支持伪终端、支持后台与
            进程树。
        sandbox: Sandbox绑定，记录沙箱等级、后端与版本、网络`none`以及能力与Profile摘要。
        sandbox_profile: 按Profile资源限制与工作区方式构造的容器Sandbox Profile。
        environment: 容器内命令的固定环境变量（只读映射，见`_command_environment`）。
        secret_bindings: 每份凭据的名称、版本与注入的同名环境变量；不含凭据的值。
        executor_evidence_sha256: 以上事实连同Owner能力摘要汇总成的执行器证据摘要。
    """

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
    """一次启动内已绑定持久Process Owner的可执行Profile能力。

    由`probe_product_process_profile`在证明通过后创建，交给执行器与能力目录使用；只在本次
    启动内有效。

    Attributes:
        runtime: 经本次启动的Process Owner运行容器命令的运行时。
    """

    runtime: ContainerProcessRuntime


@dataclass(frozen=True, slots=True)
class ProductProcessProfileProbeResult:
    """能力可用或诚实省略的互斥探测结果。

    Attributes:
        profile: 被探测的容器Profile。
        reason_code: 探测通过时是`verified`；否则是省略原因码（见`_profile_probe_reason`，
            另有`snapshot_root_unavailable`）。
        verified: 探测通过时的可执行Profile；`None`表示没有通过，此时`reason_code`说明原因。
    """

    profile: ProductProcessProfile
    reason_code: str
    verified: VerifiedProductProcessProfile | None = None


@dataclass(frozen=True, slots=True)
class ProductProcessProfileAttestationResult:
    """Doctor使用的无状态Profile能力证明或稳定省略原因。

    Attributes:
        profile: 被证明的容器Profile。
        reason_code: 证明通过时是`verified`；否则是省略原因码（见`_profile_probe_reason`）。
        attested: 证明通过时的执行边界；`None`表示没有通过，此时`reason_code`说明原因。
    """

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

    Args:
        profile: 要证明的容器Profile。
        owner_capability: Process Owner的能力探测结果，提供平台与能力摘要。
        secrets: 核对凭据版本的Secret Provider。
        probe_runner: 运行探测命令的函数；`None`表示引擎探测用`probe_container_engine`的
            默认方式、`image inspect`用`_run_probe`。

    Returns:
        证明通过的执行边界。

    Raises:
        KernelError: 见上述各步；错误码由调用方归并为省略原因码。
    """

    # 第 1、2 步：资源下限与容器引擎。
    _require_enforceable_limits(profile)
    path = Path(profile.container_engine)
    engine = _probe_engine(path, probe_runner)
    if engine.platform != owner_capability.platform:
        raise KernelError("process_owner_mismatch", "容器引擎与Process Owner平台不一致")
    # 第 3、4 步：镜像与凭据，都只读核对。
    image_attestation = _attest_image(path, profile.image, probe_runner or _run_probe)
    _probe_secrets(profile, secrets)
    # 第 5 步：沙箱与能力证据，网络固定为`none`。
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
    # 第 6 步：执行器证据摘要；任何一项事实变化都会得到不同的摘要。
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
# Profile进程数上限（容器`pids`限制）的下限：16 个进程。
_MIN_PROFILE_PROCESS_COUNT = 16
# Profile未声明`tmpfs_bytes`时，容器临时文件系统的大小：64 MiB。
_DEFAULT_TMPFS_BYTES = 64 * 1024 * 1024


def _require_enforceable_limits(profile: ProductProcessProfile) -> None:
    """要求Profile的内存与进程数上限不低于下限，否则抛出`profile_limits_unenforceable`。

    Args:
        profile: 要检查的容器Profile。

    Raises:
        KernelError: `profile_limits_unenforceable`，`memory_bytes`低于 64 MiB或
            `process_limit`低于 16。
    """
    if profile.memory_bytes < _MIN_PROFILE_MEMORY_BYTES:
        raise KernelError("profile_limits_unenforceable", "Process Profile资源限制无法执行")
    if profile.process_limit < _MIN_PROFILE_PROCESS_COUNT:
        raise KernelError("profile_limits_unenforceable", "Process Profile资源限制无法执行")


def _probe_engine(path: Path, probe_runner: ProfileProbeRunner | None) -> ContainerEngineProbe:
    """按可执行文件名认出容器引擎并探测它；`probe_runner`为`None`时使用默认的探测方式。

    Args:
        path: 容器引擎可执行文件路径。
        probe_runner: 运行探测命令的函数；`None`表示使用`probe_container_engine`的默认方式。

    Returns:
        容器引擎的探测结果。

    Raises:
        KernelError: `container_engine_unsupported`，文件名不是docker或podman；以及
            `probe_container_engine`抛出的探测错误。
    """
    engine_kind = _engine(path)
    if probe_runner is None:
        return probe_container_engine(path, engine=engine_kind)
    return probe_container_engine(path, engine=engine_kind, runner=probe_runner)


def _build_sandbox_profile(profile: ProductProcessProfile) -> ContainerSandboxProfile:
    """按Profile声明的资源限制、工作区方式与环境构造容器Sandbox Profile；网络固定为`none`。

    Args:
        profile: 容器Profile；`tmpfs_bytes`为空时用 64 MiB，`workspace_path`为空时用
            `DEFAULT_CONTAINER_WORKSPACE`。

    Returns:
        新建的容器Sandbox Profile。
    """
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
    """把Profile声明的每份凭据绑定为同名环境变量，记下名称与版本；不含凭据的值。

    Args:
        profile: 声明凭据引用的容器Profile。

    Returns:
        与`profile.secret_refs`同序的凭据版本绑定；没有凭据时是空元组。
    """
    return tuple(
        SecretVersionBinding(name=reference.name, version=reference.version, target=reference.name)
        for reference in profile.secret_refs
    )


def _command_environment(profile: ProductProcessProfile) -> dict[str, str]:
    """返回容器内命令的固定环境变量。

    `LANG`与`LC_ALL`都为`C`；Profile启用持久依赖时再加`HARNESSIX_DEPENDENCIES=/harnessix/deps`。

    Args:
        profile: 容器Profile。

    Returns:
        新建的环境变量字典。
    """
    environment = {"LANG": "C", "LC_ALL": "C"}
    if profile.persistent_dependencies:
        environment["HARNESSIX_DEPENDENCIES"] = "/harnessix/deps"
    return environment


def _profile_probe_reason(error: KernelError) -> str:
    """把探测过程的错误码归并成能力报告里稳定的省略原因码；未列出的一律是`profile_probe_failed`。

    Args:
        error: 探测过程抛出的错误。

    Returns:
        能力报告里的省略原因码。
    """
    # 探测错误码到省略原因码；多个底层错误归到同一个面向用户的原因。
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
        probe_runner: 运行探测命令的函数，测试时替换；`None`表示使用默认方式。

    Returns:
        证明通过时`reason_code`为`verified`并带执行边界；`KernelError`导致失败时只带省略
        原因码。其他类型的异常不在此捕获，照常抛出。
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

    流程：
    1. 做无状态只读证明（见`probe_product_process_profile_attestation`），失败时返回省略原因；
    2. 快照模式而没有快照目录时返回`snapshot_root_unavailable`；
    3. 构造容器命令构造器，并与Process Owner组成运行时，返回可执行的Profile。

    Args:
        profile: 要探测的容器Profile。
        supervisor: 本次启动的Process Owner；探测通过后命令都经它运行。
        secrets: 核对凭据版本的Secret Provider。
        probe_runner: 运行探测命令的函数，测试时替换；`None`表示使用默认方式。
        inspect_runner: 容器命令构造器用的inspect函数，测试时替换；`None`表示使用默认方式。
        snapshot_root: 存放工作区一次性快照的宿主目录；`None`表示没有快照目录，此时快照模式
            的Profile不可执行。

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
