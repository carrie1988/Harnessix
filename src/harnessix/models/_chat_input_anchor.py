"""进程内已完成请求的封装证明；不持久化正文，重启后保守回退。

`OpenAIChatProvider.stream`在请求以completed或tool_calls结束时保存一份证明；下一步估算输入上界时
（`OpenAIChatProvider.estimate_input_tokens`），如果下一请求紧接这一请求、历史前缀与配置都没变，
就把与上一请求相同的工具定义与指令的字节数从上界中扣除：这些字节已计入上一请求的Provider用量。
证明只保存摘要，Provider关闭或重启后没有证明，估算按完整封装计入。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from harnessix.models._chat_mapping import build_request
from harnessix.models._history import encode_json
from harnessix.models.config import OpenAIChatConfig
from harnessix.models.contracts import ModelRequest


def _digest(value: Any) -> str:
    """计算值的紧凑JSON（`encode_json`）的UTF-8字节的SHA-256摘要。

    Args:
        value: 可JSON序列化的值。

    Returns:
        64 位小写十六进制摘要。
    """
    return hashlib.sha256(encode_json(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class CompletedChatInput:
    """只证明本实例上一成功请求；持久用量和历史前缀仍由 Runtime 验证。

    不可变；由`capture`创建，只保存在`OpenAIChatProvider`实例里。

    Attributes:
        thread_id: 上一请求所属的Thread。
        turn_id: 上一请求所属的Turn。
        step: 上一请求的模型步骤序号。
        history_items: 上一请求的历史Item个数。
        history_messages_sha256: 上一请求只含历史（无工具、指令与说明）时的`messages`的摘要。
        tools_sha256: 上一请求体里`tools`字段的摘要；没有工具时是空列表的摘要。
        instructions_sha256: 上一请求指令的摘要；没有指令时是`null`的摘要。
        config_sha256: 上一请求所用Provider配置的摘要。
    """

    thread_id: UUID
    turn_id: UUID
    step: int
    history_items: int
    history_messages_sha256: str
    tools_sha256: str
    instructions_sha256: str
    config_sha256: str

    @classmethod
    def capture(
        cls, request: ModelRequest, body: dict[str, Any], config: OpenAIChatConfig
    ) -> CompletedChatInput:
        """记下一次请求的封装证明：身份、步骤、历史长度，以及历史消息、工具、指令与配置的摘要。

        只保存摘要，不保存正文。历史消息的摘要按“只含历史”的映射计算（清空工具、指令与已用量，
        不附加目录说明），与`unchanged_wrapper_bytes`比较时的口径一致。

        Args:
            request: 刚发出的模型请求。
            body: 这次请求的完整请求体（`build_request`的结果）。
            config: 这次请求所用的Provider配置。

        Returns:
            这次请求的封装证明。

        Raises:
            InvalidModelRequest: 只含历史的映射失败。
        """
        prefix = request.model_copy(
            update={
                "tools": (),
                "instructions": None,
                "consumed_usage": None,
                "tool_choice": "auto",
                "forced_tool": None,
            }
        )
        prefix_body, _ = build_request(prefix, config, include_catalog_note=False)
        return cls(
            request.thread_id,
            request.turn_id,
            request.step,
            len(request.history),
            _digest(prefix_body["messages"]),
            _digest(body.get("tools", [])),
            _digest(request.instructions),
            _digest(config.model_dump(mode="json")),
        )

    def unchanged_wrapper_bytes(
        self,
        request: ModelRequest,
        body: dict[str, Any],
        prefix_body: dict[str, Any],
        config: OpenAIChatConfig,
        prefix_items: int,
    ) -> int:
        """下一步请求里可以从输入上界中扣除的重复封装字节数。

        只在紧接上一步、历史前缀与配置都没变时扣除：工具定义与指令各自与上一请求相同时各计一份；
        否则返回0。

        前提（任一不满足返回 0）：Thread与Turn相同且`request.step`恰好是上一步加 1；`prefix_items`
        等于上一请求的历史长度；这段前缀的消息摘要与上一请求相同；配置摘要相同。满足时，工具定义
        相同计入`tools`的紧凑JSON字节数，指令相同计入`{"role": "system", "content": 指令}`的紧凑JSON
        字节数。

        Args:
            request: 下一步的模型请求。
            body: 下一步的完整请求体。
            prefix_items: 被视为与上一请求相同的历史前缀长度。
            prefix_body: 只含前`prefix_items`个历史Item的请求体。
            config: 下一步所用的Provider配置。

        Returns:
            可以扣除的UTF-8字节数，不小于 0。
        """
        if (
            (self.thread_id, self.turn_id, self.step)
            != (request.thread_id, request.turn_id, request.step - 1)
            or self.history_items != prefix_items
            or self.history_messages_sha256 != _digest(prefix_body["messages"])
            or self.config_sha256 != _digest(config.model_dump(mode="json"))
        ):
            return 0
        redundant_bytes = 0
        tools = body.get("tools")
        if tools is not None and self.tools_sha256 == _digest(tools):
            redundant_bytes += len(encode_json(tools).encode("utf-8"))
        if request.instructions is not None and self.instructions_sha256 == _digest(
            request.instructions
        ):
            instruction = {"role": "system", "content": request.instructions}
            redundant_bytes += len(encode_json(instruction).encode("utf-8"))
        return redundant_bytes
