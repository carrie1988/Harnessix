"""产品Action Runtime复用全状态Owner；独立宿主在打开Store前取得同一根外锁。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.product_config.state_owner.owner import ProductStateOwner, product_state_owner


@contextmanager
def product_action_runtime_lock(
    state_root: Path, *, root_owner: ProductStateOwner | None = None
) -> Iterator[None]:
    """已有产品Owner时只借用；独立调用保留原竞争错误，不建立第二套锁。

    上下文期间保证本进程持有产品状态目录的Owner锁，且没有未决的状态恢复。

    Args:
        state_root: 产品状态目录。
        root_owner: 调用方已持有的Owner；提供时只核对它确实是这个目录的Owner，退出时不释放。

    Yields:
        `None`；上下文期间持有（或借用）Owner锁。

    Raises:
        KernelError: `action_runtime_busy`，另一个进程持有该目录的锁；
            `action_runtime_owner_unavailable`，独立取锁因其他原因失败；
            `product_state_restore_pending`，状态目录有未决的恢复；
            `product_state_owner_invalid`，借用的Owner已失效或不属于该目录。
    """
    if root_owner is not None:
        root_owner.require_ready(state_root)
        yield
        return
    with _standalone_owner(state_root):
        yield


@contextmanager
def _standalone_owner(state_root: Path) -> Iterator[None]:
    """独立取得产品状态目录的Owner锁，并要求没有未决的状态恢复。

    Args:
        state_root: 产品状态目录。

    Yields:
        `None`；上下文期间持有Owner锁，退出时释放。

    Raises:
        KernelError: `action_runtime_busy`，取锁时报`product_state_busy`；
            `action_runtime_owner_unavailable`，取锁因其他`KernelError`失败；以及
            `require_ready`抛出的错误（例如`product_state_restore_pending`）。
    """
    # 仅转换取得锁时的错误；不得把Action业务抛出的同名错误误认为启动失败。
    with ExitStack() as resources:
        try:
            owner = resources.enter_context(product_state_owner(state_root))
        except KernelError as error:
            code = (
                "action_runtime_busy"
                if error.code == "product_state_busy"
                else "action_runtime_owner_unavailable"
            )
            raise KernelError(code, "产品Action宿主锁不可用") from None
        owner.require_ready(owner.state_root)
        yield
