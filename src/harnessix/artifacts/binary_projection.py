"""只按持久Artifact用途解析正式Process契约，不猜测任意JSON字段的编码。"""

from __future__ import annotations

from collections.abc import Callable

from harnessix.processes.output_artifact import parse_process_output_document
from harnessix.processes.trusted_output import parse_trusted_process_output


def decode_process_artifact(
    body: bytes, purpose: str, checkpoint: Callable[[], None]
) -> tuple[bytes, ...]:
    """把Process输出正文按用途的正式合同解码，拼出stdout与stderr的原始字节，供保护层扫描。

    规范编码、连续偏移与流摘要由各自的解析器核验；拼接后再扫描，跨Chunk的Secret值也能被发现。

    Args:
        body: Artifact正文字节。
        purpose: `action_output`（可信Process输出）或`process_output`（历史Process输出）。
        checkpoint: 取消与期限检查，开始、每个Chunk与结束时调用。

    Returns:
        (stdout字节, stderr字节)。

    Raises:
        ValueError: 用途不是这两种之一，或正文不符合对应合同。
    """
    checkpoint()
    if purpose not in {"action_output", "process_output"}:
        raise ValueError("Artifact用途不是正式Process输出")
    document = (
        parse_trusted_process_output(body)
        if purpose == "action_output"
        else parse_process_output_document(body)
    )
    streams = {"stdout": bytearray(), "stderr": bytearray()}
    for chunk in document.chunks:
        checkpoint()
        streams[chunk.stream].extend(chunk.data())
    checkpoint()
    return tuple(bytes(stream) for stream in streams.values())
