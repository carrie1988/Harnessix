"""把显式白名单内的低风险只读Trusted Action导出为本地MCP stdio服务。

每次调用都重新核对导出项与当前的可信Binding一致，再经Trusted Action路由规划与执行；需要审批或
被拒绝的计划不执行。成功结果返回之前另经字段授权、秘密扫描与大小限制；失败只向客户端返回错误码。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from time import monotonic
from typing import Any, cast
from uuid import uuid4

from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)
from pydantic import JsonValue

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, RiskLevel, ToolDescriptor
from harnessix.execution.contracts import canonical_digest
from harnessix.mcp.schema import (
    bounded_mcp_output,
    validate_mcp_arguments,
    validate_mcp_input_schema,
)
from harnessix.secrets.publication import SecretPublicationScope
from harnessix.trusted_actions.contracts import (
    ActionExecutionOutcome,
    ActionRoutePlan,
    TrustedToolBinding,
)
from harnessix.trusted_actions.output_budget import (
    DEFAULT_OUTPUT_BUDGET,
    bounded_projection,
    projection_checkpointer,
)
from harnessix.trusted_actions.public_outcomes import validate_success_summary
from harnessix.trusted_actions.router import ExtensionActionPort


@dataclass(frozen=True, slots=True)
class McpExportedTool:
    """MCP Server向客户端公开的脱敏Tool定义。

    Attributes:
        public_name: 向MCP客户端公开的Tool名称。
        binding_name: 它对应的Trusted Action工具名。
        description: 向客户端展示的说明。
        input_schema: 输入Schema；构造时校验并规范化，须与Binding登记的Schema摘要一致。
        descriptor: 可选的工具描述；给出时须与Binding的名称、版本和指纹一致，并提供输出Schema。
    """

    public_name: str
    binding_name: str
    description: str
    input_schema: dict[str, JsonValue]
    descriptor: ToolDescriptor | None = None

    def __post_init__(self) -> None:
        """校验公开名称与说明，规范化输入Schema，并保存工具描述的深拷贝。

        Raises:
            KernelError: 公开名称不是ASCII字母开头、只含ASCII字母、数字、`_`、`.`、`-`的 1 到 128 个
                字符，或说明为空、超过 16384 个字符时为`mcp_export_invalid`；输入Schema不合规时为
                `mcp_tool_schema_invalid`。
        """
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,127}", self.public_name):
            raise KernelError("mcp_export_invalid", "MCP导出Tool名称无效")
        if not self.description or len(self.description) > 16384:
            raise KernelError("mcp_export_invalid", "MCP导出Tool描述无效")
        object.__setattr__(self, "input_schema", validate_mcp_input_schema(self.input_schema))
        if self.descriptor is not None:
            object.__setattr__(self, "descriptor", self.descriptor.model_copy(deep=True))


class HarnessixMcpServer:
    """把显式白名单只读Action导出为本地MCP Server。

    由宿主创建并调用`serve_stdio`；每次列出与调用都按端口当前的Binding重新核对导出项，Binding
    注销后对应的Tool不再列出、调用返回错误结果。
    """

    def __init__(
        self,
        *,
        port: ExtensionActionPort,
        exports: tuple[McpExportedTool, ...],
        name: str = "Harnessix Code",
        version: str = "0.8.4",
        secret_scope: SecretPublicationScope | None = None,
    ) -> None:
        """登记导出项，并确认每一项都对应一个已注册、低风险、只读的Action。

        Args:
            port: Trusted Action的规划与执行入口。
            exports: 导出的Tool，至少一个，公开名称不得重复。
            name: 向客户端报告的服务端名称。
            version: 向客户端报告的服务端版本；默认值`0.8.4`是固定字符串，不随产品版本变化。
            secret_scope: 检查输出里秘密值的保护范围；计划带有Secret而没有给出时，调用失败。

        Raises:
            KernelError: `mcp_export_invalid`、`mcp_export_not_registered`、
                `mcp_export_policy_invalid`、`mcp_export_contract_invalid`。
        """
        if not exports:
            raise KernelError("mcp_export_invalid", "MCP Server至少需要一个导出Tool")
        if len({item.public_name for item in exports}) != len(exports):
            raise KernelError("mcp_export_invalid", "MCP导出Tool名称重复")
        bindings = {binding.tool: binding for binding in port.bindings()}
        for exported in exports:
            binding = bindings.get(exported.binding_name)
            if binding is None:
                raise KernelError("mcp_export_not_registered", "MCP导出Tool未通过可信Action注册")
            _validate_export_binding(binding, exported)
        self._port = port
        self._secret_scope = secret_scope
        self._exports = tuple(sorted(exports, key=lambda item: item.public_name))
        self._bindings = bindings
        self._by_public_name = {item.public_name: item for item in self._exports}
        self._server: Server[dict[str, object]] = Server(
            name,
            version=version,
            on_list_tools=self._list_tools,
            on_call_tool=self._call_tool,
        )

    @property
    def low_level_server(self) -> Server[dict[str, object]]:
        """底层的MCP SDK Server对象，供调用方接到stdio之外的传输上。"""
        return self._server

    async def serve_stdio(self) -> None:
        """在本进程的标准输入输出上提供服务，直到对端关闭连接。"""
        async with stdio_server() as (read_stream, write_stream):
            await self._server.run(
                read_stream,
                write_stream,
                self._server.create_initialization_options(),
            )

    async def _list_tools(
        self,
        _: ServerRequestContext[dict[str, object]],
        __: PaginatedRequestParams | None,
    ) -> ListToolsResult:
        """列出当前仍已注册的导出Tool；每次都按当前Binding重新核对，并声明结果不可缓存。

        Args:
            _: SDK的请求上下文；不使用。
            __: 分页参数；不使用，一次返回全部导出项。

        Returns:
            按公开名称升序的Tool列表（已注销的导出项不在其中），`ttl_ms=0`、`cache_scope="private"`。
            导出项带工具描述时附上描述的公开输出Schema。

        Raises:
            KernelError: 某个仍注册的导出项与Binding不再一致时为`_validate_export_binding`的错误码。
        """
        current = {binding.tool: binding for binding in self._port.bindings()}
        tools: list[Tool] = []
        for exported in self._exports:
            binding = current.get(exported.binding_name)
            if binding is None:
                continue
            _validate_export_binding(binding, exported)
            tools.append(
                Tool(
                    name=exported.public_name,
                    description=exported.description,
                    input_schema=cast(dict[str, Any], exported.input_schema),
                    output_schema=(
                        None
                        if exported.descriptor is None
                        else exported.descriptor.public_output_schema
                    ),
                )
            )
        return ListToolsResult(tools=tools, ttl_ms=0, cache_scope="private")

    async def _call_tool(
        self,
        _: ServerRequestContext[dict[str, object]],
        params: CallToolRequestParams,
    ) -> CallToolResult:
        """处理一次Tool调用：核对导出项与Binding、校验参数、规划并执行。

        计划不是ready（需要审批或被拒绝）时不执行。成功结果经公开检查后返回；任何失败都只返回
        错误码，不带异常文本。

        步骤与每一步失败时返回的错误码：
        1. 按公开名称找到导出项：找不到为`mcp_export_not_found`。
        2. 找到导出项当前的Binding：Binding已注销为`mcp_export_not_registered`。
        3. 重新核对Binding、按捕获的Schema校验参数并规划：失败时返回`KernelError`的错误码；计划
           需要审批为`mcp_export_approval_required`，被拒绝为`mcp_export_denied`。
        4. 执行计划，成功输出再经`_validate_export_output`公开检查：失败时返回执行结果或
           `KernelError`的错误码，执行结果没有错误码时为`mcp_export_execution_failed`。
        5. 成功结果按`_tool_success`限界后返回。

        Args:
            _: SDK的请求上下文；不使用。
            params: 客户端的调用参数：公开名称与参数对象（缺省按空对象处理）。

        Returns:
            成功时为同时带文本与结构化内容的结果；任何失败都是`is_error=True`、只含错误码的结果。

        Raises:
            KernelError: 第 5 步限界失败时由`bounded_mcp_output`抛出（`mcp_result_invalid`、
                `mcp_result_too_large`），不转换为错误结果。
        """
        exported = self._by_public_name.get(params.name)
        if exported is None:
            return _tool_error("mcp_export_not_found")
        binding = _find_binding(self._port.bindings(), exported.binding_name)
        if binding is None:
            return _tool_error("mcp_export_not_registered")
        try:
            _validate_export_binding(binding, exported)
            parsed = validate_mcp_arguments(exported.input_schema, params.arguments or {})
            plan = self._port.plan(
                invocation_id=uuid4(),
                tool=binding.tool,
                tool_version=binding.tool_version,
                tool_fingerprint=binding.tool_fingerprint,
                arguments=parsed.root,
            )
            if plan.state != "ready":
                return _tool_error(_refusal_code(plan.state))
            outcome = await _execute_with_public_output(
                self._port, plan.plan, exported.descriptor, self._secret_scope
            )
        except KernelError as error:
            return _tool_error(error.code)
        if outcome.kind != "succeeded":
            return _tool_error(outcome.error_code or "mcp_export_execution_failed")
        return _tool_success(outcome)


def _find_binding(bindings: Iterable[TrustedToolBinding], tool: str) -> TrustedToolBinding | None:
    """在当前已注册的Binding里找到`tool`对应的那一个；已注销时返回None。

    Args:
        bindings: 端口当前的全部Binding。
        tool: Trusted Action工具名。

    Returns:
        第一个工具名相同的Binding；没有时为`None`。
    """
    return next((binding for binding in bindings if binding.tool == tool), None)


def _refusal_code(plan_state: str) -> str:
    """返回不执行的计划对应的错误码。

    计划需要审批时为`mcp_export_approval_required`；其余不是ready的状态为`mcp_export_denied`。

    Args:
        plan_state: 路由快照的计划状态。

    Returns:
        对应的错误码。
    """
    if plan_state == "pending_approval":
        return "mcp_export_approval_required"
    return "mcp_export_denied"


async def _execute_with_public_output(
    port: ExtensionActionPort,
    plan: ActionRoutePlan,
    descriptor: ToolDescriptor | None,
    scope: SecretPublicationScope | None,
) -> ActionExecutionOutcome:
    """执行已就绪的计划；成功且有输出时，把输出换成通过`_validate_export_output`的公开副本。

    Args:
        port: Trusted Action扩展端口。
        plan: 已就绪的路由计划。
        descriptor: 导出项的工具描述；为`None`时按Binding做字段授权。
        scope: Secret公开保护范围；为`None`时计划不得引用Secret。

    Returns:
        执行结局；成功且有输出时`output`换成公开副本，其余结局原样返回。

    Raises:
        KernelError: 执行或公开检查失败。
    """
    outcome = await port.execute(plan.execution.plan_id)
    if outcome.kind != "succeeded" or outcome.output is None:
        return outcome
    # MCP导出是独立公开路径，必须核对同一冻结Binding的字段授权。
    public = await _validate_export_output(plan, outcome.output, descriptor, scope)
    return outcome.model_copy(update={"output": public})


async def _validate_export_output(
    plan: ActionRoutePlan,
    output: JsonValue,
    descriptor: ToolDescriptor | None,
    scope: SecretPublicationScope | None,
) -> JsonValue:
    """MCP独立公开出口在相同有界副本上检查字段、Secret、取消及后置期限。

    流程（整体在`DEFAULT_OUTPUT_BUDGET.timeout_seconds`秒内完成，默认 10 秒）：
    1. 按输出预算生成有界投影；
    2. 按计划冻结的Binding（与工具描述）核对成功摘要的字段授权；
    3. 有Secret保护范围时检查投影不含计划引用的Secret；没有保护范围而计划引用了Secret时拒绝；
    4. 让出事件循环前后各做一次取消与期限检查，然后返回投影。

    Args:
        plan: 已执行的路由计划，提供冻结的Binding与Secret引用。
        output: 执行器返回的原始输出。
        descriptor: 导出项的工具描述；为`None`时不按描述核对。
        scope: Secret公开保护范围；可以为`None`。

    Returns:
        通过全部检查的有界投影。

    Raises:
        KernelError: 超时为`trusted_action_output_timeout`；计划引用Secret而没有保护范围时为
            `trusted_action_secret_unavailable`；投影、字段授权或Secret检查失败时为各自的错误码。
        asyncio.CancelledError: 父任务在检查期间被取消时由检查点抛出。
    """
    budget = DEFAULT_OUTPUT_BUDGET
    # 单调时钟上的截止时刻，单位秒；同步处理中的检查点据此判断超时。
    deadline = monotonic() + budget.timeout_seconds
    cancel = CancelToken()

    checkpoint = projection_checkpointer(cancel, deadline)

    try:
        async with asyncio.timeout(budget.timeout_seconds):
            await asyncio.sleep(0)
            public = bounded_projection(output, budget=budget, cancel=cancel, deadline=deadline)
            validate_success_summary(plan, public, descriptor=descriptor, checkpoint=checkpoint)
            if scope is not None:
                scope.assert_safe(public, plan.execution.secrets, checkpoint=checkpoint)
            elif plan.execution.secrets:
                raise KernelError(
                    "trusted_action_secret_unavailable", "Action输出缺少匹配的Secret保护能力"
                )
            checkpoint()
            await asyncio.sleep(0)
            checkpoint()
            return public
    except TimeoutError:
        raise KernelError("trusted_action_output_timeout", "Action输出投影超时") from None


def _validate_export_binding(binding: TrustedToolBinding, exported: McpExportedTool) -> None:
    """导出项对应的Binding必须低风险、只读、没有恢复方式，且输入Schema一致。

    导出项带工具描述时，描述还必须与Binding的名称、版本和指纹一致。这项检查保证经MCP公开的
    只有不需要审批、不会改变外部状态的Action。

    Args:
        binding: 导出项当前的Binding。
        exported: 导出项。

    Raises:
        KernelError: 不是低风险只读、恢复方式不是`none`或Schema摘要不同时为
            `mcp_export_policy_invalid`；工具描述与Binding不一致时为`mcp_export_contract_invalid`。
    """
    if (
        binding.effect_class is not EffectClass.READ_ONLY
        or binding.risk_level is not RiskLevel.LOW
        or binding.recovery_mode != "none"
        or binding.input_schema_sha256 != canonical_digest(exported.input_schema)
    ):
        raise KernelError(
            "mcp_export_policy_invalid",
            "MCP Server只允许导出低风险只读且Schema一致的Action",
        )
    descriptor = exported.descriptor
    if descriptor is not None and (
        descriptor.name != binding.tool
        or descriptor.version != binding.tool_version
        or canonical_digest(descriptor.model_dump(mode="json")) != binding.tool_fingerprint
    ):
        raise KernelError("mcp_export_contract_invalid", "MCP导出描述与可信Action绑定不一致")


def _tool_success(outcome: ActionExecutionOutcome) -> CallToolResult:
    """把成功的输出限界后，同时作为文本内容与结构化内容返回。

    Args:
        outcome: 成功的执行结局。

    Returns:
        文本内容是输出的规范JSON、结构化内容是输出本身的结果，`is_error=False`。

    Raises:
        KernelError: 输出超过上限或不是规范JSON时为`mcp_result_too_large`或`mcp_result_invalid`。
    """
    output = bounded_mcp_output(outcome.output)
    text = json.dumps(
        output,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=output,
        is_error=False,
    )


def _tool_error(code: str) -> CallToolResult:
    """构造只含错误码的错误结果；不是规范错误码的文本换成`mcp_export_failed`，不带给客户端。

    Args:
        code: 错误码；只接受小写字母开头、只含小写字母、数字与下划线的 1 到 128 个字符。

    Returns:
        `is_error=True`、文本为“Harnessix Tool执行失败：<错误码>”的结果。
    """
    safe_code = code if re.fullmatch(r"[a-z][a-z0-9_]{0,127}", code) else "mcp_export_failed"
    return CallToolResult(
        content=[TextContent(type="text", text=f"Harnessix Tool执行失败：{safe_code}")],
        is_error=True,
    )
