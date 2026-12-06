"""原生进程Profile：不经容器执行Shell命令。

- 外部边界（ADR 0121）：隔离由启动Harnessix的一方提供；只有配置显式声明且App Server环境断言
  `HARNESSIX_EXTERNAL_BOUNDARY=1`时才装配。
- 本机沙箱（ADR 0111）：Seatbelt或bubblewrap在启动时探测并推导策略，计划记为`host_sandboxed`。
- 沙箱外命令（ADR 0113）：没有隔离，如实记为`host_guarded`，每条命令都需用户批准。
任何条件不成立都省略工具并给出原因码，不降级为其他执行方式。

本模块负责三类后端共用的部分：工具名与执行器标识、能力证明、工具描述与Binding、资源解析和
Route核对。沙箱后端特有的探测与argv生成在`native_sandbox`，进程的执行与对账在
`host_process_action`，容器Profile在`process_profile`与`process_action`。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast

from pydantic import BaseModel, JsonValue

from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, RiskLevel, ToolDescriptor
from harnessix.execution.contracts import (
    ExecutionCapabilityEvidenceV2,
    SandboxBindingV2,
    canonical_digest,
)
from harnessix.execution.planner import bind_environment, build_capability_evidence_v2
from harnessix.processes.supervision_contracts import ProcessCapabilityProbe, ProcessSpec
from harnessix.processes.supervision_planner import build_process_spec
from harnessix.processes.supervisor import PosixProcessSupervisor
from harnessix.processes.trusted_output import trusted_process_public_output
from harnessix.product_actions.host_process_action import (
    HostProcessActionExecutor,
    HostProcessBinding,
)
from harnessix.product_actions.native_process_text import (
    CHECK_COMMAND_GUIDANCE,
    boundary_description,
)
from harnessix.product_actions.native_sandbox import (
    NativeSandboxBinding,
    NativeSandboxSite,
    SandboxProbe,
    attest_native_sandbox,
    prepare_sandboxed_argv,
)
from harnessix.product_actions.process_command import (
    HostCommandInput,
    RunCommandInput,
    decode_host_command,
    decode_run_command,
    host_command_schema,
    run_command_schema,
)
from harnessix.product_actions.process_profile import process_tool_name
from harnessix.product_config.action_contracts import ProductNativeProcessProfile
from harnessix.product_config.native_shells import native_owner_problem, shell_command_text
from harnessix.sandbox.native_policy import host_environment
from harnessix.sandbox.native_probe import probe_native_sandbox
from harnessix.thread.approvals import tool_fingerprint
from harnessix.trusted_actions.contracts import (
    ActionRoutePlan,
    CanonicalActionResource,
    TrustedToolBinding,
    build_trusted_tool_binding,
)
from harnessix.trusted_actions.router import (
    ActionPlanningContext,
    ResolvedAction,
    TrustedActionDefinition,
    TrustedActionRouter,
    canonical_action_resource,
)
from harnessix.workspace.contracts import WorkspaceResourceRequest

# App Server环境里这个变量为"1"，才承认“隔离由外部环境提供”的声明。
EXTERNAL_BOUNDARY_ENVIRONMENT = "HARNESSIX_EXTERNAL_BOUNDARY"
# 两类原生命令工具的合同版本，写入工具描述的version（后接`:`与Profile摘要的前 24 个字符）。
# 沙箱内与外部边界命令用`NATIVE_COMMAND_VERSION`，沙箱外命令用`HOST_COMMAND_VERSION`。
NATIVE_COMMAND_VERSION = "harnessix.native-command/v2"
HOST_COMMAND_VERSION = "harnessix.host-command/v2"  # 沙箱外命令工具的合同版本
# 沙箱外命令工具名的前缀：host_command.<profile_id>。
HOST_COMMAND_PREFIX = "host_command"
# 命令的基础环境；Profile预设同名变量时以预设为准。
_BASE_ENVIRONMENT: Mapping[str, str] = MappingProxyType(
    {"LANG": "C", "LC_ALL": "C", "PATH": "/usr/bin:/bin"}
)
# 按`workspace_id`返回该Workspace根目录绝对路径的函数，由App Server装配时提供。
WorkspaceRootResolver = Callable[[str], Path]
# 沙箱启动前即可确定、不会产生副作用的失败（ADR 0111第5节）。
_SANDBOX_PREFLIGHT_CODES = frozenset(
    {
        "sandbox_backend_changed",
        "sandbox_path_invalid",
        "sandbox_policy_too_large",
        "workspace_secret_files_unmaskable",
    }
)


@dataclass(frozen=True, slots=True)
class AttestedNativeProcessProfile:
    """不创建Process Store即可证明的执行边界，供诊断与运行时共用。

    由`attest_native_process_profile`生成，不可变。各字段都进入Action Route的安全绑定，
    `_validate_route`在执行前逐项核对。
    """

    # 被证明的原生Profile。
    profile: ProductNativeProcessProfile
    # 执行能力证据：平台、Provider、可用的沙箱级别与网络模式，以及证据摘要。
    capabilities: ExecutionCapabilityEvidenceV2
    # 沙箱绑定：级别（`host_guarded`或本机沙箱级别）、后端、网络策略与Profile摘要。
    sandbox: SandboxBindingV2
    # 命令进程的完整环境变量（只读映射），已排除`secret_names`列出的凭据变量。
    environment: Mapping[str, str]
    # Profile、能力证据与沙箱绑定三者摘要的规范摘要，64 个小写十六进制字符。
    executor_evidence_sha256: str
    # 仅本机沙箱后端；外部边界为None。
    native_sandbox: NativeSandboxBinding | None


@dataclass(frozen=True, slots=True)
class VerifiedNativeProcessProfile(AttestedNativeProcessProfile):
    """一次启动内已绑定Process Owner、可执行的原生命令Profile。

    `supervisor`标注为`PosixProcessSupervisor`；Windows的Supervisor是它的子类，沙箱外命令在
    Windows上同样经它执行。
    """

    # 本次启动的Process Owner，命令经它启动、监督与对账。
    supervisor: PosixProcessSupervisor


@dataclass(frozen=True, slots=True)
class NativeProcessProfileProbeResult:
    """能力可用或诚实省略的互斥探测结果。

    由`probe_native_process_profile`生成：`reason_code`为`verified`时`verified`一定有值，
    否则`verified`为None，工具被省略。
    """

    # 被探测的原生Profile。
    profile: ProductNativeProcessProfile
    # 探测结论：`verified`表示可用；其余值是省略原因码，例如`process_owner_unavailable`、
    # `external_boundary_unasserted`、`native_sandbox_site_unavailable`。
    reason_code: str
    # 可执行的Profile；省略时为None。
    verified: VerifiedNativeProcessProfile | None = None


def native_process_executor_id(profile: ProductNativeProcessProfile) -> str:
    """原生与容器命令Profile同属命令类身份（ID互不重复），公开输出合同与启动恢复按此识别。

    沙箱外命令（ADR 0113）用独立身份，不被`exec_command.`前缀的自动批准规则覆盖。

    Args:
        profile: 原生Profile。

    Returns:
        沙箱外命令为`product.host-command.<profile_id>`，其余为`product.command-profile.<profile_id>`。
    """

    if profile.backend == "host":
        return f"product.host-command.{profile.profile_id}"
    return f"product.command-profile.{profile.profile_id}"


def native_tool_name(profile: ProductNativeProcessProfile) -> str:
    """返回原生Profile对应的模型工具名。

    Args:
        profile: 原生Profile。

    Returns:
        沙箱外命令是`host_command.<profile_id>`，其余是`exec_command.<profile_id>`。
    """
    if profile.backend == "host":
        return f"{HOST_COMMAND_PREFIX}.{profile.profile_id}"
    return process_tool_name(profile.profile_id, "shell_command")


def attest_native_process_profile(
    profile: ProductNativeProcessProfile,
    owner_capability: ProcessCapabilityProbe | None,
    *,
    environ: Mapping[str, str],
    site: NativeSandboxSite | None = None,
    secret_names: tuple[str, ...] = (),
    sandbox_probe: SandboxProbe = probe_native_sandbox,
) -> tuple[str, AttestedNativeProcessProfile | None]:
    """按后端证明执行边界；返回原因码与证明，不成立时不降级。

    不创建任何Store、不启动命令；沙箱后端会运行后端探测（Seatbelt另跑一次空命令预检）。

    先要求Process Owner可用且支持该后端，再按后端分别证明：`host`（沙箱外命令）见`_attest_host`；
    `external_boundary`见`_attest_external_boundary`；其余（本机沙箱）须提供`site`，见
    `_attest_sandboxed`。

    Args:
        profile: 要证明的原生Profile。
        owner_capability: Process Owner的能力探测结果；None表示Owner不可用。
        environ: App Server的环境：外部边界断言、沙箱与沙箱外命令的环境都由它推导。
        site: 工作区与状态目录的位置；沙箱后端必须提供。
        secret_names: 不得传入命令环境的凭据变量名。
        sandbox_probe: 探测本机沙箱后端的函数，测试时替换。

    Returns:
        （原因码，证明）：成立时原因码是`verified`；不成立时证明为None，原因码说明缺了什么。
    """

    problem = native_owner_problem(owner_capability, profile.backend)
    if problem is not None or owner_capability is None:
        return problem or "process_owner_unavailable", None
    if profile.backend == "host":
        return "verified", _attest_host(profile, owner_capability, environ, secret_names)
    if profile.backend != "external_boundary":
        if site is None:
            return "native_sandbox_site_unavailable", None
        return _attest_sandboxed(
            profile,
            owner_capability,
            environ=environ,
            site=site,
            secret_names=secret_names,
            sandbox_probe=sandbox_probe,
        )
    return _attest_external_boundary(profile, owner_capability, environ)


def _attest_external_boundary(
    profile: ProductNativeProcessProfile,
    owner_capability: ProcessCapabilityProbe,
    environ: Mapping[str, str],
) -> tuple[str, AttestedNativeProcessProfile | None]:
    """证明外部边界后端：命令在启动方提供的任务环境里执行。

    只有启动方把环境变量`HARNESSIX_EXTERNAL_BOUNDARY`（`EXTERNAL_BOUNDARY_ENVIRONMENT`）设为`1`时才
    成立，否则返回`external_boundary_unasserted`。成立时级别记为`host_guarded`、网络记为`full`（Harnessix
    不证明断网），命令环境是固定基础环境加Profile预设。

    Args:
        profile: 后端为`external_boundary`的原生Profile。
        owner_capability: 已确认可用的Process Owner能力探测结果。
        environ: App Server的环境，只读取`HARNESSIX_EXTERNAL_BOUNDARY`。

    Returns:
        （原因码，证明）：成立时为（`verified`，证明），否则为（`external_boundary_unasserted`，None）。
    """
    if environ.get(EXTERNAL_BOUNDARY_ENVIRONMENT) != "1":
        return "external_boundary_unasserted", None
    environment = MappingProxyType({**_BASE_ENVIRONMENT, **dict(profile.environment)})
    capabilities = build_capability_evidence_v2(
        platform="posix",
        provider="external-boundary",
        provider_version="1",
        sandbox_levels=("host_guarded",),
        network_modes=("full",),
        supports_pty=False,
        supports_background=False,
        supports_process_tree=True,
        provider_evidence_digest=owner_capability.digest,
    )
    sandbox = SandboxBindingV2(
        level="host_guarded",
        backend="host",
        backend_version="1",
        network="full",
        capability_digest=capabilities.evidence_digest,
        profile_digest=canonical_digest(
            {
                "spec_version": "harnessix.native-boundary-profile/v1",
                "profile_sha256": profile.profile_sha256,
                "boundary": profile.backend,
                "owner_capability_sha256": owner_capability.digest,
                "environment": dict(environment),
            }
        ),
    )
    evidence = canonical_digest(
        {
            "spec_version": "harnessix.product-native-executor-evidence/v1",
            "profile_sha256": profile.profile_sha256,
            "capability_sha256": capabilities.evidence_digest,
            "sandbox_sha256": canonical_digest(sandbox.model_dump(mode="json")),
        }
    )
    return "verified", AttestedNativeProcessProfile(
        profile=profile,
        capabilities=capabilities,
        sandbox=sandbox,
        environment=environment,
        executor_evidence_sha256=evidence,
        native_sandbox=None,
    )


def _attest_host(
    profile: ProductNativeProcessProfile,
    owner_capability: ProcessCapabilityProbe,
    environ: Mapping[str, str],
    secret_names: tuple[str, ...],
) -> AttestedNativeProcessProfile:
    """证明沙箱外命令后端：如实记为host_guarded/host/full；每条都需用户批准（ADR 0113第2.2节）。

    这一后端没有隔离可证明，所以总是成立。命令环境由`host_environment`从App Server环境推导，
    去掉`secret_names`列出的凭据变量并叠加Profile预设。

    Args:
        profile: 后端为`host`的原生Profile。
        owner_capability: 已确认可用的Process Owner能力探测结果。
        environ: App Server的环境。
        secret_names: 不得传入命令环境的凭据变量名。

    Returns:
        沙箱外命令的证明。
    """

    environment = host_environment(environ, presets=profile.environment, secret_names=secret_names)
    capabilities = build_capability_evidence_v2(
        platform=owner_capability.platform,
        provider="host",
        provider_version="1",
        sandbox_levels=("host_guarded",),
        network_modes=("full",),
        supports_pty=False,
        supports_background=False,
        supports_process_tree=True,
        provider_evidence_digest=owner_capability.digest,
    )
    sandbox = SandboxBindingV2(
        level="host_guarded",
        backend="host",
        backend_version="1",
        network="full",
        capability_digest=capabilities.evidence_digest,
        profile_digest=canonical_digest(
            {
                "spec_version": "harnessix.native-host-profile/v1",
                "profile_sha256": profile.profile_sha256,
                "owner_capability_sha256": owner_capability.digest,
                "environment": dict(environment),
            }
        ),
    )
    evidence = canonical_digest(
        {
            "spec_version": "harnessix.product-native-executor-evidence/v1",
            "profile_sha256": profile.profile_sha256,
            "capability_sha256": capabilities.evidence_digest,
            "sandbox_sha256": canonical_digest(sandbox.model_dump(mode="json")),
        }
    )
    return AttestedNativeProcessProfile(
        profile=profile,
        capabilities=capabilities,
        sandbox=sandbox,
        environment=environment,
        executor_evidence_sha256=evidence,
        native_sandbox=None,
    )


def _attest_sandboxed(
    profile: ProductNativeProcessProfile,
    owner_capability: ProcessCapabilityProbe,
    *,
    environ: Mapping[str, str],
    site: NativeSandboxSite,
    secret_names: tuple[str, ...],
    sandbox_probe: SandboxProbe,
) -> tuple[str, AttestedNativeProcessProfile | None]:
    """证明本机沙箱后端：探测与策略推导交给`native_sandbox`，这里补上执行器证据摘要。

    Args:
        profile: 后端为本机沙箱（Seatbelt或bubblewrap）的原生Profile。
        owner_capability: 已确认可用的Process Owner能力探测结果。
        environ: App Server的环境。
        site: Workspace与状态目录的位置，用于推导沙箱的读写策略。
        secret_names: 不得传入命令环境的凭据变量名。
        sandbox_probe: 探测本机沙箱后端的函数。

    Returns:
        （原因码，证明）：成立时为（`verified`，证明）；不成立时证明为None，原因码由
        `attest_native_sandbox`给出。
    """
    reason, attested = attest_native_sandbox(
        profile,
        owner_capability,
        environ=environ,
        site=site,
        secret_names=secret_names,
        probe=sandbox_probe,
    )
    if attested is None:
        return reason, None
    evidence = canonical_digest(
        {
            "spec_version": "harnessix.product-native-executor-evidence/v1",
            "profile_sha256": profile.profile_sha256,
            "capability_sha256": attested.capabilities.evidence_digest,
            "sandbox_sha256": canonical_digest(attested.sandbox.model_dump(mode="json")),
        }
    )
    return "verified", AttestedNativeProcessProfile(
        profile=profile,
        capabilities=attested.capabilities,
        sandbox=attested.sandbox,
        environment=attested.environment,
        executor_evidence_sha256=evidence,
        native_sandbox=attested.binding,
    )


def probe_native_process_profile(
    profile: ProductNativeProcessProfile,
    supervisor: object,
    *,
    environ: Mapping[str, str],
    site: NativeSandboxSite | None = None,
    secret_names: tuple[str, ...] = (),
    sandbox_probe: SandboxProbe = probe_native_sandbox,
) -> NativeProcessProfileProbeResult:
    """证明成立且Owner为POSIX Process Owner时返回可执行Profile，否则诚实省略。

    Windows的Supervisor是`PosixProcessSupervisor`的子类，同样满足这里的类型检查；哪个平台
    能用哪个后端由证明步骤决定。探测失败不抛出，结果里给出省略原因码。

    Args:
        profile: 要探测的原生Profile。
        supervisor: 本次启动的Process Owner；没有或类型不符时结果为`process_owner_unavailable`。
        environ: App Server的环境。
        site: 工作区与状态目录的位置；沙箱后端必须提供。
        secret_names: 不得传入命令环境的凭据变量名。
        sandbox_probe: 探测本机沙箱后端的函数，测试时替换。

    Returns:
        探测结果：成立时`reason_code`为`verified`并带可执行Profile；否则只有省略原因码。
    """

    if not isinstance(supervisor, PosixProcessSupervisor):
        return NativeProcessProfileProbeResult(profile, "process_owner_unavailable")
    reason, attested = attest_native_process_profile(
        profile,
        supervisor.capability,
        environ=environ,
        site=site,
        secret_names=secret_names,
        sandbox_probe=sandbox_probe,
    )
    if attested is None:
        return NativeProcessProfileProbeResult(profile, reason)
    verified = VerifiedNativeProcessProfile(
        profile=attested.profile,
        capabilities=attested.capabilities,
        sandbox=attested.sandbox,
        environment=attested.environment,
        executor_evidence_sha256=attested.executor_evidence_sha256,
        native_sandbox=attested.native_sandbox,
        supervisor=supervisor,
    )
    return NativeProcessProfileProbeResult(profile, "verified", verified)


def native_process_descriptor(profile: ProductNativeProcessProfile) -> ToolDescriptor:
    """由原生Profile确定性地生成展示给模型的工具描述；沙箱外命令另要求必填的`reason`。

    说明里如实写出该后端的读写与网络边界。描述进入工具指纹与Binding：改动说明文字即改变Binding。

    Args:
        profile: 原生Profile。

    Returns:
        工具描述：名称见`native_tool_name`；效果类别为非幂等写、高风险、需要批准与幂等键、
        支持对账、不支持并行调用。
    """
    host = profile.backend == "host"
    return ToolDescriptor(
        name=native_tool_name(profile),
        version=f"{HOST_COMMAND_VERSION if host else NATIVE_COMMAND_VERSION}:"
        f"{profile.profile_sha256[:24]}",
        description=(
            f"在当前环境中执行Shell命令“{profile.description}”（{profile.profile_id} "
            f'{profile.version}）；必填"cmd"'
            + ('和"reason"' if host else "")
            + f'，"profile"可省略（工具名已确定，传入时须为"{profile.profile_id}"）。'
            + "cmd必须非空白，允许管道、重定向和多行，不含NUL且最多16384 UTF-8字节。"
            + boundary_description(profile)
            + CHECK_COMMAND_GUIDANCE
            + (
                "预设环境变量：" + "、".join(name for name, _ in profile.environment) + "。"
                if profile.environment
                else ""
            )
            + "失败先看diagnostic_preview；完整时不重读日志Artifact。"
        ),
        input_schema=(
            host_command_schema(profile.profile_id)
            if host
            else run_command_schema(profile.profile_id)
        ),
        effect_class=EffectClass.NON_IDEMPOTENT_WRITE,
        risk_level=RiskLevel.HIGH,
        requires_idempotency=True,
        requires_approval=True,
        supports_reconciliation=True,
        supports_parallel_calls=False,
    )


def native_process_binding(profile: ProductNativeProcessProfile) -> TrustedToolBinding:
    """从固定Profile构造稳定Binding，供运行时和无状态诊断共同复用。

    Args:
        profile: 原生Profile。

    Returns:
        内置来源（`harnessix.product`）的可信工具Binding，恢复方式为`durable_ledger`，
        执行器标识见`native_process_executor_id`。
    """

    descriptor = native_process_descriptor(profile)
    return build_trusted_tool_binding(
        source="builtin",
        source_id="harnessix.product",
        tool=descriptor.name,
        tool_version=descriptor.version,
        tool_fingerprint=tool_fingerprint(descriptor),
        input_schema_sha256=canonical_digest(descriptor.input_schema),
        effect_class=descriptor.effect_class,
        risk_level=descriptor.risk_level,
        recovery_mode="durable_ledger",
        executor_id=native_process_executor_id(profile),
    )


def _decode(
    profile: ProductNativeProcessProfile, arguments: dict[str, JsonValue]
) -> RunCommandInput:
    """按后端选用解码器解析命令参数：沙箱外命令带`reason`，其余只有`cmd`。

    Args:
        profile: 原生Profile。
        arguments: 模型给出的工具参数。

    Returns:
        沙箱外命令为`HostCommandInput`，其余为`RunCommandInput`。

    Raises:
        pydantic.ValidationError: 参数不符合合同。
        ValueError: 参数无法序列化，或显式给出的`profile`与本Profile不同。
    """
    if profile.backend == "host":
        return decode_host_command(profile.profile_id, arguments)
    return decode_run_command(profile.profile_id, arguments)


def _checked_arguments(value: BaseModel, owner: VerifiedNativeProcessProfile) -> RunCommandInput:
    """把Router交来的参数模型重新按本Profile的合同解码。

    Args:
        value: Router解码得到的参数模型。
        owner: 已验证的原生Profile。

    Returns:
        按本Profile重新解码的命令参数。

    Raises:
        KernelError: `process_profile_arguments_invalid`，参数不符合本Profile的合同。
    """
    try:
        dumped = cast(dict[str, JsonValue], value.model_dump(mode="json"))
        return _decode(owner.profile, dumped)
    except (ValueError, TypeError):
        raise KernelError(
            "process_profile_arguments_invalid", "Process Profile参数类型不一致"
        ) from None


def resolve_native_command(
    owner: VerifiedNativeProcessProfile,
    arguments: RunCommandInput,
    context: ActionPlanningContext,
) -> ResolvedAction:
    """绑定Profile、Owner能力、工作区访问、额外可写目录与网络（沙箱断网时不声明网络资源）。

    Args:
        owner: 已验证的原生Profile。
        arguments: 已解码的命令参数。
        context: 规划Context；它的沙箱、能力与环境必须就是该Profile探测得到的那一组，
            且不带凭据与外部目录。

    Returns:
        这次调用声明使用的资源；工作区按Profile的模式声明为写或只读。

    Raises:
        KernelError: `process_profile_context_mismatch`，Context不是该Profile的那一组。
    """

    # 规划Context必须正是本Profile探测得到的那一组，且不带凭据与外部目录。
    if (
        context.cwd != "."
        or context.capabilities != owner.capabilities
        or context.sandbox != owner.sandbox
        or dict(context.environment) != dict(owner.environment)
        or context.secrets
        or context.external_roots is not None
    ):
        raise KernelError("process_profile_context_mismatch", "Process Profile规划上下文不匹配")
    profile = owner.profile
    # 声明的资源：执行本Profile的进程、Workspace、每个额外可写目录，以及（不断网时）网络。
    access: Literal["read", "write"] = "write" if profile.workspace_mode == "read_write" else "read"
    resources = [
        canonical_action_resource(
            kind="process",
            access="execute",
            identifier={"profile": profile.profile_id},
            attributes={
                "profile_sha256": profile.profile_sha256,
                "owner_capability_sha256": owner.supervisor.capability.digest,
                "cmd": arguments.cmd,
                **({"reason": arguments.reason} if isinstance(arguments, HostCommandInput) else {}),
            },
        ),
        canonical_action_resource(
            kind="workspace",
            access=access,
            identifier={"location": "workspace", "path": "."},
            attributes={"mount": profile.backend},
        ),
    ]
    resources.extend(
        canonical_action_resource(
            kind="external",
            access="write",
            identifier={"location": "native-write-root", "path": root},
            attributes={"mount": profile.backend},
        )
        for root in profile.write_roots
    )
    if owner.sandbox.network != "none":
        resources.append(
            canonical_action_resource(
                kind="network",
                access="connect",
                identifier={"policy": owner.sandbox.network},
                attributes={"enforcement": profile.backend},
            )
        )
    return ResolvedAction(
        resources=tuple(resources),
        workspace_resources=(WorkspaceResourceRequest(path=".", access=access),),
    )


def _expected_resources(
    owner: VerifiedNativeProcessProfile,
    workspace_root: WorkspaceRootResolver,
    route: ActionRoutePlan,
    arguments: RunCommandInput,
) -> tuple[CanonicalActionResource, ...]:
    """按本Profile当前的证明，为Route里的Workspace重新解析这次调用应有的资源声明。

    用本Profile的沙箱、能力与环境组成规划Context调用`resolve_native_command`；进程资源的属性
    因此带上当前的Profile摘要与Owner能力摘要。只读，没有副作用。

    Args:
        owner: 已验证的原生Profile。
        workspace_root: 按`workspace_id`解析Workspace根目录的函数。
        route: 待执行的Action Route，只取其中的Workspace标识。
        arguments: 已按本Profile解码的命令参数。

    Returns:
        按（种类、访问方式、标识摘要、属性摘要）排序的资源声明，与Route里保存的顺序规则相同。

    Raises:
        KernelError: `process_profile_context_mismatch`，重新解析时规划Context不匹配；以及
            `workspace_root`解析Workspace时的错误（例如`product_workspace_mismatch`）。
    """
    resolved = resolve_native_command(
        owner,
        arguments,
        ActionPlanningContext(
            workspace_root=workspace_root(route.execution.workspace.workspace_id),
            sandbox=owner.sandbox,
            capabilities=owner.capabilities,
            environment=owner.environment,
        ),
    )
    return tuple(
        sorted(
            resolved.resources,
            key=lambda item: (
                item.kind,
                item.access,
                item.identifier_sha256,
                item.attributes_sha256,
            ),
        )
    )


def _route_matches_attestation(
    owner: VerifiedNativeProcessProfile,
    route: ActionRoutePlan,
    expected: tuple[CanonicalActionResource, ...],
) -> bool:
    """判断Route冻结的执行事实是否仍是本Profile当前证明的那一组；纯比较，没有副作用。

    比较四项：资源声明（进程资源属性含Profile摘要与Owner能力摘要，网络资源含沙箱网络策略）、
    能力证据、沙箱绑定、按平台绑定后的命令环境。升级改变Owner实现、沙箱后端或命令环境变化时
    其中至少一项不同。执行器的`_validate_route`与Router执行前的`_verify_route_current`都用它，
    两处判断不会分叉。

    Args:
        owner: 已验证的原生Profile，提供当前的能力、沙箱与环境。
        route: 待核对的Action Route。
        expected: `_expected_resources`按当前证明重新解析的资源声明。

    Returns:
        四项全部相同时为True。
    """
    return (
        route.resources == expected
        and route.execution.capabilities == owner.capabilities
        and route.execution.sandbox == owner.sandbox
        and route.execution.environment
        == bind_environment(owner.environment, platform=owner.capabilities.platform)
    )


def _validate_route(
    owner: VerifiedNativeProcessProfile,
    workspace_root: WorkspaceRootResolver,
    route: ActionRoutePlan,
    arguments: RunCommandInput,
) -> None:
    """重新解析公共参数并核对Action Route的全部安全绑定；执行器在Claim之后的最后一道核对。

    流程：
    1. 用Route里的Workspace与本Profile的沙箱、能力、环境重新解析应有的资源声明
       （`_expected_resources`）；
    2. 逐项比较Route的工具名、执行器标识、调用参数、执行事实（`_route_matches_attestation`）
       与凭据，任何一项不同都拒绝。
    这一步防止批准后的Route被换成别的命令、别的Profile或更宽的资源与环境。执行事实不再成立的
    计划正常情况下已被Router在Claim之前以`execution_plan_stale`结束（`_verify_route_current`）。

    Args:
        owner: 已验证的原生Profile。
        workspace_root: 按`workspace_id`解析Workspace根目录的函数。
        route: 待执行的Action Route。
        arguments: 已按本Profile解码的命令参数。

    Raises:
        KernelError: `native_process_plan_mismatch`，Route与本Profile应有的绑定不一致；
            `process_profile_context_mismatch`，重新解析时规划Context不匹配。
    """

    # 1. 用Route里的Workspace重新解析应有的资源声明。
    expected = _expected_resources(owner, workspace_root, route, arguments)
    # 2. 逐项比较Route的安全绑定，任何一项不同都拒绝。
    descriptor = native_process_descriptor(owner.profile)
    if (
        route.binding.tool != descriptor.name
        or route.binding.executor_id != native_process_executor_id(owner.profile)
        or route.invocation.arguments != arguments.model_dump(mode="json")
        or not _route_matches_attestation(owner, route, expected)
        or route.execution.secrets
    ):
        raise KernelError("native_process_plan_mismatch", "原生Process Profile与Action Route不匹配")


def _verify_route_current(
    owner: VerifiedNativeProcessProfile,
    workspace_root: WorkspaceRootResolver,
    route: ActionRoutePlan,
    arguments: BaseModel,
) -> None:
    """Router执行前（Claim之前）的复核：Route冻结的执行事实必须仍是本Profile当前证明的那一组。

    升级会改变Owner实现摘要（Owner源码与解释器身份），沙箱后端或命令环境也可能在两次启动之间
    变化；升级前规划、升级后才批准的计划因此不再成立。在这里发现时Router以`ready→failed`
    （`execution_plan_stale`）结束计划，执行器不被调用；留到执行器的`_validate_route`才发现，
    Route已被Claim，确定没有执行的命令会被记成未知效果。

    流程：
    1. 按本Profile的合同重新解码参数；
    2. 按当前证明重新解析应有的资源声明（`_expected_resources`）；
    3. 用`_route_matches_attestation`比较执行事实，不同则抛出`execution_plan_stale`。
    工具名、执行器标识由Router的绑定复核保证；调用参数与凭据的一致性仍由`_validate_route`兜底。

    Args:
        owner: 已验证的原生Profile，即本次启动注册的那一份。
        workspace_root: 按`workspace_id`解析Workspace根目录的函数。
        route: Router待执行的Action Route。
        arguments: Router按注册解码器还原的参数。

    Raises:
        KernelError: `execution_plan_stale`，执行事实已与当前证明不一致；第 1、2 步的错误原样
            传出（`process_profile_arguments_invalid`、`process_profile_context_mismatch`、
            `product_workspace_mismatch`）。
    """
    checked = _checked_arguments(arguments, owner)
    expected = _expected_resources(owner, workspace_root, route, checked)
    if not _route_matches_attestation(owner, route, expected):
        raise KernelError(
            "execution_plan_stale", "原生命令计划绑定的Owner实现、沙箱或环境已与当前宿主证明不一致"
        )


def _process_spec(
    owner: VerifiedNativeProcessProfile, route: ActionRoutePlan, arguments: RunCommandInput
) -> ProcessSpec:
    """由Profile固定的Shell与批准的命令派生进程规格；沙箱后端在这里包上沙箱启动器的argv。

    包沙箱argv有副作用：复核后端可执行文件没有变化，并清空私有TMPDIR。

    Args:
        owner: 已验证的原生Profile。
        route: 已核对的Action Route，提供`plan_id`作为进程标识。
        arguments: 已批准的命令参数。

    Returns:
        前台、管道输出、关闭标准输入的argv进程规格；时限与输出上限取自Profile。

    Raises:
        KernelError: 由`prepare_sandboxed_argv`抛出：`sandbox_backend_changed`（沙箱后端可执行
            文件缺失或已变化），以及准备私有临时目录、生成策略argv时的错误。
    """
    profile = owner.profile
    command = (profile.program, *profile.arguments, shell_command_text(profile, arguments.cmd))
    if owner.native_sandbox is not None:
        command = prepare_sandboxed_argv(owner.native_sandbox, command)
    return build_process_spec(
        invocation="argv",
        argv=command,
        terminal="pipe",
        stdin="closed",
        lifecycle="foreground",
        timeout_seconds=profile.timeout_seconds,
        output_bytes=profile.max_output_bytes,
        input_bytes=0,
        process_id=route.execution.plan_id,
    )


def _binding(
    owner: VerifiedNativeProcessProfile, workspace_root: WorkspaceRootResolver
) -> HostProcessBinding:
    """构造沙箱外进程执行器使用的Binding：参数复核、Route核对、进程规格与公开输出。

    与容器命令工具一致：非零退出码报为失败，输出带诊断预览。`preflight_codes`列出的错误在
    启动进程之前就能确定；进程没有Lease时遇到这些错误，执行器记为确定没有执行的失败
    （`process_preflight_failed`），而不是结果未知。

    Args:
        owner: 已验证的原生Profile。
        workspace_root: 按`workspace_id`解析Workspace根目录的函数。

    Returns:
        执行器Binding。
    """

    return HostProcessBinding(
        label=owner.profile.profile_id,
        supervisor=owner.supervisor,
        environment=owner.environment,
        check_arguments=lambda value: _checked_arguments(value, owner),
        validate_route=lambda route, arguments: _validate_route(
            owner, workspace_root, route, cast(RunCommandInput, arguments)
        ),
        process_spec=lambda route, arguments: _process_spec(
            owner, route, cast(RunCommandInput, arguments)
        ),
        workspace=lambda route: workspace_root(route.execution.workspace.workspace_id),
        public_output=trusted_process_public_output,
        nonzero_exit_fails=True,
        preflight_codes=frozenset(
            {"native_process_plan_mismatch", "product_workspace_mismatch"}
            | _SANDBOX_PREFLIGHT_CODES
        ),
    )


def build_native_process_definition(
    owner: VerifiedNativeProcessProfile,
    router: TrustedActionRouter,
    workspace_root: WorkspaceRootResolver,
) -> tuple[TrustedActionDefinition, HostProcessActionExecutor, ToolDescriptor]:
    """从同一Schema构造Descriptor、Router Binding与执行器。

    Args:
        owner: 已验证的原生Profile。
        router: 可信Action Router，执行器经它提交与对账。
        workspace_root: 按`workspace_id`解析Workspace根目录的函数。

    Returns:
        （Router注册用的定义，执行器，展示给模型的工具描述）；三者出自同一份Profile。
    """

    descriptor = native_process_descriptor(owner.profile)
    binding = native_process_binding(owner.profile)
    executor = HostProcessActionExecutor(_binding(owner, workspace_root), router)

    def decode(arguments: dict[str, JsonValue]) -> BaseModel:
        """按本Profile的合同解码模型给出的工具参数。

        Args:
            arguments: 模型给出的工具参数。

        Returns:
            解码后的命令参数。
        """
        return _decode(owner.profile, arguments)

    def resolve(arguments: BaseModel, context: ActionPlanningContext) -> ResolvedAction:
        """重新解码参数后声明这次调用使用的资源。

        Args:
            arguments: Router解码得到的参数模型。
            context: 规划Context。

        Returns:
            这次调用声明使用的资源。
        """
        return resolve_native_command(owner, _checked_arguments(arguments, owner), context)

    definition = TrustedActionDefinition(
        binding=binding,
        input_model=HostCommandInput if owner.profile.backend == "host" else RunCommandInput,
        resolve=resolve,
        executor=executor,
        input_schema=descriptor.input_schema,
        decode_arguments=decode,
        verify_plan_current=lambda route, arguments: _verify_route_current(
            owner, workspace_root, route, arguments
        ),
    )
    return definition, executor, descriptor
