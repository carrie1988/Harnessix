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
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
