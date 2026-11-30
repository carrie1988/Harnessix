"""以人工语义Oracle评测Compaction候选，不调用模型裁判。"""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from harnessix.context.compaction import PreparedCompaction, ValidatedCompaction
from harnessix.context.tool_result_view import history_document
from harnessix.domain.errors import KernelError
from harnessix_evals.compaction_contracts import (
    CompactionSemanticCheck,
    CompactionSemanticEvalCase,
    CompactionSemanticEvalReport,
)


def _sha(value: str) -> str:
    """计算字符串 UTF-8 编码的 SHA-256。

    Args:
        value: 任意字符串。

    Returns:
        64 位小写十六进制摘要。
    """
    return hashlib.sha256(value.encode()).hexdigest()


def grade_compaction_semantics(
    prepared: PreparedCompaction,
    candidate: ValidatedCompaction,
    case: CompactionSemanticEvalCase,
) -> CompactionSemanticEvalReport:
    """对同一已验证候选执行可复现、无正文落盘的语义保持检查。

    用人工编写的期望检查一个已验证的 Compaction 候选是否保留了关键工程语义，不调用模型裁判。

    流程：
    1. 用例导出后重新解析；规划结果与候选的计划必须相等，且摘要属于同一个 Compaction；
    2. 取摘要来源、摘要文本，以及压缩后历史逐个 Item 文档化后拼成的 JSON 数组文本；
    3. 对每条期望判断来源标记是否全部出现在来源里、可接受表述是否至少一条出现在摘要里（都是子串
       匹配，区分大小写）；
    4. 语料匹配要求全部期望的来源标记与全部被压缩历史标记都在来源里；摘要不能含禁用表述；被压缩
       历史标记不能再出现在保留历史里；
    5. 语料不匹配时结论为`invalid`，否则三项全部满足为`passed`，其余为`failed`；报告只保存摘要值。

    Args:
        prepared: Compaction 规划结果，提供计划与摘要来源。
        candidate: 同一计划的已验证候选，提供摘要文本、压缩后历史及其摘要与估算大小。
        case: 评测用例。

    Returns:
        语义评测报告。

    Raises:
        KernelError: 用例无效时为`compaction_eval_case_invalid`；规划结果与候选不属于同一 Compaction
            时为`compaction_eval_evidence_mismatch`。
    """

    # 1. 用例重新解析；计划、候选与摘要必须属于同一次 Compaction。
    try:
        case = CompactionSemanticEvalCase.model_validate_json(case.model_dump_json())
    except ValueError:
        raise KernelError("compaction_eval_case_invalid", "Compaction语义评测用例无效") from None
    if (
        prepared.plan != candidate.plan
        or prepared.plan.compaction_id != candidate.summary.compaction_id
    ):
        raise KernelError("compaction_eval_evidence_mismatch", "Compaction评测证据不属于同一候选")

    # 2. 取摘要来源、摘要文本与压缩后历史的文档化文本，只在内存中比较，不落盘。
    source = prepared.summary_source
    summary = candidate.summary.text
    history = "[" + ",".join(history_document(item) for item in candidate.history) + "]"
    # 3. 逐条期望：来源标记是否全部在来源里，可接受表述是否任一在摘要里。
    checks = tuple(
        CompactionSemanticCheck(
            expectation_id=expectation.expectation_id,
            category=expectation.category,
            source_bound=all(marker in source for marker in expectation.source_markers),
            preserved=any(phrase in summary for phrase in expectation.accepted_summary_phrases),
        )
        for expectation in case.expectations
    )
    # 4. 语料匹配、禁用表述与被压缩标记三项整体判定，再得出结论。
    corpus_bound = all(check.source_bound for check in checks) and all(
        marker in source for marker in case.omitted_history_markers
    )
    forbidden_clean = all(phrase not in summary for phrase in case.forbidden_summary_phrases)
    covered_omitted = all(marker not in history for marker in case.omitted_history_markers)
    failed = tuple(check.expectation_id for check in checks if not check.preserved)
    outcome: Literal["passed", "failed", "invalid"] = (
        "invalid"
        if not corpus_bound
        else "passed"
        if not failed and forbidden_clean and covered_omitted
        else "failed"
    )
    # 5. 组装只含摘要值与逐条结论的报告。
    plan_body = json.dumps(
        prepared.plan.model_dump(mode="json"),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return CompactionSemanticEvalReport(
        case_id=case.case_id,
        compaction_id=prepared.plan.compaction_id,
        outcome=outcome,
        plan_sha256=_sha(plan_body),
        source_sha256=prepared.plan.summary_source_sha256,
        summary_sha256=candidate.summary_sha256,
        history_sha256=candidate.history_sha256,
        history_tokens=candidate.history_utf8_bytes,
        corpus_bound=corpus_bound,
        forbidden_summary_clean=forbidden_clean,
        covered_history_omitted=covered_omitted,
        checks=checks,
        failed_expectation_ids=failed,
    )
