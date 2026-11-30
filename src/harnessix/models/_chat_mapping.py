"""把Provider中立的`ModelRequest`映射为Chat Completions的流式请求体。

端点差异集中在这里：前缀缓存布局（prompt_cache）、思考开关的线上格式（thinking_format）、工具选择的
省略或降级，以及输出上限参数名。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import JsonValue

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
from harnessix.models._tool_schema import provider_tool_schema
from harnessix.models.config import OpenAIChatConfig
from harnessix.models.contracts import ModelRequest


def _thinking_switch(
    config: OpenAIChatConfig, thinking: bool, output_tokens: int
) -> dict[str, JsonValue]:
    """顶层enable_thinking格式的思考参数：开关，以及随开启思考的请求发送的上限或强度档位。

    思考上限 = min(`config.thinking_budget`, `output_tokens` − 1)：至少为可见回答留 1 个Token。

    Args:
        config: 端点配置；读取`thinking_budget`与`reasoning_effort`。
        thinking: 本请求是否思考。
        output_tokens: 本请求的输出上限，Provider的Token数。

    Returns:
        并入`extra_body`的字段：总有`enable_thinking`；思考时按配置另带`thinking_budget`或
        `reasoning_effort`。

    Raises:
        InvalidModelRequest: 思考且配置了思考上限，但`output_tokens`小于 2。
    """
    switch: dict[str, JsonValue] = {"enable_thinking": thinking}
    if thinking and config.thinking_budget is not None:
        if output_tokens < 2:
            raise InvalidModelRequest("整体输出预算不足以同时容纳思考与回答")
        # 配置是上限；输出收缩时仍为可见回答留出余量，不扩张任务预算。
        switch["thinking_budget"] = min(config.thinking_budget, output_tokens - 1)
    if thinking and config.reasoning_effort is not None:
        switch["reasoning_effort"] = config.reasoning_effort
    return switch


def build_request(
    request: ModelRequest, config: OpenAIChatConfig, *, include_catalog_note: bool = True
) -> tuple[dict[str, Any], dict[str, str]]:
    """把模型请求映射为Chat Completions请求体，返回(请求体, 线上别名到原工具名的映射)。

    指令与逐请求说明（目录说明、预算说明）的位置随prompt_cache变化：默认都是开头的system消息；
    explicit_tail放在打了缓存标记的稳定前缀之后；stable_tail把说明作为末尾的user消息。

    步骤：
    1. Provider不支持工具时，请求不能带工具，历史里也不能有工具调用、目录拒绝或工具结果。
    2. 生成线上工具目录与工具定义，转换历史消息，收集逐请求说明。
    3. 按`prompt_cache`布局放置指令与说明（`_place_instructions`）。
    4. 决定本请求是否思考；原生思考格式下给每条助手消息补上`reasoning_content`。
    5. 组装请求体：输出上限 = min(端点输出上限, Turn剩余Token)；有工具时加工具字段
       （`_tool_fields`）；按思考格式加`extra_body`（`_thinking_extra_body`）。
    6. 请求体的JSON超过`max_request_bytes`时拒绝。

    Args:
        request: 模型请求。
        config: 端点配置。
        include_catalog_note: 是否附加目录说明；估算可复用历史时关闭。

    Returns:
        (请求体, 线上别名到原工具名的映射)。

    Raises:
        InvalidModelRequest: Provider不支持工具却有工具或工具历史、历史或工具目录无效、输出预算
            放不下思考预算，或请求体超过max_request_bytes。
    """
    # 第 1、2 步：工具支持、线上目录与工具定义、历史消息与逐请求说明。
    require_tool_support(request, supports_tool_calls=config.capabilities.tool_calls)
    names = wire_directory(request)
    tools = _wire_tools(request, names)
    # 本请求允许的输出上限，按Provider的Token数解释：取Runtime给出的`remaining_tokens`（未配置
    # Context Planner时它的数值来自`Budget.max_output_chars`，见`ModelRequest.remaining_tokens`），
    # 没有给出时取Turn的Token预算`Budget.max_tokens`。
    output_limit_tokens = request.remaining_tokens or request.budget.max_tokens
    messages = messages_for(request, tool_result_format=config.tool_result_format)
    notes = _request_notes(request, names, include_catalog_note=include_catalog_note)
    # 第 3 步：按前缀缓存布局放置指令与说明。
    messages = _place_instructions(request.instructions, messages, notes, config.prompt_cache)
    # 按工具步骤思考时，无工具请求（摘要、收尾回复）不思考。
    thinking = bool(config.enable_thinking) and not (config.thinking_tool_steps_only and not tools)
    native_thinking = config.thinking_format == "thinking_type" and thinking
    if native_thinking:
        # 思考模式下带工具的历史助手消息须携带reasoning_content；不回传推理内容时以空串满足协议。
        messages = [
            {**message, "reasoning_content": message.get("reasoning_content", "")}
            if message.get("role") == "assistant"
            else message
            for message in messages
        ]
    # 第 5 步：组装请求体；输出上限按Provider的Token解释。
    output_tokens = min(config.max_output_tokens, output_limit_tokens)
    body: dict[str, Any] = {
        "model": config.model,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
        config.output_token_parameter: output_tokens,
    }
    if tools:
        body.update(_tool_fields(request, config, tools, native_thinking=native_thinking))
    extra_body = _thinking_extra_body(config, thinking, output_tokens)
    if extra_body is not None:
        body["extra_body"] = extra_body
    # 第 6 步：按紧凑JSON的UTF-8字节数检查请求大小。
    if len(encode_json(body).encode()) > config.max_request_bytes:
        raise InvalidModelRequest("模型请求超过大小上限")
    return body, names


def _wire_tools(request: ModelRequest, names: dict[str, str]) -> list[dict[str, Any]]:
    """按线上目录顺序生成Chat Completions的函数工具定义；描述是“原工具名: 原描述”。

    Args:
        request: 本次模型请求。
        names: 线上别名到原工具名的映射。

    Returns:
        函数工具定义列表。
    """
    return [
        {
            "type": "function",
            "function": {
                "name": alias,
                "description": definition.name + ": " + definition.description,
                "parameters": provider_tool_schema(definition.input_schema),
            },
        }
        for alias, definition in zip(names, request.wire_tools, strict=True)
    ]


def _request_notes(
    request: ModelRequest, names: dict[str, str], *, include_catalog_note: bool
) -> list[str]:
    """收集逐请求说明，顺序为目录说明（`include_catalog_note`为真且有说明时）、预算说明。

    Args:
        request: 本次模型请求。
        names: 线上别名到原工具名的映射。
        include_catalog_note: 是否附加目录说明。

    Returns:
        说明文本，按顺序。
    """
    notes: list[str] = []
    if include_catalog_note:
        catalog_note = current_tool_catalog_instruction(request, callable_aliases(request, names))
        if catalog_note is not None:
            notes.append(catalog_note)
    budget_note = budget_instruction(request)
    if budget_note is not None:
        notes.append(budget_note)
    return notes


def _place_instructions(
    instructions: str | None,
    messages: list[dict[str, Any]],
    notes: list[str],
    prompt_cache: Literal["explicit_tail", "stable_tail"] | None,
) -> list[dict[str, Any]]:
    """按前缀缓存布局放置指令与逐请求说明，返回完整消息列表（`messages`可能被原地修改）。

    - `explicit_tail`：见`_explicit_tail_cache`。
    - `stable_tail`：指令作为开头的system消息，说明作为末尾带`_HARNESS_NOTE`前缀的user消息。
    - 其他：说明与指令都作为开头的system消息，指令在最前。

    Args:
        instructions: 请求指令；None表示没有。
        messages: 转换后的历史消息。
        notes: 逐请求说明。
        prompt_cache: 端点的前缀缓存布局；None表示默认布局。

    Returns:
        完整的消息列表。
    """
    if prompt_cache == "explicit_tail":
        return _explicit_tail_cache(instructions, messages, notes)
    if prompt_cache == "stable_tail":
        if instructions is not None:
            messages.insert(0, {"role": "system", "content": instructions})
        # 自动缓存端点会把所有system消息合并到开头；逐请求说明须以末尾user消息呈现，前缀才保持不变。
        messages.extend({"role": "user", "content": _HARNESS_NOTE + note} for note in notes)
        return messages
    for note in notes:
        messages.insert(0, {"role": "system", "content": note})
    if instructions is not None:
        messages.insert(0, {"role": "system", "content": instructions})
    return messages


def _tool_fields(
    request: ModelRequest,
    config: OpenAIChatConfig,
    tools: list[dict[str, Any]],
    *,
    native_thinking: bool,
) -> dict[str, Any]:
    """请求体里的工具字段：工具定义、是否允许并行调用，以及需要时的工具选择。

    Args:
        request: 本次模型请求。
        config: 端点配置。
        tools: 函数工具定义。
        native_thinking: 是否使用原生思考格式。

    Returns:
        要合并进请求体的字段。
    """
    fields: dict[str, Any] = {
        "tools": tools,
        "parallel_tool_calls": config.capabilities.parallel_tool_calls,
    }
    # 思考模式只支持auto、或端点强制选择不可靠：强制与required改由可执行集收窄与目录说明约束，
    # 违约调用沿拒绝路径。
    tool_choice = (
        None
        if native_thinking or config.omit_tool_choice
        else _wire_tool_choice(request, function_choice=config.prompt_cache != "stable_tail")
    )
    if tool_choice is not None:
        fields["tool_choice"] = tool_choice
    return fields


def _thinking_extra_body(
    config: OpenAIChatConfig, thinking: bool, output_tokens: int
) -> dict[str, Any] | None:
    """按端点的思考格式生成`extra_body`；没有配置思考开关时返回None（请求体不带`extra_body`）。

    Args:
        config: 端点配置。
        thinking: 本请求是否思考。
        output_tokens: 本请求的输出上限，Provider的Token数。

    Returns:
        `extra_body`字典；没有配置思考开关时为None。

    Raises:
        InvalidModelRequest: 开启思考且配置了思考上限，但输出上限小于 2。
    """
    if config.thinking_format == "thinking_type":
        return {"thinking": {"type": "enabled" if thinking else "disabled"}}
    if config.thinking_format == "chat_template_kwargs":
        # vLLM把chat_template_kwargs交给模型对话模板（如Qwen3系的enable_thinking）。
        return {"chat_template_kwargs": {"enable_thinking": thinking}}
    if config.enable_thinking is not None:
        # OpenAI SDK 将 extra_body 合并到最终请求顶层，供兼容端点接收扩展参数。
        return _thinking_switch(config, thinking, output_tokens)
    return None


# explicit_tail在稳定前缀末端打的缓存标记。
_CACHE_MARKER: dict[str, str] = {"type": "ephemeral"}


# stable_tail布局里，作为末尾user消息发出的逐请求说明带这个前缀，标明来自宿主而不是用户。
_HARNESS_NOTE = "[Harness note] "


def _wire_tool_choice(
    request: ModelRequest, *, function_choice: bool = True
) -> str | dict[str, Any] | None:
    """自动缓存端点的指定函数选择会改写提示渲染、使缓存失效，改为required并由可执行集收窄约束。

    Args:
        request: 本次模型请求。
        function_choice: 是否允许发送指定函数的选择；`stable_tail`布局的端点为假。

    Returns:
        - 有强制工具且`function_choice`为真：`{"type": "function", "function": {"name": 别名}}`；
        - 否则`tool_choice`为`required`（强制工具总是配合`required`）时：字符串`required`；
        - 否则为None，请求体不带`tool_choice`。
    """
    if request.forced_tool is not None and function_choice:
        forced = wire_aliases(request)[request.forced_tool]
        return {"type": "function", "function": {"name": forced}}
    return "required" if request.tool_choice == "required" else None


def _explicit_tail_cache(
    instructions: str | None, history: list[dict[str, Any]], notes: list[str]
) -> list[dict[str, Any]]:
    """指令与历史构成跨请求不变的前缀并在末端打缓存标记；易变说明放在标记之后。

    前缀内所有文本消息恒用同一块形态，标记移动后上一请求的消息仍逐字节一致（Provider
    前缀匹配不比较cache_control）；只改变形态与顺序，不改变文本；最多两个标记。

    步骤：
    1. 有指令时，开头放一条system消息，内容是带缓存标记的单个文本块；
    2. 历史里正文是非空字符串的消息改成单个文本块的形态（不带标记），其余消息（例如正文为空、
       只有工具调用的助手消息）原样保留；
    3. 从末尾向前找第一条块形态的消息（不含第 0 条），给它的文本块打上缓存标记；
    4. 逐请求说明作为普通字符串正文的system消息追加在最后。

    Args:
        instructions: 请求指令；None表示没有。
        history: `messages_for`给出的历史消息。
        notes: 逐请求说明（目录说明、预算说明），按顺序。

    Returns:
        完整的消息列表；不修改`history`。
    """
    messages: list[dict[str, Any]] = []
    if instructions is not None:
        messages.append({"role": "system", "content": _blocks(instructions, marked=True)})
    for message in history:
        content = message.get("content")
        messages.append(
            {**message, "content": _blocks(content)}
            if isinstance(content, str) and content
            else message
        )
    for index in range(len(messages) - 1, 0, -1):
        content = messages[index].get("content")
        if isinstance(content, list):
            messages[index] = {
                **messages[index],
                "content": _blocks(content[0]["text"], marked=True),
            }
            break
    messages.extend({"role": "system", "content": note} for note in notes)
    return messages


def _blocks(text: str, *, marked: bool = False) -> list[dict[str, Any]]:
    """把文本包成单个文本块的内容列表；`marked`为真时块上带缓存标记。

    Args:
        text: 文本。
        marked: 是否带缓存标记。

    Returns:
        只含一个文本块的列表。
    """
    block: dict[str, Any] = {"type": "text", "text": text}
    if marked:
        block["cache_control"] = dict(_CACHE_MARKER)
    return [block]
