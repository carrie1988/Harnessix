"""宿主注入的原私有CAS端口；不持有业务Store、批准或迁移权限。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass

from harnessix.workspace.blob_read_control import ControlledBlobRead
from harnessix.workspace.native_observation_io import UpstreamCheckpointError

# 每次调用给出一个上下文管理器；进入后得到一段纯计算（编码、解码）专用的检查点。
type WorkspacePureProgressFactory = Callable[[], AbstractContextManager[Callable[[], None]]]


def open_pure_progress(
    pure_progress: WorkspacePureProgressFactory | None, checkpoint: Callable[[], None]
) -> AbstractContextManager[Callable[[], None]]:
    """打开一段纯计算的检查点上下文：给出了`pure_progress`时调用这个工厂，
    否则直接沿用`checkpoint`。

    Args:
        pure_progress: 纯计算段的检查点工厂；`None`表示沿用`checkpoint`。
        checkpoint: 整个操作的检查点。

    Returns:
        上下文管理器，进入后得到本段使用的检查点函数。
    """
    return pure_progress() if pure_progress is not None else nullcontext(checkpoint)


def observed_workspace_pure_progress(
    factory: WorkspacePureProgressFactory, observer: Callable[[], None]
) -> WorkspacePureProgressFactory:
    """包装纯计算进度工厂：每个局部检查点先运行Store自身的观察回调，再运行工厂给出的检查点。

    不替换Store构造时登记的共享回调，只是在每次检查时额外消费一次它。

    Args:
        factory: 原纯计算进度工厂。
        observer: Store自身的观察回调（例如Store的`_check`），每次检查点先调用它。

    Returns:
        新的工厂；每次调用进入原工厂，并交出组合后的检查点。
    """

    @contextmanager
    def progress() -> Iterator[Callable[[], None]]:
        """进入原工厂的上下文，交出“先观察、再本地检查”的检查点。

        Yields:
            组合后的检查点函数。
        """
        with factory() as local:

            def check() -> None:
                """先运行Store的观察回调，再运行工厂给出的本地检查点；两者的异常都原样传出。"""
                observer()
                local()

            yield check

    return progress


def protected_workspace_pure_progress(
    factory: WorkspacePureProgressFactory,
    *,
    mark_error: Callable[[BaseException], UpstreamCheckpointError] = UpstreamCheckpointError,
) -> WorkspacePureProgressFactory:
    """包装纯计算进度工厂：只给“工厂或检查点”这一层控制抛出的异常加来源标记；主体（`with`块）
    的首个失败不被工厂出口的异常或抑制行为覆盖。

    异常的去向：
    1. 检查点抛出的异常经`mark_error`包装后抛出，块内的“坏数据”分类不会把它改判为数据损坏；
    2. 主体抛出的异常记为首失败：工厂出口再抛出别的异常时，仍抛出主体的首失败；
       工厂出口抑制了它时，离开上下文后照样重新抛出；
    3. 主体没有失败而工厂进入或退出时抛出异常，经`mark_error`包装后抛出。

    Args:
        factory: 原纯计算进度工厂。
        mark_error: 标记函数，把控制异常包成`UpstreamCheckpointError`；缺省直接构造它。

    Returns:
        新的工厂。
    """

    @contextmanager
    def progress() -> Iterator[Callable[[], None]]:
        """进入原工厂的上下文，交出带标记的检查点，并按上文规则处理异常。

        Yields:
            带标记的检查点函数。

        Raises:
            UpstreamCheckpointError: 工厂或检查点抛出的控制异常（已标记）。
            BaseException: 主体抛出的首个异常。
        """
        # 主体（`with`块）抛出的首个异常；`None`表示主体没有失败。
        body_error: BaseException | None = None
        try:
            with factory() as local:

                def check() -> None:
                    """运行工厂给出的检查点，异常经`mark_error`包装后抛出。

                    Raises:
                        UpstreamCheckpointError: 检查点抛出的异常（已标记）。
                    """
                    try:
                        local()
                    except BaseException as error:
                        raise mark_error(error) from None

                try:
                    yield check
                except BaseException as error:
                    body_error = error
                    raise
        except BaseException as error:
            # 主体失败时总是抛出主体的首失败，不论工厂出口抛出了什么。
            if body_error is not None:
                raise body_error from None
            raise mark_error(error) from None
        # 工厂出口抑制了主体的异常时，照样重新抛出它。
        if body_error is not None:
            raise body_error

    return progress


@dataclass(frozen=True, slots=True)
class WorkspaceSnapshotPorts:
    """宿主注入的父目录历史CAS端口：耐久写入与回读；不持有业务Store、批准或迁移权限。

    由产品配置的Action运行时用Workspace Transaction Store的`put_blob`、`blob`与`controlled_blob`
    装配，交给Trusted Action Router捕获与复核第2代快照。操作检查点不在这里，由每次调用单独提供。

    Attributes:
        write_blob: 按（摘要，正文）把一块历史耐久写入CAS；返回前已刷盘。
        read_blob: 按摘要从CAS读回一块正文。
        controlled_read_blob: 带控制来源标记的读取（见`blob_read_control`）；`None`表示不提供。
    """

    write_blob: Callable[[str, bytes], None]
    read_blob: Callable[[str], bytes]
    controlled_read_blob: ControlledBlobRead | None = None
