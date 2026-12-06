"""公共边界上的保护检查：入站输入、出站结果与协议帧在进入或离开内核之前经过公开输出保护。

`PublicBoundary`承担`AgentRuntime.validate_public_input`、`validate_public_output`与
`validate_public_frame`三个公共入口。内核里接受外部输入的协作者（Thread操作、Turn接纳、Steering、
提问与审批的答复）在写入任何持久事实之前也经它做同样的入站检查。

安全边界：防的是受保护内容（例如Secret）经用户输入写入Session，或经命令结果、查询结果、协议帧
发给客户端。检查交给宿主注入的公开输出保护（`KernelServices.public_output_protection`）；宿主没有
配置时三个方法都不检查。每次检查使用新建的取消令牌，不借用任何活跃Turn的令牌。

本模块不负责：事件提交时的出站检查（`KernelServices.protect_payloads`）、保护规则本身
（`domain.publication`与宿主的保护实现）。
"""

from __future__ import annotations

from pydantic import JsonValue

from harnessix.agent.input_publication import protect_input
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.runtime_state import RuntimeState
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.publication import (
    protect_json,
    protect_jsonl,
)


class PublicBoundary:
    """对进出内核公共边界的数据做公开输出保护检查。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类没有状态。
    并发：三个方法互不影响，可以并发调用；都不取Thread锁，也不写入Session。
    """

    def __init__(self, services: KernelServices, state: RuntimeState) -> None:
        """记下共用依赖与调度状态。

        Args:
            services: Runtime的共用依赖；本类只用其中的公开输出保护。
            state: Runtime的调度状态；本类只用它核对Runtime已经打开。
        """
        self._services = services
        self._state = state

    async def validate_input(self, value: JsonValue) -> None:
        """协议和直接调用共用入站保护；独立父取消，不借用其他活跃Turn的Token。

        每次使用新建的取消令牌，入站检查不会因为某个活跃Turn被取消而中止。未配置公开输出保护
        时不检查。调用方必须在写入任何持久事实之前调用，被拒绝的输入不留下痕迹。

        Args:
            value: 见`AgentRuntime.validate_public_input`的同名参数。

        Raises:
            KernelError: 见`AgentRuntime.validate_public_input`。
        """
        self._state.ensure_open()
        await protect_input(self._services.public_output_protection, value, CancelToken())

    async def validate_output(self, value: JsonValue) -> None:
        """新Receipt或Fork投影的完整检查，不据此授权未登记版本的历史正文。

        App Server在把命令结果、查询结果发给客户端之前调用。每次使用新建的取消令牌；未配置
        公开输出保护时不检查。

        Args:
            value: 见`AgentRuntime.validate_public_output`的同名参数。

        Raises:
            KernelError: 见`AgentRuntime.validate_public_output`。
        """
        self._state.ensure_open()
        await protect_json(self._services.public_output_protection, value, CancelToken())

    async def validate_frame(self, body: bytes) -> None:
        """检查编码后的完整协议JSONL原字节；不根据预览或部分字段授权响应。

        App Server在写出每个协议帧之前调用。每次使用新建的取消令牌；未配置公开输出保护时
        不检查。

        Args:
            body: 见`AgentRuntime.validate_public_frame`的同名参数。

        Raises:
            KernelError: 见`AgentRuntime.validate_public_frame`。
        """
        self._state.ensure_open()
        await protect_jsonl(self._services.public_output_protection, body, CancelToken())
