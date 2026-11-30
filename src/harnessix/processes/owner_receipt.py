"""受监督进程：签名、原子发布并验证Process Owner事实回执。

回执是Owner向Supervisor报告进程事实的唯一通道。Owner在进程启动后、输出有进展时和结束时，
把一份完整的回执原子地写到Run目录的`receipt.json`，覆盖上一份；Supervisor轮询读取。回执用Lease中的
`owner_token`做HMAC-SHA256签名，并带`process_id`与`owner_identity`，读取方据此拒绝被改动、
串到别的进程或出自其他Owner的回执。

本模块不决定何时轮询，也不把回执写进Lease（见`receipt_polling.py`、`receipt_projection.py`）；
Windows上打开与替换回执文件的细节在`windows_receipt.py`。
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import os
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Literal, Self, overload
from uuid import UUID

from pydantic import ConfigDict, Field, ValidationError, model_validator

from harnessix.domain.errors import KernelError
from harnessix.processes.supervision_contracts import (
    ProcessOutputObservation,
    ProcessStopReason,
    SupervisionContract,
)
from harnessix.tools.contracts import Revision

# 回执文件的字节上限（64 KiB），写入和读取两侧都按它拒绝；状态备份读取回执时也用它限长。
MAX_OWNER_RECEIPT_BYTES = 64 * 1024
# 原始输出字节计数的上限（有符号64位整数的最大值）；原始输出只计数和求摘要，不落盘。
MAX_RAW_PROCESS_OUTPUT_BYTES = 2**63 - 1
# 读取回执时每次尝试之前的等待秒数，共 7 次尝试，合计最多等待 0.912 秒。只有两种情况会进入下一次
# 尝试：Windows上的瞬时共享或访问冲突，以及读取期间回执文件被新版本替换（Windows打开回执时报告的
# `process_owner_receipt_changed`）；其他失败立即报错。
_WINDOWS_RECEIPT_READ_DELAYS_SECONDS = (0.0, 0.002, 0.01, 0.05, 0.1, 0.25, 0.5)


class RawProcessOutputObservation(SupervisionContract):
    """私有原始流观察，仅认证数量、摘要和结束事实，不保留正文。"""

    model_config = ConfigDict(revalidate_instances="always")
    # 脱敏之前从这一路读到的总字节数，0 到`MAX_RAW_PROCESS_OUTPUT_BYTES`。
    observed_bytes: int = Field(ge=0, le=MAX_RAW_PROCESS_OUTPUT_BYTES)
    # 全部原始字节的SHA-256（64 位小写十六进制）；没有字节时是空串的摘要。
    sha256: Revision = Field(min_length=64, max_length=64)
    # 这一路正常读到结尾时为真；排水超时、读取出错或启动失败时为假。
    eof: bool

    @model_validator(mode="after")
    def consistent_empty_output(self) -> Self:
        """校验字节数为零时摘要是空串的SHA-256。"""
        if self.observed_bytes == 0 and self.sha256 != hashlib.sha256(b"").hexdigest():
            raise ValueError("空Process原始输出摘要不一致")
        return self


# v1与v2回执共有的字段和形状校验；不直接实例化。
#
# 校验保证：`pid`与`started_at`同有同无；running必须有二者，并且没有`finished_at`、`stop_reason`和
# `returncode`；终态必须有带时区的`finished_at`和`stop_reason`；exited必须启动过并带`returncode`，
# 其他状态不带；failed必须从未启动，原因只能是launch_failed；unknown的原因只能是cleanup_failed或
# unknown；结束不早于开始。
class _ProcessOwnerReceiptFacts(SupervisionContract):
    # 版本占位保持原v1字段顺序；具体子类各自约束Literal，不相互覆写。
    spec_version: str
    # 回执所属进程的Process ID，等于Start帧里的`process_id`。
    process_id: UUID
    # 发布回执的Owner实例标识（Supervisor为每次启动生成的 32 字节随机数的十六进制）。
    owner_identity: Revision
    # `running`：目标进程运行中；`exited`：已结束且清理得到确认；`failed`：目标没能启动；
    # `unknown`：无法确认进程树已经清理。
    state: Literal["running", "exited", "failed", "unknown"]
    # Owner一侧的回执序号，从1起递增；Supervisor忽略序号不大于已接受值的回执。它与Lease的序号无关。
    sequence: int = Field(ge=1)
    # 目标进程的PID；`None`表示目标从未启动。只用于诊断，不作为控制权限。
    pid: int | None = Field(default=None, ge=2, le=2**32 - 1)
    # 目标进程启动的时间；与`pid`同有同无。
    started_at: datetime | None = None
    # 终态的结束时间，必须带时区；运行态为`None`。
    finished_at: datetime | None = None
    # 目标进程的退出码，只有`exited`带；POSIX上被信号终止时是负的信号编号，Windows上是
    # 32 位无符号退出码。
    returncode: int | None = Field(default=None, ge=-(2**31), le=2**32 - 1)
    # 终态的停止原因；运行态为`None`。
    stop_reason: ProcessStopReason | None = None
    # stdout脱敏之后的观察与落盘前缀摘要。
    stdout: ProcessOutputObservation
    # stderr脱敏之后的观察与落盘前缀摘要。
    stderr: ProcessOutputObservation
    # 以owner_token为密钥、对除本字段外全部字段的规范JSON计算的HMAC-SHA256。
    mac: Revision = Field(repr=False)

    @model_validator(mode="after")
    def receipt_shape(self) -> Self:
        """校验运行态与终态各自必须出现和不得出现的字段；逐项条件见类上方的说明。"""
        running = self.state == "running"
        started = self.pid is not None and self.started_at is not None
        if (self.pid is None) != (self.started_at is None):
            raise ValueError("Process owner运行身份不完整")
        if running:
            if not started or self.finished_at is not None or self.stop_reason is not None:
                raise ValueError("运行中Process owner事实不一致")
            if self.returncode is not None:
                raise ValueError("运行中Process owner不能包含returncode")
            return self
        return self._terminal_shape(started)

    def _terminal_shape(self, started: bool) -> Self:
        """检查终态回执（`exited`、`failed`、`unknown`）的字段；运行态由`receipt_shape`检查。

        检查按固定顺序进行，第一项不满足的检查决定错误消息：`finished_at`存在且带时区、
        `stop_reason`存在；`returncode`与状态相符（`_require_receipt_returncode`）；停止原因与状态
        相符（`_require_receipt_stop_reason`）；有启动时间时它带时区且不晚于结束时间。

        Args:
            started: `pid`与`started_at`是否都存在，即Owner是否确认目标进程已经启动。

        Returns:
            校验通过时返回回执本身。

        Raises:
            ValueError: 任一项检查不满足。
        """
        if self.finished_at is None or self.finished_at.tzinfo is None or self.stop_reason is None:
            raise ValueError("Process owner终态事实不完整")
        _require_receipt_returncode(self.state, started, self.returncode)
        _require_receipt_stop_reason(self.state, started, self.stop_reason)
        if self.started_at is not None:
            if self.started_at.tzinfo is None or self.finished_at < self.started_at:
                raise ValueError("Process owner时间顺序无效")
        return self


def _require_receipt_returncode(state: str, started: bool, returncode: int | None) -> None:
    """要求`exited`回执确认过启动并带`returncode`，其他终态回执不带`returncode`。

    Args:
        state: 回执状态，`exited`、`failed`或`unknown`。
        started: Owner是否确认目标进程已经启动。
        returncode: 回执里的退出码；`None`表示没有。

    Raises:
        ValueError: `exited`回执缺少启动事实或`returncode`；或非`exited`回执带了`returncode`。
    """
    if state == "exited":
        if not started or returncode is None:
            raise ValueError("退出Process owner缺少运行事实")
    elif returncode is not None:
        raise ValueError("非退出Process owner不能包含returncode")


def _require_receipt_stop_reason(
    state: str, started: bool, stop_reason: ProcessStopReason | None
) -> None:
    """要求终态回执的停止原因与状态相符。

    `failed`表示目标进程没能启动，所以回执不能带启动事实，原因只能是`launch_failed`；`unknown`
    表示Owner无法确认进程树已经清理，原因只能是`cleanup_failed`或`unknown`。

    Args:
        state: 回执状态，`exited`、`failed`或`unknown`；`exited`的停止原因不在这里限制。
        started: Owner是否确认目标进程已经启动。
        stop_reason: 回执里的停止原因，调用方已确认它不是`None`。

    Raises:
        ValueError: 违反上述任一条规则。
    """
    if state == "failed" and (started or stop_reason != "launch_failed"):
        raise ValueError("Process owner启动失败事实不一致")
    if state == "unknown" and stop_reason not in {"cleanup_failed", "unknown"}:
        raise ValueError("Process owner未知终态原因无效")


# v1回执：只含脱敏后的输出观察。PTY与ConPTY终端下Owner发布这一版。
class ProcessOwnerReceipt(_ProcessOwnerReceiptFacts):
    # 回执格式版本，固定为`harnessix.process-owner-receipt/v1`。
    spec_version: Literal["harnessix.process-owner-receipt/v1"] = (
        "harnessix.process-owner-receipt/v1"
    )


# v2回执：在v1之上增加两路输出脱敏之前的原始观察（字节数、摘要、是否结束）。pipe终端下Owner发布这一
# 版；需要证明原始字节的读取方（Git基准）要求必须是它。
class ProcessOwnerReceiptV2(_ProcessOwnerReceiptFacts):
    # 回执格式版本，固定为`harnessix.process-owner-receipt/v2`。
    spec_version: Literal["harnessix.process-owner-receipt/v2"] = (
        "harnessix.process-owner-receipt/v2"
    )
    # stdout脱敏之前的原始观察。
    raw_stdout: RawProcessOutputObservation
    # stderr脱敏之前的原始观察。
    raw_stderr: RawProcessOutputObservation


# 任一版本的回执；读取方按`spec_version`区分（见`parse_owner_receipt`）。
OwnerReceipt = ProcessOwnerReceipt | ProcessOwnerReceiptV2


def parse_owner_receipt(body: bytes | str) -> OwnerReceipt:
    """显式按版本解析私有回执；仅校验合同，不代替身份与MAC验证。

    流程：
    1. 字节数必须在 1 到`MAX_OWNER_RECEIPT_BYTES`之间；
    2. 先解析成JSON，顶层必须是对象；
    3. 按`spec_version`选择v1或v2合同做严格校验；其他版本拒绝。

    Args:
        body: 回执文件正文；`str`先按UTF-8编码再检查长度。

    Returns:
        通过合同校验的v1或v2回执，`mac`尚未核对。

    Raises:
        ValueError: 长度不在范围内、不是JSON对象（含`json.JSONDecodeError`）、版本无效，或不满足
            合同（`pydantic.ValidationError`是`ValueError`的子类）。
    """
    encoded = body.encode("utf-8") if isinstance(body, str) else body
    if not encoded or len(encoded) > MAX_OWNER_RECEIPT_BYTES:
        raise ValueError("Process owner回执字节数无效")
    payload = json.loads(encoded)
    if not isinstance(payload, dict):
        raise ValueError("Process owner回执必须是JSON对象")
    version = payload.get("spec_version")
    if version == "harnessix.process-owner-receipt/v1":
        return ProcessOwnerReceipt.model_validate_json(encoded)
    if version == "harnessix.process-owner-receipt/v2":
        return ProcessOwnerReceiptV2.model_validate_json(encoded)
    raise ValueError("Process owner回执版本无效")


def _canonical_payload(receipt: OwnerReceipt) -> bytes:
    """返回MAC的输入：除`mac`外全部字段的规范JSON（键排序、无空白、UTF-8）。

    `spec_version`也在输入里，所以v1回执的MAC不能用于冒充v2回执，反之亦然。

    Args:
        receipt: 任一版本的回执。

    Returns:
        规范JSON的UTF-8字节；非ASCII字符原样保留，拒绝NaN与无穷大。
    """
    payload = receipt.model_dump(mode="json", exclude={"mac"}, warnings="error")
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def owner_receipt_mac(receipt: OwnerReceipt, owner_token: Revision) -> str:
    """用`owner_token`计算回执的HMAC-SHA256（十六进制）；不读取回执里已有的`mac`。

    Args:
        receipt: 要签名或核对的回执；`mac`字段不参与计算。
        owner_token: 签名密钥，64 位十六进制，解码后必须正好 32 字节；来自Lease与Start帧。

    Returns:
        64 位小写十六进制的HMAC-SHA256。

    Raises:
        KernelError: `process_owner_token_invalid`，`owner_token`不是32字节的十六进制。
    """
    try:
        key = bytes.fromhex(owner_token)
    except ValueError:
        raise KernelError("process_owner_token_invalid", "Process owner token无效") from None
    if len(key) != 32:
        raise KernelError("process_owner_token_invalid", "Process owner token无效")
    return hmac.new(key, _canonical_payload(receipt), hashlib.sha256).hexdigest()


@overload
def sign_owner_receipt(
    *,
    process_id: UUID,
    owner_identity: Revision,
    state: Literal["running", "exited", "failed", "unknown"],
    sequence: int,
    owner_token: Revision,
    stdout: ProcessOutputObservation,
    stderr: ProcessOutputObservation,
    pid: int | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    returncode: int | None = None,
    stop_reason: ProcessStopReason | None = None,
    raw_stdout: None = None,
    raw_stderr: None = None,
) -> ProcessOwnerReceipt: ...


@overload
def sign_owner_receipt(
    *,
    process_id: UUID,
    owner_identity: Revision,
    state: Literal["running", "exited", "failed", "unknown"],
    sequence: int,
    owner_token: Revision,
    stdout: ProcessOutputObservation,
    stderr: ProcessOutputObservation,
    pid: int | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    returncode: int | None = None,
    stop_reason: ProcessStopReason | None = None,
    raw_stdout: RawProcessOutputObservation,
    raw_stderr: RawProcessOutputObservation,
) -> ProcessOwnerReceiptV2: ...


@overload
def sign_owner_receipt(
    *,
    process_id: UUID,
    owner_identity: Revision,
    state: Literal["running", "exited", "failed", "unknown"],
    sequence: int,
    owner_token: Revision,
    stdout: ProcessOutputObservation,
    stderr: ProcessOutputObservation,
    pid: int | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    returncode: int | None = None,
    stop_reason: ProcessStopReason | None = None,
    raw_stdout: RawProcessOutputObservation | None,
    raw_stderr: RawProcessOutputObservation | None,
) -> OwnerReceipt: ...


def sign_owner_receipt(
    *,
    process_id: UUID,
    owner_identity: Revision,
    state: Literal["running", "exited", "failed", "unknown"],
    sequence: int,
    owner_token: Revision,
    stdout: ProcessOutputObservation,
    stderr: ProcessOutputObservation,
    pid: int | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    returncode: int | None = None,
    stop_reason: ProcessStopReason | None = None,
    raw_stdout: RawProcessOutputObservation | None = None,
    raw_stderr: RawProcessOutputObservation | None = None,
) -> OwnerReceipt:
    """按给定事实构造一份回执并签名；Owner发布回执前调用。

    两路原始观察都给出时生成v2回执，都不给出时生成v1回执。函数只在内存中构造，
    写文件由`write_owner_receipt`完成。

    流程：
    1. 两路原始观察必须同时给出或同时省略；
    2. 以全零占位`mac`按版本构造并校验回执形状；
    3. 对除`mac`外的规范JSON计算HMAC，写回`mac`。

    Args:
        process_id: 回执所属进程的Process ID。
        owner_identity: 本Owner实例的标识，来自Start帧。
        state: 回执状态：`running`、`exited`、`failed`或`unknown`。
        sequence: Owner一侧的回执序号，从1起递增。
        owner_token: 签名密钥，来自启动请求。
        stdout: stdout脱敏之后的观察。
        stderr: stderr脱敏之后的观察。
        pid: 目标进程的PID；目标从未启动时为`None`。
        started_at: 目标进程启动时间；与`pid`同有同无。
        finished_at: 终态的结束时间（带时区）；`running`时为`None`。
        returncode: 目标进程的退出码；只有`exited`给出。
        stop_reason: 终态的停止原因；`running`时为`None`。
        raw_stdout: 脱敏之前的stdout观察；必须与`raw_stderr`同时给出或同时省略。
        raw_stderr: 脱敏之前的stderr观察；规则同`raw_stdout`。

    Returns:
        已签名的回执：给出原始观察时是`ProcessOwnerReceiptV2`，否则是`ProcessOwnerReceipt`。

    Raises:
        KernelError: `process_owner_receipt_invalid`，只给出了一路原始观察；
            `process_owner_token_invalid`，密钥格式无效。
        pydantic.ValidationError: 事实不满足回执的形状约束。
    """
    # 1. 原始观察必须成对出现。
    if (raw_stdout is None) != (raw_stderr is None):
        raise KernelError("process_owner_receipt_invalid", "Process owner原始双流观察不完整")
    # 2. 以全零占位MAC构造并校验形状；占位值不进入MAC输入。
    facts = dict(
        process_id=process_id,
        owner_identity=owner_identity,
        state=state,
        sequence=sequence,
        pid=pid,
        started_at=started_at,
        finished_at=finished_at,
        returncode=returncode,
        stop_reason=stop_reason,
        stdout=stdout,
        stderr=stderr,
        mac="0" * 64,
    )
    unsigned: OwnerReceipt
    if raw_stdout is not None and raw_stderr is not None:
        unsigned = ProcessOwnerReceiptV2.model_validate(
            {**facts, "raw_stdout": raw_stdout, "raw_stderr": raw_stderr}
        )
    else:
        unsigned = ProcessOwnerReceipt.model_validate(facts)
    # 3. 计算真正的MAC并替换占位值。
    return unsigned.model_copy(update={"mac": owner_receipt_mac(unsigned, owner_token)})


def verify_owner_receipt(
    receipt: OwnerReceipt,
    *,
    owner_token: Revision,
    process_id: UUID,
    owner_identity: Revision | None = None,
) -> OwnerReceipt:
    """核对回执的合同形状、所属进程、Owner标识与MAC，返回重新校验过的回执。

    MAC用常数时间比较。通过核对只说明回执出自持有`owner_token`的Owner并且属于这个进程；是否比已接受
    的回执更新由调用方按`sequence`判断。

    流程：
    1. 把回执序列化后按版本重新解析，拒绝绕过校验构造的对象；
    2. 核对Process ID、Owner标识（给出时）与MAC。

    Args:
        receipt: 待核对的回执，通常刚从文件解析出来。
        owner_token: Lease中保存的签名密钥。
        process_id: 期望的进程标识。
        owner_identity: 期望的Owner实例标识；为`None`时不核对这一项。

    Returns:
        重新解析得到的回执对象（不是传入的同一个对象）。

    Raises:
        KernelError: `process_owner_receipt_invalid`，形状、进程、Owner标识或MAC任一不符；
            `process_owner_token_invalid`，密钥格式无效。
    """
    try:
        checked = parse_owner_receipt(receipt.model_dump_json(warnings="error"))
    except (ValidationError, ValueError, TypeError):
        raise KernelError("process_owner_receipt_invalid", "Process owner回执无效") from None
    if (
        checked.process_id != process_id
        or (owner_identity is not None and checked.owner_identity != owner_identity)
        or not hmac.compare_digest(checked.mac, owner_receipt_mac(checked, owner_token))
    ):
        raise KernelError("process_owner_receipt_invalid", "Process owner回执绑定无效")
    return checked


def _read_owner_receipt_once(path: Path) -> OwnerReceipt:
    """读一次回执文件并按合同解析，不验证MAC。

    POSIX上不跟随符号链接；文件大小必须在上限内，读到的字节数必须与打开时的大小一致。
    Windows经`windows_receipt.open_owner_receipt`打开，其“回执已被替换”的错误原样传播，
    供调用方重试。

    流程：
    1. 打开回执文件（POSIX上带`O_NOFOLLOW`），描述符登记为退出时关闭；
    2. 按`fstat`得到的大小读取：大小必须在 1 到`MAX_OWNER_RECEIPT_BYTES`之间，读到的总字节数
       必须正好等于它（中途读到结尾即视为文件被截断）；
    3. 按版本解析。

    Args:
        path: 回执文件路径（`<Run目录>/receipt.json`）。

    Returns:
        通过合同校验的回执，`mac`尚未核对。

    Raises:
        FileNotFoundError: 回执文件不存在。
        OSError: 打开或读取失败（Windows上的共享冲突也以`OSError`出现）。
        KernelError: `process_owner_receipt_changed`，Windows上读取期间回执名称被替换。
        ValueError: 大小越界、读取长度不符、Windows打开时报告的其他`KernelError`（文件绑定
            无效），或内容不满足合同。
    """
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        # 1～2. 打开并按打开时的大小读完整个文件。
        with ExitStack() as resources:
            if os.name == "nt":
                from harnessix.processes.windows_receipt import open_owner_receipt

                descriptor = resources.enter_context(open_owner_receipt(path))
            else:
                descriptor = os.open(path, flags)
                resources.callback(os.close, descriptor)
            info = os.fstat(descriptor)
            if info.st_size <= 0 or info.st_size > MAX_OWNER_RECEIPT_BYTES:
                raise ValueError
            chunks: list[bytes] = []
            # 还需读取的字节数，初值是打开时的文件大小。
            remaining = info.st_size
            while remaining:
                chunk = os.read(descriptor, remaining)
                if not chunk:
                    raise ValueError
                chunks.append(chunk)
                remaining -= len(chunk)
            body = b"".join(chunks)
    except KernelError as error:
        if error.code == "process_owner_receipt_changed":
            raise
        raise ValueError("Process owner回执文件绑定无效") from None
    if len(body) != info.st_size:
        raise ValueError
    return parse_owner_receipt(body)


def _is_windows_sharing_error(error: OSError) -> bool:
    """识别Win32或CRT投影的Windows瞬时共享/访问冲突。

    Owner正在替换回执时，读取方打开文件可能短暂得到这两类错误，重读即可成功。

    Args:
        error: 读取回执时捕获的`OSError`。

    Returns:
        `winerror`是 5（`ERROR_ACCESS_DENIED`）或 32（`ERROR_SHARING_VIOLATION`），或在Windows上
        是`errno`为`EACCES`的`PermissionError`时为真；其他情况为假。
    """

    return getattr(error, "winerror", None) in {5, 32} or (
        os.name == "nt" and isinstance(error, PermissionError) and error.errno == errno.EACCES
    )


def read_owner_receipt(
    path: Path,
    *,
    owner_token: Revision,
    process_id: UUID,
    owner_identity: Revision | None = None,
) -> OwnerReceipt:
    """读取并验证Run目录中的当前回执；Supervisor每次轮询调用。

    读取可能因重试而阻塞近一秒，异步调用方应放到线程中执行。步骤：
    1. 读取并解析回执文件，遇到可重试的失败时按`_WINDOWS_RECEIPT_READ_DELAYS_SECONDS`等待后重读
       （见`_read_receipt_with_retries`）；
    2. 核对回执的所属进程、Owner标识与MAC（`verify_owner_receipt`）。

    Args:
        path: 回执文件路径（`<Run目录>/receipt.json`）。
        owner_token: Lease中保存的签名密钥。
        process_id: 期望的Process ID。
        owner_identity: 期望的Owner实例标识；为`None`时接受任何Owner标识（Supervisor尚未从
            回执里采用标识时）。

    Returns:
        通过认证的当前回执。

    Raises:
        KernelError: `process_owner_receipt_missing`，回执文件不存在（Owner尚未发布）；
            `process_owner_receipt_invalid`，文件损坏、读取失败、重试耗尽，或回执未通过
            `verify_owner_receipt`；`process_owner_token_invalid`，密钥格式无效。失败阶段记录在异常
            的notes里，不含回执内容。
    """
    receipt = _read_receipt_with_retries(path)
    return verify_owner_receipt(
        receipt,
        owner_token=owner_token,
        process_id=process_id,
        owner_identity=owner_identity,
    )


def _read_receipt_with_retries(path: Path) -> OwnerReceipt:
    """读取并解析回执文件（不验证MAC），可重试的失败按`_WINDOWS_RECEIPT_READ_DELAYS_SECONDS`重读。

    每次尝试前先等待该次的秒数，再调用`_read_owner_receipt_once`。各种失败的去向：
    - 文件不存在：立即报`process_owner_receipt_missing`，不重试；
    - 读取期间回执被替换（`process_owner_receipt_changed`）：还有下一次尝试时重读，最后一次仍
      如此时报`process_owner_receipt_invalid`，note为`receipt_snapshot_changed:attempt=<次数>`；
    - 其他`KernelError`：原样传出；
    - Windows瞬时共享或访问冲突：还有下一次尝试时重读；其余`OSError`以及最后一次的冲突报
      `process_owner_receipt_invalid`，note为`receipt_io=<winerror>:<errno>:attempt=<次数>`；
    - 内容或文件绑定无效：立即报`process_owner_receipt_invalid`，note为
      `receipt_stage=content_or_file_binding`。

    Args:
        path: 回执文件路径。

    Returns:
        解析成功的回执，`mac`尚未核对。

    Raises:
        KernelError: 见上。
    """
    receipt: OwnerReceipt | None = None
    # 最后一次尝试的下标（从 0 起）；到这一次时可重试的失败也不再重试。
    last_attempt = len(_WINDOWS_RECEIPT_READ_DELAYS_SECONDS) - 1
    for index, delay_seconds in enumerate(_WINDOWS_RECEIPT_READ_DELAYS_SECONDS):
        if delay_seconds:
            time.sleep(delay_seconds)
        try:
            receipt = _read_owner_receipt_once(path)
            break
        except FileNotFoundError:
            raise KernelError("process_owner_receipt_missing", "Process owner回执不存在") from None
        except KernelError as error:
            if error.code != "process_owner_receipt_changed":
                raise
            if index < last_attempt:
                continue
            raise _build_corrupt_receipt_error(
                f"receipt_snapshot_changed:attempt={index + 1}"
            ) from None
        except OSError as error:
            if _is_windows_sharing_error(error) and index != last_attempt:
                continue
            raise _build_corrupt_receipt_error(
                _format_receipt_io_note(error, attempt=index + 1)
            ) from None
        except (ValidationError, ValueError, TypeError):
            raise _build_corrupt_receipt_error("receipt_stage=content_or_file_binding") from None
    # 循环只会以`break`、`return`或抛错结束：最后一次尝试的每个失败分支都会抛错。
    assert receipt is not None
    return receipt


def _build_corrupt_receipt_error(note: str) -> KernelError:
    """构造“回执损坏”错误（`process_owner_receipt_invalid`），把失败阶段`note`记在异常的notes里。

    Args:
        note: 失败阶段说明，例如`receipt_stage=content_or_file_binding`；不得含回执内容。

    Returns:
        带一条note的新异常，由调用方抛出。
    """
    failure = KernelError("process_owner_receipt_invalid", "Process owner回执损坏")
    failure.add_note(note)
    return failure


def _format_receipt_io_note(error: OSError, *, attempt: int) -> str:
    """读取回执的IO失败说明：`receipt_io=<winerror>:<errno>:attempt=<第几次尝试>`，缺失的码记为0。

    Args:
        error: 读取时的`OSError`。
        attempt: 第几次尝试，从 1 起。

    Returns:
        上述格式的说明字符串。
    """
    return (
        f"receipt_io={getattr(error, 'winerror', None) or 0}:{error.errno or 0}:attempt={attempt}"
    )


def write_owner_receipt(path: Path, receipt: OwnerReceipt) -> None:
    """原子发布当前回执；调用方必须先持久化回执引用的输出前缀。

    步骤：
    1. 序列化回执，确认不超过`MAX_OWNER_RECEIPT_BYTES`，再按读取方的规则解析一遍并重新序列化，
       保证写出的字节能被`parse_owner_receipt`接受（见`_encode_checked_receipt`）；
    2. Windows上经`windows_receipt.publish_owner_receipt`发布；其他平台先写同目录的临时文件并
       落盘，再用`os.replace`原子替换（见`_replace_receipt_file`）。读取方因此只会看到完整的
       旧回执或完整的新回执。

    Args:
        path: 回执文件路径（`<Run目录>/receipt.json`）。
        receipt: 已签名的回执。

    Raises:
        KernelError: `process_owner_receipt_invalid`（回执超过字节上限或不符合合同，此时不写任何
            文件）；`process_owner_receipt_write_failed`（写入或替换失败，已删除临时文件，旧回执
            保持不变）。
    """
    body = _encode_checked_receipt(receipt)
    if os.name == "nt":
        _publish_receipt_on_windows(path, body)
        return
    _replace_receipt_file(path, body)


def _encode_checked_receipt(receipt: OwnerReceipt) -> bytes:
    """把回执序列化成UTF-8 JSON，经大小检查与一次完整解析后返回重新序列化的字节。

    Args:
        receipt: 已签名的回执。

    Returns:
        经`parse_owner_receipt`解析后再序列化的UTF-8 JSON字节。

    Raises:
        KernelError: `process_owner_receipt_invalid`，超过`MAX_OWNER_RECEIPT_BYTES`或解析失败。
    """
    try:
        body = receipt.model_dump_json(warnings="error").encode("utf-8")
        if len(body) > MAX_OWNER_RECEIPT_BYTES:
            raise KernelError("process_owner_receipt_invalid", "Process owner回执超过字节上限")
        return parse_owner_receipt(body).model_dump_json(warnings="error").encode("utf-8")
    except (ValidationError, ValueError, TypeError):
        raise KernelError("process_owner_receipt_invalid", "Process owner回执无效") from None


def _publish_receipt_on_windows(path: Path, body: bytes) -> None:
    """经`windows_receipt.publish_owner_receipt`发布回执。

    Args:
        path: 回执文件路径。
        body: 已检查过的回执字节。

    Raises:
        KernelError: `process_owner_receipt_write_failed`；失败来自`OSError`时，note记为
            `receipt_publish_io=<winerror>:<errno>`。
    """
    from harnessix.processes.windows_receipt import publish_owner_receipt

    try:
        publish_owner_receipt(path, body)
    except (KernelError, OSError, ValueError) as error:
        failure = KernelError("process_owner_receipt_write_failed", "Process owner回执写入失败")
        if isinstance(error, OSError):
            failure.add_note(
                f"receipt_publish_io={getattr(error, 'winerror', None) or 0}:{error.errno or 0}"
            )
        raise failure from None


def _replace_receipt_file(path: Path, body: bytes) -> None:
    """在非Windows平台上原子替换回执文件。

    临时文件名是`.<回执文件名>.tmp-<pid>`，以`O_EXCL`独占创建、权限`0600`；写完整个`body`后
    `fsync`，再`os.replace`到`path`；POSIX上最后对所在目录`fsync`，让替换本身也落盘。

    Args:
        path: 回执文件路径。
        body: 已检查过的回执字节。

    Raises:
        KernelError: `process_owner_receipt_write_failed`，任一步失败；此时已关闭文件描述符并删除
            临时文件（临时文件不存在时忽略），`path`处的旧回执保持不变。
    """
    # 临时名带Owner进程ID；`O_EXCL`保证不会复用一个已存在的同名文件。
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    # 临时文件的描述符；关闭后置为`None`，失败路径据此决定是否还要关闭。
    descriptor: int | None = None
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        descriptor = os.open(temporary, flags, 0o600)
        _write_all(descriptor, body)
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        os.replace(temporary, path)
        if os.name == "posix":
            _fsync_directory(path.parent)
    except (OSError, ValueError):
        if descriptor is not None:
            os.close(descriptor)
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise KernelError(
            "process_owner_receipt_write_failed", "Process owner回执写入失败"
        ) from None


def _write_all(descriptor: int, body: bytes) -> None:
    """把`body`完整写入`descriptor`，处理部分写入；`os.write`返回 0 或负数时抛出`OSError`。

    Args:
        descriptor: 已打开的临时回执文件描述符。
        body: 要写入的全部字节。

    Raises:
        OSError: 写入失败，或某次写入返回 0 字节（报`short write`）。
    """
    view = memoryview(body)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _fsync_directory(directory: Path) -> None:
    """对目录本身`fsync`，让其中刚完成的重命名落盘；目录描述符总会被关闭。

    Args:
        directory: 回执所在的Run目录。

    Raises:
        OSError: 打开目录或`fsync`失败。
    """
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
