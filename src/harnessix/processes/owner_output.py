"""受监督进程：持久捕获进程输出并生成有界完整性观察。

Owner把目标进程的每路输出交给一个`CapturedProcessOutput`。它维护两套计量：原始字节（进程实际写出
的内容，只计数和求摘要，从不落盘）与脱敏后的字节（Secret值已替换为标记，按预算写入Run目录的
`stdout.bin`、`stderr.bin`）。POSIX与Windows两个Owner共用本模块。

本模块不读取管道、不决定何时停止进程，也不写回执文件。
"""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.processes.owner_protocol import ProcessOwnerStart
from harnessix.processes.owner_receipt import (
    MAX_RAW_PROCESS_OUTPUT_BYTES,
    OwnerReceipt,
    RawProcessOutputObservation,
    sign_owner_receipt,
)
from harnessix.processes.supervision_contracts import ProcessOutputObservation
from harnessix.secrets.redaction import StreamingSecretRedactor


class CapturedProcessOutput:
    """原始流仅计量；脱敏流独立计量并按额度落盘。

    一路输出对应一个实例，只在Owner进程内单线程使用。调用顺序是若干次`feed`、一次`finish`，
    发布回执前`sync`，最后`close`；实例拥有输出文件的描述符，由`close`释放。

    Attributes:
        eof: `finish`时由调用方给出：这一路是否正常读到结尾。
    """

    def __init__(self, path: Path, secrets: tuple[bytes, ...]) -> None:
        """独占创建输出文件（权限0600，不跟随符号链接）并准备脱敏器。

        Args:
            path: 输出文件路径；文件已存在即失败。
            secrets: 落盘前必须脱敏的原值。

        Raises:
            OSError: 文件已存在或无法创建。
            KernelError: `secret_redaction_unsafe`，某个值过短或脱敏模式过多。
        """
        # CRT文本转换会让物理字节与Receipt摘要分叉；不能依赖宿主默认模式。
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        self._redactor = StreamingSecretRedactor(secrets)
        self._fd = os.open(path, flags, 0o600)
        self._raw_digest = hashlib.sha256()
        self._raw_observed = 0
        self._digest = hashlib.sha256()
        self._persisted_digest = hashlib.sha256()
        self._observed = 0
        self._persisted = 0
        self._closed = False
        self.eof = False

    @property
    def raw_observed(self) -> int:
        """已读到的原始字节数（脱敏之前）。"""
        return self._raw_observed

    @property
    def observed(self) -> int:
        """脱敏器已经放出的字节数；末尾暂留在脱敏窗口里的部分尚未计入。"""
        return self._observed

    @property
    def persisted(self) -> int:
        """已写入输出文件的脱敏字节数。"""
        return self._persisted

    def feed(self, data: bytes, allowance: int) -> int:
        """记入一段刚读到的原始输出，把脱敏器放出的部分按额度写入文件。

        Args:
            data: 原始输出分片。
            allowance: 本次最多还能落盘的字节数；超出的部分只计量、不写入。

        Returns:
            本次脱敏器放出的字节数（不是写入文件的字节数）。

        Raises:
            KernelError: `secret_redaction_closed`（已经`finish`）、`secret_redaction_failed`
                （输入不是`bytes`）、`process_output_limit_exceeded`（原始字节计数超过上限）。
            OSError: 写文件失败。
        """
        # 与脱敏器输入合同一致，拒绝输入不得污染原始统计。
        if self._closed:
            raise KernelError("secret_redaction_closed", "Secret脱敏器已经关闭")
        if type(data) is not bytes:
            raise KernelError("secret_redaction_failed", "Secret脱敏输入必须是bytes")
        observed = self._raw_observed + len(data)
        if observed > MAX_RAW_PROCESS_OUTPUT_BYTES:
            raise KernelError("process_output_limit_exceeded", "Process原始输出观察超过字节上限")
        self._raw_observed = observed
        self._raw_digest.update(data)
        return self._publish(self._redactor.feed(data), allowance)

    def finish(self, allowance: int, *, eof: bool) -> int:
        """结束这一路输出：放出脱敏窗口里暂留的尾部并记录是否读到结尾。

        只有第一次调用生效，之后返回0且不改变`eof`。文件描述符仍然打开，供`sync`使用。

        Args:
            allowance: 尾部最多还能落盘的字节数。
            eof: 这一路是否正常读到结尾。

        Returns:
            本次放出的字节数。
        """
        if self._closed:
            return 0
        emitted = self._publish(self._redactor.finish(), allowance)
        self.eof = eof
        self._closed = True
        return emitted

    def _publish(self, data: bytes, allowance: int) -> int:
        """计量一段脱敏后的输出，并把其中不超过`allowance`的前缀完整写入文件。"""
        self._observed += len(data)
        self._digest.update(data)
        persisted = data[: max(0, allowance)]
        view = memoryview(persisted)
        while view:
            written = os.write(self._fd, view)
            if written <= 0:
                raise OSError("short process output write")
            view = view[written:]
        self._persisted += len(persisted)
        self._persisted_digest.update(persisted)
        return len(data)

    def sync(self) -> None:
        """把输出文件刷到磁盘；发布引用这段前缀的回执之前调用。"""
        os.fsync(self._fd)

    def close(self) -> None:
        """关闭输出文件描述符；可重复调用。"""
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def observation(self) -> ProcessOutputObservation:
        """返回脱敏后输出的当前计量，随回执上报并写入Lease。"""
        return ProcessOutputObservation(
            observed_bytes=self._observed,
            persisted_bytes=self._persisted,
            sha256=self._digest.hexdigest(),
            persisted_sha256=self._persisted_digest.hexdigest(),
            truncated=self._persisted < self._observed,
            eof=self.eof,
        )

    def raw_observation(self) -> RawProcessOutputObservation:
        """返回原始输出的当前计量（字节数、摘要、是否结束），只进入v2回执。"""
        return RawProcessOutputObservation(
            observed_bytes=self._raw_observed,
            sha256=self._raw_digest.hexdigest(),
            eof=self.eof,
        )


def capture_process_streams(
    root: Path, request: ProcessOwnerStart, protected: tuple[bytes, ...]
) -> tuple[CapturedProcessOutput, CapturedProcessOutput]:
    """双平台共用原捕获策略；第二流创建失败时回收第一流FD。"""
    values = (*protected, *(request.environment[name].encode() for name in request.secret_names))
    stdout = CapturedProcessOutput(root / "stdout.bin", values)
    try:
        return stdout, CapturedProcessOutput(root / "stderr.bin", values)
    except BaseException:
        stdout.close()
        raise


def output_position(
    stdout: CapturedProcessOutput, stderr: CapturedProcessOutput
) -> tuple[int, int, int, int, int, int]:
    """原始输入的新增进度不能因脱敏尾窗尚未发布而消失。"""
    return (
        stdout.raw_observed,
        stdout.observed,
        stdout.persisted,
        stderr.raw_observed,
        stderr.observed,
        stderr.persisted,
    )


def launch_failed_output_receipt(
    request: ProcessOwnerStart, stdout: CapturedProcessOutput, stderr: CapturedProcessOutput
) -> OwnerReceipt:
    """只签调用方已结束的输出事实；无运行PID，pipe为v2，PTY/ConPTY保持v1。"""
    return sign_owner_receipt(
        process_id=request.process_id,
        owner_identity=request.owner_identity,
        state="failed",
        sequence=1,
        owner_token=request.owner_token,
        finished_at=datetime.now(UTC),
        stop_reason="launch_failed",
        stdout=stdout.observation(),
        stderr=stderr.observation(),
        raw_stdout=stdout.raw_observation() if request.terminal == "pipe" else None,
        raw_stderr=stderr.raw_observation() if request.terminal == "pipe" else None,
    )


def output_limit_exceeded(
    request: ProcessOwnerStart, stdout: CapturedProcessOutput, stderr: CapturedProcessOutput
) -> bool:
    """pipe原始输入与保护后发布分别限额，EOF尾窗也不得越过原预算。"""
    return (
        request.terminal == "pipe"
        and stdout.raw_observed + stderr.raw_observed > request.output_bytes
    ) or stdout.observed + stderr.observed > request.output_bytes
