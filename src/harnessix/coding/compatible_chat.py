"""兼容 OpenAI 接口的模型服务，以及各家不同的思考参数。"""

from __future__ import annotations

from typing import Any, ClassVar, Literal

import openai
from langchain_core.outputs import ChatGenerationChunk
from langchain_openai import ChatOpenAI

from harnessix.coding.chat import LiveChat, ServiceErrors

type ThinkingFormat = Literal["enable_thinking", "thinking_type", "chat_template_kwargs"]


class CompatibleChat(LiveChat, ChatOpenAI):
    """兼容 OpenAI Chat Completions 的服务，包括通义千问、DeepSeek 与自行部署的模型。

    Attributes:
        thinking_format: 开关思考的参数格式；None 表示服务没有这个开关。
        thinks: 是否思考。
        thinks_with_tools_only: 只在提供工具时思考，写摘要等内部调用不思考。
        thinking_options: 与开关一起发送的其他思考参数，例如令牌上限。
        omit_tool_choice: 服务不接受 `tool_choice` 参数。
    """

    # 这类服务在回复中途报告错误时，大多只有文字，没有类型。
    errors: ClassVar[ServiceErrors] = ServiceErrors(
        openai.APIConnectionError, openai.APITimeoutError, openai.APIError, explained=False
    )
    thinking_format: ThinkingFormat | None = None
    thinks: bool = False
    thinks_with_tools_only: bool = False
    thinking_options: dict[str, Any] = {}
    omit_tool_choice: bool = False

    def _get_request_payload(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """生成请求内容，按配置开关思考。

        Args:
            args: 见上游。
            kwargs: 见上游。

        Returns:
            请求内容。
        """
        payload: dict[str, Any] = super()._get_request_payload(*args, **kwargs)
        thinking = self.thinks and bool(payload.get("tools") or not self.thinks_with_tools_only)
        if self.omit_tool_choice or thinking:
            payload.pop("tool_choice", None)
        if thinking and self.thinking_format == "thinking_type":
            # DeepSeek 思考时要求历史中的每条回复都带有这个字段，否则拒绝请求。
            for message in payload["messages"]:
                if message["role"] == "assistant":
                    message.setdefault("reasoning_content", "")
        if switch := self._thinking_switch(on=thinking):
            payload["extra_body"] = {**(payload.get("extra_body") or {}), **switch}
        return payload

    def _thinking_switch(self, *, on: bool) -> dict[str, Any]:
        """生成开关思考的参数。

        Args:
            on: 是否思考。

        Returns:
            请求参数；服务没有这个开关时为空。
        """
        match self.thinking_format:
            case "enable_thinking":
                return {"enable_thinking": on, **(self.thinking_options if on else {})}
            case "thinking_type":
                return {"thinking": {"type": "enabled" if on else "disabled"}}
            case "chat_template_kwargs":
                return {"chat_template_kwargs": {"enable_thinking": on}}
        return {}

    def _convert_chunk_to_generation_chunk(
        self, chunk: dict[str, Any], *args: Any
    ) -> ChatGenerationChunk | None:
        """转换一段回复，并补上思考文字：LangChain 不读取这个非标准字段。

        Args:
            chunk: 服务返回的一段内容。
            args: 见上游。

        Returns:
            一段回复；没有内容时为 None。
        """
        piece = super()._convert_chunk_to_generation_chunk(chunk, *args)
        delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
        if piece and (text := delta.get("reasoning_content") or delta.get("reasoning")):
            piece.message.additional_kwargs["reasoning_content"] = text
        return piece
