"""受监督进程：定义宿主与独立Process Owner之间的控制帧。

Supervisor为每个进程启动一个Owner子进程，并通过只有双方持有的私有控制管道单向下发帧：先是一条Start
（v1，或带输出保护材料的v2封套），之后是零到多条Command。每帧是一行JSON，以换行结束。Owner不经管道回
话，它的全部答复都是签名回执文件（见`owner_receipt.py`）。

Start帧含目标环境与Secret明文，只允许出现在这条管道里；本模块的合同不得写入日志、Lease或回执。
"""

from __future__ import annotations

import base64
import os
import re
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID

from pydantic import Field, TypeAdapter, field_validator, model_validator

from harnessix.domain.errors import KernelError
from harnessix.processes.supervision_contracts import (
    MAX_PROCESS_ARGUMENT_BYTES,
    MAX_PROCESS_INPUT_BYTES,
    MAX_PROCESS_OUTPUT_BYTES,
    ProcessInput,
    ProcessStopReason,
    ProcessTerminal,
    SupervisionContract,
)
from harnessix.secrets.provider import MAX_SECRET_BYTES
from harnessix.secrets.redaction import secret_patterns
from harnessix.tools.contracts import Revision

# 单条控制帧（含Start）的字节上限（1 MiB）；Owner读到超过该长度仍未遇到换行时按故障处理，
# `protected_owner_start`也拒绝序列化后（含换行）超过它的Start帧。
MAX_OWNER_CONTROL_FRAME_BYTES = 1024 * 1024
# Start帧中目标环境的总字节上限（128 KiB）：各变量名与值的UTF-8字节数之和，每项另计2字节。
MAX_OWNER_ENVIRONMENT_BYTES = 128 * 1024
# 目标环境里合法的变量名：ASCII字母或下划线开头，后接字母、数字或下划线，总长 1 到 128 个字符。
_ENVIRONMENT_NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# 一条`stdin`命令携带的原始字节上限（64 KiB）；`SupervisedProcess.send_stdin`拒绝更大的分片。
_MAX_STDIN_COMMAND_BYTES = 64 * 1024


# Supervisor发给Owner的启动请求：要运行的命令行、工作目录、完整目标环境、终端与stdin形态、
# 截止时间和各项预算。由`supervisor`在创建Lease时构造，Owner据此启动并看管目标进程。
#
# 校验保证：argv各项非空、不含NUL且总字节数在上限内；cwd是绝对路径；deadline带时区；stdin为pipe时输
# 入预算大于零、关闭时为零；环境变量名合法、值不含NUL、总字节数在上限内；`secret_names`已排序去重并
# 且都是环境中的变量名。
class ProcessOwnerStart(SupervisionContract):
    # 帧格式版本，固定为`harnessix.process-owner-start/v1`；`decode_owner_start`按它分派。
    spec_version: Literal["harnessix.process-owner-start/v1"] = "harnessix.process-owner-start/v1"
    # 要启动的进程的Process ID，同时是Run目录名；Owner要求二者相等。
    process_id: UUID
    # Supervisor为这一次启动随机生成的标识；Owner在每份回执中原样带回，用来确认回执出自
    # 这个Owner实例。
    owner_identity: Revision
    # 回执的HMAC密钥（32字节的十六进制），与Lease中的相同；不得出现在日志或回执里。
    owner_token: Revision = Field(repr=False)
    # 已物化的目标命令行（含沙箱前缀或Shell包装），1～128 项；第一项是可执行文件。
    argv: tuple[str, ...] = Field(min_length=1, max_length=128, repr=False)
    # 目标进程的工作目录，绝对路径，1～4096 个字符。
    cwd: str = Field(min_length=1, max_length=4096)
    # 目标进程的完整环境（明文，含Secret）；目标进程只得到这里列出的变量，不继承Owner的环境。
    environment: dict[str, str] = Field(max_length=128, repr=False)
    # `environment`中值为Secret的变量名；Owner在输出落盘前把这些值脱敏。
    secret_names: tuple[str, ...] = Field(default=(), max_length=32)
    # 终端模式：`pipe`为三根独立管道，`pty`为伪终端（stdout与stderr合并为stdout一路）。
    terminal: ProcessTerminal
    # stdin形态：`pipe`可经控制帧写入，`closed`接到空设备。
    stdin: ProcessInput
    # 绝对截止时间；到期后Owner以timeout原因终止进程。
    deadline: datetime
    # 两路输出合计的落盘预算与stdin累计可写入的字节预算；超出时Owner分别以output_limit、
    # input_limit终止进程。
    # 输出预算：1 字节到 64 MiB。
    output_bytes: int = Field(ge=1, le=MAX_PROCESS_OUTPUT_BYTES)
    # stdin预算：0 到 1 MiB；`stdin`为`closed`时必须为 0，为`pipe`时必须大于 0。
    input_bytes: int = Field(ge=0, le=MAX_PROCESS_INPUT_BYTES)
    # PTY的初始尺寸；pipe终端下不使用。列数单位是字符格，取值 20 到 1000。
    columns: int = Field(ge=20, le=1000)
    # PTY的初始行数，单位是字符行，取值 5 到 1000。
    rows: int = Field(ge=5, le=1000)
    # POSIX Owner向进程组发出SIGTERM后，等这么久再补发SIGKILL；Windows Owner直接终止Job
    # Object，不使用该值。
    terminate_grace_seconds: float = Field(default=0.5, ge=0, le=5)

    @field_validator("argv")
    @classmethod
    def valid_argv(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """校验argv各项非空、不含NUL，并且UTF-8总字节数（每项另计1字节）不超过参数上限。"""
        size = sum(len(item.encode("utf-8")) + 1 for item in value)
        if any(not item or "\0" in item for item in value) or size > MAX_PROCESS_ARGUMENT_BYTES:
            raise ValueError("Process owner argv无效")
        return value

    @model_validator(mode="after")
    def start_shape(self) -> Self:
        """校验cwd、deadline、stdin预算和目标环境的形状；逐项条件见类上方的说明。

        检查按固定顺序进行，第一项不满足的检查决定错误消息：cwd是不含NUL的绝对路径；deadline带
        时区；stdin与输入预算搭配；目标环境与`secret_names`有效（见`_is_valid_owner_environment`）。
        """
        if not os.path.isabs(self.cwd) or "\0" in self.cwd:
            raise ValueError("Process owner cwd无效")
        if self.deadline.tzinfo is None:
            raise ValueError("Process owner deadline缺少时区")
        if self.stdin == "pipe" and self.input_bytes == 0:
            raise ValueError("Process owner stdin预算无效")
        if self.stdin == "closed" and self.input_bytes != 0:
            raise ValueError("Process owner关闭stdin时预算必须为零")
        if not _is_valid_owner_environment(self.environment, self.secret_names):
            raise ValueError("Process owner环境无效")
        return self


def _is_valid_owner_environment(environment: dict[str, str], secret_names: tuple[str, ...]) -> bool:
    """判断Start帧的目标环境与Secret变量名清单是否有效。

    只有同时满足以下条件才返回True，并按此顺序判断：每个变量名符合`_ENVIRONMENT_NAME_PATTERN`、
    每个值不含NUL；全部变量名与值的UTF-8字节数之和（每个变量另计 2 字节）不超过
    `MAX_OWNER_ENVIRONMENT_BYTES`；`secret_names`已升序排列且不重复；`secret_names`里的每个名字
    都是`environment`里的变量名。

    Args:
        environment: Start帧里目标进程的完整环境。
        secret_names: Start帧里值为Secret的变量名。

    Returns:
        四项条件全部满足时为真，任一项不满足时为假。

    Raises:
        UnicodeEncodeError: 变量名或值含有无法编码为UTF-8的字符（例如孤立的代理项）；只有名字与
            NUL检查都通过后才会计算字节数，因此才可能出现。
    """
    if any(
        _ENVIRONMENT_NAME_PATTERN.fullmatch(name) is None or "\0" in value
        for name, value in environment.items()
    ):
        return False
    # 环境总大小：每个变量名与值的UTF-8字节数，每项另计 2 字节。
    total_bytes = sum(
        len(name.encode("utf-8")) + len(value.encode("utf-8")) + 2
        for name, value in environment.items()
    )
    if total_bytes > MAX_OWNER_ENVIRONMENT_BYTES:
        return False
    if secret_names != tuple(sorted(set(secret_names))):
        return False
    return set(secret_names) <= set(environment)


class OutputRedactionSource(Protocol):
    """持久前保护材料的只读结构端口；不存在环境注入target。

    向Supervisor提供“输出落盘前还要脱敏的原值”这一项能力。产品里的实现是Secret发布作用域
    （`secrets.publication`里的作用域对象），由产品装配时作为`output_redaction`交给Supervisor。
    """

    def output_redaction_values(self) -> tuple[bytes, ...]:
        """返回进程输出落盘前必须脱敏的原值；这些值只用于脱敏，不会注入目标进程的环境。

        `protected_owner_start`要求结果是`tuple`，最多32项，每项是`bytes`，总量不超过Secret上限。

        Returns:
            原值副本的元组；每项至少 4 字节、不含NUL（由`ProcessOwnerStartV2`校验）；可以为空。
        """
        ...


class ProcessOwnerStartV2(SupervisionContract):
    """私有控制管道的新封套，保留原v1 Start字段及目标环境不变。"""

    # 封套版本，固定为`harnessix.process-owner-start/v2`；`decode_owner_start`按它分派。
    spec_version: Literal["harnessix.process-owner-start/v2"] = "harnessix.process-owner-start/v2"
    # 原样的v1 Start帧；目标环境只来自这里。
    start: ProcessOwnerStart = Field(repr=False)
    # 输出保护原值的规范Base64，最多 32 项，每项编码后至少 8 个字符（原值至少 4 字节）；
    # 这些值只用于脱敏，不进入目标环境。
    output_redaction_base64: tuple[
        Annotated[str, Field(min_length=8, max_length=4 * ((MAX_SECRET_BYTES + 2) // 3))], ...
    ] = Field(max_length=32, repr=False)

    def output_values(self) -> tuple[bytes, ...]:
        """解码限定材料，保持模型保护值与目标环境严格隔离。

        Returns:
            `output_redaction_base64`逐项严格解码后的原值，顺序不变。

        Raises:
            binascii.Error: 某项不是合法Base64（`ValueError`的子类）。
        """
        return tuple(
            base64.b64decode(value, validate=True) for value in self.output_redaction_base64
        )

    @model_validator(mode="after")
    def bounded_protection(self) -> Self:
        """校验保护材料有界、规范，并且能与注入的Secret值一起生成脱敏模式。

        具体是：各项为规范Base64，解码后至少4字节、不含NUL，总量不超过Secret上限。

        流程：
        1. 解码之前先限制全部编码字符的总数，避免为超大输入分配内存；
        2. 解码后核对总字节数、每项长度与NUL，并要求重新编码与原文相同（规范编码）；
        3. 把注入的Secret值与保护原值合在一起生成脱敏模式，模式过多或值过短时拒绝。
        """
        # 1. 编码总长上限 = 4 × ((Secret上限 + 2 × 项数) // 3)：每项的规范填充最多多出 2 字节。
        encoded_limit = 4 * ((MAX_SECRET_BYTES + 2 * len(self.output_redaction_base64)) // 3)
        if sum(map(len, self.output_redaction_base64)) > encoded_limit:
            raise ValueError("Process保护编码池超过上限")
        # 2. 解码并检查原值。
        values = self.output_values()
        if (
            sum(map(len, values)) > MAX_SECRET_BYTES
            or any(len(value) < 4 or b"\0" in value for value in values)
            or tuple(base64.b64encode(value).decode("ascii") for value in values)
            != self.output_redaction_base64
        ):
            raise ValueError("Process持久前保护材料无效")
        # 3. Owner会用同一组值建脱敏器；这里提前确认它们能生成模式。
        injected = tuple(self.start.environment[name].encode() for name in self.start.secret_names)
        try:
            secret_patterns((*injected, *values))
        except KernelError:
            raise ValueError("Process联合保护模式超过上限") from None
        return self


def protected_owner_start(
    start: ProcessOwnerStart, source: OutputRedactionSource | None
) -> ProcessOwnerStart | ProcessOwnerStartV2:
    """为Start帧加上输出保护原值；Supervisor在写入Lease之前调用，失败时不留下任何持久状态。

    父进程在创建Lease及Owner前检查快照和完整封套；无保护时保留v1字节合同。

    流程：
    1. `source`为`None`时原样返回v1 Start帧；
    2. 取原值：必须是最多 32 项的`tuple`，每项是`bytes`，总量不超过`MAX_SECRET_BYTES`；
    3. 构造v2封套（触发`bounded_protection`校验）；
    4. 序列化后加上换行不得超过`MAX_OWNER_CONTROL_FRAME_BYTES`。
    第2～4步的任何异常（包括`source`自身抛出的异常）都统一报`process_output_protection_unavailable`。

    Args:
        start: 已校验的v1 Start帧。
        source: 输出保护原值的来源；为`None`时不加保护。

    Returns:
        `source`为`None`时是`start`本身；否则是包住`start`的v2封套。

    Raises:
        KernelError: `process_output_protection_unavailable`，保护原值不可用、无效或帧超长。
    """
    if source is None:
        return start
    try:
        values = source.output_redaction_values()
        if (
            type(values) is not tuple
            or len(values) > 32
            or any(type(value) is not bytes for value in values)
            or sum(map(len, values)) > MAX_SECRET_BYTES
        ):
            raise ValueError
        packet = ProcessOwnerStartV2(
            start=start,
            output_redaction_base64=tuple(base64.b64encode(value).decode() for value in values),
        )
        if len(packet.model_dump_json().encode()) + 1 > MAX_OWNER_CONTROL_FRAME_BYTES:
            raise ValueError
        return packet
    except Exception:
        raise KernelError(
            "process_output_protection_unavailable", "Process缺少有效持久前保护能力"
        ) from None


def decode_owner_start(body: bytes) -> tuple[ProcessOwnerStart, tuple[bytes, ...]]:
    """解析Owner从控制管道读到的Start帧，按`spec_version`选择v1或v2。

    显式版本分派；不接受旧Owner静默忽略的新保护字段：两种合同都禁止未知字段，v1帧里出现v2的
    保护字段会被拒绝。

    Args:
        body: 一行Start帧，不含结尾换行。

    Returns:
        `(v1 Start帧, 输出保护原值)`；v1帧没有保护原值，第二项是空元组。

    Raises:
        pydantic.ValidationError: 帧不是合法JSON、版本未知或不满足合同。
    """
    packet: ProcessOwnerStart | ProcessOwnerStartV2 = TypeAdapter(
        Annotated[ProcessOwnerStart | ProcessOwnerStartV2, Field(discriminator="spec_version")]
    ).validate_json(body)
    if isinstance(packet, ProcessOwnerStartV2):
        return packet.start, packet.output_values()
    return packet, ()


# Start之后Supervisor发给Owner的控制命令：写stdin、关闭stdin、调整PTY尺寸或停止进程。
# 由`supervisor.SupervisedProcess`构造，Owner逐行解析并执行；解析失败时Owner按故障终止进程。
#
# 校验保证每种操作只带自己的字段：stdin带1到65536字节的规范Base64数据；resize带列数与行数；
# stop带原因cancelled或closed；close_stdin不带任何字段。
class ProcessOwnerCommand(SupervisionContract):
    # 命令格式版本，固定为`harnessix.process-owner-command/v1`。
    spec_version: Literal["harnessix.process-owner-command/v1"] = (
        "harnessix.process-owner-command/v1"
    )
    # 操作：`stdin`写入数据，`close_stdin`关闭stdin，`resize`调整PTY尺寸，`stop`停止进程树。
    operation: Literal["stdin", "close_stdin", "resize", "stop"]
    # `stdin`操作的数据，规范Base64，原始 1 到 65536 字节；其他操作为`None`。
    data_base64: str | None = Field(
        default=None, max_length=4 * ((_MAX_STDIN_COMMAND_BYTES + 2) // 3)
    )
    # `resize`操作的列数（字符格），20 到 1000；其他操作为`None`。
    columns: int | None = Field(default=None, ge=20, le=1000)
    # `resize`操作的行数（字符行），5 到 1000；其他操作为`None`。
    rows: int | None = Field(default=None, ge=5, le=1000)
    # `stop`操作的停止原因，只能是`cancelled`或`closed`；其他操作为`None`。
    reason: ProcessStopReason | None = None

    def data(self) -> bytes:
        """返回stdin命令携带的原始字节；没有数据字段时为空。

        Returns:
            `data_base64`严格解码后的字节；`data_base64`为`None`时是`b""`。

        Raises:
            binascii.Error: `data_base64`不是合法Base64（`ValueError`的子类）。
        """
        return (
            b"" if self.data_base64 is None else base64.b64decode(self.data_base64, validate=True)
        )

    @model_validator(mode="after")
    def command_shape(self) -> Self:
        """校验数据是规范Base64，并且每种操作只携带属于自己的字段。

        先确认`data_base64`能解码，并且重新编码后与原文完全相同（拒绝带多余填充或换行等非规范
        写法，使同一份数据只有一种编码）；再按`operation`查`_COMMAND_FIELD_RULES`，检查这种操作
        的字段搭配。
        """
        try:
            data = self.data()
        except ValueError:
            raise ValueError("Process owner stdin不是规范Base64") from None
        if self.data_base64 is not None and base64.b64encode(data).decode() != self.data_base64:
            raise ValueError("Process owner stdin不是规范Base64")
        _COMMAND_FIELD_RULES[self.operation](self, data)
        return self


# 以下四个函数分别检查一种操作的字段搭配。`data_base64`与`reason`按真假值判断（空字符串视为没有
# 数据），`columns`、`rows`按是否为None判断，与校验器原有的写法一致。


def _require_stdin_fields(command: ProcessOwnerCommand, data: bytes) -> None:
    """`stdin`命令必须带 1 到`_MAX_STDIN_COMMAND_BYTES`字节的数据，且不带尺寸与停止原因。

    Args:
        command: 待校验的命令。
        data: 已解码的`data_base64`。

    Raises:
        ValueError: 字段搭配不符。
    """
    if (
        not data
        or len(data) > _MAX_STDIN_COMMAND_BYTES
        or any(value is not None for value in (command.columns, command.rows, command.reason))
    ):
        raise ValueError("Process owner stdin命令无效")


def _require_resize_fields(command: ProcessOwnerCommand, data: bytes) -> None:
    """`resize`命令必须同时带列数与行数，且不带数据与停止原因。

    Args:
        command: 待校验的命令。
        data: 已解码的`data_base64`；本检查不使用。

    Raises:
        ValueError: 字段搭配不符。
    """
    if command.columns is None or command.rows is None or command.data_base64 or command.reason:
        raise ValueError("Process owner resize命令无效")


def _require_stop_fields(command: ProcessOwnerCommand, data: bytes) -> None:
    """`stop`命令的原因只能是`cancelled`或`closed`，且不带数据与尺寸。

    其余停止原因（例如`timeout`、`output_limit`）由Owner自己判定，Supervisor不能通过命令指定。

    Args:
        command: 待校验的命令。
        data: 已解码的`data_base64`；本检查不使用。

    Raises:
        ValueError: 字段搭配不符。
    """
    if (
        command.reason not in {"cancelled", "closed"}
        or command.data_base64
        or any(value is not None for value in (command.columns, command.rows))
    ):
        raise ValueError("Process owner stop命令无效")


def _require_close_stdin_fields(command: ProcessOwnerCommand, data: bytes) -> None:
    """`close_stdin`命令不带任何可选字段。

    Args:
        command: 待校验的命令。
        data: 已解码的`data_base64`；本检查不使用。

    Raises:
        ValueError: 字段搭配不符。
    """
    if (
        command.data_base64
        or command.reason
        or any(value is not None for value in (command.columns, command.rows))
    ):
        raise ValueError("Process owner close_stdin命令无效")


# 每种操作对应的字段检查；`operation`字段的Literal保证这里的四个键覆盖全部取值。
_COMMAND_FIELD_RULES: dict[str, Callable[[ProcessOwnerCommand, bytes], None]] = {
    "stdin": _require_stdin_fields,
    "resize": _require_resize_fields,
    "stop": _require_stop_fields,
    "close_stdin": _require_close_stdin_fields,
}
