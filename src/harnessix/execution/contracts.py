"""可信执行计划的数据合同：一次工具执行在放行前被冻结的全部事实，以及这些事实之间的一致性校验。

Execution Plan把执行意图、Workspace快照、环境变量摘要、Secret版本、沙箱绑定、策略决定和执行器能力证
据绑在同一个`fingerprint`下；审批检查点再绑定这个指纹。任何一项事实变化，重建出的计划指纹就不同，
原计划与原批准一起失效。

本模块只定义合同与摘要算法：不构建计划（见`planner.py`），不持久化（见`store.py`），也不执行任何动
作。当前写入v2与v3两个代际：非补丁工具写v2，补丁与回滚写v3（定义在`versioned_contracts.py`）。
`ExecutionPlan`、`SandboxBinding`、`ExecutionCapabilityEvidence`是v1合同，v1计划只在0.10.0b1之前写过，
不再构建或保存（ADR 0200）；它们只作为v2合同的基类保留，提供共用字段与校验。
"""

from __future__ import annotations

import hashlib
import json
from typing import Literal, Self
from uuid import UUID, uuid4

from pydantic import ConfigDict, Field, JsonValue, field_validator, model_validator

from harnessix.domain.models import (
    ApprovalOutcome,
    ApprovalRecord,
    ContractModel,
    EffectClass,
    PolicyDecisionKind,
    RiskLevel,
)
from harnessix.tools.contracts import Revision
from harnessix.workspace.contracts import PlatformKind, WorkspaceSnapshot

# 隔离级别由弱到强：host_guarded直接在宿主机上运行，只靠策略与监督约束；host_sandboxed使用操作系统
# 原生沙箱（Seatbelt或bubblewrap）；container_strong在容器内运行。级别与后端的对应关系由
# SandboxBinding校验。
SandboxLevel = Literal["host_guarded", "host_sandboxed", "container_strong"]
# 执行期间的网络模式：none不允许任何网络；full不限制网络。limited（只允许声明的公网目标）与
# restricted（只允许声明的目标，并可显式放行私网地址）是保留取值：没有后端能执行这两种模式，
# 容器运行时遇到即拒绝（ADR 0204），产品的能力证据只声明none或full。计划只记录模式。
NetworkMode = Literal["none", "limited", "restricted", "full"]
# 工具的来源类别：builtin是产品内置，mcp是MCP服务器，skill是Skill，hook是Hook，custom是宿主自定义。
# Trusted Action Router按它和来源标识区分工具命名空间。
ToolSourceKind = Literal["builtin", "mcp", "skill", "hook", "custom"]


def canonical_digest(value: object) -> str:
    """返回`value`规范JSON编码（键排序、无空白、保留非ASCII、拒绝NaN）的SHA-256十六进制摘要。

    本包以及其他包的合同都用它计算指纹和自摘要；编码规则一旦改变，全部已落盘的摘要都会对不上。

    Args:
        value: 只含JSON可表示类型的对象，通常是`model_dump(mode="json")`的结果。

    Returns:
        规范JSON的UTF-8字节的SHA-256，64 位小写十六进制。

    Raises:
        TypeError: `value`含有JSON无法表示的类型。
        ValueError: `value`含有NaN或无穷大。
    """
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


# 本包全部合同的基类：禁止未知字段、不可变、严格类型（不做隐式转换）、拒绝NaN与无穷大。合同一经构造
# 即通过全部校验，之后不会再变。
class ExecutionContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


# 计划里的一个环境变量：只记录名称和值的SHA-256，不保存明文。由`planner.bind_environment`产生；
# 启动进程前，执行方对实际要注入的环境重新计算并与计划逐项比对。
class EnvironmentBinding(ExecutionContract):
    # 变量名：以字母或下划线开头，其余是字母、数字或下划线，1～128 个字符。
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
    # 变量值的UTF-8字节的SHA-256，64 位小写十六进制；只用于等值比较，不提供保密性。
    value_sha256: Revision


# 计划引用的一个Secret：名称、版本，以及注入到子进程时使用的环境变量名`target`。只保存引用，
# Secret明文不进入计划。
class SecretVersionBinding(ExecutionContract):
    # Secret的逻辑名称：以字母开头，其余是字母、数字、`_`、`.`、`-`，1～128 个字符。
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$")
    # Secret Provider给出的版本标识，1～128 个字符；执行前按它核对解析到的是同一版本。
    version: str = Field(min_length=1, max_length=128)
    # 注入到子进程时使用的环境变量名，规则同`EnvironmentBinding.name`。
    target: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


# 计划选定的隔离方式：级别、后端及其版本、网络模式，以及所依据的能力证据摘要。校验保证级别与后端匹
# 配：host_guarded只能是host，host_sandboxed只能是seatbelt或bubblewrap，container_strong只能是
# docker或podman。
class SandboxBinding(ExecutionContract):
    level: SandboxLevel  # 隔离级别，必须在能力证据的`sandbox_levels`里。
    # 后端名：`host`、`seatbelt`、`bubblewrap`、`docker`或`podman`等小写名，1～64 个字符。
    backend: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    # 后端版本文本，1～128 个字符；只进入指纹，本合同不解析它。
    backend_version: str = Field(min_length=1, max_length=128)
    network: NetworkMode  # 网络模式，必须在能力证据的`network_modes`里。
    # 必须等于同一计划中ExecutionCapabilityEvidence.evidence_digest（由ExecutionPlan校验）。
    capability_digest: Revision

    @model_validator(mode="after")
    def level_backend_consistent(self) -> Self:
        """校验隔离级别与后端的固定对应关系。"""
        if self.level == "host_guarded" and self.backend != "host":
            raise ValueError("host_guarded必须使用host后端")
        if self.level == "container_strong" and self.backend not in {"docker", "podman"}:
            raise ValueError("container_strong必须使用受支持容器后端")
        if self.level == "host_sandboxed" and self.backend not in {"seatbelt", "bubblewrap"}:
            raise ValueError("host_sandboxed必须使用Seatbelt或bubblewrap后端")
        return self


# 策略引擎对本次执行的决定：允许、拒绝或需要审批，连同策略版本、命中的策略标识和原因码。
# 由Trusted Action策略产生，`execution_is_approved`据此判断是否还需要审批检查点。
class ExecutionPolicyBinding(ExecutionContract):
    version: str = Field(min_length=1, max_length=128)  # 作出决定的策略版本，1～128 个字符。
    decision: PolicyDecisionKind  # `allow`、`deny`或`require_approval`。
    policy_id: str = Field(min_length=1, max_length=256)  # 命中的策略标识，1～256 个字符。
    # 决定的原因码：小写字母开头，其余是小写字母、数字、`_`、`.`、`-`，1～128 个字符。
    reason_code: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,127}$")


# 要执行的动作本身：哪个来源的哪个工具、工具版本与指纹、规范化后的参数、副作用类别和风险级别。
# 校验保证来源标识与工具版本不是空白，并且非幂等写入或破坏性动作必须带幂等键。
class ExecutionIntent(ExecutionContract):
    # 意图合同版本，固定为`harnessix.execution-intent/v1`。
    spec_version: Literal["harnessix.execution-intent/v1"] = "harnessix.execution-intent/v1"
    source: ToolSourceKind  # 工具来源类别。
    # 来源实例或注册身份（例如MCP服务器标识），1～256 个字符，去掉空白后不能为空。
    source_id: str = Field(min_length=1, max_length=256)
    # 工具规范名称：以字母开头，其余是字母、数字、`_`、`.`、`-`，1～256 个字符。
    tool: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,255}$")
    # 工具合同版本，1～128 个字符，去掉空白后不能为空。
    tool_version: str = Field(min_length=1, max_length=128)
    # 工具Schema与实现绑定的摘要，由工具注册方提供。
    tool_fingerprint: Revision
    # 已按工具Schema规范化的参数，原样进入计划指纹与持久化正文；本包不检查其中是否含敏感值。
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    effect_class: EffectClass  # 副作用类别：只读、幂等写、非幂等写或破坏性。
    risk_level: RiskLevel  # 风险等级：low、medium、high或critical。
    # 幂等键，1～256 个字符；`None`表示没有幂等键，只允许用于只读与幂等写。
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def effect_requirements(self) -> Self:
        """校验来源与版本非空白；非幂等写入和破坏性动作必须带非空白的幂等键。"""
        if not self.source_id.strip() or not self.tool_version.strip():
            raise ValueError("执行意图来源和工具版本不能为空白")
        if self.effect_class in {EffectClass.NON_IDEMPOTENT_WRITE, EffectClass.DESTRUCTIVE}:
            if self.idempotency_key is None:
                raise ValueError("非幂等或破坏性执行意图必须携带幂等键")
        if self.idempotency_key is not None and not self.idempotency_key.strip():
            raise ValueError("执行意图幂等键不能为空白")
        return self


# 执行器在规划时声明的能力：平台、提供方及版本、支持的隔离级别与网络模式、是否支持PTY、后台运行和进
# 程树管理。`evidence_digest`是除自身外全部字段的规范摘要；校验要求两个列表无重复、按字典序排列，
# 并且摘要与内容一致。
class ExecutionCapabilityEvidence(ExecutionContract):
    platform: PlatformKind  # 执行器所在平台，必须与计划的Workspace平台相同。
    # 执行器提供方名称（小写，1～64 个字符），例如进程Owner或容器后端。
    provider: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    provider_version: str = Field(min_length=1, max_length=128)  # 提供方版本文本。
    # 支持的隔离级别，1～3 项，按字典序排列且不重复。
    sandbox_levels: tuple[SandboxLevel, ...] = Field(min_length=1, max_length=3)
    # 支持的网络模式，1～4 项，按字典序排列且不重复。
    network_modes: tuple[NetworkMode, ...] = Field(min_length=1, max_length=4)
    supports_pty: bool  # 是否支持伪终端。
    supports_background: bool  # 是否支持后台生命周期的进程。
    supports_process_tree: bool  # 是否能管理并清理整个进程树。
    # 除本字段外全部字段的规范摘要（`capability_evidence_digest`）。
    evidence_digest: Revision

    @model_validator(mode="after")
    def unique_capabilities(self) -> Self:
        """校验隔离级别与网络模式各自唯一、按字典序排列，并且`evidence_digest`与其余字段一致。"""
        if len(set(self.sandbox_levels)) != len(self.sandbox_levels) or len(
            set(self.network_modes)
        ) != len(self.network_modes):
            raise ValueError("能力证据包含重复值")
        if self.sandbox_levels != tuple(sorted(self.sandbox_levels)) or self.network_modes != tuple(
            sorted(self.network_modes)
        ):
            raise ValueError("能力证据必须按规范顺序排列")
        if self.evidence_digest != capability_evidence_digest(self):
            raise ValueError("能力证据摘要不一致")
        return self


# v1执行计划：把意图、Workspace快照、环境、Secret、沙箱、策略和能力证据冻结在一个指纹下。v1计划不再
# 构建或保存（ADR 0200）；本类作为`ExecutionPlanV2`的基类保留，下面的字段与校验由各代际共用。
#
# 校验保证：环境变量名与Secret注入目标各自唯一、按平台规则排序（Windows不区分大小写），
# 两者互不重名；沙箱级别和网络模式在能力证据范围内，沙箱绑定的正是这份能力证据；Workspace与执行器平
# 台相同；`fingerprint`等于除自身外全部字段的规范摘要。
class ExecutionPlan(ExecutionContract):
    # 计划合同版本，v1固定为`harnessix.execution-plan/v1`。
    spec_version: Literal["harnessix.execution-plan/v1"] = "harnessix.execution-plan/v1"
    # 计划标识，持久化主键与审批检查点的关联键；省略时随机生成UUIDv4。
    plan_id: UUID = Field(default_factory=uuid4)
    intent: ExecutionIntent  # 要执行的动作。
    workspace: WorkspaceSnapshot  # 规划时冻结的Workspace快照，执行前重新核对。
    # 普通环境变量的名称与值摘要，最多 128 项，按平台规则排序且唯一。
    environment: tuple[EnvironmentBinding, ...] = Field(default=(), max_length=128)
    # 引用的Secret版本，最多 32 项，按`(名称, 注入目标)`排序，注入目标唯一。
    secrets: tuple[SecretVersionBinding, ...] = Field(default=(), max_length=32)
    sandbox: SandboxBinding  # 选定的隔离方式。
    policy: ExecutionPolicyBinding  # 策略决定。
    capabilities: ExecutionCapabilityEvidence  # 执行器能力证据。
    # 除本字段外全部字段的规范摘要，见execution_plan_fingerprint；审批检查点绑定的就是它。
    fingerprint: Revision

    @field_validator("environment")
    @classmethod
    def unique_environment(
        cls, value: tuple[EnvironmentBinding, ...]
    ) -> tuple[EnvironmentBinding, ...]:
        """校验环境绑定的变量名不重复（按字面比较）。"""
        names = [item.name for item in value]
        if len(set(names)) != len(names):
            raise ValueError("环境绑定必须唯一")
        return value

    @field_validator("secrets")
    @classmethod
    def unique_secrets(
        cls, value: tuple[SecretVersionBinding, ...]
    ) -> tuple[SecretVersionBinding, ...]:
        """校验同一Secret不会两次注入到同一目标。"""
        keys = [(item.name, item.target) for item in value]
        if len(set(keys)) != len(keys):
            raise ValueError("Secret绑定必须唯一")
        return value

    @model_validator(mode="after")
    def complete_binding(self) -> Self:
        """校验计划各部分互相绑定并且指纹正确；逐项条件见类上方的说明。

        检查按固定顺序进行，第一项不满足的检查决定错误消息：环境与Secret绑定的平台排序与唯一性
        （`_require_platform_ordered_bindings`）；沙箱绑定在能力证据范围内
        （`_require_sandbox_within_capabilities`）；Workspace与执行器平台相同；指纹正确。
        """
        _require_platform_ordered_bindings(self.workspace.platform, self.environment, self.secrets)
        _require_sandbox_within_capabilities(self.sandbox, self.capabilities)
        if self.workspace.platform != self.capabilities.platform:
            raise ValueError("Workspace与执行器平台不一致")
        if self.fingerprint != execution_plan_fingerprint(self):
            raise ValueError("ExecutionPlan指纹不一致")
        return self


def normalize_variable_name(name: str, platform: PlatformKind) -> str:
    """返回环境变量名（或Secret注入目标）在`platform`上的比较形式。

    Windows的环境变量名不区分大小写，返回`casefold`后的名字；POSIX平台区分大小写，原样返回。
    排序与查重都按这个形式进行，所以在Windows上仅大小写不同的两个名字视为同一个变量。

    Args:
        name: 环境变量名或Secret注入目标。
        platform: 目标平台，`windows`或`posix`。

    Returns:
        Windows上是`name.casefold()`，其他平台是`name`本身。
    """
    return name.casefold() if platform == "windows" else name


def _require_platform_ordered_bindings(
    platform: PlatformKind,
    environment: tuple[EnvironmentBinding, ...],
    secrets: tuple[SecretVersionBinding, ...],
) -> None:
    """要求环境与Secret绑定按平台规则排序、各自唯一，并且互不重名。

    名字都先经`normalize_variable_name`转成比较形式。规则依次是：环境变量名升序且不重复；
    Secret绑定按`(名称, 注入目标)`升序，注入目标不重复；没有一个环境变量名同时是Secret的注入
    目标，否则同一个变量会被两次赋值。

    Args:
        platform: 计划的Workspace平台，决定名字的比较形式。
        environment: 计划里的普通环境绑定。
        secrets: 计划里的Secret绑定。

    Raises:
        ValueError: 违反上述任一条规则；按规则顺序报告第一条。
    """
    environment_names = [normalize_variable_name(item.name, platform) for item in environment]
    secret_keys = [(item.name, normalize_variable_name(item.target, platform)) for item in secrets]
    secret_targets = [target for _, target in secret_keys]
    is_environment_ordered = environment_names == sorted(environment_names)
    if not is_environment_ordered or len(set(environment_names)) != len(environment_names):
        raise ValueError("环境绑定不符合平台排序或唯一性")
    if secret_keys != sorted(secret_keys) or len(set(secret_targets)) != len(secret_targets):
        raise ValueError("Secret绑定不符合平台排序或目标唯一性")
    if set(environment_names) & set(secret_targets):
        raise ValueError("环境变量与Secret注入目标冲突")


def _require_sandbox_within_capabilities(
    sandbox: SandboxBinding, capabilities: ExecutionCapabilityEvidence
) -> None:
    """要求沙箱绑定选用的级别与网络模式都在能力证据范围内，并且绑定的正是这份能力证据。

    Args:
        sandbox: 计划里的沙箱绑定。
        capabilities: 计划里的能力证据。

    Raises:
        ValueError: 级别超出能力、网络模式超出能力，或沙箱绑定的能力摘要不是这份证据的摘要。
    """
    if sandbox.level not in capabilities.sandbox_levels:
        raise ValueError("Sandbox级别超出执行器能力")
    if sandbox.network not in capabilities.network_modes:
        raise ValueError("网络模式超出执行器能力")
    if sandbox.capability_digest != capabilities.evidence_digest:
        raise ValueError("Sandbox未绑定当前能力证据")


# v2沙箱绑定：在v1之上增加`profile_digest`，即具体沙箱配置（容器Profile、原生沙箱策略等，
# 由装配方决定）的摘要，使配置变化也会改变计划指纹。
class SandboxBindingV2(SandboxBinding):
    profile_digest: Revision


# v2能力证据：在v1之上增加`provider_evidence_digest`，即提供方自己的探测结果（例如容器引擎探测、
# 进程Owner能力）的摘要。执行方启动前把它与当前探测结果比对，不一致则拒绝执行。
class ExecutionCapabilityEvidenceV2(ExecutionCapabilityEvidence):
    # 能力证据合同版本，固定为`harnessix.execution-capability/v2`；进入`evidence_digest`。
    spec_version: Literal["harnessix.execution-capability/v2"] = "harnessix.execution-capability/v2"
    provider_evidence_digest: Revision


# v2执行计划：字段与v1相同，但沙箱绑定和能力证据必须是v2代际；v1的全部校验照常生效。
class ExecutionPlanV2(ExecutionPlan):
    # 计划合同版本，v2固定为`harnessix.execution-plan/v2`。
    spec_version: Literal["harnessix.execution-plan/v2"] = "harnessix.execution-plan/v2"  # type: ignore[assignment]
    sandbox: SandboxBindingV2  # v2沙箱绑定，多出`profile_digest`。
    capabilities: ExecutionCapabilityEvidenceV2  # v2能力证据，多出`provider_evidence_digest`。


# 对一份需要审批的计划所作的决定（批准或拒绝）。由Trusted Action路由在收到用户决定后产生并写入
# `store`；每个计划至多一条，写入后不可更改。校验保证审批记录里的请求指纹就是计划指纹，
# 并且决定人不是空白。
class ExecutionApprovalCheckpoint(ExecutionContract):
    # 检查点合同版本，固定为`harnessix.execution-approval/v1`。
    spec_version: Literal["harnessix.execution-approval/v1"] = "harnessix.execution-approval/v1"
    plan_id: UUID  # 被审批计划的标识。
    plan_fingerprint: Revision  # 被审批计划的指纹；计划任一事实变化后不再相等。
    # 审批记录：批准或拒绝、决定人、可选理由、请求指纹与决定时间。
    decision: ApprovalRecord

    @model_validator(mode="after")
    def decision_matches_plan(self) -> Self:
        """校验审批记录绑定的请求指纹等于`plan_fingerprint`，并且决定人非空白。"""
        if (
            self.decision.request_fingerprint != self.plan_fingerprint
            or not self.decision.actor.strip()
        ):
            raise ValueError("执行批准没有绑定完整计划")
        return self


def execution_plan_fingerprint(plan: ExecutionPlan) -> str:
    """计算计划的指纹：除`fingerprint`外全部字段按JSON模式导出后的规范摘要。

    各代际计划共用这一算法；`spec_version`等新增字段随导出进入摘要，所以不同代际的同内容
    计划指纹不同。

    Args:
        plan: 任一代际的计划；可以是`model_construct`构造、尚未填入正确指纹的对象。

    Returns:
        64 位小写十六进制的规范摘要。

    Raises:
        pydantic_core.PydanticSerializationError: 导出时出现序列化警告（`warnings="error"`）。
    """
    return canonical_digest(plan.model_dump(mode="json", exclude={"fingerprint"}, warnings="error"))


def capability_evidence_digest(evidence: ExecutionCapabilityEvidence) -> str:
    """计算能力证据的自摘要：除`evidence_digest`外全部字段按JSON模式导出后的规范摘要。

    Args:
        evidence: v1或v2能力证据；v2的`spec_version`与`provider_evidence_digest`一并进入摘要。

    Returns:
        64 位小写十六进制的规范摘要。
    """
    return canonical_digest(
        evidence.model_dump(mode="json", exclude={"evidence_digest"}, warnings="error")
    )


def execution_is_approved(
    plan: ExecutionPlan | ExecutionPlanV2, checkpoint: ExecutionApprovalCheckpoint | None
) -> bool:
    """判断一份计划此刻是否可以执行。

    策略为拒绝时永远不可执行；策略为允许时必须没有审批检查点（多出来的检查点视为不一致）；
    策略为需要审批时，检查点必须存在、绑定本计划的标识与指纹，并且结果是批准。

    Args:
        plan: 待执行的计划。
        checkpoint: 该计划已记录的审批检查点；没有则为`None`。

    Returns:
        可以执行时为`True`。本函数只做判断，不读写存储，也不抛出异常。
    """
    if plan.policy.decision is PolicyDecisionKind.DENY:
        return False
    if plan.policy.decision is PolicyDecisionKind.ALLOW:
        return checkpoint is None
    return bool(
        checkpoint is not None
        and checkpoint.plan_id == plan.plan_id
        and checkpoint.plan_fingerprint == plan.fingerprint
        and checkpoint.decision.outcome is ApprovalOutcome.APPROVED
    )
