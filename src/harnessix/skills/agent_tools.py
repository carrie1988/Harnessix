"""模型调用的两项Skill工具：经工具网关的直接层执行（ADR 0210）。

模型只给名称（与资源路径），宿主按本次会话冻结的目录补齐目录与清单摘要后读取。两项工具都只读、
没有副作用，内核在调用的执行范围内直接执行：不建计划、不写Action审计，可以与其他只读调用并行。

模型看到的结果与挪层之前（受管层，0.10.0b65及以前）逐字节相同：参数按Trusted Action规划的同一
规则检查（`decode_model_arguments`），失败码按Skill来源族的公开码表收敛
（`public_execution_failure_code`），失败说明取本模块的说明表，没有登记的码用受管层的通用说明。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import cast

from pydantic import BaseModel, Field, JsonValue, ValidationError

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import AgentFailure, KernelError
from harnessix.domain.models import EffectClass, RiskLevel, ToolDescriptor
from harnessix.execution.contracts import ExecutionContract
from harnessix.secrets.guard import SecretLeakGuard
from harnessix.skills.actions import SKILL_LOAD_TOOL, SKILL_RESOURCE_TOOL
from harnessix.skills.contracts import SkillCatalogSnapshot, SkillLoadInput, SkillResourceReadInput
from harnessix.skills.runtime import SkillRegistry
from harnessix.thread.execution_scope import ToolExecutionScope
from harnessix.thread.models import ToolCallContent, ToolResultContent
from harnessix.trusted_actions.planning import decode_model_arguments, decode_model_input
from harnessix.trusted_actions.public_errors import execute_exception_outcome
from harnessix.trusted_actions.public_outcomes import public_execution_failure_code

# 模型工具的版本，固定为`1`：模型工具合同与目录内容无关，编辑Skill后，未完成的Turn仍能恢复。
SKILL_AGENT_TOOL_VERSION = "1"

# 参数检查给出的这两个码作为这次调用的失败结果交给模型改正（与内核对受管层准备失败的处理相同）；
# 参数检查的其他错误码失败关闭，原样抛出。
_ARGUMENT_FAILURES = frozenset({"raw_secret_rejected", "tool_invalid_arguments"})

# 读取失败时写给模型的说明，结构为“发现了什么；下一步怎么做”（ADR 0129的写法，与Skill清单的英文
# 导言一致）。没有登记的失败码用`_GENERIC_FAILURE_MESSAGE`。用户界面不显示这些英文，
# 按错误码另有中文原因（`product_ui/tool_summary._ERRORS`）。
# 说明会留在对话历史里，重新启动后继续这段对话的模型也会读到，而它看不出Harnessix已经重启过。
# 所以说明只讲“重启之前”的情况，不写“不要重试”这类无条件的禁止：2026-12-06的Windows复测里，
# 用户重启后明确要求重新读取，模型仍按旧说明拒绝调用。
_FAILURE_MESSAGES = {
    "skill_not_found": (
        "No installed skill has this name. Use a name exactly as it appears in the installed "
        "skills list. A skill added after Harnessix started appears in that list only after "
        "Harnessix is restarted."
    ),
    "skill_name_conflict": (
        "More than one installed skill has this name; they are listed with a user/ or workspace/ "
        "prefix. If the user has not said which one to use, ask the user to choose and wait for "
        "the answer, then call again with the chosen name (for example user/<name> or "
        "workspace/<name>)."
    ),
    "skill_content_changed": (
        "The skill file was modified on disk after Harnessix started, so its new content cannot "
        "be loaded until Harnessix is restarted; calling again before a restart gives the same "
        "result. Tell the user to restart Harnessix. After a restart, skill.load returns the new "
        "content."
    ),
    "skill_resource_not_found": (
        "This skill has no such resource file, or the file is not offered to the agent. Use a "
        "path from the resources list returned by skill.load."
    ),
    "skill_resource_path_denied": (
        "This path cannot be read as a skill resource: credential-like files and paths outside "
        "the skill directory are never offered. Use a path from the resources list returned by "
        "skill.load."
    ),
    "skill_resource_limit": (
        "The resource file is larger than 64 KiB, or the skill has more than 64 resource files, "
        "so it cannot be read with skill.read_resource."
    ),
    "skill_resource_invalid_utf8": (
        "The resource file is not UTF-8 text, so it cannot be read with skill.read_resource."
    ),
}
# 没有专门说明的失败（意外异常、未登记的错误码，以及来源不可用、文件过大等少见情况）给模型的通用说明
# （ADR 0210第2版）。0.10.0b65及以前沿用受管层那句“Trusted Action未成功；详细事实请查询审计记录”，
# 而Skill读取不写审计记录，模型也没有查询审计的工具。
_GENERIC_FAILURE_MESSAGE = (
    "The skill could not be read, and nothing else was affected. Continue without it; if the "
    "task needs this skill, tell the user that it could not be loaded."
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
class _NamedSkillRequests:
    """按冻结目录把模型只给名称的入参补齐为完整请求，再经`SkillRegistry`读取。

    Attributes:
        registry: 用来按名称解析清单并读取的运行时。
        catalog: 本次会话冻结的目录快照；全部名称都按它解析，目录在会话中途重新发现也不影响。
    """

    registry: SkillRegistry
    catalog: SkillCatalogSnapshot

    def load(self, arguments: BaseModel) -> BaseModel:
        """补齐成`SkillLoadInput`并读取Skill正文（访问审计由运行时记录）。

        Args:
            arguments: 已校验的`SkillLoadToolInput`入参。

        Returns:
            Skill正文与资源列表（`SkillContent`）。

        Raises:
            KernelError: 名称解析与读取的错误码，如`skill_not_found`、`skill_name_conflict`、
                `skill_content_changed`。
        """
        name = cast(SkillLoadToolInput, arguments).name
        request = SkillLoadInput(
            catalog_sha256=self.catalog.catalog_sha256,
            name=name,
            expected_manifest_sha256=self.registry.resolve(self.catalog, name).manifest_sha256,
        )
        return self.registry.load(request)

    def resource(self, arguments: BaseModel) -> BaseModel:
        """补齐成`SkillResourceReadInput`并读取一个资源文件；路径不合规时按`skill_resource_path_denied`失败。

        Args:
            arguments: 已校验的`SkillResourceToolInput`入参。

        Returns:
            资源文件的内容（`SkillResourceContent`）。

        Raises:
            KernelError: 名称解析失败时为`SkillRegistry.resolve`的错误码；路径不是规范相对路径时
                为`skill_resource_path_denied`；读取的错误码，如`skill_resource_not_found`。
        """
        parsed = cast(SkillResourceToolInput, arguments)
        manifest = self.registry.resolve(self.catalog, parsed.name)
        try:
            request = SkillResourceReadInput(
                catalog_sha256=self.catalog.catalog_sha256,
                name=parsed.name,
                expected_manifest_sha256=manifest.manifest_sha256,
                path=parsed.path,
            )
        except ValidationError:
            raise KernelError("skill_resource_path_denied", "Skill资源路径无效") from None
        return self.registry.read_resource(request)


@dataclass(frozen=True, slots=True)
class _SkillTool:
    """一项Skill模型工具：描述、入参模型与读取函数。

    Attributes:
        descriptor: 展示给模型的工具描述。
        input_model: 模型入参的模型类。
        read: 把已校验的入参补齐为完整请求并读取的函数。
    """

    descriptor: ToolDescriptor
    input_model: type[BaseModel]
    read: Callable[[BaseModel], BaseModel]


class SkillAgentTools:
    """两项Skill模型工具的直接层来源，实现`agent.ports.DirectToolSource`。

    由`build_skill_agent_tools`创建，按本次会话冻结的目录读取；没有自己的可变状态，可以被并行的
    多个调用共用。产品组装把它与编码工具一起交给工具网关的直接层（ADR 0210）。
    """

    def __init__(
        self, registry: SkillRegistry, catalog: SkillCatalogSnapshot, guard: SecretLeakGuard
    ) -> None:
        """按冻结目录准备两项工具：先`skill.load`，后`skill.read_resource`。

        Args:
            registry: 读取Skill的运行时。
            catalog: 已核对与运行时一致的目录快照。
            guard: 输出交给内核之前的Secret泄露检查；保护集合为空时不做任何匹配。
        """
        requests = _NamedSkillRequests(registry, catalog)
        self._guard = guard
        self._tools = {
            tool.descriptor.name: tool
            for tool in (
                _SkillTool(
                    _agent_descriptor(
                        SKILL_LOAD_TOOL,
                        "Load the full instructions of an installed skill by name.",
                        SkillLoadToolInput,
                    ),
                    SkillLoadToolInput,
                    requests.load,
                ),
                _SkillTool(
                    _agent_descriptor(
                        SKILL_RESOURCE_TOOL,
                        "Read one text file listed in the resources of a loaded skill.",
                        SkillResourceToolInput,
                    ),
                    SkillResourceToolInput,
                    requests.resource,
                ),
            )
        }

    def definitions(self) -> tuple[ToolDescriptor, ...]:
        """返回两项工具的描述，先`skill.load`，后`skill.read_resource`。

        Returns:
            工具描述元组。
        """
        return tuple(tool.descriptor for tool in self._tools.values())

    async def execute_scoped(
        self, call: ToolCallContent, scope: ToolExecutionScope, cancel: CancelToken
    ) -> ToolResultContent:
        """在内核建立的执行范围内执行一次Skill调用；读取失败与参数错误都是这次调用的失败结果。

        流程：
        1. 检查取消；核对执行范围就是这次调用；
        2. 按Trusted Action规划的同一规则检查参数（`decode_model_arguments`）：疑似明文凭据字段与
           不合合同的参数成为失败结果，其他错误码原样抛出；
        3. 读取（`_read`）。

        Args:
            call: 内核已持久化、契约已核对的调用（深拷贝）。
            scope: 内核按持久调用建立的执行范围。
            cancel: 本Turn的取消令牌。

        Returns:
            这次调用的结果，`call_id`等于`call.call_id`。

        Raises:
            KernelError: `tool_scope_mismatch`执行范围不是这次调用；`tool_contract_changed`工具不是
                两项Skill工具之一；参数检查的其他错误码（如`action_plan_failed`）。
            TurnCancelled: 本Turn已请求取消。
        """
        cancel.checkpoint()
        scope.validate_call(call)
        tool = self._tools.get(call.tool)
        if tool is None:
            raise KernelError("tool_contract_changed", "调用的工具不是Skill工具")
        try:
            arguments, _normalized = decode_model_arguments(
                call.arguments,
                partial(decode_model_input, tool.input_model),
                lambda: tool.descriptor.input_schema,
            )
        except KernelError as error:
            if error.code not in _ARGUMENT_FAILURES:
                raise
            return ToolResultContent(
                call_id=call.call_id, outcome="failed", error=error.to_failure()
            )
        return self._read(call, tool, arguments)

    def _read(
        self, call: ToolCallContent, tool: _SkillTool, arguments: BaseModel
    ) -> ToolResultContent:
        """读取并检查输出；任何异常都成为这次调用的确定失败（读取没有副作用）。

        失败码：`KernelError`取它的错误码，其他异常按只读执行异常归类（如`executor_error`）；再按
        Skill来源族的公开码表收敛，未登记的为`action_failed`。说明取`_FAILURE_MESSAGES`，没有登记的
        用`_GENERIC_FAILURE_MESSAGE`。

        Args:
            call: 这次调用。
            tool: 被调用的Skill工具。
            arguments: 已校验的模型入参。

        Returns:
            成功时`output`为读取结果的JSON；失败时带公开错误码与说明。
        """
        try:
            value = tool.read(arguments)
            output = cast(JsonValue, value.model_dump(mode="json", warnings="error"))
            self._guard.assert_safe(output)
        except Exception as error:
            raw_code = (
                error.code
                if isinstance(error, KernelError)
                else execute_exception_outcome(error, EffectClass.READ_ONLY)[1]
            )
            code = public_execution_failure_code("skill", raw_code)
            return ToolResultContent(
                call_id=call.call_id,
                outcome="failed",
                error=AgentFailure(
                    code=code, message=_FAILURE_MESSAGES.get(code, _GENERIC_FAILURE_MESSAGE)
                ),
            )
        return ToolResultContent(call_id=call.call_id, outcome="succeeded", output=output)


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
    """为冻结目录构造两项Skill模型工具的直接层来源；工具合同不随目录内容变化。

    Args:
        registry: 读取Skill的运行时。
        catalog: 已由`registry`保存的目录快照；本次会话内的名称都按它解析。
        protected_secret_values: 不得出现在输出里的秘密值，每项是Secret明文的精确字节；
            为空元组（默认）时不做泄露检查。

    Returns:
        两项工具的直接层来源。

    Raises:
        KernelError: `skill_catalog_mismatch`——`catalog`与存储里同摘要的快照不同。
    """
    checked = SkillCatalogSnapshot.model_validate_json(catalog.model_dump_json())
    if registry.catalog(digest=checked.catalog_sha256) != checked:
        raise KernelError("skill_catalog_mismatch", "Skill Action目录与运行时不一致")
    guard = SecretLeakGuard(tuple(bytes(value) for value in protected_secret_values))
    return SkillAgentTools(registry, checked, guard)
