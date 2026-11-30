"""Coding Eval公共契约；平台执行入口按需导入，不污染合同读取链路。"""

from importlib import import_module
from typing import TYPE_CHECKING

from harnessix.evals.campaign import (
    CompletedCodingEvalTrial,
    build_coding_eval_campaign_report,
)
from harnessix.evals.campaign_contracts import (
    CodingEvalCampaignPlan,
    CodingEvalCampaignReport,
    CodingEvalCampaignSummary,
    CodingEvalCampaignTrial,
)
from harnessix.evals.campaign_execution_contracts import (
    CodingEvalCampaignExecutionState,
)
from harnessix.evals.compaction import grade_compaction_semantics
from harnessix.evals.compaction_contracts import (
    COMPACTION_SEMANTIC_CATEGORIES,
    CompactionSemanticCheck,
    CompactionSemanticEvalCase,
    CompactionSemanticEvalReport,
    CompactionSemanticExpectation,
)
from harnessix.evals.contracts import (
    CODING_EVAL_GRADER_VERSION,
    CODING_EVAL_SPEC_VERSION,
    CodingEvalEnvironment,
    CodingEvalReport,
    CodingEvalRunState,
    CodingEvalTask,
    EvalFinalAnswer,
    EvalFinalAnswerEvidence,
    EvalFinalTest,
    EvalGitEvidence,
    EvalTestObservation,
)
from harnessix.evals.git_evidence import collect_git_evidence
from harnessix.evals.grader import grade_coding_eval
from harnessix.evals.report import (
    read_eval_campaign_execution_state,
    read_eval_campaign_plan,
    read_eval_campaign_report,
    read_eval_report,
    read_eval_suite_case_report,
    read_eval_suite_execution_state,
    read_eval_suite_plan,
    read_eval_suite_report,
    write_eval_campaign_execution_state,
    write_eval_campaign_plan,
    write_eval_campaign_report,
    write_eval_report,
    write_eval_suite_case_report,
    write_eval_suite_execution_state,
    write_eval_suite_plan,
    write_eval_suite_report,
)
from harnessix.evals.run_state import read_eval_run_state, write_eval_run_state
from harnessix.evals.suite import (
    CompletedCodingEvalSuiteCase,
    build_coding_eval_suite_case_report,
    build_coding_eval_suite_report,
    build_coding_eval_suite_report_from_cases,
    build_transcript_evidence,
)
from harnessix.evals.suite_contracts import (
    EVAL_TASK_KINDS,
    CodingEvalRate,
    CodingEvalSuiteCasePlan,
    CodingEvalSuiteCaseReport,
    CodingEvalSuitePlan,
    CodingEvalSuiteReport,
    CodingEvalSuiteSummary,
    CodingEvalTranscriptEvidence,
    CodingEvalTrialTestEvidence,
)
from harnessix.evals.suite_execution_contracts import (
    CodingEvalSuiteCaseRunResult,
    CodingEvalSuiteExecutionState,
    CodingEvalSuiteRunConfig,
    CodingEvalSuiteRunReport,
)
from harnessix.evals.task_pack import (
    LoadedCodingEvalTaskPack,
    build_task_pack_product_profile,
    builtin_coding_eval_task_pack,
    builtin_coding_eval_task_pack_ids,
    builtin_coding_eval_task_pack_versions,
)
from harnessix.evals.task_pack_contracts import (
    CodingEvalReviewFinding,
    CodingEvalReviewOracle,
    CodingEvalTaskPack,
    CodingEvalTaskPackCase,
    CodingEvalTaskPackLicense,
    CodingEvalTaskPackMaterialization,
    CodingEvalTaskPackProfile,
    CodingEvalTaskPackRepository,
    build_coding_eval_review_oracle,
    build_coding_eval_task_pack,
    build_coding_eval_task_pack_profile,
)
from harnessix.evals.task_pack_materializer import (
    MaterializedCodingEvalTaskPackCase,
    load_materialized_task_pack_case,
    materialize_task_pack_case,
)
from harnessix.evals.task_pack_suite import (
    build_task_pack_offline_suite_config,
    build_task_pack_suite_config,
)

if TYPE_CHECKING:
    from harnessix.evals.suite_execution import run_coding_eval_suite


__all__ = [
    "CODING_EVAL_GRADER_VERSION",
    "CODING_EVAL_SPEC_VERSION",
    "COMPACTION_SEMANTIC_CATEGORIES",
    "CodingEvalCampaignPlan",
    "CodingEvalCampaignReport",
    "CodingEvalCampaignExecutionState",
    "CodingEvalCampaignSummary",
    "CodingEvalCampaignTrial",
    "CodingEvalEnvironment",
    "CodingEvalReport",
    "CodingEvalRunState",
    "CodingEvalRate",
    "CodingEvalSuiteCasePlan",
    "CodingEvalSuiteCaseReport",
    "CodingEvalSuiteCaseRunResult",
    "CodingEvalSuiteExecutionState",
    "CodingEvalSuitePlan",
    "CodingEvalSuiteReport",
    "CodingEvalSuiteRunConfig",
    "CodingEvalSuiteRunReport",
    "CodingEvalSuiteSummary",
    "CodingEvalTask",
    "CodingEvalTaskPack",
    "CodingEvalTaskPackCase",
    "CodingEvalTaskPackLicense",
    "CodingEvalTaskPackMaterialization",
    "CodingEvalTaskPackProfile",
    "CodingEvalTaskPackRepository",
    "CodingEvalTranscriptEvidence",
    "CodingEvalTrialTestEvidence",
    "CodingEvalReviewFinding",
    "CodingEvalReviewOracle",
    "CompactionSemanticCheck",
    "CompactionSemanticEvalCase",
    "CompactionSemanticEvalReport",
    "CompactionSemanticExpectation",
    "CompletedCodingEvalTrial",
    "CompletedCodingEvalSuiteCase",
    "EVAL_TASK_KINDS",
    "EvalFinalAnswer",
    "EvalFinalAnswerEvidence",
    "EvalFinalTest",
    "EvalGitEvidence",
    "EvalTestObservation",
    "MaterializedCodingEvalTaskPackCase",
    "LoadedCodingEvalTaskPack",
    "collect_git_evidence",
    "build_coding_eval_campaign_report",
    "build_coding_eval_suite_case_report",
    "build_coding_eval_review_oracle",
    "build_coding_eval_suite_report",
    "build_coding_eval_suite_report_from_cases",
    "build_coding_eval_task_pack",
    "build_coding_eval_task_pack_profile",
    "build_transcript_evidence",
    "build_task_pack_product_profile",
    "build_task_pack_offline_suite_config",
    "build_task_pack_suite_config",
    "builtin_coding_eval_task_pack",
    "builtin_coding_eval_task_pack_ids",
    "builtin_coding_eval_task_pack_versions",
    "grade_coding_eval",
    "grade_compaction_semantics",
    "load_materialized_task_pack_case",
    "materialize_task_pack_case",
    "read_eval_report",
    "read_eval_suite_plan",
    "read_eval_suite_case_report",
    "read_eval_suite_execution_state",
    "read_eval_suite_report",
    "read_eval_campaign_plan",
    "read_eval_campaign_report",
    "read_eval_campaign_execution_state",
    "read_eval_run_state",
    "run_coding_eval_suite",
    "write_eval_report",
    "write_eval_suite_plan",
    "write_eval_suite_case_report",
    "write_eval_suite_execution_state",
    "write_eval_suite_report",
    "write_eval_campaign_plan",
    "write_eval_campaign_report",
    "write_eval_campaign_execution_state",
    "write_eval_run_state",
]


# 仅延迟实际执行依赖，其他合同/纯数据入口保持原导出；不提供Windows执行替身。
_LAZY_EXECUTION_EXPORTS = {
    "run_coding_eval_suite": "harnessix.evals.suite_execution",
}


def __getattr__(name: str) -> object:
    """首次访问执行导出时加载原实现并缓存；合同导入不触发平台专用依赖。"""

    module_name = _LAZY_EXECUTION_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """列出完整公共导出名，但不为名称发现加载平台执行模块。"""

    return sorted(set(globals()) | set(__all__))
