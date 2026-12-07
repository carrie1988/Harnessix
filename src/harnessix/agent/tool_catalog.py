"""已注册工具契约目录：核对持久调用是否仍符合登记的契约，并为每个模型步骤选出向模型展示的工具。

目录在`AgentRuntime`构造时一次建成，之后只读。它回答三个问题：某个持久调用登记时的契约是否还在
（`validate_contract`）；哪些已注册工具可以向模型广告（`model_facing_definitions`）；宿主的工具视图
为本步选了哪些工具、选择约束是否合法（`model_tools_for_turn`、`select_model_tools`）。按需加载的工具
（ADR 0209）在视图选择之后去掉还没有加载的。

本模块不负责：执行工具、请求审批、判定调用准入（见`tool_execution`），也不写入Session。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from harnessix.agent.ports import ModelToolSelection, ModelToolView
from harnessix.agent.request_notes import tool_view_turn
from harnessix.agent.tool_call_groups import validate_exclusive_tool_groups
from harnessix.agent.tool_search import DeferredToolSet
from harnessix.agent.trusted_action_runtime import TrustedActionSessionRuntime, action_name_owned
from harnessix.context.contracts import MAX_TOOL_DOCUMENTS
from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, ToolDescriptor
from harnessix.thread.approvals import tool_fingerprint
from harnessix.thread.models import Thread, ToolCallContent, Turn


def validate_tool_contract(
    definitions: Mapping[str, ToolDescriptor], call: ToolCallContent
) -> None:
    """核对持久调用登记时的工具契约仍与当前注册一致。

    调用在发布时冻结了工具版本、效果类别、是否需要审批和契约指纹；任何一项与当前注册不同，
    说明宿主换了工具实现，旧调用不能再按新契约执行或审批。

    Args:
        definitions: 当前注册的工具契约，按工具名索引。
        call: 已持久化的工具调用。

    Raises:
        KernelError: `tool_contract_changed`，工具已不存在或契约已变化。
    """
    definition = definitions.get(call.tool)
    if (
        definition is None
        or definition.version != call.tool_version
        or definition.effect_class != call.effect_class
        or definition.requires_approval != call.requires_approval
        or tool_fingerprint(definition) != call.tool_fingerprint
    ):
        raise KernelError("tool_contract_changed", "工具契约已变化，旧调用不可继续")


def _coerce_view_selection(returned_selection: object) -> ModelToolSelection:
    """把宿主视图的返回值统一为`ModelToolSelection`：工具元组按默认选择约束包装，选择契约原样返回。

    Args:
        returned_selection: 宿主`ModelToolView.select`的返回值，未经任何校验；必须恰好是
            `tuple`或`ModelToolSelection`类型，子类也被拒绝。

    Returns:
        返回值是工具元组时，返回以它为`tools`、其余字段取默认值（`"auto"`、无强制工具、无互斥组、
        无说明）的选择；返回值已是选择契约时原样返回。

    Raises:
        KernelError: `model_tool_view_invalid`，返回值既不是`tuple`也不是`ModelToolSelection`。
    """
    if type(returned_selection) is tuple:
        return ModelToolSelection(returned_selection)
    if type(returned_selection) is ModelToolSelection:
        return returned_selection
    raise KernelError("model_tool_view_invalid", "模型工具视图必须返回选择契约")


def _require_known_choice_mode(selection: ModelToolSelection) -> None:
    """核对选择模式是`"auto"`或`"required"`。

    Args:
        selection: 宿主视图给出的选择；`choice`必须恰好是`str`类型。

    Raises:
        KernelError: `model_tool_view_invalid`，选择模式不是这两个字符串之一。
    """
    if type(selection.choice) is not str or selection.choice not in {"auto", "required"}:
        raise KernelError("model_tool_view_invalid", "模型工具选择模式无效")


def _require_registered_contracts(
    selected: tuple[ToolDescriptor, ...], available: tuple[ToolDescriptor, ...]
) -> dict[str, ToolDescriptor]:
    """核对视图选出的工具名称互不相同，且每个都是`available`里的原始契约（按契约指纹比较）。

    视图交出的是契约的深拷贝；按指纹比较，防止视图改写契约（例如改掉效果类别或审批要求）后把
    改写后的契约交给模型。

    Args:
        selected: 视图选出的工具契约，顺序由视图决定。
        available: 交给视图选择之前的原始契约，即`model_facing_definitions`的结果。

    Returns:
        选出的工具，按名称索引。

    Raises:
        KernelError: `model_tool_view_invalid`，名称重复、工具不在`available`里，或契约与原始契约
            不同。
    """
    selected_by_name = {definition.name: definition for definition in selected}
    available_by_name = {definition.name: definition for definition in available}
    if len(selected_by_name) != len(selected) or any(
        name not in available_by_name
        or tool_fingerprint(definition) != tool_fingerprint(available_by_name[name])
        for name, definition in selected_by_name.items()
    ):
        raise KernelError(
            "model_tool_view_invalid",
            "模型工具视图只能选择当前已注册的原始工具契约",
        )
    return selected_by_name


def _require_consistent_choice(
    selection: ModelToolSelection, selected_by_name: dict[str, ToolDescriptor]
) -> None:
    """核对选择模式与选出的工具一致。

    选择模式为`"required"`时至少要选出一个工具；指定了强制工具时，选择模式必须是`"required"`，
    且强制工具必须在选出的工具里。

    Args:
        selection: 宿主视图给出的选择，选择模式已通过`_require_known_choice_mode`。
        selected_by_name: 选出的工具，按名称索引（`_require_registered_contracts`的结果）。

    Raises:
        KernelError: `model_tool_view_invalid`，以上任一条不满足。
    """
    if (selection.choice == "required" and not selection.tools) or (
        selection.forced_tool is not None
        and (selection.choice != "required" or selection.forced_tool not in selected_by_name)
    ):
        raise KernelError("model_tool_view_invalid", "模型工具选择模式与可见目录不一致")


def _require_valid_notice(selection: ModelToolSelection) -> None:
    """核对视图说明为None，或是长度在1到1024字符之间的字符串。

    Args:
        selection: 宿主视图给出的选择；`notice`为 None 表示本步没有工具受限说明，否则长度
            按 Unicode 字符数计算。

    Raises:
        KernelError: `model_tool_view_invalid`，说明的类型或长度不合法。
    """
    if selection.notice is not None and (
        type(selection.notice) is not str or not 1 <= len(selection.notice) <= 1024
    ):
        raise KernelError("model_tool_view_invalid", "模型工具视图说明必须是1到1024字符")


def _hide_unloaded(selection: ModelToolSelection, hidden: frozenset[str]) -> ModelToolSelection:
    """从视图的选择里去掉还没有加载的按需工具；视图强制调用的工具保留。

    互斥组去掉被去掉的成员，剩下不足2个的组不再约束，成员相同的组只留第一个。选择模式是`"required"`
    而去掉之后一个工具都不剩时原样返回：此时视图要求的正是这些工具，宁可提前展示也不让本步无工具可调。

    Args:
        selection: 已核对合法的视图选择。
        hidden: 按需加载且还没有加载的工具名。

    Returns:
        去掉之后的选择；`hidden`为空时原样返回。
    """
    if not hidden:
        return selection
    kept = {
        definition.name
        for definition in selection.tools
        if definition.name not in hidden or definition.name == selection.forced_tool
    }
    if selection.choice == "required" and not kept:
        return selection
    return replace(
        selection,
        tools=tuple(definition for definition in selection.tools if definition.name in kept),
        exclusive_tool_groups=_groups_within(selection.exclusive_tool_groups, kept),
    )


def _groups_within(
    groups: tuple[tuple[str, ...], ...], kept: set[str]
) -> tuple[tuple[str, ...], ...]:
    """把互斥组限制在保留的工具里。

    Args:
        groups: 视图给出的互斥组。
        kept: 保留的工具名。

    Returns:
        每组只留保留的成员；剩下不足2个的组去掉，成员相同的组只留第一个。
    """
    pruned: list[tuple[str, ...]] = []
    for group in groups:
        members = tuple(name for name in group if name in kept)
        if len(members) >= 2 and all(set(members) != set(other) for other in pruned):
            pruned.append(members)
    return tuple(pruned)


class ToolCatalog:
    """本Runtime注册的全部工具契约，以及宿主工具视图对每个模型步骤的选择。

    生命周期：`AgentRuntime.__init__`登记完所有工具后创建，随Runtime存续。
    所有权：`definitions`是构造时深拷贝后的契约，目录不修改它；`view`由宿主注入，目录只调用它。
    并发：只读且无内部状态，可在任意Task中调用，不需要Thread锁。
    使用者：`ToolCallExecutor`与`AgentRuntime`在执行、审批和恢复前调用`validate_contract`；
    Turn 循环、压缩前缀请求与宿主说明调用`model_tools_for_turn`。

    Attributes:
        definitions: 本 Runtime 注册的全部工具契约（宿主工具、Trusted Action 工具与内置工具），
            键是工具名，名字唯一。
        view: 宿主注入的模型工具视图；None 表示不做按步选择，每步广告全部可广告工具。
        deferred: 按需加载的工具；None表示没有，每步广告的工具与此前相同。
    """

    def __init__(
        self,
        definitions: Mapping[str, ToolDescriptor],
        trusted_actions: TrustedActionSessionRuntime | None,
        view: ModelToolView | None,
        deferred: DeferredToolSet | None = None,
    ) -> None:
        """记下注册契约、Trusted Action协调器和宿主工具视图；不做校验，名称唯一由调用方保证。

        Args:
            definitions: 已深拷贝的注册契约，键是工具名；由`AgentRuntime.__init__`在
                `require_unique_tool_names`通过后建成。
            trusted_actions: Trusted Action 协调器，用于判断哪些写入类工具归它所有、可以向模型
                广告；None 表示没有配置 Trusted Action，此时只广告只读工具。
            view: 宿主的模型工具视图；None 表示每步广告全部可广告工具。
            deferred: 按需加载的工具（名称都在`definitions`里）；None表示没有。
        """
        self.definitions = definitions
        self.view = view
        self.deferred = deferred
        self._trusted_actions = trusted_actions

    def validate_contract(self, call: ToolCallContent) -> None:
        """核对持久调用的契约仍与本目录一致；不一致时抛出`tool_contract_changed`。

        Args:
            call: 已持久化的工具调用，执行、审批或恢复之前核对。

        Raises:
            KernelError: `tool_contract_changed`，见`validate_tool_contract`。
        """
        validate_tool_contract(self.definitions, call)

    def model_tools_for_turn(self, thread: Thread, turn: Turn) -> ModelToolSelection:
        """返回本步向模型展示的工具及选择约束。

        预付规划和实际请求共用执行端口过滤及当前阶段目录，不为摘要另选工具。视图看到全部可广告
        工具，选择之后再去掉还没有加载的按需工具（`_hide_unloaded`）。

        Args:
            thread: 当前Thread投影；已加载的按需工具从它的持久结果推出。
            turn: 正在准备模型步骤的当前 Turn。

        Returns:
            从`model_facing_definitions`中经宿主视图选出、去掉未加载按需工具的工具及选择约束；
            没有视图时是全部可广告工具（同样去掉未加载的）、选择模式`"auto"`。

        Raises:
            KernelError: `model_tool_view_invalid`，宿主视图返回了不合法的选择；
                `tool_catalog_too_large`，本步要发给模型的工具超过`MAX_TOOL_DOCUMENTS`个。
        """
        selection = self.select_model_tools(turn, self.model_facing_definitions())
        selection = _hide_unloaded(selection, self._unloaded(thread, turn))
        if len(selection.tools) > MAX_TOOL_DOCUMENTS:
            raise KernelError(
                "tool_catalog_too_large",
                f"本步要发给模型的工具超过{MAX_TOOL_DOCUMENTS}个，请把部分工具改为按需加载",
            )
        return selection

    def advertised_without_view(self, thread: Thread, turn: Turn) -> tuple[ToolDescriptor, ...]:
        """没有视图时本步会广告的工具：全部可广告工具，去掉还没有加载的按需工具。

        目录说明以它为基准判断视图是否收窄了工具，加载按需工具因此不会额外产生说明。

        Args:
            thread: 当前Thread投影。
            turn: 正在准备模型步骤的当前 Turn。

        Returns:
            按注册顺序排列的工具契约。
        """
        hidden = self._unloaded(thread, turn)
        return tuple(
            definition
            for definition in self.model_facing_definitions()
            if definition.name not in hidden
        )

    def _unloaded(self, thread: Thread, turn: Turn) -> frozenset[str]:
        """取按需加载且还没有加载的工具名。

        Args:
            thread: 当前Thread投影。
            turn: 正在准备模型步骤的当前 Turn。

        Returns:
            还没有加载的按需工具名；没有按需加载时为空集。
        """
        if self.deferred is None:
            return frozenset()
        return self.deferred.names - self.deferred.loaded(thread, turn)

    def model_facing_definitions(self) -> tuple[ToolDescriptor, ...]:
        """返回可向模型广告的全部已注册工具：只读工具，以及Trusted Action名下的工具。

        阶段视图只从中选择本步可执行的子集。效果类别不是只读、又不归 Trusted Action 所有的
        工具不向模型广告。

        Returns:
            按注册顺序排列的可广告工具契约；没有可广告工具时为空元组。
        """
        return tuple(
            definition
            for definition in self.definitions.values()
            if definition.effect_class == EffectClass.READ_ONLY
            or action_name_owned(self._trusted_actions, definition.name)
        )

    def select_model_tools(
        self,
        turn: Turn,
        available: tuple[ToolDescriptor, ...],
    ) -> ModelToolSelection:
        """让宿主视图从`available`中选出本步工具，并核对选择合法；不改变可执行的注册。

        没有视图时原样返回全部`available`。视图只能选择当前已注册的原始契约（按指纹核对），
        返回结果按`available`的顺序重排，使请求里的工具顺序不随视图实现变化。

        Args:
            turn: 当前Turn；交给视图的是去掉请求说明的副本（见`tool_view_turn`）。
            available: 可供选择的已注册工具。

        Returns:
            本步的工具、选择模式、强制工具、互斥组和说明。

        Raises:
            KernelError: `model_tool_view_invalid`，视图的返回类型、选择模式、工具契约、
                互斥组或说明不合法。
        """
        if self.view is None:
            return ModelToolSelection(available)
        returned_selection = self.view.select(
            tool_view_turn(self.view, turn),
            tuple(definition.model_copy(deep=True) for definition in available),
        )
        selection = _coerce_view_selection(returned_selection)
        _require_known_choice_mode(selection)
        selected_by_name = _require_registered_contracts(selection.tools, available)
        _require_consistent_choice(selection, selected_by_name)
        validate_exclusive_tool_groups(selection.exclusive_tool_groups, selected_by_name)
        _require_valid_notice(selection)
        ordered = tuple(
            definition for definition in available if definition.name in selected_by_name
        )
        return replace(selection, tools=ordered)
