"""Turn步骤协作者的集合：执行一个Turn的模型步骤与工具步骤各环节的对象（`StepCollaborators`）。

Turn循环（`TurnDriver`）、执行外壳（`BoundedTurnRun`）、启动恢复（`TurnRecovery`）、Fork与取消各自
用到其中的几个。`assemble_runtime`用`build_step_collaborators`为每种协作者创建一个实例，使用方从
同一个`StepCollaborators`里取自己需要的那几个。

本模块不负责：各协作者的实现（见各自的模块），也不保存任何随Turn变化的状态。
"""

from __future__ import annotations

from dataclasses import dataclass

from harnessix.agent.compaction_runner import CompactionCoordinator
from harnessix.agent.host_notices import HostNoticePublisher
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.model_request import ModelRequestBuilder
from harnessix.agent.model_sampling import ModelSampler, ModelStepCloser
from harnessix.agent.tool_execution import ToolCallExecutor
from harnessix.agent.turn_finish import TurnFinisher


@dataclass(frozen=True, slots=True, kw_only=True)
class StepCollaborators:
    """一个`AgentRuntime`实例里执行Turn各步骤的协作者；每种一个实例，随Runtime存续，字段不再替换。"""

    # 宿主说明：把到期的请求说明、工具步骤说明与会话基线说明写入Session。
    notices: HostNoticePublisher
    # 压缩协调者：准备每一步的模型历史，需要时运行并结算一次历史压缩。
    compaction: CompactionCoordinator
    # 请求组装：为一个模型步骤准备Context并组装正式模型请求。
    request_builder: ModelRequestBuilder
    # 模型采样：发出请求、消费Provider流，提交正文、尝试事实与调用组。
    sampler: ModelSampler
    # 模型步骤的关闭：没有工具调用的一步之后，决定Turn进入`finalizing`还是重入下一步。
    step_closer: ModelStepCloser
    # 工具执行：执行一个模型步骤留下的待执行工具调用，并把每个结果落账。
    tool_executor: ToolCallExecutor
    # Turn终结：补齐未结算的事实，再以一次状态迁移提交终态。
    finisher: TurnFinisher


def build_step_collaborators(services: KernelServices) -> StepCollaborators:
    """用同一份共用依赖为每种Turn步骤协作者创建一个实例。

    各协作者的构造只记下`services`，不读写Session，也不启动任何Task。

    Args:
        services: Runtime的共用依赖。

    Returns:
        每种协作者各一个实例。
    """
    return StepCollaborators(
        notices=HostNoticePublisher(services),
        compaction=CompactionCoordinator(services),
        request_builder=ModelRequestBuilder(services),
        sampler=ModelSampler(services),
        step_closer=ModelStepCloser(services),
        tool_executor=ToolCallExecutor(services),
        finisher=TurnFinisher(services),
    )
