"""宿主Git基准的私有结果；原始观察不进入普通Process或模型输出合同。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from harnessix.domain.cancellation import TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import canonical_digest
from harnessix.processes.contracts import ProcessResult, ProcessStream
from harnessix.processes.owner_receipt import RawProcessOutputObservation
from harnessix.tools.contracts import ReadToolError


def git_reader_binding(process_binding: str, for_delivery: bool) -> str:
    """计算Git读取端口对外公布的绑定指纹。

    原普通端口身份不变；交付端口显式区分原始统计的证明合同：交付端口的指纹另外绑定观察合同
    `git-raw/v2`，与同一进程绑定的普通端口指纹不同。

    Args:
        process_binding: 底层进程端口（`HostProcessRuntime`或`WindowsGitReadProcess`）的绑定指纹。
        for_delivery: 是否是交付基准用的端口。

    Returns:
        普通端口原样返回`process_binding`；交付端口返回`{process_binding, observation}`的规范
        JSON SHA-256（64 位小写十六进制）。
    """
    return (
        canonical_digest({"process_binding": process_binding, "observation": "git-raw/v2"})
        if for_delivery
        else process_binding
    )


def validate_git_result(result: ProcessResult, *, repository_check: bool = False) -> None:
    """要求一次Git读取是可用作成功基准的正常结束，否则抛出对应的读取错误。

    EOF只证明流结束；取消、期限、限额或非零退出均不能成为成功基准。按以下顺序判断：
    1. 停止原因是`cancelled`：抛出`TurnCancelled`；
    2. 停止原因是`timeout`：报`timeout`；
    3. 不是自行退出、退出码非 0、运行时发过终止信号，或任一路输出没有读到结尾：
       `repository_check`为真时报`not_found`，否则报`io_failed`。

    Args:
        result: 一次Git读取的结果。
        repository_check: 这次读取是否是“确认工作区是Git仓库”的检查；为真时不在仓库里（Git
            非零退出）按`not_found`报告。

    Raises:
        TurnCancelled: 读取被取消。
        ReadToolError: `timeout`、`not_found`或`io_failed`，条件见上。
    """
    if result.stop_reason == "cancelled":
        raise TurnCancelled
    if result.stop_reason == "timeout":
        raise ReadToolError("timeout")
    if (
        result.stop_reason != "exited"
        or result.returncode != 0
        or result.termination != "none"
        or not result.stdout.eof
        or not result.stderr.eof
    ):
        raise ReadToolError("not_found" if repository_check else "io_failed")


@dataclass(frozen=True, slots=True)
class GitBaselineReadResult:
    """原安全Process结果与双流raw统计分离，不保存原始正文、路径或认证密钥。

    由`WindowsGitReadProcess.run_baseline`（原始观察取自Owner的v2回执）或POSIX上的
    `from_posix_capture`创建，交给Git交付基准使用。创建时即校验：结果必须是正常结束，两路原始
    观察都必须读到结尾，否则抛出读取错误。

    Attributes:
        result: 安全的Process结果（Windows上是脱敏后的输出），不在`repr`里显示。
        raw_stdout: stdout脱敏之前的原始字节数、SHA-256与是否读到结尾。
        raw_stderr: stderr脱敏之前的原始观察，含义同`raw_stdout`。
    """

    result: ProcessResult = field(repr=False)
    raw_stdout: RawProcessOutputObservation = field(repr=False)
    raw_stderr: RawProcessOutputObservation = field(repr=False)

    def __post_init__(self) -> None:
        """校验结果是正常结束（见`validate_git_result`），且两路原始观察都读到结尾。

        Raises:
            TurnCancelled: 结果的停止原因是`cancelled`。
            ReadToolError: `timeout`、`io_failed`（结果不是正常结束，或某路原始观察没有读到结尾）。
        """
        validate_git_result(self.result)
        if not self.raw_stdout.eof or not self.raw_stderr.eof:
            raise ReadToolError("io_failed")

    @classmethod
    def from_posix_capture(cls, result: ProcessResult) -> GitBaselineReadResult:
        """仅用于原POSIX capture；Windows脱敏ProcessStream不能据此推断raw。

        POSIX的`HostProcessRuntime`不脱敏，捕获的观察字节数与摘要就是原始观察。

        Args:
            result: POSIX宿主运行时的结果。

        Returns:
            原始观察取自两路`ProcessStream`的观察字节数、摘要与EOF的基准结果。

        Raises:
            TurnCancelled: 同`__post_init__`。
            ReadToolError: 同`__post_init__`。
        """

        def raw(stream: ProcessStream) -> RawProcessOutputObservation:
            """把一路捕获结果的观察计量换成原始观察。

            Args:
                stream: 一路捕获结果。

            Returns:
                字节数、摘要与EOF照抄`stream`的原始观察。
            """
            return RawProcessOutputObservation(
                observed_bytes=stream.observed_bytes,
                sha256=stream.observed_sha256,
                eof=stream.eof,
            )

        return cls(result, raw(result.stdout), raw(result.stderr))

    def full_stdout(self) -> bytes:
        """返回完整的stdout正文；只有完整且与raw等长同摘要的安全正文才可用于元数据决策。

        Returns:
            stdout的全部字节；与原始观察等长且SHA-256相同，说明脱敏没有改动它。

        Raises:
            TurnCancelled: 同`validate_git_result`。
            ReadToolError: `validate_git_result`的错误；`limit_exceeded`，stdout被截断。
            KernelError: `git_baseline_metadata_changed`，正文与原始观察的长度或摘要不同（例如被
                脱敏改写过）。
        """
        validate_git_result(self.result)
        stream = self.result.stdout
        if stream.truncated:
            raise ReadToolError("limit_exceeded")
        body = stream.data()
        if (
            len(body) != self.raw_stdout.observed_bytes
            or hashlib.sha256(body).hexdigest() != self.raw_stdout.sha256
        ):
            raise KernelError("git_baseline_metadata_changed", "Git基准元数据正文与原始观察不一致")
        return body
