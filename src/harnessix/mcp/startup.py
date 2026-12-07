"""MCP连接启动与失败结算：强Container先验资源，取消不遗留启动工作。"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING

from mcp import Client

from harnessix.sandbox.container import ContainerCommandBuilder

# 关闭Client与清理目标各自的时限；超时即视为无法确认服务端进程已经清理。
DEFAULT_MCP_CLOSE_TIMEOUT_SECONDS = 10.0

if TYPE_CHECKING:
    from harnessix.mcp.runtime import McpClientTarget, McpContainerStdioTarget


async def build_preflight_client(
    target: McpClientTarget,
    stack: AsyncExitStack,
    container_type: type[McpContainerStdioTarget],
) -> Client:
    """仅在固定Container资源有效且原只读工作结算后创建Client。

    Args:
        target: 要连接的目标。
        stack: 连接的退出栈，交给目标登记随Client释放的资源。
        container_type: `McpContainerStdioTarget`类本身；由调用方传入，避免本模块在运行时导入
            `mcp.runtime`形成循环导入。

    Returns:
        目标构造的、尚未进入上下文的MCP Client。

    Raises:
        asyncio.CancelledError: 资源核对期间被取消；核对线程结束之后才传播。
        Exception: Container资源限制核对失败时，`ContainerCommandBuilder.verify_resource_limits`
            抛出的异常原样传出。
    """

    if isinstance(target, container_type):
        await _verify_container_resources(target.builder)
    return target.build_client(stack)


async def _verify_container_resources(builder: ContainerCommandBuilder) -> None:
    """结算唯一只读Probe后传播父取消，防止延迟启动或重派资源检查。

    核对在工作线程里运行，线程一旦开始就无法中止；本函数在`asyncio.shield`里等它结束，期间收到
    的取消只记下，等核对任务结束后再抛出取消，保证取消返回时没有仍在运行的核对。

    Args:
        builder: 要核对资源限制的Container命令构造器。

    Raises:
        asyncio.CancelledError: 等待期间收到过取消；核对本身的异常此时被取出并丢弃。
        Exception: 没有被取消且核对失败时，核对抛出的异常原样传出。
    """

    task = asyncio.create_task(asyncio.to_thread(builder.verify_resource_limits))
    # 等待期间是否收到过取消；为真时在核对结束后改为抛出取消。
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    if cancelled:
        task.exception()
        raise asyncio.CancelledError
    task.result()


async def _close_client_and_target(stack: AsyncExitStack, target: McpClientTarget) -> bool:
    """关闭已进入的Client上下文（结束服务端进程）并清理目标，返回是否有任何一步失败或超时。

    启动失败后的收尾与连接的正常关闭共用。两步各自最多等`DEFAULT_MCP_CLOSE_TIMEOUT_SECONDS`秒；
    第一步失败不影响第二步执行。

    Args:
        stack: 连接使用的退出栈，可能还没进入Client上下文。
        target: 连接的目标。

    Returns:
        任何一步抛出异常或超时时返回True，表示无法确认服务端进程已经清理；否则返回False。
    """
    cleanup_error = False
    try:
        await asyncio.wait_for(stack.aclose(), timeout=DEFAULT_MCP_CLOSE_TIMEOUT_SECONDS)
    except Exception:
        cleanup_error = True
    try:
        await asyncio.wait_for(target.cleanup(), timeout=DEFAULT_MCP_CLOSE_TIMEOUT_SECONDS)
    except Exception:
        cleanup_error = True
    return cleanup_error
