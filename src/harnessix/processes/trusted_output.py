"""受监督进程（Trusted Process Action）终态输出的有界、二进制安全归档文档，以及由它派生的公开摘要。

归档文档是一份JSONL的Artifact正文：首行摘要同时记录Owner观察、落盘前缀和归档前缀三层事实，
其后是先stdout后stderr的Base64分片；两路合计最多归档512 KiB。宿主与容器两种Process Action共用这一文
档。模型可见的公开摘要（v1纯摘要，或带诊断预览的v2至v4）都从同一份已验真的文档派生；旧预览版本只为按
原审计Hash重建历史结果而保留。

本模块不读取Lease库或输出文件，也不写Artifact存储；公开摘要的校验合同在`public_output.py`。
"""

from __future__ import annotations

import base64
import codecs
import hashlib
import json
import re
from collections.abc import Callable
from typing import Annotated, Literal, NamedTuple, Self, cast

from pydantic import Field, JsonValue, TypeAdapter, ValidationError, model_validator

from harnessix.artifacts.contracts import MAX_ARTIFACT_BYTES, MAX_PAGE_BYTES
from harnessix.execution.contracts import canonical_digest
from harnessix.processes.public_output import (
    MAX_PROCESS_PREVIEW_STREAM_BYTES,
    MAX_PROCESS_TAIL_PREVIEW_STREAM_BYTES,
)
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
    # 归档文档与v1公开摘要的格式版本；带预览的公开版本（v2～v4）只改公开输出，不改归档文档。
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
            `trusted-process-output/v1`形状的公开摘要，可用`PublicProcessOutputSummary`校验；
            带预览的版本由`trusted_process_public_output`在它之上改写`version`并追加预览。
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


# 新结果带预览时使用的公开版本；更早的预览版本见_LEGACY_PREVIEWS，只用于重建历史结果。
_CURRENT_PREVIEW_VERSION = "trusted-process-output/v4"
# 只用于重建已审计历史结果的预览版本：v2是每流前1 KiB前缀，v3是每流最后8 KiB尾部（不去除转义序列）。
LegacyPreviewVersion = Literal["trusted-process-output/v2", "trusted-process-output/v3"]


def trusted_process_public_output(
    document: TrustedProcessOutputDocument,
    *,
    include_preview: bool = False,
    legacy_preview: LegacyPreviewVersion | None = None,
) -> dict[str, JsonValue]:
    """从同一验真文档派生公开合同；默认形状是不带预览的v1纯摘要。

    include_preview派生当前v4预览；legacy_preview只用于按原版本重建已审计的v2前缀或v3尾部预览。

    Args:
        document: 已通过合同校验的归档文档。
        include_preview: 为真时把`version`改为`trusted-process-output/v4`，并追加每流去除转义
            序列后的尾部预览。
        legacy_preview: 要重建的历史预览版本（v2或v3）；为`None`时不重建历史预览。不能与
            `include_preview`同时给出。

    Returns:
        公开摘要的JSON对象：两个选项都没给出时是v1纯摘要；否则是对应版本，多出
        `diagnostic_preview`（`stdout`、`stderr`各一项）。每次调用返回新对象。

    Raises:
        ValueError: `include_preview`与`legacy_preview`同时给出。
    """

    if include_preview and legacy_preview:
        raise ValueError("Process公开输出只能选择一个预览版本")
    public = document.summary.public_output()
    if include_preview:
        public["version"] = _CURRENT_PREVIEW_VERSION
        public["diagnostic_preview"] = {
            name: _stream_display_tail(document, name) for name in ("stdout", "stderr")
        }
    if legacy_preview:
        build = _LEGACY_PREVIEWS[legacy_preview]
        public["version"] = legacy_preview
        public["diagnostic_preview"] = {
            name: build(document, name) for name in ("stdout", "stderr")
        }
    return public


def recorded_process_public_output(
    document: TrustedProcessOutputDocument,
    current: dict[str, JsonValue],
    expected_sha256: str,
) -> dict[str, JsonValue] | None:
    """按原审计Hash选择同一文档的公开形状：当前合同，或当前预览版之前的各预览版与v1纯摘要。

    只重建已审计事实，不给旧终态追加新预览；无预览的形状没有历史候选。

    流程：
    1. 候选的第一个是`current`；
    2. `current`的版本是某个预览版本（v4、v3或v2）时，再依次加入比它更早的预览版本（v4之后是
       v3、v2，v3之后是v2，v2之后没有），最后加入v1纯摘要；
    3. 返回第一个规范JSON摘要（`canonical_digest`）等于`expected_sha256`的候选。

    Args:
        document: 由同一Process重建的归档文档。
        current: 调用方按当前规则派生的公开摘要（容器Profile带v4预览；宿主命令按绑定的形状）。
        expected_sha256: Router审计记录里的公开输出摘要。

    Returns:
        摘要匹配的那个公开摘要；没有候选匹配时为`None`，调用方据此报输出与审计不一致。
    """

    # 1～2. 候选按“当前形状、更早的预览版本、v1纯摘要”的顺序排列。
    candidates = [current]
    versions = (_CURRENT_PREVIEW_VERSION, *LEGACY_PREVIEW_VERSIONS)
    version = current.get("version")
    if isinstance(version, str) and version in versions:
        candidates.extend(
            trusted_process_public_output(document, legacy_preview=older)
            for older in LEGACY_PREVIEW_VERSIONS[versions.index(version) :]
        )
        candidates.append(trusted_process_public_output(document))
    # 3. 按原审计Hash选中第一个匹配的形状。
    return next(
        (item for item in candidates if canonical_digest(item) == expected_sha256),
        None,
    )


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


def _visible_stream(document: TrustedProcessOutputDocument, name: str) -> bytes | None:
    """v2/v3规则：整个归档前缀须是可显示UTF-8；不将后半段含乱码/控制符的流伪装成普通文本。

    归档前缀在多字节字符中间被截断时同样不是合法UTF-8，结果为`None`。

    Args:
        document: 已校验的归档文档。
        name: 流名。

    Returns:
        整个归档前缀是合法UTF-8且解码后可显示时返回它本身；否则为`None`。
    """
    data = _archived_stream(document, name)
    try:
        decoded = data.decode("utf-8")
    except UnicodeError:
        return None
    return data if _is_displayable(decoded) else None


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


def _stream_preview(document: TrustedProcessOutputDocument, name: str) -> dict[str, JsonValue]:
    """v2：取归档流最前至多1 KiB，截到完整UTF-8字符；整流不可显示时text为null。

    Args:
        document: 已校验的归档文档。
        name: 流名。

    Returns:
        `{"text", "size_bytes", "truncated"}`：`text`是前至多 1024 字节、去掉末尾不完整字符后的
        文本，不可显示时为`None`；`size_bytes`是`text`的UTF-8字节数（`None`时为 0）；
        `truncated`为真当且仅当`size_bytes`小于该路的观察字节数。
    """
    data = _visible_stream(document, name)
    # 增量解码器以`final=False`解码前1 KiB：末尾不完整的多字节字符留在解码器里，不进入正文。
    text = (
        None
        if data is None
        else codecs.getincrementaldecoder("utf-8")().decode(
            data[:MAX_PROCESS_PREVIEW_STREAM_BYTES], final=False
        )
    )
    size = len(text.encode("utf-8")) if text is not None else 0
    summary = document.summary.stdout if name == "stdout" else document.summary.stderr
    return {"text": text, "size_bytes": size, "truncated": size < summary.observed_bytes}


def _tail_start(data: bytes) -> int:
    """最后至多8 KiB的起点，后移到完整UTF-8字符。

    Args:
        data: 合法UTF-8字节串（v3的归档流，或v4去除转义序列后的正文）。

    Returns:
        尾部预览在`data`中的起始字节下标：先取`len(data) - 8192`（不小于 0），再跳过UTF-8后续
        字节（`10xxxxxx`），使起点落在字符开头；因此尾部可能略短于 8 KiB。
    """
    start = max(0, len(data) - MAX_PROCESS_TAIL_PREVIEW_STREAM_BYTES)
    # 0xC0 掩码取最高两位，等于 0x80 说明是多字节字符的后续字节。
    while start < len(data) and data[start] & 0xC0 == 0x80:
        start += 1
    return start


def _stream_tail(document: TrustedProcessOutputDocument, name: str) -> dict[str, JsonValue]:
    """v3：取归档流最后至多8 KiB；offset为起点在流中的字节偏移。

    Args:
        document: 已校验的归档文档。
        name: 流名。

    Returns:
        `{"text", "offset", "size_bytes", "truncated"}`。整个归档前缀不可显示时为
        `text=None, offset=0, size_bytes=0, truncated=True`；否则`text`是尾部文本，`offset`是它在
        该流中的起始字节偏移，`size_bytes`是它的字节数，`truncated`为真当且仅当`size_bytes`小于
        观察字节数（前面另有输出，或落盘、归档层截断）。
    """
    summary = document.summary.stdout if name == "stdout" else document.summary.stderr
    data = _visible_stream(document, name)
    if data is None:
        return {"text": None, "offset": 0, "size_bytes": 0, "truncated": True}
    start = _tail_start(data)
    size = len(data) - start
    return {
        "text": data[start:].decode("utf-8"),
        "offset": start,
        "size_bytes": size,
        "truncated": size < summary.observed_bytes,
    }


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


# 历史预览版本由新到旧；重建已审计终态时只尝试原版本及更早的形状，不给旧事实追加新预览。
_LEGACY_PREVIEWS: dict[
    LegacyPreviewVersion, Callable[[TrustedProcessOutputDocument, str], dict[str, JsonValue]]
] = {
    "trusted-process-output/v3": _stream_tail,
    "trusted-process-output/v2": _stream_preview,
}
# 历史预览版本的有序元组，由新到旧：`("trusted-process-output/v3", "trusted-process-output/v2")`；
# Artifact读取端据此按已提交结果的`version`选择重建方式。
LEGACY_PREVIEW_VERSIONS: tuple[LegacyPreviewVersion, ...] = tuple(_LEGACY_PREVIEWS)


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
