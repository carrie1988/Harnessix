"""把Provider中立的`ModelRequest`映射为Anthropic Messages的流式请求体。"""

from __future__ import annotations

from typing import Any

from harnessix.models._history import (
    InvalidModelRequest,
    budget_instruction,
    callable_aliases,
    current_tool_catalog_instruction,
    encode_json,
    messages_for,
    require_tool_support,
    wire_aliases,
    wire_directory,
)
from harnessix.models._json import strict_json
from harnessix.models._tool_schema import provider_tool_schema
from harnessix.models.config import AnthropicConfig
from harnessix.models.contracts import ModelRequest


def build_request(
    request: ModelRequest, config: AnthropicConfig
) -> tuple[dict[str, Any], dict[str, str]]:
    """把模型请求映射为Messages请求体，返回(请求体, 线上别名到原工具名的映射)。

    历史先经`_history.messages_for`规范化，再转成content block：工具结果并入user消息，相邻同角色消息
    合并，历史必须以user开始和结束。指令、预算说明与目录说明合并为system；thinking固定关闭。

    步骤：1. 检查工具支持；2. 转换历史（`_build_messages`）；3. 生成线上工具目录与工具定义；
    4. 组装请求体，输出上限 = min(端点输出上限, Turn剩余Token)；5. 加上system与工具字段；
    6. 请求体的JSON超过`max_request_bytes`时拒绝。

    Args:
        request: 本次模型请求。
        config: Anthropic端点配置。

    Returns:
        (请求体, 线上别名到原工具名的映射)。

    Raises:
        InvalidModelRequest: Provider不支持工具却有工具或工具历史、历史不符合Messages要求、工具目录
            无效，或请求体超过max_request_bytes。
    """
    # 第 1、2 步：工具支持与历史消息。
    require_tool_support(request, supports_tool_calls=config.capabilities.tool_calls)
    messages = _build_messages(request)
    # 第 3 步：线上目录与工具定义；描述以原工具名开头。
    names = wire_directory(request)
    tools: list[dict[str, Any]] = [
        {
            "name": alias,
            "description": definition.name + ": " + definition.description,
            "input_schema": provider_tool_schema(definition.input_schema),
        }
        for alias, definition in zip(names, request.wire_tools, strict=True)
    ]
    # 第 4 步：输出上限按Provider的Token解释；thinking固定关闭。
    body: dict[str, Any] = {
        "model": config.model,
        "max_tokens": min(
            config.max_output_tokens, request.remaining_tokens or request.budget.max_tokens
        ),
        "messages": messages,
        "stream": True,
        "thinking": {"type": "disabled"},
    }
    # 第 5 步：system段落以空行相连；有工具时才带工具选择。
    system = _system_notes(request, names)
    if system:
        body["system"] = "\n\n".join(system)
    if tools:
        body["tools"] = tools
        body["tool_choice"] = _tool_choice(request, config)
    # 第 6 步：按紧凑JSON的UTF-8字节数检查请求大小。
    if len(encode_json(body).encode()) > config.max_request_bytes:
        raise InvalidModelRequest("模型请求超过大小上限")
    return body, names


def _build_messages(request: ModelRequest) -> list[dict[str, Any]]:
    """把规范化的历史消息转成Messages的消息列表：相邻同角色消息合并为一条。

    Args:
        request: 本次模型请求。

    Returns:
        Messages格式的消息列表。

    Raises:
        InvalidModelRequest: 某条消息没有任何content block，或历史不是以user开始并以user结束。
    """
    messages: list[dict[str, Any]] = []
    for message in messages_for(request):
        role, blocks = _content_blocks(message)
        if not blocks:
            raise InvalidModelRequest("Anthropic 不接受空消息")
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})
    if messages[0]["role"] != "user" or messages[-1]["role"] != "user":
        raise InvalidModelRequest("Anthropic History 必须以 user 开始和结束，不支持 prefill")
    return messages


def _content_blocks(message: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """把一条规范化消息转成(角色, content block列表)。

    `tool`消息变成user角色的`tool_result`块，结论不是`succeeded`时标为错误；其他消息依次给出非空
    正文的`text`块与每个工具调用的`tool_use`块。

    Args:
        message: `messages_for`给出的一条规范化消息。

    Returns:
        (角色, content block列表)。
    """
    # 工具结果：正文原样作为`tool_result`的内容，按结论标记是否为错误。
    if message["role"] == "tool":
        result = strict_json(message["content"])
        assert isinstance(result, dict)
        tool_result = {
            "type": "tool_result",
            "tool_use_id": message["tool_call_id"],
            "content": message["content"],
            "is_error": result["outcome"] != "succeeded",
        }
        return "user", [tool_result]
    # 用户与助手消息：先放非空正文，再按顺序放工具调用（参数从JSON文本解析回对象）。
    blocks: list[dict[str, Any]] = []
    if message["content"]:
        blocks.append({"type": "text", "text": message["content"]})
    for call in message.get("tool_calls", []):
        blocks.append(
            {
                "type": "tool_use",
                "id": call["id"],
                "name": call["function"]["name"],
                "input": strict_json(call["function"]["arguments"]),
            }
        )
    return message["role"], blocks


def _system_notes(request: ModelRequest, names: dict[str, str]) -> tuple[str, ...]:
    """system里的非空段落，顺序为指令、预算说明、目录说明（只列本步可执行的别名）。

    Args:
        request: 本次模型请求。
        names: 线上别名到原工具名的映射。

    Returns:
        非空段落，按顺序。
    """
    return tuple(
        note
        for note in (
            request.instructions,
            budget_instruction(request),
            current_tool_catalog_instruction(request, callable_aliases(request, names)),
        )
        if note
    )


def _tool_choice(request: ModelRequest, config: AnthropicConfig) -> dict[str, Any]:
    """工具选择：强制工具时为`tool`并带别名，`tool_choice`为`required`时为`any`，否则为`auto`。

    Args:
        request: 本次模型请求。
        config: Anthropic端点配置。

    Returns:
        请求体里的`tool_choice`对象。
    """
    if request.forced_tool is not None:
        choice_type = "tool"
    elif request.tool_choice == "required":
        choice_type = "any"
    else:
        choice_type = "auto"
    choice: dict[str, Any] = {
        "type": choice_type,
        "disable_parallel_tool_use": not config.capabilities.parallel_tool_calls,
    }
    if request.forced_tool is not None:
        choice["name"] = wire_aliases(request)[request.forced_tool]
    return choice
