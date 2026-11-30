"""固定Profile的实际检查观测；前置参数拒绝与执行证据缺失分别处理。"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from harnessix.domain.digests import digest
from harnessix.domain.errors import KernelError
from harnessix.product_config.process_action import decode_run_profile
from harnessix.thread.models import (
    ItemStatus,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
)
from harnessix_evals.contracts import EvalTestObservation
from harnessix_evals.task_pack_contracts import CodingEvalTaskPackCase


def _input_rejected(
    call: ToolCallContent,
    result: ToolResultContent,
    case: CodingEvalTaskPackCase,
    approved_calls: set[UUID],
) -> bool:
    """判断一次固定 Profile 调用是否属于可以忽略的前置参数错误。

    只识别正式Decoder也拒绝、无审批和无任何效果的前置参数错误。这类调用没有执行任何检查，
    不计入观测；其余失败都必须有可信终态，否则调用方以`eval_baseline_invalid`拒绝。

    流程：
    1. 工具结果必须是`failed`，错误码为`tool_invalid_arguments`，没有输出，调用没有进入过
       Trusted Action 审批，且没有 Action、补丁、Process、Trusted Action 或 Diff Artifact 等任何
       效果记录；任一条件不满足时返回假；
    2. 用产品的`decode_run_profile`按“无选择器”（`none`）策略重新解码调用参数；解码抛
       `ValueError`时返回真，解码成功时返回假。

    Args:
        call: 与结果配对的`run_profile.<profile_id>`工具调用。
        result: 已完成的工具结果。
        case: 当前 Case，提供 Profile ID。
        approved_calls: 出现过 Trusted Action 审批请求的调用 ID 集合。

    Returns:
        两步条件全部满足时返回真，表示可以忽略该结果；否则返回假。
    """
    if (
        result.outcome != "failed"
        or result.error is None
        or result.error.code != "tool_invalid_arguments"
        or result.output is not None
        or call.call_id in approved_calls
        or any(
            effect is not None
            for effect in (
                result.action_id,
                result.patch,
                result.patch_batch,
                result.process,
                result.trusted_action,
                result.diff_artifact,
            )
        )
    ):
        return False
    try:
        decode_run_profile(case.profile_id, "none", call.arguments)
    except ValueError:
        return True
    return False


def _profile_observation(
    result: ToolResultContent,
    profile_id: str,
    phase: Literal["baseline", "final"],
) -> EvalTestObservation | None:
    """把一次固定 Profile 调用的工具结果转换为检查观测。

    只承认可信终态：工具结果为`succeeded`或`failed`，输出是字典且`profile`等于`profile_id`，
    `state`与`stop_reason`都是`exited`，`returncode`是整数。`output_sha256`是 Profile、退出状态、
    退出码、`stdout`、`stderr`与`complete`组成的对象的规范 JSON SHA-256，报告里不保存输出正文。

    Args:
        result: 与`run_profile.<profile_id>`调用配对的已完成工具结果。
        profile_id: Case 绑定的 Profile ID，同时作为观测的检查名。
        phase: 观测阶段：Turn 里第一个有效结果为`baseline`，其后的为`final`。

    Returns:
        可信终态时返回观测，`passed`等于退出码是否为 0，`elapsed_seconds`固定为 0；
        不满足任一条件时返回`None`，由调用方决定如何处理。
    """
    output = result.output
    if not isinstance(output, dict) or output.get("profile") != profile_id:
        return None
    state = output.get("state")
    stop_reason = output.get("stop_reason")
    returncode = output.get("returncode")
    if (
        result.outcome not in {"succeeded", "failed"}
        or state != "exited"
        or stop_reason != "exited"
        or type(returncode) is not int
    ):
        return None
    evidence = {
        "profile": profile_id,
        "state": state,
        "stop_reason": stop_reason,
        "returncode": returncode,
        "stdout": output.get("stdout"),
        "stderr": output.get("stderr"),
        "complete": output.get("complete"),
    }
    return EvalTestObservation(
        check_id=profile_id,
        phase=phase,
        passed=returncode == 0,
        returncode=returncode,
        output_sha256=digest(evidence),
        elapsed_seconds=0,
    )


def profile_observations(
    turn: Turn,
    case: CodingEvalTaskPackCase,
) -> tuple[tuple[EvalTestObservation, ...], tuple[EvalTestObservation, ...]]:
    """从 Turn 中取出固定 Profile 的基线观测与最终观测。

    按实际检查顺序取首尾；中间执行不确定也必须拒绝，不以末次成功覆盖。只读取模型自己发起的
    `run_profile.<profile_id>`调用结果，评测不在 Turn 结束后另行执行检查。

    流程：
    1. 登记已完成的工具调用，以及进入过 Trusted Action 审批的调用；
    2. 按 Item 顺序遍历已完成的工具结果，只处理与`run_profile.<profile_id>`调用配对的结果；
    3. 跳过被正式解码器拒绝且没有任何效果的前置参数错误；
    4. 其余结果必须是可信终态，否则立即抛错，即使它夹在两次正常结果之间；
    5. 第一个观测作为基线，最后一个作为最终结果。

    Args:
        turn: Run 里唯一的 Turn，从 Session 读取。
        case: 当前 Case，提供 Profile ID 与解码参数时使用的 Profile。

    Returns:
        二元组（基线观测，最终观测），每项是零个或一个观测的元组：没有有效调用时两项都为空；
        只有一个有效调用时只有基线；两个及以上时基线是第一个、最终是最后一个。

    Raises:
        KernelError: 某个固定 Profile 调用的结果不是可信终态时抛出，错误码
            `eval_baseline_invalid`。
    """
    # 已完成的工具调用，按`call_id`索引，用来给工具结果配对。
    calls = {
        item.content.call_id: item.content
        for item in turn.items
        if item.status is ItemStatus.COMPLETED and isinstance(item.content, ToolCallContent)
    }
    # 出现过 Trusted Action 审批请求的调用（不论审批结果与 Item 状态）；这些调用的参数已被接受进入
    # 审批，失败时不能按“前置参数错误”忽略。
    approved_calls = {
        item.content.call_id
        for item in turn.items
        if isinstance(item.content, TrustedActionApprovalRequestContent)
    }
    # 按 Item 顺序收集的有效观测；第一个是基线，最后一个是最终结果。
    observations: list[EvalTestObservation] = []
    profile_tool = f"run_profile.{case.profile_id}"
    for item in turn.items:
        result = item.content
        if item.status is not ItemStatus.COMPLETED or not isinstance(result, ToolResultContent):
            continue
        call = calls.get(result.call_id)
        if call is None or call.tool != profile_tool:
            continue
        if _input_rejected(call, result, case, approved_calls):
            continue
        # 第一个有效结果是基线，其后的都记为最终阶段，只有最后一个会被返回。
        phase: Literal["baseline", "final"] = "final" if observations else "baseline"
        observation = _profile_observation(result, case.profile_id, phase)
        if observation is None:
            raise KernelError("eval_baseline_invalid", "Task Pack固定Profile调用缺少可信终态")
        observations.append(observation)
    if not observations:
        return (), ()
    return (observations[0],), (() if len(observations) == 1 else (observations[-1],))
