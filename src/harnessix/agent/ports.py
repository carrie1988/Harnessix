"""定义Agent内核向宿主要求的工具相关端口，以及宿主工具视图交给内核的选择结果。

端口分五类，全部由宿主（产品组合或测试）实现并注入`AgentRuntime`：

- 工具执行入口：`ToolRuntime`（旧入口，不带执行范围）与`ScopedToolRuntime`（带执行范围，可返回
  Artifact载荷），二者互斥；都不注入时内核使用`NoTools`。
- 模型工具视图：`ModelToolView`为每个模型步骤选出向模型广告的工具（`ModelToolSelection`），
  可选能力`InPlaceTurnToolView`（只读传入的Turn）与`ModelToolCallAdmission`（拒绝已提出的调用）。
- 工具步骤说明来源：`ToolStepNoticeSource`在一步的工具结果落账后给出要告诉模型的已观察事实。
- Trusted Action网关：`TrustedActionGateway`是高风险Action的统一入口，批准与执行权在其背后的Router。
- 宿主审批应答器：`ApprovalResponder`对Trusted Action审批请求当场给出系统决定，或交给人工。

视图、准入与说明都只是给模型的提示或可纠正的拒绝，不授予任何执行权限；执行权限只来自已注册的
工具契约、审批与Trusted Action Router。端口合同汇总见`docs/modules/agent.md`第 10 节。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from harnessix.artifacts.contracts import ArtifactToolResult
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import AgentFailure
from harnessix.domain.models import ApprovalDecision, ToolDescriptor
from harnessix.thread.execution_scope import ToolExecutionScope
from harnessix.thread.models import (
    Thread,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
)

# 宿主以系统身份当场决定的审批（ADR 0113：本机沙箱内的命令）；返回None表示交给人工。
ApprovalResponder = Callable[[TrustedActionApprovalRequestContent], ApprovalDecision | None]


class ToolRuntime(Protocol):
    """旧工具执行入口：登记宿主工具，并在没有执行范围的情况下执行只读调用。

    实现者：测试替身与`NoTools`；产品实现`tools.runtime.CodingToolRuntime`同时满足本协议与
    `ScopedToolRuntime`。使用者：`AgentRuntime.__init__`在构造时读取一次工具目录；
    `ToolCallExecutor`只把已注册、效果为`READ_ONLY`、不属于Trusted Action且不是内置工具的调用
    交给`execute`。注入了`ScopedToolRuntime`时内核不使用本入口执行。
    """

    def definitions(self) -> tuple[ToolDescriptor, ...]:
        """返回宿主登记的全部工具契约。

        `AgentRuntime.__init__`只调用一次，与Trusted Action工具、内置工具合并为注册目录；工具名
        在合并后的目录中必须唯一，否则构造失败。此后注册目录不随本方法的返回值变化。

        Returns:
            工具契约元组；没有工具时为空元组。
        """
        ...

    async def execute(self, call: ToolCallContent, cancel: CancelToken) -> ToolResultContent:
        """执行一个已持久化、契约已核对的只读调用，返回它的结果。

        内核经`cancel.run`等待本协程：Turn被取消时本协程所在的Task被取消，内核等它结束后再抛出
        `TurnCancelled`。返回的结果由内核按契约重新解析，并核对`call_id`与输出上限后才落账。

        Args:
            call: 要执行的调用的深拷贝；实现修改它不影响已持久化的调用。
            cancel: 本Turn的取消令牌；实现在长操作之间调用`cancel.checkpoint()`响应取消。

        Returns:
            这次调用的结果，`call_id`必须等于`call.call_id`。返回`ArtifactToolResult`时内核以
            `artifact_scope_required`拒绝，因为只有带执行范围的入口才能交出Artifact载荷。

        Raises:
            KernelError: 实现自身的失败；内核不把它转成工具结果，而由`AgentRuntime`的Turn循环
                以该错误码结束Turn。其他异常同样结束Turn，错误码记为`runtime_error`。
            TurnCancelled: 实现在检查点观察到取消。
        """
        ...


class ScopedToolRuntime(Protocol):
    """带执行范围的工具执行入口：执行只读调用，并可返回需要发布为Artifact的完整结果。

    实现者：产品的`tools.runtime.CodingToolRuntime`。使用者与`ToolRuntime`相同；与旧入口互斥，
    注入本入口时内核只经它执行。执行范围（`ToolExecutionScope`）由内核在执行前按持久化的调用
    建立，绑定Thread、Turn、调用身份、Workspace与请求指纹，但本身不授予文件系统能力。
    """

    def definitions(self) -> tuple[ToolDescriptor, ...]:
        """返回宿主登记的全部工具契约；调用时机与唯一性要求同`ToolRuntime.definitions`。

        Returns:
            工具契约元组；没有工具时为空元组。
        """
        ...

    async def execute_scoped(
        self, call: ToolCallContent, scope: ToolExecutionScope, cancel: CancelToken
    ) -> ToolResultContent | ArtifactToolResult:
        """在内核建立的执行范围内执行一个已持久化、契约已核对的只读调用。

        取消、结果校验与异常的处理同`ToolRuntime.execute`。

        Args:
            call: 要执行的调用的深拷贝。
            scope: 内核按持久调用建立的执行范围（`ToolExecutionScope.for_pending_call`）；
                产品实现先核对它与`call`一致，再核对它的Workspace与自己绑定的Workspace相同。
            cancel: 本Turn的取消令牌。

        Returns:
            普通结果；或`ArtifactToolResult`，其中的完整正文由内核经Artifact发布器发布，
            `publisher`必须是本Runtime的发布器，否则内核以`artifact_store_mismatch`拒绝。

        Raises:
            KernelError: 实现自身的失败，内核以该错误码结束Turn。
            TurnCancelled: 实现在检查点观察到取消。
        """
        ...


@dataclass(frozen=True, slots=True)
class ModelToolSelection:
    """一个模型步骤向模型广告的工具，以及模型必须遵守的调用约束。

    宿主工具视图（`ModelToolView.select`）创建本对象；没有视图时`ToolCatalog`以全部可广告工具
    创建。`ToolCatalog.select_model_tools`核对后把`tools`按注册顺序重排，`ModelRequestBuilder`
    把各字段写入`ModelRequest`，`ModelSampler`据此核对模型提出的调用。选择只决定模型看到什么、
    必须怎样调用；不改变已注册的可执行工具，也不授予执行权限。
    """

    # 本步广告的工具契约；必须逐字等于已注册的原始契约（按契约指纹核对），名称不得重复。
    # 空元组表示本步不提供任何工具。
    tools: tuple[ToolDescriptor, ...]
    # 选择模式：`"auto"`由模型决定是否调用工具；`"required"`要求本步至少提出一个调用，
    # 此时`tools`不能为空。模型违反`"required"`时本步以`invalid_provider_output`失败。
    choice: Literal["auto", "required"] = "auto"
    # 强制调用的工具名；None表示不强制。非None时`choice`必须是`"required"`且该工具在`tools`
    # 中；模型调用了其他工具时本步以`invalid_provider_output`失败。
    forced_tool: str | None = None
    # 同一次回复中不得同时调用的工具组；每组至少 2 个不同的已广告工具名，组之间成员集合
    # 不得相同。空元组表示没有互斥约束。只在宿主内部核对，不进入发给Provider的请求。
    exclusive_tool_groups: tuple[tuple[str, ...], ...] = ()
    # 视图对本步工具受限原因及解锁条件的说明；只是模型提示，不授予执行权限。
    # 非None时长度为 1 到 1024 个 Unicode 字符，原样写入`ModelRequest.tool_notice`。
    notice: str | None = None


class ModelToolView(Protocol):
    """宿主工具视图：按当前Turn的持久事实为下一个模型步骤选出要广告的已注册工具。

    实现者：产品的`product_runtime.coding_tool_view.CodingWorkflowToolView`与
    `product_runtime.wrap_up.WrapUpToolView`。使用者：`ToolCatalog.select_model_tools`；Turn循环组装
    模型请求、主动压缩组装沿用主请求前缀的摘要请求、`host_notices`生成请求说明时，各自经
    `ToolCatalog.model_tools_for_turn`调用一次。视图只能缩小模型可见的工具，不能新增或改写
    工具契约；返回值不合法时内核以`model_tool_view_invalid`失败。
    """

    def select(
        self,
        turn: Turn,
        definitions: tuple[ToolDescriptor, ...],
    ) -> ModelToolSelection | tuple[ToolDescriptor, ...]:
        """从`definitions`中选出本步广告的工具及调用约束。

        Args:
            turn: 当前Turn去掉请求说明后的投影；默认是深拷贝，实现了`InPlaceTurnToolView`且
                `reads_turn_in_place`为True的视图拿到浅副本。
            definitions: 可向模型广告的已注册工具契约的深拷贝（只读工具与Trusted Action工具），
                按注册顺序排列。

        Returns:
            `ModelToolSelection`（类型必须恰好是它，子类被拒绝）；或工具契约元组，内核按选择
            模式`"auto"`、无强制工具、无互斥组、无说明包装。选出的工具必须是`definitions`中
            未改动的契约。
        """
        ...


class InPlaceTurnToolView(ModelToolView, Protocol):
    """select只读取传入的Turn、不修改也不保留其中任何对象的视图（ADR 0168）。

    reads_turn_in_place为True时，Runtime把Session中的Turn（去掉请求说明的浅副本）直接交给select，
    不先深拷贝，与admit_call一样；为False或没有该属性的视图仍拿到独立的深拷贝。
    内核以`getattr(view, "reads_turn_in_place", False) is True`判断，不要求视图显式继承本协议。
    """

    @property
    def reads_turn_in_place(self) -> bool:
        """视图是否承诺只读传入的Turn；只有值严格为True时内核才跳过深拷贝。"""
        ...


@runtime_checkable
class ModelToolCallAdmission(Protocol):
    """视图对已提出调用的准入判定：只能拒绝为可纠正的失败结果，不授予任何执行权限。

    判定只依赖持久Turn事实，恢复重放得到相同结论；拒绝的调用不请求审批、不执行。

    实现者：产品的`product_runtime.wrap_up.WrapUpToolView`。使用者：`ToolCallExecutor`，只对需要过
    审批关口（Trusted Action调用或`requires_approval`为True的只读调用）且还没有审批Item的调用
    询问一次。本协议带`runtime_checkable`，内核以`isinstance`判断视图是否提供该能力。
    """

    def admit_call(self, turn: Turn, call: ToolCallContent) -> AgentFailure | None:
        """判定一个已持久化的调用是否准入。

        Args:
            turn: 调用所在Turn的持久投影。
            call: 第一次到达审批关口的调用，契约已核对。

        Returns:
            None表示准入，调用沿原审批路径继续；`AgentFailure`表示拒绝，内核以它为错误把调用
            记为`failed`结果。返回其他类型时内核以`model_tool_view_invalid`失败。
        """
        ...


class ToolStepNoticeSource(Protocol):
    """一步的工具结果全部落账后，宿主要告诉模型的已观察事实；没有则为None。

    结论只依赖Thread持久事实（不读模型历史视图，压缩后不变），恢复重放得到相同结论；
    只是模型提示，不授予执行权限，也不改写已落账的工具结果。

    实现者：产品的`product_runtime.command_ledger.CommandLedgerNotices`。使用者：
    `step_notices.step_notice_text`，每个模型步骤至多询问一次；本步已发布说明、Turn已达到说明
    条数上限或Turn不在可发布状态时不询问。说明的落账规则见`docs/modules/agent.md`第 13.5 节。
    """

    def step_notice(self, thread: Thread, turn: Turn) -> str | None:
        """给出本步要告诉模型的已观察事实。

        Args:
            thread: 当前Thread的持久投影。
            turn: 当前Turn，刚落账完一步的全部工具结果。

        Returns:
            说明正文（内核加上`[Harnessix host notice] `前缀并截断到上限后落账）；没有可说的
            事实时返回None或空字符串。

        Raises:
            Exception: 实现抛出的任何异常都由内核原样上抛，Turn按Runtime错误结束。
        """
        ...


class NoTools:
    """不登记任何工具的`ToolRuntime`：宿主既没有注入`tools`也没有注入`scoped_tools`时的默认入口。

    `AgentRuntime.__init__`在两个入口都缺省时创建；冒烟运行器的纯文本场景也直接使用它。实例无
    状态，可在任意Task中使用。
    """

    def definitions(self) -> tuple[ToolDescriptor, ...]:
        """返回空的工具目录。

        Returns:
            空元组。
        """
        return ()

    async def execute(self, call: ToolCallContent, cancel: CancelToken) -> ToolResultContent:
        """返回没有错误详情的`failed`结果，不执行任何操作。

        `NoTools`不登记工具，未注册的调用在分派前就被内核拒绝，所以内核的正常路径不会调用本方法；
        实现它只为满足`ToolRuntime`协议。

        Args:
            call: 要执行的调用；只使用它的`call_id`。
            cancel: 本Turn的取消令牌；返回前检查一次取消。

        Returns:
            `outcome`为`failed`、`call_id`等于`call.call_id`的结果。

        Raises:
            TurnCancelled: `cancel`已被置位。
        """
        cancel.checkpoint()
        return ToolResultContent(call_id=call.call_id, outcome="failed")


class TrustedActionGateway(Protocol):
    """Agent统一高风险Action端口；批准与执行权由实现背后的Router持有。

    实现者：`trusted_actions.agent_gateway.RouterBackedAgentActionGateway`（单一来源）、
    `trusted_actions.composite_gateway.CompositeAgentActionGateway`（按工具名分派到多个来源），以及
    MCP、Skill来源的网关。使用者：只有`trusted_action_session`模块（经
    `TrustedActionSessionRuntime`包装）调用本端口，其他内核模块不直接接触网关。

    两本账：Router是批准与执行的权威，先提交；Session随后以CAS追加同一投影。同一调用的Plan身份由
    Thread、Turn与调用身份确定性导出，重复进入得到同一份计划，不会产生第二个效果。详细时序与
    失败矩阵见`docs/modules/agent.md`第 24 节。
    """

    def definitions(self) -> tuple[ToolDescriptor, ...]:
        """返回本网关负责的工具契约；内核在构造时读取一次，并入注册目录。

        Returns:
            工具契约元组；工具名在注册目录中必须唯一。
        """
        ...

    async def prepare(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        cancel: CancelToken,
    ) -> TrustedActionApprovalRequestContent | ToolResultContent:
        """为一个已持久化的调用规划Action，并推进到第一个需要等待的点。

        Args:
            thread: 调用方读取的最新Thread投影。
            turn: 调用所在的当前Turn。
            call: 已持久化、归本网关所有的工具调用。
            cancel: 本Turn的取消令牌。

        Returns:
            策略要求审批时返回审批请求内容（不执行），内核随后提交审批请求Item并进入
            `waiting_approval`；策略放行时返回执行后的终态结果；策略拒绝或规划阶段出现可由模型
            改正的拒绝时返回失败结果。

        Raises:
            KernelError: 规划失败；错误码属于`trusted_action_session`登记的可公开准备失败时，内核
                把它转成这次调用的`failed`结果，其余错误码使Turn失败。
            TurnCancelled: 规划期间Turn被取消。
        """
        ...

    def decide(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent,
        decision: ApprovalDecision,
    ) -> TrustedActionApprovalRequestContent:
        """先把审批决定提交给Router，再返回带该决定的审批内容，供Session以同一时间戳保存。

        Args:
            thread: 调用方在Thread锁内读取的Thread投影。
            turn: 审批所在的Turn。
            call: 审批对应的待执行调用，契约已核对。
            approval: Session中仍未决定的审批请求内容。
            decision: 用户或宿主应答器给出的决定。

        Returns:
            附上决定（含Router记录的决定时间）的审批内容。

        Raises:
            KernelError: 审批与Router中的计划不一致，或Router拒绝该决定。
        """
        ...

    def sync_decision(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent,
    ) -> TrustedActionApprovalRequestContent | None:
        """补齐“Router已有决定、Session尚未记录”的窗口：返回带Router原决定的审批内容。

        Args:
            thread: 调用方在Thread锁内读取的Thread投影。
            turn: 审批所在的Turn。
            call: 审批对应的待执行调用。
            approval: Session中仍未决定的审批请求内容。

        Returns:
            Router已有该计划的决定时，返回附上原决定与原决定时间的审批内容；Router还没有决定时
            返回None。

        Raises:
            KernelError: 审批与Router中的计划不一致。
        """
        ...

    async def execute(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent,
        cancel: CancelToken,
    ) -> ToolResultContent:
        """按Session中已持久化的决定推进调用，返回终态结果。

        批准且Route就绪时执行；决定是拒绝时返回被拒的结果；Route停在执行中或未知时只对账，
        不重新执行。

        Args:
            thread: 调用方重新读取的Thread投影。
            turn: 调用所在的Turn。
            call: 待执行的调用。
            approval: 从Session重新读取、已带决定的审批内容；内核不传入调用栈中游离的对象。
            cancel: 本Turn的取消令牌。

        Returns:
            这次调用的终态结果。

        Raises:
            KernelError: 审批缺少决定（`approval_missing`）、与Router计划不一致或执行失败。
            TurnCancelled: 执行期间Turn被取消；取消已Claim的Action时，网关先保留`unknown`
                事实再重抛取消（`docs/modules/agent.md`第 24.4 节）。
        """
        ...

    async def recover(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent | None,
        cancel: CancelToken,
    ) -> ToolResultContent | None:
        """在Turn收尾或重开时为一个未结算的调用给出定论；只观察与对账，不启动执行。

        Args:
            thread: 当前Thread投影。
            turn: 调用所在的Turn。
            call: 需要补结果的调用。
            approval: 调用的审批内容；None表示调用还没有审批Item。
            cancel: 取消令牌；内核传入新建的令牌，使Turn的取消不中断核对。

        Returns:
            尚未开始的计划（待审批、已批准未Claim）关闭并记为未执行的结果；执行中或未知的Route经
            对账得出的结果；已有终态时补出的投影。调用从未规划时返回None，由调用方按本轮错误收尾。

        Raises:
            KernelError: 核对失败；内核的`trusted_action_session.recover_action`把任何异常转成
                `unknown`结果，不向上传出。
        """
        ...

    def close(self) -> None:
        """关闭网关视图；关闭后的调用被拒绝。Router与各Store由产品组合的Owner另行关闭。"""
        ...
