"""定义Agent SDK跨Transport与协议边界共享的稳定错误。"""

from __future__ import annotations


class AgentSDKError(RuntimeError):
    """SDK抛出的唯一错误类型：服务端返回的错误、应答不合协议与传输失败都用它表示。

    调用方按`code`分支，不解析消息文本。`str(error)`的形状是`code: message [path]`。

    Attributes:
        code: 稳定的机器可读标识。服务端返回的错误沿用服务端的错误码；SDK自己产生的有
            `invalid_response`、`invalid_result`、`method_not_negotiated`、
            `negotiated_limit_exceeded`、`handshake_failed`，以及Transport的`server_closed`等。
        message: 可以展示给用户的说明。
        retryable: 原样重试同一操作是否可能成功；来自服务端，SDK自己产生的错误默认为`False`。
        path: 参数或结果里出错字段的位置（字段名与下标），没有时为空元组。
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        path: tuple[str | int, ...] = (),
    ) -> None:
        """创建一个SDK错误；`str(error)`为`code: message`，`path`非空时追加` [字段/下标/...]`。

        Args:
            code: 稳定的机器可读标识。
            message: 可以展示给用户的说明。
            retryable: 原样重试同一操作是否可能成功；默认假。
            path: 参数或结果里出错字段的位置（字段名与下标）；默认空元组。
        """
        location = "/".join(str(part) for part in path)
        super().__init__(f"{code}: {message}" + (f" [{location}]" if location else ""))
        self.code = code
        self.message = message
        self.retryable = retryable
        self.path = path
