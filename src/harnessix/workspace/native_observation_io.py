"""POSIX 原生观察的目录枚举与父操作检查组合。"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from typing import Literal

from harnessix.domain.errors import KernelError
from harnessix.tools.contracts import READ_TIMEOUT_SECONDS
from harnessix.tools.workspace import ReadOperation


class UpstreamCheckpointError(BaseException):
    """携带上游控制异常（取消、超时等）穿过原生IO的错误转换边界，使它不被改判为观察失败或数据损坏。

    由`NativeReadOperation.checkpoint`、`blob_read_control`与`snapshot_ports`的标记函数创建；
    在转换边界之外解开，重新抛出原始异常。继承`BaseException`，因此不会被`except Exception`吞掉。

    Attributes:
        error: 被携带的原始异常。
    """

    def __init__(self, error: BaseException) -> None:
        """保存原始异常。

        Args:
            error: 上游检查点或控制回调抛出的异常。
        """
        self.error = error


class NativeReadOperation(ReadOperation):
    """带上游检查点的读取操作：沿用局部读取时限，并在每个检查点先消费同一父操作的检查点。"""

    def __init__(
        self,
        checkpoint: Callable[[], None],
        *,
        timeout_seconds: int | float = READ_TIMEOUT_SECONDS,
    ) -> None:
        """从现在起计时，并登记上游检查点。

        Args:
            checkpoint: 上游（父操作）的检查点。
            timeout_seconds: 本次局部读取的时限，单位秒，必须是有限正数。

        Raises:
            ValueError: 时限不是有限正数。
        """
        super().__init__(timeout_seconds=timeout_seconds)
        self._upstream_checkpoint = checkpoint

    def checkpoint(self) -> None:
        """先运行上游检查点，再检查本次读取自己的取消与时限。

        父取消或超时原样传出（包在`UpstreamCheckpointError`里）；局部取消和超时仍由原读取操作判定。

        Raises:
            UpstreamCheckpointError: 上游检查点抛出异常，`error`属性是原始异常。
            TurnCancelled: 本次读取被取消。
            ReadToolError: `timeout`，本次读取到达时限。
        """
        try:
            self._upstream_checkpoint()
        except BaseException as error:
            raise UpstreamCheckpointError(error) from None
        super().checkpoint()


def observe_directory(
    descriptor: int,
    *,
    max_entries: int,
    checkpoint: Callable[[], None] | None = None,
) -> tuple[
    bytes,
    int,
    tuple[tuple[str, Literal["file", "directory", "symlink", "special"]], ...],
]:
    """枚举目录成员并编码：按名称排序，绑定每个成员的类型与对象身份；不跟随成员里的链接。

    每个成员之前调用一次检查点；成员数达到上限后还有成员时拒绝。正文是（名称，类型位，
    （设备号，inode））列表排序后的紧凑JSON，成员被替换成另一个对象时正文随之变化。

    Args:
        descriptor: 已以no-follow方式打开的目录描述符；本函数不关闭它。
        max_entries: 可接受的最多成员数。
        checkpoint: 每个成员之前调用的检查点；`None`表示不检查。

    Returns:
        （正文字节，成员数，按名称排序的（名称，类型）元组）；类型是`file`、`directory`、`symlink`
        或`special`。

    Raises:
        KernelError: `workspace_snapshot_limit`，成员数超过`max_entries`。
        OSError: 枚举或`stat`失败。
    """
    # 完整成员记录（名称，类型位，（设备号，inode）），用于编码正文。
    entries: list[tuple[str, int, tuple[int, int]]] = []
    # 对外的（名称，类型），供只读扩展列目录。
    exposed: list[tuple[str, Literal["file", "directory", "symlink", "special"]]] = []
    with os.scandir(descriptor) as iterator:
        for entry in iterator:
            if checkpoint is not None:
                checkpoint()
            if len(entries) >= max_entries:
                raise KernelError("workspace_snapshot_limit", "Workspace目录观察超过条目上限")
            child = entry.stat(follow_symlinks=False)
            entries.append((entry.name, stat.S_IFMT(child.st_mode), (child.st_dev, child.st_ino)))
            if stat.S_ISLNK(child.st_mode):
                kind: Literal["file", "directory", "symlink", "special"] = "symlink"
            elif stat.S_ISREG(child.st_mode):
                kind = "file"
            elif stat.S_ISDIR(child.st_mode):
                kind = "directory"
            else:
                kind = "special"
            exposed.append((entry.name, kind))
    # 按名称排序，使同一目录内容总得到同一正文。
    entries.sort()
    exposed.sort()
    body = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode()
    return body, len(entries), tuple(exposed)
