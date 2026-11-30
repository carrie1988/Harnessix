"""把`action_output`正文按可信Process输出的正式合同解码，不猜测任意JSON字段的编码。"""

from __future__ import annotations

from collections.abc import Callable

from harnessix.processes.trusted_output import parse_trusted_process_output


def decode_process_artifact(body: bytes, checkpoint: Callable[[], None]) -> tuple[bytes, ...]:
    """把`action_output`正文按可信Process输出合同解码，拼出stdout与stderr的原始字节，供保护层扫描。

    规范编码、连续偏移与流摘要由`parse_trusted_process_output`核验；拼接后再扫描，跨Chunk的
    Secret值也能被发现。

    Args:
        body: Artifact正文字节。
        checkpoint: 取消与期限检查，开始、每个Chunk与结束时调用。

    Returns:
        (stdout字节, stderr字节)。

    Raises:
        ValueError: 正文不符合可信Process输出合同。
    """
    checkpoint()
    document = parse_trusted_process_output(body)
    streams = {"stdout": bytearray(), "stderr": bytearray()}
    for chunk in document.chunks:
        checkpoint()
        streams[chunk.stream].extend(chunk.data())
    checkpoint()
    return tuple(bytes(stream) for stream in streams.values())
