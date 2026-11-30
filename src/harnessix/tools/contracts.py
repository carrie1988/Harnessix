"""内置只读Coding Tool的数据合同：文件读取的输入输出、读取上限与读取错误。

合同的JSON Schema就是模型看到的参数说明，上限常量也进入Tool定义的摘要：改动其中任何一项都会改变
Tool版本。跨字段的一致性（分页游标、截断状态、摘要状态）由各合同的`model_validator`保证，
因此读工具产出的结果只要构造成功就自洽。

本模块不负责：执行读取（见`tools.files`）、搜索与Git合同（见`tools.search_contracts`、
`tools.git_contracts`），也不负责把错误码翻译成写给模型的说明（见`tools.read_error_messages`）。
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Annotated, Literal, Self

from pydantic import ConfigDict, Field, model_validator
from pydantic_core import PydanticCustomError

from harnessix.domain.models import ContractModel

# 以下五个上限写进Tool定义的规则摘要（`tools.read_catalog`），改动即改变Tool版本。
# read_file一页文本的UTF-8字节上限；也是v2输入`max_utf8_bytes`的默认值与最大值。
MAX_TEXT_BYTES = 24 * 1024
# 单行字节上限：read_file遇到更长的行按limit_exceeded失败而不切断它；grep跳过更长的行并计入
# long_lines。
MAX_LINE_BYTES = 4096
# 一次读取最多扫描的原始字节数：文件读取、目录项名字累计，以及完整内容摘要允许的最大文件。
MAX_SCAN_BYTES = 2 * 1024 * 1024
# list_files一个目录最多扫描的条目数，超过即limit_exceeded；也是offset的上限。
MAX_DIRECTORY_ENTRIES = 10000
# 一个只读工具结果序列化为JSON后的字节上限；超过时不返回结果，报tool_limit_exceeded。
MAX_RESULT_BYTES = 60000
# 一次读取操作的默认时限（秒）；宿主可以另行指定（Windows见`product_config.read_time_limit`），
# 实际采用的时限同样进入规则摘要。
READ_TIMEOUT_SECONDS = 5
# 读结果的修订号：64位小写十六进制的SHA-256摘要，后续分页用它确认看到的仍是同一对象。
Revision = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

# 仅向模型公开正式合同的固定规则（英文，写给模型），不转发ValidationError正文或调用值。
READ_ARGUMENT_CONSTRAINT_HINTS = MappingProxyType(
    {
        "harnessix_read_anchor_single_line": (
            "anchor must be one line of literal text without line breaks or control characters "
            "(tabs are allowed)"
        ),
        "harnessix_read_anchor_utf8_limit": "anchor must be at most 256 UTF-8 bytes",
        "harnessix_read_anchor_page_mode": "omit start_line when anchor is given",
        "harnessix_read_anchor_required": "lines_before needs a non-empty anchor",
    }
)


# 全部只读工具合同的基类：禁止多余字段、不可变、严格类型（不做隐式类型转换）。
class ReadContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


# list_files的输入：按名字排序后分页列出一个目录（不递归）。offset大于0的后续页必须携带
# 上一页的revision，目录在两页之间有变化时报page_changed。
class ListFilesInput(ReadContract):
    # 要列出的目录，相对工作区根，默认“.”（根），1～1024 个字符。
    path: str = Field(default=".", min_length=1, max_length=1024)
    # 本页至多列出的条目数，1～200，默认 100。
    limit: int = Field(default=100, ge=1, le=200)
    # 本页第一个条目在排序后全部条目中的位置，从 0 开始，至多 10000。
    offset: int = Field(default=0, ge=0, le=MAX_DIRECTORY_ENTRIES)
    # 上一页结果的 `revision`；第一页可省略（None），后续页必须给出。
    expected_revision: Revision | None = None

    @model_validator(mode="after")
    def validate_page(self) -> Self:
        """后续页（offset大于0）必须携带expected_revision。"""
        if self.offset and self.expected_revision is None:
            raise ValueError("后续页必须携带 revision")
        return self


# read_file v1输入：从start_line起读至多max_lines行；给出expected_revision时文件必须仍是那次
# 观察到的修订，否则报page_changed。v2、v3在此基础上增加字节上限与锚点定位。
class ReadFileInput(ReadContract):
    # 要读取的文件，相对工作区根，1～1024 个字符；只读普通、硬链接数为 1 的文件。
    path: str = Field(min_length=1, max_length=1024)
    # 本页第一行的行号，从 1 开始；上限取 `MAX_SCAN_BYTES`（2 MiB 文件至多有这么多行）。
    start_line: int = Field(default=1, ge=1, le=MAX_SCAN_BYTES)
    # 本页至多返回的行数，1～2000，默认 200。
    max_lines: int = Field(default=200, ge=1, le=2000)
    # 前一页或搜索命中的 `revision`；None 表示独立的新观察，给出时文件必须仍是那次的修订。
    expected_revision: Revision | None = None


class ReadFileInputV2(ReadFileInput):
    """显式限制文本页字节数；旧v1输入及其24 KiB默认值保持不变。"""

    # 本页文本的 UTF-8 字节上限，4096～24576，默认 24576；下限保证最长的合法单行也放得下。
    max_utf8_bytes: int = Field(
        default=MAX_TEXT_BYTES,
        ge=MAX_LINE_BYTES,
        le=MAX_TEXT_BYTES,
        description="本页文本UTF-8字节上限，不是Token数；整行分页，可用next_line继续",
    )


class ReadFileInputV3(ReadFileInputV2):
    """可从唯一字面锚点定位文本页；未指定时仍是原有按行读取。"""

    # 定位用的单行字面量（大小写敏感，至多 256 个 UTF-8 字节）；None 表示按 `start_line` 读取。
    anchor: str | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        description="已知文件中的唯一、大小写敏感单行字面量；不是正则，不猜行号",
    )
    # 页面从锚点行之前多少行开始，0～40，默认 0；只能与 `anchor` 一起使用。
    lines_before: int = Field(default=0, ge=0, le=40)

    @model_validator(mode="after")
    def validate_anchor(self) -> Self:
        """锚点必须是单行字面量且不超过256个UTF-8字节，并与start_line、lines_before互相一致。

        违反时抛出`PydanticCustomError`，错误类型取自`READ_ARGUMENT_CONSTRAINT_HINTS`的键，
        失败说明只转述该表里的固定规则。
        """
        if self.anchor is None:
            if self.lines_before:
                code = "harnessix_read_anchor_required"
                raise PydanticCustomError(code, READ_ARGUMENT_CONSTRAINT_HINTS[code])
            return self
        # 制表符是源码行的正常缩进（Go、Makefile），锚点按行内子串匹配，放行不影响单行约束。
        if any((ord(char) < 32 and char != "\t") or ord(char) == 127 for char in self.anchor):
            code = "harnessix_read_anchor_single_line"
            raise PydanticCustomError(code, READ_ARGUMENT_CONSTRAINT_HINTS[code])
        if len(self.anchor.encode("utf-8")) > 256:
            code = "harnessix_read_anchor_utf8_limit"
            raise PydanticCustomError(code, READ_ARGUMENT_CONSTRAINT_HINTS[code])
        if self.start_line != 1:
            code = "harnessix_read_anchor_page_mode"
            raise PydanticCustomError(code, READ_ARGUMENT_CONSTRAINT_HINTS[code])
        return self


# 目录中的一项：名字与类型（不跟随链接判断，链接报symlink，FIFO、设备等报special）。
class DirectoryEntry(ReadContract):
    # 条目名（不含路径），1～255 个字符。
    name: str = Field(min_length=1, max_length=255)
    # 条目类型：`file`（普通文件）、`directory`、`symlink`（链接）或 `special`（FIFO、设备等）。
    kind: Literal["file", "directory", "symlink", "special"]


# list_files的一页结果。revision覆盖目录本身与每个可见条目的身份和类型，不覆盖文件内容；
# truncated为真时用next_offset与revision取下一页。
class ListFilesOutput(ReadContract):
    # 与输入相同的目录路径（相对工作区根）。
    path: str
    # 本页条目，按名字严格升序，至多 200 个；被读取策略拒绝的名字不出现。
    entries: tuple[DirectoryEntry, ...] = Field(max_length=200)
    # 这次目录观察的修订号，后续页把它作为 `expected_revision` 传回。
    revision: Revision
    # 本页之后还有条目时为 True。
    truncated: bool
    # 下一页的 `offset`；没有下一页时为 None。
    next_offset: int | None = Field(ge=1)

    @model_validator(mode="after")
    def validate_page(self) -> Self:
        """截断与next_offset一致；条目按名字严格升序且无重复，截断页不得为空。"""
        if self.truncated != (self.next_offset is not None):
            raise ValueError("分页状态与下一位置不一致")
        names = [entry.name for entry in self.entries]
        if names != sorted(set(names)) or (self.truncated and not names):
            raise ValueError("目录页必须有序、无重复且截断时非空")
        return self


# read_file v1的一页文本。end_line为None表示空文件；truncated为真时truncation_reason说明是
# 行数还是字节数用尽，next_line是下一页的start_line。
class ReadFileOutput(ReadContract):
    # 与输入相同的文件路径（相对工作区根）。
    path: str
    # 本页文本，由完整的行组成，保留原换行符。
    text: str
    # 本页第一行的行号，从 1 开始。
    start_line: int = Field(ge=1)
    # 本页最后一行的行号；文件为空时为 None。
    end_line: int | None = Field(ge=1)
    # `text` 的 UTF-8 字节数，不超过 24 KiB。
    utf8_bytes: int = Field(ge=0, le=MAX_TEXT_BYTES)
    # 这次文件观察的修订号（由元数据计算，不是内容 SHA-256），续读时作为 `expected_revision`。
    revision: Revision
    # 本页之后还有行时为 True。
    truncated: bool
    # 截断原因：`line_limit`（行数用尽）或 `byte_limit`（字节预算用尽）；未截断时为 None。
    truncation_reason: Literal["line_limit", "byte_limit"] | None
    # 下一页的 `start_line`，等于 `end_line + 1`；未截断时为 None。
    next_line: int | None = Field(ge=2)

    @model_validator(mode="after")
    def validate_page(self) -> Self:
        """字节数、行号范围与正文一致；截断状态、原因与next_line三者一致。"""
        lines = self.text.count("\n") + int(bool(self.text) and not self.text.endswith("\n"))
        if self.truncated and not lines:
            raise ValueError("截断页必须返回可继续的非空片段")
        if self.utf8_bytes != len(self.text.encode("utf-8")) or self.end_line != (
            self.start_line + lines - 1 if lines else None
        ):
            raise ValueError("读取范围与内容不一致")
        if self.truncated != (self.truncation_reason is not None) or self.next_line != (
            self.end_line + 1 if self.truncated and self.end_line is not None else None
        ):
            raise ValueError("截断状态与下一行不一致")
        return self


class ReadFileSnapshotOutput(ReadFileOutput):
    """文本分页与完整前镜像摘要；摘要状态不等同于文本页完整状态。"""

    # 结果格式版本，固定为 `harnessix.read-file-snapshot/v1`。
    spec_version: Literal["harnessix.read-file-snapshot/v1"] = "harnessix.read-file-snapshot/v1"
    # 完整原始文件的字节数，不是本页文本的字节数。
    file_bytes: int = Field(ge=0, description="完整原始文件字节数，不是可见文本页字节数")
    # 完整原始文件的 SHA-256，可作补丁的 `expected_sha256`；文件超过 2 MiB 时为 None。
    content_sha256: Revision | None = Field(description="完整原始文件SHA-256；超限时为null")
    # 摘要状态：`complete`（已计算完整摘要）或 `omitted_limit`（文件超过 2 MiB，未计算）。
    digest_status: Literal["complete", "omitted_limit"] = Field(
        description="完整摘要状态，与文本页是否截断相互独立"
    )

    @model_validator(mode="after")
    def validate_digest(self) -> Self:
        """只有文件超过`MAX_SCAN_BYTES`时才允许省略摘要；文本页不能比完整文件大。"""
        if self.digest_status == "complete":
            if self.content_sha256 is None or self.file_bytes > MAX_SCAN_BYTES:
                raise ValueError("完整摘要必须存在且文件未超限")
        elif self.content_sha256 is not None or self.file_bytes <= MAX_SCAN_BYTES:
            raise ValueError("仅完整文件超限时允许省略摘要")
        if self.utf8_bytes > self.file_bytes:
            raise ValueError("文本页不能大于完整文件")
        return self


# 读工具的稳定错误码；运行时加上“tool_”前缀写入失败结果，写给模型的说明见
# `tools.read_error_messages`。
ReadErrorCode = Literal[
    "path_denied",
    "not_found",
    "wrong_file_type",
    "invalid_utf8",
    "binary_file",
    "limit_exceeded",
    "workspace_changed",
    "page_changed",
    "offset_out_of_range",
    "anchor_not_found",
    "anchor_ambiguous",
    "anchor_outside_page",
    "no_files_searched",
    "io_failed",
    "timeout",
]


class ReadToolError(Exception):
    """读工具的预期失败，只携带一个`ReadErrorCode`，不带路径或查询值。

    由读取代码在工作线程中抛出，`CodingToolRuntime`把它转成带“tool_”前缀错误码的失败结果；
    其他使用读取能力的模块（如上下文来源、工作区快照）按`code`自行处理。

    Attributes:
        code: 错误码。
    """

    def __init__(self, code: ReadErrorCode) -> None:
        """以错误码作为异常的唯一参数。

        Args:
            code: 读工具错误码。
        """
        super().__init__(code)
        self.code = code
