"""Provider 临时输入 Schema：去除展示标题，不改变验证合同或字面数据。"""

from __future__ import annotations

from copy import deepcopy

from pydantic import JsonValue

# 值是“名字到子Schema”映射的关键字：映射里的每个值都是子Schema。
_SCHEMA_MAPS = frozenset(
    {"$defs", "definitions", "properties", "patternProperties", "dependentSchemas", "dependencies"}
)
# 值是子Schema列表的关键字。
_SCHEMA_LISTS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
# 值是单个子Schema的关键字（Draft 7的`items`也可以是子Schema列表）。
_SCHEMA_CHILDREN = frozenset(
    {
        "additionalProperties",
        "unevaluatedProperties",
        "propertyNames",
        "items",
        "additionalItems",
        "unevaluatedItems",
        "contains",
        "not",
        "if",
        "then",
        "else",
        "contentSchema",
    }
)
# 认识的`$schema`方言；声明了其他方言的节点不改写，因为不知道其中`title`的含义。
_KNOWN_DIALECTS = frozenset(
    {
        "http://json-schema.org/draft-07/schema#",
        "https://json-schema.org/draft-07/schema#",
        "https://json-schema.org/draft/2019-09/schema",
        "https://json-schema.org/draft/2020-12/schema",
    }
)


def provider_tool_schema(schema: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """仅访问标准 Schema 位置；名为 title 的属性及 const/default 等数据必须保留。

    从根节点开始按标准关键字遍历子Schema，删掉每个Schema节点上字符串类型的`title`；声明了自定义
    词汇或不认识的方言的节点整棵跳过（不删标题，也不进入子节点）。

    Args:
        schema: 工具的输入JSON Schema；不会被修改。

    Returns:
        去掉展示标题后的独立副本。
    """
    projected = deepcopy(schema)
    pending: list[dict[str, JsonValue]] = [projected]
    while pending:
        node = pending.pop()
        # 不猜测自定义方言/词汇，也不把类型无效的标题洗成合法 Schema。
        if _uses_unknown_dialect(node):
            continue
        if isinstance(node.get("title"), str):
            node.pop("title")
        for key, value in node.items():
            pending.extend(child for child in _child_schemas(key, value) if isinstance(child, dict))
    return projected


def _uses_unknown_dialect(node: dict[str, JsonValue]) -> bool:
    """节点是否声明了`$vocabulary`，或声明了不在`_KNOWN_DIALECTS`里（或不是字符串）的`$schema`。

    Args:
        node: 一个Schema节点。

    Returns:
        为真时调用方不改写这个节点及其子节点。
    """
    dialect = node.get("$schema")
    return "$vocabulary" in node or (
        "$schema" in node and (not isinstance(dialect, str) or dialect not in _KNOWN_DIALECTS)
    )


def _child_schemas(key: str, value: JsonValue) -> list[JsonValue]:
    """返回关键字`key`的值里可能是子Schema的元素；不是Schema位置的关键字返回空列表。

    Args:
        key: Schema节点上的关键字。
        value: 该关键字的值。

    Returns:
        候选子Schema；调用方只保留其中的字典。
    """
    if key in _SCHEMA_MAPS and isinstance(value, dict):
        return list(value.values())
    if key in _SCHEMA_LISTS and isinstance(value, list):
        return value
    if key in _SCHEMA_CHILDREN:
        # Draft 7 的 tuple items 是 Schema 数组；字符串依赖列表不是。
        return value if key == "items" and isinstance(value, list) else [value]
    return []
