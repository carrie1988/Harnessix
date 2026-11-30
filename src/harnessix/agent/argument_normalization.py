"""按已公布input_schema还原被模型字符串化的JSON容器参数；不放宽任何校验。

部分模型会把数组/对象参数序列化为JSON字符串（如``"files": "[...]"``），偶尔还遗漏末尾的
闭合括号。仅当Schema在该位置明确声明为array或object、且字符串可严格解析（必要时仅补齐末尾
缺失的闭合括号）为同类型容器时才还原；其余值原样保留，由工具原有的严格校验照旧拒绝。
还原后的规范参数才进入审批、审计与执行。还原先于提案阶段的结构修复（call_repair）：
修复只认真实的数组与对象，字符串化的``files``会让它看不到外层字段与默认mode。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import JsonValue

from harnessix.domain.models import ToolDescriptor
from harnessix.models._json import strict_json
from harnessix.models.contracts import ToolCallCompleted, ToolCallRejected

# 还原时允许深入的最大嵌套层数，同时也是解析一个位置的`$ref`链时最多跟随的跳数；超过时该位置
# 及更深处的值原样保留，`$ref`链超过时整个位置不还原。用于防止自引用的 Schema 或深层参数让
# 递归不终止。
_MAX_DEPTH = 16


def normalize_proposal(
    proposal: ToolCallCompleted | ToolCallRejected, definitions: Mapping[str, ToolDescriptor]
) -> ToolCallCompleted | ToolCallRejected:
    """按提案所调工具公布的`input_schema`还原被字符串化的容器参数。

    Args:
        proposal: 本步的一个调用提案；`ToolCallRejected`（目录已拒绝的提案）原样返回。
        definitions: 本步向模型广告的工具契约，键是工具名；提案的工具不在其中时原样返回。

    Returns:
        没有任何值需要还原时返回`proposal`本身；否则返回只替换了`arguments`的副本。
    """
    if not isinstance(proposal, ToolCallCompleted):
        return proposal
    definition = definitions.get(proposal.tool)
    if definition is None:
        return proposal
    normalized = normalize_stringified_containers(proposal.arguments, definition.input_schema)
    if normalized == proposal.arguments:
        return proposal
    return proposal.model_copy(update={"arguments": normalized})


def normalize_stringified_containers(
    arguments: dict[str, JsonValue], schema: Mapping[str, Any]
) -> dict[str, JsonValue]:
    """按工具的`input_schema`还原整个参数对象中被字符串化的数组与对象。

    Args:
        arguments: 调用提案的参数对象，不会被原地修改。
        schema: 工具公布的`input_schema`（JSON Schema），也是解析`#/$defs/...`引用的根。

    Returns:
        新的参数对象；没有需要还原的值时内容与`arguments`相等。
    """
    normalized = _normalize(arguments, schema, schema, 0)
    assert isinstance(normalized, dict)
    return normalized


def _normalize(
    value: JsonValue, schema: Mapping[str, Any], root: Mapping[str, Any], depth: int
) -> JsonValue:
    """递归还原一个值：Schema 在该位置声明为容器而值是字符串时先解析，再逐个处理容器成员。

    流程：
    1. 解析该位置 Schema 的`$ref`；解析失败或`depth`超过`_MAX_DEPTH`时原样返回值；
    2. Schema 声明`array`或`object`而值是字符串时，尝试严格解析为同类型容器（见`_decoded`）；
    3. 值是对象时，只对 Schema `properties`里声明为对象 Schema 的键递归，其他键原样保留；
       值是数组时，按 Schema 的`items`递归每个元素；缺少`properties`或`items`时原样返回。

    Args:
        value: 当前位置的参数值。
        schema: 当前位置的 Schema 节点，可能是`$ref`。
        root: 工具`input_schema`的根节点，用于解析`#/$defs/...`。
        depth: 当前嵌套层数，根参数对象为 0。

    Returns:
        还原后的值；无法或无需还原时返回原值。
    """
    node = _resolve(schema, root)
    if depth > _MAX_DEPTH or node is None:
        return value
    expected = _container_type(node)
    if isinstance(value, str) and expected is not None:
        value = _decoded(value, expected)
    if isinstance(value, dict):
        properties = node.get("properties")
        if not isinstance(properties, Mapping):
            return value
        return {
            key: _normalize(item, properties[key], root, depth + 1)
            if isinstance(properties.get(key), Mapping)
            else item
            for key, item in value.items()
        }
    if isinstance(value, list):
        items = node.get("items")
        if not isinstance(items, Mapping):
            return value
        return [_normalize(item, items, root, depth + 1) for item in value]
    return value


def _resolve(node: Mapping[str, Any], root: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """沿`$ref`链找到实际的 Schema 节点；只支持本地`#/$defs/<名字>`引用。

    Args:
        node: 起始 Schema 节点。
        root: 工具`input_schema`的根节点，`$defs`从这里读取。

    Returns:
        第一个不含`$ref`的节点；引用不是字符串、不是`#/$defs/`开头、目标不存在或不是对象，
        或跟随`_MAX_DEPTH`跳后仍是引用时返回 None，调用方据此不还原该位置。
    """
    for _ in range(_MAX_DEPTH):
        reference = node.get("$ref")
        if reference is None:
            return node
        if not isinstance(reference, str) or not reference.startswith("#/$defs/"):
            return None
        definitions = root.get("$defs")
        target = (
            definitions.get(reference.removeprefix("#/$defs/"))
            if isinstance(definitions, Mapping)
            else None
        )
        if not isinstance(target, Mapping):
            return None
        node = target
    return None


def _container_type(node: Mapping[str, Any]) -> type | None:
    """返回 Schema 节点声明的容器类型。

    Args:
        node: 已解析`$ref`的 Schema 节点。

    Returns:
        `type`为`"array"`时返回`list`，为`"object"`时返回`dict`；其他取值（包括多类型数组
        与缺失）返回 None，表示该位置不做字符串还原。
    """
    declared = node.get("type")
    if declared == "array":
        return list
    if declared == "object":
        return dict
    return None


def _decoded(text: str, expected: type) -> JsonValue:
    """把字符串严格解析为期望的容器类型；解析不成时返回原字符串。

    先按去掉首尾空白后的原文解析；失败时再试补齐末尾缺失闭合括号后的文本
    （见`_with_missing_closers`）。两次都按`strict_json`的严格规则：重复键、NaN 与字符串内的
    原始控制字符一律视为失败。

    Args:
        text: 模型给出的字符串参数值。
        expected: 期望的容器类型，`list`或`dict`。

    Returns:
        第一次解析成功且类型等于`expected`的容器；都不成功时返回原`text`（不去空白），交给
        工具的严格校验拒绝。
    """
    candidate = text.strip()
    for attempt in (candidate, _with_missing_closers(candidate)):
        if attempt is None:
            continue
        try:
            parsed = strict_json(attempt)
        except ValueError:
            continue
        if isinstance(parsed, expected):
            return parsed
    return text


def _with_missing_closers(text: str) -> str | None:
    """只补齐末尾缺失的外层闭合括号：文本须以已闭合的内层容器结尾（`]`或`}`）。

    不改写任何已有字符；值中途截断、未闭合字符串、多余闭合或其他语法错误一律放弃，
    交由严格校验拒绝。扫描时跳过字符串字面量（含反斜杠转义）里的括号，用栈记录尚未闭合的
    `[`与`{`各自需要的闭合符。

    Args:
        text: 已去掉首尾空白的字符串参数值。

    Returns:
        原文后接按嵌套顺序补齐的闭合符；文本不以`]`或`}`结尾、闭合符与开括号不配对、
        字符串未闭合，或没有缺失的闭合符时返回 None。
    """
    if not text.endswith(("]", "}")):
        return None
    stack: list[str] = []
    in_string = escaped = False
    for character in text:
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
        elif character == '"':
            in_string = True
        elif character in "[{":
            stack.append("]" if character == "[" else "}")
        elif character in "]}":
            if not stack or stack.pop() != character:
                return None
    if in_string or not stack:
        return None
    return text + "".join(reversed(stack))
