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
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import cast

from pydantic import JsonValue

# 一份Schema紧凑序列化（UTF-8）后的字节上限：32 KiB（32768 字节）。
MAX_SCHEMA_BYTES = 32 * 1024
# Schema原对象的嵌套深度上限：根为第 0 层，任何节点超过第 16 层即拒绝。
MAX_SCHEMA_DEPTH = 16
# Schema原对象的节点总数上限：512 个（对象、数组、标量各计 1 个）。
MAX_SCHEMA_NODES = 512
# 校验一份正文最多进入的节点次数：32768 次；`anyOf`的每个分支都计入，用来限制组合展开的总量。
MAX_VALIDATION_WORK = 32768
# `maxItems`可以声明的最大值：256 个元素。
MAX_ARRAY_ITEMS = 256
# `maxLength`可以声明的最大值，也是Schema里任一字符串自身的长度上限；单位是Unicode字符数：4096。
MAX_STRING_LENGTH = 4096
# Schema原对象里单个对象的成员数与单个数组的元素数上限：128 个。
_MAX_NATIVE_MEMBER_COUNT = 128
# Schema原对象里对象键的长度上限，单位是Unicode字符数：128 个字符。
_MAX_KEY_LENGTH = 128
# Schema与正文里的整数最多占用的二进制位数（`int.bit_length()`）：128 位。
_MAX_INTEGER_BITS = 128
# 支持的七种基本`type`取值。
_SUPPORTED_TYPES = frozenset({"object", "array", "string", "integer", "number", "boolean", "null"})
# 只作说明、不参与校验的注解关键词；值必须是字符串。
_ANNOTATION_KEYWORDS = frozenset({"title", "description"})
# 任何类型的节点都可以使用的关键词：注解、`type`、`enum`、`const`与`$schema`。
_COMMON_KEYWORDS = _ANNOTATION_KEYWORDS | {"type", "enum", "const", "$schema"}
# 每种`type`在通用关键词之外额外允许的关键词；不在其中的关键词一律拒绝。
_KEYWORDS_BY_TYPE = {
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

    _check_native_schema(value)
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(encoded) > MAX_SCHEMA_BYTES:
        raise ValueError("公开输出Schema超过字节上限")
    schema = cast(dict[str, JsonValue], json.loads(encoded))
    _check_schema(schema, is_root=True)
    return schema


def _check_native_schema(value: object) -> None:
    """在序列化之前迭代检查原对象：只接受原生JSON类型，并限制深度、节点数和各节点的大小。

    类型用`type(x) is ...`判断：dict、list、str等的子类实例一律拒绝，不触发它们的自定义行为。

    Args:
        value: 待检查的Schema原对象。

    Raises:
        ValueError: 深度超过`MAX_SCHEMA_DEPTH`、节点数超过`MAX_SCHEMA_NODES`，或某个节点不合规。
    """
    # 待检查的（节点，深度）与已检查的节点个数；用显式栈避免深层输入触发递归上限。
    stack: list[tuple[object, int]] = [(value, 0)]
    visited_count = 0
    while stack:
        node, depth = stack.pop()
        visited_count += 1
        if depth > MAX_SCHEMA_DEPTH or visited_count > MAX_SCHEMA_NODES:
            raise ValueError("公开输出Schema超过结构上限")
        _check_native_node(node)
        stack.extend((child, depth + 1) for child in _child_nodes(node))


def _check_native_node(node: object) -> None:
    """检查一个节点是原生JSON值且自身大小受限；子节点留给调用方逐个检查。

    Args:
        node: 一个Schema节点。

    Raises:
        ValueError: 对象成员或数组元素超过 128 个、对象键不是字符串或超过 128 个字符，或标量
            不合规。
    """
    if type(node) is dict:
        if len(node) > _MAX_NATIVE_MEMBER_COUNT:
            raise ValueError("公开输出Schema对象过大")
        for key in node:
            if type(key) is not str or len(key) > _MAX_KEY_LENGTH:
                raise ValueError("公开输出Schema键无效")
    elif type(node) is list:
        if len(node) > _MAX_NATIVE_MEMBER_COUNT:
            raise ValueError("公开输出Schema数组过大")
    else:
        _check_native_scalar(node)


def _child_nodes(node: object) -> Iterable[object]:
    """一个已检查过的节点的子节点：对象的值、数组的元素；标量没有子节点。

    Args:
        node: 已通过`_check_native_node`的节点。

    Returns:
        对象的值视图、数组本身，或标量时的空元组。
    """
    if type(node) is dict:
        return node.values()
    if type(node) is list:
        return node
    return ()


def _check_native_scalar(node: object) -> None:
    """检查一个非容器节点：字符串长度、整数位数受限，浮点数有限，其余只能是None或bool。

    Args:
        node: 一个非dict、非list的节点。

    Raises:
        ValueError: 字符串超过`MAX_STRING_LENGTH`个字符、整数超过 128 位、浮点数是NaN或无穷，
            或节点是其他类型（包括str、int的子类）。
    """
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


def _read_integer_bound(
    schema: dict[str, JsonValue], key: str, limit: int, default: int = 0
) -> int:
    """读取一个长度或个数界限：必须是0到`limit`之间的整数（bool不算），缺省为`default`。

    Args:
        schema: Schema节点。
        key: 界限关键词，如`maxItems`、`minLength`。
        limit: 允许的最大值（含）。
        default: 节点没有声明该关键词时使用的值。

    Returns:
        界限值。

    Raises:
        ValueError: 值不是整数或不在 0 到`limit`之间时抛出。
    """
    value = schema.get(key, default)
    if type(value) is not int or not 0 <= value <= limit:
        raise ValueError("公开输出Schema界限无效")
    return value


def _check_schema(schema: object, *, is_root: bool = False) -> None:
    """递归检查一个Schema节点只使用受支持的关键词；根节点必须是`object`且不能是`anyOf`。

    Args:
        schema: Schema节点（已解析的JSON）。
        is_root: 是否是整份Schema的根节点。

    Raises:
        ValueError: 节点不是对象、类型不受支持、根不是对象、使用了不支持的关键词，或子检查失败。
    """
    if type(schema) is not dict:
        raise ValueError("公开输出Schema节点必须是对象")
    if "anyOf" in schema:
        _check_choices(schema, is_root)
        return
    kind = schema.get("type")
    if type(kind) is not str or kind not in _SUPPORTED_TYPES or (is_root and kind != "object"):
        raise ValueError("公开输出Schema类型无效")
    if set(schema) - (_COMMON_KEYWORDS | _KEYWORDS_BY_TYPE[kind]):
        raise ValueError("公开输出Schema关键词不受支持")
    _check_literals(schema)
    _check_kind(schema, kind, is_root)


def _check_choices(schema: dict[str, JsonValue], is_root: bool) -> None:
    """检查`anyOf`节点：除注解外不能带其他关键词，分支数为1到8，每个分支本身是合法节点。

    Args:
        schema: 含`anyOf`的Schema节点。
        is_root: 是否是根节点；根节点不允许`anyOf`。

    Raises:
        ValueError: 任一条件不满足时抛出。
    """
    choices = schema["anyOf"]
    if is_root or set(schema) - (_ANNOTATION_KEYWORDS | {"anyOf"}) or type(choices) is not list:
        raise ValueError("公开输出Schema组合无效")
    if not 1 <= len(choices) <= 8:
        raise ValueError("公开输出Schema组合过大")
    _check_literals(schema)
    for choice in choices:
        _check_schema(choice)


def _check_literals(schema: dict[str, JsonValue]) -> None:
    """检查`$schema`方言、注解的类型，以及`enum`（1到32个标量）与`const`（标量）。

    Args:
        schema: Schema节点。

    Raises:
        ValueError: `$schema`不是2020-12方言、注解不是字符串、`enum`不合规或`const`是容器时抛出。
    """
    if "$schema" in schema and schema["$schema"] != "https://json-schema.org/draft/2020-12/schema":
        raise ValueError("公开输出Schema方言不受支持")
    if any(type(schema[key]) is not str for key in _ANNOTATION_KEYWORDS & schema.keys()):
        raise ValueError("公开输出Schema注解无效")
    if "enum" in schema:
        _check_enum(schema["enum"])
    if "const" in schema and type(schema["const"]) in {dict, list}:
        raise ValueError("公开输出Schema常量只允许标量")


def _check_enum(values: JsonValue) -> None:
    """`enum`必须是1到32个标量组成的列表。

    Args:
        values: `enum`关键词的值。

    Raises:
        ValueError: 不是列表、长度不在 1 到 32 之间或含对象、数组时抛出。
    """
    if type(values) is not list or not 1 <= len(values) <= 32:
        raise ValueError("公开输出Schema枚举无效")
    if any(type(value) in {dict, list} for value in values):
        raise ValueError("公开输出Schema枚举只允许标量")


def _check_kind(schema: dict[str, JsonValue], kind: str, is_root: bool) -> None:
    """按节点类型检查各自的关键词；布尔与null节点没有专属关键词。

    Args:
        schema: Schema节点。
        kind: 节点的`type`，已确认在`_SUPPORTED_TYPES`中。
        is_root: 是否是根节点。

    Raises:
        ValueError: 对应类型的检查失败时抛出。
    """
    if kind == "object":
        _check_object(schema, is_root)
    elif kind in {"array", "string"}:
        _check_sequence(schema, kind)
    elif kind in {"integer", "number"}:
        _check_numeric(schema)


def _check_object(schema: dict[str, JsonValue], is_root: bool) -> None:
    """对象节点必须声明`properties`并以`additionalProperties: false`封闭。

    `required`必须是属性名的不重复子集；根对象不能声明名为`artifact`的属性（该字段名留给
    Artifact引用）。

    Args:
        schema: 类型为`object`的Schema节点。
        is_root: 是否是根节点。

    Raises:
        ValueError: 没有`properties`、没有`additionalProperties: false`、根对象占用`artifact`、
            `required`不合规或某个属性Schema不合规时抛出。
    """
    properties = schema.get("properties")
    required = schema.get("required", [])
    if type(properties) is not dict or schema.get("additionalProperties") is not False:
        raise ValueError("公开输出Schema对象必须封闭")
    if is_root and "artifact" in properties:
        raise ValueError("公开输出Schema不能占用Artifact字段")
    _check_required(required, properties)
    for child in properties.values():
        _check_schema(child)


def _check_required(required: JsonValue, properties: dict[str, JsonValue]) -> None:
    """`required`必须是字符串列表，不重复，且每一项都是已声明的属性名。

    Args:
        required: `required`关键词的值；没有声明时调用方传空列表。
        properties: 节点声明的属性。

    Raises:
        ValueError: 任一条件不满足时抛出。
    """
    if type(required) is not list or any(type(key) is not str for key in required):
        raise ValueError("公开输出Schema必需字段无效")
    if len(set(required)) != len(required) or set(required) - properties.keys():
        raise ValueError("公开输出Schema必需字段不属于属性")


def _check_sequence(schema: dict[str, JsonValue], kind: str) -> None:
    """数组与字符串必须声明有限的上限，且下限不大于上限；数组还要检查`items`。

    Args:
        schema: 类型为`array`或`string`的Schema节点。
        kind: `array`或`string`。

    Raises:
        ValueError: 没有声明`maxItems`或`maxLength`、界限越界、下限大于上限，或数组的`items`
            缺失或不合规时抛出。
    """
    suffix, limit = ("Items", MAX_ARRAY_ITEMS) if kind == "array" else ("Length", MAX_STRING_LENGTH)
    if "max" + suffix not in schema:
        raise ValueError("公开输出Schema必须声明有限上限")
    maximum = _read_integer_bound(schema, "max" + suffix, limit)
    if _read_integer_bound(schema, "min" + suffix, limit) > maximum:
        raise ValueError("公开输出Schema上下限不一致")
    if kind == "array":
        _check_schema(schema.get("items"))


def _check_numeric(schema: dict[str, JsonValue]) -> None:
    """数值界限必须是int或float，同时声明上下限时下限不大于上限。

    Args:
        schema: 类型为`integer`或`number`的Schema节点。

    Raises:
        ValueError: 界限不是数值（布尔值不算）或下限大于上限时抛出。
    """
    for key in ("minimum", "maximum"):
        if key in schema and type(schema[key]) not in {int, float}:
            raise ValueError("公开输出Schema数值界限无效")
    if "minimum" in schema and "maximum" in schema:
        if cast(int | float, schema["minimum"]) > cast(int | float, schema["maximum"]):
            raise ValueError("公开输出Schema数值上下限不一致")


@dataclass
class _ValidationBudget:
    """一次校验的工作量预算；全部递归与`anyOf`分支共用同一个实例。

    Attributes:
        checkpoint: 每一步调用的取消或期限检查点，可以为None。
        remaining_steps: 还可以进入的节点次数。
    """

    checkpoint: Callable[[], None] | None
    remaining_steps: int = MAX_VALIDATION_WORK

    def spend_step(self) -> None:
        """花掉一步预算并调用检查点；预算用完时抛出`ValueError`。"""
        self.remaining_steps -= 1
        if self.remaining_steps < 0:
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
    if not _is_valid_value(
        checked, value, _ValidationBudget(checkpoint, remaining_steps=MAX_VALIDATION_WORK)
    ):
        raise ValueError("正文不符合公开输出合同")


def _is_valid_value(
    schema: dict[str, JsonValue], value: JsonValue, budget: _ValidationBudget
) -> bool:
    """判断`value`是否符合`schema`节点；每进入一个节点花掉一步预算。

    Args:
        schema: 已通过检查的Schema节点。
        value: 待校验的正文节点。
        budget: 本次校验共用的工作量预算。

    Returns:
        符合时返回True，否则返回False；`anyOf`节点只要有一个分支符合即为True。

    Raises:
        ValueError: 工作量预算用完时抛出。
    """
    budget.spend_step()
    choices = schema.get("anyOf")
    if isinstance(choices, list):
        return any(
            _is_valid_value(cast(dict[str, JsonValue], choice), value, budget) for choice in choices
        )
    kind = cast(str, schema["type"])
    if not _has_expected_type(kind, value) or not _is_allowed_literal(schema, value):
        return False
    return _is_valid_content(schema, kind, value, budget)


def _is_allowed_literal(schema: dict[str, JsonValue], value: JsonValue) -> bool:
    """`value`等于声明的`const`，且是声明的`enum`之一；没有声明的约束视为满足。

    Args:
        schema: Schema节点。
        value: 正文节点。

    Returns:
        两项约束都满足时返回True，否则返回False。
    """
    if "const" in schema and not _is_same_scalar(schema["const"], value):
        return False
    enum = schema.get("enum")
    if isinstance(enum, list):
        return any(_is_same_scalar(choice, value) for choice in enum)
    return True


def _is_valid_content(
    schema: dict[str, JsonValue], kind: str, value: JsonValue, budget: _ValidationBudget
) -> bool:
    """类型已匹配后检查内容：对象的字段集合与各字段、数组的长度与各元素、字符串长度、数值范围。

    Args:
        schema: Schema节点。
        kind: 节点的`type`。
        value: 类型已匹配的正文节点。
        budget: 本次校验共用的工作量预算。

    Returns:
        内容符合时返回True，否则返回False；布尔与null节点恒为True。字符串长度按Unicode字符数计。
    """
    if kind == "object":
        return _is_valid_object(schema, cast(dict[str, JsonValue], value), budget)
    if kind == "array":
        return _is_valid_array(schema, cast(list[JsonValue], value), budget)
    if kind == "string":
        return _is_size_within_bounds(schema, len(cast(str, value)), "minLength", "maxLength")
    if kind in {"integer", "number"}:
        return _is_number_within_range(schema, cast(int | float, value))
    return True


def _is_valid_object(
    schema: dict[str, JsonValue], fields: dict[str, JsonValue], budget: _ValidationBudget
) -> bool:
    """对象没有未声明的字段、不缺必需字段，且每个字段都符合对应属性的Schema。

    Args:
        schema: 类型为`object`的Schema节点。
        fields: 正文对象。
        budget: 本次校验共用的工作量预算。

    Returns:
        三项都满足时返回True，否则返回False。
    """
    properties = cast(dict[str, dict[str, JsonValue]], schema["properties"])
    required = cast(list[str], schema.get("required", []))
    if fields.keys() - properties.keys() or not set(required) <= fields.keys():
        return False
    return all(_is_valid_value(properties[key], child, budget) for key, child in fields.items())


def _is_valid_array(
    schema: dict[str, JsonValue], items: list[JsonValue], budget: _ValidationBudget
) -> bool:
    """数组长度在`minItems`与`maxItems`之间，且每个元素都符合`items`。

    Args:
        schema: 类型为`array`的Schema节点。
        items: 正文数组。
        budget: 本次校验共用的工作量预算。

    Returns:
        两项都满足时返回True，否则返回False。
    """
    if not _is_size_within_bounds(schema, len(items), "minItems", "maxItems"):
        return False
    return all(
        _is_valid_value(cast(dict[str, JsonValue], schema["items"]), child, budget)
        for child in items
    )


def _is_size_within_bounds(
    schema: dict[str, JsonValue], size: int, min_key: str, max_key: str
) -> bool:
    """`size`不小于`schema[min_key]`（缺省为0），且不大于必定声明的`schema[max_key]`。

    Args:
        schema: Schema节点。
        size: 数组元素个数或字符串的Unicode字符数。
        min_key: 下限关键词名。
        max_key: 上限关键词名。

    Returns:
        在界限之内（含两端）时返回True，否则返回False。
    """
    return cast(int, schema.get(min_key, 0)) <= size <= cast(int, schema[max_key])


def _is_number_within_range(schema: dict[str, JsonValue], number: int | float) -> bool:
    """数值不小于声明的`minimum`、不大于声明的`maximum`；没有声明的界限不限制。

    Args:
        schema: 类型为`integer`或`number`的Schema节点。
        number: 正文数值。

    Returns:
        在界限之内（含两端）时返回True，否则返回False。
    """
    return ("minimum" not in schema or number >= cast(int | float, schema["minimum"])) and (
        "maximum" not in schema or number <= cast(int | float, schema["maximum"])
    )


def _has_expected_type(kind: str, value: JsonValue) -> bool:
    """按原生类型严格判断：bool不算整数或数值，整数最多128位，浮点数必须有限。

    Args:
        kind: Schema节点的`type`。
        value: 正文节点。

    Returns:
        原生类型与`kind`相符时返回True，否则返回False；`number`同时接受`int`与有限`float`。
    """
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


def _is_same_scalar(expected: JsonValue, value: JsonValue) -> bool:
    """比较`enum`或`const`里的标量；布尔值只与布尔值相等，避免`True == 1`。

    Args:
        expected: `enum`或`const`里声明的标量。
        value: 正文节点。

    Returns:
        相等时返回True，否则返回False。
    """
    if type(expected) is bool or type(value) is bool:
        return type(expected) is type(value) and expected == value
    return expected == value
