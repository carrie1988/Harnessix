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

# 每个分片承载的原始字节数；Base64后为16 KiB，连同JSON字段仍低于Artifact单页上限。
TRUSTED_PROCESS_OUTPUT_CHUNK_BYTES = 12 * 1024
# 两路输出合计归档的原始字节上限；分配方式见_archive_lengths。
MAX_TRUSTED_PROCESS_ARCHIVE_BYTES = 512 * 1024
# 分片数上限：按每路各自占满归档上限估算。
MAX_TRUSTED_PROCESS_OUTPUT_CHUNKS = 2 * (
    (MAX_TRUSTED_PROCESS_ARCHIVE_BYTES + TRUSTED_PROCESS_OUTPUT_CHUNK_BYTES - 1)
    // TRUSTED_PROCESS_OUTPUT_CHUNK_BYTES
)


class TrustedProcessStreamSummary(ReadContract):
    """同时记录Owner观察、持久前缀和Artifact归档前缀。"""

    stream: Literal["stdout", "stderr"]
    observed_bytes: int = Field(ge=0)
    observed_sha256: Revision
    persisted_bytes: int = Field(ge=0)
    persisted_sha256: Revision
    archived_bytes: int = Field(ge=0, le=MAX_TRUSTED_PROCESS_ARCHIVE_BYTES)
    archived_sha256: Revision
    truncated: bool
    archive_truncated: bool
    eof: bool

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
    """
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

    kind: Literal["summary"] = "summary"
    version: Literal["trusted-process-output/v1"] = "trusted-process-output/v1"
    profile: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    process_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    state: Literal["exited", "failed", "unknown"]
    returncode: int | None = None
    stop_reason: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    stdout: TrustedProcessStreamSummary
    stderr: TrustedProcessStreamSummary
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
        """返回不含归档内部字段、但可独立验证的有界Tool Result摘要。"""

        def stream(value: TrustedProcessStreamSummary) -> dict[str, JsonValue]:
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
    kind: Literal["chunk"] = "chunk"
    stream: Literal["stdout", "stderr"]
    offset: int = Field(ge=0, le=MAX_TRUSTED_PROCESS_ARCHIVE_BYTES)
    size_bytes: int = Field(ge=1, le=TRUSTED_PROCESS_OUTPUT_CHUNK_BYTES)
    data_base64: str = Field(
        max_length=4 * ((TRUSTED_PROCESS_OUTPUT_CHUNK_BYTES + 2) // 3), repr=False
    )

    def data(self) -> bytes:
        """返回分片的原始字节。"""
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


TrustedProcessOutputRecord = Annotated[
    TrustedProcessOutputSummary | TrustedProcessOutputChunk,
    Field(discriminator="kind"),
]


def _record_bytes(record: ReadContract) -> bytes:
    return record.model_dump_json().encode("utf-8") + b"\n"


# 完整的归档文档：一条摘要加全部分片。由`build_trusted_process_output`从终态Lease和落盘输出构造，
# 或由`parse_trusted_process_output`从Artifact正文读回；公开摘要和诊断预览都从它派生。
#
# 校验保证：分片先stdout后stderr，同一流内偏移连续；拼回的每路字节与摘要里的归档字节数、
# SHA-256一致；序列化后每行与整份都在Artifact的字节边界之内。
class TrustedProcessOutputDocument(ReadContract):
    summary: TrustedProcessOutputSummary
    chunks: tuple[TrustedProcessOutputChunk, ...] = Field(
        max_length=MAX_TRUSTED_PROCESS_OUTPUT_CHUNKS
    )

    def to_jsonl(self) -> bytes:
        """序列化为规范JSONL正文：摘要在首行，分片按原顺序各占一行。"""
        return b"".join(_record_bytes(item) for item in (self.summary, *self.chunks))

    @model_validator(mode="after")
    def complete_archived_prefix(self) -> Self:
        """校验分片顺序与偏移、拼回的字节与归档摘要一致，以及序列化后的大小在Artifact边界之内。"""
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
        for stream in (self.summary.stdout, self.summary.stderr):
            archived = bytes(grouped[stream.stream])
            if (
                len(archived) != stream.archived_bytes
                or hashlib.sha256(archived).hexdigest() != stream.archived_sha256
            ):
                raise ValueError("Trusted Process归档正文与摘要不一致")
        lines = tuple(_record_bytes(item) for item in (self.summary, *self.chunks))
        if any(len(line) > MAX_PAGE_BYTES for line in lines) or sum(map(len, lines)) > (
            MAX_ARTIFACT_BYTES
        ):
            raise ValueError("Trusted Process输出文档超过Artifact边界")
        return self


# 新结果带预览时使用的公开版本；更早的预览版本见_LEGACY_PREVIEWS，只用于重建历史结果。
_CURRENT_PREVIEW_VERSION = "trusted-process-output/v4"
LegacyPreviewVersion = Literal["trusted-process-output/v2", "trusted-process-output/v3"]


def trusted_process_public_output(
    document: TrustedProcessOutputDocument,
    *,
    include_preview: bool = False,
    legacy_preview: LegacyPreviewVersion | None = None,
) -> dict[str, JsonValue]:
    """从同一验真文档派生公开合同；默认形状是不带预览的v1纯摘要。

    include_preview派生当前v4预览；legacy_preview只用于按原版本重建已审计的v2前缀或v3尾部预览。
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
    """

    candidates = [current]
    versions = (_CURRENT_PREVIEW_VERSION, *LEGACY_PREVIEW_VERSIONS)
    version = current.get("version")
    if isinstance(version, str) and version in versions:
        candidates.extend(
            trusted_process_public_output(document, legacy_preview=older)
            for older in LEGACY_PREVIEW_VERSIONS[versions.index(version) :]
        )
        candidates.append(trusted_process_public_output(document))
    return next(
        (item for item in candidates if canonical_digest(item) == expected_sha256),
        None,
    )


# 终端转义序列（ECMA-48/35）：CSI如颜色与光标移动；OSC与DCS、SOS、PM、APC控制串以BEL或ST结束，
# 控制串内容不含C0控制字符，因此不会越过终止符吞掉后续输出；其余为ESC后接可选中间字节与一个
# 终止字节，如ESC 7、ESC ( B。未闭合或畸形的ESC不匹配，仍按控制字符使整流不可显示，不展示残片。
_TERMINAL_ESCAPE_SEQUENCE = re.compile(
    rb"\x1b\[[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]"
    rb"|\x1b[\]PX^_][^\x00-\x1f\x7f]*(?:\x07|\x1b\\)"
    rb"|\x1b(?![\[\]PX^_])[\x20-\x2f]*[\x30-\x7e]"
)


class _DisplayStream(NamedTuple):
    """一路归档流去除终端转义序列后的结果，供v4尾部预览换算原流偏移。"""

    # 去除转义序列后的可显示UTF-8正文，及被去除序列在原归档流中按位置升序的[起, 止)字节区间。
    text: bytes
    escapes: tuple[tuple[int, int], ...]


def _archived_stream(document: TrustedProcessOutputDocument, name: str) -> bytes:
    return b"".join(chunk.data() for chunk in document.chunks if chunk.stream == name)


def _is_displayable(text: str) -> bool:
    return all(char.isprintable() or char in "\t\r\n" for char in text)


def _visible_stream(document: TrustedProcessOutputDocument, name: str) -> bytes | None:
    """v2/v3规则：整个归档前缀须是可显示UTF-8；不将后半段含乱码/控制符的流伪装成普通文本。"""
    data = _archived_stream(document, name)
    try:
        decoded = data.decode("utf-8")
    except UnicodeError:
        return None
    return data if _is_displayable(decoded) else None


def _display_stream(document: TrustedProcessOutputDocument, name: str) -> _DisplayStream | None:
    """v4规则：原流须是合法UTF-8，去除完整终端转义序列后整个正文仍须可显示。

    转义序列全由ASCII组成，在合法UTF-8中只落在字符边界上，去除后不会拼出原流没有的字符。
    """
    data = _archived_stream(document, name)
    try:
        data.decode("utf-8")
    except UnicodeError:
        return None
    escapes = tuple(match.span() for match in _TERMINAL_ESCAPE_SEQUENCE.finditer(data))
    text = _TERMINAL_ESCAPE_SEQUENCE.sub(b"", data)
    return _DisplayStream(text, escapes) if _is_displayable(text.decode("utf-8")) else None


def _stream_preview(document: TrustedProcessOutputDocument, name: str) -> dict[str, JsonValue]:
    """v2：取归档流最前至多1 KiB，截到完整UTF-8字符；整流不可显示时text为null。"""
    data = _visible_stream(document, name)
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
    """最后至多8 KiB的起点，后移到完整UTF-8字符。"""
    start = max(0, len(data) - MAX_PROCESS_TAIL_PREVIEW_STREAM_BYTES)
    while start < len(data) and data[start] & 0xC0 == 0x80:
        start += 1
    return start


def _stream_tail(document: TrustedProcessOutputDocument, name: str) -> dict[str, JsonValue]:
    """v3：取归档流最后至多8 KiB；offset为起点在流中的字节偏移。"""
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
    """
    summary = document.summary.stdout if name == "stdout" else document.summary.stderr
    stream = _display_stream(document, name)
    if stream is None:
        return {
            "text": None,
            "offset": 0,
            "size_bytes": 0,
            "removed_escape_bytes": 0,
            "truncated": True,
        }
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
    """正文第text_start字节之前那个正文字节在原流中的结束位置；text_start为0时是流首。"""
    if text_start == 0:
        return 0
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
LEGACY_PREVIEW_VERSIONS: tuple[LegacyPreviewVersion, ...] = tuple(_LEGACY_PREVIEWS)


def _archive_lengths(stdout_bytes: int, stderr_bytes: int) -> tuple[int, int]:
    """把归档额度分给两路输出，返回各自归档的字节数。

    每路先保证至多一半额度；一路用不满时，余下的额度先补给stdout，再补给stderr。
    """
    half = MAX_TRUSTED_PROCESS_ARCHIVE_BYTES // 2
    stdout = min(stdout_bytes, half)
    stderr = min(stderr_bytes, half)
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
    """由Owner的观察与实际归档的前缀组成一路输出的三层摘要。"""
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
    """把一路归档前缀按固定大小切成分片，偏移从0起连续。"""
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
    """从终态Lease及其已验证持久前缀构造确定性归档。"""

    checked = ProcessLease.model_validate_json(lease.model_dump_json())
    if checked.state not in {"exited", "failed", "unknown"}:
        raise ValueError("Trusted Process输出只能由终态Lease构造")
    for body, observation in ((stdout, checked.stdout), (stderr, checked.stderr)):
        if (
            type(body) is not bytes
            or len(body) != observation.persisted_bytes
            or hashlib.sha256(body).hexdigest() != observation.persisted_sha256
        ):
            raise ValueError("Trusted Process持久输出与Lease不一致")
    stdout_length, stderr_length = _archive_lengths(len(stdout), len(stderr))
    archived_stdout, archived_stderr = stdout[:stdout_length], stderr[:stderr_length]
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
    raise ValueError("JSON不允许非有限数字")


def parse_trusted_process_output(body: bytes) -> TrustedProcessOutputDocument:
    """严格解析规范JSONL，并拒绝重复摘要、乱码和重新编码差异。"""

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
