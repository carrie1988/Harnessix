"""受监督进程：绑定Process意图、平台能力与Execution Plan。

本模块只做构建与核对，不启动进程，也不读写存储：
- `build_process_spec`、`build_process_capability`、`build_process_launch_binding`各自构造一份带自摘
  要的合同；
- `prepare_process_lease`核对Spec、能力、启动绑定与计划互相一致，给出prepared状态的Lease初值；
- `materialize_owner_environment`在启动前核对实际环境与Secret，得到交给Owner的完整环境。

各构建函数手工列出摘要负载。它必须与合同自身导出的字段完全一致（合同校验器会重新计算并比较），
新增字段时两处都要改。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from pydantic import JsonValue, ValidationError

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import EnvironmentBinding, ExecutionPlanV2, canonical_digest
from harnessix.execution.planner import bind_environment
from harnessix.processes.supervision_contracts import (
    ProcessCapabilityProbe,
    ProcessInput,
    ProcessInvocation,
    ProcessLaunchBinding,
    ProcessLaunchKind,
    ProcessLease,
    ProcessLifecycle,
    ProcessSpec,
    ProcessTerminal,
    empty_process_output,
)
from harnessix.secrets.provider import ResolvedSecretEnvironment
from harnessix.tools.contracts import Revision
from harnessix.workspace.contracts import PlatformKind


def build_process_spec(
    *,
    invocation: ProcessInvocation,
    argv: tuple[str, ...] = (),
    shell_source: str | None = None,
    terminal: ProcessTerminal = "pipe",
    stdin: ProcessInput = "closed",
    lifecycle: ProcessLifecycle = "foreground",
    timeout_seconds: float = 300.0,
    output_bytes: int = 8 * 1024 * 1024,
    input_bytes: int = 0,
    columns: int = 120,
    rows: int = 40,
    process_id: UUID | None = None,
) -> ProcessSpec:
    """构造一份带自摘要的ProcessSpec；各参数的含义与取值范围见`ProcessSpec`合同。

    流程：先确定Process ID，再手工列出摘要负载（与`ProcessSpec`按JSON模式导出、去掉`digest`后的
    字段逐一对应）并求规范摘要，最后构造合同；合同校验器会重新计算摘要并比较。

    Args:
        invocation: 调用方式；`argv`模式只给`argv`，其余三种只给`shell_source`。
        argv: `argv`模式的完整命令行（含程序本身），最多 128 项，合计不超过 64 KiB。
        shell_source: Shell模式的源码，非空白、不含NUL，不超过 64 KiB；`argv`模式必须为`None`。
        terminal: 输出端口形态，`pipe`或`pty`。
        stdin: stdin形态，`closed`或`pipe`。
        lifecycle: 生命周期标签，`foreground`或`background`。
        timeout_seconds: 运行时限，单位秒，大于 0 且不超过 86400。
        output_bytes: 两路脱敏后输出合计可落盘的字节数，1 字节到 64 MiB。
        input_bytes: stdin累计可写入的字节数，0 到 1 MiB；stdin为`pipe`时必须大于 0，为`closed`
            时必须为 0。
        columns: PTY初始列数，20 到 1000；pipe终端下不使用。
        rows: PTY初始行数，5 到 1000；pipe终端下不使用。
        process_id: 进程标识，也是Lease与Run目录的标识；省略时随机生成。同一标识只能启动一次。

    Returns:
        通过合同校验、`digest`与内容一致的ProcessSpec。

    Raises:
        KernelError: `process_spec_invalid`，参数组合不满足合同（例如argv与Shell源码同时给出、
            stdin形态与输入预算不匹配、超出字节上限）。
    """
    identifier = process_id or uuid4()
    # 摘要负载：与合同导出的JSON逐字段相同，`timeout_seconds`统一成浮点数。
    payload = {
        "spec_version": "harnessix.process-spec/v1",
        "process_id": str(identifier),
        "invocation": invocation,
        "argv": list(argv),
        "shell_source": shell_source,
        "terminal": terminal,
        "stdin": stdin,
        "lifecycle": lifecycle,
        "timeout_seconds": float(timeout_seconds),
        "output_bytes": output_bytes,
        "input_bytes": input_bytes,
        "columns": columns,
        "rows": rows,
    }
    try:
        return ProcessSpec(
            process_id=identifier,
            invocation=invocation,
            argv=argv,
            shell_source=shell_source,
            terminal=terminal,
            stdin=stdin,
            lifecycle=lifecycle,
            timeout_seconds=timeout_seconds,
            output_bytes=output_bytes,
            input_bytes=input_bytes,
            columns=columns,
            rows=rows,
            digest=canonical_digest(payload),
        )
    except (ValidationError, ValueError, TypeError):
        raise KernelError("process_spec_invalid", "ProcessSpec不符合契约") from None


def build_process_capability(
    *,
    platform: PlatformKind,
    supports_pty: bool,
    implementation_digest: Revision,
) -> ProcessCapabilityProbe:
    """按平台构造Owner能力声明。

    调用方式由平台决定：Windows是argv、cmd、powershell，其他平台是argv、posix_sh。

    Args:
        platform: Owner所在平台。
        supports_pty: 本机是否能提供PTY（Windows上即ConPTY是否可用）。
        implementation_digest: Owner实现的摘要，见`supervisor_capabilities`。

    Returns:
        后端与调用方式按平台确定、pipe、后台、进程树与原子归属固定为真、`digest`与内容一致的
        能力声明。

    Raises:
        KernelError: `process_capability_invalid`，结果不满足合同（例如`implementation_digest`
            不是 64 位小写十六进制）。
    """
    modes: tuple[ProcessInvocation, ...] = (
        ("argv", "cmd", "powershell") if platform == "windows" else ("argv", "posix_sh")
    )
    payload = {
        "spec_version": "harnessix.process-capability/v1",
        "platform": platform,
        "owner_backend": "windows_job_object" if platform == "windows" else "posix_session",
        "invocation_modes": list(modes),
        "supports_pipe": True,
        "supports_pty": supports_pty,
        "supports_background": True,
        "supports_process_tree": True,
        "atomic_containment": True,
        "implementation_digest": implementation_digest,
    }
    try:
        return ProcessCapabilityProbe(
            platform=platform,
            owner_backend="windows_job_object" if platform == "windows" else "posix_session",
            invocation_modes=modes,
            supports_pipe=True,
            supports_pty=supports_pty,
            supports_background=True,
            supports_process_tree=True,
            atomic_containment=True,
            implementation_digest=implementation_digest,
            digest=canonical_digest(payload),
        )
    except (ValidationError, ValueError, TypeError):
        raise KernelError("process_capability_invalid", "Process能力证据无效") from None


def build_process_launch_binding(
    plan: ExecutionPlanV2,
    spec: ProcessSpec,
    capability: ProcessCapabilityProbe,
    *,
    kind: ProcessLaunchKind,
    environment: dict[str, str] | None = None,
    intent_arguments: Mapping[str, JsonValue] | None = None,
) -> ProcessLaunchBinding:
    """绑定公开Action参数与派生ProcessSpec，避免把内部argv误作用户意图。

    两种绑定都要求计划的平台与能力的平台相同。host绑定另外要求：计划不是container_strong沙箱，
    计划记录的参数等于`intent_arguments`，计划的能力证据摘要等于这份能力的摘要，并且环境绑定与
    计划的相同。container绑定只要求计划是container_strong沙箱。

    流程：
    1. 确定环境绑定：给出`environment`时按能力平台的规则重新绑定，否则直接用计划的；
    2. 确定已批准参数：给出`intent_arguments`时用它，否则用Spec的JSON形式；
    3. 按`_is_launch_consistent_with_plan`核对，不一致报`process_capability_mismatch`；
    4. 手工列出摘要负载并求规范摘要，构造合同；不满足合同报`process_binding_invalid`。

    Args:
        plan: 已定稿的Execution Plan。
        spec: 要启动的ProcessSpec；只取它的摘要（以及`intent_arguments`省略时的JSON形式）。
        capability: 当前Owner能力声明；它的平台决定环境变量的比较规则。
        kind: host或container。
        environment: 实际要用的环境变量；省略时直接采用计划里的环境绑定。
        intent_arguments: 计划里记录的公开参数；省略时取Spec的JSON形式。

    Returns:
        通过合同校验、`digest`与内容一致的启动绑定。

    Raises:
        KernelError: `process_capability_mismatch`，上述任一条件不满足；`process_binding_invalid`；
            `execution_environment_denied`，`environment`不符合环境变量规则。
    """

    # 1. 环境绑定只含名称与值的SHA-256，不含明文。
    bound_environment = (
        plan.environment
        if environment is None
        else bind_environment(environment, platform=capability.platform)
    )
    # 2. 已批准参数：host绑定要求它与计划记录的意图参数逐字段相同。
    approved_arguments = (
        spec.model_dump(mode="json", warnings="error")
        if intent_arguments is None
        else dict(intent_arguments)
    )
    # 3. 与计划核对。
    if not _is_launch_consistent_with_plan(
        plan, capability, kind, approved_arguments, bound_environment
    ):
        raise KernelError("process_capability_mismatch", "Process启动绑定与Execution Plan不一致")
    # 4. 摘要负载与合同导出的JSON逐字段相同。
    intent_arguments_digest = canonical_digest(plan.intent.arguments)
    payload = {
        "spec_version": "harnessix.process-launch-binding/v1",
        "kind": kind,
        "platform": capability.platform,
        "plan_fingerprint": plan.fingerprint,
        "intent_arguments_digest": intent_arguments_digest,
        "process_spec_digest": spec.digest,
        "capability_digest": capability.digest,
        "environment": [item.model_dump(mode="json") for item in bound_environment],
    }
    try:
        return ProcessLaunchBinding(
            kind=kind,
            platform=capability.platform,
            plan_fingerprint=plan.fingerprint,
            intent_arguments_digest=intent_arguments_digest,
            process_spec_digest=spec.digest,
            capability_digest=capability.digest,
            environment=bound_environment,
            digest=canonical_digest(payload),
        )
    except (ValidationError, ValueError, TypeError):
        raise KernelError("process_binding_invalid", "Process启动绑定不符合契约") from None


def _is_launch_consistent_with_plan(
    plan: ExecutionPlanV2,
    capability: ProcessCapabilityProbe,
    kind: ProcessLaunchKind,
    approved_arguments: dict[str, JsonValue],
    bound_environment: tuple[EnvironmentBinding, ...],
) -> bool:
    """判断一次启动能否绑定到`plan`，条件见`build_process_launch_binding`的说明。

    两种绑定都要求计划平台与能力平台相同。`container`绑定只要求计划使用`container_strong`沙箱：
    容器内的命令行由容器运行时从已批准的计划物化，参数与环境已在那里核对过。`host`绑定要求计划
    不是`container_strong`沙箱，并且意图参数、能力证据摘要与环境绑定都与计划记录的相同。
    `kind`的其他取值不在这里拒绝，由`ProcessLaunchBinding`的合同校验报`process_binding_invalid`。

    Args:
        plan: 已定稿的Execution Plan。
        capability: 当前Owner能力声明。
        kind: 启动绑定的种类。
        approved_arguments: 本次启动声称已批准的公开参数。
        bound_environment: 本次启动实际使用的环境绑定。

    Returns:
        满足上述条件时为真，否则为假；`kind`不是`host`或`container`时为真。
    """
    if plan.workspace.platform != capability.platform:
        return False
    is_container_plan = plan.sandbox.level == "container_strong"
    if kind == "container":
        return is_container_plan
    if kind == "host":
        return (
            not is_container_plan
            and plan.intent.arguments == approved_arguments
            and plan.capabilities.provider_evidence_digest == capability.digest
            and bound_environment == plan.environment
        )
    return True


def prepare_process_lease(
    plan: ExecutionPlanV2,
    spec: ProcessSpec,
    capability: ProcessCapabilityProbe,
    *,
    binding: ProcessLaunchBinding | None = None,
    now: datetime | None = None,
    owner_token: Revision | None = None,
) -> ProcessLease:
    """核对Spec、能力、启动绑定与计划一致后，返回prepared状态、序号为0的Lease初值；不写存储。

    截止时间是`now`加上Spec的超时。除了各摘要互相对应，还要求Spec的调用方式在能力支持的范围内，
    需要PTY或后台生命周期时能力必须支持。

    流程：
    1. 确定时间起点，没有时区即拒绝；
    2. 确定启动绑定（省略时按host绑定推导，推导失败的错误原样传出）；
    3. 核对绑定正是为这份计划、Spec与能力生成的，且能力支持这份Spec；
    4. 生成或采用Owner令牌，构造`prepared`、序号为 0、两路输出为空观察的Lease。

    Args:
        plan: 已定稿的Execution Plan，提供计划ID与指纹。
        spec: 要启动的ProcessSpec，提供Process ID、摘要、生命周期与超时。
        capability: 当前Owner能力声明。
        binding: 启动绑定；省略时按host绑定从计划推导。
        now: 计算截止时间的起点，必须带时区；省略时取当前UTC时间。
        owner_token: 回执的HMAC密钥；省略时随机生成32字节。

    Returns:
        尚未写入存储的`prepared` Lease。

    Raises:
        KernelError: `process_lease_invalid`（`now`没有时区或结果不满足合同）、
            `process_capability_mismatch`（绑定与计划、Spec、能力不对应，或Spec超出能力）；
            省略`binding`时还有`build_process_launch_binding`的错误。
    """
    # 1. 截止时间的起点必须带时区，Lease里的时间一律带时区。
    checked_now = now or datetime.now(UTC)
    if checked_now.tzinfo is None:
        raise KernelError("process_lease_invalid", "Process Lease时间必须包含时区")
    # 2～3. 绑定与能力核对。
    launch_binding = binding or build_process_launch_binding(plan, spec, capability, kind="host")
    if not _is_binding_for(launch_binding, plan, spec, capability) or not _is_spec_supported(
        spec, capability
    ):
        raise KernelError("process_capability_mismatch", "ProcessSpec超出Execution Plan能力")
    # 4. `token`：32 字节随机数的十六进制（64 个字符），Owner用它签名回执。
    try:
        token = owner_token or os.urandom(32).hex()
        return ProcessLease(
            process_id=spec.process_id,
            plan_id=plan.plan_id,
            plan_fingerprint=plan.fingerprint,
            process_spec_digest=spec.digest,
            capability_digest=capability.digest,
            launch_binding_digest=launch_binding.digest,
            lifecycle=spec.lifecycle,
            state="prepared",
            sequence=0,
            owner_token=token,
            deadline=checked_now + timedelta(seconds=spec.timeout_seconds),
            stdout=empty_process_output(),
            stderr=empty_process_output(),
        )
    except (ValidationError, ValueError, TypeError):
        raise KernelError("process_lease_invalid", "Process Lease不符合契约") from None


def _is_binding_for(
    binding: ProcessLaunchBinding,
    plan: ExecutionPlanV2,
    spec: ProcessSpec,
    capability: ProcessCapabilityProbe,
) -> bool:
    """判断启动绑定是否正是为这份计划、Spec与能力生成的。

    逐项比较绑定里记录的计划指纹、意图参数摘要、Spec摘要、能力摘要与平台；另外要求计划平台
    与能力平台相同。调用方传入的绑定可能来自别的计划或旧的Spec，任一项不同都不能用来创建Lease。

    Args:
        binding: 待核对的启动绑定。
        plan: Lease所依据的Execution Plan。
        spec: 要启动的ProcessSpec。
        capability: 当前Owner能力声明。

    Returns:
        全部各项相同时为真，否则为假。
    """
    return (
        binding.plan_fingerprint == plan.fingerprint
        and binding.intent_arguments_digest == canonical_digest(plan.intent.arguments)
        and binding.process_spec_digest == spec.digest
        and binding.capability_digest == capability.digest
        and binding.platform == capability.platform
        and plan.workspace.platform == capability.platform
    )


def _is_spec_supported(spec: ProcessSpec, capability: ProcessCapabilityProbe) -> bool:
    """判断本平台的Owner能力能否运行这份Spec。

    要求：Spec的调用方式在能力支持的调用方式里；Spec使用PTY时能力支持PTY；Spec是后台生命周期时
    能力支持后台运行；能力支持整棵进程树的管理（Supervisor要靠它在结束时回收全部后代进程）。

    Args:
        spec: 要启动的ProcessSpec。
        capability: 当前Owner能力声明。

    Returns:
        四项要求全部满足时为真，否则为假。
    """
    return (
        spec.invocation in capability.invocation_modes
        and (spec.terminal != "pty" or capability.supports_pty)
        and (spec.lifecycle != "background" or capability.supports_background)
        and capability.supports_process_tree
    )


def build_host_process_binding(
    plan: ExecutionPlanV2,
    spec: ProcessSpec,
    capability: ProcessCapabilityProbe,
    environment: Mapping[str, str],
    intent_arguments: Mapping[str, JsonValue] | None,
) -> ProcessLaunchBinding:
    """按实际环境变量构建host启动绑定；条件与错误见`build_process_launch_binding`。

    Supervisor的`start`在每次启动前调用它，用当次的实际环境重新绑定。

    Args:
        plan: 已定稿的Execution Plan。
        spec: 要启动的ProcessSpec。
        capability: 当前Owner能力声明。
        environment: 目标进程的普通环境变量（不含Secret），复制成字典后再绑定。
        intent_arguments: 计划里记录的公开参数；为`None`时取Spec的JSON形式。

    Returns:
        `kind`为`host`的启动绑定。

    Raises:
        KernelError: 同`build_process_launch_binding`。
    """
    return build_process_launch_binding(
        plan,
        spec,
        capability,
        kind="host",
        environment=dict(environment),
        intent_arguments=intent_arguments,
    )


def materialize_owner_environment(
    plan: ExecutionPlanV2,
    binding: ProcessLaunchBinding,
    environment: Mapping[str, str],
    secrets: ResolvedSecretEnvironment | None,
    platform: PlatformKind,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """在启动前核对实际环境与Secret，合成交给Owner的完整环境。

    原批准环境与注入绑定精确匹配；公开保护值不得混入目标环境。

    流程：
    1. 按平台规则绑定实际的普通环境，必须与启动绑定记录的环境绑定完全相同；
    2. 已解析Secret的`(注入目标, 名称, 版本)`排序后必须等于计划里的Secret绑定，且Secret的注入
       目标不能与普通环境变量重名（按原样的名称比较）；
    3. 把Secret明文并入环境副本。

    Args:
        plan: 已定稿的Execution Plan，提供Secret绑定。
        binding: 本次启动绑定，提供已核对的普通环境绑定。
        environment: 目标进程的普通环境变量（不含Secret）；本函数只读它，复制后再修改。
        secrets: 已解析的Secret；为`None`时表示本次不注入Secret，计划也必须没有Secret绑定。
        platform: 目标平台，决定环境变量名的比较规则。

    Returns:
        交给Owner的完整环境（已并入Secret明文），以及其中Secret变量名的有序元组。

    Raises:
        KernelError: `execution_plan_stale`，实际环境与启动绑定不一致；`secret_binding_mismatch`，
            Secret绑定与计划不一致，或Secret变量名与普通环境变量重名；`execution_environment_denied`，
            实际环境不符合环境变量规则；`secret_scope_closed`、`secret_unavailable`，读取Secret
            失败。
    """
    # 1. 普通环境：比较的是名称与值的SHA-256，不比较明文。
    checked_environment = dict(environment)
    if bind_environment(checked_environment, platform=platform) != binding.environment:
        raise KernelError("execution_plan_stale", "Process物化环境与启动绑定不一致")
    # 2. Secret：`secret_values`是注入目标到明文的映射，只在内存里交给Owner的Start帧。
    secret_values = {} if secrets is None else secrets.as_text()
    actual_bindings = () if secrets is None else secrets.bindings()
    expected_bindings = tuple(
        sorted((binding.target, binding.name, binding.version) for binding in plan.secrets)
    )
    if actual_bindings != expected_bindings or set(checked_environment) & set(secret_values):
        raise KernelError("secret_binding_mismatch", "Secret注入与Execution Plan不一致")
    # 3. 合成完整环境。
    checked_environment.update(secret_values)
    return checked_environment, tuple(sorted(secret_values))
