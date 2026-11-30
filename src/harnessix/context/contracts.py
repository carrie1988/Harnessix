"""Context规划的数据合同：指令片段、动态来源观测与快照、预算限额、规划输入与检查记录。

规划把运行时、用户、项目、Workspace、Git与环境片段按优先级与预算组合成模型指令（`context.engine`）。
Session只持久化无正文的检查记录（`ContextPrepared`）：各部分的估算量、片段的处理与来源快照的修订
摘要，正文本身不进入Session。已发布的版本冻结在`spec/context-*.schema.json`。

Token一律按估算器`utf8-bytes/v1`计：一个UTF-8字节计一个Token。
"""

from __future__ import annotations

import hashlib
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from harnessix.domain.models import ContractModel

# 各Context合同的spec_version取值。
CONTEXT_INSPECTION_VERSION: Literal["harnessix.context-inspection/v1"] = (
    "harnessix.context-inspection/v1"
)
CONTEXT_INSPECTION_V2: Literal["harnessix.context-inspection/v2"] = (
    "harnessix.context-inspection/v2"
)
CONTEXT_INSPECTION_V3: Literal["harnessix.context-inspection/v3"] = (
    "harnessix.context-inspection/v3"
)
CONTEXT_SOURCE_SNAPSHOT_VERSION: Literal["harnessix.context-source-snapshot/v1"] = (
    "harnessix.context-source-snapshot/v1"
)
CONTEXT_CONSISTENCY_VERSION: Literal["harnessix.context-consistency/v1"] = (
    "harnessix.context-consistency/v1"
)
# Token估算口径：一个UTF-8字节计一个Token（engine.estimate_tokens），写入每份检查记录。
CONTEXT_ESTIMATOR: Literal["utf8-bytes/v1"] = "utf8-bytes/v1"
# 小写十六进制SHA-256摘要。
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


# 指令片段的种类。种类决定信任级别、优先级与是否必选（engine._METADATA）：运行时与用户指令必选；
# 项目指令、Workspace、Git与环境信息按此优先级在预算内尽量放入，放不下的记为omitted_budget。
class ContextFragmentKind(StrEnum):
    RUNTIME_INSTRUCTION = "runtime_instruction"
    USER_INSTRUCTION = "user_instruction"
    PROJECT_INSTRUCTION = "project_instruction"
    WORKSPACE = "workspace"
    GIT = "git"
    ENVIRONMENT = "environment"


# 片段的信任级别，随片段渲染给模型；EXTERNAL用于Workspace、Git与环境这类观测到的外部内容。
class ContextTrust(StrEnum):
    RUNTIME = "runtime"
    USER = "user"
    PROJECT = "project"
    EXTERNAL = "external"


# 一段要放进模型指令的正文。source标明来源（如项目指令文件的相对路径），fragment_id由种类、来源与
# 正文导出，同一次规划内不可重复。
class ContextFragment(ContractModel):
    kind: ContextFragmentKind
    source: str = Field(min_length=1, max_length=4096)
    content: str = Field(min_length=1, max_length=262_144)

    @field_validator("source", "content")
    @classmethod
    def reject_nul_and_blank(cls, value: str) -> str:
        """来源与正文不能含NUL、不能全是空白，且必须能编码为UTF-8。"""
        if "\x00" in value or not value.strip():
            raise ValueError("Context Fragment 不允许空白或 NUL")
        try:
            value.encode()
        except UnicodeEncodeError:
            raise ValueError("Context Fragment 必须是有效 UTF-8 文本") from None
        return value

    @property
    def fragment_id(self) -> str:
        """种类、来源与正文（以NUL分隔）的SHA-256，作为片段在检查记录里的身份。"""
        encoded = f"{self.kind.value}\x00{self.source}\x00{self.content}".encode()
        return hashlib.sha256(encoded).hexdigest()


class ContextSourceDocument(ContractModel):
    """动态来源的一份瞬时正文；仅其无正文快照进入 Session。"""

    source: str = Field(min_length=1, max_length=4096)
    content: str = Field(max_length=262_144)
    revision: Digest

    @field_validator("source")
    @classmethod
    def valid_source(cls, value: str) -> str:
        """来源不能含NUL、不能全是空白，且必须能编码为UTF-8。"""
        if "\x00" in value or not value.strip():
            raise ValueError("Context Source 文档来源不允许空白或 NUL")
        try:
            value.encode()
        except UnicodeEncodeError:
            raise ValueError("Context Source 文档来源必须是有效 UTF-8 文本") from None
        return value

    @field_validator("content")
    @classmethod
    def valid_content(cls, value: str) -> str:
        """正文可以为空，但不能含NUL，且必须能编码为UTF-8。"""
        if "\x00" in value:
            raise ValueError("Context Source 文档正文不允许 NUL")
        try:
            value.encode()
        except UnicodeEncodeError:
            raise ValueError("Context Source 文档正文必须是有效 UTF-8 文本") from None
        return value


class ContextSourceObservation(ContractModel):
    """一次受控来源观测结果，不包含来源身份和信任级别。"""

    workspace_scope: Digest
    source_revision: Digest
    documents: tuple[ContextSourceDocument, ...] = Field(default_factory=tuple, max_length=64)

    @model_validator(mode="after")
    def unique_and_bounded(self) -> Self:
        """文档来源不可重复，正文总量不超过128 KiB。"""
        if len({document.source for document in self.documents}) != len(self.documents):
            raise ValueError("Context Source 文档来源重复")
        if sum(len(document.content.encode()) for document in self.documents) > 131_072:
            raise ValueError("Context Source 文档正文总量超过 128 KiB")
        return self


# ContextSourceDocument进入Session时的无正文快照：来源、修订摘要与正文字节数。fragment_id指向该文档
# 生成的片段；正文全是空白时不生成片段，为None。
class ContextSourceDocumentSnapshot(ContractModel):
    source: str = Field(min_length=1, max_length=4096)
    revision: Digest
    utf8_bytes: int = Field(ge=0, le=262_144)
    fragment_id: Digest | None = None

    @field_validator("source")
    @classmethod
    def valid_source(cls, value: str) -> str:
        """来源不能含NUL、不能全是空白，且必须能编码为UTF-8。"""
        if "\x00" in value or not value.strip():
            raise ValueError("Context Source 快照来源不允许空白或 NUL")
        try:
            value.encode()
        except UnicodeEncodeError:
            raise ValueError("Context Source 快照来源必须是有效 UTF-8 文本") from None
        return value


class ContextSourceSnapshot(ContractModel):
    """持久化的无正文来源快照，用于解释每个模型步骤实际观察了什么。"""

    spec_version: Literal["harnessix.context-source-snapshot/v1"] = CONTEXT_SOURCE_SNAPSHOT_VERSION
    source_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._/-]*$", max_length=128)
    kind: ContextFragmentKind
    status: Literal["available", "empty"]
    workspace_scope: Digest
    source_revision: Digest
    documents: tuple[ContextSourceDocumentSnapshot, ...] = Field(
        default_factory=tuple, max_length=64
    )

    @model_validator(mode="after")
    def status_matches_documents(self) -> Self:
        """available至少引用一个片段，empty不能引用片段；文档来源与片段身份都不可重复。"""
        fragment_ids = [document.fragment_id for document in self.documents if document.fragment_id]
        if self.status == "available" and not fragment_ids:
            raise ValueError("available Context Source 必须包含非空 Fragment")
        if self.status == "empty" and fragment_ids:
            raise ValueError("empty Context Source 不可包含 Fragment")
        if len({document.source for document in self.documents}) != len(self.documents):
            raise ValueError("Context Source 快照文档来源重复")
        if len(set(fragment_ids)) != len(fragment_ids):
            raise ValueError("Context Source 快照 Fragment 重复")
        return self


class ContextConsistencySnapshot(ContractModel):
    """多来源规划在一个有界窗口内完成稳定性复核的无正文证据。"""

    spec_version: Literal["harnessix.context-consistency/v1"] = CONTEXT_CONSISTENCY_VERSION
    strategy: Literal["optimistic-double-observation/v1"] = "optimistic-double-observation/v1"
    passes: Literal[2] = 2
    source_count: int = Field(ge=2, le=16)
    workspace_scope: Digest


# 模型Context窗口的预算（估算器口径）。窗口减去输出预留、Provider固定开销与安全余量，就是可用输入
# 预算，至少为1。
class ContextLimits(ContractModel):
    context_window_tokens: int = Field(ge=1024, le=10_000_000)
    reserved_output_tokens: int = Field(ge=1, le=1_000_000)
    provider_overhead_tokens: int = Field(default=512, ge=0, le=1_000_000)
    safety_margin_tokens: int = Field(default=1024, ge=0, le=1_000_000)

    @model_validator(mode="after")
    def leave_input_budget(self) -> Self:
        """可用输入预算必须至少为1个Token。"""
        if self.available_input_tokens < 1:
            raise ValueError("Context Window 必须为输入至少保留一个 Token")
        return self

    @property
    def available_input_tokens(self) -> int:
        """可用输入预算：窗口减去输出预留、Provider开销与安全余量。"""
        return (
            self.context_window_tokens
            - self.reserved_output_tokens
            - self.provider_overhead_tokens
            - self.safety_margin_tokens
        )


# 一次Context规划的输入：本步要发给模型的历史文档与工具定义文档（已序列化的文本），以及Thread、
# Turn、步骤与Workspace。规划只估算这些文档的大小，不改写它们。
class ContextBuildInput(ContractModel):
    thread_id: UUID
    turn_id: UUID
    model_step: int = Field(ge=1, le=1000)
    workspace: str = Field(min_length=1, max_length=4096)
    history_documents: tuple[str, ...] = Field(default_factory=tuple, max_length=8192)
    tool_documents: tuple[str, ...] = Field(default_factory=tuple, max_length=256)
    # 调用方按真实输入用量校准的本步输入上限（估算器口径）；只会放宽Planner的固定上限。
    input_limit_tokens: int | None = Field(default=None, ge=1, le=8_388_608, strict=True)

    @field_validator("workspace")
    @classmethod
    def absolute_workspace(cls, value: str) -> str:
        """Workspace必须是绝对路径。"""
        if not Path(value).is_absolute():
            raise ValueError("Context Workspace 必须使用绝对路径")
        return value

    @model_validator(mode="after")
    def bound_documents(self) -> Self:
        """文档不能含NUL、必须能编码为UTF-8，总量不超过8 MiB。"""
        documents = (*self.history_documents, *self.tool_documents)
        if any("\x00" in document for document in documents):
            raise ValueError("Context 文档不允许 NUL")
        try:
            size = sum(len(document.encode()) for document in documents)
        except UnicodeEncodeError:
            raise ValueError("Context 文档必须是有效 UTF-8 文本") from None
        if size > 8_388_608:
            raise ValueError("Context 文档总量超过 8 MiB")
        return self


# 规划对一个片段的处理记录（不含正文）：信任、优先级、是否必选、估算Token，以及放入还是因预算省略。
# estimated_tokens按正文计且至少为1；必选片段只能被放入。
class ContextFragmentDecision(ContractModel):
    fragment_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    kind: ContextFragmentKind
    source: str = Field(min_length=1, max_length=4096)
    trust: ContextTrust
    priority: int = Field(ge=100, le=600)
    required: bool
    estimated_tokens: int = Field(ge=1)
    disposition: Literal["included", "omitted_budget"]

    @model_validator(mode="after")
    def required_is_included(self) -> Self:
        """必选片段不能因预算省略。"""
        if self.required and self.disposition != "included":
            raise ValueError("必选 Context Fragment 不可因预算省略")
        return self


# 一个模型步骤的Context检查记录v1，没有动态来源时使用：限额、历史/工具/指令三部分的估算量、指令
# 正文的指纹与各片段的处理。只记大小与摘要，不含正文。
class ContextInspection(ContractModel):
    spec_version: Literal["harnessix.context-inspection/v1"] = CONTEXT_INSPECTION_VERSION
    model_step: int = Field(ge=1, le=1000)
    estimator: Literal["utf8-bytes/v1"] = CONTEXT_ESTIMATOR
    limits: ContextLimits
    available_input_tokens: int = Field(ge=1)
    history_tokens: int = Field(ge=0)
    tool_tokens: int = Field(ge=0)
    instruction_tokens: int = Field(ge=0)
    estimated_input_tokens: int = Field(ge=0)
    instruction_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    fragments: tuple[ContextFragmentDecision, ...] = Field(default_factory=tuple, max_length=128)

    @model_validator(mode="after")
    def internally_consistent(self) -> Self:
        """可用预算与限额一致，三部分之和等于总估算且不超过可用预算，片段身份不重复。"""
        if self.available_input_tokens != self.limits.available_input_tokens:
            raise ValueError("Context 可用预算与 Limits 不一致")
        expected = self.history_tokens + self.tool_tokens + self.instruction_tokens
        if self.estimated_input_tokens != expected:
            raise ValueError("Context 输入估算分项与总量不一致")
        if self.estimated_input_tokens > self.available_input_tokens:
            raise ValueError("Context 检查记录超过可用输入预算")
        if len({fragment.fragment_id for fragment in self.fragments}) != len(self.fragments):
            raise ValueError("Context Fragment 决策身份重复")
        return self


# 检查记录v2：单个动态来源的规划，另记录来源快照。来源文档引用的片段都必须出现在片段决定里，
# 种类、来源与大小一致。
class ContextInspectionV2(ContractModel):
    spec_version: Literal["harnessix.context-inspection/v2"] = CONTEXT_INSPECTION_V2
    model_step: int = Field(ge=1, le=1000)
    estimator: Literal["utf8-bytes/v1"] = CONTEXT_ESTIMATOR
    limits: ContextLimits
    available_input_tokens: int = Field(ge=1)
    history_tokens: int = Field(ge=0)
    tool_tokens: int = Field(ge=0)
    instruction_tokens: int = Field(ge=0)
    estimated_input_tokens: int = Field(ge=0)
    instruction_fingerprint: Digest
    fragments: tuple[ContextFragmentDecision, ...] = Field(default_factory=tuple, max_length=128)
    sources: tuple[ContextSourceSnapshot, ...] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def internally_consistent(self) -> Self:
        """v1的规则之外：来源身份不重复，每个片段至多属于一个来源，且与来源文档快照一致。"""
        if self.available_input_tokens != self.limits.available_input_tokens:
            raise ValueError("Context 可用预算与 Limits 不一致")
        expected = self.history_tokens + self.tool_tokens + self.instruction_tokens
        if self.estimated_input_tokens != expected:
            raise ValueError("Context 输入估算分项与总量不一致")
        if self.estimated_input_tokens > self.available_input_tokens:
            raise ValueError("Context 检查记录超过可用输入预算")
        decisions = {fragment.fragment_id: fragment for fragment in self.fragments}
        if len(decisions) != len(self.fragments):
            raise ValueError("Context Fragment 决策身份重复")
        if len({source.source_id for source in self.sources}) != len(self.sources):
            raise ValueError("Context Source 身份重复")
        source_fragments = [
            document.fragment_id
            for source in self.sources
            for document in source.documents
            if document.fragment_id is not None
        ]
        if len(set(source_fragments)) != len(source_fragments):
            raise ValueError("Context Fragment 不可属于多个 Source")
        if not set(source_fragments).issubset(decisions):
            raise ValueError("Context Source 快照引用了未知 Fragment")
        for source in self.sources:
            for document in source.documents:
                if document.fragment_id is None:
                    continue
                decision = decisions[document.fragment_id]
                if (
                    decision.kind != source.kind
                    or decision.source != document.source
                    or decision.estimated_tokens != max(1, document.utf8_bytes)
                ):
                    raise ValueError("Context Source 文档快照与 Fragment 决策不一致")
        return self


# 检查记录v3：多个动态来源的规划，另带一致性快照，证明各来源在同一Workspace范围内经两次观测保持
# 不变（sources.SourcedContextEngine）。
class ContextInspectionV3(ContractModel):
    spec_version: Literal["harnessix.context-inspection/v3"] = CONTEXT_INSPECTION_V3
    model_step: int = Field(ge=1, le=1000)
    estimator: Literal["utf8-bytes/v1"] = CONTEXT_ESTIMATOR
    limits: ContextLimits
    available_input_tokens: int = Field(ge=1)
    history_tokens: int = Field(ge=0)
    tool_tokens: int = Field(ge=0)
    instruction_tokens: int = Field(ge=0)
    estimated_input_tokens: int = Field(ge=0)
    instruction_fingerprint: Digest
    fragments: tuple[ContextFragmentDecision, ...] = Field(default_factory=tuple, max_length=128)
    sources: tuple[ContextSourceSnapshot, ...] = Field(min_length=2, max_length=16)
    consistency: ContextConsistencySnapshot

    @model_validator(mode="after")
    def internally_consistent(self) -> Self:
        """v2的规则之外：一致性快照的来源数与Workspace范围必须与各来源一致。"""
        if self.available_input_tokens != self.limits.available_input_tokens:
            raise ValueError("Context 可用预算与 Limits 不一致")
        expected = self.history_tokens + self.tool_tokens + self.instruction_tokens
        if self.estimated_input_tokens != expected:
            raise ValueError("Context 输入估算分项与总量不一致")
        if self.estimated_input_tokens > self.available_input_tokens:
            raise ValueError("Context 检查记录超过可用输入预算")
        decisions = {fragment.fragment_id: fragment for fragment in self.fragments}
        if len(decisions) != len(self.fragments):
            raise ValueError("Context Fragment 决策身份重复")
        if len({source.source_id for source in self.sources}) != len(self.sources):
            raise ValueError("Context Source 身份重复")
        source_fragments = [
            document.fragment_id
            for source in self.sources
            for document in source.documents
            if document.fragment_id is not None
        ]
        if len(set(source_fragments)) != len(source_fragments):
            raise ValueError("Context Fragment 不可属于多个 Source")
        if not set(source_fragments).issubset(decisions):
            raise ValueError("Context Source 快照引用了未知 Fragment")
        for source in self.sources:
            for document in source.documents:
                if document.fragment_id is None:
                    continue
                decision = decisions[document.fragment_id]
                if (
                    decision.kind != source.kind
                    or decision.source != document.source
                    or decision.estimated_tokens != max(1, document.utf8_bytes)
                ):
                    raise ValueError("Context Source 文档快照与 Fragment 决策不一致")
        if self.consistency.source_count != len(self.sources):
            raise ValueError("Context 一致性来源数量不匹配")
        if any(
            source.workspace_scope != self.consistency.workspace_scope for source in self.sources
        ):
            raise ValueError("Context Source Workspace scope不一致")
        return self


# 按spec_version区分的三版检查记录。
ContextInspectionRecord = Annotated[
    ContextInspection | ContextInspectionV2 | ContextInspectionV3,
    Field(discriminator="spec_version"),
]


# 一次Context规划的结果：要放进模型请求的指令正文（可能为空）及其检查记录。只有检查记录写入Session，
# 指令正文不持久化。
class PreparedContext(ContractModel):
    instructions: str | None = Field(default=None, max_length=1_000_000)
    inspection: ContextInspectionRecord

    @model_validator(mode="after")
    def fingerprint_matches(self) -> Self:
        """指令指纹必须是指令正文的SHA-256；没有指令当且仅当指令Token估算为0。"""
        expected = hashlib.sha256((self.instructions or "").encode()).hexdigest()
        if self.inspection.instruction_fingerprint != expected:
            raise ValueError("Context 指令与检查指纹不一致")
        if (self.instructions is None) != (self.inspection.instruction_tokens == 0):
            raise ValueError("空 Context 指令与 Token 估算不一致")
        return self


# 把一个模型步骤的Context检查记录写进Session的事件（v10起），只能在PREPARING_CONTEXT为下一步骤记录
# 一次。
class ContextPrepared(ContractModel):
    type: Literal["context_prepared"] = "context_prepared"
    inspection: ContextInspectionRecord
