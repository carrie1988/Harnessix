"""evalkit的唯一异常类型：固定代码加固定说明，不携带外部响应、异常正文或凭据。"""

from __future__ import annotations


class EvalkitError(Exception):
    """evalkit各模块拒绝输入、核验失败或外部服务失败时抛出的唯一异常。

    错误码是小写蛇形标识，以所属领域开头：`file_`、`artifact_`、`plugin_`、`output_`、
    `trials_`、`grader_`、`harbor_`、`langfuse_`，例如`file_invalid`、`harbor_source_invalid`、
    `langfuse_readback_mismatch`。
    命令行入口`evalkit.cli.main`捕获后只输出`{"reason": <错误码>}`并以退出码 1 结束，
    不输出说明文字；调用方按`code`区分失败类别（例如`evalkit.harbor`把`file_invalid`
    改写为`harbor_source_invalid`）。evalkit内部把其他异常转换成本异常时一律使用`from None`，
    原始异常和外部响应正文不会挂在异常链上。

    Attributes:
        code: 固定的错误码，小写蛇形标识，由抛出处写死，不含任何外部输入。
    """

    def __init__(self, code: str, message: str) -> None:
        """记录错误码，并把说明文字作为异常消息。

        Args:
            code: 固定的错误码，例如`file_invalid`；保存在`self.code`。
            message: 固定的简体中文说明，只描述失败类别，不包含参数值、响应正文、
                异常正文或凭据；`str(error)`返回这段文字。
        """
        super().__init__(message)
        self.code = code
