"""内置Coding Tool：定义搜索输入、分页游标、统计和结果合同。

Glob与Grep各有两代合同：原字面量合同（GlobInput、GrepInput及其输出），以及开启正则搜索时换上的
整仓库合同（WholeRepositoryGlobInput、RegexGrepInput，以快照Grep为基础）。两代的上限常量分开定义，
原合同的Schema与上限保持不变。输入合同的Schema与字段说明原样发给模型。

本模块不负责：执行搜索（见`tools.search`、`tools.windows_search`）、include与模式的匹配
（见`tools.patterns`），也不负责把上限写进Tool版本（见`tools.search_execution_contract`）。
"""

from __future__ import annotations

from typing import ClassVar, Literal, Self

from pydantic import Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from harnessix.artifacts.contracts import ArtifactRef
from harnessix.tools.contracts import ReadContract, Revision

# 原字面量合同一次搜索最多遍历的目录条目数；超过即limit_exceeded。
MAX_SEARCH_ENTRIES = 10000
# 原字面量合同一次搜索遍历到的条目名字节数合计上限；超过即limit_exceeded。
MAX_SEARCH_NAMES_BYTES = 2 * 1024 * 1024
# 起点之下的最大目录深度，两代合同相同；更深即limit_exceeded。
MAX_SEARCH_DEPTH = 32
# Grep读取的单个文件大小上限，两代合同相同；更大的文件跳过并计入oversized_files。
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
# 原字面量合同一次Grep读取的文件字节数合计上限；超过即limit_exceeded。
MAX_SEARCH_TOTAL_BYTES = 16 * 1024 * 1024
# 快照与正则搜索按整仓库设定；原字面量合同保持上面的上限。
# 真实仓库vLLM有6,682个文件、约100 MiB文本，原先的64 MiB读取上限使任何全仓搜索都以limit_exceeded结束
# （Beta 0.10.0b20复测B20-05）。上限放宽到四倍后，能搜多大的仓库由读取时限决定，而不是由这里。
# 整仓库合同一次搜索最多遍历的目录条目数（原合同的 20 倍）；超过即limit_exceeded。
MAX_SNAPSHOT_SEARCH_ENTRIES = 200000
# 整仓库合同遍历到的条目名字节数合计上限，32 MiB；超过即limit_exceeded。
MAX_SNAPSHOT_SEARCH_NAMES_BYTES = 32 * 1024 * 1024
# 整仓库合同一次Grep读取的文件字节数合计上限，256 MiB；超过即limit_exceeded。
MAX_SNAPSHOT_SEARCH_TOTAL_BYTES = 256 * 1024 * 1024
# 原字面量合同一次结果中各条记录（每条一行JSON）的字节数合计上限；放不下的记录使结果以
# output_limit截断。
MAX_SEARCH_RECORD_BYTES = 24 * 1024
# 快照与正则搜索的预览预算：即使每行都是需转义的最长片段，单个带20行上下文的命中
# （41行×约800字节）也放得下；字节上限同时约束节点数，远低于公开输出扫描的节点预算。
MAX_SNAPSHOT_SEARCH_RECORD_BYTES = 48 * 1024
# 一行命中片段或上下文片段的UTF-8字节上限；更长的行截取后标记text_truncated。
MAX_MATCH_BYTES = 384
# 原字面量合同context_lines的上限。
MAX_GREP_CONTEXT_LINES = 3
# 快照与正则搜索：一次即可看到命中所在定义的主体，不必再按行号读取；原字面量合同保持3行。
MAX_SNAPSHOT_GREP_CONTEXT_LINES = 20
# 默认不进入的目录名（不区分大小写）：缓存、虚拟环境与构建产物；include_ignored为真时照常遍历。
IGNORED_DIRECTORIES = (
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    "venv",
)


def _bounded_text(value: str) -> str:
    """单行、不超过256个UTF-8字节、不含控制字符的文本原样返回，否则抛出固定措辞的校验错误。

    控制字符指码位小于 32（含换行与制表符）或等于 127 的字符。

    Args:
        value: Grep 的 query、include 或 Glob 的 pattern。

    Returns:
        原样的 `value`。

    Raises:
        PydanticCustomError: `harnessix_search_text_invalid`，超过 256 个 UTF-8 字节或含控制字符。
    """
    if len(value.encode("utf-8")) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        # 固定措辞的harnessix_错误可原样反馈给模型（参数反馈白名单），不含输入值。
        raise PydanticCustomError(
            "harnessix_search_text_invalid",
            "must be at most 256 UTF-8 bytes on one line without control characters",
        )
    return value


def validate_pattern(value: str) -> str:
    """校验Glob模式或Grep的include，合法时原样返回。

    只支持以“/”分隔的相对路径、段内的* ? []与表示任意层目录的**；拒绝花括号、反斜杠、空段
    （包括开头的“/”）、“.”与“..”段，以及超过32段的模式。

    Args:
        value: Glob 的 pattern 或 Grep 的 include。

    Returns:
        原样的 `value`。

    Raises:
        PydanticCustomError: `harnessix_search_text_invalid`或
            `harnessix_search_pattern_unsupported`；二者措辞固定，可以原样反馈给模型。
    """
    _bounded_text(value)
    parts = value.split("/")
    if (
        len(parts) > 32
        or any(p in {"", ".", ".."} for p in parts)
        or any(c in value for c in "\\{}")
    ):
        raise PydanticCustomError(
            "harnessix_search_pattern_unsupported",
            "supported syntax is * ? [] within a name and ** for any directories, as a relative "
            "path with / separators; brace alternation such as {a,b}, backslashes, a leading /, "
            "and . or .. segments are not supported, so run one call per alternative",
        )
    return value


# Glob与Grep共有的输入：path是搜索起点（文件或目录），max_results是可见结果的条数上限，
# include_ignored为真时也进入`IGNORED_DIRECTORIES`。
class SearchInput(ReadContract):
    # 搜索起点，相对工作区根，默认“.”（根），1～1024 个字符；起点是文件时只搜这个文件。
    path: str = Field(default=".", min_length=1, max_length=1024)
    # 可见结果的条数上限，1～200，默认 100；扫描本身不因它提前停止（有 Artifact 捕获时）。
    max_results: int = Field(default=100, ge=1, le=200)
    # 为 True 时也进入 `IGNORED_DIRECTORIES` 中的目录；不放宽 `.git`、`.env`、私钥等读取策略。
    include_ignored: bool = False


# 原glob的输入：pattern按起点相对路径逐段匹配，默认列出起点下的全部文件。
# 不写docstring：类说明会进入发给模型的输入Schema。
class GlobInput(SearchInput):
    # 相对起点的路径模式，默认 `**/*`（全部文件），语法见 `validate_pattern`，大小写敏感。
    pattern: str = Field(default="**/*", min_length=1, max_length=256)

    @field_validator("pattern")
    @classmethod
    def check_pattern(cls, value: str) -> str:
        """pattern须符合`validate_pattern`的语法。"""
        return validate_pattern(value)


# 快照与正则搜索模式下的Glob：与快照Grep同一组整仓库上限，只遍历可能有命中的目录。原Glob沿用
# 10,000个条目的原字面量合同上限，Prettier的tests/format（约1.1万个条目）一个子目录就超限、一条结果
# 也没有（ADR 0165）。不写docstring：类说明会进入发给模型的输入Schema。
class WholeRepositoryGlobInput(GlobInput):
    pass


# 原grep的输入：query是大小写敏感的单行字面量；include按起点相对路径逐段匹配候选文件；
# context_lines至多3行。不写docstring，理由同GlobInput。
class GrepInput(SearchInput):
    # 要查找的文本，单行、至多 256 个 UTF-8 字节、不含控制字符；原合同按大小写敏感的字面量查找。
    query: str = Field(min_length=1, max_length=256)
    # 候选文件的路径模式，默认 `**/*`；原合同按起点相对路径逐段匹配，起点是文件时不筛选。
    include: str = Field(default="**/*", min_length=1, max_length=256)
    # 命中行前后各附上的行数，0～3，默认 0（不带上下文）。
    context_lines: int = Field(
        default=0,
        ge=0,
        le=MAX_GREP_CONTEXT_LINES,
        description="命中行前后各返回少量有界片段；不替代read_file的完整文件摘要",
    )

    @field_validator("include")
    @classmethod
    def check_pattern(cls, value: str) -> str:
        """include须符合`validate_pattern`的语法。"""
        return validate_pattern(value)

    @field_validator("query")
    @classmethod
    def check_query(cls, value: str) -> str:
        """query须是不超过256个UTF-8字节、不含控制字符的单行文本。"""
        return _bounded_text(value)


# 快照Grep的输入：用整仓库上限；include不含“/”时按文件名匹配任意深度；每个命中附带同次读取的
# 完整文件摘要；默认10条结果、2行上下文，上下文至多20行。是RegexGrepInput的基类，本身不单独
# 作为工具合同发布。不写docstring，理由同GlobInput。
class GrepSnapshotInput(GrepInput):
    # 可见结果的条数上限，1～200，默认改为 10。
    max_results: int = Field(default=10, ge=1, le=200)
    # 命中行前后各附上的行数，0～20，默认改为 2。
    context_lines: int = Field(
        default=2,
        ge=0,
        le=MAX_SNAPSHOT_GREP_CONTEXT_LINES,
        description="命中行前后各返回少量有界片段；不替代read_file的完整文件摘要",
    )


# 正则搜索模式下grep的输入：在快照Grep之上增加match_mode，默认按RE2正则解释query。
# 不写docstring，理由同GlobInput。
class RegexGrepInput(GrepSnapshotInput):
    # 要查找的内容：`match_mode` 为 `regex` 时是 RE2 表达式，为 `literal` 时是字面量。
    query: str = Field(
        min_length=1,
        max_length=256,
        description="match_mode=regex时是原样RE2表达式；literal时是字面量，不隐式修正或转义",
    )
    # 查询的解释方式：`regex`（默认，按 RE2 正则）或 `literal`（按字面量，不做转义）。
    match_mode: Literal["regex", "literal"] = Field(
        default="regex", description="逐行查找首个命中；RE2不支持反向引用或前后查找断言"
    )


# 一次搜索的扫描统计。后五项是“缺口”：无权读取、超过大小上限、不是UTF-8、二进制和超长行的
# 条目或行，其中的内容没有被搜过；有缺口时scan_complete为假。
class SearchStats(ReadContract):
    # 遍历计入的目录条目数（含被忽略与不可读的条目），不超过原合同条目上限。
    entries_scanned: int = Field(ge=0, le=MAX_SEARCH_ENTRIES)
    # 读入内容并尝试解码的文件数；Glob 不读内容，恒为 0。
    files_read: int = Field(ge=0, le=MAX_SEARCH_ENTRIES)
    # 读取的文件内容字节数合计，不超过原合同读取总量上限。
    bytes_read: int = Field(ge=0, le=MAX_SEARCH_TOTAL_BYTES)
    # 按策略跳过的条目数：被拒绝的路径、默认忽略的目录、链接、特殊文件与多硬链接文件；不算缺口。
    ignored_entries: int = Field(ge=0)
    # 无权读取或列出的条目数；缺口。
    unreadable_entries: int = Field(ge=0)
    # 超过单文件上限 2 MiB 而未搜索的文件数；缺口。
    oversized_files: int = Field(ge=0)
    # 不是合法 UTF-8 而未搜索的文件数；缺口。
    invalid_utf8_files: int = Field(ge=0)
    # 含控制字符、按二进制处理而未搜索的文件数；缺口。
    binary_files: int = Field(ge=0)
    # 超过 4096 个 UTF-8 字节而未参与匹配的行数；缺口。
    long_lines: int = Field(ge=0)

    @property
    def has_gaps(self) -> bool:
        """是否有内容因缺口而没有被搜过；忽略的条目不算缺口。"""
        return any(
            (
                self.unreadable_entries,
                self.oversized_files,
                self.invalid_utf8_files,
                self.binary_files,
                self.long_lines,
            )
        )


# 整仓库合同的扫描统计：字段相同，计数上限换成整仓库上限。
class SnapshotSearchStats(SearchStats):
    # 遍历计入的目录条目数，不超过整仓库条目上限 200000。
    entries_scanned: int = Field(ge=0, le=MAX_SNAPSHOT_SEARCH_ENTRIES)
    # 读入内容的文件数，不超过 200000。
    files_read: int = Field(ge=0, le=MAX_SNAPSHOT_SEARCH_ENTRIES)
    # 读取的文件内容字节数合计，不超过 256 MiB。
    bytes_read: int = Field(ge=0, le=MAX_SNAPSHOT_SEARCH_TOTAL_BYTES)


# 搜索结果的公共部分。truncated表示可见结果因条数（result_limit）或字节数（output_limit）没有放完；
# scan_complete只在未截断且没有缺口时为真，即结果是起点下的全部命中。
class SearchOutput(ReadContract):
    # 与输入相同的搜索起点（相对工作区根）。
    path: str
    # 本次扫描的统计。
    stats: SearchStats
    # 未截断且没有缺口时为 True，表示结果就是起点下的全部命中。
    scan_complete: bool
    # 可见结果没有放完时为 True。
    truncated: bool
    # 截断原因：`result_limit`（达到 `max_results`）或 `output_limit`（达到记录字节预算）；
    # 未截断时为 None。
    truncation_reason: Literal["result_limit", "output_limit"] | None

    @model_validator(mode="after")
    def validate_completeness(self) -> Self:
        """截断标记与原因一致，scan_complete等于“未截断且无缺口”。"""
        if self.truncated != (self.truncation_reason is not None) or self.scan_complete != (
            not self.truncated and not self.stats.has_gaps
        ):
            raise ValueError("搜索完整性与截断/跳过事实不一致")
        return self


# glob的结果：匹配的文件路径（相对工作区根），严格升序且无重复。
class GlobOutput(SearchOutput):
    # 匹配的文件路径，相对工作区根，严格升序，至多 200 条。
    paths: tuple[str, ...] = Field(max_length=200)

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        """路径严格升序且无重复，截断时至少有一条。"""
        if list(self.paths) != sorted(set(self.paths)) or (self.truncated and not self.paths):
            raise ValueError("定位结果必须有序、无重复且截断时非空")
        return self


# 整仓库glob的结果：同GlobOutput，统计用整仓库上限。
class WholeRepositoryGlobOutput(GlobOutput):
    # 整仓库上限下的扫描统计。
    stats: SnapshotSearchStats


# 上下文中的一行：有界单行片段，超长时截取并标记text_truncated。
class GrepContextLine(ReadContract):
    # 这一行的片段，至多 384 个 UTF-8 字节，不含换行符；从行首截取（命中行沿用命中片段）。
    text: str
    # 片段不是整行时为 True。
    text_truncated: bool

    @field_validator("text")
    @classmethod
    def validate_bytes(cls, value: str) -> str:
        """片段不超过`MAX_MATCH_BYTES`字节且不含换行。"""
        if len(value.encode("utf-8")) > MAX_MATCH_BYTES or "\n" in value:
            raise ValueError("上下文必须是单行有界UTF-8片段")
        return value


# 命中行连同前后若干行的上下文；start_line是lines中第一行的行号。
class GrepContext(ReadContract):
    # `lines` 第一行的行号，从 1 开始。
    start_line: int = Field(ge=1)
    # 按行号顺序的连续各行，含命中行；至多 2×3+1 = 7 行。
    lines: tuple[GrepContextLine, ...] = Field(
        min_length=1, max_length=2 * MAX_GREP_CONTEXT_LINES + 1
    )


# 快照Grep的上下文：两侧各至多`MAX_SNAPSHOT_GREP_CONTEXT_LINES`行。
class GrepSnapshotContext(GrepContext):
    # 按行号顺序的连续各行，含命中行；至多 2×20+1 = 41 行。
    lines: tuple[GrepContextLine, ...] = Field(
        min_length=1, max_length=2 * MAX_SNAPSHOT_GREP_CONTEXT_LINES + 1
    )


# 一个命中：文件路径、行号与该行首个命中的片段。revision是该文件这次观察的修订号，不是内容SHA；
# context_radius是上下文每侧允许的行数，供校验使用，不是字段。
class GrepMatch(ReadContract):
    # 上下文每侧允许的最多行数（类变量，不进入 Schema），供 `context_contains_same_match` 校验。
    context_radius: ClassVar[int] = MAX_GREP_CONTEXT_LINES
    # 命中文件的路径，相对工作区根。
    path: str = Field(min_length=1, max_length=1024)
    # 命中行的行号，从 1 开始。
    line: int = Field(ge=1)
    # 命中行的片段：整行不超过 384 个 UTF-8 字节时是整行，否则从命中位置前 16 个字符起截取。
    text: str
    # 片段不是整行时为 True。
    text_truncated: bool
    # 这次文件观察的修订号，可作 read_file 的 `expected_revision`；不是内容 SHA-256。
    revision: Revision
    # 命中行连同前后各行；`context_lines` 为 0 时为 None。
    context: GrepContext | None = None

    @field_validator("text")
    @classmethod
    def validate_bytes(cls, value: str) -> str:
        """命中片段不超过`MAX_MATCH_BYTES`字节。"""
        if len(value.encode("utf-8")) > MAX_MATCH_BYTES:
            raise ValueError("命中片段超过 UTF-8 上限")
        return value

    @model_validator(mode="after")
    def context_contains_same_match(self) -> Self:
        """有上下文时，它必须包含命中行、两侧都不超过context_radius行，且中心行就是命中片段。"""
        if self.context is None:
            return self
        offset = self.line - self.context.start_line
        if (
            not 0 <= offset < len(self.context.lines)
            or offset > self.context_radius
            or len(self.context.lines) - offset - 1 > self.context_radius
        ):
            raise ValueError("上下文必须包含命中行且两侧均未超过上限")
        center = self.context.lines[offset]
        if (center.text, center.text_truncated) != (self.text, self.text_truncated):
            raise ValueError("上下文中的命中片段与原命中不一致")
        return self


# 快照Grep的命中：另带同次读取的完整原始文件SHA-256与字节数，可直接作补丁的expected_sha256。
class GrepSnapshotMatch(GrepMatch):
    # 上下文每侧允许的最多行数，快照合同为 20。
    context_radius: ClassVar[int] = MAX_SNAPSHOT_GREP_CONTEXT_LINES
    # 命中行连同前后各行（每侧至多 20 行）；`context_lines` 为 0 时为 None。
    context: GrepSnapshotContext | None = None
    # 同次读取的完整原始文件 SHA-256 十六进制串。
    content_sha256: Revision
    # 同次读取的完整原始文件字节数，不超过 2 MiB。
    file_bytes: int = Field(ge=0, le=MAX_SEARCH_FILE_BYTES)


# grep的结果：命中按(路径, 行号)严格升序且无重复。
class GrepOutput(SearchOutput):
    # 可见命中，按(路径, 行号)严格升序，至多 200 条。
    matches: tuple[GrepMatch, ...] = Field(max_length=200)

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        """命中按(路径, 行号)严格升序且无重复，截断时至少有一条。"""
        positions = [(hit.path, hit.line) for hit in self.matches]
        if positions != sorted(set(positions)) or (self.truncated and not positions):
            raise ValueError("命中行必须有序、无重复且截断时非空")
        return self


# 快照与正则Grep的结果：带spec_version，命中带完整文件摘要，截断原因另有time_limit。
class GrepSnapshotOutput(GrepOutput):
    # 结果格式版本，固定为 `harnessix.grep-snapshot/v1`。
    spec_version: Literal["harnessix.grep-snapshot/v1"] = "harnessix.grep-snapshot/v1"
    # 可见命中，每个带完整文件摘要，按(路径, 行号)严格升序，至多 200 条。
    matches: tuple[GrepSnapshotMatch, ...] = Field(max_length=200)
    # 整仓库上限下的扫描统计。
    stats: SnapshotSearchStats
    # time_limit：读取时限到了还没搜完，只返回已找到的命中（ADR 0162）。
    # 只放宽这一输出，原字面量Grep与Glob的输出合同逐字节不变。
    truncation_reason: Literal["result_limit", "output_limit", "time_limit"] | None  # type: ignore[assignment]
    # 正则模式完整扫描无命中、查询含正则元字符时，按同一查询的字面量重搜；命中均为字面量匹配。
    literal_fallback: bool = False

    @model_validator(mode="after")
    def same_file_observation_is_consistent(self) -> Self:
        """同一文件的各个命中来自同一次观察：revision、content_sha256与file_bytes都相同。"""
        observations: dict[str, tuple[str, str, int]] = {}
        for hit in self.matches:
            snapshot = (hit.revision, hit.content_sha256, hit.file_bytes)
            if observations.setdefault(hit.path, snapshot) != snapshot:
                raise ValueError("同一搜索结果中同文件的观察身份、摘要和字节数必须一致")
        return self


# 绑定Artifact存储时glob的结果形状：preview是原本的可见结果，artifact指向存档的完整记录。
# 以下三个Archived*合同对其他输出做同样的包装。
class ArchivedGlobOutput(ReadContract):
    # 模型可见的有界预览，即未绑定存储时的结果。
    preview: GlobOutput
    # 存档完整记录的引用，可用 read_artifact 分页读取。
    artifact: ArtifactRef


# 整仓库glob结果的存档包装。
class ArchivedWholeRepositoryGlobOutput(ReadContract):
    # 模型可见的有界预览。
    preview: WholeRepositoryGlobOutput
    # 存档完整记录的引用。
    artifact: ArtifactRef


# 原grep结果的存档包装。
class ArchivedGrepOutput(ReadContract):
    # 模型可见的有界预览。
    preview: GrepOutput
    # 存档完整记录的引用。
    artifact: ArtifactRef


# 快照与正则grep结果的存档包装。
class ArchivedGrepSnapshotOutput(ReadContract):
    # 模型可见的有界预览。
    preview: GrepSnapshotOutput
    # 存档完整记录的引用。
    artifact: ArtifactRef
