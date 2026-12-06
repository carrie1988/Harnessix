"""在后台启动Controller：界面先画出来再连接，退出前停下还没做完的启动。

Textual处理完挂载才画第一帧。在挂载处理里原地等待`ProductController.start`，Agent Server启动慢时
（它要先逐个启动已信任的MCP Server）终端会一直空白，看起来像卡死；放到后台Worker里，界面立即
显示“正在连接”和已等待的时间，期间可以按Ctrl+Q退出。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from textual.app import App
from textual.worker import Worker, WorkerCancelled, WorkerFailed

from harnessix.product_ui.controller import (
    CloseReport,
    ProductController,
    ProductControllerState,
    StartRequest,
)
from harnessix.product_ui.errors import ProductUIError


class ControllerStartup:
    """一次Controller启动：`begin`在后台开始，`cancel`在退出前停下它。

    由`ProductApp`创建并持有；只在Textual的事件循环里调用。
    """

    def __init__(
        self,
        app: App[CloseReport],
        controller: ProductController,
        request: StartRequest,
        render: Callable[[ProductControllerState], Awaitable[None]],
    ) -> None:
        """记下启动所需的对象；不启动。

        Args:
            app: 运行Worker的应用。
            controller: 尚未启动的Controller。
            request: 启动请求：工作区与要恢复的会话。
            render: 启动结束后渲染Controller状态的协程函数。
        """
        self._app = app
        self._controller = controller
        self._request = request
        self._render = render
        # 启动Controller的后台Worker；`begin`之前为None。
        self._worker: Worker[None] | None = None

    def begin(self) -> None:
        """在后台Worker里启动Controller；Worker里未预期的异常会让应用以错误退出。"""
        self._worker = self._app.run_worker(
            self._run(), name="start-product", group="product-lifecycle"
        )

    async def _run(self) -> None:
        """启动Controller并渲染结果；启动失败时照常渲染Controller当时的状态，由状态栏显示原因。"""
        try:
            state = await self._controller.start(self._request)
        except ProductUIError:
            state = self._controller.state
        await self._render(state)

    async def cancel(self) -> None:
        """启动还在进行时取消它并等它收尾；已经结束或还没有开始时什么也不做。

        关闭Controller之前必须先调用：握手途中被取消时SDK客户端自己关闭Transport（回收Agent
        Server子进程），这里等到它做完。
        """
        worker = self._worker
        if worker is None or worker.is_finished:
            return
        worker.cancel()
        try:
            await worker.wait()
        except (WorkerCancelled, WorkerFailed):
            pass
