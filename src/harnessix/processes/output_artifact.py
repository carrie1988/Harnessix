"""ProcessResult已捕获双流的有界、二进制安全 JSONL 文档。

文档是一份Artifact正文：首行是摘要记录，其后是先stdout后stderr的Base64分片。每行不超过Artifact单页上
限，整份不超过Artifact上限。Artifact读取路径用`parse_process_output_document`核对已归档的正文。

本模块不写Artifact存储，也不处理受监督进程的输出归档（见`trusted_output.py`）。
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Annotated, Literal, Self

from pydantic import Field, TypeAdapter, ValidationError, model_validator

from harnessix.artifacts.contracts import MAX_ARTIFACT_BYTES, MAX_PAGE_BYTES
from harnessix.processes.contracts import MAX_CAPTURE_BYTES, ProcessResult, ProcessStream
from harnessix.tools.contracts import ReadContract, Revision

# 每个分片承载的原始字节数；Base64后为16 KiB，连同JSON字段仍低于Artifact单页上限。
PROCESS_OUTPUT_CHUNK_BYTES = 12 * 1024
# 分片数上限：两路输出各自最多MAX_CAPTURE_BYTES字节。
MAX_PROCESS_OUTPUT_CHUNKS = 2 * (
    (MAX_CAPTURE_BYTES + PROCESS_OUTPUT_CHUNK_BYTES - 1) // PROCESS_OUTPUT_CHUNK_BYTES
)


# 文档摘要里的一路输出：文档实际携带的前缀（字节数与摘要）以及进程实际写出的总量（字节数与摘要）。
# 校验保证携带的字节不多于观察到的字节，`truncated`当且仅当两者不等。
class ProcessOutputStreamSummary(ReadContract):
    stream: Literal["stdout", "stderr"]  # 这一路的流名。
    # 文档携带的前缀字节数，最大 1 MiB；等于`ProcessStream.captured_bytes`。
    captured_bytes: int = Field(ge=0, le=MAX_CAPTURE_BYTES)
    captured_sha256: Revision  # 携带前缀的SHA-256。
    observed_bytes: int = Field(ge=0)  # 进程实际写出并被读到的总字节数。
    observed_sha256: Revision  # 全部观察字节的SHA-256。
    truncated: bool  # 观察字节数多于携带字节数时为真。
    eof: bool  # 管道正常读到结尾时为真。

    @model_validator(mode="after")
    def consistent_counts(self) -> Self:
        """校验携带字节数不超过观察字节数，并且截断标志与两者的差一致。"""
        if self.observed_bytes < self.captured_bytes or self.truncated != (
            self.observed_bytes > self.captured_bytes
        ):
            raise ValueError("进程流归档摘要与捕获字节数不一致")
        return self


# 文档的首条记录：两路输出的摘要与整体是否完整。校验保证`complete`为真当且仅当两路都读到结尾
# 并且没有截断。
class ProcessOutputSummary(ReadContract):
    kind: Literal["summary"] = "summary"  # 记录类型判别值，摘要记录固定为`summary`。
    version: Literal["process-output/v1"] = "process-output/v1"  # 文档格式版本。
    stdout: ProcessOutputStreamSummary  # stdout的摘要。
    stderr: ProcessOutputStreamSummary  # stderr的摘要。
    complete: bool  # 两路都读到结尾且都没有截断时为真。

    @model_validator(mode="after")
    def truthful_completeness(self) -> Self:
        """校验`complete`与两路输出的EOF、截断事实一致。"""
        expected = all(stream.eof and not stream.truncated for stream in (self.stdout, self.stderr))
        if self.complete != expected:
            raise ValueError("进程输出完整性与双流证据不一致")
        return self


# 一个输出分片：所属的流、在该流已捕获前缀中的字节偏移、长度和Base64数据。校验保证数据是规范Base64并
# 且长度与`size_bytes`相同。
class ProcessOutputChunk(ReadContract):
    kind: Literal["chunk"] = "chunk"  # 记录类型判别值，分片记录固定为`chunk`。
    stream: Literal["stdout", "stderr"]  # 分片所属的流。
    # 分片首字节在该流携带前缀中的字节偏移，0 到 1 MiB。
    offset: int = Field(ge=0, le=MAX_CAPTURE_BYTES)
    # 分片的原始字节数，1 到`PROCESS_OUTPUT_CHUNK_BYTES`（12 KiB）。
    size_bytes: int = Field(ge=1, le=PROCESS_OUTPUT_CHUNK_BYTES)
    # 分片原始字节的规范Base64编码，不在`repr`里显示。
    data_base64: str = Field(max_length=4 * ((PROCESS_OUTPUT_CHUNK_BYTES + 2) // 3), repr=False)

    def data(self) -> bytes:
        """返回分片的原始字节。

        Returns:
            `data_base64`严格解码后的字节。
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
            raise ValueError("进程输出分片不满足规范Base64和字节长度")
        return self


# JSONL文档里的一行：按`kind`判别为摘要记录或分片记录，供`parse_process_output_document`逐行解析。
ProcessOutputRecord = Annotated[
    ProcessOutputSummary | ProcessOutputChunk, Field(discriminator="kind")
]


def _record_bytes(record: ReadContract) -> bytes:
    """把一条记录序列化为规范JSONL的一行。

    Args:
        record: 摘要或分片记录。

    Returns:
        记录的紧凑JSON（pydantic默认序列化）的UTF-8字节，末尾加一个换行。
    """
    return record.model_dump_json().encode() + b"\n"


def _reject_constant(_: str) -> None:
    """作为`json.loads`的`parse_constant`钩子，拒绝`NaN`、`Infinity`与`-Infinity`。

    Args:
        _: 遇到的常量名，不使用。

    Raises:
        ValueError: 总是抛出。
    """
    raise ValueError("JSON不允许非有限数字")


# 完整的输出文档：一条摘要加全部分片。由`process_output_document`从ProcessResult生成，
# 或由`parse_process_output_document`从Artifact正文读回。
#
# 校验保证：分片先stdout后stderr，同一流内偏移连续；拼回的每路字节与摘要里的字节数、SHA-256一致（未
# 截断时还要等于观察摘要）；序列化后每行与整份都在Artifact的字节边界之内。
class ProcessOutputDocument(ReadContract):
    summary: ProcessOutputSummary  # 首行的摘要记录。
    # 全部分片，先stdout后stderr，最多`MAX_PROCESS_OUTPUT_CHUNKS`个。
    chunks: tuple[ProcessOutputChunk, ...] = Field(max_length=MAX_PROCESS_OUTPUT_CHUNKS)

    def to_jsonl(self) -> bytes:
        """序列化为规范JSONL正文：摘要在首行，分片按原顺序各占一行。

        Returns:
            Artifact正文字节；每行以换行结尾，同一文档总是得到相同的字节。
        """
        return b"".join(_record_bytes(record) for record in (self.summary, *self.chunks))

    @model_validator(mode="after")
    def complete_captured_prefix(self) -> Self:
        """校验分片顺序与偏移、拼回的字节与摘要一致，以及序列化后的大小在Artifact边界之内。

        按以下三步检查，第一处不满足的检查决定错误消息：
        1. 按顺序拼回两路输出（`_reassemble_streams`）：分片先stdout后stderr，同一路的偏移连续；
        2. 每一路拼回的字节数与SHA-256等于摘要记录的落盘前缀；未截断的流还必须等于观察摘要
           （`_require_stream_matches_summary`）；
        3. 序列化后每一行不超过`MAX_PAGE_BYTES`，整份不超过`MAX_ARTIFACT_BYTES`。
        """
        captured_by_stream = _reassemble_streams(self.chunks)
        for stream in (self.summary.stdout, self.summary.stderr):
            _require_stream_matches_summary(stream, captured_by_stream[stream.stream])
        lines = tuple(_record_bytes(record) for record in (self.summary, *self.chunks))
        if any(len(line) > MAX_PAGE_BYTES for line in lines) or sum(map(len, lines)) > (
            MAX_ARTIFACT_BYTES
        ):
            raise ValueError("进程输出文档超过Artifact字节边界")
        return self


def _reassemble_streams(chunks: tuple[ProcessOutputChunk, ...]) -> dict[str, bytes]:
    """按顺序拼回stdout与stderr两路输出，返回“流名 → 拼回的字节”。

    分片必须先列完stdout再列stderr（stderr之后不能再出现stdout），这样同一份输出只有一种
    排列；每个分片的`offset`必须等于该路已拼回的字节数，不允许空洞或重叠。

    Args:
        chunks: 文档里的全部分片，按出现顺序。

    Returns:
        `{"stdout": 拼回的字节, "stderr": 拼回的字节}`；没有分片的流是空字节串。

    Raises:
        ValueError: 分片顺序不稳定，或偏移不连续。
    """
    grouped: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    previous_stream = "stdout"
    for chunk in chunks:
        if previous_stream == "stderr" and chunk.stream == "stdout":
            raise ValueError("进程输出分片顺序不稳定")
        previous_stream = chunk.stream
        data = grouped[chunk.stream]
        if chunk.offset != len(data):
            raise ValueError("进程输出分片偏移不连续")
        data.extend(chunk.data())
    return {name: bytes(data) for name, data in grouped.items()}


def _require_stream_matches_summary(stream: ProcessOutputStreamSummary, captured: bytes) -> None:
    """要求一路拼回的字节与流摘要一致。

    字节数等于`captured_bytes`，SHA-256等于`captured_sha256`；流没有截断时，落盘前缀就是完整
    输出，所以SHA-256还必须等于`observed_sha256`。

    Args:
        stream: 摘要里这一路的记录。
        captured: 由分片拼回的这一路字节。

    Raises:
        ValueError: 任一项不一致。
    """
    captured_sha256 = hashlib.sha256(captured).hexdigest()
    if (
        len(captured) != stream.captured_bytes
        or captured_sha256 != stream.captured_sha256
        or (not stream.truncated and captured_sha256 != stream.observed_sha256)
    ):
        raise ValueError("进程输出分片与流摘要不一致")


def _summary(
    name: Literal["stdout", "stderr"], stream: ProcessStream
) -> ProcessOutputStreamSummary:
    """由`ProcessResult`里的一路输出生成文档摘要记录。

    Args:
        name: 流名。
        stream: 已校验的捕获结果。

    Returns:
        携带字节数与观察计量照抄`stream`，`captured_sha256`按前缀重新计算的摘要记录。
    """
    data = stream.data()
    return ProcessOutputStreamSummary(
        stream=name,
        captured_bytes=stream.captured_bytes,
        captured_sha256=hashlib.sha256(data).hexdigest(),
        observed_bytes=stream.observed_bytes,
        observed_sha256=stream.observed_sha256,
        truncated=stream.truncated,
        eof=stream.eof,
    )


def _chunks(
    name: Literal["stdout", "stderr"], stream: ProcessStream
) -> tuple[ProcessOutputChunk, ...]:
    """把一路输出的携带前缀按`PROCESS_OUTPUT_CHUNK_BYTES`切成分片。

    Args:
        name: 流名。
        stream: 已校验的捕获结果。

    Returns:
        按偏移递增排列的分片；最后一片可以短于 12 KiB；前缀为空时是空元组。
    """
    data = stream.data()
    return tuple(
        ProcessOutputChunk(
            stream=name,
            offset=offset,
            size_bytes=len(chunk),
            data_base64=base64.b64encode(chunk).decode("ascii"),
        )
        for offset in range(0, len(data), PROCESS_OUTPUT_CHUNK_BYTES)
        if (chunk := data[offset : offset + PROCESS_OUTPUT_CHUNK_BYTES])
    )


def process_output_document(result: ProcessResult) -> ProcessOutputDocument | None:
    """全量保存Action已捕获前缀；超过Artifact上限时不二次截断。

    流程：
    1. 经JSON往返重新校验`result`；
    2. 生成两路摘要与分片，先以`model_construct`组装（不校验）；
    3. 再经JSON往返完整校验；只有“超过Artifact字节边界”这一种失败返回`None`，其他校验失败
       原样抛出。

    Args:
        result: 宿主进程的运行结果。

    Returns:
        完整的输出文档；序列化后某行超过Artifact单页上限或整份超过Artifact上限时为`None`，
        表示不生成Artifact。

    Raises:
        ValueError: `result`或生成的文档不符合合同（含`pydantic.ValidationError`）。
    """
    checked = ProcessResult.model_validate_json(result.model_dump_json())
    stdout, stderr = _summary("stdout", checked.stdout), _summary("stderr", checked.stderr)
    document = ProcessOutputDocument.model_construct(
        summary=ProcessOutputSummary(
            stdout=stdout,
            stderr=stderr,
            complete=all(stream.eof and not stream.truncated for stream in (stdout, stderr)),
        ),
        chunks=(*_chunks("stdout", checked.stdout), *_chunks("stderr", checked.stderr)),
    )
    try:
        return ProcessOutputDocument.model_validate_json(document.model_dump_json())
    except ValueError as error:
        if "Artifact字节边界" in str(error):
            return None
        raise


def parse_process_output_document(body: bytes) -> ProcessOutputDocument:
    """读取时重建强类型文档，并拒绝非规范JSONL或重复摘要。

    流程：
    1. 按UTF-8解码，逐行用`json.loads`解析（拒绝`NaN`与无穷大）并按`kind`校验成记录；
    2. 第一行必须是摘要，其余行不能再有摘要；
    3. 组装文档（触发全部跨记录校验）；
    4. 重新序列化的字节必须与`body`完全相同，保证只接受规范编码。

    Args:
        body: 已归档的Artifact正文。

    Returns:
        通过全部校验的输出文档。

    Raises:
        ValueError: 任一步失败，消息统一为“Process Artifact正文损坏”，不回显原因与内容。
    """
    try:
        raw = body.decode("utf-8")
        lines = raw.splitlines()
        adapter: TypeAdapter[ProcessOutputRecord] = TypeAdapter(ProcessOutputRecord)
        parsed = [
            adapter.validate_python(json.loads(line, parse_constant=_reject_constant))
            for line in lines
        ]
        if not parsed or not isinstance(parsed[0], ProcessOutputSummary):
            raise ValueError("缺少摘要")
        if any(isinstance(record, ProcessOutputSummary) for record in parsed[1:]):
            raise ValueError("摘要重复")
        document = ProcessOutputDocument(
            summary=parsed[0],
            chunks=tuple(record for record in parsed[1:] if isinstance(record, ProcessOutputChunk)),
        )
        if document.to_jsonl() != body:
            raise ValueError("正文不是规范JSONL")
        return document
    except (UnicodeError, json.JSONDecodeError, ValidationError, ValueError, RecursionError):
        raise ValueError("Process Artifact正文损坏") from None
