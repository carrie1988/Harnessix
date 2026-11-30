"""受监督进程：定义Process能力、Spec、Lease与输出观察合同。

一个受监督进程由四份互相用摘要绑定的合同描述：ProcessSpec（运行什么）、ProcessCapabilityProbe（本平
台的Owner能做什么）、ProcessLaunchBinding（这次启动绑定哪份Execution Plan和环境）以及ProcessLease
（落盘的生命周期记录）。

本模块只有合同与摘要函数：构建见`supervision_planner.py`，持久化见`supervision_store.py`，
Owner的控制帧与回执见`owner_protocol.py`、`owner_receipt.py`。
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Literal, Self
from uuid import UUID, uuid4

from pydantic import ConfigDict, Field, field_validator, model_validator

from harnessix.domain.models import ContractModel
from harnessix.execution.contracts import (
    EnvironmentBinding,
    canonical_digest,
    normalize_variable_name,
)
from harnessix.tools.contracts import Revision
from harnessix.workspace.contracts import PlatformKind

# 调用方式：argv直接执行命令行；其余三种把`shell_source`交给对应的Shell解释。
ProcessInvocation = Literal["argv", "posix_sh", "cmd", "powershell"]
ProcessTerminal = Literal["pipe", "pty"]
ProcessInput = Literal["closed", "pipe"]
ProcessLifecycle = Literal["foreground", "background"]
ProcessLaunchKind = Literal["host", "container"]
# Lease状态。正常路径是prepared（已落盘、Owner尚未启动）→ starting → running → stopping（已请求停
# 止）→ exited；failed表示目标进程没能启动；unknown表示无法确认进程是否还在运行或已被清理。
# exited、failed、unknown是终态。允许的迁移见`supervision_store`。
ProcessLeaseState = Literal[
    "prepared", "starting", "running", "stopping", "exited", "failed", "unknown"
]
# 进程结束的原因：exited是自行退出；timeout、cancelled、closed、output_limit、input_limit、
# io_error是Owner因截止时间、Supervisor的停止命令、输出或输入预算、读写故障而终止进程；host_lost是
# Supervisor一侧失联（控制管道关闭，或恢复时等不到回执）；launch_failed是目标进程没能启动；
# cleanup_failed与unknown表示无法确认进程树已经清理。
ProcessStopReason = Literal[
    "exited",
    "timeout",
    "cancelled",
    "closed",
    "output_limit",
    "input_limit",
    "io_error",
    "host_lost",
    "launch_failed",
    "cleanup_failed",
    "unknown",
]

# 三个硬上限：命令行（或Shell源码）的UTF-8字节数、stdin累计输入预算、两路输出合计的落盘预算。
# 各Spec在此范围内自行声明预算。
MAX_PROCESS_ARGUMENT_BYTES = 64 * 1024
MAX_PROCESS_INPUT_BYTES = 1024 * 1024
MAX_PROCESS_OUTPUT_BYTES = 64 * 1024 * 1024


# 受监督进程全部合同的基类：禁止未知字段、不可变、严格类型、拒绝NaN与无穷大。
class SupervisionContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


# 对“运行什么”的完整描述：调用方式、命令行或Shell源码、终端与stdin形态、前台或后台、超时和各项预算。
# 由`supervision_planner.build_process_spec`构建，Supervisor据此生成Owner的启动请求；Lease与启动绑定
# 只保存它的`digest`。
#
# 校验保证：argv模式只有非空argv，Shell模式只有非空源码；argv各项非空、不含NUL，命令行与源码都在字节
# 上限内；stdin为pipe时输入预算大于零、关闭时为零；`digest`是除自身外全部字段的规范摘要。
class ProcessSpec(SupervisionContract):
    spec_version: Literal["harnessix.process-spec/v1"] = "harnessix.process-spec/v1"
    process_id: UUID = Field(default_factory=uuid4)
    invocation: ProcessInvocation
    argv: tuple[str, ...] = Field(default=(), max_length=128, repr=False)
    shell_source: str | None = Field(
        default=None, max_length=MAX_PROCESS_ARGUMENT_BYTES, repr=False
    )
    terminal: ProcessTerminal = "pipe"
    stdin: ProcessInput = "closed"
    lifecycle: ProcessLifecycle = "foreground"
    timeout_seconds: float = Field(default=300.0, gt=0, le=86400)
    # 两路输出合计可落盘的字节数与stdin累计可写入的字节数；超出后Owner终止进程。
    output_bytes: int = Field(default=8 * 1024 * 1024, ge=1, le=MAX_PROCESS_OUTPUT_BYTES)
    input_bytes: int = Field(default=0, ge=0, le=MAX_PROCESS_INPUT_BYTES)
    # PTY的初始列数与行数；pipe终端下不使用。
    columns: int = Field(default=120, ge=20, le=1000)
    rows: int = Field(default=40, ge=5, le=1000)
    digest: Revision

    @field_validator("argv")
    @classmethod
    def bounded_argv(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """校验argv各项是非空、不含NUL的合法UTF-8，并且总字节数（每项另计1字节）不超过上限。"""
        try:
            size = sum(len(item.encode("utf-8")) + 1 for item in value)
        except UnicodeError:
            raise ValueError("进程argv不是有效UTF-8") from None
        if any(not item or "\0" in item for item in value) or size > MAX_PROCESS_ARGUMENT_BYTES:
            raise ValueError("进程argv为空、包含NUL或超过字节上限")
        return value

    @model_validator(mode="after")
    def invocation_shape_and_digest(self) -> Self:
        """校验调用方式与argv、Shell源码的搭配，stdin与输入预算的搭配，以及`digest`与内容一致。

        按以下顺序检查，第一项不满足的检查决定错误消息：调用方式与命令内容的搭配
        （`_require_invocation_content`）、Shell源码的编码与大小（`_require_bounded_shell_source`）、
        stdin与输入预算的搭配（`_require_input_budget_matches_stdin`）、自摘要。
        """
        _require_invocation_content(self.invocation, self.argv, self.shell_source)
        if self.shell_source is not None:
            _require_bounded_shell_source(self.shell_source)
        _require_input_budget_matches_stdin(self.stdin, self.input_bytes)
        if self.digest != process_spec_digest(self):
            raise ValueError("ProcessSpec摘要不一致")
        return self


def _require_invocation_content(
    invocation: ProcessInvocation, argv: tuple[str, ...], shell_source: str | None
) -> None:
    """要求`argv`模式只给非空`argv`，三种Shell模式只给去掉空白后仍非空的`shell_source`。

    Raises:
        ValueError: 调用方式与命令内容不搭配；`argv`模式与Shell模式各有一条固定消息。
    """
    if invocation == "argv":
        if not argv or shell_source is not None:
            raise ValueError("argv模式必须仅提供非空argv")
    elif argv or shell_source is None or not shell_source.strip():
        raise ValueError("Shell模式必须仅提供非空source")


def _require_bounded_shell_source(shell_source: str) -> None:
    """要求Shell源码是合法的UTF-8、不含NUL，且UTF-8字节数不超过`MAX_PROCESS_ARGUMENT_BYTES`。

    字段上的`max_length`按字符数限制；同样的字符数编码成UTF-8后可能超过字节上限，所以这里再按
    字节数检查一次。

    Raises:
        ValueError: 源码无法编码为UTF-8，或含NUL，或超过字节上限。
    """
    try:
        source_size = len(shell_source.encode("utf-8"))
    except UnicodeError:
        raise ValueError("Shell source不是有效UTF-8") from None
    if "\0" in shell_source or source_size > MAX_PROCESS_ARGUMENT_BYTES:
        raise ValueError("Shell source包含NUL或超过字节上限")


def _require_input_budget_matches_stdin(stdin: ProcessInput, input_bytes: int) -> None:
    """要求stdin为`pipe`时输入预算大于零，stdin为`closed`时输入预算为零。

    Raises:
        ValueError: 输入预算与stdin形态不搭配。
    """
    if stdin == "pipe" and input_bytes == 0:
        raise ValueError("开启stdin时输入预算必须大于零")
    if stdin == "closed" and input_bytes != 0:
        raise ValueError("关闭stdin时输入预算必须为零")


def process_spec_digest(spec: ProcessSpec) -> str:
    """计算ProcessSpec的自摘要：除`digest`外全部字段按JSON模式导出后的规范摘要。"""
    return canonical_digest(spec.model_dump(mode="json", exclude={"digest"}, warnings="error"))


# 本平台Process Owner后端的能力声明，由`supervisor_capabilities`探测后经
# `supervision_planner.build_process_capability`构建。Supervisor启动进程前重新探测并要求与计划所绑定
# 的这份完全相同。
#
# 校验保证：Windows只能是windows_job_object后端，其他平台只能是posix_session；调用方式已排序去重；
# `digest`是除自身外全部字段的规范摘要。
class ProcessCapabilityProbe(SupervisionContract):
    spec_version: Literal["harnessix.process-capability/v1"] = "harnessix.process-capability/v1"
    platform: PlatformKind
    owner_backend: Literal["posix_session", "windows_job_object"]
    invocation_modes: tuple[ProcessInvocation, ...] = Field(min_length=1, max_length=4)
    supports_pipe: Literal[True] = True
    supports_pty: bool
    supports_background: Literal[True] = True
    supports_process_tree: Literal[True] = True
    atomic_containment: Literal[True] = True
    # Owner实现的摘要（源码文件、解释器及其文件身份）；实现或解释器变化后旧计划不再匹配。
    implementation_digest: Revision
    digest: Revision

    @model_validator(mode="after")
    def capability_shape_and_digest(self) -> Self:
        """校验后端与平台对应、调用方式已排序去重，并且`digest`与内容一致。"""
        expected_backend = "windows_job_object" if self.platform == "windows" else "posix_session"
        if self.owner_backend != expected_backend:
            raise ValueError("Process owner后端与平台不一致")
        if self.invocation_modes != tuple(sorted(set(self.invocation_modes))):
            raise ValueError("Process调用模式必须唯一且有序")
        if self.digest != process_capability_digest(self):
            raise ValueError("Process能力摘要不一致")
        return self


def process_capability_digest(probe: ProcessCapabilityProbe) -> str:
    """计算能力声明的自摘要：除`digest`外全部字段按JSON模式导出后的规范摘要。"""
    return canonical_digest(probe.model_dump(mode="json", exclude={"digest"}, warnings="error"))


# 一次启动与其依据之间的绑定：Execution Plan指纹、已批准参数的摘要、ProcessSpec摘要、能力摘要和环境
# 变量摘要。由`supervision_planner.build_process_launch_binding`构建；Lease保存它的`digest`，
# Supervisor物化环境时按`environment`逐项核对。
#
# 校验保证环境绑定按平台规则排序且不重名（Windows不区分大小写），`digest`是除自身外全部字
# 段的规范摘要。
class ProcessLaunchBinding(SupervisionContract):
    spec_version: Literal["harnessix.process-launch-binding/v1"] = (
        "harnessix.process-launch-binding/v1"
    )
    # host表示Owner直接运行Spec的命令行；container表示Spec的命令行是容器运行时物化出的容器启动命令。
    kind: ProcessLaunchKind
    platform: PlatformKind
    plan_fingerprint: Revision
    intent_arguments_digest: Revision
    process_spec_digest: Revision
    capability_digest: Revision
    environment: tuple[EnvironmentBinding, ...] = Field(default=(), max_length=128)
    digest: Revision

    @model_validator(mode="after")
    def complete_binding(self) -> Self:
        """校验环境绑定符合平台排序与唯一性，并且`digest`与内容一致。"""
        names = [normalize_variable_name(item.name, self.platform) for item in self.environment]
        if names != sorted(names) or len(names) != len(set(names)):
            raise ValueError("Process启动环境不符合平台排序或唯一性")
        if self.digest != process_launch_binding_digest(self):
            raise ValueError("Process启动绑定摘要不一致")
        return self


def process_launch_binding_digest(binding: ProcessLaunchBinding) -> str:
    """计算启动绑定的自摘要：除`digest`外全部字段按JSON模式导出后的规范摘要。"""
    return canonical_digest(binding.model_dump(mode="json", exclude={"digest"}, warnings="error"))


# 一路输出流在脱敏之后的计量：观察到的总字节数与摘要、实际落盘的前缀字节数与摘要、是否截断、
# 是否读到结尾。由Owner在`owner_output`中生成并随回执上报，Supervisor原样写入Lease。
#
# 校验保证落盘字节不多于观察字节、`truncated`当且仅当两者不等，并且字节数为零时对应摘要是
# 空串的SHA-256。
class ProcessOutputObservation(SupervisionContract):
    observed_bytes: int = Field(ge=0)
    persisted_bytes: int = Field(ge=0, le=MAX_PROCESS_OUTPUT_BYTES)
    sha256: Revision
    persisted_sha256: Revision
    truncated: bool
    eof: bool

    @model_validator(mode="after")
    def consistent_output(self) -> Self:
        """校验落盘与观察字节数、截断标志以及空输出的摘要互相一致。"""
        if self.persisted_bytes > self.observed_bytes or self.truncated != (
            self.persisted_bytes < self.observed_bytes
        ):
            raise ValueError("Process输出观察不一致")
        empty_digest = hashlib.sha256(b"").hexdigest()
        if self.observed_bytes == 0 and self.sha256 != empty_digest:
            raise ValueError("空Process输出摘要不一致")
        if self.persisted_bytes == 0 and self.persisted_sha256 != empty_digest:
            raise ValueError("空Process持久输出摘要不一致")
        return self


def empty_process_output(*, eof: bool = False) -> ProcessOutputObservation:
    """返回一份“尚无任何输出”的观察；新Lease的两路输出都以它为初值。

    Args:
        eof: 流是否已经结束。
    """
    return ProcessOutputObservation(
        observed_bytes=0,
        persisted_bytes=0,
        sha256=hashlib.sha256(b"").hexdigest(),
        persisted_sha256=hashlib.sha256(b"").hexdigest(),
        truncated=False,
        eof=eof,
    )


# 受监督进程的生命周期记录，保存在`supervision_store`中。
# 由`supervision_planner.prepare_process_lease`以prepared状态创建；之后只有Supervisor能推进它，
# 推进的内容来自经过验证的Owner回执（见`receipt_projection`）。恢复流程只依据Lease和回执判断进程状
# 态，不依据PID。
#
# 校验保证：deadline与各时间带时区，结束不早于开始；`owner_identity`、`pid`、`started_at`要么齐全要
# 么全无，running、stopping、exited必须齐全，prepared、starting、failed必须全无；终态当且仅当同时有
# `stop_reason`与`finished_at`；只有exited带`returncode`；failed的原因只能是launch_failed；
# unknown的原因只能是host_lost、cleanup_failed或unknown。
class ProcessLease(SupervisionContract):
    spec_version: Literal["harnessix.process-lease/v1"] = "harnessix.process-lease/v1"
    process_id: UUID
    plan_id: UUID
    plan_fingerprint: Revision
    process_spec_digest: Revision
    capability_digest: Revision
    launch_binding_digest: Revision
    lifecycle: ProcessLifecycle
    state: ProcessLeaseState
    # 存储层的乐观并发序号：每次迁移恰好加1。它与Owner回执自己的序号无关。
    sequence: int = Field(ge=0)
    # 验证Owner回执的HMAC密钥（32字节的十六进制），创建Lease时随机生成；不得出现在日志或公开输出里。
    owner_token: Revision = Field(repr=False)
    # 本次启动的Owner实例标识；随第一份被接受的回执写入。
    owner_identity: Revision | None = None
    pid: int | None = Field(default=None, ge=2, le=2**32 - 1)
    deadline: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    returncode: int | None = Field(default=None, ge=-(2**31), le=2**32 - 1)
    stop_reason: ProcessStopReason | None = None
    stdout: ProcessOutputObservation = Field(default_factory=empty_process_output)
    stderr: ProcessOutputObservation = Field(default_factory=empty_process_output)

    @model_validator(mode="after")
    def lifecycle_shape(self) -> Self:
        """校验各状态下必须出现和不得出现的字段；逐项条件见类上方的说明。

        检查按固定顺序进行，第一项不满足的检查决定错误消息：截止时间带时区；运行身份
        （`_require_owner_identity_shape`）；终态事实（`_require_terminal_facts`）；启动与结束时间
        （`_require_lease_timestamps`）；`unknown`状态的停止原因。
        """
        if self.deadline.tzinfo is None:
            raise ValueError("Process Lease截止时间必须包含时区")
        _require_owner_identity_shape(self)
        _require_terminal_facts(self)
        _require_lease_timestamps(self.started_at, self.finished_at)
        # `unknown`表示无法确认进程的结局，所以停止原因只能是同样表示“无法确认”的三种之一，
        # 不能是`exited`、`timeout`这类断言了确定结局的原因。
        if self.state == "unknown" and self.stop_reason not in _UNCONFIRMED_STOP_REASONS:
            raise ValueError("未知Process使用了确定性停止原因")
        return self


# 运行身份（`owner_identity`、`pid`、`started_at`）必须齐全的状态：Owner已经启动了目标进程。
_IDENTITY_REQUIRED_STATES = frozenset({"running", "stopping", "exited"})
# 运行身份必须全无的状态：目标进程还没有启动（`prepared`、`starting`），或没能启动（`failed`）。
# `unknown`不在这两组里：尚无身份的`prepared`、`starting`与已有身份的`running`、`stopping`都可以
# 迁移到`unknown`（见`supervision_store`的迁移表），所以两种形状都允许。
_IDENTITY_FORBIDDEN_STATES = frozenset({"prepared", "starting", "failed"})
# Lease的终态：进入后不再迁移，必须同时记录`stop_reason`与`finished_at`。
_TERMINAL_STATES = frozenset({"exited", "failed", "unknown"})
# `unknown`状态允许的停止原因：三者都表示无法确认进程树的结局。
_UNCONFIRMED_STOP_REASONS = frozenset({"host_lost", "cleanup_failed", "unknown"})


def _require_owner_identity_shape(lease: ProcessLease) -> None:
    """要求运行身份三项要么齐全要么全无，并且与状态相符。

    Raises:
        ValueError: 三项只出现了一部分；或状态属于`_IDENTITY_REQUIRED_STATES`却缺少身份；
            或状态属于`_IDENTITY_FORBIDDEN_STATES`却带有身份。
    """
    identity_values = (lease.owner_identity, lease.pid, lease.started_at)
    has_identity = all(value is not None for value in identity_values)
    if any(value is not None for value in identity_values) and not has_identity:
        raise ValueError("Process Lease运行身份只能完整存在或全部缺失")
    if lease.state in _IDENTITY_REQUIRED_STATES and not has_identity:
        raise ValueError("Process Lease运行身份不完整")
    if lease.state in _IDENTITY_FORBIDDEN_STATES and has_identity:
        raise ValueError("Process Lease运行身份不完整")


def _require_terminal_facts(lease: ProcessLease) -> None:
    """要求终态事实与状态相符。

    规则依次是：状态属于`_TERMINAL_STATES`，当且仅当`stop_reason`与`finished_at`都存在；`exited`
    状态必须带`returncode`，其他状态不能带；`failed`状态的停止原因只能是`launch_failed`。

    Raises:
        ValueError: 违反上述任一条规则；按规则顺序报告第一条。
    """
    is_terminal = lease.state in _TERMINAL_STATES
    if is_terminal != (lease.stop_reason is not None and lease.finished_at is not None):
        raise ValueError("Process Lease终态事实不完整")
    if lease.state == "exited" and lease.returncode is None:
        raise ValueError("退出Process必须包含returncode")
    if lease.state != "exited" and lease.returncode is not None:
        raise ValueError("非退出Process不能包含returncode")
    if lease.state == "failed" and lease.stop_reason != "launch_failed":
        raise ValueError("启动失败Process必须使用launch_failed原因")


def _require_lease_timestamps(started_at: datetime | None, finished_at: datetime | None) -> None:
    """要求已记录的启动与结束时间都带时区，并且两者都存在时结束时间不早于启动时间。

    Raises:
        ValueError: 启动时间不带时区；结束时间不带时区；或结束时间早于启动时间。
    """
    if started_at is not None and started_at.tzinfo is None:
        raise ValueError("Process启动时间必须包含时区")
    if finished_at is not None:
        if finished_at.tzinfo is None:
            raise ValueError("Process结束时间无效")
        if started_at is not None and finished_at < started_at:
            raise ValueError("Process结束时间早于启动时间")


def process_lease_binding(lease: ProcessLease) -> tuple[object, ...]:
    """返回Lease中创建后永不改变的字段。

    `supervision_store`在每次迁移时要求前后两份Lease的这一元组相同。
    """
    return (
        lease.process_id,
        lease.plan_id,
        lease.plan_fingerprint,
        lease.process_spec_digest,
        lease.capability_digest,
        lease.launch_binding_digest,
        lease.lifecycle,
        lease.owner_token,
        lease.deadline,
    )
