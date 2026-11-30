"""产品客户端稳定错误合同。"""

from __future__ import annotations


class ProductUIError(Exception):
    """产品客户端各层抛出的错误：稳定的错误码加一句可以直接显示的说明。

    说明里不放文件路径、异常原文或其他不可信内容。

    Attributes:
        code: 稳定的机器可读标识；界面按它选择帮助条目。
        message: 可以直接显示给用户的说明。
        retryable: 原样重试是否可能成功。
    """

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        """记下错误码、说明与可重试标志；异常文本就是`message`。

        Args:
            code: 稳定错误码，例如`controller_busy`。
            message: 固定的中文说明，不含路径或异常原文。
            retryable: 原样重试是否可能成功；默认False。它不授权自动重放领域命令。
        """
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
