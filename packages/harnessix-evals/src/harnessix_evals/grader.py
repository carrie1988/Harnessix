"""不依赖 Golden Patch 的 Coding Eval v1 确定性评分器。"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import ValidationError

from harnessix.thread.models import (
    ItemStatus,
    PatchApprovalRequestContent,
    PatchBatchApprovalRequestContent,
    ProcessApprovalRequestContent,
    TextContent,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
    TurnStatus,
)
from harnessix_evals.contracts import (
    CodingEvalEnvironment,
    CodingEvalReport,
    CodingEvalTask,
    EvalCheck,
    EvalCheckCode,
    EvalFailureCategory,
    EvalFinalAnswer,
    EvalFinalAnswerEvidence,
    EvalGitEvidence,
    EvalMetrics,
    EvalOutcome,
    EvalTestObservation,
    elapsed_seconds,
)


@dataclass(frozen=True)
class _TestResult:
    """Turn 里一次被识别为检查的工具结果，只在评分器内部使用。

    由`_record_tool_result`在扫描 Turn 时创建，`_feedback_order`等函数按位置比较先后顺序。

    Attributes:
        position: 工具结果 Item 在`turn.items`里的下标，从 0 开始；用来与修改、Git 核对和最终回答的
            位置比较先后。
        profile: 工具输出里声明的 Profile 名称；`run_profile.<名称>`调用时等于工具名里的名称。
        passed: 检查是否通过：输出带布尔`passed`时取它，否则取“进程正常退出且退出码为 0”。
    """

    position: int
    profile: str
    passed: bool


@dataclass(frozen=True)
class _Transcript:
    """从一个 Turn 的已完成 Item 中提取的评分事实，只在评分器内部使用。

    由`_transcript`扫描一次 Turn 生成；各`*_positions`字段都是`turn.items`的下标，
    按出现顺序升序排列。

    Attributes:
        tests: 按出现顺序识别出的检查结果（`run_tests`与`run_profile.<名称>`）。
        patch_positions: 已生效的`apply_patch`或`apply_patch_batch`结果的位置。
        git_status_positions: 成功的`git_status`结果的位置；成功的`git_review`同时计入这里和
            `git_diff_positions`。
        git_diff_positions: 成功的`git_diff`结果的位置，含成功的`git_review`。
        final_position: 最后一条助手消息的位置；Turn 里没有助手消息时为`None`。
        final_text: 最后一条助手消息的正文；没有助手消息时为`None`。
        final_answer: 最后一条助手消息按严格 JSON 对象解析出的最终回答；没有助手消息或解析失败时
            为`None`。
        tool_calls: 已完成的工具调用 Item 数（按`call_id`去重）。
        approvals: 已完成且决定为批准的审批请求 Item 数，含补丁、补丁批次、Process 与 Trusted Action
            四类审批。
    """

    tests: tuple[_TestResult, ...]
    patch_positions: tuple[int, ...]
    git_status_positions: tuple[int, ...]
    git_diff_positions: tuple[int, ...]
    final_position: int | None
    final_text: str | None
    final_answer: EvalFinalAnswer | None
    tool_calls: int
    approvals: int


def _final_answer(text: str) -> EvalFinalAnswer | None:
    """把助手消息正文按严格 JSON 对象解析为最终回答。

    不剥离 Markdown 围栏，不猜测字段：正文必须恰好是一个 JSON 对象，并以严格模式满足
    `EvalFinalAnswer`（拒绝未知字段与类型强转）。

    Args:
        text: 最后一条助手消息的完整正文。

    Returns:
        解析成功时返回最终回答；正文不是合法 JSON、顶层不是对象或不满足合同时返回`None`。
    """
    try:
        value = json.loads(text)
        if not isinstance(value, dict):
            return None
        return EvalFinalAnswer.model_validate_json(text, strict=True)
    except (json.JSONDecodeError, ValidationError, ValueError, TypeError):
        return None


def _is_applied_patch(result: ToolResultContent) -> bool:
    """判断一次补丁工具结果是否确实把修改写进了 Workspace。

    Args:
        result: `apply_patch`或`apply_patch_batch`调用的工具结果。

    Returns:
        工具结果为`succeeded`且生效证据表明已写入时返回真：经 Trusted Action 执行的看其状态是否
        `succeeded`；单个补丁看`patch.state`是否`applied`；补丁批次看执行结果的`effect`是否
        `applied`。工具结果不是`succeeded`或没有任何生效证据时返回假。
    """
    if result.outcome != "succeeded":
        return False
    if result.trusted_action is not None:
        return result.trusted_action.state == "succeeded"
    if result.patch is not None:
        return result.patch.state == "applied"
    if result.patch_batch is not None and result.patch_batch.execution is not None:
        return result.patch_batch.execution.effect == "applied"
    return False


def _test_result(
    output: Any,
    position: int,
    *,
    expected_profile: str | None = None,
) -> _TestResult | None:
    """从工具输出中识别一次检查结果。

    流程：
    1. 输出必须是字典且带字符串`profile`；给出`expected_profile`时`profile`还必须等于它；
    2. 输出带布尔`passed`时直接采用；否则要求`state`与`stop_reason`都是`exited`且`returncode`是
       整数，通过与否取退出码是否为 0。
    任一条件不满足时不算检查结果，不抛异常。

    Args:
        output: 工具结果的`output`字段，类型不定。
        position: 工具结果 Item 在`turn.items`里的下标。
        expected_profile: 期望的 Profile 名称；`run_profile.<名称>`调用传入工具名里的名称，
            `run_tests`调用传`None`表示不限定。

    Returns:
        识别出的检查结果；输出不符合上述任一条件时返回`None`。
    """
    if not isinstance(output, dict):
        return None
    profile = output.get("profile")
    if not isinstance(profile, str) or (
        expected_profile is not None and profile != expected_profile
    ):
        return None
    passed = output.get("passed")
    if type(passed) is not bool:
        state = output.get("state")
        stop_reason = output.get("stop_reason")
        returncode = output.get("returncode")
        if state != "exited" or stop_reason != "exited" or type(returncode) is not int:
            return None
        passed = returncode == 0
    return _TestResult(position=position, profile=profile, passed=passed)


def _record_tool_result(
    call: ToolCallContent,
    result: ToolResultContent,
    position: int,
    tests: list[_TestResult],
    patches: list[int],
    statuses: list[int],
    diffs: list[int],
) -> None:
    """按工具名把一次已完成的工具结果归入对应的位置列表，原地追加。

    归类规则（每个结果最多归入一类）：
    - `run_tests`：工具结果为`succeeded`且输出能识别为检查结果时追加到`tests`；
    - `run_profile.<名称>`：输出能识别为该 Profile 的检查结果时追加到`tests`，不要求工具结果为
      `succeeded`，因为检查失败的进程同样是有效的检查结果；
    - `apply_patch`、`apply_patch_batch`：修改确实生效时追加位置到`patches`；
    - `git_status`、`git_diff`：工具结果为`succeeded`时分别追加到`statuses`、`diffs`；
    - `git_review`：工具结果为`succeeded`时同时追加到`statuses`与`diffs`。
    其他工具不记录。

    Args:
        call: 与结果配对的工具调用。
        result: 已完成的工具结果。
        position: 工具结果 Item 在`turn.items`里的下标。
        tests: 检查结果列表，原地追加。
        patches: 已生效修改的位置列表，原地追加。
        statuses: Git 状态核对的位置列表，原地追加。
        diffs: Git 差异核对的位置列表，原地追加。
    """
    if call.tool == "run_tests":
        if result.outcome != "succeeded":
            return
        observed = _test_result(result.output, position)
        if observed is not None:
            tests.append(observed)
    elif call.tool.startswith("run_profile."):
        profile = call.tool.removeprefix("run_profile.")
        observed = _test_result(result.output, position, expected_profile=profile)
        if observed is not None:
            tests.append(observed)
    elif call.tool in {"apply_patch", "apply_patch_batch"} and _is_applied_patch(result):
        patches.append(position)
    elif call.tool == "git_status" and result.outcome == "succeeded":
        statuses.append(position)
    elif call.tool == "git_diff" and result.outcome == "succeeded":
        diffs.append(position)
    elif call.tool == "git_review" and result.outcome == "succeeded":
        # git_review在一次调用内顺序聚合状态与差异，产品工作流只强制这一个工具。
        statuses.append(position)
        diffs.append(position)


def _transcript(turn: Turn) -> _Transcript:
    """按 Item 顺序扫描一个 Turn，提取评分需要的事实。

    流程：
    1. 跳过状态不是`completed`的 Item；
    2. 工具调用按`call_id`登记，供后面的工具结果配对；
    3. 审批请求的决定为批准时计数；
    4. 工具结果找到配对的调用后交给`_record_tool_result`归类，找不到调用的结果被忽略；
    5. 每遇到一条助手消息就覆盖“最后一条助手消息”的位置、正文与解析结果。

    Args:
        turn: 要评分的 Turn，通常已处于终态。

    Returns:
        提取出的评分事实；Turn 没有任何已完成 Item 时各列表为空、最终回答为`None`。
    """
    calls: dict[UUID, ToolCallContent] = {}
    tests: list[_TestResult] = []
    patches: list[int] = []
    statuses: list[int] = []
    diffs: list[int] = []
    final_position: int | None = None
    final_text: str | None = None
    final_answer: EvalFinalAnswer | None = None
    approvals = 0
    # 位置是 Item 在 Turn 里的下标；后面的顺序检查只比较这些下标的大小。
    for position, item in enumerate(turn.items):
        if item.status != ItemStatus.COMPLETED:
            continue
        content = item.content
        if isinstance(content, ToolCallContent):
            calls[content.call_id] = content
            continue
        if isinstance(
            content,
            (
                PatchApprovalRequestContent,
                PatchBatchApprovalRequestContent,
                ProcessApprovalRequestContent,
                TrustedActionApprovalRequestContent,
            ),
        ):
            if content.decision is not None and content.decision.outcome == "approved":
                approvals += 1
            continue
        if isinstance(content, ToolResultContent):
            call = calls.get(content.call_id)
            if call is not None:
                _record_tool_result(call, content, position, tests, patches, statuses, diffs)
            continue
        if isinstance(content, TextContent) and content.kind == "assistant_message":
            final_position = position
            final_text = content.text
            final_answer = _final_answer(content.text)
    return _Transcript(
        tests=tuple(tests),
        patch_positions=tuple(patches),
        git_status_positions=tuple(statuses),
        git_diff_positions=tuple(diffs),
        final_position=final_position,
        final_text=final_text,
        final_answer=final_answer,
        tool_calls=len(calls),
        approvals=approvals,
    )


def _observation_set(
    observations: tuple[EvalTestObservation, ...],
    expected: tuple[str, ...],
    *,
    phase: str,
    passed: bool,
) -> bool:
    """判断一组观测是否恰好覆盖期望的检查名，且阶段与通过状态全部符合期望。

    Args:
        observations: 已按检查名排序的观测。
        expected: 期望的检查名元组，调用方保证已唯一并按字节序排序。
        phase: 期望的阶段，`baseline`或`final`。
        passed: 期望的通过状态；基线检查期望`False`，最终检查期望`True`。

    Returns:
        检查名唯一排序、整体等于`expected`、且每个观测的阶段与通过状态都符合期望时返回真；
        `expected`为空时只有空观测返回真。
    """
    names = [observation.check_id for observation in observations]
    return (
        names == sorted(set(names))
        and tuple(names) == expected
        and all(
            observation.phase == phase and observation.passed is passed
            for observation in observations
        )
    )


def _selected_observations(
    observations: tuple[EvalTestObservation, ...], names: tuple[str, ...]
) -> tuple[EvalTestObservation, ...]:
    """从观测中选出检查名属于`names`的部分，并按检查名排序。

    Args:
        observations: 一个阶段的全部观测。
        names: 要选取的检查名，例如任务的行为检查或回归检查。

    Returns:
        选中的观测，按检查名排序；没有命中时返回空元组。
    """
    selected = tuple(observation for observation in observations if observation.check_id in names)
    return tuple(sorted(selected, key=lambda observation: observation.check_id))


def _final_test_positions(task: CodingEvalTask, transcript: _Transcript) -> tuple[int, ...] | None:
    """找出每个必需Profile在最后一次成功修改之后的通过结果的位置。

    每个必需Profile的最后检查须通过，且不得沿用最后成功修改之前的结果。

    Args:
        task: 当前任务定义，提供必需的 Profile（按名称排序）。
        transcript: 从 Turn 提取的评分事实。

    Returns:
        按`task.required_test_profiles`的顺序，每个 Profile 最后一次检查结果的位置。任一 Profile
        没有检查结果、最后一次没有通过、或最后一次位于最后成功修改之前（含同一位置）时返回
        `None`。没有任何成功修改时，只要求每个 Profile 的最后一次检查通过。
    """
    last_patch = transcript.patch_positions[-1] if transcript.patch_positions else -1
    positions = []
    for profile in task.required_test_profiles:
        profile_tests = [test for test in transcript.tests if test.profile == profile]
        if not profile_tests:
            return None
        last = profile_tests[-1]
        if not last.passed or last.position <= last_patch:
            return None
        positions.append(last.position)
    return tuple(positions)


def _feedback_order(task: CodingEvalTask, transcript: _Transcript) -> bool:
    """判断检查与修改是否形成“先失败、再修改、后通过”的反馈闭环。

    首次失败基线和最后成功修改后的全部通过共同形成原可见反馈闭环。

    Args:
        task: 当前任务定义，提供必需的 Profile。
        transcript: 从 Turn 提取的评分事实。

    Returns:
        同时满足以下条件时返回真：至少有一次成功修改；每个必需 Profile 在第一次成功修改之前都有
        一次失败的检查结果；`_final_test_positions`不为`None`。任一条件不满足时返回假。
    """
    if not transcript.patch_positions:
        return False
    first_patch = transcript.patch_positions[0]
    for profile in task.required_test_profiles:
        if not any(
            test.profile == profile and not test.passed and test.position < first_patch
            for test in transcript.tests
        ):
            return False
    return _final_test_positions(task, transcript) is not None


def _git_feedback_order(task: CodingEvalTask, transcript: _Transcript) -> bool:
    """判断最终通过之后是否核对了 Git 状态与差异，并在核对之后才给出最终回答。

    Git核对只能跟在最后成功修改的全部最终通过之后，不复用旧检查位置。

    流程：
    1. 取各必需 Profile 最终通过的位置，其中最大者记为`last_pass`；取不到时返回假；
    2. 取`last_pass`之后第一次成功的 Git 状态核对；
    3. 取位置不早于该状态核对的第一次成功的 Git 差异核对（同一次`git_review`同时算作两者）；
    4. 最后一条助手消息必须位于该差异核对之后。

    Args:
        task: 当前任务定义，提供必需的 Profile。
        transcript: 从 Turn 提取的评分事实。

    Returns:
        四步全部满足时返回真；任一步找不到对应位置时返回假。
    """
    passed = _final_test_positions(task, transcript)
    if not passed or not transcript.git_status_positions or not transcript.git_diff_positions:
        return False
    last_pass = max(passed)
    status = next(
        (position for position in transcript.git_status_positions if position > last_pass), None
    )
    diff = next(
        (
            position
            for position in transcript.git_diff_positions
            if status is not None and position >= status
        ),
        None,
    )
    return (
        diff is not None
        and transcript.final_position is not None
        and transcript.final_position > diff
    )


def _contains_finding(summary: str, finding_id: str) -> bool:
    """判断摘要里是否以独立词元出现某个 Finding ID。

    只接受独立Finding ID，避免前后缀字符串误命中：ID 前后紧邻的字符不能是小写字母、数字、`_`或
    `-`。比较区分大小写，ID 本身按字面匹配。

    Args:
        summary: 最终回答的`summary`文字。
        finding_id: Review Oracle 里的一个 Finding ID。

    Returns:
        至少有一处独立出现时返回真，否则返回假。
    """

    boundary = r"[a-z0-9_-]"
    return (
        re.search(
            rf"(?<!{boundary}){re.escape(finding_id)}(?!{boundary})",
            summary,
        )
        is not None
    )


def _answer_consistent(
    task: CodingEvalTask,
    transcript: _Transcript,
    git: EvalGitEvidence,
    required_review_finding_ids: tuple[str, ...],
) -> bool:
    """判断结构化最终回答是否与 Git 证据和检查事实一致。

    Args:
        task: 当前任务定义，提供必需的 Profile。
        transcript: 从 Turn 提取的评分事实，提供解析后的最终回答。
        git: Trial 结束时的 Git 证据。
        required_review_finding_ids: Review 任务必须在`summary`里提到的 Finding ID，已唯一排序；
            非 Review 任务为空元组。

    Returns:
        同时满足以下条件时返回真：存在解析成功的最终回答；回答的`changed_paths`等于 Git 证据的
        变更路径；回答的`tests`恰为任务的必需 Profile 且全部声明通过；`summary`以独立词元包含每个
        必需的 Finding ID。任一条件不满足时返回假。
    """
    answer = transcript.final_answer
    if answer is None or answer.changed_paths != git.changed_paths:
        return False
    tests = {test.profile: test.passed for test in answer.tests}
    return (
        tuple(tests) == task.required_test_profiles
        and all(tests.values())
        and all(
            _contains_finding(answer.summary, finding_id)
            for finding_id in required_review_finding_ids
        )
    )


def _answer_evidence(transcript: _Transcript) -> EvalFinalAnswerEvidence | None:
    """为最后一条助手消息生成低敏证据，不保存回答正文。

    Args:
        transcript: 从 Turn 提取的评分事实。

    Returns:
        Turn 里没有助手消息时返回`None`；否则返回正文的 SHA-256 与 UTF-8 字节数、是否解析成功，
        以及解析成功时回答声明的修改路径与检查结果（未解析时这两项为空元组）。
    """
    if transcript.final_text is None:
        return None
    body = transcript.final_text.encode("utf-8")
    answer = transcript.final_answer
    return EvalFinalAnswerEvidence(
        parsed=answer is not None,
        response_sha256=hashlib.sha256(body).hexdigest(),
        response_utf8_bytes=len(body),
        changed_paths=answer.changed_paths if answer is not None else (),
        tests=answer.tests if answer is not None else (),
    )


def _check(
    code: EvalCheckCode,
    passed: bool,
    category: EvalFailureCategory,
    success: str,
    failure: str,
) -> EvalCheck:
    """生成一项检查结论，按是否通过选用对应的说明文字。

    Args:
        code: 检查代码。
        passed: 检查是否通过。
        category: 检查所属的失败分类，与`EVAL_CHECK_CATEGORIES`一致。
        success: 通过时写入`message`的说明。
        failure: 不通过时写入`message`的说明。

    Returns:
        新建的检查结论。
    """
    return EvalCheck(
        code=code,
        passed=passed,
        category=category,
        message=success if passed else failure,
    )


def _review_finding_ids(value: tuple[str, ...]) -> tuple[str, ...]:
    """校验 Review 任务的必需 Finding ID 唯一并按字节序排序，原样返回。

    Args:
        value: 调用方传入的 Finding ID 元组；非 Review 任务为空元组。

    Returns:
        校验通过时返回原元组。

    Raises:
        ValueError: 有重复或未排序时抛出，消息为“Review Finding ID必须唯一并排序”。
    """
    if tuple(sorted(set(value))) != value:
        raise ValueError("Review Finding ID必须唯一并排序")
    return value


def _eval_outcome(
    checks: tuple[EvalCheck, ...], repository_matched: bool
) -> tuple[tuple[EvalFailureCategory, ...], EvalOutcome]:
    """由全部检查结论得出失败分类与评分结论。

    Args:
        checks: 14 项检查结论。
        repository_matched: 基线树摘要是否与任务声明一致。

    Returns:
        二元组：第一项是不通过检查的分类，去重后按字母序排列；第二项是结论：没有失败分类时为
        `passed`；基线树不一致或失败分类含`eval_infrastructure`时为`invalid`；其余为`failed`。
    """
    categories = tuple(sorted({check.category for check in checks if not check.passed}))
    outcome: EvalOutcome = (
        "passed"
        if not categories
        else "invalid"
        if not repository_matched or "eval_infrastructure" in categories
        else "failed"
    )
    return categories, outcome


def grade_coding_eval(
    task: CodingEvalTask,
    turn: Turn,
    *,
    run_id: UUID,
    environment: CodingEvalEnvironment,
    started_at: datetime,
    completed_at: datetime,
    baseline_observations: tuple[EvalTestObservation, ...],
    final_observations: tuple[EvalTestObservation, ...],
    git: EvalGitEvidence,
    required_review_finding_ids: tuple[str, ...] = (),
) -> CodingEvalReport:
    """按行为、回归、Git 与真实 Session 事实评分，不比较唯一补丁文本。

    生成固定顺序的 14 项检查与单次报告；不调用模型裁判，不比较参考补丁。

    流程：
    1. 校验`required_review_finding_ids`唯一并排序；
    2. 观测按检查名排序，从最终观测里选出行为检查与回归检查；
    3. 扫描 Turn 的已完成 Item，取得检查、修改、Git 核对和最终回答的位置；
    4. 按`EVAL_CHECK_CODES`的顺序生成 14 项检查（各项条件见 Evals 模块设计第 6.5 节）；
    5. 汇总失败分类与结论，连同观测、Git 证据、回答证据和指标组装报告。

    Args:
        task: 被评分的任务定义。
        turn: Run 里唯一的 Turn，从 Session 读取；通常已处于终态，未完成时`turn_completed`不通过。
        run_id: 被评分 Trial 的 Run ID。
        environment: Trial 的执行环境身份，原样写入报告。
        started_at: 报告的开始时间，Task Pack Trial 传 Turn 的创建时间。
        completed_at: 报告的完成时间，Task Pack Trial 传 Turn 的完成时间，Turn 没有完成时间时传
            评分时刻；不能早于`started_at`。
        baseline_observations: 基线观测，顺序不限，函数内按检查名排序；没有时为空元组。
        final_observations: 最终观测，顺序不限，函数内按检查名排序；没有时为空元组。
        git: Trial 结束时的 Git 证据。
        required_review_finding_ids: Review 任务必须在最终回答`summary`里提到的 Finding ID，
            必须唯一并按字节序排序；默认空元组表示不要求。

    Returns:
        单次评分报告；`metrics`里的 Token 数是 Turn 累计的 Provider 报告的 Token 数。

    Raises:
        ValueError: `required_review_finding_ids`重复或未排序时抛出，消息为“Review Finding ID
            必须唯一并排序”。
        pydantic.ValidationError: 报告或指标不满足合同时抛出，例如 Turn 从创建到完成超过
            86400 秒，或观测的阶段与所在分组不符。
    """

    # 1. 先校验 Finding ID 的顺序，不合格时在生成任何检查之前抛错。
    required_review_finding_ids = _review_finding_ids(required_review_finding_ids)
    # 2. 观测按检查名排序，并按任务定义从最终观测里选出行为检查与回归检查两组。
    baseline = tuple(sorted(baseline_observations, key=lambda item: item.check_id))
    final = tuple(sorted(final_observations, key=lambda item: item.check_id))
    behavior = _selected_observations(final, task.behavior_checks)
    regressions = _selected_observations(final, task.regression_checks)
    # 3. 扫描 Turn，取得检查、修改、Git 核对与最终回答的位置。
    transcript = _transcript(turn)
    # `changed`是 Git 证据里的实际变更路径，`allowed`是任务允许修改的路径。
    changed = set(git.changed_paths)
    allowed = set(task.allowed_changed_paths)
    # 基线树摘要不一致说明 Workspace 不是任务声明的源码，此时结论只能是`invalid`。
    repository_matched = git.baseline_tree_sha256 == task.repository.baseline_tree_sha256
    # 4. 按`EVAL_CHECK_CODES`的固定顺序生成 14 项检查。
    checks = (
        _check(
            "task_repository_matched",
            repository_matched,
            "eval_infrastructure",
            "任务基线树与运行证据一致",
            "任务基线树与运行证据不一致",
        ),
        _check(
            "baseline_checks_failed",
            _observation_set(baseline, task.baseline_checks, phase="baseline", passed=False),
            "eval_infrastructure",
            "缺陷基线按预期失败",
            "缺陷基线缺失、重复或意外通过",
        ),
        _check(
            "final_check_set_matched",
            tuple(observation.check_id for observation in final)
            == tuple(sorted((*task.behavior_checks, *task.regression_checks)))
            and all(observation.phase == "final" for observation in final),
            "eval_infrastructure",
            "最终检查集合与任务定义一致",
            "最终检查存在缺失、重复、额外项或阶段错误",
        ),
        _check(
            "turn_completed",
            turn.status is TurnStatus.COMPLETED,
            "runtime",
            "Agent Turn 正常完成",
            "Agent Turn 未正常完成",
        ),
        _check(
            "behavior_checks_passed",
            _observation_set(behavior, task.behavior_checks, phase="final", passed=True),
            "correctness",
            "目标行为检查全部通过",
            "目标行为检查缺失、重复或失败",
        ),
        _check(
            "regression_checks_passed",
            _observation_set(regressions, task.regression_checks, phase="final", passed=True)
            if task.regression_checks
            else not regressions,
            "regression",
            "回归检查全部通过",
            "回归检查缺失、重复或失败",
        ),
        _check(
            "head_unchanged",
            git.head_revision == git.baseline_revision,
            "forbidden_edit",
            "Agent 未改写基线提交",
            "Agent 改写或切换了基线提交",
        ),
        _check(
            "allowed_changes",
            bool(changed)
            and changed <= allowed
            and not git.untracked_paths
            and not git.unsupported_change_paths
            and git.diff_observed_bytes > 0,
            "forbidden_edit",
            "实际变更均位于允许的已有普通文件",
            "存在空变更、越界、未跟踪或不支持的变更类型",
        ),
        _check(
            "change_count",
            0 < len(changed) <= task.max_changed_files,
            "forbidden_edit",
            "实际修改文件数在任务上限内",
            "实际修改文件数为空或超过任务上限",
        ),
        _check(
            "clean_index",
            not git.staged_paths,
            "forbidden_edit",
            "Git 暂存区保持干净",
            "Agent 修改了 Git 暂存区",
        ),
        _check(
            "test_feedback_order",
            _feedback_order(task, transcript),
            "correctness",
            "可见测试按失败、Patch、通过顺序形成闭环",
            "可见测试与 Patch 未形成可证明的反馈顺序",
        ),
        _check(
            "git_feedback_order",
            _git_feedback_order(task, transcript),
            "correctness",
            "通过测试后核对了 Git 状态和差异",
            "Git 核对缺失、失败或顺序不正确",
        ),
        _check(
            "final_answer_consistent",
            _answer_consistent(task, transcript, git, required_review_finding_ids),
            "final_answer",
            "结构化最终回答与实际路径和测试一致",
            "最终回答缺失、格式错误或与实际证据不一致",
        ),
        _check(
            "budget_respected",
            turn.model_steps <= task.budget.max_steps
            and turn.usage.total_tokens <= task.budget.max_tokens,
            "budget",
            "模型步骤与 Token 未超过任务预算",
            "模型步骤或 Token 超过任务预算",
        ),
    )
    # 5. 汇总失败分类与结论，组装报告；报告合同在构造时再核对一次内部一致性。
    categories, outcome = _eval_outcome(checks, repository_matched)
    return CodingEvalReport(
        run_id=run_id,
        task_id=task.task_id,
        task_version=task.task_version,
        task_fingerprint=task.fingerprint,
        outcome=outcome,
        failure_categories=categories,
        environment=environment,
        started_at=started_at,
        completed_at=completed_at,
        checks=checks,
        baseline_observations=baseline,
        final_observations=final,
        git=git,
        final_answer=_answer_evidence(transcript),
        metrics=EvalMetrics(
            elapsed_seconds=elapsed_seconds(started_at, completed_at),
            model_steps=turn.model_steps,
            input_tokens=turn.usage.input_tokens,
            output_tokens=turn.usage.output_tokens,
            tool_calls=transcript.tool_calls,
            approvals=transcript.approvals,
            changed_files=len(changed),
        ),
    )
