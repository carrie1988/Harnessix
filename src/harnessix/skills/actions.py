"""可信Skill扩展：把扩展声明转换为统一Trusted Action定义。

Skill的正文与资源只能经两项只读的Trusted Action读取：`skill.load`与`skill.read_resource`。
这里有两种接法：

- `build_skill_agent_tools`面向模型：入参只有名称（与路径），目录摘要与清单摘要由宿主按冻结的
  目录补齐，工具合同不随目录内容变化。
- `build_skill_action_definitions`与`SkillActionGateway`面向自己持有完整请求（含摘要）的宿主
  调用方：Binding绑定目录摘要，目录变化之后必须重新注册。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue, ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, RiskLevel, ToolDescriptor
from harnessix.execution.contracts import ExecutionContract, canonical_digest
from harnessix.secrets.guard import SecretLeakGuard
from harnessix.skills.contracts import (
    SkillCatalogSnapshot,
    SkillLoadInput,
    SkillManifestSnapshot,
    SkillResourceReadInput,
)
from harnessix.skills.runtime import SkillRegistry
from harnessix.thread.approvals import tool_fingerprint
from harnessix.trusted_actions.builtin_success import skill_name_resource_identifier
from harnessix.trusted_actions.contracts import (
    ActionExecutionOutcome,
    ActionRoutePlan,
    ActionRouteSnapshot,
    TrustedToolBinding,
    build_trusted_tool_binding,
)
from harnessix.trusted_actions.router import (
    ActionPlanningContext,
    ExtensionActionPort,
    ResolvedAction,
    ResourceResolver,
    TrustedActionDefinition,
    canonical_action_resource,
)

# 加载Skill正文的工具名，模型与Trusted Action Router都用这个名字。
SKILL_LOAD_TOOL = "skill.load"
# 读取Skill资源文件的工具名。
SKILL_RESOURCE_TOOL = "skill.read_resource"
# 模型工具的版本，固定为`1`：模型工具合同与目录内容无关，编辑Skill后，未完成的Turn仍能恢复。
SKILL_AGENT_TOOL_VERSION = "1"


@dataclass(frozen=True, slots=True)
class _SkillExecutor:
    """两项Skill Action共用的执行器：经`SkillRegistry`读取，输出在返回前检查不含受保护的秘密值。

    读取没有副作用，任何失败都是确定的failed结局。由`build_skill_action_definitions`与
    `_agent_tool`创建，作为Trusted Action定义的执行器交给Router调用。
    """

    # 读取Skill的运行时。
    registry: SkillRegistry
    # 执行的操作：`load`加载正文，其他值（实际只传`read_resource`）读取资源。
    operation: str
    # 输出返回前的Secret泄露检查；保护集合为空时不做任何匹配。
    guard: SecretLeakGuard
    # 模型入口只给名称，这里按冻结目录补齐摘要；None表示入参已是完整请求。
    complete_request: Callable[[BaseModel], BaseModel] | None = None

    async def execute(self, plan: ActionRoutePlan, arguments: BaseModel) -> ActionExecutionOutcome:
        """实现执行器端口：按`operation`加载正文或读取资源；`KernelError`一律转成failed结局。

        流程：
        1. 有`complete_request`时先把模型入参补齐为完整请求（名称不存在、冲突或路径不合规时
           抛出`KernelError`）；
        2. 按`operation`调用`SkillRegistry.load`或`read_resource`（访问审计由运行时记录）；
        3. 把结果序列化为JSON数据，并检查不含受保护的Secret值；
        4. 返回成功结局。第 1 到 3 步抛出的`KernelError`都转成带同一错误码的失败结局。

        Args:
            plan: Router交来的路由计划；本执行器不使用。
            arguments: 已通过输入模型校验的入参：完整请求，或只含名称（与路径）的模型入参。

        Returns:
            成功时`kind="succeeded"`、`output`为结果JSON（含正文）；失败时`kind="failed"`、
            `error_code`为`KernelError`的错误码（如`skill_not_found`、`secret_redaction_failed`）。
        """
        del plan
        try:
            request = (
                arguments if self.complete_request is None else self.complete_request(arguments)
            )
            value: BaseModel
            if self.operation == "load":
                value = self.registry.load(SkillLoadInput.model_validate(request))
            else:
                value = self.registry.read_resource(SkillResourceReadInput.model_validate(request))
            output = cast(JsonValue, value.model_dump(mode="json", warnings="error"))
            self.guard.assert_safe(output)
            return ActionExecutionOutcome(kind="succeeded", output=output)
        except KernelError as error:
            return ActionExecutionOutcome(kind="failed", error_code=error.code)

    async def reconcile(
        self, plan: ActionRoutePlan, arguments: BaseModel
    ) -> ActionExecutionOutcome:
        """实现执行器端口：只读Action没有可对账的副作用，恒返回manual_intervention。

        Args:
            plan: 要对账的路由计划；不使用。
            arguments: 原入参；不使用。

        Returns:
            `kind="manual_intervention"`、错误码`skill_reconciliation_not_supported`的结局。
        """
        del plan, arguments
        return ActionExecutionOutcome(
            kind="manual_intervention",
            error_code="skill_reconciliation_not_supported",
        )


def build_skill_action_definitions(
    registry: SkillRegistry,
    catalog: SkillCatalogSnapshot,
    *,
    protected_secret_values: tuple[bytes, ...] = (),
) -> tuple[TrustedActionDefinition, TrustedActionDefinition]:
    """为一个已持久目录创建两项只读Action；目录变化必须重新注册。

    Args:
        registry: 读取Skill的运行时。
        catalog: 已由`registry`保存的目录快照；Binding的版本与指纹都绑定它的摘要。
        protected_secret_values: 不得出现在输出里的秘密值，每项是Secret明文的精确字节；
            为空元组（默认）时不做泄露检查。

    Returns:
        `skill.load`与`skill.read_resource`两项定义，入参是带摘要的完整请求。

    Raises:
        KernelError: `skill_catalog_mismatch`——`catalog`与存储里同摘要的快照不同。
    """

    checked = SkillCatalogSnapshot.model_validate_json(catalog.model_dump_json())
    if registry.catalog(digest=checked.catalog_sha256) != checked:
        raise KernelError("skill_catalog_mismatch", "Skill Action目录与运行时不一致")
    guard = SecretLeakGuard(tuple(bytes(value) for value in protected_secret_values))

    def definition(
        tool: str,
        model: type[BaseModel],
        resolver: ResourceResolver,
        operation: str,
    ) -> TrustedActionDefinition:
        """构造一项Action定义：Binding的版本由目录代次与摘要前16位组成，指纹绑定操作与目录摘要。

        Args:
            tool: 工具名，`SKILL_LOAD_TOOL`或`SKILL_RESOURCE_TOOL`。
            model: 入参模型，`SkillLoadInput`或`SkillResourceReadInput`；Binding绑定它的JSON
                Schema摘要。
            resolver: 规划时给出被读资源的解析函数。
            operation: 执行器的操作，`load`或`read_resource`。

        Returns:
            只读、低风险、不可恢复（`recovery_mode="none"`）的Action定义。
        """
        schema = model.model_json_schema()
        binding = build_trusted_tool_binding(
            source="skill",
            source_id=checked.catalog_id,
            tool=tool,
            tool_version=f"{checked.generation}.{checked.catalog_sha256[:16]}",
            tool_fingerprint=canonical_digest(
                {"operation": operation, "catalog": checked.catalog_sha256}
            ),
            input_schema_sha256=canonical_digest(schema),
            effect_class=EffectClass.READ_ONLY,
            risk_level=RiskLevel.LOW,
            recovery_mode="none",
            executor_id=f"skill.{operation}",
        )
        return TrustedActionDefinition(
            binding=binding,
            input_model=model,
            resolve=resolver,
            executor=_SkillExecutor(registry, operation, guard),
        )

    return (
        definition(SKILL_LOAD_TOOL, SkillLoadInput, _resolve_skill_load, "load"),
        definition(
            SKILL_RESOURCE_TOOL,
            SkillResourceReadInput,
            _resolve_skill_resource,
            "read_resource",
        ),
    )


def _resolve_skill_load(arguments: BaseModel, _: ActionPlanningContext) -> ResolvedAction:
    """`skill.load`读取的资源：由目录摘要与清单摘要标识的一项外部只读资源。

    Args:
        arguments: 已校验的`SkillLoadInput`入参。
        _: 规划上下文；不使用。

    Returns:
        只含一项外部读取资源的解析结果，资源标识是`{"catalog": 目录摘要, "manifest": 清单摘要}`。
    """
    parsed = SkillLoadInput.model_validate(arguments)
    return ResolvedAction(
        resources=(
            canonical_action_resource(
                kind="external",
                access="read",
                identifier={
                    "catalog": parsed.catalog_sha256,
                    "manifest": parsed.expected_manifest_sha256,
                },
            ),
        )
    )


def _resolve_skill_resource(arguments: BaseModel, _: ActionPlanningContext) -> ResolvedAction:
    """`skill.read_resource`读取的资源：由目录摘要、清单摘要与资源路径标识的一项外部只读资源。

    Args:
        arguments: 已校验的`SkillResourceReadInput`入参。
        _: 规划上下文；不使用。

    Returns:
        只含一项外部读取资源的解析结果，资源标识另含`path`（资源相对路径）。
    """
    parsed = SkillResourceReadInput.model_validate(arguments)
    return ResolvedAction(
        resources=(
            canonical_action_resource(
                kind="external",
                access="read",
                identifier={
                    "catalog": parsed.catalog_sha256,
                    "manifest": parsed.expected_manifest_sha256,
                    "path": parsed.path,
                },
            ),
        )
    )


class SkillLoadToolInput(ExecutionContract):
    """模型调用skill.load的入参；目录与清单摘要由宿主补齐。"""

    # Skill的普通名称或限定名称（`<source_id>/<name>`），1 到 128 个字符；清单里显示的写法。
    name: str = Field(
        min_length=1,
        max_length=128,
        description="Skill name exactly as listed, in source/name form when the list shows one.",
    )


class SkillResourceToolInput(SkillLoadToolInput):
    """模型调用skill.read_resource的入参。"""

    # 资源相对`SKILL.md`所在目录的路径，1 到 4096 个字符；应取自`skill.load`返回的资源列表。
    path: str = Field(
        min_length=1,
        max_length=4096,
        description="Relative path from the resources list returned by skill.load.",
    )


@dataclass(frozen=True, slots=True)
class SkillAgentTools:
    """同一事实生成的模型工具描述与可注册Definition。

    由`build_skill_agent_tools`创建；产品组装把`definitions`注册进Router，把`descriptors`交给
    模型网关。两组按同一顺序一一对应：先`skill.load`，后`skill.read_resource`。

    Attributes:
        descriptors: 展示给模型的两项工具描述。
        definitions: 与描述对应的两项Trusted Action定义，Binding的版本与指纹取自描述。
    """

    descriptors: tuple[ToolDescriptor, ...]
    definitions: tuple[TrustedActionDefinition, ...]


@dataclass(frozen=True, slots=True)
class _NamedSkillRequests:
    """按冻结目录把模型只给名称的入参补齐为完整请求；名称错误是普通工具失败。

    Attributes:
        registry: 用来按名称解析清单的运行时。
        catalog: 本次会话冻结的目录快照；全部名称都按它解析，目录在会话中途重新发现也不影响。
    """

    registry: SkillRegistry
    catalog: SkillCatalogSnapshot

    def resolve(self, arguments: BaseModel, _: ActionPlanningContext) -> ResolvedAction:
        """规划用的资源解析：由目录摘要、名称（与路径）给出本次读取的规范资源，不访问文件系统。

        Args:
            arguments: 已校验的`SkillLoadToolInput`或`SkillResourceToolInput`入参。
            _: 规划上下文；不使用。

        Returns:
            只含一项外部读取资源的解析结果，资源标识由目录摘要、名称与（有时）路径组成。
        """
        identifier = skill_name_resource_identifier(
            self.catalog.catalog_sha256,
            cast(SkillLoadToolInput, arguments).name,
            getattr(arguments, "path", None),
        )
        resource = canonical_action_resource(kind="external", access="read", identifier=identifier)
        return ResolvedAction(resources=(resource,))

    def load(self, arguments: BaseModel) -> BaseModel:
        """把只含名称的入参补齐成`SkillLoadInput`；名称不存在或有冲突时抛出解析的错误码。

        Args:
            arguments: 已校验的`SkillLoadToolInput`入参。

        Returns:
            绑定冻结目录摘要与解析出的清单摘要的完整加载请求。

        Raises:
            KernelError: `SkillRegistry.resolve`的错误码，如`skill_not_found`、
                `skill_name_conflict`。
        """
        name = cast(SkillLoadToolInput, arguments).name
        return SkillLoadInput(
            catalog_sha256=self.catalog.catalog_sha256,
            name=name,
            expected_manifest_sha256=self.registry.resolve(self.catalog, name).manifest_sha256,
        )

    def resource(self, arguments: BaseModel) -> BaseModel:
        """把名称与路径补齐成`SkillResourceReadInput`；路径不合规时按`skill_resource_path_denied`失败。

        Args:
            arguments: 已校验的`SkillResourceToolInput`入参。

        Returns:
            绑定冻结目录摘要、清单摘要与资源路径的完整读取请求。

        Raises:
            KernelError: 名称解析失败时为`SkillRegistry.resolve`的错误码；路径不是规范相对路径时
                为`skill_resource_path_denied`。
        """
        parsed = cast(SkillResourceToolInput, arguments)
        manifest = self.registry.resolve(self.catalog, parsed.name)
        try:
            return SkillResourceReadInput(
                catalog_sha256=self.catalog.catalog_sha256,
                name=parsed.name,
                expected_manifest_sha256=manifest.manifest_sha256,
                path=parsed.path,
            )
        except ValidationError:
            raise KernelError("skill_resource_path_denied", "Skill资源路径无效") from None


def _agent_tool(
    requests: _NamedSkillRequests,
    guard: SecretLeakGuard,
    descriptor: ToolDescriptor,
    model: type[BaseModel],
    operation: str,
    complete_request: Callable[[BaseModel], BaseModel],
) -> TrustedActionDefinition:
    """为一项模型工具构造Trusted Action定义；Binding取模型工具描述的版本与指纹。

    Args:
        requests: 按冻结目录补齐请求、并给出规划资源的对象。
        guard: 输出返回前的Secret泄露检查。
        descriptor: 展示给模型的工具描述；Binding的版本、指纹与入参Schema摘要都取自它。
        model: 模型入参的模型类，`SkillLoadToolInput`或`SkillResourceToolInput`。
        operation: 执行器的操作，`load`或`read_resource`。
        complete_request: 把模型入参补齐为完整请求的函数。

    Returns:
        只读、低风险、不可恢复的Action定义，来源是`skill`、来源标识是目录标识。
    """
    binding = build_trusted_tool_binding(
        source="skill",
        source_id=requests.catalog.catalog_id,
        tool=descriptor.name,
        tool_version=descriptor.version,
        tool_fingerprint=tool_fingerprint(descriptor),
        input_schema_sha256=canonical_digest(descriptor.input_schema),
        effect_class=EffectClass.READ_ONLY,
        risk_level=RiskLevel.LOW,
        recovery_mode="none",
        executor_id=f"skill.{operation}",
    )
    executor = _SkillExecutor(requests.registry, operation, guard, complete_request)
    return TrustedActionDefinition(binding, model, requests.resolve, executor)


def _agent_descriptor(name: str, description: str, model: type[BaseModel]) -> ToolDescriptor:
    """构造一项只读、低风险、无需审批、可并行调用的模型工具描述。

    Args:
        name: 工具名。
        description: 发给模型的英文工具描述。
        model: 入参模型类，描述的`input_schema`由它生成。

    Returns:
        版本为`SKILL_AGENT_TOOL_VERSION`、不要求幂等键、不支持对账的工具描述。
    """
    return ToolDescriptor(
        name=name,
        version=SKILL_AGENT_TOOL_VERSION,
        description=description,
        input_schema=model.model_json_schema(),
        effect_class=EffectClass.READ_ONLY,
        risk_level=RiskLevel.LOW,
        requires_idempotency=False,
        requires_approval=False,
        supports_reconciliation=False,
        supports_parallel_calls=True,
    )


def build_skill_agent_tools(
    registry: SkillRegistry,
    catalog: SkillCatalogSnapshot,
    *,
    protected_secret_values: tuple[bytes, ...] = (),
) -> SkillAgentTools:
    """为冻结目录构造模型工具，工具合同不随目录内容变化。

    Args:
        registry: 读取Skill的运行时。
        catalog: 已由`registry`保存的目录快照；本次会话内的名称都按它解析。
        protected_secret_values: 不得出现在输出里的秘密值，每项是Secret明文的精确字节；
            为空元组（默认）时不做泄露检查。

    Returns:
        两项模型工具描述与对应的两项Action定义。

    Raises:
        KernelError: `skill_catalog_mismatch`——`catalog`与存储里同摘要的快照不同。
    """

    checked = SkillCatalogSnapshot.model_validate_json(catalog.model_dump_json())
    if registry.catalog(digest=checked.catalog_sha256) != checked:
        raise KernelError("skill_catalog_mismatch", "Skill Action目录与运行时不一致")
    guard = SecretLeakGuard(tuple(bytes(value) for value in protected_secret_values))
    requests = _NamedSkillRequests(registry, checked)
    load = _agent_descriptor(
        SKILL_LOAD_TOOL,
        "Load the full instructions of an installed skill by name.",
        SkillLoadToolInput,
    )
    resource = _agent_descriptor(
        SKILL_RESOURCE_TOOL,
        "Read one text file listed in the resources of a loaded skill.",
        SkillResourceToolInput,
    )
    return SkillAgentTools(
        descriptors=(load, resource),
        definitions=(
            _agent_tool(requests, guard, load, SkillLoadToolInput, "load", requests.load),
            _agent_tool(
                requests,
                guard,
                resource,
                SkillResourceToolInput,
                "read_resource",
                requests.resource,
            ),
        ),
    )


class SkillActionGateway:
    """向模型公开目录摘要，并且只经Skill ExtensionActionPort读取正文。

    面向自己持有完整请求（含摘要）的宿主调用方：宿主先用`build_skill_action_definitions`按同一
    目录注册两项Action，再用Router签发的Skill来源端口创建本对象。端口没有审批入口。
    """

    def __init__(self, catalog: SkillCatalogSnapshot, port: ExtensionActionPort) -> None:
        """绑定一份目录与Port，并确认两项Skill Action都已按这份目录注册。

        Args:
            catalog: 要公开的目录快照；保存深拷贝。
            port: Router为Skill来源签发的扩展端口，来源标识应等于目录标识。

        Raises:
            KernelError: `skill_action_not_trusted`（Port里没有唯一的可信Binding）、
                `skill_catalog_changed`（Binding不是按这份目录的摘要注册的）。
        """
        self._catalog = SkillCatalogSnapshot.model_validate_json(catalog.model_dump_json())
        self._port = port
        for tool in (SKILL_LOAD_TOOL, SKILL_RESOURCE_TOOL):
            self._binding(tool)

    def skills(self) -> tuple[SkillManifestSnapshot, ...]:
        """目录里全部Skill的清单（深拷贝）；只有元数据，没有正文。

        Returns:
            按限定名称升序的清单元组；目录为空时为空元组。
        """
        return tuple(item.model_copy(deep=True) for item in self._catalog.skills)

    @property
    def catalog(self) -> SkillCatalogSnapshot:
        """本Gateway绑定的目录快照（深拷贝）。"""
        return self._catalog.model_copy(deep=True)

    def plan_load(
        self,
        *,
        invocation_id: UUID,
        name: str,
        expected_manifest_sha256: str,
    ) -> ActionRouteSnapshot:
        """为加载一个Skill的正文生成路由计划；请求绑定本目录的摘要与期望的清单摘要。

        Args:
            invocation_id: 本次调用的唯一标识，由调用方生成。
            name: Skill的普通名称或限定名称。
            expected_manifest_sha256: 期望的清单摘要；执行时与目录中解析出的不同则失败。

        Returns:
            Router生成的路由快照。

        Raises:
            KernelError: `skill.load`的Binding不再唯一或不是按本目录注册时，错误码同`_binding`；
                规划失败时为Router的错误码。
        """
        binding = self._binding(SKILL_LOAD_TOOL)
        return self._port.plan(
            invocation_id=invocation_id,
            tool=binding.tool,
            tool_version=binding.tool_version,
            tool_fingerprint=binding.tool_fingerprint,
            arguments={
                "catalog_sha256": self._catalog.catalog_sha256,
                "name": name,
                "expected_manifest_sha256": expected_manifest_sha256,
            },
        )

    def plan_resource(
        self,
        *,
        invocation_id: UUID,
        name: str,
        expected_manifest_sha256: str,
        path: str,
    ) -> ActionRouteSnapshot:
        """为读取一个Skill的资源生成路由计划；`path`相对该Skill所在的目录。

        Args:
            invocation_id: 本次调用的唯一标识，由调用方生成。
            name: Skill的普通名称或限定名称。
            expected_manifest_sha256: 期望的清单摘要。
            path: 资源相对`SKILL.md`所在目录的路径。

        Returns:
            Router生成的路由快照。

        Raises:
            KernelError: Binding核对失败时错误码同`_binding`；规划失败时为Router的错误码。
        """
        binding = self._binding(SKILL_RESOURCE_TOOL)
        return self._port.plan(
            invocation_id=invocation_id,
            tool=binding.tool,
            tool_version=binding.tool_version,
            tool_fingerprint=binding.tool_fingerprint,
            arguments={
                "catalog_sha256": self._catalog.catalog_sha256,
                "name": name,
                "expected_manifest_sha256": expected_manifest_sha256,
                "path": path,
            },
        )

    async def execute(self, plan_id: UUID) -> ActionExecutionOutcome:
        """执行一份已经就绪的计划，返回执行结局。

        Args:
            plan_id: `plan_load`或`plan_resource`返回的计划标识。

        Returns:
            执行结局；读取失败时是`kind="failed"`的结局，而不是异常。

        Raises:
            KernelError: 计划属于其他来源时为`extension_plan_denied`；其余为Router的错误码。
        """
        return await self._port.execute(plan_id)

    def status(self, plan_id: UUID) -> ActionRouteSnapshot:
        """返回计划当前的路由快照。

        Args:
            plan_id: 计划标识。

        Returns:
            Router中该计划的当前快照。
        """
        return self._port.status(plan_id)

    def _binding(self, tool: str) -> TrustedToolBinding:
        """找到该工具唯一的可信Binding，并确认它是按本目录的摘要注册的。

        防止目录重新发现之后，旧Gateway仍按旧摘要调用按新目录注册的Action（或反之）。

        Args:
            tool: 工具名，`SKILL_LOAD_TOOL`或`SKILL_RESOURCE_TOOL`。

        Returns:
            该工具的Binding。

        Raises:
            KernelError: 端口里该工具的Binding不是恰好一个时为`skill_action_not_trusted`；
                Binding的来源标识不是本目录标识、或指纹不等于（操作，目录摘要）的摘要时为
                `skill_catalog_changed`。
        """
        matches = tuple(binding for binding in self._port.bindings() if binding.tool == tool)
        if len(matches) != 1:
            raise KernelError("skill_action_not_trusted", "Skill Action未通过可信宿主绑定")
        binding = matches[0]
        expected = canonical_digest(
            {
                "operation": "load" if tool == SKILL_LOAD_TOOL else "read_resource",
                "catalog": self._catalog.catalog_sha256,
            }
        )
        if binding.source_id != self._catalog.catalog_id or binding.tool_fingerprint != expected:
            raise KernelError("skill_catalog_changed", "Skill Action与目录摘要不一致")
        return binding
