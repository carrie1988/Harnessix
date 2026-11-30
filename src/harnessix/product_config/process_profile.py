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
    ProductProcessProfile,
    SelectorPolicy,
    product_process_image_reference_type,
)

# 运行探测命令的函数：（argv，超时秒数）到已完成的进程；测试用它换掉真实的容器引擎。
ProfileProbeRunner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]
_ENVIRONMENT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
# 一次`image inspect`的时限。
_IMAGE_PROBE_TIMEOUT_SECONDS = 15.0
_IMAGE_INSPECT_FORMAT = "[{{json .Id}},{{json .RepoDigests}}]"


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

    按镜像ID引用时，引擎报告的ID必须就是它；按仓库摘要引用时，它必须在引擎报告的仓库摘要里。
    任何一步失败都报`container_image_unavailable`；不拉取镜像。
    """
    try:
        reference_type = product_process_image_reference_type(image)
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
        if (
            completed.returncode != 0
            or len(completed.stdout.encode("utf-8")) > 64 * 1024
            or len(completed.stderr.encode("utf-8")) > 16 * 1024
        ):
            raise ValueError
        values = json.loads(completed.stdout)
        if (
            not isinstance(values, list)
            or len(values) != 2
            or not isinstance(values[0], str)
            or not isinstance(values[1], list)
            or any(not isinstance(item, str) for item in values[1])
        ):
            raise ValueError
        image_id = values[0]
        if product_process_image_reference_type(image_id) != "local_image_id":
            raise ValueError
        if any(product_process_image_reference_type(item) != "repo_digest" for item in values[1]):
            raise ValueError
        canonical = tuple(sorted(set(values[1])))
        if (reference_type == "local_image_id" and image_id != image) or (
            reference_type == "repo_digest" and image not in canonical
        ):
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
            "repo_digests": canonical,
        }
    )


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
    """只读证明Profile、引擎、镜像、Sandbox、Owner实现和Secret版本。"""

    if profile.memory_bytes < 64 * 1024 * 1024 or profile.process_limit < 16:
        raise KernelError("profile_limits_unenforceable", "Process Profile资源限制无法执行")
    path = Path(profile.container_engine)
    engine_kind = _engine(path)
    engine = (
        probe_container_engine(path, engine=engine_kind)
        if probe_runner is None
        else probe_container_engine(path, engine=engine_kind, runner=probe_runner)
    )
    if engine.platform != owner_capability.platform:
        raise KernelError("process_owner_mismatch", "容器引擎与Process Owner平台不一致")
    image_attestation = _attest_image(path, profile.image, probe_runner or _run_probe)
    _probe_secrets(profile, secrets)
    limits = SandboxResourceLimits(
        cpus=profile.cpu_limit,
        memory_bytes=profile.memory_bytes,
        pids=profile.process_limit,
        tmpfs_bytes=profile.tmpfs_bytes or 64 * 1024 * 1024,
    )
    network = resolve_network_policy(NetworkPolicy(mode="none"))
    sandbox_profile = build_container_sandbox_profile(
        image=profile.image,
        workspace_mode=profile.workspace_mode,
        network=network,
        limits=limits,
        task_dependencies=profile.persistent_dependencies,
        workspace_path=profile.workspace_path or DEFAULT_CONTAINER_WORKSPACE,
        environment=profile.environment,
    )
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
    bindings = tuple(
        SecretVersionBinding(name=reference.name, version=reference.version, target=reference.name)
        for reference in profile.secret_refs
    )
    environment = {"LANG": "C", "LC_ALL": "C"}
    if profile.persistent_dependencies:
        environment["HARNESSIX_DEPENDENCIES"] = "/harnessix/deps"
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
