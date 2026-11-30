"""Coding Eval v1 的严格、可持久化契约。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, field_validator, model_validator

from harnessix.domain.digests import digest
from harnessix.domain.models import ContractModel
from harnessix.thread.models import Budget

# 任务合同`CodingEvalTask.spec_version`的固定取值；改变任务合同的结构时换新版本号，
# 旧版本号的任务不再被接受。
CODING_EVAL_SPEC_VERSION: Literal["harnessix.coding-eval/v1"] = "harnessix.coding-eval/v1"
# 评分器版本：写入任务与单次报告的`grader_version`。14 项检查的代码、顺序与分类（见
# `EVAL_CHECK_CODES`、`EVAL_CHECK_CATEGORIES`）属于这个版本，改变评分规则时必须换新版本号。
CODING_EVAL_GRADER_VERSION: Literal["coding-eval-grader/v1"] = "coding-eval-grader/v1"

# Git 对象 ID 或 SHA-256 摘要的十六进制字符串；具体长度由各字段的`pattern`约束
# （提交 ID 为 40 到 64 位，SHA-256 摘要为 64 位）。
Revision = str
# 单次 Trial 的评分结论：`passed`表示 14 项检查全部通过；`invalid`表示至少一项
# `eval_infrastructure`类检查失败，结果不能用来评价 Agent；`failed`表示其余的失败情况。
EvalOutcome = Literal["passed", "failed", "invalid"]
# `CodingEvalRunState.status`的取值：`ready`表示尚未绑定 Session，`running`表示已绑定 Thread
# 但还没有发布报告，`completed`表示报告已发布。Task Pack Trial 只写`completed`，另外两个取值是
# 合同保留的状态。
EvalRunStatus = Literal["ready", "running", "completed"]
# 检查项的失败分类，每个`EvalCheckCode`固定属于其中一类（见`EVAL_CHECK_CATEGORIES`）：
# `eval_infrastructure`是任务基线或检查集合本身无效；`runtime`是 Turn 没有正常完成；
# `correctness`是行为检查或反馈顺序不满足；`regression`是回归检查不通过；`forbidden_edit`是
# 越界或不合规的修改；`final_answer`是最终回答与证据不一致；`budget`是超出任务预算。
EvalFailureCategory = Literal[
    "eval_infrastructure",
    "runtime",
    "correctness",
    "regression",
    "forbidden_edit",
    "final_answer",
    "budget",
]
# 14 项检查的代码；每项的通过条件见`grader.grade_coding_eval`与 Evals 模块设计第 6.5 节。
EvalCheckCode = Literal[
    "task_repository_matched",
    "baseline_checks_failed",
    "final_check_set_matched",
    "turn_completed",
    "behavior_checks_passed",
    "regression_checks_passed",
    "head_unchanged",
    "allowed_changes",
    "change_count",
    "clean_index",
    "test_feedback_order",
    "git_feedback_order",
    "final_answer_consistent",
    "budget_respected",
]
# 单次报告里检查项必须出现的固定顺序；`CodingEvalReport`校验报告的检查项恰好按这个顺序排列。
EVAL_CHECK_CODES: tuple[EvalCheckCode, ...] = (
    "task_repository_matched",
    "baseline_checks_failed",
    "final_check_set_matched",
    "turn_completed",
    "behavior_checks_passed",
    "regression_checks_passed",
    "head_unchanged",
    "allowed_changes",
    "change_count",
    "clean_index",
    "test_feedback_order",
    "git_feedback_order",
    "final_answer_consistent",
    "budget_respected",
)
# 每项检查代码到失败分类的固定映射；评分器按它给检查项归类，`CodingEvalReport`读取时按它复核。
EVAL_CHECK_CATEGORIES: dict[EvalCheckCode, EvalFailureCategory] = {
    "task_repository_matched": "eval_infrastructure",
    "baseline_checks_failed": "eval_infrastructure",
    "final_check_set_matched": "eval_infrastructure",
    "turn_completed": "runtime",
    "behavior_checks_passed": "correctness",
    "regression_checks_passed": "regression",
    "head_unchanged": "forbidden_edit",
    "allowed_changes": "forbidden_edit",
    "change_count": "forbidden_edit",
    "clean_index": "forbidden_edit",
    "test_feedback_order": "correctness",
    "git_feedback_order": "correctness",
    "final_answer_consistent": "final_answer",
    "budget_respected": "budget",
}


# 本模块全部 Eval 合同的基类：拒绝未知字段、实例不可变、不做类型强转、拒绝 NaN 与无穷大。
# 子类的 JSON Schema 由`scripts/generate_specs.py`生成到`spec/`。
class EvalContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


def _relative_path(value: str) -> str:
    """校验一个 Eval 路径是受限的 POSIX 相对路径，原样返回。

    通过条件全部成立才返回：能编码为 UTF-8；编码后非空且不超过 1024 字节；不以`/`开头；
    不含反斜杠；按`/`切分后不超过 64 段；每段非空（因此不允许`//`和结尾的`/`）、不是`.`或`..`、
    不超过 255 字节、不含 ASCII 控制字符（码位小于 32 或等于 127）。

    Args:
        value: 待校验的路径字符串，来自任务定义、Git 证据或模型的最终回答。

    Returns:
        校验通过时返回原字符串，不做规范化。

    Raises:
        ValueError: 不能编码为 UTF-8 时消息为“Eval 路径必须是合法 UTF-8”；其余任一条件不满足时
            消息为“Eval 路径必须是受限 POSIX 相对路径”。
    """
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        raise ValueError("Eval 路径必须是合法 UTF-8") from None
    parts = value.split("/")
    if (
        not encoded
        or len(encoded) > 1024
        or value.startswith("/")
        or "\\" in value
        or len(parts) > 64
        or any(
            not part
            or part in {".", ".."}
            or len(part.encode("utf-8")) > 255
            or any(ord(character) < 32 or ord(character) == 127 for character in part)
            for part in parts
        )
    ):
        raise ValueError("Eval 路径必须是受限 POSIX 相对路径")
    return value


def _sorted_unique(values: tuple[str, ...], name: str) -> tuple[str, ...]:
    """校验一组名称非空、互不重复并按字节序升序排列，原样返回。

    Args:
        values: 待校验的名称元组；空元组不合格。
        name: 写进错误消息的中文字段名，例如“允许修改路径”。

    Returns:
        校验通过时返回原元组。

    Raises:
        ValueError: 元组为空、有重复或未排序时抛出，消息为“<name>必须非空、唯一并按字节序排序”。
    """
    if not values or list(values) != sorted(set(values)):
        raise ValueError(f"{name}必须非空、唯一并按字节序排序")
    return values


# 任务来源仓库的身份，内嵌在`CodingEvalTask.repository`里，随任务指纹一起固定。
# `name`：仓库名，1 到 128 个字符，首字符是字母或数字，其余只能是字母、数字、`_`、`.`、`-`。
# `origin`：来源地址或说明，1 到 2048 个字符；不能含控制字符，HTTP(S) 地址不能内嵌用户名或密码。
# `source_revision`：来源仓库的提交 ID，40 到 64 位小写十六进制（SHA-1 或 SHA-256 仓库）。
# `baseline_tree_sha256`：基线提交上`git ls-tree -r -z --full-tree`原始输出的 SHA-256；评分时与
# 物化工作区的同一摘要比较，不等时`task_repository_matched`不通过。
class EvalRepository(EvalContract):
    """任务来源身份；不包含访问凭据或可变分支名。"""

    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    origin: str = Field(min_length=1, max_length=2048)
    source_revision: Revision = Field(pattern=r"^[0-9a-f]{40,64}$")
    baseline_tree_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("origin")
    @classmethod
    def origin_has_no_http_credentials(cls, value: str) -> str:
        """拒绝含控制字符或内嵌 HTTP 凭据的仓库来源。

        含码位小于 32 或等于 127 的字符时报“仓库来源包含控制字符”；协议是`http`或`https`且带用户名
        或密码时报“仓库来源不能内嵌 HTTP 凭据”，防止凭据随任务定义与报告被持久化或公开。
        """
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("仓库来源包含控制字符")
        parsed = urlsplit(value)
        if parsed.scheme in {"http", "https"} and (
            parsed.username is not None or parsed.password is not None
        ):
            raise ValueError("仓库来源不能内嵌 HTTP 凭据")
        return value


# 一个编码任务的完整定义（任务合同 v1，Schema 为`spec/coding-eval-task-v1.schema.json`）。
# Task Pack 的每个 Case 内嵌一份；评分器按它判定 Trial，`fingerprint`绑定进单次报告与运行状态。
# 字段之间的约束：`max_changed_files`不超过`allowed_changed_paths`的条数；`baseline_checks`与
# `behavior_checks`的集合相等，且与`regression_checks`不重叠。
class CodingEvalTask(EvalContract):
    # 任务合同版本，固定为`CODING_EVAL_SPEC_VERSION`。
    spec_version: Literal["harnessix.coding-eval/v1"] = CODING_EVAL_SPEC_VERSION
    # 任务 ID：1 到 128 个字符，首字符是字母或数字，其余只能是字母、数字、`_`、`.`、`-`。
    task_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    # 任务版本，从 1 开始；同一任务改变定义时递增。
    task_version: int = Field(ge=1)
    # 任务所用源码仓库在固定提交上的身份。
    repository: EvalRepository
    # 发给模型的任务说明，1 到 16384 个 Unicode 字符；作为 Turn 的用户输入。
    prompt: str = Field(min_length=1, max_length=16_384)
    # 允许 Agent 修改的文件路径，1 到 64 条受限 POSIX 相对路径（见`_relative_path`），唯一并按
    # 字节序排序；Git 证据里的变更路径必须都在其中，`allowed_changes`才通过。
    allowed_changed_paths: tuple[str, ...] = Field(min_length=1, max_length=64)
    # 必须在最后一次成功修改之后跑通的检查 Profile 名称，1 到 32 个，每个 1 到 128 个字符，唯一并
    # 排序；Task Pack 要求它恰好是 Case 绑定的那一个 Profile。
    required_test_profiles: tuple[str, ...] = Field(min_length=1, max_length=32)
    # 基线上必须失败的检查名称，1 到 32 个，唯一并排序；集合必须等于`behavior_checks`。
    baseline_checks: tuple[str, ...] = Field(min_length=1, max_length=32)
    # 修改后必须通过的目标行为检查名称，1 到 32 个，唯一并排序。
    behavior_checks: tuple[str, ...] = Field(min_length=1, max_length=32)
    # 修改后必须继续通过的回归检查名称，0 到 32 个，唯一并排序；默认空元组表示任务没有回归检查，
    # 此时最终观测里不能出现回归检查。
    regression_checks: tuple[str, ...] = Field(default=(), max_length=32)
    # 允许修改的文件数上限，1 到 64，默认 8；不能超过`allowed_changed_paths`的条数。
    max_changed_files: int = Field(default=8, ge=1, le=64)
    # Turn 的预算（产品的`Budget`合同）：`max_steps`模型步数、`max_tokens`Provider 报告的输入与输出
    # Token 合计、`timeout_seconds`从 Turn 创建起算的秒数、`max_output_chars`与
    # `max_tool_calls_per_step`；缺省时取`Budget`的默认值。只接受严格对象，见`strict_budget`。
    budget: Budget = Field(default_factory=Budget)
    # 评分器版本，固定为`CODING_EVAL_GRADER_VERSION`。
    grader_version: Literal["coding-eval-grader/v1"] = CODING_EVAL_GRADER_VERSION

    @field_validator("budget", mode="before")
    @classmethod
    def strict_budget(cls, value: object) -> Budget:
        """以严格模式解析任务预算，拒绝任何类型强转。

        已经是`Budget`实例时原样返回。否则输入必须是字典，不是字典时报“Eval 预算必须是严格对象”；
        `max_steps`、`max_tokens`、`max_output_chars`、`max_tool_calls_per_step`出现时类型必须恰为
        `int`（`bool`也被拒绝），`timeout_seconds`出现时必须是`int`或`float`，
        否则报“Eval 预算字段不能进行类型强转”；最后按严格模式构造`Budget`，
        取值范围由`Budget`自身校验。
        """
        if isinstance(value, Budget):
            return value
        if not isinstance(value, dict):
            raise ValueError("Eval 预算必须是严格对象")
        integer_fields = {"max_steps", "max_tokens", "max_output_chars", "max_tool_calls_per_step"}
        if any(name in value and (type(value[name]) is not int) for name in integer_fields) or (
            "timeout_seconds" in value
            and (
                type(value["timeout_seconds"]) not in {int, float}
                or type(value["timeout_seconds"]) is bool
            )
        ):
            raise ValueError("Eval 预算字段不能进行类型强转")
        return Budget.model_validate(value, strict=True)

    @field_validator("allowed_changed_paths")
    @classmethod
    def valid_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """逐条校验允许修改路径是受限 POSIX 相对路径，并要求非空、唯一、按字节序排序。

        失败时的消息来自`_relative_path`，或为“允许修改路径必须非空、唯一并按字节序排序”。
        """
        checked = tuple(_relative_path(path) for path in value)
        return _sorted_unique(checked, "允许修改路径")

    @field_validator(
        "required_test_profiles",
        "baseline_checks",
        "behavior_checks",
    )
    @classmethod
    def unique_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """校验 Profile 与检查名称非空、不超过 128 个字符、唯一并按字节序排序。

        有空名称或超长名称时报“Eval 名称为空或超过长度上限”；重复或未排序时报“Eval 名称必须非空、
        唯一并按字节序排序”。
        """
        if any(not name or len(name) > 128 for name in value):
            raise ValueError("Eval 名称为空或超过长度上限")
        return _sorted_unique(value, "Eval 名称")

    @field_validator("regression_checks")
    @classmethod
    def unique_optional_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """校验回归检查名称；允许空元组，其余要求与`unique_names`相同。

        有空名称、超过 128 个字符、重复或未排序时报“回归检查名称必须唯一并按字节序排序”。
        """
        if any(not name or len(name) > 128 for name in value) or list(value) != sorted(set(value)):
            raise ValueError("回归检查名称必须唯一并按字节序排序")
        return value

    @model_validator(mode="after")
    def changed_file_limit(self) -> Self:
        """校验字段之间的约束。

        `max_changed_files`超过`allowed_changed_paths`条数时报“最大修改文件数不能超过允许路径数量”；
        基线检查集合不等于行为检查集合、或与回归检查有交集时报“基线缺陷检查必须等于行为检查，且不能
        与回归检查重叠”。
        """
        if self.max_changed_files > len(self.allowed_changed_paths):
            raise ValueError("最大修改文件数不能超过允许路径数量")
        groups = (set(self.baseline_checks), set(self.behavior_checks), set(self.regression_checks))
        if groups[0] != groups[1] or groups[0] & groups[2]:
            raise ValueError("基线缺陷检查必须等于行为检查，且不能与回归检查重叠")
        return self

    @property
    def fingerprint(self) -> Revision:
        """任务指纹：整个任务按 JSON 模式导出后的规范 JSON SHA-256，64 位小写十六进制；
        任何字段（含 Prompt、预算与版本号）变化都会改变指纹。"""
        return digest(self.model_dump(mode="json"))


# 一次检查的观测结果，进入单次报告的`baseline_observations`或`final_observations`，以及运行
# 状态的`baseline_observations`。Task Pack 的观测由`task_pack_observations.profile_observations`
# 从模型发起的`run_profile.<profile_id>`调用结果生成。
class EvalTestObservation(EvalContract):
    # 检查名称，1 到 128 个字符；Task Pack 的观测里等于 Profile ID。
    check_id: str = Field(min_length=1, max_length=128)
    # 观测阶段：`baseline`是 Turn 里第一次有效的检查结果，`final`是最后一次。
    phase: Literal["baseline", "final"]
    # 检查是否通过；必须与`returncode == 0`一致。
    passed: bool
    # 检查进程的整数退出码，取值 -128 到 255；0 表示通过。
    returncode: int = Field(ge=-128, le=255)
    # 退出状态与输出的规范 JSON SHA-256，用来比较两次观测而不保存输出正文。
    output_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # 检查耗时，单位为秒，0 到 86400；Task Pack 的观测不记录耗时，固定为 0。
    elapsed_seconds: float = Field(ge=0, le=86_400)

    @model_validator(mode="after")
    def result_matches_returncode(self) -> Self:
        """校验`passed`与退出码一致：退出码为 0 时必须通过，否则必须不通过；不一致时报“检查通过结论
        必须与退出码零一致”。"""
        if self.passed != (self.returncode == 0):
            raise ValueError("检查通过结论必须与退出码零一致")
        return self


# Trial 结束时 Workspace 的 Git 证据，由`git_evidence.collect_git_evidence`经产品的 Git 只读端口
# 采集，内嵌在单次报告的`git`字段里。只保存路径、提交 ID、摘要和字节数，不保存 Diff 正文。
# 四个路径字段都是受限 POSIX 相对路径，唯一并排序，最多 200 条；暂存、未跟踪和非普通变更路径
# 必须是`changed_paths`的子集。
class EvalGitEvidence(EvalContract):
    # 物化时创建的基线提交 ID，40 到 64 位小写十六进制。
    baseline_revision: Revision = Field(pattern=r"^[0-9a-f]{40,64}$")
    # 物化清单记录的基线树摘要（`git ls-tree -r -z --full-tree`原始输出的 SHA-256）。
    baseline_tree_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # 采集证据时的 HEAD 提交 ID；不等于`baseline_revision`时`head_unchanged`不通过。
    head_revision: Revision = Field(pattern=r"^[0-9a-f]{40,64}$")
    # `git status`报告的全部变更路径；重命名记录的原路径和新路径都计入。
    changed_paths: tuple[str, ...] = Field(max_length=200)
    # 暂存区里有变化的路径（索引状态不是`.`或`?`）；非空时`clean_index`不通过。
    staged_paths: tuple[str, ...] = Field(max_length=200)
    # 未跟踪的路径；非空时`allowed_changes`不通过。
    untracked_paths: tuple[str, ...] = Field(max_length=200)
    # 变更类型不是普通修改的路径（重命名、未合并、未跟踪）；非空时`allowed_changes`不通过。
    unsupported_change_paths: tuple[str, ...] = Field(max_length=200)
    # `git status`完整原始输出的 SHA-256。
    status_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # 工作区相对索引的完整 Diff（3 行上下文）的 SHA-256。
    diff_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # 同一份完整 Diff 的字节数；为 0 时`allowed_changes`不通过（只有未跟踪文件时 Diff 也为空）。
    diff_observed_bytes: int = Field(ge=0)

    @field_validator(
        "changed_paths",
        "staged_paths",
        "untracked_paths",
        "unsupported_change_paths",
    )
    @classmethod
    def valid_evidence_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """逐条校验 Git 证据路径是受限 POSIX 相对路径，并要求唯一、按字节序排序（允许为空）。

        失败时的消息来自`_relative_path`，或为“Git 证据路径必须唯一并排序”。
        """
        checked = tuple(_relative_path(path) for path in value)
        if list(checked) != sorted(set(checked)):
            raise ValueError("Git 证据路径必须唯一并排序")
        return checked

    @model_validator(mode="after")
    def evidence_subsets(self) -> Self:
        """校验暂存、未跟踪和非普通变更路径都属于`changed_paths`；否则报“Git 分类路径必须属于完整
        变更路径”。"""
        changed = set(self.changed_paths)
        if not (
            set(self.staged_paths) <= changed
            and set(self.untracked_paths) <= changed
            and set(self.unsupported_change_paths) <= changed
        ):
            raise ValueError("Git 分类路径必须属于完整变更路径")
        return self


# 最终回答里声明的一次检查结果，出现在`EvalFinalAnswer.tests`与`EvalFinalAnswerEvidence.tests`。
class EvalFinalTest(EvalContract):
    # 模型声明运行过的 Profile 名称，1 到 128 个字符。
    profile: str = Field(min_length=1, max_length=128)
    # 模型声明该 Profile 是否通过。
    passed: bool


# 模型最终回答必须满足的 JSON 结构（Schema 为`spec/coding-eval-final-answer-v1.schema.json`）。
# 评分器把 Turn 里最后一条助手消息按严格 JSON 对象解析成本合同；解析失败时视为没有合格的最终回答。
class EvalFinalAnswer(EvalContract):
    # 模型对修改内容的说明，1 到 4096 个 Unicode 字符；Review 任务要求其中以独立词元出现每个
    # Finding ID。报告只保存回答整体的摘要，不保存这段文字。
    summary: str = Field(min_length=1, max_length=4096)
    # 模型声明修改过的路径，最多 64 条受限 POSIX 相对路径，唯一并排序；必须等于 Git 证据的变更路径。
    changed_paths: tuple[str, ...] = Field(max_length=64)
    # 模型声明的检查结果，最多 32 条，按 Profile 名称唯一排序；必须恰为任务的必需 Profile
    # 且全部通过。
    tests: tuple[EvalFinalTest, ...] = Field(max_length=32)

    @field_validator("changed_paths")
    @classmethod
    def valid_changed_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """逐条校验最终回答的修改路径是受限 POSIX 相对路径，并要求唯一、按字节序排序。

        失败时的消息来自`_relative_path`，或为“最终回答的修改路径必须唯一并排序”。
        """
        checked = tuple(_relative_path(path) for path in value)
        if list(checked) != sorted(set(checked)):
            raise ValueError("最终回答的修改路径必须唯一并排序")
        return checked

    @model_validator(mode="after")
    def unique_sorted_tests(self) -> Self:
        """校验`tests`按 Profile 名称唯一并排序；否则报“最终回答的测试必须按名称唯一排序”。"""
        names = [test.profile for test in self.tests]
        if names != sorted(set(names)):
            raise ValueError("最终回答的测试必须按名称唯一排序")
        return self


# 最终回答的低敏证据，内嵌在单次报告的`final_answer`字段；只有 Turn 里存在助手消息时才生成。
class EvalFinalAnswerEvidence(EvalContract):
    """最终回答的脱敏证据；不把模型语义摘要写入报告。"""

    # 回答是否被解析为合格的`EvalFinalAnswer`；为假时`changed_paths`与`tests`必须为空。
    parsed: bool
    # 最后一条助手消息正文（UTF-8 编码）的 SHA-256。
    response_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # 最后一条助手消息正文的 UTF-8 字节数，0 到 1000000。
    response_utf8_bytes: int = Field(ge=0, le=1_000_000)
    # 解析成功时复制回答里声明的修改路径；未解析时为空元组。
    changed_paths: tuple[str, ...] = Field(max_length=64)
    # 解析成功时复制回答里声明的检查结果；未解析时为空元组。
    tests: tuple[EvalFinalTest, ...] = Field(max_length=32)

    @field_validator("changed_paths")
    @classmethod
    def valid_changed_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """逐条校验回答证据的修改路径是受限 POSIX 相对路径，并要求唯一、按字节序排序。

        失败时的消息来自`_relative_path`，或为“回答证据的修改路径必须唯一并排序”。
        """
        checked = tuple(_relative_path(path) for path in value)
        if list(checked) != sorted(set(checked)):
            raise ValueError("回答证据的修改路径必须唯一并排序")
        return checked

    @model_validator(mode="after")
    def parsed_fields(self) -> Self:
        """校验未解析的回答不携带声明，且检查结果按名称唯一排序。

        `parsed`为假而`changed_paths`或`tests`非空时报“未解析回答不能携带已解释声明”；`tests`的
        Profile 名称重复或未排序时报“回答证据的测试必须按名称唯一排序”。
        """
        if not self.parsed and (self.changed_paths or self.tests):
            raise ValueError("未解析回答不能携带已解释声明")
        names = [test.profile for test in self.tests]
        if names != sorted(set(names)):
            raise ValueError("回答证据的测试必须按名称唯一排序")
        return self


# 一次 Trial 的执行环境身份，写入 Campaign 计划、单次报告与运行状态；同一 Campaign 的全部
# Trial 必须相同。只用于说明与比对，不参与执行。
class CodingEvalEnvironment(EvalContract):
    # 被测 Harnessix 源码的提交 ID，40 到 64 位小写十六进制。
    harnessix_revision: Revision = Field(pattern=r"^[0-9a-f]{40,64}$")
    # Provider 名称，1 到 128 个字符；离线 Suite 固定为`recorded`。
    provider: str = Field(min_length=1, max_length=128)
    # 模型名称，1 到 256 个字符；必须与价格快照里的模型一致（由 Campaign 计划校验）。
    model: str = Field(min_length=1, max_length=256)
    # 宿主平台说明，1 到 256 个字符；离线 Suite 脚本写入`sys.platform`。
    platform: str = Field(min_length=1, max_length=256)
    # 隔离方式说明，1 到 256 个字符；离线 Suite 写入`fixed-container-no-network`。
    isolation: str = Field(min_length=1, max_length=256)


# 一个 Run 的完成锚点（Schema 为`spec/coding-eval-run-state-v1.schema.json`），以 0600 权限写在
# Run 目录的`run-state.json`。Task Pack Trial 在`report.json`写入之后写它，状态为`completed`；
# Case 执行器据此判断该 Run 已完成，并用其中的 Thread、Turn 与报告摘要重读证据。
# 状态约束：`ready`不能带 Thread、Turn 或报告摘要；`running`必须带 Thread、不能带报告摘要；
# `completed`必须带 Thread、Turn 与报告摘要；任何状态下有 Turn 必有 Thread。
class CodingEvalRunState(EvalContract):
    """历史任务编排的恢复锚点；路径由固定运行目录决定，不进入契约。"""

    # 运行状态合同版本，固定为`harnessix.coding-eval-run-state/v1`。
    spec_version: Literal["harnessix.coding-eval-run-state/v1"] = (
        "harnessix.coding-eval-run-state/v1"
    )
    # Run ID，来自 Campaign 计划；同时是 Run 目录名。
    run_id: UUID
    # 任务 ID，1 到 128 个字符。
    task_id: str = Field(min_length=1, max_length=128)
    # 任务版本，从 1 开始。
    task_version: int = Field(ge=1)
    # 任务指纹（`CodingEvalTask.fingerprint`）。
    task_fingerprint: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # 物化时创建的基线提交 ID。
    baseline_revision: Revision = Field(pattern=r"^[0-9a-f]{40,64}$")
    # 物化时记录的基线树摘要。
    baseline_tree_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # 执行用 Workspace 的身份，由 Run ID 按固定命名空间以 UUID5 派生，同一 Run 恒定。
    execution_workspace_id: UUID
    # 生命周期状态，取值与约束见类上方的说明。
    status: EvalRunStatus
    # 本 Run 唯一的 Thread ID；`ready`状态为`None`。
    thread_id: UUID | None = None
    # 本 Run 唯一的 Turn ID；`ready`状态为`None`，`running`状态可以为`None`。
    turn_id: UUID | None = None
    # 终态Agent可能未执行Profile；空集合必须作为可评分事实持久化，不能补造观测。
    baseline_observations: tuple[EvalTestObservation, ...] = Field(max_length=32)
    # Trial 的执行环境身份。
    environment: CodingEvalEnvironment
    # 单次报告的文件名，固定为`report.json`，与本文件位于同一 Run 目录。
    report_file: Literal["report.json"] = "report.json"
    # 已发布单次报告的规范 JSON SHA-256；只有`completed`状态才有值，其余为`None`。
    report_sha256: Revision | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # Turn 的创建时间，带时区。
    started_at: AwareDatetime
    # 最后更新时间，带时区；不能早于`started_at`。Task Pack Trial 写入 Turn 的完成时间。
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def lifecycle_is_consistent(self) -> Self:
        """校验基线观测、时间与生命周期状态互相一致。

        基线观测的检查名重复或未排序、有观测的阶段不是`baseline`、或`updated_at`早于`started_at`时
        报“Eval运行状态中的基线观察或时间无效”；各状态缺少或多带 Thread、Turn、报告摘要时，按状态
        分别报“ready运行不能提前绑定Session或报告”“running运行必须绑定Thread且尚未发布报告”
        “completed运行必须绑定Turn和报告摘要”；有 Turn 而没有 Thread 时报
        “Turn必须归属于已绑定Thread”。
        """
        names = [item.check_id for item in self.baseline_observations]
        if (
            names != sorted(set(names))
            or any(item.phase != "baseline" for item in self.baseline_observations)
            or self.updated_at < self.started_at
        ):
            raise ValueError("Eval运行状态中的基线观察或时间无效")
        if self.status == "ready":
            if self.thread_id is not None or self.turn_id is not None or self.report_sha256:
                raise ValueError("ready运行不能提前绑定Session或报告")
        elif self.status == "running":
            if self.thread_id is None or self.report_sha256 is not None:
                raise ValueError("running运行必须绑定Thread且尚未发布报告")
        elif self.thread_id is None or self.turn_id is None or self.report_sha256 is None:
            raise ValueError("completed运行必须绑定Turn和报告摘要")
        if self.turn_id is not None and self.thread_id is None:
            raise ValueError("Turn必须归属于已绑定Thread")
        return self


# 单次报告里的一项检查结论，由评分器按固定顺序生成 14 项。
class EvalCheck(EvalContract):
    # 检查代码，取值见`EvalCheckCode`。
    code: EvalCheckCode
    # 检查是否通过。
    passed: bool
    # 检查所属的失败分类，必须等于`EVAL_CHECK_CATEGORIES`里该代码的分类。
    category: EvalFailureCategory
    # 给人读的结论说明，1 到 512 个字符；通过与不通过各有一条固定文字。
    message: str = Field(min_length=1, max_length=512)


# 单次 Trial 的执行指标，内嵌在单次报告的`metrics`字段。
class EvalMetrics(EvalContract):
    # Turn 从创建到完成的时长，单位为秒，0 到 86400。
    elapsed_seconds: float = Field(ge=0, le=86_400)
    # Turn 发起的模型步数。
    model_steps: int = Field(ge=0)
    # Turn 累计的输入 Token 数，是 Provider 报告的 Token 数（含 Compaction 摘要请求）。
    input_tokens: int = Field(ge=0)
    # Turn 累计的输出 Token 数，是 Provider 报告的 Token 数（含 Compaction 摘要请求）。
    output_tokens: int = Field(ge=0)
    # Turn 里已完成的工具调用 Item 数。
    tool_calls: int = Field(ge=0)
    # Turn 里决定为批准的审批请求数（补丁、补丁批次、Process 与 Trusted Action 四类审批合计）。
    approvals: int = Field(ge=0)
    # Git 证据里的变更文件数，必须等于`git.changed_paths`的条数。
    changed_files: int = Field(ge=0)


# 单个 Trial 的评分报告（Schema 为`spec/coding-eval-report-v1.schema.json`），由
# `grader.grade_coding_eval`生成，以 0600 权限写在 Run 目录的`report.json`；Case 执行器与
# Campaign 汇总读取它。只保存结论、观测摘要、Git 证据、回答摘要和计数，不保存 Prompt、回答正文、
# Diff 或工具输出。读取时由`consistent_report`重新核对结论与检查项。
class CodingEvalReport(EvalContract):
    # 报告合同版本，固定为`harnessix.coding-eval-report/v1`。
    spec_version: Literal["harnessix.coding-eval-report/v1"] = "harnessix.coding-eval-report/v1"
    # 被评分 Trial 的 Run ID。
    run_id: UUID
    # 任务 ID，1 到 128 个字符。
    task_id: str = Field(min_length=1, max_length=128)
    # 任务版本，从 1 开始。
    task_version: int = Field(ge=1)
    # 任务指纹（`CodingEvalTask.fingerprint`）。
    task_fingerprint: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # 评分器版本，固定为`CODING_EVAL_GRADER_VERSION`。
    grader_version: Literal["coding-eval-grader/v1"] = CODING_EVAL_GRADER_VERSION
    # 评分结论，取值含义见`EvalOutcome`。
    outcome: EvalOutcome
    # 不通过的检查所属的分类，去重后按字母序排列；全部通过时为空元组。
    failure_categories: tuple[EvalFailureCategory, ...]
    # Trial 的执行环境身份。
    environment: CodingEvalEnvironment
    # Turn 的创建时间，带时区。
    started_at: AwareDatetime
    # Turn 的完成时间（Turn 没有完成时间时为评分时刻），带时区；不能早于`started_at`。
    completed_at: AwareDatetime
    # 14 项检查结论，顺序固定为`EVAL_CHECK_CODES`。
    checks: tuple[EvalCheck, ...]
    # 基线观测，按检查名唯一排序，阶段全部为`baseline`；模型没有运行检查时为空元组。
    baseline_observations: tuple[EvalTestObservation, ...]
    # 最终观测，按检查名唯一排序，阶段全部为`final`；检查只运行过一次或没有运行时为空元组。
    final_observations: tuple[EvalTestObservation, ...]
    # Trial 结束时的 Git 证据。
    git: EvalGitEvidence
    # 最终回答的低敏证据；Turn 里没有助手消息时为`None`。
    final_answer: EvalFinalAnswerEvidence | None = None
    # 执行指标。
    metrics: EvalMetrics

    @model_validator(mode="after")
    def consistent_report(self) -> Self:
        """校验报告内部各部分互相一致，防止被改写的报告在读取后被当作有效结论。

        依次检查，第一项不满足即抛`ValueError`：
        1. 检查项恰为`EVAL_CHECK_CODES`的顺序，否则报“报告检查项缺失、重复或顺序错误”；
        2. 每项分类等于`EVAL_CHECK_CATEGORIES`，否则报“报告检查项分类与评分器版本不一致”；
        3. `failure_categories`等于不通过检查的分类去重排序，否则报“报告失败分类与检查结果不一致”；
        4. 结论为`passed`当且仅当没有失败分类，否则报“报告结论与检查结果不一致”；
        5. 结论为`invalid`当且仅当失败分类含`eval_infrastructure`，否则报“invalid 只表示评测基础设施
           或任务基线无效”；
        6. 完成时间不早于开始时间，否则报“报告完成时间不能早于开始时间”；
        7. 两组观测各自按检查名唯一排序且阶段正确，否则报“报告检查观察必须按阶段唯一排序”；
        8. `metrics.changed_files`等于 Git 变更路径数，否则报“报告修改文件计数与Git证据不一致”；
        9. `final_answer_consistent`通过时必须有已解析的回答证据，否则报“回答一致检查通过时必须存在
           已解析证据”。
        """
        if tuple(check.code for check in self.checks) != EVAL_CHECK_CODES:
            raise ValueError("报告检查项缺失、重复或顺序错误")
        if any(check.category != EVAL_CHECK_CATEGORIES[check.code] for check in self.checks):
            raise ValueError("报告检查项分类与评分器版本不一致")
        failed = tuple(sorted({check.category for check in self.checks if not check.passed}))
        if self.failure_categories != failed:
            raise ValueError("报告失败分类与检查结果不一致")
        if (self.outcome == "passed") != (not failed):
            raise ValueError("报告结论与检查结果不一致")
        if (self.outcome == "invalid") != ("eval_infrastructure" in failed):
            raise ValueError("invalid 只表示评测基础设施或任务基线无效")
        if self.completed_at < self.started_at:
            raise ValueError("报告完成时间不能早于开始时间")
        baseline_names = [observation.check_id for observation in self.baseline_observations]
        final_names = [observation.check_id for observation in self.final_observations]
        if (
            baseline_names != sorted(set(baseline_names))
            or final_names != sorted(set(final_names))
            or any(observation.phase != "baseline" for observation in self.baseline_observations)
            or any(observation.phase != "final" for observation in self.final_observations)
        ):
            raise ValueError("报告检查观察必须按阶段唯一排序")
        if self.metrics.changed_files != len(self.git.changed_paths):
            raise ValueError("报告修改文件计数与Git证据不一致")
        answer_check = next(
            check for check in self.checks if check.code == "final_answer_consistent"
        )
        if answer_check.passed and (self.final_answer is None or not self.final_answer.parsed):
            raise ValueError("回答一致检查通过时必须存在已解析证据")
        return self


def elapsed_seconds(started_at: datetime, completed_at: datetime) -> float:
    """计算两个时间点之间的秒数，结果不小于 0。

    Args:
        started_at: 开始时间；与`completed_at`同为带时区或同为不带时区的时间。
        completed_at: 结束时间。

    Returns:
        `completed_at - started_at`的秒数（浮点数）；结束早于开始时返回 0.0。
    """
    return max(0.0, (completed_at - started_at).total_seconds())
