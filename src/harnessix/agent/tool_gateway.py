"""内核唯一的工具端口`ToolGateway`：按来源把工具分成直接层与受管层（ADR 0207）。

模型提出的每个工具调用都先进入内核的`ToolCallExecutor`；工具目录、契约核对、调用先落账、审批
关口与结果校验对两层相同，只有最后的执行按层分开：

- 直接层：宿主可信的只读工具（产品里是`tools.runtime.CodingToolRuntime`的文件、搜索、Git与存档
  读取）。内核在调用的执行范围内直接执行，不建计划、不写Action审计；登记为只读、不要求审批且
  声明支持并行的调用可以并行执行。只读调用没有需要对账的效果，中断后重新执行即可。
- 受管层：Trusted Action网关（补丁、命令执行、Skill、MCP）。每个调用先由Router规划并持久化计划，
  按策略审批或放行后执行并写审计链；结果未知时只能对账，不能重放。内核把这些调用当作串行屏障。

内核内置工具（`update_plan`、`ask_user`、`tool_search`）只改变会话自身的状态，由内核直接处理，不经网关。

两层的工具都可以声明为按需加载（`DeferredTools`，ADR 0209）：登记、执行都不变，只是模型用
`tool_search`加载之前不进请求。
"""

from __future__ import annotations

from dataclasses import dataclass

from harnessix.agent.ports import DirectToolSource, TrustedActionGateway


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
