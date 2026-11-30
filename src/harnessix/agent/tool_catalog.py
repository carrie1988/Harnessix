"""已注册工具契约目录：核对持久调用是否仍符合登记的契约，并为每个模型步骤选出向模型展示的工具。

目录在`AgentRuntime`构造时一次建成，之后只读。它回答三个问题：某个持久调用登记时的契约是否还在
（`validate_contract`）；哪些已注册工具可以向模型广告（`model_facing_definitions`）；宿主的工具视图
为本步选了哪些工具、选择约束是否合法（`model_tools_for_turn`、`select_model_tools`）。

本模块不负责：执行工具、请求审批、判定调用准入（见`tool_execution`），也不写入Session。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from harnessix.agent.ports import ModelToolSelection, ModelToolView
from harnessix.agent.request_notes import tool_view_turn
from harnessix.agent.tool_call_groups import validate_exclusive_tool_groups
from harnessix.agent.trusted_action_runtime import TrustedActionSessionRuntime, action_name_owned
from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, ToolDescriptor
from harnessix.thread.approvals import tool_fingerprint
from harnessix.thread.models import ToolCallContent, Turn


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


class ToolCatalog:
    """本Runtime注册的全部工具契约，以及宿主工具视图对每个模型步骤的选择。

    生命周期：`AgentRuntime.__init__`登记完所有工具后创建，随Runtime存续。
    所有权：`definitions`是构造时深拷贝后的契约，目录不修改它；`view`由宿主注入，目录只调用它。
    并发：只读且无内部状态，可在任意Task中调用，不需要Thread锁。
    """

    def __init__(
        self,
        definitions: Mapping[str, ToolDescriptor],
        trusted_actions: TrustedActionSessionRuntime | None,
        view: ModelToolView | None,
    ) -> None:
        """记下注册契约、Trusted Action协调器和宿主工具视图；不做校验，名称唯一由调用方保证。"""
        self.definitions = definitions
        self.view = view
        self._trusted_actions = trusted_actions

    def validate_contract(self, call: ToolCallContent) -> None:
        """核对持久调用的契约仍与本目录一致；不一致时抛出`tool_contract_changed`。"""
        validate_tool_contract(self.definitions, call)

    def model_tools_for_turn(self, turn: Turn) -> ModelToolSelection:
        """返回本步向模型展示的工具及选择约束。

        预付规划和实际请求共用执行端口过滤及当前阶段目录，不为摘要另选工具。

        Raises:
            KernelError: `model_tool_view_invalid`，宿主视图返回了不合法的选择。
        """
        return self.select_model_tools(turn, self.model_facing_definitions())

    def model_facing_definitions(self) -> tuple[ToolDescriptor, ...]:
        """返回可向模型广告的全部已注册工具：只读工具，以及Trusted Action名下的工具。

        阶段视图只从中选择本步可执行的子集。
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
        selected_view = self.view.select(
            tool_view_turn(self.view, turn),
            tuple(definition.model_copy(deep=True) for definition in available),
        )
        if type(selected_view) is tuple:
            selection = ModelToolSelection(selected_view)
        elif type(selected_view) is ModelToolSelection:
            selection = selected_view
        else:
            raise KernelError("model_tool_view_invalid", "模型工具视图必须返回选择契约")
        if type(selection.choice) is not str or selection.choice not in {"auto", "required"}:
            raise KernelError("model_tool_view_invalid", "模型工具选择模式无效")
        selected = selection.tools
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
        if (selection.choice == "required" and not selected) or (
            selection.forced_tool is not None
            and (selection.choice != "required" or selection.forced_tool not in selected_by_name)
        ):
            raise KernelError("model_tool_view_invalid", "模型工具选择模式与可见目录不一致")
        validate_exclusive_tool_groups(selection.exclusive_tool_groups, selected_by_name)
        if selection.notice is not None and (
            type(selection.notice) is not str or not 1 <= len(selection.notice) <= 1024
        ):
            raise KernelError("model_tool_view_invalid", "模型工具视图说明必须是1到1024字符")
        ordered = tuple(
            definition for definition in available if definition.name in selected_by_name
        )
        return replace(selection, tools=ordered)
