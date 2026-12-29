"""协议帧的编码。"""

import json

from harnessix.protocol.contracts import (
    JsonRpcError,
    JsonRpcErrorData,
    JsonRpcErrorResponse,
    JsonRpcId,
    ProtocolModel,
)


def encode(message: ProtocolModel) -> bytes:
    """编码一帧。

    Args:
        message: 响应。

    Returns:
        一行 JSON，以换行结尾。
    """
    content = message.model_dump(mode="json", by_alias=True)
    text = json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return text.encode() + b"\n"


def error_frame(
    request_id: JsonRpcId | None,
    rpc_code: int,
    code: str,
    message: str,
    *,
    retryable: bool = False,
    path: tuple[str | int, ...] = (),
) -> bytes:
    """编码一个错误响应。

    Args:
        request_id: 请求编号；None 表示无法确认。
        rpc_code: JSON-RPC 错误码。
        code: 稳定的错误码，客户端据此判断。
        message: 展示给用户的说明。
        retryable: 稍后重试是否可能成功。
        path: 参数无效时，出错字段的位置。

    Returns:
        一行 JSON，以换行结尾。
    """
    data = JsonRpcErrorData(code=code, retryable=retryable, path=path)
    error = JsonRpcError(code=rpc_code, message=message[:512], data=data)
    return encode(JsonRpcErrorResponse(id=request_id, error=error))
