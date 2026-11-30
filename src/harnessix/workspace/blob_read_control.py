"""CAS 控制来源端口：标记实际观察回调，不以 Blob 错误码猜测来源。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from harnessix.workspace.native_observation_io import UpstreamCheckpointError

# 把读取控制回调抛出的异常包成带来源标记的异常，使它穿过“坏数据”分类而不被改判。
type BlobErrorMarker = Callable[[BaseException], UpstreamCheckpointError]
# 带控制来源标记的Blob读取：给出摘要与标记函数，返回正文。
type ControlledBlobRead = Callable[[str, BlobErrorMarker], bytes]


@dataclass(frozen=True, slots=True)
class WorkspaceBlobReader:
    """成对装配的Workspace Blob读取：原读取与带控制来源标记的读取；不持有写入、认证或迁移权限。

    由产品配置的Action运行时用Workspace Transaction Store的`blob`与`controlled_blob`装配，
    交给需要区分“内容损坏”与“读取被取消或超时”的读取方（经`workspace_blob_read_boundary`）。
    当作普通函数调用时等同原读取，不改变原调用方式。

    Attributes:
        original: 原读取：按摘要读取Blob，控制异常不做标记。
        controlled: 带标记的读取：控制回调抛出的异常经传入的标记函数包装后抛出。
    """

    original: Callable[[str], bytes]
    controlled: ControlledBlobRead

    def __call__(self, digest: str) -> bytes:
        """按原读取方式读取Blob。

        Args:
            digest: Blob的SHA-256。

        Returns:
            Blob正文。
        """
        return self.original(digest)


def read_workspace_blob(
    reader: Callable[[str], bytes], digest: str, mark_error: BlobErrorMarker
) -> bytes:
    """读取一个Blob：只有明确装配的`WorkspaceBlobReader`才使用带标记的读取，
    普通函数保留原调用方式。

    Args:
        reader: 读取函数，可能是`WorkspaceBlobReader`或普通函数。
        digest: Blob的SHA-256。
        mark_error: 标记函数，把控制异常包成带来源标记的`UpstreamCheckpointError`。

    Returns:
        Blob正文。

    Raises:
        UpstreamCheckpointError: `reader`是`WorkspaceBlobReader`且控制回调抛出异常。
        KernelError: Blob读取的数据错误（如损坏）。
    """
    if type(reader) is WorkspaceBlobReader:
        return reader.controlled(digest, mark_error)
    return reader(digest)


@contextmanager
def workspace_blob_read_boundary(
    reader: Callable[[str], bytes],
) -> Iterator[Callable[[str], bytes]]:
    """建立一个控制来源边界：块内的读取把控制异常标记为本边界所有，块外只解开本边界的标记。

    流程：
    1. `reader`不是`WorkspaceBlobReader`时原样交出，不做任何处理；
    2. 否则交出一个读取函数，它用`controlled`读取，并把控制异常包成本边界登记过的
       `UpstreamCheckpointError`；
    3. 块内抛出的`UpstreamCheckpointError`若是本边界登记的，解开后抛出原始控制异常；
       不是本边界登记的（外来的嵌套标记）原样传出。
    这样控制异常可以穿过块内“坏数据”分类（例如把`KernelError`改判为历史损坏）而保留来源。

    Args:
        reader: 读取函数，可能是`WorkspaceBlobReader`或普通函数。

    Yields:
        块内使用的读取函数。

    Raises:
        BaseException: 本边界标记过的控制异常，解开后原样抛出。
        UpstreamCheckpointError: 不属于本边界的标记异常。
    """
    if type(reader) is not WorkspaceBlobReader:
        yield reader
        return
    owned_errors: list[UpstreamCheckpointError] = []

    def mark(error: BaseException) -> UpstreamCheckpointError:
        """把控制异常包成本边界的标记异常并登记。

        Args:
            error: 控制回调抛出的异常。

        Returns:
            新建并已登记的`UpstreamCheckpointError`。
        """
        marked = UpstreamCheckpointError(error)
        owned_errors.append(marked)
        return marked

    try:
        yield lambda digest: read_workspace_blob(reader, digest, mark)
    except UpstreamCheckpointError as error:
        if not any(error is marked for marked in owned_errors):
            raise
        raise error.error from None
