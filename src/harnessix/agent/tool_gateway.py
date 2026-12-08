"""内核唯一的工具端口`ToolGateway`：按来源把工具分成直接层与受管层（ADR 0207）。

模型提出的每个工具调用都先进入内核的`ToolCallExecutor`；工具目录、契约核对、调用先落账、审批
关口与结果校验对两层相同，只有最后的执行按层分开：

- 直接层：宿主可信的只读工具（产品里是`tools.runtime.CodingToolRuntime`的文件、搜索、Git与存档
  读取，以及`skills.agent_tools`的两项Skill读取，ADR 0210）。内核在调用的执行范围内直接执行，
  不建计划、不写Action审计；登记为只读、不要求审批且声明支持并行的调用可以并行执行。只读调用
  没有需要对账的效果，中断后重新执行即可。多个来源用`CompositeDirectToolSource`合成一个。
- 受管层：Trusted Action网关（补丁、命令执行、MCP）。每个调用先由Router规划并持久化计划，
  按策略审批或放行后执行并写审计链；结果未知时只能对账，不能重放。内核把这些调用当作串行屏障。

内核内置工具（`update_plan`、`ask_user`、`tool_search`）只改变会话自身的状态，由内核直接处理，不经网关。

两层的工具都可以声明为按需加载（`DeferredTools`，ADR 0209）：登记、执行都不变，只是模型用
`tool_search`加载之前不进请求。
"""

from __future__ import annotations

from dataclasses import dataclass

from harnessix.agent.ports import DirectToolSource, TrustedActionGateway
from harnessix.artifacts.contracts import ArtifactToolResult
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ToolDescriptor
from harnessix.thread.execution_scope import ToolExecutionScope
from harnessix.thread.models import ToolCallContent, ToolResultContent


@dataclass(frozen=True, slots=True, kw_only=True)
class DeferredTools:
    """按需加载的工具：模型用内置`tool_search`加载之前不进请求（ADR 0209）。

    Attributes:
        names: 按需加载的工具名，不能为空；只能是网关两层登记的工具，不能是内置工具。
        max_loaded_bytes: 已加载工具的定义合计的上限，单位与请求里工具文档相同（紧凑JSON的UTF-8
            字节数），至少为1。超出时最早加载的先卸下，最近加载的一个总是保留。
    """

    names: frozenset[str]
    max_loaded_bytes: int


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolGateway:
    """宿主交给`AgentRuntime`的唯一工具入口；每个工具只属于一层。

    层的归属在`AgentRuntime`构造时按两层各自的工具目录确定，此后不变；两层的工具名不得重复，
    否则构造以`duplicate_tool`失败。直接层登记的非只读工具不向模型广告，调用时以
    `tool_not_enabled`失败：有副作用的操作只能经受管层进入。

    直接层的执行不经过受管层的计划库与审计库；受管层缺省时，直接层的读取照常工作。

    Attributes:
        direct: 直接层的工具来源；None表示没有宿主只读工具。配置了Artifact发布器时必须提供，
            因为只有直接层能返回Artifact载荷。
        governed: 受管层的Trusted Action网关；None表示不接入Trusted Action，此时持久的
            Trusted Action审批在答复时以`trusted_action_not_enabled`拒绝。
        deferred: 两层里按需加载的工具；None表示所有可广告的工具每步都发给模型，也不登记
            `tool_search`。
    """

    direct: DirectToolSource | None = None
    governed: TrustedActionGateway | None = None
    deferred: DeferredTools | None = None


class CompositeDirectToolSource:
    """把多个直接层来源合成一个`DirectToolSource`：工具目录按来源顺序拼接，调用按工具名分派。

    宿主有多个直接层来源时用它填`ToolGateway.direct`（产品里是编码工具与Skill工具，ADR 0210）。
    构造时读取一次各来源的目录并固定下来，与`AgentRuntime`只读取一次目录的约定一致。

    本类只分派调用，不转发来源实现的其他能力：例如编码工具同时提供Artifact访问
    （`ArtifactAccessScope`），合成之后需要宿主把它显式交给`AgentRuntime(artifact_access=...)`。
    """

    def __init__(self, *sources: DirectToolSource) -> None:
        """读取各来源的工具目录，建立工具名到来源的分派表。

        Args:
            sources: 直接层来源，至少一个；目录按这个顺序拼接。

        Raises:
            KernelError: `invalid_runtime_configuration`没有来源；`duplicate_tool`两个来源登记了
                同名工具。
        """
        if not sources:
            raise KernelError("invalid_runtime_configuration", "直接层至少需要一个工具来源")
        definitions: list[ToolDescriptor] = []
        owners: dict[str, DirectToolSource] = {}
        for source in sources:
            for definition in source.definitions():
                if definition.name in owners:
                    raise KernelError("duplicate_tool", "Tool 名称重复")
                owners[definition.name] = source
                definitions.append(definition)
        self._definitions = tuple(definitions)
        self._owners = owners

    def definitions(self) -> tuple[ToolDescriptor, ...]:
        """返回构造时拼接好的全部工具契约（深拷贝）。

        Returns:
            按来源顺序拼接的工具契约元组。
        """
        return tuple(definition.model_copy(deep=True) for definition in self._definitions)

    async def execute_scoped(
        self, call: ToolCallContent, scope: ToolExecutionScope, cancel: CancelToken
    ) -> ToolResultContent | ArtifactToolResult:
        """把调用交给登记了该工具的来源执行，原样返回它的结果。

        Args:
            call: 内核交来的调用深拷贝。
            scope: 内核按持久调用建立的执行范围。
            cancel: 本Turn的取消令牌。

        Returns:
            来源给出的结果。

        Raises:
            KernelError: `tool_contract_changed`没有来源登记该工具（内核只交来已登记的工具，正常不会
                发生）；来源自身抛出的错误原样传出。
            TurnCancelled: 来源在检查点观察到取消。
        """
        source = self._owners.get(call.tool)
        if source is None:
            raise KernelError("tool_contract_changed", "直接层没有登记这个工具")
        return await source.execute_scoped(call, scope, cancel)
