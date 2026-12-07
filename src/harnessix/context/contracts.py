"""Context规划的数据合同：指令片段、动态来源观测与快照、预算限额、规划输入与检查记录。

规划把运行时、用户、项目、Workspace、Git与环境片段按优先级与预算组合成模型指令（`context.engine`）。
Session只持久化无正文的检查记录（`ContextPrepared`）：各部分的估算量、片段的处理与来源快照的修订
摘要，正文本身不进入Session。已发布的版本冻结在`spec/context-*.schema.json`。

单位：本模块的预算与估算字段名以`_tokens`结尾，这些名字属于持久格式，沿用旧名；除
`ContextLimits.reserved_output_tokens`是Provider的真实Token数外，估算量的实际单位都是UTF-8字节
（估算器`utf8-bytes/v1`）。`ContextLimits`的窗口与开销字段在产品装配下是字节与Token的混合量，
见该类上方的注释。
"""

from __future__ import annotations

import hashlib
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from harnessix.domain.models import ContractModel

# 各Context合同的spec_version取值；写入持久化的检查记录，读取时按它区分版本。
# 检查记录v1：只有静态片段（`ContextInspection`）。
CONTEXT_INSPECTION_VERSION: Literal["harnessix.context-inspection/v1"] = (
    "harnessix.context-inspection/v1"
)
# 检查记录v2：单个动态来源，带来源快照（`ContextInspectionV2`），需要Agent Event v11。
CONTEXT_INSPECTION_V2: Literal["harnessix.context-inspection/v2"] = (
    "harnessix.context-inspection/v2"
)
# 检查记录v3：多个动态来源，带一致性快照（`ContextInspectionV3`），需要Agent Event v12。
CONTEXT_INSPECTION_V3: Literal["harnessix.context-inspection/v3"] = (
    "harnessix.context-inspection/v3"
)
# 无正文来源快照的版本（`ContextSourceSnapshot`）。
CONTEXT_SOURCE_SNAPSHOT_VERSION: Literal["harnessix.context-source-snapshot/v1"] = (
    "harnessix.context-source-snapshot/v1"
)
# 多来源一致性快照的版本（`ContextConsistencySnapshot`）。
CONTEXT_CONSISTENCY_VERSION: Literal["harnessix.context-consistency/v1"] = (
    "harnessix.context-consistency/v1"
)
# 估算器标识，写入每份检查记录：记录中的估算量都是文本的UTF-8字节数（`engine.estimate_tokens`）。
CONTEXT_ESTIMATOR: Literal["utf8-bytes/v1"] = "utf8-bytes/v1"
# 小写十六进制SHA-256摘要。
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


# 指令片段的种类。种类决定信任级别、优先级与是否必选（engine._METADATA）：运行时与用户指令必选；
# 项目指令、Workspace、Git与环境信息按此优先级在预算内尽量放入，放不下的记为omitted_budget。
class ContextFragmentKind(StrEnum):
    # 宿主提供的运行时指令（如版本化Coding指令、模型身份），信任`runtime`，优先级600，必选。
    RUNTIME_INSTRUCTION = "runtime_instruction"
    # 宿主代用户配置的指令，信任`user`，优先级500，必选。
    USER_INSTRUCTION = "user_instruction"
    # 项目指令文件（`AGENTS.override.md`或`AGENTS.md`），信任`project`，优先级400，可选。
    PROJECT_INSTRUCTION = "project_instruction"
    # Workspace一级目录概览，信任`external`，优先级300，可选。
    WORKSPACE = "workspace"
    # Git状态，信任`external`，优先级200，可选。
    GIT = "git"
    # 准入的环境事实，信任`external`，优先级100，可选。
    ENVIRONMENT = "environment"


# 片段的信任级别，随片段渲染给模型；EXTERNAL用于Workspace、Git与环境这类观测到的外部内容。
# 信任级别由片段种类固定映射（`engine._METADATA`），来源不能自报。
class ContextTrust(StrEnum):
    RUNTIME = "runtime"  # 运行时指令。
    USER = "user"  # 用户指令。
    PROJECT = "project"  # 项目指令文件。
    EXTERNAL = "external"  # 观测到的外部内容：Workspace、Git与环境。


# 一段要放进模型指令的正文。source标明来源（如项目指令文件的相对路径），fragment_id由种类、来源与
# 正文导出，同一次规划内不可重复。
class ContextFragment(ContractModel):
    # 片段种类，决定信任级别、优先级与是否必选。
    kind: ContextFragmentKind
    # 来源标识，1到4096个字符，不能含NUL或全是空白；渲染给模型，不作为权限依据。
    source: str = Field(min_length=1, max_length=4096)
    # 片段正文，1到262,144个字符，不能含NUL或全是空白；只在本步渲染，不进入Session。
    content: str = Field(min_length=1, max_length=262_144)

    @field_validator("source", "content")
    @classmethod
    def reject_nul_and_blank(cls, value: str) -> str:
        """来源与正文不能含NUL、不能全是空白，且必须能编码为UTF-8。

        Raises:
            ValueError: “Context Fragment 不允许空白或 NUL”，或“Context Fragment 必须是有效 UTF-8
                文本”（含孤立代理码位）。
        """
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

    # 文档来源，通常是相对路径或固定名称（如`workspace/layout.json`），1到4096个字符。
    source: str = Field(min_length=1, max_length=4096)
    # 文档正文，至多262,144个字符，可以为空；全是空白时不生成片段。
    content: str = Field(max_length=262_144)
    # 文档修订摘要；由来源计算，正文或其底层文件变化时随之变化。
    revision: Digest

    @field_validator("source")
    @classmethod
    def valid_source(cls, value: str) -> str:
        """来源不能含NUL、不能全是空白，且必须能编码为UTF-8。

        Raises:
            ValueError: “Context Source 文档来源不允许空白或 NUL”，或“Context Source 文档来源必须是
                有效 UTF-8 文本”。
        """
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
        """正文可以为空，但不能含NUL，且必须能编码为UTF-8。

        Raises:
            ValueError: “Context Source 文档正文不允许 NUL”，或“Context Source 文档正文必须是有效
                UTF-8 文本”。
        """
        if "\x00" in value:
            raise ValueError("Context Source 文档正文不允许 NUL")
        try:
            value.encode()
        except UnicodeEncodeError:
            raise ValueError("Context Source 文档正文必须是有效 UTF-8 文本") from None
        return value


class ContextSourceObservation(ContractModel):
    """一次受控来源观测结果，不包含来源身份和信任级别。"""

    # 受控读取的Workspace范围摘要（读取策略、真实根路径与根目录身份）；多来源时必须全部相同。
    workspace_scope: Digest
    # 来源修订摘要，覆盖来源配置与观测到的修订；两遍观测之间不同即判定来源变化。
    source_revision: Digest
    # 观测到的文档，至多64份，来源互不相同，正文合计不超过128 KiB（UTF-8字节）。
    documents: tuple[ContextSourceDocument, ...] = Field(default_factory=tuple, max_length=64)

    @model_validator(mode="after")
    def unique_and_bounded(self) -> Self:
        """文档来源不可重复，正文总量不超过128 KiB。

        Raises:
            ValueError: “Context Source 文档来源重复”，或“Context Source 文档正文总量超过 128 KiB”
                （按UTF-8字节计，上限131,072）。
        """
        if len({document.source for document in self.documents}) != len(self.documents):
            raise ValueError("Context Source 文档来源重复")
        if sum(len(document.content.encode()) for document in self.documents) > 131_072:
            raise ValueError("Context Source 文档正文总量超过 128 KiB")
        return self


# ContextSourceDocument进入Session时的无正文快照：来源、修订摘要与正文字节数。fragment_id指向该文档
# 生成的片段；正文全是空白时不生成片段，为None。
class ContextSourceDocumentSnapshot(ContractModel):
    # 文档来源，与`ContextSourceDocument.source`相同。
    source: str = Field(min_length=1, max_length=4096)
    # 文档修订摘要，与`ContextSourceDocument.revision`相同。
    revision: Digest
    # 文档正文的UTF-8字节数，0到262,144。
    utf8_bytes: int = Field(ge=0, le=262_144)
    # 该文档生成的片段ID；正文全是空白、没有生成片段时为None。
    fragment_id: Digest | None = None

    @field_validator("source")
    @classmethod
    def valid_source(cls, value: str) -> str:
        """来源不能含NUL、不能全是空白，且必须能编码为UTF-8。

        Raises:
            ValueError: “Context Source 快照来源不允许空白或 NUL”，或“Context Source 快照来源必须是
                有效 UTF-8 文本”。
        """
        if "\x00" in value or not value.strip():
            raise ValueError("Context Source 快照来源不允许空白或 NUL")
        try:
            value.encode()
        except UnicodeEncodeError:
            raise ValueError("Context Source 快照来源必须是有效 UTF-8 文本") from None
        return value


class ContextSourceSnapshot(ContractModel):
    """持久化的无正文来源快照，用于解释每个模型步骤实际观察了什么。"""

    # 快照版本，固定为`harnessix.context-source-snapshot/v1`。
    spec_version: Literal["harnessix.context-source-snapshot/v1"] = CONTEXT_SOURCE_SNAPSHOT_VERSION
    # 来源ID，形如`namespace/name`，至多128个字符，同一检查记录内唯一。
    source_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._/-]*$", max_length=128)
    # 来源声明的片段种类。
    kind: ContextFragmentKind
    # `available`：至少一份文档生成了片段；`empty`：观测成功但没有任何非空白正文。
    status: Literal["available", "empty"]
    # 观测时的Workspace范围摘要。
    workspace_scope: Digest
    # 观测时的来源修订摘要。
    source_revision: Digest
    # 各文档的无正文快照，至多64份，按来源给出的顺序。
    documents: tuple[ContextSourceDocumentSnapshot, ...] = Field(
        default_factory=tuple, max_length=64
    )

    @model_validator(mode="after")
    def status_matches_documents(self) -> Self:
        """available至少引用一个片段，empty不能引用片段；文档来源与片段身份都不可重复。

        Raises:
            ValueError: “available Context Source 必须包含非空 Fragment”、“empty Context Source
                不可包含 Fragment”、“Context Source 快照文档来源重复”或“Context Source 快照
                Fragment 重复”。
        """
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

    # 快照版本，固定为`harnessix.context-consistency/v1`。
    spec_version: Literal["harnessix.context-consistency/v1"] = CONTEXT_CONSISTENCY_VERSION
    # 复核策略：每个来源完整观测两遍，两遍的范围、修订与正文都相同才使用，不加锁。
    strategy: Literal["optimistic-double-observation/v1"] = "optimistic-double-observation/v1"
    # 观测遍数，固定为2。
    passes: Literal[2] = 2
    # 参与复核的来源数，2到16，必须等于检查记录里的来源快照数。
    source_count: int = Field(ge=2, le=16)
    # 全部来源共同的Workspace范围摘要。
    workspace_scope: Digest


# 模型Context窗口的预算（估算器口径）。窗口减去输出预留、Provider固定开销与安全余量，就是可用输入
# 预算，至少为1。
# 公式：可用输入预算 = `context_window_tokens` − `reserved_output_tokens`
#                      − `provider_overhead_tokens` − `safety_margin_tokens`。
# 产品装配（`product_runtime.context_budget`）把窗口设为“输入上限 + 输出上限 + 固定开销”，使可用
# 输入预算正好等于输入上限；其中输出预留取的是Provider的最大输出Token数。
# 单位：字段名沿用旧名（持久格式）。产品装配下，窗口 = 输入上限（UTF-8字节）+ 输出预留（Provider
# Token）+ 1536，减去输出预留与两项默认开销（512 + 1024 = 1536）后，可用输入预算是UTF-8字节数；
# 窗口本身是字节与Token的混合量，不是模型的真实窗口。
class ContextLimits(ContractModel):
    # 窗口大小，1024到10,000,000；与下面三项同一口径参与减法，产品装配下是混合量（见上方注释）。
    context_window_tokens: int = Field(ge=1024, le=10_000_000)
    # 为模型输出预留的量，单位是Provider的真实Token数，1到1,000,000。
    reserved_output_tokens: int = Field(ge=1, le=1_000_000)
    # Provider请求封装的固定开销，默认512，0到1,000,000；与窗口同一口径参与减法。
    provider_overhead_tokens: int = Field(default=512, ge=0, le=1_000_000)
    # 估算误差的安全余量，默认1024，0到1,000,000；与窗口同一口径参与减法。
    safety_margin_tokens: int = Field(default=1024, ge=0, le=1_000_000)

    @model_validator(mode="after")
    def leave_input_budget(self) -> Self:
        """可用输入预算必须至少为 1（与窗口同一口径；产品装配下单位是UTF-8字节）。

        Raises:
            ValueError: “Context Window 必须为输入至少保留一个 Token”。
        """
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


# 一步至多发给模型的工具个数（`ContextBuildInput.tool_documents`的上限）。
MAX_TOOL_DOCUMENTS = 256


# 一次Context规划的输入：本步要发给模型的历史文档与工具定义文档（已序列化的文本），以及Thread、
# Turn、步骤与Workspace。规划只估算这些文档的大小，不改写它们。
class ContextBuildInput(ContractModel):
    # 本步所属的Thread；`TurnStableContextSource`按它区分缓存。
    thread_id: UUID
    # 本步所属的Turn；`TurnStableContextSource`在Turn变化时重新观测。
    turn_id: UUID
    # 本Turn内的模型步骤序号，1到1000，写入检查记录。
    model_step: int = Field(ge=1, le=1000)
    # Workspace根的绝对路径；动态来源要求它解析为来源绑定的根。
    workspace: str = Field(min_length=1, max_length=4096)
    # 本步发给模型的历史，每个Item一份已序列化的文本，至多8192份。
    history_documents: tuple[str, ...] = Field(default_factory=tuple, max_length=8192)
    # 本步可见工具的定义，每个工具一份已序列化的文本，至多`MAX_TOOL_DOCUMENTS`份。
    tool_documents: tuple[str, ...] = Field(default_factory=tuple, max_length=MAX_TOOL_DOCUMENTS)
    # 调用方按真实输入用量校准的本步输入上限（估算器口径）；只会放宽Planner的固定上限。
    # None表示不校准，沿用`ContextLimits.available_input_tokens`；1到8,388,608。
    input_limit_tokens: int | None = Field(default=None, ge=1, le=8_388_608, strict=True)

    @field_validator("workspace")
    @classmethod
    def absolute_workspace(cls, value: str) -> str:
        """Workspace必须是绝对路径（按运行平台的路径规则判断）。

        Raises:
            ValueError: “Context Workspace 必须使用绝对路径”。
        """
        if not Path(value).is_absolute():
            raise ValueError("Context Workspace 必须使用绝对路径")
        return value

    @model_validator(mode="after")
    def bound_documents(self) -> Self:
        """文档不能含NUL、必须能编码为UTF-8，总量不超过8 MiB。

        总量是历史文档与工具文档合计的UTF-8字节数，上限8,388,608。

        Raises:
            ValueError: “Context 文档不允许 NUL”、“Context 文档必须是有效 UTF-8 文本”或“Context
                文档总量超过 8 MiB”。
        """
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


# 规划对一个片段的处理记录（不含正文）：信任、优先级、是否必选、正文的估算字节数，以及放入还是因预算
# 省略。`estimated_tokens`（沿用旧名）是正文的UTF-8字节数且至少为1；必选片段只能被放入。
class ContextFragmentDecision(ContractModel):
    # 片段ID，见`ContextFragment.fragment_id`。
    fragment_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 片段种类。
    kind: ContextFragmentKind
    # 片段来源标识。
    source: str = Field(min_length=1, max_length=4096)
    # 由种类映射的信任级别。
    trust: ContextTrust
    # 由种类映射的优先级，100到600，越大越先放入。
    priority: int = Field(ge=100, le=600)
    # 是否必选；运行时与用户指令为真。
    required: bool
    # 片段正文的估算大小，至少为1，单位是上下文估算器的Token（`utf8-bytes/v1`，1 Token = 1 个
    # UTF-8 字节）。
    estimated_tokens: int = Field(ge=1)
    # `included`：放进了指令；`omitted_budget`：可选片段因预算放不下而省略。
    disposition: Literal["included", "omitted_budget"]

    @model_validator(mode="after")
    def required_is_included(self) -> Self:
        """必选片段不能因预算省略。

        Raises:
            ValueError: “必选 Context Fragment 不可因预算省略”。
        """
        if self.required and self.disposition != "included":
            raise ValueError("必选 Context Fragment 不可因预算省略")
        return self


# 一个模型步骤的Context检查记录v1，没有动态来源时使用：限额、历史/工具/指令三部分的估算量、指令
# 正文的指纹与各片段的处理。只记大小与摘要，不含正文。
class ContextInspection(ContractModel):
    # 检查记录版本。
    spec_version: Literal["harnessix.context-inspection/v1"] = CONTEXT_INSPECTION_VERSION
    # 本Turn内的模型步骤序号，1到1000。
    model_step: int = Field(ge=1, le=1000)
    # 估算器标识，固定为`utf8-bytes/v1`；以下各`*_tokens`的单位是上下文估算器的Token
    # （`utf8-bytes/v1`，1 Token = 1 个 UTF-8 字节），不是Provider的Token。
    estimator: Literal["utf8-bytes/v1"] = CONTEXT_ESTIMATOR
    # 本步实际使用的限额（已按`ContextBuildInput.input_limit_tokens`放宽）。
    limits: ContextLimits
    # 本步可用输入预算，必须等于`limits.available_input_tokens`。
    available_input_tokens: int = Field(ge=1)
    # 历史文档的估算大小之和。
    history_tokens: int = Field(ge=0)
    # 工具定义文档的估算大小之和。
    tool_tokens: int = Field(ge=0)
    # 渲染后指令正文的估算大小；没有指令时为0。
    instruction_tokens: int = Field(ge=0)
    # 总估算 = 历史 + 工具 + 指令，必须不超过可用输入预算。
    estimated_input_tokens: int = Field(ge=0)
    # 指令正文UTF-8编码的SHA-256；没有指令时是空串的摘要。
    instruction_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 每个片段的处理记录，至多128条，片段ID不重复。
    fragments: tuple[ContextFragmentDecision, ...] = Field(default_factory=tuple, max_length=128)

    @model_validator(mode="after")
    def internally_consistent(self) -> Self:
        """可用预算与限额一致，三部分之和等于总估算且不超过可用预算，片段身份不重复。

        Raises:
            ValueError: `_validate_input_budget`的消息，或“Context Fragment 决策身份重复”。
        """
        _validate_input_budget(self)
        if len({fragment.fragment_id for fragment in self.fragments}) != len(self.fragments):
            raise ValueError("Context Fragment 决策身份重复")
        return self


# 检查记录v2：单个动态来源的规划，另记录来源快照。来源文档引用的片段都必须出现在片段决定里，
# 种类、来源与大小一致。
class ContextInspectionV2(ContractModel):
    # 检查记录版本。
    spec_version: Literal["harnessix.context-inspection/v2"] = CONTEXT_INSPECTION_V2
    # 本Turn内的模型步骤序号，1到1000。
    model_step: int = Field(ge=1, le=1000)
    # 估算器标识，固定为`utf8-bytes/v1`；以下各`*_tokens`的单位是上下文估算器的Token
    # （`utf8-bytes/v1`，1 Token = 1 个 UTF-8 字节），不是Provider的Token。
    estimator: Literal["utf8-bytes/v1"] = CONTEXT_ESTIMATOR
    # 本步实际使用的限额（已按`ContextBuildInput.input_limit_tokens`放宽）。
    limits: ContextLimits
    # 本步可用输入预算，必须等于`limits.available_input_tokens`。
    available_input_tokens: int = Field(ge=1)
    # 历史文档的估算大小之和。
    history_tokens: int = Field(ge=0)
    # 工具定义文档的估算大小之和。
    tool_tokens: int = Field(ge=0)
    # 渲染后指令正文的估算大小；没有指令时为0。
    instruction_tokens: int = Field(ge=0)
    # 总估算 = 历史 + 工具 + 指令，必须不超过可用输入预算。
    estimated_input_tokens: int = Field(ge=0)
    # 指令正文UTF-8编码的SHA-256；没有指令时是空串的摘要。
    instruction_fingerprint: Digest
    # 每个片段的处理记录，至多128条，片段ID不重复。
    fragments: tuple[ContextFragmentDecision, ...] = Field(default_factory=tuple, max_length=128)
    # 动态来源快照，1到16个；v2实际由单个来源产生。
    sources: tuple[ContextSourceSnapshot, ...] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def internally_consistent(self) -> Self:
        """v1的规则之外：来源身份不重复，每个片段至多属于一个来源，且与来源文档快照一致。

        Raises:
            ValueError: `_validate_input_budget`与`_validate_source_fragments`的消息。
        """
        _validate_input_budget(self)
        _validate_source_fragments(self.fragments, self.sources)
        return self


# 检查记录v3：多个动态来源的规划，另带一致性快照，证明各来源在同一Workspace范围内经两次观测保持
# 不变（sources.SourcedContextEngine）。
class ContextInspectionV3(ContractModel):
    # 检查记录版本。
    spec_version: Literal["harnessix.context-inspection/v3"] = CONTEXT_INSPECTION_V3
    # 本Turn内的模型步骤序号，1到1000。
    model_step: int = Field(ge=1, le=1000)
    # 估算器标识，固定为`utf8-bytes/v1`；以下各`*_tokens`的单位是上下文估算器的Token
    # （`utf8-bytes/v1`，1 Token = 1 个 UTF-8 字节），不是Provider的Token。
    estimator: Literal["utf8-bytes/v1"] = CONTEXT_ESTIMATOR
    # 本步实际使用的限额（已按`ContextBuildInput.input_limit_tokens`放宽）。
    limits: ContextLimits
    # 本步可用输入预算，必须等于`limits.available_input_tokens`。
    available_input_tokens: int = Field(ge=1)
    # 历史文档的估算大小之和。
    history_tokens: int = Field(ge=0)
    # 工具定义文档的估算大小之和。
    tool_tokens: int = Field(ge=0)
    # 渲染后指令正文的估算大小；没有指令时为0。
    instruction_tokens: int = Field(ge=0)
    # 总估算 = 历史 + 工具 + 指令，必须不超过可用输入预算。
    estimated_input_tokens: int = Field(ge=0)
    # 指令正文UTF-8编码的SHA-256；没有指令时是空串的摘要。
    instruction_fingerprint: Digest
    # 每个片段的处理记录，至多128条，片段ID不重复。
    fragments: tuple[ContextFragmentDecision, ...] = Field(default_factory=tuple, max_length=128)
    # 动态来源快照，2到16个，按注册顺序。
    sources: tuple[ContextSourceSnapshot, ...] = Field(min_length=2, max_length=16)
    # 两遍观测的一致性证据。
    consistency: ContextConsistencySnapshot

    @model_validator(mode="after")
    def internally_consistent(self) -> Self:
        """v2的规则之外：一致性快照的来源数与Workspace范围必须与各来源一致。

        Raises:
            ValueError: v2的消息，或“Context 一致性来源数量不匹配”、“Context Source Workspace
                scope不一致”。
        """
        _validate_input_budget(self)
        _validate_source_fragments(self.fragments, self.sources)
        if self.consistency.source_count != len(self.sources):
            raise ValueError("Context 一致性来源数量不匹配")
        if any(
            source.workspace_scope != self.consistency.workspace_scope for source in self.sources
        ):
            raise ValueError("Context Source Workspace scope不一致")
        return self


def _validate_input_budget(
    inspection: ContextInspection | ContextInspectionV2 | ContextInspectionV3,
) -> None:
    """校验检查记录的预算字段：可用预算等于限额里的可用预算；总估算 = 历史 + 工具 + 指令三部分
    之和，且不超过可用预算。

    Args:
        inspection: 任一版本的Context检查记录；各估算量的单位是上下文估算器的Token
            （`utf8-bytes/v1`，1 Token = 1 个 UTF-8 字节）。

    Raises:
        ValueError: “Context 可用预算与 Limits 不一致”、“Context 输入估算分项与总量不一致”或
            “Context 检查记录超过可用输入预算”。
    """
    if inspection.available_input_tokens != inspection.limits.available_input_tokens:
        raise ValueError("Context 可用预算与 Limits 不一致")
    expected = inspection.history_tokens + inspection.tool_tokens + inspection.instruction_tokens
    if inspection.estimated_input_tokens != expected:
        raise ValueError("Context 输入估算分项与总量不一致")
    if inspection.estimated_input_tokens > inspection.available_input_tokens:
        raise ValueError("Context 检查记录超过可用输入预算")


def _validate_source_fragments(
    fragments: tuple[ContextFragmentDecision, ...], sources: tuple[ContextSourceSnapshot, ...]
) -> None:
    """来源快照与片段决定一致（v2与v3共用）。

    依次要求：片段决定的ID不重复；来源ID不重复；每个片段至多属于一个来源的文档；来源文档引用的片段
    都有决定；每个被引用片段与文档快照一致（`_validate_document_decisions`）。

    Args:
        fragments: 检查记录里的片段决定。
        sources: 检查记录里的来源快照；文档的`fragment_id`为None表示该文档没有生成片段。

    Raises:
        ValueError: “Context Fragment 决策身份重复”、“Context Source 身份重复”、“Context Fragment
            不可属于多个 Source”、“Context Source 快照引用了未知 Fragment”，或
            `_validate_document_decisions`的消息。
    """
    decisions = {fragment.fragment_id: fragment for fragment in fragments}
    if len(decisions) != len(fragments):
        raise ValueError("Context Fragment 决策身份重复")
    if len({source.source_id for source in sources}) != len(sources):
        raise ValueError("Context Source 身份重复")
    source_fragments = [
        document.fragment_id
        for source in sources
        for document in source.documents
        if document.fragment_id is not None
    ]
    if len(set(source_fragments)) != len(source_fragments):
        raise ValueError("Context Fragment 不可属于多个 Source")
    if not set(source_fragments).issubset(decisions):
        raise ValueError("Context Source 快照引用了未知 Fragment")
    _validate_document_decisions(sources, decisions)


def _validate_document_decisions(
    sources: tuple[ContextSourceSnapshot, ...], decisions: dict[str, ContextFragmentDecision]
) -> None:
    """校验每个被来源文档引用的片段：种类等于来源种类，来源路径等于文档路径，估算量等于
    max(1, 文档的UTF-8字节数)。

    Args:
        sources: 检查记录里的来源快照。
        decisions: 按片段ID索引的片段决定；调用方已保证被引用的片段都在其中。

    Raises:
        ValueError: “Context Source 文档快照与 Fragment 决策不一致”，任一被引用片段与文档快照
            不一致。
    """
    for source in sources:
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


# 按spec_version区分的三版检查记录。
ContextInspectionRecord = Annotated[
    ContextInspection | ContextInspectionV2 | ContextInspectionV3,
    Field(discriminator="spec_version"),
]


# 一次Context规划的结果：要放进模型请求的指令正文（可能为空）及其检查记录。只有检查记录写入Session，
# 指令正文不持久化。
class PreparedContext(ContractModel):
    # 渲染后的`harnessix.instructions/v1`指令正文，至多1,000,000个字符；没有放入任何片段时为None。
    instructions: str | None = Field(default=None, max_length=1_000_000)
    # 本步的检查记录（v1、v2或v3）。
    inspection: ContextInspectionRecord

    @model_validator(mode="after")
    def fingerprint_matches(self) -> Self:
        """指令指纹必须是指令正文的SHA-256；没有指令当且仅当指令的UTF-8字节数（`instruction_tokens`）为0。

        没有指令时指纹是空串的SHA-256。

        Raises:
            ValueError: “Context 指令与检查指纹不一致”，或“空 Context 指令与 Token 估算不一致”。
        """
        expected = hashlib.sha256((self.instructions or "").encode()).hexdigest()
        if self.inspection.instruction_fingerprint != expected:
            raise ValueError("Context 指令与检查指纹不一致")
        if (self.instructions is None) != (self.inspection.instruction_tokens == 0):
            raise ValueError("空 Context 指令与 Token 估算不一致")
        return self


# 把一个模型步骤的Context检查记录写进Session的事件（v10起），只能在PREPARING_CONTEXT为下一步骤记录
# 一次。
class ContextPrepared(ContractModel):
    # 事件类型判别值，固定为`context_prepared`。
    type: Literal["context_prepared"] = "context_prepared"
    # 写入Session的检查记录。
    inspection: ContextInspectionRecord
