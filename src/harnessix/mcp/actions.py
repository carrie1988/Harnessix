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
from harnessix.trusted_actions.public_outcomes import MCP_ERROR_RESULT_CODE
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
    """完全由宿主持有；不从MCP Annotation或描述推导。

    宿主为每个准备开放的MCP Tool创建一份，交给`build_mcp_action_definition`；创建时校验，创建后
    不可变。服务端可以随意声明Annotation，因此Tool的副作用、风险与恢复方式只能由宿主在这里给出。

    Attributes:
        raw_name: Tool在服务端的原名，必须出现在连接当前的目录里。
        effect_class: 宿主判定的副作用类别；`READ_ONLY`以外都按写入类处理。
        risk_level: 宿主判定的风险等级，决定路由是否要求审批。
        recovery_mode: 结果未知时的恢复方式：只读Tool必须是`none`，写入类必须是
            `external_reconcile`。
        resolve: 规划时给出本次调用触及的规范资源的函数。
        reconcile: 写入类Tool的对账回调；只读Tool必须为`None`。
    """

    raw_name: str
    effect_class: EffectClass
    risk_level: RiskLevel
    recovery_mode: RecoveryMode
    resolve: ResourceResolver
    reconcile: McpReconciler | None = None

    def __post_init__(self) -> None:
        """只读Tool不得声明恢复方式；写入Tool必须是`external_reconcile`并提供对账回调。

        防止写入类Tool在结果未知时没有查明手段而被当作失败重试，造成重复写入。

        Raises:
            KernelError: 任一条件不满足时为`mcp_trust_policy_invalid`。
        """
        if self.effect_class is EffectClass.READ_ONLY:
            if self.recovery_mode != "none" or self.reconcile is not None:
                raise KernelError("mcp_trust_policy_invalid", "只读MCP Tool不能声明副作用恢复")
        elif self.recovery_mode != "external_reconcile" or self.reconcile is None:
            raise KernelError("mcp_trust_policy_invalid", "写入MCP Tool必须提供显式外部Reconcile")


class McpTrustedActionExecutor:
    """一个MCP Tool的Trusted Action执行器：按计划绑定的目录与Tool摘要调用服务端，并归类结果。

    请求发出之前的失败是确定的failed。服务端明确返回错误结果（`is_error`为真）是确定的回答：
    任何Tool都记为failed并带上这份错误结果，交给模型（ADR 0127第3版）。请求发出之后没有拿到
    回答（超时、断连、结果不合合同）：只读Tool仍记为failed；写入类Tool抛出
    `UncertainEffectError`，由路由按副作用未知处理，再走对账。
    """

    def __init__(
        self,
        connection: McpClientConnection,
        catalog_sha256: str,
        tool: McpToolSnapshot,
        policy: McpTrustedToolPolicy,
    ) -> None:
        """绑定连接、目录摘要、Tool快照与信任策略。

        Args:
            connection: 服务端连接。
            catalog_sha256: 定义创建时的目录摘要；每次调用都要求服务端目录仍等于它。
            tool: 定义创建时的Tool快照；每次调用都要求Tool摘要仍等于它的`tool_sha256`。
            policy: 宿主给出的信任策略。
        """
        self._connection = connection
        self._catalog_sha256 = catalog_sha256
        self._tool = tool
        self._policy = policy

    async def execute(self, plan: ActionRoutePlan, arguments: BaseModel) -> ActionExecutionOutcome:
        """实现执行器端口：核对Sandbox绑定后调用Tool，返回succeeded或failed的结局。

        流程：
        1. 确认入参是`McpToolArguments`；
        2. 核对计划声明的Sandbox与服务端所在的一致；
        3. 按绑定的目录摘要与Tool摘要调用Tool（调用前刷新并比对目录）；
        4. 按失败发生在请求发出之前或之后、服务端是否明确报错、以及Tool是否只读归类结果。

        Args:
            plan: Router交来的路由计划，提供Sandbox声明与外部动作标识。
            arguments: 已按Tool输入Schema解码的入参。

        Returns:
            请求发出前的`KernelError`：`kind="failed"`，错误码取自该错误；只读Tool请求发出后的
            失败：`kind="failed"`，错误码取自`McpCallAfterSendError.code`；服务端返回错误结果：
            `kind="failed"`、`mcp_tool_error`，`output`为限界并脱敏后的错误结果JSON；其余：
            `kind="succeeded"`，`output`为限界并脱敏后的结果JSON。

        Raises:
            KernelError: 入参类型不对时为`mcp_arguments_invalid`（发生在调用之前）。
            UncertainEffectError: 写入类Tool的请求已经发出而没有拿到回答（超时、断连、结果不合
                合同）。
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
        output = cast(JsonValue, result.model_dump(mode="json", warnings="error"))
        if result.is_error:
            # Server明确回答“失败了，原因是……”：确定的回答，原文交给模型，本轮继续。
            return ActionExecutionOutcome(
                kind="failed",
                output=output,
                external_action_id=plan.external_action_id,
                error_code=MCP_ERROR_RESULT_CODE,
            )
        return ActionExecutionOutcome(
            kind="succeeded",
            output=output,
            external_action_id=plan.external_action_id,
        )

    async def reconcile(
        self, plan: ActionRoutePlan, arguments: BaseModel
    ) -> ActionExecutionOutcome:
        """实现执行器端口：交给策略里的对账回调；没有回调时返回manual_intervention。

        Args:
            plan: 结果未知的路由计划。
            arguments: 原入参，必须是`McpToolArguments`。

        Returns:
            对账回调给出的确定结局；没有回调（只读Tool）时为`kind="manual_intervention"`、
            错误码`mcp_reconciliation_not_supported`。

        Raises:
            KernelError: 有回调且入参类型不对时为`mcp_arguments_invalid`。
        """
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

    Binding的执行器标识是`mcp.`加（服务端标识，目录摘要，Tool摘要）规范摘要的前 32 位，目录或
    Tool变化后旧定义与新定义不会被当成同一个执行器。

    Args:
        connection: 已连接的服务端连接；定义绑定它当前持有的目录。
        policy: 宿主给出的信任策略，`raw_name`指定要转换的Tool。
        descriptor: 产品Agent入口展示给模型的工具描述；为`None`时Binding的版本由
            `mcp_tool_version`生成、指纹取Tool摘要（`McpActionGateway`按此核对）。

    Returns:
        以`McpToolArguments`为入参模型、按Tool输入Schema解码参数的Action定义。

    Raises:
        KernelError: 当前目录里没有`policy.raw_name`时为`mcp_tool_not_found`。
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
        """按捕获的输入Schema校验模型给出的参数，返回`McpToolArguments`。"""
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
    """模型侧只看到Port已注册且仍绑定当前目录的MCP Tool。

    面向不经产品Agent入口的宿主：宿主先用`build_mcp_action_definition`（不给`descriptor`）注册
    定义，再用Router为该服务端签发的扩展端口创建本对象。端口没有审批入口。
    """

    def __init__(self, connection: McpClientConnection, port: ExtensionActionPort) -> None:
        """绑定连接与扩展端口；不访问服务端。

        Args:
            connection: 服务端连接，提供当前目录。
            port: Router为该MCP服务端签发的扩展端口。
        """
        self._connection = connection
        self._port = port

    def tools(self) -> tuple[McpToolSnapshot, ...]:
        """返回当前可以提供给模型的Tool：Port里已注册，且注册的指纹仍等于目录里该Tool的摘要。

        Returns:
            符合条件的Tool快照副本，按目录顺序（原名升序）；没有时为空元组。按产品Agent入口
            （给出`descriptor`）注册的定义指纹不同，不会出现在这里。
        """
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

        Args:
            invocation_id: 本次调用的唯一标识。
            model_name: 模型侧Tool名称。
            arguments: 模型给出的参数，规划时按Tool输入Schema校验。
            idempotency_key: 幂等键；写入类Tool按路由规则可能要求提供，为`None`表示未提供。

        Returns:
            Router生成的路由快照。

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
        """执行一份已经就绪的计划，返回执行结局。

        Args:
            plan_id: `plan`返回的计划标识。

        Returns:
            执行结局。

        Raises:
            KernelError: 计划属于其他来源时为`extension_plan_denied`；其余为Router的错误码。
        """
        return await self._port.execute(plan_id)

    async def reconcile(self, plan_id: UUID) -> ActionExecutionOutcome:
        """对一份结果未知的计划做对账，返回确定的结局。

        Args:
            plan_id: 结果未知的计划标识。

        Returns:
            对账后的结局。

        Raises:
            KernelError: 计划属于其他来源时为`extension_plan_denied`；其余为Router的错误码。
        """
        return await self._port.reconcile(plan_id)

    def _binding(self, model_name: str) -> TrustedToolBinding:
        """按模型侧名称找到唯一的可信Binding，并确认它的指纹仍等于目录里该Tool的摘要。

        Args:
            model_name: 模型侧Tool名称。

        Returns:
            该Tool的Binding。

        Raises:
            KernelError: Binding不是恰好一个时为`mcp_tool_not_trusted`；当前目录里没有该Tool或
                指纹不等于Tool摘要时为`mcp_tool_contract_changed`。
        """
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
    """仅用于已经由宿主构造的规范资源；不读取不可信参数。

    Args:
        *resources: 宿主构造的规范资源；创建时各自按合同重新校验并保存副本。

    Returns:
        资源解析函数：无论入参是什么都返回同一组资源。

    Raises:
        pydantic.ValidationError: 某个资源不满足`CanonicalActionResource`合同时抛出。
    """

    checked = tuple(
        CanonicalActionResource.model_validate_json(resource.model_dump_json())
        for resource in resources
    )

    def resolve(_: BaseModel, __: ActionPlanningContext) -> ResolvedAction:
        """忽略入参与规划上下文，返回创建时固定的资源。"""
        return ResolvedAction(resources=checked)

    return resolve


def _mcp_arguments(value: BaseModel) -> McpToolArguments:
    """确认执行器收到的入参是`McpToolArguments`。

    Args:
        value: Router交来的入参模型。

    Returns:
        同一个对象。

    Raises:
        KernelError: 类型不对时为`mcp_arguments_invalid`。
    """
    if not isinstance(value, McpToolArguments):
        raise KernelError("mcp_arguments_invalid", "MCP执行参数类型不一致")
    return value


def mcp_tool_version(protocol: str, server_version: str | None, tool: McpToolSnapshot) -> str:
    """由协议版本、服务端自报的版本与Tool摘要的前16位拼出Tool版本串，最长128个字符。

    Args:
        protocol: 协商出的MCP协议版本。
        server_version: 服务端自报的版本；为`None`时写作`unknown`。
        tool: Tool快照。

    Returns:
        `<协议>.<服务端版本>.<Tool摘要前 16 位>`，超过 128 个字符时截断到前 128 个字符。
    """
    value = f"{protocol}.{server_version or 'unknown'}.{tool.tool_sha256[:16]}"
    return value[:128]
