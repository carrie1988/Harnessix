"""修复部分模型写错的工具参数。只在用户为该模型服务开启时使用。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

# JSON 字符串中没有对应转义含义的反斜杠，例如正则表达式里的 `\\d`。
_STRAY_BACKSLASH = re.compile(r'\\(?:(["\\/bfnrtu])|)')


def repaired_object(text: str) -> dict[str, Any] | None:
    """读取格式有误的参数：允许字符串中出现换行等控制字符，并补上漏写的反斜杠。

    Args:
        text: 模型给出的参数。

    Returns:
        参数；仍然无法读取，或不是 JSON 对象时为 None。
    """
    escaped = _STRAY_BACKSLASH.sub(lambda found: found[0] if found[1] else r"\\", text)
    for candidate in (text, escaped):
        try:
            value = json.loads(candidate, strict=False)
        except ValueError:
            continue
        return value if isinstance(value, dict) else None
    return None


def unquoted_containers(arguments: Mapping[str, Any], schema: Mapping[str, Any]) -> dict[str, Any]:
    """把写成字符串的数组与对象还原。有的模型会把嵌套参数再编码一次。

    Args:
        arguments: 模型给出的参数。
        schema: 工具参数的 JSON Schema。

    Returns:
        参数；声明为字符串的内容保持不变。
    """
    properties = schema.get("properties", {})
    return {
        name: _unquoted(value, properties.get(name, {}), schema.get("$defs", {}))
        for name, value in arguments.items()
    }


def _unquoted(value: Any, node: Mapping[str, Any], definitions: Mapping[str, Any]) -> Any:
    """还原一个值，并继续检查其中的内容。

    Args:
        value: 参数值。
        node: 这个值的 Schema。
        definitions: Schema 中的公共定义。

    Returns:
        还原后的值。
    """
    if reference := node.get("$ref"):
        node = definitions.get(str(reference).rpartition("/")[2], {})
    expected = {"array": list, "object": dict}.get(str(node.get("type")))
    if isinstance(value, str) and expected:
        try:
            decoded = json.loads(value)
        except ValueError:
            return value
        value = decoded if isinstance(decoded, expected) else value
    if isinstance(value, list):
        return [_unquoted(item, node.get("items", {}), definitions) for item in value]
    if isinstance(value, dict):
        properties = node.get("properties", {})
        return {
            name: _unquoted(item, properties.get(name, {}), definitions)
            for name, item in value.items()
        }
    return value
