"""错误与它们的分类。位于依赖图底部，不导入本项目的其他模块。

约定：
- 错误用稳定的`code`（小写蛇形）标识，调用方按`code`分支，不解析`message`；
- `message`是可以展示给用户的说明，不包含第三方异常原文、路径或凭据。
"""

from __future__ import annotations

from enum import StrEnum


class KernelError(RuntimeError):
    """可以展示给用户的错误，不携带第三方异常的原文、路径或凭据。

    Attributes:
        code: 稳定的错误码，小写蛇形；调用方据此判断错误种类。
        message: 给用户看的说明。
        retryable: 原样重试是否可能成功。
    """

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        """记录错误码与说明。

        Args:
            code: 错误码，如 `workspace_path_denied`。
            message: 给用户看的说明。
            retryable: 原样重试是否可能成功。
        """
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


# 失败的粗分类，显示在界面、摘要与评测报告里。
# 分类回答“谁该处理”：INPUT由调用方修正输入，PROVIDER与模型服务有关，TOOL来自工具执行，
# APPROVAL是审批结果，BUDGET是预算或限额耗尽，CANCELLED是用户取消，INTERRUPTED是进程中断或
# 效果未知，STORAGE是状态库，CONFLICT是并发或顺序冲突，INTERNAL是未归类的内部错误。
class FailureCategory(StrEnum):
    # 输入错误：请求、历史游标、上下文等由调用方提供的内容不合规，由调用方修正。
    INPUT = "input"
    # 模型服务错误：Provider请求、流或输出出错。
    PROVIDER = "provider"
    # 工具执行错误：工具、补丁、进程、Artifact、测试、Git、Workspace、MCP等。
    TOOL = "tool"
    # 审批结果：被拒绝、过期或审批流程出错。
    APPROVAL = "approval"
    # 预算或限额耗尽：Token、时间、输出大小、上下文压缩无法继续等。
    BUDGET = "budget"
    # 用户或调用方取消。
    CANCELLED = "cancelled"
    # 进程中断或效果未知。
    INTERRUPTED = "interrupted"
    # 状态库错误：存储、投影、事件损坏、迁移等。
    STORAGE = "storage"
    # 并发或顺序冲突：序号冲突、运行时忙、重试的不是最新Turn等。
    CONFLICT = "conflict"
    # 没有任何规则命中的内部错误。
    INTERNAL = "internal"
