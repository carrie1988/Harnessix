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
        # 流式脱敏器：在跨分片边界上也能识别Secret，末尾最多暂留“最长模式长度减 1”个字节
        # （脱敏尾窗），`finish`时放出。
        self._redactor = StreamingSecretRedactor(secrets)
        # 输出文件描述符；`close`后为 -1。
        self._fd = os.open(path, flags, 0o600)
        # 原始字节（脱敏之前）的SHA-256与累计字节数；只计量，不落盘。
        self._raw_digest = hashlib.sha256()
        self._raw_observed = 0
        # 脱敏器已放出的全部字节的SHA-256。
        self._digest = hashlib.sha256()
        # 已写入文件的脱敏前缀的SHA-256。
        self._persisted_digest = hashlib.sha256()
        # 脱敏器已放出的字节数与已写入文件的字节数；后者不大于前者。
        self._observed = 0
        self._persisted = 0
        # `finish`已调用：脱敏器已关闭，之后的`feed`被拒绝、`finish`返回 0。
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
        # 先计原始统计（字节数与摘要），再把脱敏器放出的部分计量并按额度写盘。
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
            本次放出的字节数；已经`finish`过时为 0。

        Raises:
            OSError: 写文件失败。
        """
        if self._closed:
            return 0
        emitted = self._publish(self._redactor.finish(), allowance)
        self.eof = eof
        self._closed = True
        return emitted

    def _publish(self, data: bytes, allowance: int) -> int:
        """计量一段脱敏后的输出，并把其中不超过`allowance`的前缀完整写入文件。

        顺序：先计入观察字节数与摘要（全部`data`），再写入不超过额度的前缀，最后计入落盘字节数
        与落盘摘要。写入处理短写；某次写入返回 0 字节时抛出`OSError`，此时观察计量已更新、
        落盘计量未更新。

        Args:
            data: 脱敏器本次放出的字节，可以为空。
            allowance: 两路合计还能落盘的字节数；不大于 0 时本段只计量不写入。

        Returns:
            `data`的长度，即本次计入观察的脱敏字节数。

        Raises:
            OSError: 写文件失败或短写返回 0 字节。
        """
        self._observed += len(data)
        self._digest.update(data)
        # 本段中允许落盘的前缀；超出额度的部分只计量，`truncated`据此为真。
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
        """把输出文件刷到磁盘；发布引用这段前缀的回执之前调用。

        Raises:
            OSError: `fsync`失败，或描述符已被`close`。
        """
        os.fsync(self._fd)

    def close(self) -> None:
        """关闭输出文件描述符；可重复调用。"""
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def observation(self) -> ProcessOutputObservation:
        """返回脱敏后输出的当前计量，随回执上报并写入Lease。

        Returns:
            观察字节数与摘要、落盘字节数与摘要、是否截断（落盘少于观察）与是否读到结尾；
            脱敏尾窗里暂留的字节在`finish`之前不计入。
        """
        return ProcessOutputObservation(
            observed_bytes=self._observed,
            persisted_bytes=self._persisted,
            sha256=self._digest.hexdigest(),
            persisted_sha256=self._persisted_digest.hexdigest(),
            truncated=self._persisted < self._observed,
            eof=self.eof,
        )

    def raw_observation(self) -> RawProcessOutputObservation:
        """返回原始输出的当前计量（字节数、摘要、是否结束），只进入v2回执。

        Returns:
            脱敏之前的累计字节数、全部原始字节的SHA-256与`eof`。脱敏可能把短值替换成更长的
            标记，所以它与`observation`的字节数可以大小相反，不能互相推导。
        """
        return RawProcessOutputObservation(
            observed_bytes=self._raw_observed,
            sha256=self._raw_digest.hexdigest(),
            eof=self.eof,
        )


def capture_process_streams(
    root: Path, request: ProcessOwnerStart, protected: tuple[bytes, ...]
) -> tuple[CapturedProcessOutput, CapturedProcessOutput]:
    """为一次运行创建stdout与stderr两个捕获对象；POSIX与Windows Owner共用。

    要脱敏的原值是Start帧附带的输出保护原值，加上`secret_names`列出的每个环境变量的值（UTF-8）。
    第二流创建失败时回收第一流FD，再原样抛出。

    Args:
        root: 已核对过的Run目录；在其中独占创建`stdout.bin`与`stderr.bin`。
        request: 已校验的Start帧。
        protected: Start帧附带的输出保护原值（来自`decode_owner_start`），可以为空。

    Returns:
        `(stdout捕获, stderr捕获)`。

    Raises:
        OSError: 输出文件已存在或无法创建。
        KernelError: `secret_redaction_unsafe`，某个值不能安全脱敏。
    """
    # 要脱敏的全部原值：保护原值在前，注入的Secret值在后。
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
    """返回两路输出的进度六元组，Owner据此判断自上一份回执以来是否有新输出。

    原始输入的新增进度不能因脱敏尾窗尚未发布而消失：原始字节数也在元组里，所以脱敏器暂留
    输出时进度仍会推进，Owner照常发布进度回执。

    Args:
        stdout: stdout捕获对象。
        stderr: stderr捕获对象。

    Returns:
        `(stdout原始字节数, stdout观察字节数, stdout落盘字节数, stderr原始字节数,
        stderr观察字节数, stderr落盘字节数)`。
    """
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
    """签出目标进程没能启动时的`failed`回执。

    只签调用方已结束的输出事实；无运行PID，pipe为v2，PTY/ConPTY保持v1。回执序号固定为 1，
    停止原因为`launch_failed`，结束时间是当前UTC时间。

    Args:
        request: 已校验的Start帧，提供Process ID、Owner标识、签名密钥与终端模式。
        stdout: 已`finish`的stdout捕获对象。
        stderr: 已`finish`的stderr捕获对象。

    Returns:
        已签名、尚未写盘的`failed`回执。

    Raises:
        KernelError: `process_owner_token_invalid`，签名密钥格式无效。
        pydantic.ValidationError: 事实不满足回执形状约束。
    """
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
    """判断两路输出是否已超过Start帧的输出预算，Owner据此以`output_limit`停止进程。

    pipe原始输入与保护后发布分别限额，EOF尾窗也不得越过原预算：
    - pipe模式下，两路原始字节数之和超过`request.output_bytes`即超限（脱敏把Secret换成更短
      标记时，只看脱敏后的字节会让原始输出绕过预算）；
    - 任何模式下，两路脱敏后观察字节数之和超过`request.output_bytes`即超限。
    Owner在每次读到输出和每次`finish`放出尾窗之后都调用它。

    Args:
        request: 已校验的Start帧，提供`terminal`与`output_bytes`（两路合计的字节预算）。
        stdout: stdout捕获对象。
        stderr: stderr捕获对象。

    Returns:
        超过预算时为真，否则为假。
    """
    return (
        request.terminal == "pipe"
        and stdout.raw_observed + stderr.raw_observed > request.output_bytes
    ) or stdout.observed + stderr.observed > request.output_bytes
