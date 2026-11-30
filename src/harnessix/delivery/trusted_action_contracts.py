"""Trusted Workspace Patch：定义模型可提交的严格输入与Review JSONL合同。"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import ConfigDict, Field, TypeAdapter, field_validator, model_validator
from pydantic_core import PydanticCustomError

from harnessix.delivery.contracts import (
    FileMode,
    WorkspaceDiffEntry,
    WorkspaceTransactionPlan,
)
from harnessix.delivery.preserved_mode_contracts import (
    WorkspaceDiffEntryV2,
    preserves_file_modes,
)
from harnessix.domain.models import ContractModel
from harnessix.execution.public_tool_contracts import (
    MAX_WORKSPACE_PATCH_FILES as MAX_WORKSPACE_PATCH_FILES,
)
from harnessix.execution.public_tool_contracts import (
    PublicWorkspacePatchOutput as PublicWorkspacePatchOutput,
)
from harnessix.patches.contracts import ExactEdit
from harnessix.tools.contracts import Revision

# 一次补丁调用里content、old_text与new_text的UTF-8字节总和上限；也是单个content的上限。
MAX_WORKSPACE_PATCH_INPUT_BYTES = 512 * 1024
# Review JSONL全文的字节上限。
MAX_WORKSPACE_ACTION_REVIEW_BYTES = 1024 * 1024
# Review正文每个分块的字符数上限。
MAX_REVIEW_CHUNK_CHARACTERS = 3000


# 每种操作必须给出与不得给出的字段，以及写给模型的一句用法；反馈只含操作名与字段名，不含调用值。
_OPERATION_FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...], str]] = {
    "create": (
        ("content", "mode"),
        ("expected_sha256", "edits"),
        "create writes a new file from its complete content with mode 420 or 493",
    ),
    "replace": (
        ("expected_sha256", "content", "mode"),
        ("edits",),
        "replace rewrites a whole file from its complete new content with mode 420 or 493; "
        "to change part of a file use operation edit with edits",
    ),
    "edit": (
        ("expected_sha256", "edits"),
        ("content", "mode"),
        "edit changes parts of an existing file through edits (old_text/new_text pairs) "
        "and keeps the file mode",
    ),
    "delete": (("expected_sha256",), ("content", "edits", "mode"), "delete removes one file"),
}
# 缺少`expected_sha256`时追加给模型的一句英文提示：该值取自`read_file`返回的`content_sha256`。
_SHA_SOURCE = "expected_sha256 is the content_sha256 that read_file returned for this file"


def _operation_shape_problem(item: WorkspacePatchFile) -> str | None:
    """文件项缺了哪些必填字段、多了哪些不该给的字段；合规时为None。返回写给模型的英文说明。

    Args:
        item: 已通过字段级校验的文件项。

    Returns:
        合规时为`None`；否则为一句英文说明：列出缺少与不该出现的字段名、该操作的用法，缺少
        `expected_sha256`时另附它的来源。说明只含操作名与字段名，不含调用里的值。
    """
    required, forbidden, usage = _OPERATION_FIELDS[item.operation]
    missing = [name for name in required if getattr(item, name) is None]
    unexpected = [name for name in forbidden if getattr(item, name) is not None]
    if not missing and not unexpected:
        return None
    found = [f"is missing {', '.join(missing)}"] if missing else []
    if unexpected:
        found.append(f"must not include {', '.join(unexpected)}")
    hints = [usage, *([_SHA_SOURCE] if "expected_sha256" in missing else [])]
    return f"this {item.operation} entry {' and '.join(found)}; {'; '.join(hints)}"


# 模型为一个文件提交的修改意图。由Router按输入合同解码；resolve_workspace_patch据它声明资源，
# Planner据它算出事务成员。校验器保证：content是不含异常控制字符的UTF-8文本；四种操作各自
# 必须给出与不得给出的字段组合（见_OPERATION_FIELDS）。
class WorkspacePatchFile(ContractModel):
    """一个带来源前置条件的创建、精确编辑、完整替换或删除意图。"""

    # 公开原组合校验的条件；字段默认值与实际解码仍由下方原模型负责。
    model_config = ConfigDict(
        json_schema_extra={
            "oneOf": [
                {
                    "properties": {
                        "operation": {"const": "create"},
                        "expected_sha256": {"type": "null"},
                        "content": {"type": "string"},
                        "edits": {"type": "null"},
                        "mode": {"type": "integer"},
                    },
                    "required": ["content", "mode"],
                },
                {
                    "properties": {
                        "operation": {"const": "replace"},
                        "expected_sha256": {"type": "string"},
                        "content": {"type": "string"},
                        "edits": {"type": "null"},
                        "mode": {"type": "integer"},
                    },
                    "required": ["expected_sha256", "content", "mode"],
                },
                {
                    "properties": {
                        "operation": {"const": "edit"},
                        "expected_sha256": {"type": "string"},
                        "content": {"type": "null"},
                        "edits": {"type": "array", "minItems": 1, "maxItems": 32},
                        "mode": {"type": "null"},
                    },
                    "required": ["expected_sha256", "edits"],
                },
                {
                    "properties": {
                        "operation": {"const": "delete"},
                        "expected_sha256": {"type": "string"},
                        "content": {"type": "null"},
                        "edits": {"type": "null"},
                        "mode": {"type": "null"},
                    },
                    "required": ["expected_sha256"],
                },
            ]
        }
    )

    # 操作：create新建、edit精确编辑、replace整文件替换、delete删除。
    operation: Literal["create", "edit", "replace", "delete"]
    # 模型给出的相对路径（尚未规范化），1～4096个字符；规范化与保护路径检查在规划时进行。
    path: str = Field(min_length=1, max_length=4096)
    # 文件当前完整正文的SHA-256；edit、replace、delete必填，create不得给出。
    expected_sha256: Revision | None = Field(
        default=None,
        description="replace/delete必填，使用可信读取返回的完整SHA-256；create省略或null。",
    )
    # 完整新正文（不是Diff）；create与replace必填，可为空字符串；UTF-8不超过 512 KiB。
    content: str | None = Field(
        default=None,
        max_length=MAX_WORKSPACE_PATCH_INPUT_BYTES,
        description="create/replace必填且非null，提供完整新文件正文，可为空字符串；delete省略或null。",
    )
    # 精确编辑列表，1～32项；只有edit必填，其他操作不得给出。
    edits: tuple[ExactEdit, ...] | None = Field(
        default=None,
        min_length=1,
        max_length=32,
        description="edit必填；每项old_text必须在完整前镜像中唯一，编辑间不得重叠。",
    )
    # 新文件的权限：420（0644）或493（0755）；create与replace必填，edit沿用现有文件的真实权限。
    mode: FileMode | None = Field(
        default=None,
        description="create/replace必填且非null，JSON十进制整数420或493；Windows只支持420；delete省略或null。",
    )

    @field_validator("content")
    @classmethod
    def safe_utf8_text(cls, value: str | None) -> str | None:
        """校验content是不超过上限的合法UTF-8文本，且不含制表、回车、换行以外的控制字符。"""
        if value is None:
            return None
        try:
            body = value.encode("utf-8", errors="strict")
        except UnicodeError:
            raise _content_error() from None
        if len(body) > MAX_WORKSPACE_PATCH_INPUT_BYTES or any(
            (ord(character) < 32 and character not in "\t\r\n") or ord(character) == 127
            for character in value
        ):
            raise _content_error()
        return value

    @model_validator(mode="after")
    def operation_shape(self) -> Self:
        """校验该操作必须给出的字段都有、不得给出的字段都没有。"""
        problem = _operation_shape_problem(self)
        if problem is not None:
            raise PydanticCustomError("harnessix_workspace_patch_operation_shape", problem)
        return self


def _content_error() -> PydanticCustomError:
    """构造`content`不合法时的固定错误（类型`harnessix_workspace_patch_content_invalid`）。

    Returns:
        措辞固定、不含输入值的Pydantic自定义错误。
    """
    # 固定措辞的harnessix_错误可原样反馈给模型（参数反馈白名单），不含输入值。
    return PydanticCustomError(
        "harnessix_workspace_patch_content_invalid",
        "content must be valid UTF-8 text of at most 512 KiB without control characters "
        "other than tab, CR and LF",
    )


# 内置补丁Tool的输入：一批文件修改。规范化后的JSON冻结在Route计划的调用参数里，
# 审批前的事务规划与执行时的核对都从它重新推出事务成员。
# 校验器保证：同一路径只出现一次；全部正文与编辑文本的总字节不超过上限。
class WorkspacePatchInput(ContractModel):
    """模型可见的多文件事务提案；宿主持有事务、租约和Artifact身份。"""

    # 输入合同版本。
    spec_version: Literal["harnessix.workspace-patch-input/v2"] = (
        "harnessix.workspace-patch-input/v2"
    )
    # 本批的文件项，1～16项（`MAX_WORKSPACE_PATCH_FILES`），同一路径只能出现一次。
    files: tuple[WorkspacePatchFile, ...] = Field(
        min_length=1,
        max_length=MAX_WORKSPACE_PATCH_FILES,
    )

    @model_validator(mode="after")
    def bounded_unique_files(self) -> Self:
        """校验同一路径只出现一次，且全部正文与编辑文本的总字节不超过上限。"""
        total = sum(
            len((item.content or "").encode("utf-8"))
            + sum(
                len(edit.old_text.encode("utf-8")) + len(edit.new_text.encode("utf-8"))
                for edit in (item.edits or ())
            )
            for item in self.files
        )
        first_use: dict[str, int] = {}
        for index, item in enumerate(self.files):
            first = first_use.setdefault(item.path, index)
            if first != index:
                raise PydanticCustomError(
                    "harnessix_workspace_patch_duplicate_path",
                    f"files[{first}] and files[{index}] target the same path; a path may appear "
                    "only once per call, so put every change to that file into one entry",
                )
        if total > MAX_WORKSPACE_PATCH_INPUT_BYTES:
            raise PydanticCustomError(
                "harnessix_workspace_patch_too_large",
                "content, old_text and new_text together exceed 512 KiB; "
                "send the changes in several smaller calls",
            )
        return self


class WorkspaceActionReviewSummary(ContractModel):
    """Review首记录；绑定完整Delivery计划和原始Diff摘要。"""

    # 记录种类，固定为`summary`；JSONL解析按它区分三类记录。
    record_type: Literal["summary"] = "summary"
    # Review格式版本；v2见`WorkspaceActionReviewSummaryV2`。
    spec_version: Literal["harnessix.workspace-action-review/v1"] = (
        "harnessix.workspace-action-review/v1"
    )
    # 被审阅的事务ID（等于Route的计划ID）。
    transaction_id: UUID
    # 被审阅的事务计划指纹。
    plan_fingerprint: Revision
    # 计划来源快照的`revision`。
    workspace_revision: Revision
    # 文件条目数，等于Diff条目数，1～16。
    file_count: int = Field(ge=1, le=MAX_WORKSPACE_PATCH_FILES)
    # 完整Diff正文的UTF-8字节数，1字节～64 MiB。
    diff_utf8_bytes: int = Field(ge=1, le=64 * 1024 * 1024)
    # 完整Diff正文的SHA-256。
    diff_sha256: Revision
    # 恒为`True`：Review总是包含完整Diff，不做截断。
    complete: Literal[True] = True


class WorkspaceActionReviewEntry(ContractModel):
    """Review文件级记录；不重复保存文件正文。"""

    # 记录种类，固定为`entry`。
    record_type: Literal["entry"] = "entry"
    # 条目在Diff里的下标，从0开始连续编号。
    index: int = Field(ge=0, lt=MAX_WORKSPACE_PATCH_FILES)
    # 该文件的结构化Diff条目（变化种类、路径、前后版本、是否二进制）。
    entry: WorkspaceDiffEntry


class WorkspaceActionReviewChunk(ContractModel):
    """Review正文分块；每条记录可由Artifact分页独立读取。"""

    # 记录种类，固定为`text`。
    record_type: Literal["text"] = "text"
    # 分块序号，从0开始连续编号。
    sequence: int = Field(ge=0, le=10_000)
    # Diff正文的一段，1～3000个Unicode字符；全部分块按序拼接即完整Diff。
    text: str = Field(min_length=1, max_length=MAX_REVIEW_CHUNK_CHARACTERS)


# Review JSONL里任意一行的类型：按`record_type`区分摘要、文件条目与正文分块（v1）。
WorkspaceActionReviewRecord = Annotated[
    WorkspaceActionReviewSummary | WorkspaceActionReviewEntry | WorkspaceActionReviewChunk,
    Field(discriminator="record_type"),
]
# 逐行解析v1 Review JSONL的类型适配器。
_RECORD_ADAPTER: TypeAdapter[WorkspaceActionReviewRecord] = TypeAdapter(WorkspaceActionReviewRecord)


class WorkspaceActionReviewSummaryV2(WorkspaceActionReviewSummary):
    """保留文件权限代际计划的Review首记录（ADR 0068第2版）；其余字段与v1相同。"""

    # Review格式版本v2，只用于保留权限代际的计划。
    spec_version: Literal["harnessix.workspace-action-review/v2"] = (
        "harnessix.workspace-action-review/v2"  # type: ignore[assignment]
    )


# 保留权限代际的Review文件记录：条目是WorkspaceDiffEntryV2；其余同WorkspaceActionReviewEntry。
class WorkspaceActionReviewEntryV2(WorkspaceActionReviewEntry):
    # 保留权限代际的结构化Diff条目（权限可为0～0777）。
    entry: WorkspaceDiffEntryV2


# Review JSONL里任意一行的类型（v2）：摘要与条目用v2类型，正文分块与v1相同。
WorkspaceActionReviewRecordV2 = Annotated[
    WorkspaceActionReviewSummaryV2 | WorkspaceActionReviewEntryV2 | WorkspaceActionReviewChunk,
    Field(discriminator="record_type"),
]
# 逐行解析v2 Review JSONL的类型适配器。
_RECORD_ADAPTER_V2: TypeAdapter[WorkspaceActionReviewRecordV2] = TypeAdapter(
    WorkspaceActionReviewRecordV2
)


# 一份Review的完整文档：首记录、每个文件一条元数据、若干正文分块。由
# build_workspace_action_review从完整Diff生成，编码为JSONL后作为Artifact发布；
# parse_workspace_action_review把JSONL严格还原。事务执行器以JSONL的SHA-256作为结论的
# artifact_sha256。校验器保证：条目数与首记录一致，条目与分块的序号连续，分块拼出的正文与
# 首记录声明的字节数和摘要一致。
class WorkspaceActionReviewDocument(ContractModel):
    """可重建原Diff且满足Artifact单记录和总量边界的JSONL文档。"""

    # 首记录：事务、计划指纹与完整Diff的大小和摘要。
    summary: WorkspaceActionReviewSummary
    # 每个文件一条元数据，按下标排列。
    entries: tuple[WorkspaceActionReviewEntry, ...]
    # Diff正文的分块，按序号排列，至少一块。
    chunks: tuple[WorkspaceActionReviewChunk, ...]

    @model_validator(mode="after")
    def complete_document(self) -> Self:
        """校验条目数、条目与分块的序号连续，以及分块拼出的正文与首记录声明的字节数和摘要一致。"""
        text = "".join(item.text for item in self.chunks)
        encoded = text.encode("utf-8")
        if (
            len(self.entries) != self.summary.file_count
            or tuple(item.index for item in self.entries) != tuple(range(len(self.entries)))
            or tuple(item.sequence for item in self.chunks) != tuple(range(len(self.chunks)))
            or not self.chunks
            or len(encoded) != self.summary.diff_utf8_bytes
            or hashlib.sha256(encoded).hexdigest() != self.summary.diff_sha256
        ):
            raise ValueError("Workspace Action Review记录不完整")
        return self

    def to_jsonl(self) -> bytes:
        """编码为规范JSONL：首记录、各文件记录、各正文分块依次各占一行。

        Returns:
            JSONL正文（UTF-8），每行一条规范JSON并以换行结尾；不超过 1 MiB。

        Raises:
            ValueError: 全文超过`MAX_WORKSPACE_ACTION_REVIEW_BYTES`。
        """
        from harnessix.delivery.review_jsonl import encode_review_records

        return encode_review_records(
            (self.summary, *self.entries, *self.chunks),
            checkpoint=lambda: None,
            max_bytes=MAX_WORKSPACE_ACTION_REVIEW_BYTES,
        )


# 保留权限代际的Review文档：首记录与文件记录用各自的v2类型，完整性校验沿用原文档。
class WorkspaceActionReviewDocumentV2(WorkspaceActionReviewDocument):
    # v2首记录。
    summary: WorkspaceActionReviewSummaryV2
    # v2文件条目。
    entries: tuple[WorkspaceActionReviewEntryV2, ...]


def build_workspace_action_review(
    plan: WorkspaceTransactionPlan,
    entries: tuple[WorkspaceDiffEntry, ...],
    text: str,
) -> WorkspaceActionReviewDocument:
    """把完整Diff确定性转换为摘要、文件元数据和可分页正文。

    计划保留0644/0755以外的权限时使用v2的摘要、条目与文档类型，否则用v1。返回前编码一次
    JSONL，超过 1 MiB 时在这里失败，而不是在发布Artifact时才失败。

    Args:
        plan: 被审阅的事务计划。
        entries: 由同一计划生成的结构化Diff条目。
        text: 完整Diff正文。

    Returns:
        完整校验过的Review文档。

    Raises:
        UnicodeError: `text`不能严格编码为UTF-8。
        ValueError: JSONL超过`MAX_WORKSPACE_ACTION_REVIEW_BYTES`，或文档校验失败
            （`pydantic.ValidationError`是`ValueError`的子类）。
    """

    body = text.encode("utf-8", errors="strict")
    summary_type: type[WorkspaceActionReviewSummary] = WorkspaceActionReviewSummary
    entry_type: type[WorkspaceActionReviewEntry] = WorkspaceActionReviewEntry
    document_type: type[WorkspaceActionReviewDocument] = WorkspaceActionReviewDocument
    if preserves_file_modes(plan):
        summary_type = WorkspaceActionReviewSummaryV2
        entry_type = WorkspaceActionReviewEntryV2
        document_type = WorkspaceActionReviewDocumentV2
    summary = summary_type(
        transaction_id=plan.transaction_id,
        plan_fingerprint=plan.fingerprint,
        workspace_revision=plan.source.revision,
        file_count=len(entries),
        diff_utf8_bytes=len(body),
        diff_sha256=hashlib.sha256(body).hexdigest(),
    )
    document = document_type(
        summary=summary,
        entries=tuple(entry_type(index=index, entry=entry) for index, entry in enumerate(entries)),
        chunks=tuple(
            WorkspaceActionReviewChunk(sequence=index, text=chunk)
            for index, chunk in enumerate(_chunks(text))
        ),
    )
    # 在交给Artifact Store前执行总量校验，避免创建不可发布的审批请求。
    document.to_jsonl()
    return document


def parse_workspace_action_review(body: bytes) -> WorkspaceActionReviewDocument:
    """严格解析Review JSONL并重新验证记录顺序、正文摘要和总量。

    流程：检查类型与 1 MiB 上限；严格UTF-8解码且必须以换行结尾；按第一行判断v1或v2；逐行解析；
    按“摘要、条目、分块”的顺序拆分并构造文档；最后重新编码，必须与输入逐字节相同。

    Args:
        body: Review JSONL的完整字节。

    Returns:
        解析并校验后的Review文档（v1或v2类型）。

    Raises:
        ValueError: 任一步不成立；消息为“Workspace Action Review正文无效”（类型或大小）或
            “Workspace Action Review JSONL无效”（其余情况）。
    """

    if type(body) is not bytes or len(body) > MAX_WORKSPACE_ACTION_REVIEW_BYTES:
        raise ValueError("Workspace Action Review正文无效")
    try:
        text = body.decode("utf-8", errors="strict")
        if not text.endswith("\n"):
            raise ValueError
        lines = text.splitlines()
        is_preserved_mode = _is_preserved_mode_review(lines)
        adapter = _RECORD_ADAPTER_V2 if is_preserved_mode else _RECORD_ADAPTER
        document_type: type[WorkspaceActionReviewDocument] = (
            WorkspaceActionReviewDocumentV2 if is_preserved_mode else WorkspaceActionReviewDocument
        )
        decoded = tuple(adapter.validate_json(line) for line in lines)
        summary, entries, chunks = _split_review_records(decoded)
        document = document_type(summary=summary, entries=entries, chunks=chunks)
        # 重新序列化必须逐字节等于输入：拒绝等价但写法不同的JSON（键序、空白、转义）。
        if document.to_jsonl() != body:
            raise ValueError
        return document
    except (UnicodeError, ValueError, TypeError):
        raise ValueError("Workspace Action Review JSONL无效") from None


def _is_preserved_mode_review(lines: list[str]) -> bool:
    """判断Review是否是保留权限代际：第一行是`spec_version`为`workspace-action-review/v2`的对象。

    Args:
        lines: JSONL按行拆分后的文本。

    Returns:
        第一行是v2首记录时为`True`；没有行或不是v2时为`False`。

    Raises:
        ValueError: 第一行不是合法JSON。
    """
    first = json.loads(lines[0]) if lines else None
    return (
        isinstance(first, dict)
        and first.get("spec_version") == "harnessix.workspace-action-review/v2"
    )


def _split_review_records(
    decoded: tuple[object, ...],
) -> tuple[
    WorkspaceActionReviewSummary,
    tuple[WorkspaceActionReviewEntry, ...],
    tuple[WorkspaceActionReviewChunk, ...],
]:
    """把解码后的记录拆成摘要、条目与正文分块，并要求它们按这个顺序排列。

    第一条必须是摘要；其后先是全部条目，再是全部分块，两类不能交错，也不能出现第二条摘要。

    Args:
        decoded: 逐行解析出的记录，保持原顺序。

    Returns:
        `(摘要, 条目元组, 分块元组)`。

    Raises:
        ValueError: 记录为空、第一条不是摘要，或顺序不符。
    """
    if not decoded or not isinstance(decoded[0], WorkspaceActionReviewSummary):
        raise ValueError
    entries = tuple(item for item in decoded[1:] if isinstance(item, WorkspaceActionReviewEntry))
    chunks = tuple(item for item in decoded[1:] if isinstance(item, WorkspaceActionReviewChunk))
    if decoded != (decoded[0], *entries, *chunks):
        raise ValueError
    return decoded[0], entries, chunks


def _chunks(text: str) -> tuple[str, ...]:
    """把正文按字符数切成不超过`MAX_REVIEW_CHUNK_CHARACTERS`的分块；拼接起来就是原文。

    Args:
        text: 完整Diff正文。

    Returns:
        每块3000个Unicode字符（最后一块可以更短）；`text`为空时为空元组。
    """
    return tuple(
        text[index : index + MAX_REVIEW_CHUNK_CHARACTERS]
        for index in range(0, len(text), MAX_REVIEW_CHUNK_CHARACTERS)
    )
