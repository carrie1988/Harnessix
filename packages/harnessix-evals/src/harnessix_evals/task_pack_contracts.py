"""版本化 Coding Eval Task Pack、固定检查Profile与物化事实契约。"""

from __future__ import annotations

from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, field_validator, model_validator

from harnessix.domain.digests import digest
from harnessix.domain.models import ContractModel
from harnessix.tools.contracts import Revision
from harnessix_evals.contracts import CodingEvalTask, EvalRepository
from harnessix_evals.suite_contracts import EvalTaskKind

# 仓库与检查 Profile 的编程语言；一个 Task Pack 的仓库至少覆盖其中两种，Profile 的语言必须与
# Case 所用仓库的语言相同。
TaskPackLanguage = Literal["python", "javascript"]
# 来源快照的权利类别：`harnessix_authored`是本项目自有的示例仓库，`third_party`是第三方派生的仓库。
TaskPackSourceKind = Literal["harnessix_authored", "third_party"]
# Review Finding 的问题类别：正确性、安全、可靠性、可维护性。
ReviewFindingCategory = Literal["correctness", "security", "reliability", "maintainability"]
# Review Finding 的严重程度，从低到高：`low`、`medium`、`high`、`critical`。
ReviewFindingSeverity = Literal["low", "medium", "high", "critical"]
# Git 对象 ID：40 到 64 位小写十六进制（SHA-1 或 SHA-256 对象格式的仓库）。
GitObjectId = Annotated[str, Field(pattern=r"^[0-9a-f]{40,64}$")]

# 仓库、Profile、Case、Pack 与 Finding 的 ID 格式：小写字母开头，其后最多 63 个小写字母、数字、
# `_`或`-`，总长 1 到 64 个字符。
_IDENTIFIER = r"^[a-z][a-z0-9_-]{0,63}$"
# 检查镜像引用：小写的仓库路径加`@sha256:`与 64 位十六进制摘要；只接受按摘要固定的镜像，
# 不接受可变的标签。
_IMAGE_DIGEST = r"^[a-z0-9][a-z0-9._/-]{0,255}@sha256:[0-9a-f]{64}$"
# Container 内要执行的程序：以`/`开头的绝对路径，只含字母、数字与`._/+:-`。
_CONTAINER_PROGRAM = r"^/[A-Za-z0-9._/+:-]+(?:/[A-Za-z0-9._+:-]+)*$"
# SPDX 许可证表达式：1 到 128 个字符，只含字母、数字、`.`、`+`、括号、空格与`-`。
_SPDX_EXPRESSION = r"^[A-Za-z0-9.+() -]{1,128}$"


# Task Pack 全部合同的基类：拒绝未知字段、实例不可变、不做类型强转、拒绝 NaN 与无穷大。
# 子类的 JSON Schema 由`scripts/generate_specs.py`生成到`spec/`。
class TaskPackContract(ContractModel):
    """Task Pack公开合同的共同严格配置。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


def _relative_path(value: str) -> str:
    """校验一个 Task Pack 路径是规范的 POSIX 相对路径，原样返回。

    通过条件全部成立才返回：非空且 UTF-8 编码不超过 1024 字节；不以`/`或`\\`开头且不含反斜杠；
    不含 NUL；按`/`切分后不超过 64 段；每段非空（因此不允许`//`和结尾的`/`）、不是`.`或`..`、
    不超过 255 字节、不含 ASCII 控制字符（码位小于 32 或等于 127）。

    Args:
        value: 清单里的许可证文件、Archive 文件或 Finding 源码路径。

    Returns:
        校验通过时返回原字符串，不做规范化。

    Raises:
        ValueError: 任一条件不满足时抛出，消息为“Task Pack路径必须是规范POSIX相对路径”；
            含不能编码为 UTF-8 的字符时由编码抛出`UnicodeEncodeError`。
    """
    parts = value.split("/")
    if (
        not value
        or len(value.encode("utf-8")) > 1024
        or value.startswith(("/", "\\"))
        or "\\" in value
        or "\x00" in value
        or len(parts) > 64
        or any(
            part in {"", ".", ".."}
            or len(part.encode("utf-8")) > 255
            or any(ord(character) < 32 or ord(character) == 127 for character in part)
            for part in parts
        )
    ):
        raise ValueError("Task Pack路径必须是规范POSIX相对路径")
    return value


def _single_line(value: str) -> str:
    """校验一段 Task Pack 文本是非空的单行文本，原样返回。

    Args:
        value: 版权声明、Profile 版本或 Profile 描述。

    Returns:
        校验通过时返回原字符串。

    Raises:
        ValueError: 去掉首尾空白后为空，或含 NUL、回车、换行时抛出，消息为“Task Pack文本必须是
            非空单行”。
    """
    if not value.strip() or "\x00" in value or "\r" in value or "\n" in value:
        raise ValueError("Task Pack文本必须是非空单行")
    return value


# 一个仓库来源快照的许可证与权利链声明，内嵌在`CodingEvalTaskPackRepository.license`里。
# 物化时解包 Archive 后核对`license_file`的 SHA-256。
class CodingEvalTaskPackLicense(TaskPackContract):
    """一个固定来源快照的许可证与权利链声明。"""

    # 权利类别，取值见`TaskPackSourceKind`。
    source_kind: TaskPackSourceKind
    # 许可证的 SPDX 表达式，格式见`_SPDX_EXPRESSION`，例如`MIT`。
    spdx_expression: str = Field(pattern=_SPDX_EXPRESSION)
    # 版权声明，1 到 512 个字符的非空单行文本。
    copyright_notice: str = Field(min_length=1, max_length=512)
    # 来源出处，1 到 2048 个字符；只接受带主机名的`https`地址或`urn`，不能含控制字符或内嵌凭据。
    provenance_uri: str = Field(min_length=1, max_length=2048)
    # Archive 内许可证文件的路径，规范 POSIX 相对路径。
    license_file: str
    # 许可证文件内容的 SHA-256；物化时不相等则以`eval_task_pack_archive_invalid`拒绝。
    license_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # 权利链完成评审的时间，带时区；只作记录，不参与执行。
    reviewed_at: AwareDatetime

    @field_validator("copyright_notice")
    @classmethod
    def valid_notice(cls, value: str) -> str:
        """校验版权声明是非空单行文本；失败消息为“Task Pack文本必须是非空单行”。"""
        return _single_line(value)

    @field_validator("license_file")
    @classmethod
    def valid_license_file(cls, value: str) -> str:
        """校验许可证文件路径是规范 POSIX 相对路径。

        失败消息为“Task Pack路径必须是规范POSIX相对路径”。
        """
        return _relative_path(value)

    @field_validator("provenance_uri")
    @classmethod
    def safe_provenance(cls, value: str) -> str:
        """校验来源出处的格式，防止凭据或不受控的地址随清单发布。

        依次拒绝：含控制字符（“Task Pack来源URI包含控制字符”）；协议不是`https`或`urn`
        （“Task Pack来源URI协议不受支持”）；`https`地址没有主机名（“Task Pack HTTPS来源URI
        缺少主机”）；内嵌用户名或密码（“Task Pack来源URI不能内嵌凭据”）。
        """
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("Task Pack来源URI包含控制字符")
        parsed = urlsplit(value)
        if parsed.scheme not in {"https", "urn"}:
            raise ValueError("Task Pack来源URI协议不受支持")
        if parsed.scheme == "https" and parsed.hostname is None:
            raise ValueError("Task Pack HTTPS来源URI缺少主机")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("Task Pack来源URI不能内嵌凭据")
        return value


# Task Pack 里的一个来源仓库：一个固定提交上的源码 tar Archive 及其身份。物化器按这些字段
# 核对 Archive，并要求重建出的 Git 提交 ID、树 ID、`ls-tree`摘要与文件数和声明一致。
class CodingEvalTaskPackRepository(TaskPackContract):
    """Task Pack内一个不可变、可审计的来源仓库Archive。"""

    # 仓库 ID，格式见`_IDENTIFIER`；Case 用它引用仓库。
    repository_id: str = Field(pattern=_IDENTIFIER)
    # 仓库的编程语言。
    language: TaskPackLanguage
    # 任务合同里的仓库身份；引用本仓库的每个 Case 的`task.repository`必须与它完全相等。
    repository: EvalRepository
    # 基线提交的 Git 树对象 ID；物化后`HEAD^{tree}`必须等于它。
    source_tree_oid: GitObjectId
    # Archive 文件相对 Pack 资源根目录的路径，必须位于`archives/`下并以`.tar`结尾。
    archive_file: str
    # Archive 文件的 SHA-256；加载 Pack 与物化时都会核对。
    archive_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # Archive 文件的字节数，1 字节到 64 MiB。
    archive_bytes: int = Field(ge=1, le=64 * 1024 * 1024)
    # 基线提交跟踪的文件数，1 到 100000；Archive 的普通文件数与`ls-tree`的条目数都必须等于它。
    tracked_files: int = Field(ge=1, le=100_000)
    # 物化时基线提交使用的作者与提交时间，带时区；固定它才能重建出相同的提交 ID。
    commit_created_at: AwareDatetime
    # 来源快照的许可证声明。
    license: CodingEvalTaskPackLicense

    @field_validator("archive_file")
    @classmethod
    def valid_archive_file(cls, value: str) -> str:
        """校验 Archive 路径是规范 POSIX 相对路径，且位于`archives/`目录下、以`.tar`结尾。

        失败消息来自`_relative_path`，或为“Task Pack Archive必须位于archives目录且使用tar格式”。
        """
        checked = _relative_path(value)
        if not checked.startswith("archives/") or not checked.endswith(".tar"):
            raise ValueError("Task Pack Archive必须位于archives目录且使用tar格式")
        return checked


# 一条固定的 Container 检查命令。Trial 用`task_pack.build_task_pack_product_profile`把它绑定到
# 宿主的 Container Engine，投影为产品的 Process Profile，登记为工具`run_profile.<profile_id>`；
# 模型只能选择运行它，不能改写镜像、命令、参数或资源限制。`profile_sha256`是除自身外全部字段的
# 规范 JSON SHA-256，构造时必须一致。
class CodingEvalTaskPackProfile(TaskPackContract):
    """不含宿主Engine路径的固定无网Container检查Profile。"""

    # Profile ID，格式见`_IDENTIFIER`；同时是检查观测的检查名。
    profile_id: str = Field(pattern=_IDENTIFIER)
    # Profile 版本，1 到 128 个字符的非空单行文本；投影到产品时追加`+taskpack.<摘要前 16 位>`。
    version: str = Field(min_length=1, max_length=128)
    # 检查适用的编程语言，必须与 Case 所用仓库相同。
    language: TaskPackLanguage
    # 展示给模型的工具描述，1 到 500 个字符的非空单行文本。
    description: str = Field(min_length=1, max_length=500)
    # 按摘要固定的检查镜像，格式见`_IMAGE_DIGEST`。
    image: str = Field(pattern=_IMAGE_DIGEST)
    # Container 内执行的程序绝对路径，格式见`_CONTAINER_PROGRAM`。
    program: str = Field(pattern=_CONTAINER_PROGRAM)
    # 传给程序的固定参数，最多 128 个；每个非空、不含 NUL、回车或换行，UTF-8 总字节数不超过 16 KiB。
    arguments: tuple[str, ...] = Field(default=(), max_length=128)
    # 单次检查的时限，单位为秒，1 到 3600，默认 120。
    timeout_seconds: int = Field(default=120, ge=1, le=3600, strict=True)
    # 检查进程输出的字节上限，1 KiB 到 8 MiB，默认 256 KiB。
    max_output_bytes: int = Field(default=256 * 1024, ge=1024, le=8 * 1024 * 1024, strict=True)
    # Container 可用的 CPU 核数，可以是小数，大于 0 且不超过 8，默认 1。
    cpu_limit: float = Field(default=1.0, gt=0, le=8, strict=True)
    # Container 的内存上限，单位为字节，16 MiB 到 8 GiB，默认 256 MiB。
    memory_bytes: int = Field(
        default=256 * 1024 * 1024,
        ge=16 * 1024 * 1024,
        le=8 * 1024 * 1024 * 1024,
        strict=True,
    )
    # Container 内允许的进程数上限，1 到 512，默认 64。
    process_limit: int = Field(default=64, ge=1, le=512, strict=True)
    # 网络模式，只能是`none`：检查在无网络的 Container 里执行。
    network_mode: Literal["none"] = "none"
    # 除本字段外全部字段的规范 JSON SHA-256，由`coding_eval_task_pack_profile_digest`计算。
    profile_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("version", "description")
    @classmethod
    def valid_text(cls, value: str) -> str:
        """校验版本与描述是非空单行文本；失败消息为“Task Pack文本必须是非空单行”。"""
        return _single_line(value)

    @field_validator("arguments")
    @classmethod
    def valid_arguments(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        """校验固定参数逐个合法，且总大小不超过上限。

        任一参数不是字符串、为空或含 NUL、回车、换行时报“Task Pack Profile参数无效”；全部参数的
        UTF-8 字节数之和超过 16384 字节时报“Task Pack Profile参数超过总大小上限”。
        """
        total = 0
        for value in values:
            if (
                type(value) is not str
                or not value
                or "\x00" in value
                or "\r" in value
                or "\n" in value
            ):
                raise ValueError("Task Pack Profile参数无效")
            total += len(value.encode("utf-8"))
        if total > 16 * 1024:
            raise ValueError("Task Pack Profile参数超过总大小上限")
        return values

    @model_validator(mode="after")
    def digest_matches(self) -> Self:
        """校验`profile_sha256`等于按其余字段重新计算的摘要。

        不一致时报“Task Pack Profile摘要不一致”。
        """
        if self.profile_sha256 != coding_eval_task_pack_profile_digest(self):
            raise ValueError("Task Pack Profile摘要不一致")
        return self


def coding_eval_task_pack_profile_digest(profile: CodingEvalTaskPackProfile) -> str:
    """计算检查 Profile 的摘要。

    Args:
        profile: 检查 Profile；可以是`model_construct`构造、尚未校验的候选对象。

    Returns:
        除`profile_sha256`外全部字段按 JSON 模式导出后的规范 JSON SHA-256，64 位小写十六进制。

    Raises:
        pydantic_core.PydanticSerializationError: 导出时出现序列化警告（例如字段类型与声明不符）时
            抛出，因为导出使用`warnings="error"`。
    """
    return digest(profile.model_dump(mode="json", exclude={"profile_sha256"}, warnings="error"))


def build_coding_eval_task_pack_profile(
    *,
    profile_id: str,
    version: str,
    language: TaskPackLanguage,
    description: str,
    image: str,
    program: str,
    arguments: tuple[str, ...],
    timeout_seconds: int = 120,
    max_output_bytes: int = 256 * 1024,
    cpu_limit: float = 1.0,
    memory_bytes: int = 256 * 1024 * 1024,
    process_limit: int = 64,
) -> CodingEvalTaskPackProfile:
    """构造并自校验一个固定Container检查Profile。

    流程：
    1. 用`model_construct`以全零占位摘要构造未校验的候选对象，`network_mode`固定为`none`；
    2. 对候选对象计算除`profile_sha256`外全部字段的摘要；
    3. 用候选字段与该摘要正式构造 Profile，全部字段在这一步按合同校验。

    Args:
        profile_id: Profile ID，格式见`_IDENTIFIER`。
        version: Profile 版本，1 到 128 个字符的非空单行文本。
        language: 检查适用的编程语言。
        description: 展示给模型的工具描述，1 到 500 个字符的非空单行文本。
        image: 按摘要固定的检查镜像，格式见`_IMAGE_DIGEST`。
        program: Container 内执行的程序绝对路径。
        arguments: 传给程序的固定参数，最多 128 个，UTF-8 总字节数不超过 16 KiB。
        timeout_seconds: 单次检查时限，单位为秒，1 到 3600。
        max_output_bytes: 检查进程输出的字节上限，1 KiB 到 8 MiB。
        cpu_limit: Container 可用的 CPU 核数，大于 0 且不超过 8。
        memory_bytes: Container 的内存上限，单位为字节，16 MiB 到 8 GiB。
        process_limit: Container 内允许的进程数上限，1 到 512。

    Returns:
        摘要已绑定、通过全部校验的检查 Profile。

    Raises:
        pydantic.ValidationError: 任一字段不满足合同时抛出。
    """

    candidate = CodingEvalTaskPackProfile.model_construct(
        profile_id=profile_id,
        version=version,
        language=language,
        description=description,
        image=image,
        program=program,
        arguments=arguments,
        timeout_seconds=timeout_seconds,
        max_output_bytes=max_output_bytes,
        cpu_limit=cpu_limit,
        memory_bytes=memory_bytes,
        process_limit=process_limit,
        network_mode="none",
        profile_sha256="0" * 64,
    )
    return CodingEvalTaskPackProfile(
        **candidate.model_dump(exclude={"profile_sha256"}),
        profile_sha256=coding_eval_task_pack_profile_digest(candidate),
    )


# Review 任务里一个必须被识别的问题，内嵌在`CodingEvalReviewOracle.required_findings`里。
# 物化时按`path`、行号范围与`evidence_sha256`核对 Archive 里的源码行，防止清单与源码脱节。
# 行号与摘要不交给模型，模型只从 Prompt 得知 Finding ID。
class CodingEvalReviewFinding(TaskPackContract):
    """Review任务中一个必须识别且可定位的确定性Finding。"""

    # Finding ID，格式见`_IDENTIFIER`；最终回答的`summary`必须以独立词元提到它。
    finding_id: str = Field(pattern=_IDENTIFIER)
    # 问题类别，取值见`ReviewFindingCategory`。
    category: ReviewFindingCategory
    # 严重程度，取值见`ReviewFindingSeverity`。
    severity: ReviewFindingSeverity
    # 问题所在源码文件，规范 POSIX 相对路径，相对 Workspace 根目录。
    path: str
    # 问题所在的第一行，从 1 开始，不超过 1000000。
    start_line: int = Field(ge=1, le=1_000_000)
    # 问题所在的最后一行（含），从 1 开始，不小于`start_line`，不超过文件行数。
    end_line: int = Field(ge=1, le=1_000_000)
    # 从`start_line`到`end_line`（含）各行原始字节（含行尾换行符）拼接后的 SHA-256。
    evidence_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        """校验源码路径是规范 POSIX 相对路径；失败消息为“Task Pack路径必须是规范POSIX相对路径”。"""
        return _relative_path(value)

    @model_validator(mode="after")
    def line_range_is_valid(self) -> Self:
        """校验`end_line`不小于`start_line`；否则报“Review Finding行号范围无效”。"""
        if self.end_line < self.start_line:
            raise ValueError("Review Finding行号范围无效")
        return self


# Review 任务的确定性判定依据（Schema 为`spec/coding-eval-review-oracle-v1.schema.json`），
# 内嵌在 Review 类 Case 的`review_oracle`字段。评分只要求最终回答提到每个 Finding ID，不使用模型
# 裁判。`oracle_sha256`是除自身外全部字段的规范 JSON SHA-256。
class CodingEvalReviewOracle(TaskPackContract):
    """不依赖LLM Judge的版本化Review任务确定性Oracle。"""

    # Oracle 合同版本，固定为`harnessix.coding-eval-review-oracle/v1`。
    spec_version: Literal["harnessix.coding-eval-review-oracle/v1"] = (
        "harnessix.coding-eval-review-oracle/v1"
    )
    # Oracle 内容的版本，从 1 开始。
    oracle_version: int = Field(ge=1)
    # 必须识别的 Finding，1 到 32 个，按`finding_id`唯一排序。
    required_findings: tuple[CodingEvalReviewFinding, ...] = Field(min_length=1, max_length=32)
    # 除本字段外全部字段的规范 JSON SHA-256，由`coding_eval_review_oracle_digest`计算。
    oracle_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def findings_are_canonical(self) -> Self:
        """校验 Finding 按 ID 唯一排序，且`oracle_sha256`与重新计算的摘要一致。

        Finding ID 重复或未排序时报“Review Finding必须按ID唯一排序”；摘要不一致时报“Review Oracle
        摘要不一致”。
        """
        identities = [item.finding_id for item in self.required_findings]
        if identities != sorted(set(identities)):
            raise ValueError("Review Finding必须按ID唯一排序")
        if self.oracle_sha256 != coding_eval_review_oracle_digest(self):
            raise ValueError("Review Oracle摘要不一致")
        return self


def coding_eval_review_oracle_digest(oracle: CodingEvalReviewOracle) -> str:
    """计算 Review Oracle 的摘要。

    Args:
        oracle: Review Oracle；可以是`model_construct`构造、尚未校验的候选对象。

    Returns:
        除`oracle_sha256`外全部字段按 JSON 模式导出后的规范 JSON SHA-256，64 位小写十六进制。

    Raises:
        pydantic_core.PydanticSerializationError: 导出时出现序列化警告时抛出。
    """
    return digest(oracle.model_dump(mode="json", exclude={"oracle_sha256"}, warnings="error"))


def build_coding_eval_review_oracle(
    *,
    oracle_version: int,
    required_findings: tuple[CodingEvalReviewFinding, ...],
) -> CodingEvalReviewOracle:
    """构造并自校验一个确定性Review Oracle。

    先以全零占位摘要构造未校验的候选对象，再计算摘要并正式构造，全部字段在正式构造时校验。

    Args:
        oracle_version: Oracle 内容的版本，从 1 开始。
        required_findings: 必须识别的 Finding，1 到 32 个，必须已按`finding_id`唯一排序。

    Returns:
        摘要已绑定、通过全部校验的 Review Oracle。

    Raises:
        pydantic.ValidationError: 字段不满足合同或 Finding 未按 ID 唯一排序时抛出。
    """

    candidate = CodingEvalReviewOracle.model_construct(
        oracle_version=oracle_version,
        required_findings=required_findings,
        oracle_sha256="0" * 64,
    )
    return CodingEvalReviewOracle(
        **candidate.model_dump(exclude={"oracle_sha256"}),
        oracle_sha256=coding_eval_review_oracle_digest(candidate),
    )


# Task Pack 里的一个 Case：把一个任务、任务类别、仓库与一个检查 Profile 绑定在一起；Review 类
# Case 另带 Review Oracle。Suite 计划按 Case 组织，Trial 按 Case 物化与执行。
class CodingEvalTaskPackCase(TaskPackContract):
    """Task Pack中任务、类别、仓库、检查Profile和Review Oracle的绑定。"""

    # Case ID，格式见`_IDENTIFIER`。
    case_id: str = Field(pattern=_IDENTIFIER)
    # 任务类别，取值见`EvalTaskKind`：`bug_fix`、`feature`、`refactor`、`test`、`review`。
    task_kind: EvalTaskKind
    # 引用的仓库 ID，必须存在于同一 Pack 的`repositories`里。
    repository_id: str = Field(pattern=_IDENTIFIER)
    # 引用的检查 Profile ID，必须存在于同一 Pack 的`profiles`里，且是任务唯一的必需 Profile。
    profile_id: str = Field(pattern=_IDENTIFIER)
    # 任务定义；其`repository`必须等于引用仓库的身份。
    task: CodingEvalTask
    # Review Oracle；`task_kind`为`review`时必须提供，其他类别必须为`None`。
    review_oracle: CodingEvalReviewOracle | None = None

    @model_validator(mode="after")
    def review_contract_is_explicit(self) -> Self:
        """校验 Review 类 Case 有且只有 Review 类 Case 带 Review Oracle；否则报“Review任务必须且只能
        绑定Review Oracle”。"""
        if (self.task_kind == "review") != (self.review_oracle is not None):
            raise ValueError("Review任务必须且只能绑定Review Oracle")
        return self


# 内置 Task Pack 的清单（Schema 为`spec/coding-eval-task-pack-v1.schema.json`），保存在包内
# `taskpacks/<目录>/manifest.json`，由`task_pack.builtin_coding_eval_task_pack`只读加载。
# 清单内的仓库、Profile 与 Case 互相引用，`pack_sha256`是除自身外全部字段的规范 JSON SHA-256，
# 加载、物化与组合 Suite 时都会重新核验。
class CodingEvalTaskPack(TaskPackContract):
    """可发布、可复核且禁止运行时命令注入的Task Pack v1。"""

    # Task Pack 合同版本，固定为`harnessix.coding-eval-task-pack/v1`。
    spec_version: Literal["harnessix.coding-eval-task-pack/v1"] = (
        "harnessix.coding-eval-task-pack/v1"
    )
    # Pack ID，格式见`_IDENTIFIER`，例如`harnessix-engineering`。
    pack_id: str = Field(pattern=_IDENTIFIER)
    # Pack 版本，从 1 开始；同一 ID 的不同版本是互不相同的不可变内容。
    pack_version: int = Field(ge=1)
    # 来源仓库，2 到 20 个，按`repository_id`唯一排序，至少覆盖两种语言。
    repositories: tuple[CodingEvalTaskPackRepository, ...] = Field(min_length=2, max_length=20)
    # 检查 Profile，2 到 32 个，按`profile_id`唯一排序。
    profiles: tuple[CodingEvalTaskPackProfile, ...] = Field(min_length=2, max_length=32)
    # Case，2 到 50 个，按`case_id`唯一排序；任务 ID 与版本的组合在 Pack 内唯一。
    cases: tuple[CodingEvalTaskPackCase, ...] = Field(min_length=2, max_length=50)
    # 清单生成时间，带时区。
    created_at: AwareDatetime
    # 除本字段外全部字段的规范 JSON SHA-256，由`coding_eval_task_pack_digest`计算。
    pack_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def pack_is_canonical_and_bound(self) -> Self:
        """校验清单的排序、覆盖面、Case 引用与摘要，第一项不满足即拒绝。

        1. 仓库、Profile、Case 各自按 ID 唯一排序，否则报“<类别>必须按ID唯一排序”；
        2. 仓库至少覆盖两种语言，否则报“Task Pack必须覆盖至少两种编程语言”；
        3. 逐个 Case 检查：任务 ID 与版本不重复（“Task Pack任务ID与版本必须唯一”）；引用的仓库与
           Profile 存在（“Task Pack Case引用不存在的仓库或Profile”）；任务仓库身份等于引用仓库
           （“Task Pack Case任务仓库身份不一致”）；Profile 语言等于仓库语言
           （“Task Pack Profile语言与仓库不一致”）；任务的必需 Profile 恰为引用的 Profile
           （“Task Pack任务必须精确绑定唯一固定Profile”）；
        4. `pack_sha256`等于重新计算的摘要，否则报“Task Pack摘要不一致”。
        """
        _require_sorted_unique(self.repositories, "repository_id", "Task Pack仓库")
        _require_sorted_unique(self.profiles, "profile_id", "Task Pack Profile")
        _require_sorted_unique(self.cases, "case_id", "Task Pack Case")
        if len({item.language for item in self.repositories}) < 2:
            raise ValueError("Task Pack必须覆盖至少两种编程语言")
        repositories = {item.repository_id: item for item in self.repositories}
        profiles = {item.profile_id: item for item in self.profiles}
        task_identities: set[tuple[str, int]] = set()
        for case in self.cases:
            repository = repositories.get(case.repository_id)
            profile = profiles.get(case.profile_id)
            identity = (case.task.task_id, case.task.task_version)
            if identity in task_identities:
                raise ValueError("Task Pack任务ID与版本必须唯一")
            task_identities.add(identity)
            if repository is None or profile is None:
                raise ValueError("Task Pack Case引用不存在的仓库或Profile")
            if case.task.repository != repository.repository:
                raise ValueError("Task Pack Case任务仓库身份不一致")
            if profile.language != repository.language:
                raise ValueError("Task Pack Profile语言与仓库不一致")
            if case.task.required_test_profiles != (profile.profile_id,):
                raise ValueError("Task Pack任务必须精确绑定唯一固定Profile")
        if self.pack_sha256 != coding_eval_task_pack_digest(self):
            raise ValueError("Task Pack摘要不一致")
        return self

    def repository(self, repository_id: str) -> CodingEvalTaskPackRepository:
        """按 ID 取出一个来源仓库。

        Args:
            repository_id: 仓库 ID。

        Returns:
            ID 相等的仓库。

        Raises:
            KeyError: 没有该 ID 时抛出，消息为“Task Pack仓库不存在”。
        """
        return _lookup(self.repositories, "repository_id", repository_id, "Task Pack仓库不存在")

    def profile(self, profile_id: str) -> CodingEvalTaskPackProfile:
        """按 ID 取出一个检查 Profile。

        Args:
            profile_id: Profile ID。

        Returns:
            ID 相等的 Profile。

        Raises:
            KeyError: 没有该 ID 时抛出，消息为“Task Pack Profile不存在”。
        """
        return _lookup(self.profiles, "profile_id", profile_id, "Task Pack Profile不存在")

    def case(self, case_id: str) -> CodingEvalTaskPackCase:
        """按 ID 取出一个 Case。

        Args:
            case_id: Case ID。

        Returns:
            ID 相等的 Case。

        Raises:
            KeyError: 没有该 ID 时抛出，消息为“Task Pack Case不存在”。
        """
        return _lookup(self.cases, "case_id", case_id, "Task Pack Case不存在")


def _require_sorted_unique(values: tuple[object, ...], field: str, label: str) -> None:
    """要求一组合同对象按某个 ID 字段唯一并升序排列。

    Args:
        values: 仓库、Profile 或 Case 元组。
        field: 作为 ID 的字段名，例如`repository_id`。
        label: 写进错误消息的类别名，例如“Task Pack仓库”。

    Raises:
        ValueError: ID 有重复或未排序时抛出，消息为“<label>必须按ID唯一排序”。
    """
    identities = [getattr(item, field) for item in values]
    if identities != sorted(set(identities)):
        raise ValueError(f"{label}必须按ID唯一排序")


def _lookup[T](values: tuple[T, ...], field: str, identity: str, message: str) -> T:
    """在元组里按字段值查找第一个匹配的对象。

    Args:
        values: 仓库、Profile 或 Case 元组。
        field: 用来比较的字段名。
        identity: 要查找的 ID。
        message: 找不到时`KeyError`携带的消息。

    Returns:
        第一个字段值等于`identity`的对象。

    Raises:
        KeyError: 没有匹配对象时抛出，消息为`message`。
    """
    for item in values:
        if getattr(item, field) == identity:
            return item
    raise KeyError(message)


def coding_eval_task_pack_digest(pack: CodingEvalTaskPack) -> str:
    """计算 Task Pack 清单的摘要。

    Args:
        pack: Task Pack 清单；可以是`model_construct`构造、尚未校验的候选对象。

    Returns:
        除`pack_sha256`外全部字段按 JSON 模式导出后的规范 JSON SHA-256，64 位小写十六进制。

    Raises:
        pydantic_core.PydanticSerializationError: 导出时出现序列化警告时抛出。
    """
    return digest(pack.model_dump(mode="json", exclude={"pack_sha256"}, warnings="error"))


def build_coding_eval_task_pack(
    *,
    pack_id: str,
    pack_version: int,
    repositories: tuple[CodingEvalTaskPackRepository, ...],
    profiles: tuple[CodingEvalTaskPackProfile, ...],
    cases: tuple[CodingEvalTaskPackCase, ...],
    created_at: AwareDatetime,
) -> CodingEvalTaskPack:
    """从已评审组成项构造并冻结Task Pack摘要。

    先以全零占位摘要构造未校验的候选对象，再计算摘要并正式构造；正式构造时执行
    `pack_is_canonical_and_bound`的全部检查。`scripts/generate_engineering_task_pack.py`用它生成
    内置 Pack 的清单。

    Args:
        pack_id: Pack ID，格式见`_IDENTIFIER`。
        pack_version: Pack 版本，从 1 开始。
        repositories: 来源仓库，2 到 20 个，按 ID 唯一排序。
        profiles: 检查 Profile，2 到 32 个，按 ID 唯一排序。
        cases: Case，2 到 50 个，按 ID 唯一排序。
        created_at: 清单生成时间，带时区。

    Returns:
        摘要已绑定、通过全部校验的 Task Pack 清单。

    Raises:
        pydantic.ValidationError: 组成项不满足合同或互相引用不一致时抛出。
    """

    candidate = CodingEvalTaskPack.model_construct(
        pack_id=pack_id,
        pack_version=pack_version,
        repositories=repositories,
        profiles=profiles,
        cases=cases,
        created_at=created_at,
        pack_sha256="0" * 64,
    )
    return CodingEvalTaskPack(
        **candidate.model_dump(exclude={"pack_sha256"}),
        pack_sha256=coding_eval_task_pack_digest(candidate),
    )


# 一个 Run 工作区的物化身份（Schema 为
# `spec/coding-eval-task-pack-materialization-v1.schema.json`），由物化器以 0600 权限写在 Run
# 目录的`materialization.json`（读取上限 128 KiB）。重开 Run 目录时按它核对 Pack、Case、任务与
# Git 身份，不一致则拒绝重开。
class CodingEvalTaskPackMaterialization(TaskPackContract):
    """一个Task Pack Case私有工作区的可恢复物化身份。"""

    # 物化清单合同版本，固定为`harnessix.coding-eval-task-pack-materialization/v1`。
    spec_version: Literal["harnessix.coding-eval-task-pack-materialization/v1"] = (
        "harnessix.coding-eval-task-pack-materialization/v1"
    )
    # Run ID，与 Run 目录名一致。
    run_id: UUID
    # Pack ID。
    pack_id: str = Field(pattern=_IDENTIFIER)
    # Pack 版本。
    pack_version: int = Field(ge=1)
    # Pack 清单摘要（`CodingEvalTaskPack.pack_sha256`）。
    pack_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # Case ID。
    case_id: str = Field(pattern=_IDENTIFIER)
    # 任务 ID，1 到 128 个字符。
    task_id: str = Field(min_length=1, max_length=128)
    # 任务版本，从 1 开始。
    task_version: int = Field(ge=1)
    # 任务指纹（`CodingEvalTask.fingerprint`）。
    task_fingerprint: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # 仓库 ID。
    repository_id: str = Field(pattern=_IDENTIFIER)
    # 仓库声明的来源提交 ID（`EvalRepository.source_revision`）。
    source_revision: GitObjectId
    # 仓库声明的基线树对象 ID（`CodingEvalTaskPackRepository.source_tree_oid`）。
    source_tree_oid: GitObjectId
    # 来源 Archive 的 SHA-256。
    source_archive_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # 物化后 Workspace 的 HEAD 提交 ID；物化器要求它等于`source_revision`。
    baseline_revision: GitObjectId
    # 物化后`git ls-tree -r -z --full-tree HEAD`原始输出的 SHA-256。
    baseline_tree_sha256: Revision = Field(pattern=r"^[0-9a-f]{64}$")
    # 物化后基线提交跟踪的文件数，1 到 100000。
    tracked_files: int = Field(ge=1, le=100_000)
    # 物化时读取的 Archive 字节数，1 字节到 64 MiB。
    archive_bytes: int = Field(ge=1, le=64 * 1024 * 1024)
    # Workspace 相对 Run 目录的子目录名，固定为`workspace`。
    workspace_directory: Literal["workspace"] = "workspace"
    # 物化状态，只有`ready`：清单只在 Workspace 物化并核对完成后写入。
    status: Literal["ready"] = "ready"
    # 物化完成的时间，带时区。
    created_at: AwareDatetime
