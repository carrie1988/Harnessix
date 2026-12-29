"""Anthropic 的模型服务。"""

from __future__ import annotations

from typing import ClassVar

import anthropic
from langchain_anthropic import ChatAnthropic

from harnessix.coding.chat import LiveChat, ServiceErrors


class ClaudeChat(LiveChat, ChatAnthropic):
    """Anthropic 的 Messages 接口。"""

    # 这个接口在回复中途报告错误时会说明类型。
    errors: ClassVar[ServiceErrors] = ServiceErrors(
        anthropic.APIConnectionError, anthropic.APITimeoutError, anthropic.APIError, explained=True
    )
