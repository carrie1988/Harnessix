"""MCP工具接入：把扩展声明转换为统一Trusted Action定义。

MCP Tool不直接交给模型：宿主为每个Tool给出信任策略（副作用类别、风险、恢复方式、资源解析），
这里据此把目录里的冻结快照包成Trusted Action定义，由Trusted Action路由统一规划、审批与执行。
服务端自报的Annotation与描述不参与信任判断。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from pydantic import BaseModel, JsonValue

from harnessix.domain.errors import KernelError, UncertainEffectError
from harnessix.domain.models import EffectClass, RiskLevel, ToolDescriptor
from harnessix.execution.contracts import canonical_digest
from harnessix.mcp.contracts import McpToolSnapshot
from harnessix.mcp.runtime import McpCallAfterSendError, McpClientConnection
from harnessix.mcp.schema import McpToolArguments, validate_mcp_arguments
from harnessix.thread.approvals import tool_fingerprint
from harnessix.trusted_actions.contracts import (
    ActionExecutionOutcome,
    ActionRoutePlan,
    ActionRouteSnapshot,
    CanonicalActionResource,
    RecoveryMode,
    TrustedToolBinding,
    build_trusted_tool_binding,
)
from harnessix.trusted_actions.router import (
    ActionPlanningContext,
    ExtensionActionPort,
    ResolvedAction,
    ResourceResolver,
    TrustedActionDefinition,
)

# 写入类Tool的对账回调：结果未知时向外部系统查明该动作是否已经生效，返回确定的执行结局。
McpReconciler = Callable[
    [McpClientConnection, ActionRoutePlan, McpToolArguments],
    Awaitable[ActionExecutionOutcome],
]


@dataclass(frozen=True, slots=True)
class McpTrustedToolPolicy:
    """完全由宿主持有；不从MCP Annotation或描述推导。"""

    raw_name: str
    effect_class: EffectClass
    risk_level: RiskLevel
    recovery_mode: RecoveryMode
    resolve: ResourceResolver
    reconcile: McpReconciler | None = None

    def __post_init__(self) -> None:
        """只读Tool不得声明恢复方式；写入Tool必须是`external_reconcile`并提供对账回调。"""
        if self.effect_class is EffectClass.READ_ONLY:
            if self.recovery_mode != "none" or self.reconcile is not None:
                raise KernelError("mcp_trust_policy_invalid", "只读MCP Tool不能声明副作用恢复")
        elif self.recovery_mode != "external_reconcile" or self.reconcile is None:
            raise KernelError("mcp_trust_policy_invalid", "写入MCP Tool必须提供显式外部Reconcile")


class McpTrustedActionExecutor:
    """一个MCP Tool的Trusted Action执行器：按计划绑定的目录与Tool摘要调用服务端，并归类结果。

    请求发出之前的失败是确定的failed。请求发出之后的失败，以及服务端返回错误结果：只读Tool仍记为
    failed；写入类Tool抛出`UncertainEffectError`，由路由按副作用未知处理，再走对账。
    """

    def __init__(
        self,
        connection: McpClientConnection,
        catalog_sha256: str,
        tool: McpToolSnapshot,
        policy: McpTrustedToolPolicy,
    ) -> None:
        self._connection = connection
        self._catalog_sha256 = catalog_sha256
        self._tool = tool
        self._policy = policy

    async def execute(self, plan: ActionRoutePlan, arguments: BaseModel) -> ActionExecutionOutcome:
        """实现执行器端口：核对Sandbox绑定后调用Tool，返回succeeded或failed的结局。

        Raises:
            UncertainEffectError: 写入类Tool的请求已经发出而结果不确定，或服务端返回了错误结果。
        """
        parsed = _mcp_arguments(arguments)
        try:
            self._connection.verify_execution_sandbox(
                level=plan.execution.sandbox.level,
                profile_digest=plan.execution.sandbox.profile_digest,
                network=plan.execution.sandbox.network,
            )
            result = await self._connection.call(
                expected_catalog_sha256=self._catalog_sha256,
                expected_tool_sha256=self._tool.tool_sha256,
                raw_name=self._tool.raw_name,
                arguments=parsed.root,
            )
        except KernelError as error:
            return ActionExecutionOutcome(
                kind="failed",
                external_action_id=plan.external_action_id,
                error_code=error.code,
            )
        except McpCallAfterSendError as error:
            if self._policy.effect_class is not EffectClass.READ_ONLY:
                raise UncertainEffectError(error.code) from None
            return ActionExecutionOutcome(
                kind="failed",
                external_action_id=plan.external_action_id,
                error_code=error.code,
            )
        if result.is_error:
            if self._policy.effect_class is not EffectClass.READ_ONLY:
                raise UncertainEffectError("mcp_write_tool_error")
            return ActionExecutionOutcome(
                kind="failed",
                external_action_id=plan.external_action_id,
                error_code="mcp_tool_error",
            )
        return ActionExecutionOutcome(
            kind="succeeded",
            output=cast(JsonValue, result.model_dump(mode="json", warnings="error")),
            external_action_id=plan.external_action_id,
        )

    async def reconcile(
        self, plan: ActionRoutePlan, arguments: BaseModel
    ) -> ActionExecutionOutcome:
        """实现执行器端口：交给策略里的对账回调；没有回调时返回manual_intervention。"""
        if self._policy.reconcile is None:
            return ActionExecutionOutcome(
                kind="manual_intervention",
                external_action_id=plan.external_action_id,
                error_code="mcp_reconciliation_not_supported",
            )
        return await self._policy.reconcile(
            self._connection,
            plan,
            _mcp_arguments(arguments),
        )


def build_mcp_action_definition(
    connection: McpClientConnection,
    policy: McpTrustedToolPolicy,
    *,
    descriptor: ToolDescriptor | None = None,
) -> TrustedActionDefinition:
    """将固定MCP Tool快照转换为统一Action定义。

    给出模型工具描述时（产品Agent入口），Binding按该描述取版本与指纹，供通用Agent Gateway核对；
    调用前仍按快照摘要刷新并比较目录。
    """
    catalog = connection.catalog
    tool = connection.tool(policy.raw_name)
    server = catalog.server
    version = (
        descriptor.version
        if descriptor is not None
        else mcp_tool_version(server.protocol_version, server.reported_version, tool)
    )
    binding = build_trusted_tool_binding(
        source="mcp",
        source_id=connection.server_id,
        tool=tool.model_name,
        tool_version=version,
        tool_fingerprint=tool.tool_sha256 if descriptor is None else tool_fingerprint(descriptor),
        input_schema_sha256=canonical_digest(tool.input_schema),
        effect_class=policy.effect_class,
        risk_level=policy.risk_level,
        recovery_mode=policy.recovery_mode,
        executor_id="mcp."
        + canonical_digest(
            {
                "server": connection.server_id,
                "catalog": catalog.catalog_sha256,
                "tool": tool.tool_sha256,
            }
        )[:32],
    )

    def decode(arguments: dict[str, JsonValue]) -> BaseModel:
        return validate_mcp_arguments(tool.input_schema, arguments)

    return TrustedActionDefinition(
        binding=binding,
        input_model=McpToolArguments,
        resolve=policy.resolve,
        executor=McpTrustedActionExecutor(
            connection,
            catalog.catalog_sha256,
            tool,
            policy,
        ),
        input_schema=tool.input_schema,
        decode_arguments=decode,
    )


class McpActionGateway:
    """模型侧只看到Port已注册且仍绑定当前目录的MCP Tool。"""

    def __init__(self, connection: McpClientConnection, port: ExtensionActionPort) -> None:
        self._connection = connection
        self._port = port

    def tools(self) -> tuple[McpToolSnapshot, ...]:
        """返回当前可以提供给模型的Tool：Port里已注册，且注册的指纹仍等于目录里该Tool的摘要。"""
        bindings = {binding.tool: binding for binding in self._port.bindings()}
        selected = []
        for tool in self._connection.catalog.tools:
            binding = bindings.get(tool.model_name)
            if binding is not None and binding.tool_fingerprint == tool.tool_sha256:
                selected.append(tool.model_copy(deep=True))
        return tuple(selected)

    def plan(
        self,
        *,
        invocation_id: UUID,
        model_name: str,
        arguments: dict[str, JsonValue],
        idempotency_key: str | None = None,
    ) -> ActionRouteSnapshot:
        """为一次模型调用生成路由计划；Tool必须已注册并与当前目录一致。

        Raises:
            KernelError: `mcp_tool_not_trusted`、`mcp_tool_contract_changed`，以及路由规划的错误码。
        """
        binding = self._binding(model_name)
        return self._port.plan(
            invocation_id=invocation_id,
            tool=binding.tool,
            tool_version=binding.tool_version,
            tool_fingerprint=binding.tool_fingerprint,
            arguments=arguments,
            idempotency_key=idempotency_key,
        )

    async def execute(self, plan_id: UUID) -> ActionExecutionOutcome:
        """执行一份已经就绪的计划，返回执行结局。"""
        return await self._port.execute(plan_id)

    async def reconcile(self, plan_id: UUID) -> ActionExecutionOutcome:
        """对一份结果未知的计划做对账，返回确定的结局。"""
        return await self._port.reconcile(plan_id)

    def _binding(self, model_name: str) -> TrustedToolBinding:
        """按模型侧名称找到唯一的可信Binding，并确认它的指纹仍等于目录里该Tool的摘要。"""
        matches = tuple(binding for binding in self._port.bindings() if binding.tool == model_name)
        if len(matches) != 1:
            raise KernelError("mcp_tool_not_trusted", "MCP Tool未通过可信宿主绑定")
        tool = next(
            (item for item in self._connection.catalog.tools if item.model_name == model_name),
            None,
        )
        if tool is None or tool.tool_sha256 != matches[0].tool_fingerprint:
            raise KernelError("mcp_tool_contract_changed", "MCP Tool目录与可信绑定不一致")
        return matches[0]


def static_mcp_resource_resolver(
    *resources: CanonicalActionResource,
) -> ResourceResolver:
    """仅用于已经由宿主构造的规范资源；不读取不可信参数。"""

    checked = tuple(
        CanonicalActionResource.model_validate_json(resource.model_dump_json())
        for resource in resources
    )

    def resolve(_: BaseModel, __: ActionPlanningContext) -> ResolvedAction:
        return ResolvedAction(resources=checked)

    return resolve


def _mcp_arguments(value: BaseModel) -> McpToolArguments:
    if not isinstance(value, McpToolArguments):
        raise KernelError("mcp_arguments_invalid", "MCP执行参数类型不一致")
    return value


def mcp_tool_version(protocol: str, server_version: str | None, tool: McpToolSnapshot) -> str:
    """由协议版本、服务端自报的版本与Tool摘要的前16位拼出Tool版本串，最长128个字符。"""
    value = f"{protocol}.{server_version or 'unknown'}.{tool.tool_sha256[:16]}"
    return value[:128]
