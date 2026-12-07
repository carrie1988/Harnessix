"""执行结论的公开策略：哪些失败码、哪些输出正文可以离开Router进入审计与Tool Result。

执行身份可信不等于返回正文可公开。公开权限只由宿主冻结的Tool绑定决定（`failure_family`）：
产品内置的Patch与Process、MCP、Skill各有固定的失败码表与输出合同；其余一律是`custom`，
失败只能用内核通用码，成功正文必须符合宿主描述里显式声明的公开输出Schema。失败正文只有
Process的失败摘要与MCP Server明确报告的错误结果可以公开。

未登记的失败码被换成通用码，不合合同的正文被丢弃或拒绝；但结论的`kind`与外部身份不变——
内容不合规不改变“效果是否发生”这一事实。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Literal, cast

from pydantic import JsonValue

from harnessix.artifacts.contracts import (
    ARTIFACT_OMISSIONS,
    ARTIFACT_OMITTED_KEY,
    ArtifactRef,
)
from harnessix.domain.cancellation import TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ToolDescriptor
from harnessix.domain.public_output_schema import (
    capture_public_output_schema,
    validate_public_output,
)
from harnessix.execution.contracts import canonical_digest
from harnessix.processes.public_output import PublicProcessOutputSummaryV4
from harnessix.trusted_actions.builtin_success import (
    validate_builtin_success,
    validate_mcp_error_output,
)
from harnessix.trusted_actions.contracts import ActionExecutionOutcome, ActionRoutePlan
from harnessix.trusted_actions.public_errors import PublicActionStage

# 决定公开合同的Tool来源族；由`failure_family`从冻结的绑定判定。
FailureFamily = Literal["custom", "patch", "process", "mcp", "skill"]
# 本模块公开失败策略的版本标识；产品代码不读取它，安全治理证据（`tests/governance/
# test_security_governance_evidence.py`核对的证据包）记录的就是这个值。v3起MCP Server明确报告的
# 错误结果可以随`mcp_tool_error`失败公开（ADR 0127第3版）。
PUBLIC_FAILURE_POLICY_VERSION = "harnessix.public-action-failure/v3"
# 可以携带正文的MCP失败码：Server明确报告了错误（`is_error`为真），正文是它的错误结果。
MCP_ERROR_RESULT_CODE = "mcp_tool_error"

# 任何来源都可以公开的失败码：由Router自身产生，不来自执行器的自由文本。
# 内核生成的分类同样需要在恢复投影时保留；不接受任意error_code前缀。
_COMMON_CODES = frozenset(
    {
        "executor_output_invalid",
        "executor_output_limit",
        "executor_output_timeout",
        "write_output_invalid_unknown",
        "write_output_limit_unknown",
        "write_output_timeout_unknown",
        "reconciliation_output_invalid",
        "reconciliation_output_limit",
        "reconciliation_output_timeout",
        "action_failed",
        "action_effect_unknown",
        "action_manual_intervention",
        "action_failure_output_invalid",
        "executor_timeout",
        "write_effect_timeout_unknown",
        "executor_cancelled",
        "cancelled_write_effect_unknown",
        "executor_error",
        "unexpected_write_error",
        "uncertain_external_effect",
        "reconciliation_timeout",
        "reconciliation_cancelled",
        "reconciliation_error",
        "reconciliation_not_supported",
        "reconciliation_attempts_exhausted",
        "host_interrupted",
        "approval_rejected",
        # 批准后、执行前工作区已变化：没有执行，确定没有效果（ADR 0142）。
        "execution_plan_stale",
    }
)
# Process停止原因到公开失败码的固定映射。
_PROCESS_STOPS = {
    "timeout": "process_timeout",
    "cancelled": "process_cancelled",
    "output_limit": "process_output_limit",
    "input_limit": "process_input_limit",
    "io_error": "process_io_error",
    "closed": "process_closed",
    "cleanup_failed": "process_cleanup_failed",
    "host_lost": "process_host_lost",
    "unknown": "process_state_unknown",
    "launch_failed": "process_launch_failed",
}
# Process来源在执行阶段可公开的失败码：各停止原因的码，加上非零退出、通用失败、输出或状态不可用、
# 预检失败与效果未知。
_PROCESS_CODES = frozenset(
    {
        *_PROCESS_STOPS.values(),
        "process_nonzero_exit",
        "process_failed",
        "process_output_unavailable",
        "process_state_unavailable",
        "process_preflight_failed",
        "process_effect_unknown",
    }
)
# 内置补丁与回滚在执行阶段可公开的失败码：确定未应用、效果未知、旧版本（0.10.0b40及更早）记录的
# 事务当前版本无法复核（ADR 0200）。
_PATCH_EXECUTE = frozenset(
    {"delivery_not_applied", "delivery_effect_unknown", "workspace_patch_recorded_by_old_version"}
)
# 内置补丁与回滚在对账阶段可公开的失败码：执行阶段的码，加上部分生效、计划缺失、来源已变化。
_PATCH_RECONCILE = _PATCH_EXECUTE | frozenset(
    {
        "delivery_partial_effect",
        "delivery_plan_missing",
        "delivery_source_changed",
    }
)
# MCP来源在执行阶段可公开的失败码：Sandbox绑定、连接、目录与Schema变化、超时、结果不合合同与
# Tool自身报错；对账阶段只有`mcp_reconciliation_not_supported`。
_MCP_EXECUTE = frozenset(
    {
        "mcp_sandbox_binding_changed",
        "mcp_connection_closed",
        "mcp_connection_unavailable",
        "mcp_connection_failed",
        "mcp_tool_not_found",
        "mcp_tool_contract_changed",
        "mcp_tool_schema_changed",
        "mcp_catalog_invalid",
        "mcp_catalog_timeout",
        "mcp_tool_timeout",
        "mcp_tool_connection_lost",
        "mcp_input_required_unsupported",
        "mcp_result_invalid",
        "mcp_result_schema_invalid",
        "mcp_result_too_large",
        "mcp_tool_error",
    }
)
# Skill来源（`skill.load`、`skill.read_resource`）在执行阶段可公开的失败码：目录、清单、来源、
# 路径、大小、编码与前置元数据错误，以及Secret脱敏失败；对账阶段只有
# `skill_reconciliation_not_supported`。
_SKILL_EXECUTE = frozenset(
    {
        "skill_catalog_not_found",
        "skill_store_corrupt",
        "skill_catalog_mismatch",
        "skill_name_conflict",
        "skill_not_found",
        "skill_contract_changed",
        "skill_content_changed",
        "skill_source_changed",
        "skill_source_unavailable",
        "skill_content_limit",
        "skill_resource_limit",
        "skill_resource_not_found",
        "skill_resource_path_denied",
        "skill_resource_invalid_utf8",
        "skill_path_denied",
        "skill_read_failed",
        "skill_manifest_invalid",
        "skill_invalid_utf8",
        "skill_frontmatter_missing",
        "skill_frontmatter_limit",
        "skill_frontmatter_invalid",
        "skill_content_empty",
        "secret_redaction_failed",
    }
)
# 各来源族在执行与对账阶段各自允许公开的失败码；custom没有专属码，只能用通用码。
_FAILURE_CODES: dict[FailureFamily, dict[PublicActionStage, frozenset[str]]] = {
    "custom": {"execute": frozenset(), "reconcile": frozenset()},
    "patch": {"execute": _PATCH_EXECUTE, "reconcile": _PATCH_RECONCILE},
    "process": {
        "execute": _PROCESS_CODES,
        "reconcile": _PROCESS_CODES
        | frozenset({"process_not_started", "process_reconciliation_failed"}),
    },
    "mcp": {"execute": _MCP_EXECUTE, "reconcile": frozenset({"mcp_reconciliation_not_supported"})},
    "skill": {
        "execute": _SKILL_EXECUTE,
        "reconcile": frozenset({"skill_reconciliation_not_supported"}),
    },
}
# 失败码未登记时按结论种类换成的通用码。
_FALLBACK_CODES = {
    "failed": "action_failed",
    "unknown": "action_effect_unknown",
    "manual_intervention": "action_manual_intervention",
}


def failure_family(plan: ActionRoutePlan) -> FailureFamily:
    """从宿主已冻结Binding选择合同，不从错误码、正文或模型参数选择公开权限。

    判定规则（先命中者生效）：
    - `patch`：来源`builtin`/`harnessix.product`，(Tool, 执行器)为补丁或回滚的固定配对；
    - `process`：同一来源，执行器与Tool是`product.process-profile.<p>`↔`run_profile.<p>`、
      `product.command-profile.<p>`↔`exec_command.<p>`或`product.host-command.<p>`↔
      `host_command.<p>`，`<p>`为小写字母开头、最长64个字符的Profile名；
    - `mcp`：来源`mcp`且执行器ID为`mcp.`加32位小写十六进制；
    - `skill`：来源`skill`且(Tool, 执行器)为`skill.load`或`skill.read_resource`的同名配对；
    - 其余为`custom`。

    Args:
        plan: Route计划。

    Returns:
        来源族。
    """

    binding = plan.binding
    if binding.source == "builtin" and binding.source_id == "harnessix.product":
        identity = (binding.tool, binding.executor_id)
        if identity in {
            ("apply_patch_batch", "product.workspace-patch"),
            ("rollback_workspace_patch", "product.workspace-patch-rollback"),
        }:
            return "patch"
        # 通用命令有独立身份；仅扩大精确的产品配对，不让任意同前缀工具借用输出合同。
        for executor_prefix, tool_prefix in (
            ("product.process-profile.", "run_profile."),
            ("product.command-profile.", "exec_command."),
            ("product.host-command.", "host_command."),
        ):
            profile = binding.executor_id.removeprefix(executor_prefix)
            if (
                binding.executor_id == f"{executor_prefix}{profile}"
                and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", profile)
                and binding.tool == f"{tool_prefix}{profile}"
            ):
                return "process"
    if binding.source == "mcp" and re.fullmatch(r"mcp\.[0-9a-f]{32}", binding.executor_id):
        return "mcp"
    if binding.source == "skill" and (binding.tool, binding.executor_id) in {
        ("skill.load", "skill.load"),
        ("skill.read_resource", "skill.read_resource"),
    }:
        return "skill"
    return "custom"


def _registered_code(
    plan: ActionRoutePlan, code: str | None, stage: PublicActionStage | None
) -> bool:
    """判断失败码是否在通用码表或该来源族此阶段的码表里；阶段未知时两个阶段的码都接受。

    Args:
        plan: Route计划，决定来源族。
        code: 结论的错误码；None不在任何码表里。
        stage: `execute`、`reconcile`，或None（重投影，两个阶段都接受）。

    Returns:
        已登记时为True。
    """
    return _is_registered(failure_family(plan), code, stage)


def _is_registered(
    family: FailureFamily, code: str | None, stage: PublicActionStage | None
) -> bool:
    """判断失败码是否在通用码表或该来源族此阶段的码表里；阶段未知时两个阶段的码都接受。

    Args:
        family: 来源族。
        code: 错误码；None不在任何码表里。
        stage: `execute`、`reconcile`，或None（两个阶段都接受）。

    Returns:
        已登记时为True。
    """
    policy = _FAILURE_CODES[family]
    allowed = policy[stage] if stage is not None else policy["execute"] | policy["reconcile"]
    return code in _COMMON_CODES or code in allowed


def public_execution_failure_code(family: FailureFamily, code: str | None) -> str:
    """执行阶段一个确定失败对外公开的错误码：已登记的原码，否则为通用码`action_failed`。

    与`normalize_failure_outcome`给`failed`结论取码的规则相同；供不经Router的Skill直接层工具
    （ADR 0210）使用，两层给模型的失败码因此一致。

    Args:
        family: 来源族。
        code: 执行给出的错误码；None表示没有。

    Returns:
        公开错误码。
    """
    if code is not None and _is_registered(family, code, "execute"):
        return code
    return _FALLBACK_CODES["failed"]


def _validate_process_failure(
    plan: ActionRoutePlan,
    outcome: ActionExecutionOutcome,
    output: JsonValue,
) -> None:
    """校验Process失败的输出摘要与结论的失败分类相符；不把校验模型的默认字段写回原JSON。

    对应关系：摘要状态`unknown`↔结论`unknown`或`manual_intervention`、错误码
    `process_state_unknown`；状态`failed`（启动失败）↔`failed`、`process_launch_failed`；其余状态
    ↔`failed`，错误码由停止原因决定（正常退出为`process_nonzero_exit`且退出码不为0，其他停止原因
    查`_PROCESS_STOPS`，未登记的为`process_failed`）。

    Args:
        plan: Route计划。
        outcome: 失败、未知或转人工的结论。
        output: Process输出摘要（不含存档键）。

    Raises:
        ValueError: 摘要与计划身份或失败分类不符。
        pydantic.ValidationError: 输出不符合Process摘要合同（它也是`ValueError`的子类）。
    """

    summary = _process_summary(plan, output)
    if summary.state == "unknown":
        valid = (
            outcome.kind in {"unknown", "manual_intervention"}
            and outcome.error_code == "process_state_unknown"
        )
    elif summary.state == "failed":
        valid = outcome.kind == "failed" and outcome.error_code == "process_launch_failed"
    else:
        expected = (
            _PROCESS_STOPS.get(summary.stop_reason, "process_failed")
            if summary.stop_reason != "exited"
            else "process_nonzero_exit"
        )
        valid = outcome.kind == "failed" and outcome.error_code == expected
        if summary.stop_reason == "exited":
            valid = valid and summary.returncode != 0
    if not valid:
        raise ValueError("失败分类与Process终态事实不匹配")


def normalize_failure_outcome(
    plan: ActionRoutePlan,
    outcome: ActionExecutionOutcome,
    *,
    stage: PublicActionStage | None,
    allow_pending_output: bool = False,
) -> ActionExecutionOutcome:
    """把非成功结论的错误码与附带内容收敛到公开策略允许的范围；成功结论原样返回。

    公开失败码默认拒绝：未登记的码换成该`kind`的通用码。只有两种失败可以带内容：Process的失败
    保留输出与存档摘要，且输出须与失败分类相符；MCP的`mcp_tool_error`失败保留Server的错误结果
    （见`_mcp_failure_output`）。其余来源的失败一律不带输出。内容错误不改变已发生效果的`kind`或
    外部身份。

    Args:
        plan: Route计划；公开权限由它冻结的绑定决定。
        outcome: 执行器或对账给出的结论。
        stage: 结论来自`execute`还是`reconcile`；None表示重投影，两个阶段的码都接受。
        allow_pending_output: 为True时，“只有存档摘要、没有正文”的Process失败保留存档摘要，
            正文稍后由输出Provider重建并校验。

    Returns:
        成功结论原样返回；否则返回副本：错误码为登记过的原码或通用码（`action_failed`、
        `action_effect_unknown`、`action_manual_intervention`），Process失败的附带内容见
        `_process_failure_attachments`，MCP失败的见`_mcp_failure_output`，其余来源的输出与
        存档摘要置为None。
    """

    if outcome.kind == "succeeded":
        return outcome
    fallback_code = _FALLBACK_CODES[outcome.kind]
    is_registered = _registered_code(plan, outcome.error_code, stage)
    code = outcome.error_code if is_registered else fallback_code
    keep_output = False
    keep_artifact = False
    family = failure_family(plan)
    if is_registered and family == "process":
        code, keep_output, keep_artifact = _process_failure_attachments(
            plan, outcome, code, allow_pending_output
        )
    elif is_registered and family == "mcp":
        code, keep_output = _mcp_failure_output(outcome, code)
    return outcome.model_copy(
        update={
            "error_code": code,
            "output": outcome.output if keep_output else None,
            "artifact_sha256": outcome.artifact_sha256 if keep_artifact else None,
        }
    )


def _process_failure_attachments(
    plan: ActionRoutePlan,
    outcome: ActionExecutionOutcome,
    code: str | None,
    allow_pending_output: bool,
) -> tuple[str | None, bool, bool]:
    """决定一个错误码已登记的Process失败能带上哪些附带内容。

    返回(错误码, 是否保留正文, 是否保留存档摘要)，按结论带的内容分四种情况：
    1. 正文与存档摘要都在：正文通过`_validate_process_failure`则两者都保留、错误码不变；
       不通过则两者都丢弃，错误码换成`action_failure_output_invalid`。
    2. 只有存档摘要，且`allow_pending_output`为True：错误码属于Process码表时只保留存档摘要，
       正文稍后由Owner重建再校验；否则两者都不保留，错误码不变。
    3. 只有其中一项（第2种以外）：两者都丢弃，错误码换成`action_failure_output_invalid`。
    4. 两项都没有：错误码不变，没有可保留的内容。

    Args:
        plan: Process来源的Route计划。
        outcome: 非成功结论。
        code: 已确认登记的错误码。
        allow_pending_output: 是否允许只有存档摘要的失败暂时保留存档摘要。

    Returns:
        (错误码, 是否保留正文, 是否保留存档摘要)。
    """
    if outcome.output is not None and outcome.artifact_sha256 is not None:
        try:
            _validate_process_failure(plan, outcome, outcome.output)
        except (ValueError, TypeError):
            return "action_failure_output_invalid", False, False
        return code, True, True
    if outcome.output is None and outcome.artifact_sha256 is not None and allow_pending_output:
        # 恢复必须由Owner重建后再验证，不能把缺少正文当作摘要已经通过。
        return code, False, outcome.error_code in _PROCESS_CODES
    if outcome.output is not None or outcome.artifact_sha256 is not None:
        return "action_failure_output_invalid", False, False
    return code, False, False


def _mcp_failure_output(
    outcome: ActionExecutionOutcome, code: str | None
) -> tuple[str | None, bool]:
    """决定一个错误码已登记的MCP失败能否带上正文；存档摘要一律不保留。

    按`mcp_tool_error`与其他码分两种情况：
    1. `mcp_tool_error`：`failed`、带正文、不带存档摘要，且正文是Server的错误结果
       （`validate_mcp_error_output`）时保留正文；带了正文或存档摘要却不满足这些条件时两者都
       丢弃，错误码换成`action_failure_output_invalid`（给模型的说明写着错误结果在正文里，不能
       只剩这个码）；什么都没带时原样返回（恢复路径只有错误码）。
    2. 其他码：与其余来源相同，保留错误码，丢弃正文。

    Args:
        outcome: MCP来源的非成功结论。
        code: 已确认登记的错误码。

    Returns:
        (错误码, 是否保留正文)。
    """
    has_content = outcome.output is not None or outcome.artifact_sha256 is not None
    if code != MCP_ERROR_RESULT_CODE or not has_content:
        return code, False
    if outcome.kind != "failed" or outcome.output is None or outcome.artifact_sha256 is not None:
        return "action_failure_output_invalid", False
    try:
        validate_mcp_error_output(outcome.output)
    except (ValueError, TypeError):
        return "action_failure_output_invalid", False
    return code, True


def validate_failure_summary(plan: ActionRoutePlan, outcome: ActionExecutionOutcome) -> None:
    """校验将要公开的失败正文仍符合它的来源族与失败分类；用于没有输出Provider的内联投影。

    能带正文的失败只有Process（正文须与失败分类相符）与MCP的`mcp_tool_error`（正文须是Server的
    错误结果）；其他来源或分类带正文一律拒绝。

    Args:
        plan: Route计划。
        outcome: 带正文的非成功结论（正文已换成有界副本）。

    Raises:
        KernelError: `trusted_action_output_mismatch`，正文不属于可公开的失败。
        TurnCancelled: 本轮被取消。
    """
    family = failure_family(plan)
    try:
        if family == "process":
            _validate_process_failure(plan, outcome, outcome.output)
        elif (
            family == "mcp"
            and outcome.kind == "failed"
            and outcome.error_code == MCP_ERROR_RESULT_CODE
        ):
            validate_mcp_error_output(outcome.output)
        else:
            raise ValueError("该来源与分类的失败不公开正文")
    except TurnCancelled:
        raise
    except Exception:
        raise KernelError("trusted_action_output_mismatch", "Action输出与审计终态不匹配") from None


def validate_public_projection(
    plan: ActionRoutePlan,
    outcome: ActionExecutionOutcome,
    projected: JsonValue,
    *,
    expected_output_sha256: str,
    expected_artifact_sha256: str,
    descriptor: ToolDescriptor | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> None:
    """所有Owner投影都绑定双摘要；成功也不能授权追加任意正文。

    存储已满或完整输出太大、检查做不完时以``artifact_omitted``代替``artifact``，二者恰有其一
    （ADR 0163、0174）。

    流程：投影必须是JSON对象；去掉存档键后的摘要部分按结论校验（`_validate_projected_summary`），
    其规范摘要等于审计记录的输出摘要；投影恰好多一个存档键；存档键合法（`_validate_archive_entry`）。

    Args:
        plan: Route计划。
        outcome: 归一后的结论。
        projected: 输出Provider返回、已有界复制的投影。
        expected_output_sha256: 审计事件记录的输出摘要。
        expected_artifact_sha256: 审计事件记录的存档摘要。
        descriptor: 当前Tool描述；`custom`来源的成功摘要以它声明的Schema校验。
        checkpoint: 校验期间的取消与期限检查；None表示不检查。

    Raises:
        KernelError: `trusted_action_output_timeout`校验超时；其余任何不符都是
            `trusted_action_output_mismatch`。
        TurnCancelled: 本轮被取消。
    """

    try:
        if not isinstance(projected, dict):
            raise ValueError
        archive_keys = {"artifact", ARTIFACT_OMITTED_KEY}
        summary = {key: value for key, value in projected.items() if key not in archive_keys}
        _validate_projected_summary(plan, outcome, summary, descriptor, checkpoint)
        # 摘要部分的规范摘要必须等于审计记录的输出摘要；投影在摘要之外正好多一个存档键。
        if (
            canonical_digest(summary) != expected_output_sha256
            or len(projected) != len(summary) + 1
        ):
            raise ValueError
        _validate_archive_entry(projected, expected_artifact_sha256)
    except TurnCancelled:
        raise
    except KernelError as error:
        if error.code == "trusted_action_output_timeout":
            raise KernelError(error.code, "Action输出投影超时") from None
        raise KernelError("trusted_action_output_mismatch", "Action输出与审计终态不匹配") from None
    except Exception:
        raise KernelError("trusted_action_output_mismatch", "Action输出与审计终态不匹配") from None


def _validate_projected_summary(
    plan: ActionRoutePlan,
    outcome: ActionExecutionOutcome,
    summary: dict[str, JsonValue],
    descriptor: ToolDescriptor | None,
    checkpoint: Callable[[], None] | None,
) -> None:
    """按结论校验投影去掉存档键后的摘要部分。

    成功结论按该来源族的成功合同校验（`validate_success_summary`）；失败结论只有Process来源
    可以带正文，且正文须与失败分类相符（`_validate_process_failure`）。

    Args:
        plan: Route计划。
        outcome: 归一后的结论。
        summary: 投影去掉存档键后的部分。
        descriptor: 当前Tool描述。
        checkpoint: 校验期间的取消与期限检查；None表示不检查。

    Raises:
        ValueError: 非Process来源的失败结论带了正文，或摘要与失败分类不符。
        KernelError: 成功摘要不合合同，见`validate_success_summary`。
    """
    if outcome.kind == "succeeded":
        validate_success_summary(plan, summary, descriptor=descriptor, checkpoint=checkpoint)
        return
    if failure_family(plan) != "process":
        raise ValueError
    _validate_process_failure(plan, outcome, summary)


def _validate_archive_entry(projected: dict[str, JsonValue], expected_artifact_sha256: str) -> None:
    """校验投影里的存档键：`artifact_omitted`须是登记过的未存档原因，否则`artifact`须是摘要相符的引用。

    Args:
        projected: 投影对象，调用方已确认它恰好有一个存档键。
        expected_artifact_sha256: 审计事件记录的存档摘要。

    Raises:
        ValueError: 未存档原因未登记，或Artifact引用的摘要不等于`expected_artifact_sha256`。
        pydantic.ValidationError: `artifact`不是合法的Artifact引用。
    """
    if ARTIFACT_OMITTED_KEY in projected:
        if projected[ARTIFACT_OMITTED_KEY] not in ARTIFACT_OMISSIONS:
            raise ValueError
        return
    # AwareDatetime在严格JSON模式验证；其他字段仍禁止强制类型转换。
    reference = ArtifactRef.model_validate_json(json.dumps(projected["artifact"]))
    if reference.sha256 != expected_artifact_sha256:
        raise ValueError


def public_success_schema(
    plan: ActionRoutePlan, descriptor: ToolDescriptor | None
) -> dict[str, JsonValue] | None:
    """custom公开授权必须来自与冻结Binding精确匹配的宿主描述。

    描述必须声明公开输出Schema，名称、版本与绑定相同，且整个描述的规范摘要等于绑定的
    `tool_fingerprint`；Schema先经`capture_public_output_schema`限制后再计算描述摘要。

    Args:
        plan: Route计划。
        descriptor: 当前Tool描述；None表示没有描述。

    Returns:
        `custom`来源时为受限复制的公开输出Schema；其他来源族为None（它们使用固定合同）。

    Raises:
        KernelError: `trusted_action_output_mismatch`，`custom`来源没有与绑定精确匹配的描述
            或Schema。
        TurnCancelled: 本轮被取消。
    """

    if failure_family(plan) != "custom":
        return None
    binding = plan.binding
    try:
        if descriptor is None or descriptor.public_output_schema is None:
            raise ValueError
        # 先限制新增Schema，再计算完整描述Hash，避免新字段先进入序列化。
        schema = capture_public_output_schema(descriptor.public_output_schema)
        if (
            descriptor.name != binding.tool
            or descriptor.version != binding.tool_version
            or canonical_digest(descriptor.model_dump(mode="json")) != binding.tool_fingerprint
        ):
            raise ValueError
        return schema
    except TurnCancelled:
        raise
    except Exception:
        raise KernelError(
            "trusted_action_output_mismatch", "Action输出缺少匹配的公开合同"
        ) from None


def validate_success_summary(
    plan: ActionRoutePlan,
    output: JsonValue,
    *,
    descriptor: ToolDescriptor | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> None:
    """校验成功正文符合该来源族的公开合同；正式来源不可被扩展Schema放宽，custom无合同则拒绝。

    Args:
        plan: Route计划。
        output: 成功正文（或投影去掉存档键后的部分）。
        descriptor: 当前Tool描述，只用于`custom`来源。
        checkpoint: 校验期间的取消与期限检查；None表示不检查。

    Raises:
        KernelError: `trusted_action_output_timeout`校验超时；其余任何不符都是
            `trusted_action_output_mismatch`。
        TurnCancelled: 本轮被取消。
    """

    family = failure_family(plan)
    try:
        if family == "process":
            _validate_process_success(plan, output)
        elif family in {"patch", "mcp", "skill"}:
            validate_builtin_success(plan, cast(Literal["patch", "mcp", "skill"], family), output)
        else:
            schema = public_success_schema(plan, descriptor)
            assert schema is not None
            validate_public_output(schema, output, checkpoint=checkpoint)
    except TurnCancelled:
        raise
    except KernelError as error:
        if error.code == "trusted_action_output_timeout":
            raise KernelError(error.code, "Action输出投影超时") from None
        raise KernelError("trusted_action_output_mismatch", "Action输出与审计终态不匹配") from None
    except Exception:
        raise KernelError("trusted_action_output_mismatch", "Action输出与审计终态不匹配") from None


def _validate_process_success(plan: ActionRoutePlan, output: JsonValue) -> None:
    """Process成功要求正常退出且退出码为零。

    Args:
        plan: Process来源的Route计划。
        output: 成功正文。

    Raises:
        ValueError: 摘要与计划身份不符，或不是正常退出且退出码为0。
    """

    summary = _process_summary(plan, output)
    if summary.state != "exited" or summary.stop_reason != "exited" or summary.returncode != 0:
        raise ValueError("成功Process摘要与计划或终态不匹配")


def _process_summary(plan: ActionRoutePlan, output: JsonValue) -> PublicProcessOutputSummaryV4:
    """按v4的Process摘要合同解码，并核对摘要属于本次计划；成功与失败共用。

    0.10.0b1之前写过的v1～v3公开输出不再接受（ADR 0200），`version`不是`trusted-process-output/v4`
    时合同校验失败。

    不把解码出的对象写回原JSON：审计摘要按原JSON计算。身份核对：参数里给了`profile`时须等于
    摘要的Profile；摘要的`process_id`等于计划ID；(Tool, 执行器)是摘要Profile对应的三种产品配对之一。

    Args:
        plan: Process来源的Route计划。
        output: Process输出摘要，必须是v4。

    Returns:
        解码出的摘要对象。

    Raises:
        ValueError: 摘要与计划身份不符。
        pydantic.ValidationError: 不符合v4合同（包括`version`不是v4）。
    """

    summary = PublicProcessOutputSummaryV4.model_validate(output)
    # Profile由工具名与执行器绑定确定：参数可以省略，传入时必须与摘要一致。
    supplied = plan.invocation.arguments.get("profile")
    if (
        (supplied is not None and supplied != summary.profile)
        or summary.process_id != str(plan.execution.plan_id)
        or (plan.binding.tool, plan.binding.executor_id)
        not in {
            (f"run_profile.{summary.profile}", f"product.process-profile.{summary.profile}"),
            (f"exec_command.{summary.profile}", f"product.command-profile.{summary.profile}"),
            (f"host_command.{summary.profile}", f"product.host-command.{summary.profile}"),
        }
    ):
        raise ValueError("Process摘要与计划身份不匹配")
    return summary
