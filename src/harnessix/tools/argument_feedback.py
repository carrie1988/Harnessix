"""从注册输入合同生成有界字段反馈，不回显调用值或校验异常正文。

反馈写给模型，使用英文；界面按错误码另行展示用户文案（product_ui.tool_summary）。
"""

from __future__ import annotations

import math
import operator
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, TypeGuard, cast

from pydantic import JsonValue

from harnessix.tools.contracts import READ_ARGUMENT_CONSTRAINT_HINTS

# 可以回显给模型的字段名：ASCII 标识符，至多 64 个字符。其余写法的字段名来自调用参数的键，
# 内容不受合同约束，反馈不回显。
_FIELD_NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}", re.ASCII)
# 引用、组合与条件关键字：Schema 含有其中任一关键字时，字段含义取决于 Schema 的其他部分，
# 反馈不猜测，按不可投影处理。
_COMPOSED_KEYS = frozenset(
    {"$ref", "allOf", "anyOf", "oneOf", "not", "if", "then", "else", "dependentRequired"}
)
# 以下四个常量是发给模型的固定英文措辞；修改其中任一个都会改变模型看到的反馈。
# 每条反馈末尾的修改说明。
_INSTRUCTION = "Fix the listed fields to match the published input_schema and resend the call."
# Schema 声明 `additionalProperties: false` 时接在修改说明之后的一句。
_NO_EXTRA_FIELDS = " Fields outside the schema are rejected."
# 多余字段（`extra_forbidden`）一行的固定文本。
_EXTRA_FIELD_MESSAGE = "not a field of this contract, remove it"
# 位置可公开、但错误文本不在白名单内时代替原文的固定文本。
_UNSPECIFIED_MESSAGE = "value does not satisfy the contract"
# 每个问题段落最多列出的条目数：类型不符、越界与校验问题三个段落各自计数；约束码只读取前 8 个。
_MAX_LISTED_ITEMS_COUNT = 8
# 一条白名单校验文本最多保留的字符数；超出部分截掉。
_MAX_DETAIL_CHARS = 320
# 错误位置里数组下标的上限（不含）：下标不小于 10000 时不沿 Schema 解析，整条位置不公开。
_MAX_ARRAY_INDEX = 10_000
# 数值界关键字及其在反馈里的比较符号；反馈按本元组的顺序列出界值。
_NUMERIC_BOUNDS = (
    ("minimum", ">="),
    ("exclusiveMinimum", ">"),
    ("maximum", "<="),
    ("exclusiveMaximum", "<"),
)
# 每个界关键字的越界判定：`minimum` 要求值 >= 界值，所以值 < 界值即越界；
# `exclusiveMinimum`、`maximum`、`exclusiveMaximum` 依此类推。
_BOUND_VIOLATION_TESTS: dict[str, Callable[[int | float, int | float], bool]] = {
    "minimum": operator.lt,
    "exclusiveMinimum": operator.le,
    "maximum": operator.gt,
    "exclusiveMaximum": operator.ge,
}
# 可写进反馈的界值绝对值上限：任一界值的绝对值超过 10**18 时，该字段的整组界值都不写进反馈。
_MAX_REPORTED_BOUND_MAGNITUDE = 10**18
# 反馈消息的长度上限（字符数）：含具体问题的消息超过 2000 个字符时改用只含字段清单的消息；
# 只含字段清单的消息也超过 2000 个字符时，只给标签与通用说明。
_MAX_MESSAGE_CHARS = 2000

# JSON Schema 的七种基本类型名；反馈里的类型名只取这七个。
_JsonType = Literal["string", "array", "object", "boolean", "integer", "number", "null"]
# 反馈列出类型时的固定顺序，与 Schema 里的书写顺序无关，保证同一合同的反馈逐字稳定。
_JSON_TYPE_ORDER: tuple[_JsonType, ...] = (
    "string",
    "array",
    "object",
    "boolean",
    "integer",
    "number",
    "null",
)
# 七种类型名的集合，用于判断 Schema 里的 `type` 写法是否可识别。
_JSON_TYPES = frozenset(_JSON_TYPE_ORDER)


def _read_field_facts(
    schema: Mapping[str, JsonValue],
) -> tuple[list[str], list[str], dict[str, JsonValue]] | None:
    """读取顶层 Schema 的字段清单；只投影直接object合同，条件、引用或不完整元数据不猜测字段。

    Args:
        schema: 工具输入模型的 JSON Schema（`model_json_schema()` 的结果）。

    Returns:
        `(按名排序的全部字段名, 按名排序的必填字段名, properties 原表)`；Schema 不是 `type` 为
        `object` 的直接合同、含 `_COMPOSED_KEYS` 中的关键字、`properties` 或 `required` 写法
        不对，或字段清单不可投影（见 `_is_projectable_field_list`）时为 None。
    """
    if schema.get("type") != "object" or any(key in schema for key in _COMPOSED_KEYS):
        return None
    properties, required = schema.get("properties"), schema.get("required", [])
    if type(properties) is not dict or type(required) is not list:
        return None
    if not _is_projectable_field_list(properties, required):
        return None
    return (
        sorted(properties),
        sorted(cast(list[str], required)),
        properties,
    )


def _is_projectable_field_list(properties: dict[str, JsonValue], required: list[JsonValue]) -> bool:
    """判断字段清单能否写进反馈。

    只有同时满足以下条件才返回True：`properties`与`required`各不超过 64 项；`properties`的
    字段名都是字符串且符合`_FIELD_NAME_PATTERN`；`required`的每项都是`properties`里的字段名，
    且没有重复。

    Args:
        properties: Schema 的 `properties` 表。
        required: Schema 的 `required` 列表。

    Returns:
        全部条件满足时为 True，否则为 False。
    """
    if len(properties) > 64 or len(required) > 64:
        return False
    if any(
        type(name) is not str or _FIELD_NAME_PATTERN.fullmatch(name) is None for name in properties
    ):
        return False
    # 上一步已确认`required`的每项都是字符串，字符串可哈希，所以这里放进集合去重计数不会抛错。
    if any(type(name) is not str or name not in properties for name in required):
        return False
    return len(set(cast(list[str], required))) == len(required)


def _normalize_types(value: JsonValue) -> tuple[_JsonType, ...] | None:
    """把Schema的type（单个或无重复的列表）规范为固定顺序的类型元组；不认识的写法返回None。

    Args:
        value: Schema 里 `type` 关键字的值。

    Returns:
        按 `_JSON_TYPE_ORDER` 排列的类型元组；`value` 不是已知类型名、不是非空且无重复的已知
        类型名列表，或列表超过 7 项时为 None。
    """
    if type(value) is str:
        return (value,) if value in _JSON_TYPES else None
    if type(value) is not list or not value or len(value) > len(_JSON_TYPE_ORDER):
        return None
    if any(type(item) is not str or item not in _JSON_TYPES for item in value):
        return None
    if len(set(cast(list[str], value))) != len(value):
        return None
    return tuple(json_type for json_type in _JSON_TYPE_ORDER if json_type in value)


def _read_expected_json_types(value: JsonValue) -> tuple[_JsonType, ...] | None:
    """读取一个字段 Schema 允许的 JSON 类型；只读取直接type或由纯type分支组成的一层oneOf/anyOf。

    Args:
        value: 一个字段的 Schema。

    Returns:
        允许的类型元组，按 `_JSON_TYPE_ORDER` 排列；Schema 不是对象、`type` 与组合关键字同时
        出现、组合关键字不止一种或含其他组合关键字、分支不可识别时为 None，调用方跳过该字段。
    """
    if type(value) is not dict:
        return None
    schema = value
    if "type" in schema:
        if any(key in schema for key in _COMPOSED_KEYS):
            return None
        return _normalize_types(schema["type"])
    compositions = [key for key in ("oneOf", "anyOf") if key in schema]
    other_composed_keys = _COMPOSED_KEYS - {"oneOf", "anyOf"}
    if len(compositions) != 1 or any(key in schema for key in other_composed_keys):
        return None
    return _merge_option_types(schema[compositions[0]])


def _merge_option_types(options: JsonValue) -> tuple[_JsonType, ...] | None:
    """合并`oneOf`或`anyOf`各分支声明的类型。

    分支列表须非空且不超过 7 项（JSON 类型的总数）；每个分支都须是对象，含有`type`、不含
    `_COMPOSED_KEYS`里的关键字，并且`type`能被`_normalize_types`识别。满足时返回各分支类型的
    并集，按`_JSON_TYPE_ORDER`排序；任一条件不满足时返回None。

    Args:
        options: `oneOf` 或 `anyOf` 的值。

    Returns:
        各分支类型的并集，或 None。
    """
    if type(options) is not list or not options or len(options) > len(_JSON_TYPE_ORDER):
        return None
    merged: set[_JsonType] = set()
    for option in options:
        if type(option) is not dict or any(key in option for key in _COMPOSED_KEYS):
            return None
        if "type" not in option:
            return None
        option_types = _normalize_types(option["type"])
        if option_types is None:
            return None
        merged.update(option_types)
    return tuple(json_type for json_type in _JSON_TYPE_ORDER if json_type in merged)


def _detect_json_type(value: JsonValue) -> _JsonType | None:
    """参数值的JSON类型名；按精确类型判断（布尔不算整数），不是JSON值时返回None。

    Args:
        value: 模型给出的一个参数值。

    Returns:
        `null`、`boolean`、`integer`、`number`、`string`、`array` 或 `object`；类型不是
        `None`、`bool`、`int`、`float`、`str`、`list`、`dict` 之一（含它们的子类）时为 None。
    """
    if value is None:
        return "null"
    value_type = type(value)
    if value_type is bool:
        return "boolean"
    if value_type is int:
        return "integer"
    if value_type is float:
        return "number"
    if value_type is str:
        return "string"
    if value_type is list:
        return "array"
    if value_type is dict:
        return "object"
    return None


def _list_type_mismatches(
    properties: Mapping[str, JsonValue], arguments: Mapping[str, JsonValue]
) -> list[str]:
    """按字段名顺序列出类型不符的已给字段（整数可当number），至多`_MAX_LISTED_ITEMS_COUNT`条。

    说明只含字段名与类型名，不含参数值；Schema写法无法可靠判断的字段跳过。

    Args:
        properties: 顶层 Schema 的 `properties` 表。
        arguments: 模型给出的参数；只检查其中出现的字段。

    Returns:
        说明行列表，每行形如 `<字段> must be <类型> or <类型>, got <类型>`；期望容器却收到
        字符串时追加“发送 JSON 值本身”的提示。没有类型不符时为空列表。
    """
    mismatches: list[str] = []
    for name in sorted(properties):
        if name not in arguments:
            continue
        expected = _read_expected_json_types(properties[name])
        actual = _detect_json_type(arguments[name])
        if expected is None or actual is None:
            continue
        compatible = actual in expected or (actual == "integer" and "number" in expected)
        if compatible:
            continue
        mismatch = f"{name} must be {' or '.join(expected)}, got {actual}"
        if actual == "string" and {"array", "object"} & set(expected):
            # 字符串化容器无法严格还原时走到这里：多半是字符串里的JSON本身不合法。
            mismatch += " (send the JSON value itself, not a string that contains JSON)"
        mismatches.append(mismatch)
        if len(mismatches) == _MAX_LISTED_ITEMS_COUNT:
            break
    return mismatches


def _read_numeric_bounds(
    schema: Mapping[str, JsonValue],
) -> list[tuple[str, str, int | float]] | None:
    """字段Schema声明的数值上下限，形如(关键字, 比较符号, 界值)。

    界值不是有限数、绝对值过大，或下限大于上限时返回None：这样的声明不适合写进反馈。

    Args:
        schema: 一个直接数值字段的 Schema。

    Returns:
        按 `_NUMERIC_BOUNDS` 顺序排列的界值列表（没有声明界值时为空列表）；任一界值不是有限的
        `int`/`float`、绝对值超过 10 的 18 次方，或最大下限大于最小上限时为 None。
    """
    bounds: list[tuple[str, str, int | float]] = []
    for key, symbol in _NUMERIC_BOUNDS:
        if key not in schema:
            continue
        bound = schema[key]
        if not _is_reportable_number(bound) or abs(bound) > _MAX_REPORTED_BOUND_MAGNITUDE:
            return None
        bounds.append((key, symbol, bound))
    lower = [bound for key, _, bound in bounds if key in {"minimum", "exclusiveMinimum"}]
    upper = [bound for key, _, bound in bounds if key in {"maximum", "exclusiveMaximum"}]
    if lower and upper and max(lower) > min(upper):
        return None
    return bounds


def _is_reportable_number(value: object) -> TypeGuard[int | float]:
    """判断值的类型恰好是`int`或`float`（`bool`等子类不算），并且不是`NaN`或正负无穷。

    Args:
        value: 待判断的值（界值或参数值）。

    Returns:
        满足条件时为 True，否则为 False。
    """
    if not isinstance(value, (int, float)) or type(value) not in {int, float}:
        return False
    return not (type(value) is float and not math.isfinite(value))


def _list_range_mismatches(
    properties: Mapping[str, JsonValue], arguments: Mapping[str, JsonValue]
) -> list[str]:
    """列出越过声明范围的数值字段；只投影直接数值合同的声明范围，不泄露实际值，不猜测复合规则。

    跳过的情况：字段 Schema 不是直接数值合同、参数值不是有限数、`integer` 字段收到浮点数（由
    类型不符段落报告）、没有可报告的界值。按字段名顺序至多列出 `_MAX_LISTED_ITEMS_COUNT` 条。

    Args:
        properties: 顶层 Schema 的 `properties` 表。
        arguments: 模型给出的参数。

    Returns:
        说明行列表，每行形如 `<字段> must be >= 1 and <= 200`，写出该字段声明的全部界值，不写
        实际值；没有越界时为空列表。
    """
    mismatches: list[str] = []
    for name in sorted(properties):
        schema = _match_direct_numeric_schema(properties[name])
        value = arguments.get(name)
        if schema is None or not _is_reportable_number(value):
            continue
        if schema.get("type") == "integer" and type(value) is not int:
            continue
        bounds = _read_numeric_bounds(schema)
        if not bounds:
            continue
        outside = any(_BOUND_VIOLATION_TESTS[key](value, bound) for key, _, bound in bounds)
        if outside:
            declared = " and ".join(f"{symbol} {bound}" for _, symbol, bound in bounds)
            mismatches.append(f"{name} must be {declared}")
            if len(mismatches) == _MAX_LISTED_ITEMS_COUNT:
                break
    return mismatches


def _match_direct_numeric_schema(schema: JsonValue) -> Mapping[str, JsonValue] | None:
    """字段Schema是直接的数值合同时原样返回该Schema，否则返回None。

    直接的数值合同指：Schema是对象，`type`是单个字符串`integer`或`number`，并且不含
    `_COMPOSED_KEYS`里的任何关键字。

    Args:
        schema: 一个字段的 Schema。

    Returns:
        符合条件时返回同一个 Schema 对象，否则为 None。
    """
    if type(schema) is not dict:
        return None
    declared_type = schema.get("type")
    if type(declared_type) is not str or declared_type not in {"integer", "number"}:
        return None
    if any(key in schema for key in _COMPOSED_KEYS):
        return None
    return schema


# 内置结构错误的文本只含合同约束、不含输入值；harnessix_前缀为本项目固定措辞的自定义错误。
_STRUCTURAL_ERROR_TYPES = frozenset(
    {
        "missing",
        "literal_error",
        "enum",
        "string_type",
        "int_type",
        "int_parsing",
        "bool_type",
        "float_type",
        "list_type",
        "tuple_type",
        "dict_type",
        "model_type",
        "too_short",
        "too_long",
        "string_too_short",
        "string_too_long",
        "greater_than",
        "greater_than_equal",
        "less_than",
        "less_than_equal",
    }
)


def _resolve_local_reference(
    schema: JsonValue, root: Mapping[str, JsonValue]
) -> Mapping[str, JsonValue] | None:
    """沿引用链取到实际的 Schema 节点；只解析本地#/$defs引用，其他引用或组合不猜测。

    至多跟随 8 次引用：引用链更长或成环时返回 None，避免无限循环。

    Args:
        schema: 待解析的节点，可以是 `{"$ref": "#/$defs/<名称>"}`，也可以是普通节点。
        root: 顶层 Schema，提供 `$defs`。

    Returns:
        第一个不含 `$ref` 的对象节点；节点不是对象、引用不是 `#/$defs/` 开头的字符串、
        `$defs` 缺失或名称不存在、8 次之后仍是引用时为 None。
    """
    for _ in range(8):
        if type(schema) is not dict:
            return None
        reference = schema.get("$ref")
        if reference is None:
            return schema
        if type(reference) is not str or not reference.startswith("#/$defs/"):
            return None
        definitions = root.get("$defs")
        if type(definitions) is not dict:
            return None
        schema = definitions.get(reference[len("#/$defs/") :])
    return None


def _unwrap_nullable(
    node: Mapping[str, JsonValue], root: Mapping[str, JsonValue]
) -> Mapping[str, JsonValue] | None:
    """可空字段（X或null）的anyOf/oneOf只有一个非null分支时进入该分支；其他组合不猜测。

    pydantic 把 `X | None` 写成恰好两个分支的 `anyOf`；只剥这一层包装，定位才能穿过可空字段
    进入其中的对象或数组。

    Args:
        node: 当前 Schema 节点。
        root: 顶层 Schema，用于解析分支里的本地引用。

    Returns:
        非 null 的那个分支；节点自身有 `type`、`properties` 或 `items`，组合关键字不是恰好一种，
        分支数不是 2，或分支不符合“一个 null、一个非 null”时为 None，调用方继续使用原节点。
    """
    if any(key in node for key in ("type", "properties", "items")):
        return None
    compositions = [key for key in ("anyOf", "oneOf") if key in node]
    if len(compositions) != 1:
        return None
    options = node.get(compositions[0])
    if type(options) is not list or len(options) != 2:
        return None
    return _select_sole_non_null_branch(
        [_resolve_local_reference(option, root) for option in options]
    )


def _select_sole_non_null_branch(
    branches: list[Mapping[str, JsonValue] | None],
) -> Mapping[str, JsonValue] | None:
    """从可空包装的两个分支中选出非null的那个分支。

    只有当两个分支都能解析、其中一个是`{"type": "null"}`、另一个不是`{"type": "null"}`时，
    才返回另一个分支；其余情况（含两个分支都是`{"type": "null"}`）返回None。

    Args:
        branches: 已解析引用的两个分支；无法解析的分支为 None。

    Returns:
        非 null 的分支，或 None。
    """
    if any(branch is None for branch in branches) or {"type": "null"} not in branches:
        return None
    concrete = [branch for branch in branches if branch != {"type": "null"}]
    return concrete[0] if len(concrete) == 1 else None


def _locate_schema_node(
    loc: Sequence[Any], root: Mapping[str, JsonValue]
) -> tuple[str, Mapping[str, JsonValue]] | None:
    """位置须沿已公布input_schema逐级解析（对象属性、数组元素、可空包装），确保只来自公开合同。

    对位置的每个分量，先剥掉可空包装，再按该分量进入子Schema（见`_enter_schema_child`）；
    任一步无法进入子Schema时返回None。因此返回的路径只由公开合同里存在的字段名与下标组成。

    Args:
        loc: pydantic 校验错误的位置元组，由字段名（字符串）与数组下标（整数）组成。
        root: 顶层 Schema。

    Returns:
        `(点分路径, 位置处的Schema节点)`；位置为空时路径是空字符串，节点是顶层Schema。
        位置不能沿公开合同解析时为 None。
    """
    node: Mapping[str, JsonValue] | None = root
    parts: list[str] = []
    for part in loc:
        if node is None:
            return None
        node = _unwrap_nullable(node, root) or node
        step = _enter_schema_child(node, part, root)
        if step is None:
            return None
        label, node = step
        parts.append(label)
    if node is None:
        return None
    # 每段字段名写成`.name`。路径以字段名开头时去掉开头的点；字段名符合标识符规则，
    # 不会以点开头，所以去掉的只能是第一段前面加上的点。
    path = "".join(parts).removeprefix(".")
    return path, _unwrap_nullable(node, root) or node


def _enter_schema_child(
    node: Mapping[str, JsonValue], part: Any, root: Mapping[str, JsonValue]
) -> tuple[str, Mapping[str, JsonValue] | None] | None:
    """沿一个位置分量进入子Schema：数组下标进入`items`，标识符字段名进入`properties`。

    Args:
        node: 当前 Schema 节点（已剥掉可空包装）。
        part: 位置的一个分量：整数下标或字段名。
        root: 顶层 Schema，用于解析子节点的本地引用。

    Returns:
        `(这一段的写法, 子节点)`，写法是`[下标]`或`.字段名`；子节点的引用无法解析时，子节点为None。
        分量既不是 0 到 9999 之间的整数下标，也不是符合标识符规则的字段名，或者当前节点没有
        对应的`items`或`properties`条目时，返回None。
    """
    if type(part) is int and 0 <= part < _MAX_ARRAY_INDEX:
        if node.get("type") != "array":
            return None
        return f"[{part}]", _resolve_local_reference(node.get("items"), root)
    if type(part) is str and _FIELD_NAME_PATTERN.fullmatch(part):
        properties = node.get("properties")
        if type(properties) is not dict or part not in properties:
            return None
        return f".{part}", _resolve_local_reference(properties[part], root)
    return None


def _format_schema_location(loc: Sequence[Any], root: Mapping[str, JsonValue]) -> str | None:
    """校验错误位置在公开合同中的点分写法；位置不在合同内或指向顶层时返回None。

    Args:
        loc: pydantic 校验错误的位置元组。
        root: 顶层 Schema。

    Returns:
        形如 `files[0].edits[1].old_text` 的写法，或 None。
    """
    found = _locate_schema_node(loc, root)
    if found is None or not found[0]:
        return None
    return found[0]


def _describe_extra_field(
    loc: Sequence[Any], root: Mapping[str, JsonValue]
) -> tuple[str, str] | None:
    """多余字段的父对象须在公开合同内；只回显符合标识符规则的字段名，不回显值。

    返回位置及该对象的允许字段提示；提示为空表示字段元数据不适合投影。

    多余字段名本来就是模型自己发出的参数键，已随 Call Item 持久化，所以可以回显；值始终不回显。

    Args:
        loc: `extra_forbidden` 错误的位置元组，最后一项是多余的字段名。
        root: 顶层 Schema。

    Returns:
        `(多余字段的点分位置, 允许字段提示)`；提示形如 `allowed here: a, b`，父对象没有字段、
        字段超过 64 个或字段名不合规则时为空字符串。字段名不合规则、父对象不在公开合同内、
        父对象没有 `properties` 或该名字其实是合同字段时为 None。
    """
    if not loc or type(loc[-1]) is not str or _FIELD_NAME_PATTERN.fullmatch(loc[-1]) is None:
        return None
    parent = _locate_schema_node(loc[:-1], root)
    if parent is None:
        return None
    path, node = parent
    properties = node.get("properties")
    if type(properties) is not dict or loc[-1] in properties:
        return None
    where = f"{path}.{loc[-1]}" if path else loc[-1]
    allowed = sorted(properties)
    if (
        not allowed
        or len(allowed) > 64
        or any(_FIELD_NAME_PATTERN.fullmatch(name) is None for name in allowed)
    ):
        return where, ""
    return where, f"allowed here: {', '.join(allowed)}"


def _select_public_error_text(kind: Any, message: Any) -> str | None:
    """只有内置结构错误与本项目固定措辞的harnessix_错误可原样公开；其余返回None。

    Args:
        kind: 校验错误的 `type` 字段。
        message: 校验错误的 `msg` 字段。

    Returns:
        `kind` 在 `_STRUCTURAL_ERROR_TYPES` 中或以 `harnessix_` 开头时，返回 `message` 的前
        `_MAX_DETAIL_CHARS`（320）个字符；两者任一不是字符串或不在白名单内时为 None。
    """
    if type(kind) is not str or type(message) is not str:
        return None
    if kind in _STRUCTURAL_ERROR_TYPES or kind.startswith("harnessix_"):
        return message[:_MAX_DETAIL_CHARS]
    return None


# 一条可公开的校验错误：(原始位置元组, 公开的点分位置, 公开文本, 允许字段提示)。
# 允许字段提示只有多余字段错误才有，其余错误为空字符串。
_LocatedError = tuple[tuple[Any, ...], str, str, str]


def _describe_validation_errors(
    errors: Sequence[Mapping[str, Any]], schema: Mapping[str, JsonValue]
) -> list[str]:
    """按白名单投影校验错误位置与固定文本。

    处理分两步：第一步把每条错误投影成可公开的位置与文本（见`_locate_validation_error`），
    不可公开的错误丢弃；第二步按错误的原有顺序写成说明行，相同的行只写一次，至多写
    `_MAX_LISTED_ITEMS_COUNT`行；同一条允许字段提示只附在第一次出现它的行末尾。

    父级汇总错误（如全部元素无效后“0个有效元素”的too_short）只是子位置错误的结果：只要存在
    更深位置的错误就不报告父级，即使子位置因不在公开合同内而不能报告，以免给出误导原因。

    Args:
        errors: pydantic 校验错误明细（不含输入值与链接），保持原有顺序。
        schema: 顶层 Schema。

    Returns:
        说明行列表，每行形如 `<位置>: <文本>`（调用级错误没有位置前缀），至多 8 行；没有可公开
        的错误时为空列表。
    """
    # `locations` 保留全部错误的原始位置（含不能公开的），父级抑制要看全部位置。
    locations = [tuple(error.get("loc", ())) for error in errors]
    located: list[_LocatedError] = []
    for loc, error in zip(locations, errors, strict=True):
        public_error = _locate_validation_error(loc, error, schema)
        if public_error is not None:
            located.append(public_error)
    details: list[str] = []
    hints: set[str] = set()
    for loc, where, message, hint in located:
        if _has_deeper_error(loc, locations):
            continue
        line = f"{where}: {message}" if where else message
        if hint and hint not in hints:
            hints.add(hint)
            line = f"{line} ({hint})"
        if line not in details:
            details.append(line)
        if len(details) == _MAX_LISTED_ITEMS_COUNT:
            break
    return details


def _locate_validation_error(
    loc: tuple[Any, ...], error: Mapping[str, Any], schema: Mapping[str, JsonValue]
) -> _LocatedError | None:
    """把一条校验错误投影成可公开的位置与文本；不能公开时返回None。

    按错误种类分三种情况：多余字段错误（`extra_forbidden`）的父对象在公开合同内时，报固定文本并附
    允许字段提示；没有位置的调用级错误，只有文本在白名单内时才报告；其余错误只要位置在公开
    合同内就报告，文本不在白名单内时用`_UNSPECIFIED_MESSAGE`代替。

    Args:
        loc: 错误的位置元组。
        error: 一条 pydantic 校验错误明细。
        schema: 顶层 Schema。

    Returns:
        `(原始位置, 公开位置, 公开文本, 允许字段提示)`；不能公开时为 None。
    """
    kind = error.get("type")
    if kind == "extra_forbidden":
        extra = _describe_extra_field(loc, schema)
        return None if extra is None else (loc, extra[0], _EXTRA_FIELD_MESSAGE, extra[1])
    text = _select_public_error_text(kind, error.get("msg"))
    if not loc:
        # 整个调用级的规则（如重复路径）没有字段位置，白名单正文自带所涉下标。
        return None if text is None else (loc, "", text, "")
    where = _format_schema_location(loc, schema)
    return None if where is None else (loc, where, text or _UNSPECIFIED_MESSAGE, "")


def _has_deeper_error(loc: tuple[Any, ...], locations: list[tuple[Any, ...]]) -> bool:
    """判断`locations`里是否有以`loc`为前缀、且比`loc`更长的位置。

    Args:
        loc: 待判断的位置。
        locations: 全部校验错误的原始位置。

    Returns:
        存在更深位置时为 True，否则为 False。空位置（调用级错误）在有任何带位置的错误时也为 True。
    """
    return any(len(other) > len(loc) and other[: len(loc)] == loc for other in locations)


def invalid_argument_message(
    schema: Mapping[str, JsonValue],
    arguments: Mapping[str, JsonValue],
    *,
    trusted_action: bool = False,
    constraint_codes: tuple[str, ...] = (),
    validation_errors: Sequence[Mapping[str, Any]] = (),
) -> str:
    """只公开Schema事实及正式校验器的白名单规则；参数值及异常不能进入消息。

    消息依次由标签、具体问题（见`_build_problem_sections`）、字段清单与修改说明组成。
    若Schema不是可投影的直接object合同（见`_read_field_facts`），只返回标签与通用说明；
    若没有具体问题，或含具体问题的消息超过`_MAX_MESSAGE_CHARS`个字符，则返回只含字段清单的
    消息；只含字段清单的消息也超过`_MAX_MESSAGE_CHARS`个字符时，只返回标签与通用说明。

    读工具（`tools.runtime`）与 Trusted Action 规划（`trusted_actions.planning`）共用这个函数。

    Args:
        schema: 正式输入模型的 JSON Schema，是字段反馈的唯一依据。
        arguments: 模型给出的参数；只用来判断哪些字段出现、值的 JSON 类型与是否越界，值本身
            不进入消息。
        trusted_action: 为 True 时标签写成 Trusted Action 的措辞。
        constraint_codes: 校验错误的类型码，在 `READ_ARGUMENT_CONSTRAINT_HINTS` 中登记过的才
            生成“Constraint”段落。
        validation_errors: pydantic 校验错误明细（不含输入值），用于“Problems”段落。

    Returns:
        写给模型的英文说明，至多 2000 个字符。
    """
    label = (
        "Action arguments do not match the trusted tool contract"
        if trusted_action
        else "Tool arguments do not match the contract"
    )
    fallback = f"{label}. {_INSTRUCTION}"
    fields = _read_field_facts(schema)
    if fields is None:
        return fallback
    allowed, required, properties = fields
    missing = [name for name in required if name not in arguments]
    instruction = _INSTRUCTION + (
        _NO_EXTRA_FIELDS if schema.get("additionalProperties") is False else ""
    )
    field_feedback = (
        f"Required fields: {', '.join(required) or 'none'}; "
        f"missing required fields: {', '.join(missing) or 'none'}; "
        f"allowed fields: {', '.join(allowed) or 'none'}. "
    )
    previous_message = f"{label}. {field_feedback}{instruction}"
    # 具体问题排在字段清单之前：模型先读到要改哪一处，再读合同事实。
    details = _build_problem_sections(
        schema, properties, arguments, constraint_codes, validation_errors
    )
    message = f"{label}. {''.join(details)}{field_feedback}{instruction}"
    if details and len(message) <= _MAX_MESSAGE_CHARS:
        return message
    return previous_message if len(previous_message) <= _MAX_MESSAGE_CHARS else fallback


def _build_problem_sections(
    schema: Mapping[str, JsonValue],
    properties: Mapping[str, JsonValue],
    arguments: Mapping[str, JsonValue],
    constraint_codes: tuple[str, ...],
    validation_errors: Sequence[Mapping[str, Any]],
) -> list[str]:
    """按“校验问题、类型不符、越界、读取约束”的顺序列出非空的问题段落。

    每个段落形如`<标题>: <条目>; <条目>. `；条目为空的段落不列出，四个段落都为空时返回空列表。

    Args:
        schema: 顶层 Schema。
        properties: 顶层 Schema 的 `properties` 表。
        arguments: 模型给出的参数。
        constraint_codes: 校验错误的类型码。
        validation_errors: pydantic 校验错误明细。

    Returns:
        非空段落的列表，按上述顺序。
    """
    sections = (
        ("Problems", _describe_validation_errors(validation_errors, schema)),
        ("Type mismatch", _list_type_mismatches(properties, arguments)),
        ("Out of range", _list_range_mismatches(properties, arguments)),
        ("Constraint", _collect_constraint_hints(constraint_codes)),
    )
    return [f"{title}: {'; '.join(items)}. " for title, items in sections if items]


def _collect_constraint_hints(constraint_codes: tuple[str, ...]) -> list[str]:
    """取前`_MAX_LISTED_ITEMS_COUNT`个约束码在`READ_ARGUMENT_CONSTRAINT_HINTS`里登记的提示。

    未登记的约束码跳过；提示去重后按字符串顺序排序。

    Args:
        constraint_codes: 校验错误的类型码，按出现顺序。

    Returns:
        去重并排序后的提示列表；没有登记的约束码时为空列表。
    """
    return sorted(
        {
            READ_ARGUMENT_CONSTRAINT_HINTS[code]
            for code in constraint_codes[:_MAX_LISTED_ITEMS_COUNT]
            if code in READ_ARGUMENT_CONSTRAINT_HINTS
        }
    )
