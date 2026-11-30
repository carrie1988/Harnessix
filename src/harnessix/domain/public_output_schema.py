"""工具公开输出合同：一个闭合的JSON Schema子集，以及按它严格校验输出正文。

工具可以在`ToolDescriptor.public_output_schema`里声明成功输出的形状。Schema由工具提供，不能
假定可信，所以先限制Schema自身的大小与结构，再限制一次校验的工作量。

支持的子集：七种基本`type`；对象的`properties`、`required`和必须为false的
`additionalProperties`；数组的`items`、`minItems`、`maxItems`；字符串的`minLength`、`maxLength`；
数值的`minimum`、`maximum`；标量的`enum`与`const`；非根节点上的`anyOf`；注解`title`与
`description`。其余关键词（`$ref`、`pattern`、`format`等）一律拒绝。

本模块只有纯函数：不做IO，不补默认值，不转换类型，不裁剪字段。
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import cast

from pydantic import JsonValue

# 一份Schema的规模上限：紧凑序列化后的字节数、嵌套深度、节点总数。
MAX_SCHEMA_BYTES = 32 * 1024
MAX_SCHEMA_DEPTH = 16
MAX_SCHEMA_NODES = 512
# 校验一份正文最多进入的节点次数；`anyOf`的每个分支都计入，用来限制组合展开的总量。
MAX_VALIDATION_WORK = 32768
# `maxItems`与`maxLength`可以声明的最大值；后者同时是Schema里任一字符串自身的长度上限。
MAX_ARRAY_ITEMS = 256
MAX_STRING_LENGTH = 4096
# Schema原对象里单个对象的成员数、单个数组的元素数、对象键的长度上限。
_MAX_NATIVE_MEMBERS = 128
_MAX_KEY_LENGTH = 128
# Schema与正文里的整数最多占用的二进制位数。
_MAX_INTEGER_BITS = 128
_TYPES = frozenset({"object", "array", "string", "integer", "number", "boolean", "null"})
_ANNOTATIONS = frozenset({"title", "description"})
_COMMON = _ANNOTATIONS | {"type", "enum", "const", "$schema"}
_KEYWORDS = {
    "object": {"properties", "required", "additionalProperties"},
    "array": {"items", "minItems", "maxItems"},
    "string": {"minLength", "maxLength"},
    "integer": {"minimum", "maximum"},
    "number": {"minimum", "maximum"},
    "boolean": set(),
    "null": set(),
}


def capture_public_output_schema(value: object) -> dict[str, JsonValue]:
    """校验一份公开输出Schema，返回与输入无关的独立副本。

    先在原对象上检查类型与规模（不调用任何对象钩子），再序列化、限制字节数、重新解析并检查
    关键词。返回值只含普通的dict、list与标量，之后修改输入不会影响它。

    Args:
        value: 待检查的Schema，只能由原生的dict、list、str、int、float、bool和None组成。

    Returns:
        通过检查的Schema副本。

    Raises:
        ValueError: 含非原生JSON值、规模超限、根节点不是封闭的对象，或使用了不支持的关键词。
    """

    _inspect_native_schema(value)
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(encoded) > MAX_SCHEMA_BYTES:
        raise ValueError("公开输出Schema超过字节上限")
    schema = cast(dict[str, JsonValue], json.loads(encoded))
    _check_schema(schema, root=True)
    return schema


def _inspect_native_schema(value: object) -> None:
    """在序列化之前迭代检查原对象：只接受原生JSON类型，并限制深度、节点数和各节点的大小。

    类型用`type(x) is ...`判断：dict、list、str等的子类实例一律拒绝，不触发它们的自定义行为。
    """
    stack: list[tuple[object, int]] = [(value, 0)]
    count = 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if depth > MAX_SCHEMA_DEPTH or count > MAX_SCHEMA_NODES:
            raise ValueError("公开输出Schema超过结构上限")
        stack.extend((child, depth + 1) for child in _native_children(node))


def _native_children(node: object) -> Sequence[object]:
    """检查一个节点自身是大小受限的原生JSON值，返回它的子节点（对象的值、数组的元素）。

    标量节点没有子节点，返回空元组。
    """
    if type(node) is dict:
        if len(node) > _MAX_NATIVE_MEMBERS:
            raise ValueError("公开输出Schema对象过大")
        children = []
        for key, child in node.items():
            if type(key) is not str or len(key) > _MAX_KEY_LENGTH:
                raise ValueError("公开输出Schema键无效")
            children.append(child)
        return children
    if type(node) is list:
        if len(node) > _MAX_NATIVE_MEMBERS:
            raise ValueError("公开输出Schema数组过大")
        return node
    _check_native_scalar(node)
    return ()


def _check_native_scalar(node: object) -> None:
    """检查一个非容器节点：字符串长度、整数位数受限，浮点数有限，其余只能是None或bool。"""
    if type(node) is str:
        if len(node) > MAX_STRING_LENGTH:
            raise ValueError("公开输出Schema字符串过大")
    elif type(node) is int:
        if node.bit_length() > _MAX_INTEGER_BITS:
            raise ValueError("公开输出Schema整数过大")
    elif type(node) is float:
        if not math.isfinite(node):
            raise ValueError("公开输出Schema数字无效")
    elif node is not None and type(node) is not bool:
        raise ValueError("公开输出Schema必须是原生JSON")


def _integer_bound(schema: dict[str, JsonValue], key: str, limit: int, default: int = 0) -> int:
    """读取一个长度或个数界限：必须是0到`limit`之间的整数（bool不算），缺省为`default`。"""
    value = schema.get(key, default)
    if type(value) is not int or not 0 <= value <= limit:
        raise ValueError("公开输出Schema界限无效")
    return value


def _check_schema(schema: object, *, root: bool = False) -> None:
    """递归检查一个Schema节点只使用受支持的关键词；根节点必须是`object`且不能是`anyOf`。"""
    if type(schema) is not dict:
        raise ValueError("公开输出Schema节点必须是对象")
    if "anyOf" in schema:
        _check_choices(schema, root)
        return
    kind = schema.get("type")
    if type(kind) is not str or kind not in _TYPES or (root and kind != "object"):
        raise ValueError("公开输出Schema类型无效")
    if set(schema) - (_COMMON | _KEYWORDS[kind]):
        raise ValueError("公开输出Schema关键词不受支持")
    _check_literals(schema)
    _check_kind(schema, kind, root)


def _check_choices(schema: dict[str, JsonValue], root: bool) -> None:
    """检查`anyOf`节点：除注解外不能带其他关键词，分支数为1到8，每个分支本身是合法节点。"""
    choices = schema["anyOf"]
    if root or set(schema) - (_ANNOTATIONS | {"anyOf"}) or type(choices) is not list:
        raise ValueError("公开输出Schema组合无效")
    if not 1 <= len(choices) <= 8:
        raise ValueError("公开输出Schema组合过大")
    _check_literals(schema)
    for choice in choices:
        _check_schema(choice)


def _check_literals(schema: dict[str, JsonValue]) -> None:
    """检查`$schema`方言、注解的类型，以及`enum`（1到32个标量）与`const`（标量）。"""
    if "$schema" in schema and schema["$schema"] != "https://json-schema.org/draft/2020-12/schema":
        raise ValueError("公开输出Schema方言不受支持")
    if any(type(schema[key]) is not str for key in _ANNOTATIONS & schema.keys()):
        raise ValueError("公开输出Schema注解无效")
    if "enum" in schema:
        _check_enum(schema["enum"])
    if "const" in schema and type(schema["const"]) in {dict, list}:
        raise ValueError("公开输出Schema常量只允许标量")


def _check_enum(values: JsonValue) -> None:
    """`enum`必须是1到32个标量组成的列表。"""
    if type(values) is not list or not 1 <= len(values) <= 32:
        raise ValueError("公开输出Schema枚举无效")
    if any(type(value) in {dict, list} for value in values):
        raise ValueError("公开输出Schema枚举只允许标量")


def _check_kind(schema: dict[str, JsonValue], kind: str, root: bool) -> None:
    """按节点类型检查各自的关键词；布尔与null节点没有专属关键词。"""
    if kind == "object":
        _check_object(schema, root)
    elif kind in {"array", "string"}:
        _check_sequence(schema, kind)
    elif kind in {"integer", "number"}:
        _check_numeric(schema)


def _check_object(schema: dict[str, JsonValue], root: bool) -> None:
    """对象节点必须声明`properties`并以`additionalProperties: false`封闭。

    `required`必须是属性名的不重复子集；根对象不能声明名为`artifact`的属性。
    """
    props = schema.get("properties")
    required = schema.get("required", [])
    if type(props) is not dict or schema.get("additionalProperties") is not False:
        raise ValueError("公开输出Schema对象必须封闭")
    if root and "artifact" in props:
        raise ValueError("公开输出Schema不能占用Artifact字段")
    _check_required(required, props)
    for child in props.values():
        _check_schema(child)


def _check_required(required: JsonValue, props: dict[str, JsonValue]) -> None:
    """`required`必须是字符串列表，不重复，且每一项都是已声明的属性名。"""
    if type(required) is not list or any(type(key) is not str for key in required):
        raise ValueError("公开输出Schema必需字段无效")
    if len(set(required)) != len(required) or set(required) - props.keys():
        raise ValueError("公开输出Schema必需字段不属于属性")


def _check_sequence(schema: dict[str, JsonValue], kind: str) -> None:
    """数组与字符串必须声明有限的上限，且下限不大于上限；数组还要检查`items`。"""
    suffix, limit = ("Items", MAX_ARRAY_ITEMS) if kind == "array" else ("Length", MAX_STRING_LENGTH)
    if "max" + suffix not in schema:
        raise ValueError("公开输出Schema必须声明有限上限")
    maximum = _integer_bound(schema, "max" + suffix, limit)
    if _integer_bound(schema, "min" + suffix, limit) > maximum:
        raise ValueError("公开输出Schema上下限不一致")
    if kind == "array":
        _check_schema(schema.get("items"))


def _check_numeric(schema: dict[str, JsonValue]) -> None:
    """数值界限必须是int或float，同时声明上下限时下限不大于上限。"""
    for key in ("minimum", "maximum"):
        if key in schema and type(schema[key]) not in {int, float}:
            raise ValueError("公开输出Schema数值界限无效")
    if "minimum" in schema and "maximum" in schema:
        if cast(int | float, schema["minimum"]) > cast(int | float, schema["maximum"]):
            raise ValueError("公开输出Schema数值上下限不一致")


@dataclass
class _Work:
    """一次校验的工作量计数器；全部递归与`anyOf`分支共用同一个实例。

    Attributes:
        checkpoint: 每一步调用的取消或期限检查点，可以为None。
        remaining: 还可以进入的节点次数。
    """

    checkpoint: Callable[[], None] | None
    remaining: int = MAX_VALIDATION_WORK

    def step(self) -> None:
        """记一步工作并调用检查点；工作量用完时抛出`ValueError`。"""
        self.remaining -= 1
        if self.remaining < 0:
            raise ValueError("公开输出验证超过工作上限")
        if self.checkpoint is not None:
            self.checkpoint()


def validate_public_output(
    schema: dict[str, JsonValue], value: JsonValue, *, checkpoint: Callable[[], None] | None = None
) -> None:
    """按公开输出Schema严格校验一份JSON正文；正文不会被修改。

    不补默认值、不过滤多余字段、不转换类型（`True`与`1.0`都不是整数）；`anyOf`的全部分支共用
    同一个工作量计数。Schema在每次调用时重新检查，调用方不必先调用
    `capture_public_output_schema`。

    Args:
        schema: 工具声明的公开输出Schema。
        value: 待校验的正文。
        checkpoint: 每进入一个节点调用一次的取消或期限检查点；它抛出的异常原样传播。

    Raises:
        ValueError: Schema本身不合法、正文不符合Schema，或校验超过`MAX_VALIDATION_WORK`。
    """

    checked = capture_public_output_schema(schema)
    if not _matches(checked, value, _Work(checkpoint, remaining=MAX_VALIDATION_WORK)):
        raise ValueError("正文不符合公开输出合同")


def _matches(schema: dict[str, JsonValue], value: JsonValue, work: _Work) -> bool:
    """判断`value`是否符合`schema`节点；每进入一个节点记一步工作。"""
    work.step()
    choices = schema.get("anyOf")
    if isinstance(choices, list):
        return any(_matches(cast(dict[str, JsonValue], choice), value, work) for choice in choices)
    kind = cast(str, schema["type"])
    if not _type_matches(kind, value) or not _literals_match(schema, value):
        return False
    return _content_matches(schema, kind, value, work)


def _literals_match(schema: dict[str, JsonValue], value: JsonValue) -> bool:
    """`value`等于声明的`const`，且是声明的`enum`之一；没有声明的约束视为满足。"""
    if "const" in schema and not _same_atom(schema["const"], value):
        return False
    enum = schema.get("enum")
    if isinstance(enum, list):
        return any(_same_atom(choice, value) for choice in enum)
    return True


def _content_matches(
    schema: dict[str, JsonValue], kind: str, value: JsonValue, work: _Work
) -> bool:
    """类型已匹配后检查内容：对象的字段集合与各字段、数组的长度与各元素、字符串长度、数值范围。"""
    if kind == "object":
        return _object_matches(schema, cast(dict[str, JsonValue], value), work)
    if kind == "array":
        return _array_matches(schema, cast(list[JsonValue], value), work)
    if kind == "string":
        return _within_bounds(schema, len(cast(str, value)), "minLength", "maxLength")
    if kind in {"integer", "number"}:
        return _within_range(schema, cast(int | float, value))
    return True


def _object_matches(
    schema: dict[str, JsonValue], fields: dict[str, JsonValue], work: _Work
) -> bool:
    """对象没有未声明的字段、不缺必需字段，且每个字段都符合对应属性的Schema。"""
    props = cast(dict[str, dict[str, JsonValue]], schema["properties"])
    required = cast(list[str], schema.get("required", []))
    if fields.keys() - props.keys() or not set(required) <= fields.keys():
        return False
    return all(_matches(props[key], child, work) for key, child in fields.items())


def _array_matches(schema: dict[str, JsonValue], items: list[JsonValue], work: _Work) -> bool:
    """数组长度在`minItems`与`maxItems`之间，且每个元素都符合`items`。"""
    if not _within_bounds(schema, len(items), "minItems", "maxItems"):
        return False
    return all(
        _matches(cast(dict[str, JsonValue], schema["items"]), child, work) for child in items
    )


def _within_bounds(schema: dict[str, JsonValue], size: int, lower: str, upper: str) -> bool:
    """`size`不小于下限`lower`（缺省为0）且不大于必有的上限`upper`。"""
    return cast(int, schema.get(lower, 0)) <= size <= cast(int, schema[upper])


def _within_range(schema: dict[str, JsonValue], number: int | float) -> bool:
    """数值不小于声明的`minimum`、不大于声明的`maximum`；没有声明的界限不限制。"""
    return ("minimum" not in schema or number >= cast(int | float, schema["minimum"])) and (
        "maximum" not in schema or number <= cast(int | float, schema["maximum"])
    )


def _type_matches(kind: str, value: JsonValue) -> bool:
    """按原生类型严格判断：bool不算整数或数值，整数最多128位，浮点数必须有限。"""
    if kind == "integer":
        return type(value) is int and value.bit_length() <= _MAX_INTEGER_BITS
    if kind == "number":
        return (type(value) is int and value.bit_length() <= _MAX_INTEGER_BITS) or (
            type(value) is float and math.isfinite(value)
        )
    return (
        type(value)
        is {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}[kind]
    )


def _same_atom(expected: JsonValue, value: JsonValue) -> bool:
    """比较`enum`或`const`里的标量；布尔值只与布尔值相等，避免`True == 1`。"""
    if type(expected) is bool or type(value) is bool:
        return type(expected) is type(value) and expected == value
    return expected == value
