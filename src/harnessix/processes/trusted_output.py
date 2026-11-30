"""受监督进程（Trusted Process Action）终态输出的有界、二进制安全归档文档，以及由它派生的公开摘要。

归档文档是一份JSONL的Artifact正文：首行摘要同时记录Owner观察、落盘前缀和归档前缀三层事实，
其后是先stdout后stderr的Base64分片；两路合计最多归档512 KiB。宿主与容器两种Process Action共用这一文
档。模型可见的公开摘要`trusted-process-output/v4`（带诊断预览）从同一份已验真的文档派生；0.10.0b1之前
的v1～v3公开摘要不再重建（ADR 0200）。

本模块不读取Lease库或输出文件，也不写Artifact存储；公开摘要的校验合同在`public_output.py`。
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Annotated, Literal, NamedTuple, Self, cast

from pydantic import Field, JsonValue, TypeAdapter, ValidationError, model_validator

from harnessix.artifacts.contracts import MAX_ARTIFACT_BYTES, MAX_PAGE_BYTES
from harnessix.processes.public_output import MAX_PROCESS_TAIL_PREVIEW_STREAM_BYTES
from harnessix.processes.supervision_contracts import ProcessLease, ProcessOutputObservation
from harnessix.tools.contracts import ReadContract, Revision

# 每个分片承载的原始字节数（12 KiB）；Base64后为16 KiB，连同JSON字段仍低于Artifact单页上限
# （`MAX_PAGE_BYTES`，24 KiB）。
TRUSTED_PROCESS_OUTPUT_CHUNK_BYTES = 12 * 1024
# 两路输出合计归档的原始字节上限（512 KiB）；分配方式见_archive_lengths。Base64与JSON开销之后整份
# 文档仍低于Artifact上限（`MAX_ARTIFACT_BYTES`，1 MiB）。
MAX_TRUSTED_PROCESS_ARCHIVE_BYTES = 512 * 1024
# 分片数上限：按每路各自占满归档上限估算（2 × 43 = 86 个），只作合同的长度上界。
MAX_TRUSTED_PROCESS_OUTPUT_CHUNKS = 2 * (
    (MAX_TRUSTED_PROCESS_ARCHIVE_BYTES + TRUSTED_PROCESS_OUTPUT_CHUNK_BYTES - 1)
    // TRUSTED_PROCESS_OUTPUT_CHUNK_BYTES
)


class TrustedProcessStreamSummary(ReadContract):
    """同时记录Owner观察、持久前缀和Artifact归档前缀。"""

    stream: Literal["stdout", "stderr"]  # 这一路的流名，必须与所在字段名相同。
    # Owner观察到的脱敏后输出字节数，含因落盘预算未写盘的部分（Lease的`observed_bytes`）。
    observed_bytes: int = Field(ge=0)
    # 全部观察字节（脱敏后）的SHA-256（Lease的`sha256`）。
    observed_sha256: Revision
    # 写入Run目录输出文件的前缀字节数（Lease的`persisted_bytes`）。
    persisted_bytes: int = Field(ge=0)
    persisted_sha256: Revision  # 落盘前缀的SHA-256。
    # 本文档归档的前缀字节数，不超过 512 KiB；两路如何分配见`_archive_lengths`。
    archived_bytes: int = Field(ge=0, le=MAX_TRUSTED_PROCESS_ARCHIVE_BYTES)
    archived_sha256: Revision  # 归档前缀的SHA-256。
    truncated: bool  # 落盘前缀短于观察字节时为真（落盘层截断）。
    archive_truncated: bool  # 归档前缀短于落盘前缀时为真（归档层截断）。
    eof: bool  # Owner正常读到了这一路的结尾时为真。

    @model_validator(mode="after")
    def consistent_prefixes(self) -> Self:
        """校验观察、落盘、归档三层前缀的字节数与摘要互相一致。

        三层字节数逐层不增；两个截断标志与相邻两层的差一致；字节数相等的两层摘要相同；
        空前缀的摘要是空串的SHA-256。
        """
        if not _has_consistent_prefix_lengths(self) or not _has_consistent_prefix_digests(self):
            raise ValueError("Trusted Process输出前缀摘要不一致")
        return self


def _has_consistent_prefix_lengths(summary: TrustedProcessStreamSummary) -> bool:
    """判断三层前缀的字节数与两个截断标志是否一致。

    归档前缀不长于落盘前缀，落盘前缀不长于观察到的输出；`truncated`为True当且仅当落盘前缀短于
    观察到的输出；`archive_truncated`为True当且仅当归档前缀短于落盘前缀。

    Args:
        summary: 待校验的一路摘要。

    Returns:
        四项条件全部成立时为真，否则为假。
    """
    return (
        summary.archived_bytes <= summary.persisted_bytes
        and summary.persisted_bytes <= summary.observed_bytes
        and summary.truncated == (summary.persisted_bytes < summary.observed_bytes)
        and summary.archive_truncated == (summary.archived_bytes < summary.persisted_bytes)
    )


def _has_consistent_prefix_digests(summary: TrustedProcessStreamSummary) -> bool:
    """判断三层前缀的摘要是否一致。

    字节数为 0 的一层，摘要必须是空串的SHA-256；字节数相等的相邻两层是同一段字节，摘要必须相同。

    Args:
        summary: 待校验的一路摘要；调用方已先确认字节数逐层不增。

    Returns:
        三项条件全部成立时为真，否则为假。字节数不等的相邻两层无法比较摘要，不作检查。
    """
    # 空字节串的SHA-256，字节数为 0 的层必须等于它。
    empty = hashlib.sha256(b"").hexdigest()
    layers = (
        (summary.observed_bytes, summary.observed_sha256),
        (summary.persisted_bytes, summary.persisted_sha256),
        (summary.archived_bytes, summary.archived_sha256),
    )
    if any(size == 0 and digest != empty for size, digest in layers):
        return False
    if (
        summary.persisted_bytes == summary.observed_bytes
        and summary.persisted_sha256 != summary.observed_sha256
    ):
        return False
    return (
        summary.archived_bytes != summary.persisted_bytes
        or summary.archived_sha256 == summary.persisted_sha256
    )


class TrustedProcessOutputSummary(ReadContract):
    """模型可见摘要与Artifact首记录共享的唯一事实。"""

    kind: Literal["summary"] = "summary"  # 记录类型判别值，摘要记录固定为`summary`。
    # 归档文档的格式版本；公开输出由`trusted_process_public_output`改写为v4并追加预览，
    # 归档文档不变。
    version: Literal["trusted-process-output/v1"] = "trusted-process-output/v1"
    # 产生这次输出的Process Profile标识（容器Profile的`profile_id`或宿主命令绑定的`label`）：
    # 1～64 个字符，小写字母开头，其余是小写字母、数字、`_`、`-`。
    profile: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    process_id: str = Field(pattern=r"^[0-9a-f-]{36}$")  # Lease的Process ID，UUID文本形式。
    state: Literal["exited", "failed", "unknown"]  # Lease的终态。
    # 目标进程的退出码；只有`exited`时有值，`failed`与`unknown`为`None`。
    returncode: int | None = None
    # Lease的停止原因（`ProcessStopReason`的取值之一），1～64 个小写字母、数字或`_`。
    stop_reason: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    stdout: TrustedProcessStreamSummary  # stdout的三层摘要。
    stderr: TrustedProcessStreamSummary  # stderr的三层摘要。
    # 两路都读到结尾、且落盘与归档两层都没有截断时为真；为真时归档就是完整输出。
    complete: bool

    @model_validator(mode="after")
    def truthful_terminal_summary(self) -> Self:
        """校验摘要自洽：`stream`与所在字段一致、只有exited带`returncode`、`complete`如实。

        `complete`为真当且仅当两路都读到结尾，并且落盘与归档两层都未截断。
        """
        streams = (self.stdout, self.stderr)
        expected_complete = all(
            item.eof and not item.truncated and not item.archive_truncated for item in streams
        )
        if (
            self.stdout.stream != "stdout"
            or self.stderr.stream != "stderr"
            or (self.state == "exited") != (self.returncode is not None)
            or self.complete != expected_complete
        ):
            raise ValueError("Trusted Process终态摘要不一致")
        return self

    def public_output(self) -> dict[str, JsonValue]:
        """返回不含归档内部字段、但可独立验证的有界Tool Result摘要。

        每路只公开观察字节数与摘要、落盘字节数、是否截断、是否读到结尾；归档层的字节数、摘要
        与`archive_truncated`不公开。`complete`照抄本摘要，所以它为假也可能只是归档层截断。

        Returns:
            不带预览的公开字段，`version`是归档文档的版本；`trusted_process_public_output`在它之上
            把`version`改为`trusted-process-output/v4`并追加预览，得到给模型的公开输出。
        """

        def stream(value: TrustedProcessStreamSummary) -> dict[str, JsonValue]:
            """取一路摘要的公开字段。

            Args:
                value: 一路三层摘要。

            Returns:
                `observed_bytes`、`observed_sha256`、`persisted_bytes`、`truncated`、`eof`五项。
            """
            return {
                "observed_bytes": value.observed_bytes,
                "observed_sha256": value.observed_sha256,
                "persisted_bytes": value.persisted_bytes,
                "truncated": value.truncated,
                "eof": value.eof,
            }

        return {
            "version": self.version,
            "profile": self.profile,
            "process_id": self.process_id,
            "state": self.state,
            "returncode": self.returncode,
            "stop_reason": self.stop_reason,
            "stdout": stream(self.stdout),
            "stderr": stream(self.stderr),
            "complete": self.complete,
        }


# 一个归档分片：所属的流、在该流归档前缀中的字节偏移、长度和Base64数据。校验保证数据是规范Base64并且
# 长度与`size_bytes`相同。
class TrustedProcessOutputChunk(ReadContract):
    kind: Literal["chunk"] = "chunk"  # 记录类型判别值，分片记录固定为`chunk`。
    stream: Literal["stdout", "stderr"]  # 分片所属的流。
    # 分片首字节在该流归档前缀中的字节偏移，0 到 512 KiB。
    offset: int = Field(ge=0, le=MAX_TRUSTED_PROCESS_ARCHIVE_BYTES)
    # 分片的原始字节数，1 到 12 KiB；只有每路的最后一片可以短于 12 KiB。
    size_bytes: int = Field(ge=1, le=TRUSTED_PROCESS_OUTPUT_CHUNK_BYTES)
    # 分片原始字节的规范Base64编码，不在`repr`里显示。
    data_base64: str = Field(
        max_length=4 * ((TRUSTED_PROCESS_OUTPUT_CHUNK_BYTES + 2) // 3), repr=False
    )

    def data(self) -> bytes:
        """返回分片的原始字节。

        Returns:
            `data_base64`严格解码（拒绝非Base64字符）后的字节。
        """
        return base64.b64decode(self.data_base64, validate=True)

    @model_validator(mode="after")
    def canonical_data(self) -> Self:
        """校验数据是规范Base64，并且解码后的长度等于`size_bytes`。"""
        data = self.data()
        if (
            len(data) != self.size_bytes
            or base64.b64encode(data).decode("ascii") != self.data_base64
        ):
            raise ValueError("Trusted Process输出分片不是规范Base64")
        return self


# 归档JSONL里的一行：按`kind`判别为摘要记录或分片记录，供`parse_trusted_process_output`逐行解析。
TrustedProcessOutputRecord = Annotated[
    TrustedProcessOutputSummary | TrustedProcessOutputChunk,
    Field(discriminator="kind"),
]


def _record_bytes(record: ReadContract) -> bytes:
    """把一条记录序列化为规范JSONL的一行。

    Args:
        record: 摘要或分片记录。

    Returns:
        记录的紧凑JSON（pydantic默认序列化）的UTF-8字节，末尾加一个换行。
    """
    return record.model_dump_json().encode("utf-8") + b"\n"


# 完整的归档文档：一条摘要加全部分片。由`build_trusted_process_output`从终态Lease和落盘输出构造，
# 或由`parse_trusted_process_output`从Artifact正文读回；公开摘要和诊断预览都从它派生。
#
# 校验保证：分片先stdout后stderr，同一流内偏移连续；拼回的每路字节与摘要里的归档字节数、
# SHA-256一致；序列化后每行与整份都在Artifact的字节边界之内。
class TrustedProcessOutputDocument(ReadContract):
    summary: TrustedProcessOutputSummary  # 首行的摘要记录。
    # 全部分片，先stdout后stderr，最多`MAX_TRUSTED_PROCESS_OUTPUT_CHUNKS`个；没有输出时为空。
    chunks: tuple[TrustedProcessOutputChunk, ...] = Field(
        max_length=MAX_TRUSTED_PROCESS_OUTPUT_CHUNKS
    )

    def to_jsonl(self) -> bytes:
        """序列化为规范JSONL正文：摘要在首行，分片按原顺序各占一行。

        Returns:
            Artifact正文字节；每行以换行结尾，同一文档总是得到相同的字节。
        """
        return b"".join(_record_bytes(item) for item in (self.summary, *self.chunks))

    @model_validator(mode="after")
    def complete_archived_prefix(self) -> Self:
        """校验分片顺序与偏移、拼回的字节与归档摘要一致，以及序列化后的大小在Artifact边界之内。

        流程（第一处不满足的检查决定错误消息）：
        1. 按顺序拼回两路：stderr分片之后不能再出现stdout分片；每个分片的`offset`必须等于该路
           已拼回的字节数，不允许空洞或重叠；
        2. 每路拼回的字节数与SHA-256等于摘要里的`archived_bytes`与`archived_sha256`；
        3. 序列化后每行不超过`MAX_PAGE_BYTES`（24 KiB），整份不超过`MAX_ARTIFACT_BYTES`（1 MiB）。
        """
        # 1. 按流拼回归档前缀；`previous`是上一个分片所属的流。
        grouped: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
        previous = "stdout"
        for chunk in self.chunks:
            if previous == "stderr" and chunk.stream == "stdout":
                raise ValueError("Trusted Process输出分片顺序不稳定")
            previous = chunk.stream
            data = grouped[chunk.stream]
            if chunk.offset != len(data):
                raise ValueError("Trusted Process输出分片偏移不连续")
            data.extend(chunk.data())
        # 2. 拼回的字节必须就是摘要记录的归档前缀。
        for stream in (self.summary.stdout, self.summary.stderr):
            archived = bytes(grouped[stream.stream])
            if (
                len(archived) != stream.archived_bytes
                or hashlib.sha256(archived).hexdigest() != stream.archived_sha256
            ):
                raise ValueError("Trusted Process归档正文与摘要不一致")
        # 3. Artifact分页与总大小边界。
        lines = tuple(_record_bytes(item) for item in (self.summary, *self.chunks))
        if any(len(line) > MAX_PAGE_BYTES for line in lines) or sum(map(len, lines)) > (
            MAX_ARTIFACT_BYTES
        ):
            raise ValueError("Trusted Process输出文档超过Artifact边界")
        return self


# 公开输出的版本：每流去除终端转义序列后最后至多 8 KiB 的诊断预览。
_CURRENT_PREVIEW_VERSION = "trusted-process-output/v4"


def trusted_process_public_output(document: TrustedProcessOutputDocument) -> dict[str, JsonValue]:
    """从已验真的归档文档派生给模型的公开输出`trusted-process-output/v4`。

    在`document.summary.public_output()`的公开字段之上把`version`改为v4，并追加每流去除终端转义
    序列后的尾部预览（`_stream_display_tail`）。同一文档总是得到相同的输出，恢复时据此与审计
    记录的摘要比较。

    Args:
        document: 已通过合同校验的归档文档。

    Returns:
        公开输出的JSON对象，`diagnostic_preview`含`stdout`、`stderr`各一项；每次调用返回新对象。
    """

    public = document.summary.public_output()
    public["version"] = _CURRENT_PREVIEW_VERSION
    public["diagnostic_preview"] = {
        name: _stream_display_tail(document, name) for name in ("stdout", "stderr")
    }
    return public


# 终端转义序列（ECMA-48/35）：CSI如颜色与光标移动；OSC与DCS、SOS、PM、APC控制串以BEL或ST结束，
# 控制串内容不含C0控制字符，因此不会越过终止符吞掉后续输出；其余为ESC后接可选中间字节与一个
# 终止字节，如ESC 7、ESC ( B。未闭合或畸形的ESC不匹配，仍按控制字符使整流不可显示，不展示残片。
# 三个分支依次是：
# 1. CSI：`ESC [`，参数字节 0x30～0x3F 任意个，中间字节 0x20～0x2F 任意个，终止字节 0x40～0x7E；
# 2. 控制串：`ESC ]`（OSC）、`ESC P`（DCS）、`ESC X`（SOS）、`ESC ^`（PM）、`ESC _`（APC），内容是
#    除 0x00～0x1F 与 0x7F 之外的任意字节（含UTF-8多字节），以BEL（0x07）或ST（`ESC \`）结束；
# 3. 其余：ESC后不是上述引导字节，中间字节 0x20～0x2F 任意个，终止字节 0x30～0x7E。
_TERMINAL_ESCAPE_SEQUENCE = re.compile(
    rb"\x1b\[[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]"
    rb"|\x1b[\]PX^_][^\x00-\x1f\x7f]*(?:\x07|\x1b\\)"
    rb"|\x1b(?![\[\]PX^_])[\x20-\x2f]*[\x30-\x7e]"
)


class _DisplayStream(NamedTuple):
    """一路归档流去除终端转义序列后的结果，供v4尾部预览换算原流偏移。"""

    # 去除转义序列后的可显示UTF-8正文，及被去除序列在原归档流中按位置升序的[起, 止)字节区间。
    text: bytes
    escapes: tuple[tuple[int, int], ...]  # 被去除序列的[起, 止)字节区间，互不重叠、按起点升序。


def _archived_stream(document: TrustedProcessOutputDocument, name: str) -> bytes:
    """按顺序拼接一路的全部分片，得到该路的归档前缀。

    Args:
        document: 已校验的归档文档（分片偏移连续已由合同保证）。
        name: 流名，`stdout`或`stderr`。

    Returns:
        该路的归档前缀；没有分片时是空字节串。
    """
    return b"".join(chunk.data() for chunk in document.chunks if chunk.stream == name)


def _is_displayable(text: str) -> bool:
    """判断文本是否只含可显示字符与制表、回车、换行。

    `str.isprintable`对C0与C1控制字符、DEL、Bidi控制符等格式字符，以及空格以外的分隔符
    返回假，这些字符都使文本不可显示。

    Args:
        text: 已解码的文本。

    Returns:
        每个字符都可显示或是`\\t`、`\\r`、`\\n`时为真；空文本为真。
    """
    return all(char.isprintable() or char in "\t\r\n" for char in text)


def _display_stream(document: TrustedProcessOutputDocument, name: str) -> _DisplayStream | None:
    """v4规则：原流须是合法UTF-8，去除完整终端转义序列后整个正文仍须可显示。

    转义序列全由ASCII组成，在合法UTF-8中只落在字符边界上，去除后不会拼出原流没有的字符。

    流程：
    1. 整个归档前缀须是合法UTF-8，否则返回`None`；
    2. 找出全部完整的终端转义序列，记录它们在原流中的区间，并从原流中去除；
    3. 去除后的正文须可显示（孤立或未结束的ESC、其他控制字符仍使它不可显示），否则返回`None`。

    Args:
        document: 已校验的归档文档。
        name: 流名。

    Returns:
        去除转义序列后的正文与被去除区间；不满足第1或第3步时为`None`。
    """
    # 1. 原流必须是合法UTF-8，不替换非法字节。
    data = _archived_stream(document, name)
    try:
        data.decode("utf-8")
    except UnicodeError:
        return None
    # 2. 记录并去除完整的转义序列。
    escapes = tuple(match.span() for match in _TERMINAL_ESCAPE_SEQUENCE.finditer(data))
    text = _TERMINAL_ESCAPE_SEQUENCE.sub(b"", data)
    # 3. 余下正文整体可显示才展示。
    return _DisplayStream(text, escapes) if _is_displayable(text.decode("utf-8")) else None


def _tail_start(data: bytes) -> int:
    """最后至多8 KiB的起点，后移到完整UTF-8字符。

    Args:
        data: 合法UTF-8字节串（去除终端转义序列后的正文）。

    Returns:
        尾部预览在`data`中的起始字节下标：先取`len(data) - 8192`（不小于 0），再跳过UTF-8后续
        字节（`10xxxxxx`），使起点落在字符开头；因此尾部可能略短于 8 KiB。
    """
    start = max(0, len(data) - MAX_PROCESS_TAIL_PREVIEW_STREAM_BYTES)
    # 0xC0 掩码取最高两位，等于 0x80 说明是多字节字符的后续字节。
    while start < len(data) and data[start] & 0xC0 == 0x80:
        start += 1
    return start


def _stream_display_tail(document: TrustedProcessOutputDocument, name: str) -> dict[str, JsonValue]:
    """v4：去除转义序列后取正文最后至多8 KiB，8 KiB预算只花在可读正文上。

    预览覆盖原流[offset, 归档末尾)：offset紧接最后一个未展示的正文字节，区间内被去除的转义
    序列计入removed_escape_bytes，所以offset+size_bytes+removed_escape_bytes等于归档字节数；
    truncated仍表示预览之外另有输出，只有颜色码被去除的完整流不算截断。

    流程：
    1. 按v4规则得到去除转义序列后的正文；不可显示时返回`text=None`的固定形状；
    2. 在正文上取最后至多 8 KiB 的起点（落在字符开头）；
    3. 把正文起点换算成原流偏移`offset`（`_raw_offset`）；
    4. 统计起点在`offset`之后的转义序列字节数，作为`removed_escape_bytes`；
    5. `truncated`当且仅当正文字节数加被去除字节数小于观察字节数。

    Args:
        document: 已校验的归档文档。
        name: 流名。

    Returns:
        `{"text", "offset", "size_bytes", "removed_escape_bytes", "truncated"}`；不可显示时为
        `text=None, offset=0, size_bytes=0, removed_escape_bytes=0, truncated=True`。
    """
    summary = document.summary.stdout if name == "stdout" else document.summary.stderr
    # 1. 去除转义序列；整流不可显示时不给正文。
    stream = _display_stream(document, name)
    if stream is None:
        return {
            "text": None,
            "offset": 0,
            "size_bytes": 0,
            "removed_escape_bytes": 0,
            "truncated": True,
        }
    # 2～4. `start`是正文里的起点；`offset`是同一位置在原流里的字节偏移；`removed`是预览覆盖区间
    # 内被去除的转义序列字节数；`size`是预览正文的UTF-8字节数。
    start = _tail_start(stream.text)
    offset = _raw_offset(stream.escapes, start)
    removed = sum(end - begin for begin, end in stream.escapes if begin >= offset)
    size = len(stream.text) - start
    return {
        "text": stream.text[start:].decode("utf-8"),
        "offset": offset,
        "size_bytes": size,
        "removed_escape_bytes": removed,
        "truncated": size + removed < summary.observed_bytes,
    }


def _raw_offset(escapes: tuple[tuple[int, int], ...], text_start: int) -> int:
    """正文第text_start字节之前那个正文字节在原流中的结束位置；text_start为0时是流首。

    算法：先假设没有转义序列，正文第`text_start - 1`字节在原流中的位置就是`text_start - 1`；
    再按起点升序遍历被去除的区间，凡起点不晚于当前位置的区间都在它之前，位置后移该区间的长度；
    遇到起点晚于当前位置的区间即停止。结果加 1 得到该字节之后的位置。所以紧跟在最后一个未展示
    正文字节之后的转义序列落在`[offset, 归档末尾)`里，计入预览的`removed_escape_bytes`。

    Args:
        escapes: 被去除区间，原流中的[起, 止)字节下标，互不重叠、按起点升序。
        text_start: 预览在去除后正文中的起始下标，不小于 0。

    Returns:
        原流中的字节偏移：`text_start`为 0 时是 0；否则是正文第`text_start - 1`字节在原流中的
        下标加 1。
    """
    if text_start == 0:
        return 0
    # 正文第`text_start - 1`字节在原流中的下标，随前面被去除的区间逐步后移。
    position = text_start - 1
    for begin, end in escapes:
        if begin > position:
            break
        position += end - begin
    return position + 1


def _archive_lengths(stdout_bytes: int, stderr_bytes: int) -> tuple[int, int]:
    """把归档额度分给两路输出，返回各自归档的字节数。

    每路先保证至多一半额度；一路用不满时，余下的额度先补给stdout，再补给stderr。

    Args:
        stdout_bytes: stdout落盘前缀的字节数。
        stderr_bytes: stderr落盘前缀的字节数。

    Returns:
        `(stdout归档字节数, stderr归档字节数)`；每项不超过对应的落盘字节数，两项之和不超过
        512 KiB。例如stdout有 600 KiB、stderr有 10 KiB时得到`(502 KiB, 10 KiB)`。
    """
    # 每路先得到至多一半（256 KiB）的保底额度。
    half = MAX_TRUSTED_PROCESS_ARCHIVE_BYTES // 2
    stdout = min(stdout_bytes, half)
    stderr = min(stderr_bytes, half)
    # 保底分配后剩余的额度，先补stdout，再补stderr。
    remaining = MAX_TRUSTED_PROCESS_ARCHIVE_BYTES - stdout - stderr
    extra_stdout = min(stdout_bytes - stdout, remaining)
    stdout += extra_stdout
    remaining -= extra_stdout
    stderr += min(stderr_bytes - stderr, remaining)
    return stdout, stderr


def _stream_summary(
    name: Literal["stdout", "stderr"],
    observation: ProcessOutputObservation,
    archived: bytes,
) -> TrustedProcessStreamSummary:
    """由Owner的观察与实际归档的前缀组成一路输出的三层摘要。

    Args:
        name: 流名。
        observation: 终态Lease里这一路的输出观察（脱敏后的观察与落盘计量）。
        archived: 实际归档的前缀，是落盘前缀的开头部分。

    Returns:
        三层摘要；观察与落盘两层照抄`observation`，归档层按`archived`计算。

    Raises:
        ValueError: 三层摘要不一致（`pydantic.ValidationError`）。
    """
    return TrustedProcessStreamSummary(
        stream=name,
        observed_bytes=observation.observed_bytes,
        observed_sha256=observation.sha256,
        persisted_bytes=observation.persisted_bytes,
        persisted_sha256=observation.persisted_sha256,
        archived_bytes=len(archived),
        archived_sha256=hashlib.sha256(archived).hexdigest(),
        truncated=observation.truncated,
        archive_truncated=len(archived) < observation.persisted_bytes,
        eof=observation.eof,
    )


def _chunks(
    name: Literal["stdout", "stderr"], data: bytes
) -> tuple[TrustedProcessOutputChunk, ...]:
    """把一路归档前缀按固定大小切成分片，偏移从0起连续。

    Args:
        name: 流名。
        data: 这一路的归档前缀。

    Returns:
        每片 12 KiB（最后一片可以更短）的分片，按偏移递增；`data`为空时是空元组。
    """
    return tuple(
        TrustedProcessOutputChunk(
            stream=name,
            offset=offset,
            size_bytes=len(chunk),
            data_base64=base64.b64encode(chunk).decode("ascii"),
        )
        for offset in range(0, len(data), TRUSTED_PROCESS_OUTPUT_CHUNK_BYTES)
        if (chunk := data[offset : offset + TRUSTED_PROCESS_OUTPUT_CHUNK_BYTES])
    )


def build_trusted_process_output(
    profile: str,
    lease: ProcessLease,
    stdout: bytes,
    stderr: bytes,
) -> TrustedProcessOutputDocument:
    """从终态Lease及其已验证持久前缀构造确定性归档。

    相同的输入总是得到逐字节相同的文档，所以重建后可以与审计时的Artifact摘要比较。

    流程：
    1. 经JSON往返重新校验Lease；Lease必须是终态；
    2. 两路正文必须是`bytes`，长度与SHA-256等于Lease记录的落盘前缀；
    3. 按`_archive_lengths`分配归档额度，截取两路归档前缀；
    4. 组装两路三层摘要与总摘要，切分分片并组装文档（触发全部合同校验）。
    任一步失败都抛出`ValueError`，不产生部分结果。

    Args:
        profile: Process Profile标识（容器Profile的`profile_id`或宿主命令绑定的`label`）。
        lease: 进程的终态Lease。
        stdout: 从Run目录读出、已按Lease核对过的stdout落盘前缀。
        stderr: 同上，stderr的落盘前缀。

    Returns:
        通过全部校验的归档文档。

    Raises:
        ValueError: Lease不是终态、正文与Lease不一致，或文档不满足合同（含
            `pydantic.ValidationError`，例如`profile`格式不符）。
    """

    # 1. 重新校验Lease，只接受终态。
    checked = ProcessLease.model_validate_json(lease.model_dump_json())
    if checked.state not in {"exited", "failed", "unknown"}:
        raise ValueError("Trusted Process输出只能由终态Lease构造")
    # 2. 正文必须就是Lease记录的落盘前缀。
    for body, observation in ((stdout, checked.stdout), (stderr, checked.stderr)):
        if (
            type(body) is not bytes
            or len(body) != observation.persisted_bytes
            or hashlib.sha256(body).hexdigest() != observation.persisted_sha256
        ):
            raise ValueError("Trusted Process持久输出与Lease不一致")
    # 3. 两路归档字节数（合计不超过 512 KiB），按字节截取，可能截在多字节字符中间。
    stdout_length, stderr_length = _archive_lengths(len(stdout), len(stderr))
    archived_stdout, archived_stderr = stdout[:stdout_length], stderr[:stderr_length]
    # 4. 组装摘要与分片。
    stdout_summary = _stream_summary("stdout", checked.stdout, archived_stdout)
    stderr_summary = _stream_summary("stderr", checked.stderr, archived_stderr)
    summary = TrustedProcessOutputSummary(
        profile=profile,
        process_id=str(checked.process_id),
        state=cast(Literal["exited", "failed", "unknown"], checked.state),
        returncode=checked.returncode,
        stop_reason=cast(str, checked.stop_reason),
        stdout=stdout_summary,
        stderr=stderr_summary,
        complete=all(
            item.eof and not item.truncated and not item.archive_truncated
            for item in (stdout_summary, stderr_summary)
        ),
    )
    return TrustedProcessOutputDocument(
        summary=summary,
        chunks=(*_chunks("stdout", archived_stdout), *_chunks("stderr", archived_stderr)),
    )


def _reject_constant(_: str) -> None:
    """作为`json.loads`的`parse_constant`钩子，拒绝`NaN`、`Infinity`与`-Infinity`。

    Args:
        _: 遇到的常量名，不使用。

    Raises:
        ValueError: 总是抛出。
    """
    raise ValueError("JSON不允许非有限数字")


def parse_trusted_process_output(body: bytes) -> TrustedProcessOutputDocument:
    """严格解析规范JSONL，并拒绝重复摘要、乱码和重新编码差异。

    流程：
    1. 按UTF-8解码，逐行用`json.loads`解析（拒绝`NaN`与无穷大），按`kind`校验成记录；
    2. 第一行必须是摘要，其余行不能再有摘要；
    3. 组装文档，触发分片顺序、偏移、归档摘要与Artifact边界的校验；
    4. 重新序列化的字节必须与`body`完全相同，只接受规范编码。

    Args:
        body: 已归档的Artifact正文。

    Returns:
        通过全部校验的归档文档。

    Raises:
        ValueError: 任一步失败；消息统一为“Trusted Process Artifact正文损坏”，不回显原因与内容。
    """

    try:
        lines = body.decode("utf-8").splitlines()
        adapter: TypeAdapter[TrustedProcessOutputRecord] = TypeAdapter(TrustedProcessOutputRecord)
        parsed = [
            adapter.validate_python(json.loads(line, parse_constant=_reject_constant))
            for line in lines
        ]
        if not parsed or not isinstance(parsed[0], TrustedProcessOutputSummary):
            raise ValueError("缺少摘要")
        if any(isinstance(item, TrustedProcessOutputSummary) for item in parsed[1:]):
            raise ValueError("摘要重复")
        document = TrustedProcessOutputDocument(
            summary=parsed[0],
            chunks=tuple(
                item for item in parsed[1:] if isinstance(item, TrustedProcessOutputChunk)
            ),
        )
        if document.to_jsonl() != body:
            raise ValueError("正文不是规范JSONL")
        return document
    except (UnicodeError, json.JSONDecodeError, ValidationError, ValueError, RecursionError):
        raise ValueError("Trusted Process Artifact正文损坏") from None
