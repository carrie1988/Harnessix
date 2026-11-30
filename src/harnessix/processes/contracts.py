"""宿主进程一次性运行的数据合同：请求、资源上限、捕获的输出流和运行结果。

`runtime.HostProcessRuntime`（POSIX）按这些合同运行登记过的程序并返回ProcessResult；Windows上的Git只
读路径用受监督进程得到同一形状的结果。受监督进程自己的合同（Spec、Lease、Owner回执）在
`supervision_contracts.py`等模块，不在这里。
"""

from __future__ import annotations

import base64
import hashlib
from typing import Literal, Self

from pydantic import ConfigDict, Field, field_validator, model_validator

from harnessix.domain.models import ContractModel

# 单路输出流随结果返回的前缀上限（1 MiB）；超出部分只计入字节数与摘要。
MAX_CAPTURE_BYTES = 1024 * 1024


# 本模块合同的基类：禁止未知字段、不可变、严格类型、拒绝NaN与无穷大。
class ProcessContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


# 一次运行请求：`program`是宿主登记的程序名而不是路径，由运行时映射到绑定好的可执行文件。
# 校验保证参数不含NUL，并且全部参数的UTF-8字节数（每个另计1字节）不超过65536。
class ProcessRequest(ProcessContract):
    program: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
    arguments: tuple[str, ...] = Field(default=(), max_length=128, repr=False)
    timeout_seconds: float = Field(default=30.0, gt=0, le=3600)

    @field_validator("arguments")
    @classmethod
    def bounded_arguments(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """校验参数不含NUL，并且UTF-8总字节数（每个参数另计1字节）不超过65536。"""
        if any("\0" in arg for arg in value) or sum(len(a.encode()) + 1 for a in value) > 65536:
            raise ValueError("进程参数包含NUL或超过UTF-8字节上限")
        return value


# 运行时对每次运行施加的上限，由装配方在创建运行时时给定，对其后的全部请求生效。
class ProcessLimits(ProcessContract):
    # 请求可以声明的最长超时；超过即拒绝运行。
    max_timeout_seconds: float = Field(default=300.0, gt=0, le=3600)
    # 两路输出各自随结果返回的前缀字节数。
    stdout_bytes: int = Field(default=24576, ge=0, le=MAX_CAPTURE_BYTES)
    stderr_bytes: int = Field(default=24576, ge=0, le=MAX_CAPTURE_BYTES)
    # 两路输出观察到的总字节数达到该值时停止进程，停止原因为output_limit。
    stop_output_bytes: int = Field(default=8 * MAX_CAPTURE_BYTES, ge=1, le=64 * MAX_CAPTURE_BYTES)
    # 向进程组发出SIGTERM后，等这么久再检查并补发SIGKILL。
    terminate_grace_seconds: float = Field(default=0.2, ge=0, le=5)
    # 进程退出后等待输出管道自行关闭的时间，超时则强制关闭管道。
    pipe_drain_seconds: float = Field(default=0.5, gt=0, le=5)


# 一路输出流的捕获结果：保留的前缀（Base64）和对全部已观察字节的计量。校验保证Base64是规范编码、
# `captured_bytes`等于前缀长度、`truncated`当且仅当观察字节多于保留字节；没有截断时`observed_sha256`
# 必须是前缀本身的SHA-256。
class ProcessStream(ProcessContract):
    data_base64: str = Field(max_length=4 * ((MAX_CAPTURE_BYTES + 2) // 3), repr=False)
    captured_bytes: int = Field(ge=0, le=MAX_CAPTURE_BYTES)
    # 进程实际写出并被读到的总字节数与其SHA-256；可以大于保留的前缀。
    observed_bytes: int = Field(ge=0)
    observed_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    truncated: bool
    # 管道正常读到结尾时为真；被强制关闭或读取出错时为假。
    eof: bool

    def data(self) -> bytes:
        """返回保留的输出前缀原始字节。"""
        return base64.b64decode(self.data_base64, validate=True)

    def text(self) -> str:
        """把保留的前缀按UTF-8严格解码；不是合法UTF-8时抛出`UnicodeDecodeError`。"""
        return self.data().decode("utf-8", errors="strict")

    @model_validator(mode="after")
    def consistent_capture(self) -> Self:
        """校验前缀、字节数、截断标志与摘要互相一致。"""
        data = self.data()
        if (
            base64.b64encode(data).decode("ascii") != self.data_base64
            or len(data) != self.captured_bytes
            or self.observed_bytes < self.captured_bytes
            or self.truncated != (self.observed_bytes > self.captured_bytes)
            or (
                self.observed_bytes == self.captured_bytes
                and hashlib.sha256(data).hexdigest() != self.observed_sha256
            )
        ):
            raise ValueError("进程流前缀/字节数/摘要不一致")
        return self


# 运行结束的原因：exited是进程自行退出；timeout、cancelled、closed、output_limit、io_error分别是超
# 时、调用方取消、运行时关闭、输出总量达到上限、读取输出出错，这几种都由运行时终止进程；
# cleanup_failed表示无法确认进程组已被清理。
StopReason = Literal[
    "exited", "timeout", "cancelled", "closed", "output_limit", "io_error", "cleanup_failed"
]


# 一次运行的结果，由运行时在进程组结束、管道关闭后生成。校验保证`stop_reason`为cleanup_failed当且仅
# 当`termination`为failed。
class ProcessResult(ProcessContract):
    version: Literal["host-process-result/v1"] = "host-process-result/v1"
    pid: int = Field(ge=2)
    returncode: int = Field(ge=-128, le=255)
    stop_reason: StopReason
    # 运行时结束进程组的方式：none表示无需发信号，term、kill是所用的最强信号，
    # failed表示信号未能送达。
    termination: Literal["none", "term", "kill", "failed"]
    stdout: ProcessStream
    stderr: ProcessStream
    elapsed_seconds: float = Field(ge=0)

    @model_validator(mode="after")
    def consistent_termination(self) -> Self:
        """校验`stop_reason`为cleanup_failed当且仅当`termination`为failed。"""
        if (self.stop_reason == "cleanup_failed") != (self.termination == "failed"):
            raise ValueError("组终止失败必须显式归因")
        return self
