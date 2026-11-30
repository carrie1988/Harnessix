"""默认产品持有稳定认证Binding；线程加载取消后仍结算材料并清零。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.product_config.session_key.codec import OwnedSessionKey
from harnessix.product_config.session_key.loader import load_session_key
from harnessix.session.publication_seal import PublicationScope
from harnessix.session.store_publication import SessionPublicationBinding

# 等待密钥加载的时间上限（秒）。
KEY_LOAD_TIMEOUT_SECONDS = 5.0


async def _load_owned(root: Path) -> OwnedSessionKey:
    """在线程里加载密钥；本协程被取消时，等加载线程结束并清零它返回的密钥后再传播取消。

    加载任务放在`asyncio.shield`里：取消只打断等待，不打断任务；随后循环等待任务结束（等待中
    再次被取消也继续等），任务成功时关闭它返回的密钥，最后重新抛出`CancelledError`。

    Args:
        root: 产品状态目录。

    Returns:
        加载到的密钥，归调用方所有，用完必须`close()`。

    Raises:
        asyncio.CancelledError: 等待期间被取消（密钥已清零）。
        KernelError: `load_session_key`抛出的错误。
    """
    task = asyncio.create_task(asyncio.to_thread(load_session_key, root))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # 受托线程不可强杀；必须结算唯一任务，不能弃置其返回密钥或重新启动加载。
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled() and task.exception() is None:
            task.result().close()
        raise


@asynccontextmanager
async def open_product_session_binding(
    root: Path, protection: PublicationScope
) -> AsyncIterator[SessionPublicationBinding]:
    """加载状态目录的Session密钥，并在上下文内提供用它签发与验证的Binding。

    Binding与密钥都归本上下文所有：退出时先关闭Binding，再清零加载到的密钥；调用方不得在
    上下文之外继续使用Binding。加载线程无法中途终止，所以超时或取消后仍会等它结束并清零
    它返回的密钥，然后才抛出。

    Args:
        root: 产品状态目录。
        protection: 签发新事件时使用的公开保护作用域。

    Yields:
        用状态目录的Session密钥构造的Binding，只在上下文内有效。

    Raises:
        KernelError: `publication_key_timeout`，加载超过`KEY_LOAD_TIMEOUT_SECONDS`；
            以及`load_session_key`抛出的`publication_key_unavailable`、`publication_key_busy`。
    """
    try:
        async with asyncio.timeout(KEY_LOAD_TIMEOUT_SECONDS):
            material = await _load_owned(root)
    except TimeoutError:
        raise KernelError("publication_key_timeout", "Session密钥加载超时") from None
    binding: SessionPublicationBinding | None = None
    try:
        binding = SessionPublicationBinding(
            material.store_id, material.key_id, material.key, protection
        )
        yield binding
    finally:
        if binding is not None:
            binding.close()
        material.close()
