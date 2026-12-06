"""MCP工具接入：规范化并校验外部JSON Schema参数。

服务端给出的Schema、模型给出的参数、服务端返回的结果都是不可信输入。这里把它们往返成规范JSON，
限制字节数、嵌套深度与节点数，并只接受不会让校验器执行外来正则或解析外部引用的Schema，然后才
交给JSON Schema校验器。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import cast
from urllib.parse import unquote

from jsonschema import Draft202012Validator, FormatChecker, SchemaError
from pydantic import ConfigDict, JsonValue, RootModel
from referencing import Registry

from harnessix.domain.errors import KernelError

# 服务端给出的一份Tool Schema的规范JSON（UTF-8）字节上限：128 KiB（131072 字节）。
MAX_MCP_SCHEMA_BYTES = 128 * 1024
# Tool Schema的嵌套深度上限：根对象为第 0 层，任何节点超过第 32 层即拒绝。
MAX_MCP_SCHEMA_DEPTH = 32
# Tool Schema的节点总数上限：2048 个（对象、数组、标量各计 1 个）。
MAX_MCP_SCHEMA_NODES = 2048
# 一次调用参数的规范JSON（UTF-8）字节上限：256 KiB（262144 字节）。
MAX_MCP_ARGUMENT_BYTES = 256 * 1024
# 调用参数与调用结果的嵌套深度上限：根为第 0 层，超过第 64 层即拒绝。
MAX_MCP_ARGUMENT_DEPTH = 64
# 调用参数与调用结果的节点总数上限：10000 个。
MAX_MCP_ARGUMENT_NODES = 10_000
# 一次调用结果的规范JSON字节上限：1 MiB（1048576 字节）；超过时按`mcp_result_too_large`拒绝。
MAX_MCP_OUTPUT_BYTES = 1024 * 1024

# JSON树里单个对象键的UTF-8字节上限：16 KiB（16384 字节），适用于Schema、调用参数和调用结果。
_MAX_KEY_BYTES = 16 * 1024
# JSON树里单个字符串值的UTF-8字节上限：64 KiB（65536 字节），适用范围同上。
_MAX_STRING_BYTES = 64 * 1024
# 接受的`$schema`取值；Schema没有声明方言时同样按2020-12处理。子Schema里的`$schema`也只能取
# 这些值：校验器按每个子Schema声明的方言解释它，旧方言有另一套关键字（`dependencies`、`id`等）。
_DRAFT_2020_12 = frozenset(
    {
        "https://json-schema.org/draft/2020-12/schema",
        "https://json-schema.org/draft/2020-12/schema#",
    }
)
# 会让校验器执行服务端所给正则表达式的关键字；出现在Schema的任何层级都拒绝。
_UNBOUNDED_REGEX_KEYWORDS = frozenset({"pattern", "patternProperties"})
# 值是“名字表”的关键字：表里的键是Schema作者起的名字（参数名、定义名），键对应的值才是Schema。
# `dependencies`是旧方言的写法，2020-12的校验器不执行它，但元Schema仍把它的值当作Schema检查。
_NAME_TABLE_KEYWORDS = frozenset(
    {"properties", "$defs", "definitions", "dependentSchemas", "dependencies"}
)
# 值是引用的关键字：只接受文档内部的引用；其中JSON指针形式（`#/...`）可以指向文档里的任意位置。
_REFERENCE_KEYWORDS = frozenset({"$ref", "$dynamicRef"})
# 校验器解析引用用的资源表：空表，除JSON Schema自带的元Schema外不认识任何外部资源，也不去读取。
# 外部引用本来就在`_validate_schema_keyword`里被拒绝；这是第二道防线，那里有遗漏时也不会联网。
_NO_EXTERNAL_RESOURCES: Registry = Registry()
# 按元Schema检查时不做格式检查：`regex`格式检查会编译Schema里的正则。
_NO_FORMAT_CHECKS = FormatChecker(formats=())


# 已按捕获的输入Schema校验并规范化过的MCP调用参数（一个JSON对象）。只由validate_mcp_arguments
# 构造，作为Trusted Action的输入模型在规划与执行之间传递；不可变、严格类型、不接受NaN与无穷。
class McpToolArguments(RootModel[dict[str, JsonValue]]):
    model_config = ConfigDict(frozen=True, strict=True, allow_inf_nan=False)


def canonical_json_object(value: Mapping[str, object], *, error_code: str) -> dict[str, JsonValue]:
    """把映射往返成规范JSON对象并返回副本，以确认它是纯JSON（不含NaN、无穷或非JSON类型）。

    不是JSON对象或无法序列化时按`error_code`失败。

    Args:
        value: 待确认的映射，来自服务端或模型，不可信。
        error_code: 失败时`KernelError`使用的错误码，由调用方按场景给出。

    Returns:
        往返后的新字典（与`value`不共享对象）。

    Raises:
        KernelError: 含NaN、无穷、非JSON类型、嵌套过深导致递归失败、或往返结果不是对象时，以
            `error_code`抛出。
    """
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        decoded = json.loads(encoded)
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise KernelError(error_code, "MCP数据不是规范JSON对象") from None
    if type(decoded) is not dict:
        raise KernelError(error_code, "MCP数据必须是JSON对象")
    return cast(dict[str, JsonValue], decoded)


def validate_mcp_input_schema(value: Mapping[str, object]) -> dict[str, JsonValue]:
    """校验服务端给出的一份JSON Schema，返回可以安全交给校验器的规范副本。

    要求：根类型是object；方言是2020-12或没有声明（任何层级的`$schema`都如此）；字节数、嵌套
    深度与节点数在上限之内；不含`pattern`、`patternProperties`与`$id`关键字，`$ref`与
    `$dynamicRef`只能指向文档内部的Schema；符合2020-12的元Schema。参数或定义的名字恰好叫
    `pattern`等不算关键字。Tool的输出Schema也用它校验。

    流程：往返成规范JSON；检查字节上限；检查根类型与方言；遍历整棵树检查深度与节点数；按Schema
    结构检查被拒绝的关键字；最后按2020-12元Schema校验。任何一步失败都以同一错误码抛出。

    Args:
        value: 服务端给出的JSON Schema（输入或输出Schema）。

    Returns:
        规范化后的Schema副本。

    Raises:
        KernelError: `mcp_tool_schema_invalid`。
    """
    schema = canonical_json_object(value, error_code="mcp_tool_schema_invalid")
    encoded = _json_bytes(schema, "mcp_tool_schema_invalid")
    if len(encoded) > MAX_MCP_SCHEMA_BYTES:
        raise KernelError("mcp_tool_schema_invalid", "MCP Tool Schema超过字节上限")
    if schema.get("type") != "object":
        raise KernelError("mcp_tool_schema_invalid", "MCP Tool输入Schema根必须是object")
    _validate_json_tree(
        schema,
        max_depth=MAX_MCP_SCHEMA_DEPTH,
        max_nodes=MAX_MCP_SCHEMA_NODES,
        error_code="mcp_tool_schema_invalid",
    )
    _validate_schema_keywords(schema)
    try:
        Draft202012Validator.check_schema(schema, format_checker=_NO_FORMAT_CHECKS)
    except SchemaError:
        raise KernelError(
            "mcp_tool_schema_invalid", "MCP Tool Schema不符合JSON Schema 2020-12"
        ) from None
    except Exception:
        # 元Schema校验器自身出错（例如递归过深）同样按Schema不合规处理，不把内部异常传出去。
        raise KernelError("mcp_tool_schema_invalid", "MCP Tool Schema无法按元Schema检查") from None
    return schema


def _schema_validator(schema: dict[str, JsonValue]) -> Draft202012Validator:
    """为一份已通过`validate_mcp_input_schema`的Schema创建校验器；它不读取任何外部资源。

    Args:
        schema: 已校验的规范Schema。

    Returns:
        使用空资源表的2020-12校验器：解析不到的引用报错，不联网也不读文件。
    """
    return Draft202012Validator(schema, registry=_NO_EXTERNAL_RESOURCES)


def validate_mcp_arguments(
    schema: Mapping[str, object], arguments: Mapping[str, object]
) -> McpToolArguments:
    """按固定MCP输入Schema校验并规范化参数。

    流程：重新校验Schema；把参数往返成规范JSON对象；检查字节、深度与节点数上限；按Schema校验，
    只要有一处不符就拒绝。

    Args:
        schema: 目录中捕获的Tool输入Schema。
        arguments: 模型给出的参数。

    Returns:
        规范化后的参数，包成`McpToolArguments`。

    Raises:
        KernelError: `tool_invalid_arguments`（参数不是规范JSON对象、超过大小或复杂度上限，或
            不符合Schema）、`mcp_tool_schema_invalid`（Schema本身不合规）。
    """
    checked_schema = validate_mcp_input_schema(schema)
    checked_arguments = canonical_json_object(arguments, error_code="tool_invalid_arguments")
    if len(_json_bytes(checked_arguments, "tool_invalid_arguments")) > MAX_MCP_ARGUMENT_BYTES:
        raise KernelError("tool_invalid_arguments", "MCP Tool参数超过字节上限")
    _validate_json_tree(
        checked_arguments,
        max_depth=MAX_MCP_ARGUMENT_DEPTH,
        max_nodes=MAX_MCP_ARGUMENT_NODES,
        error_code="tool_invalid_arguments",
    )
    try:
        error = next(_schema_validator(checked_schema).iter_errors(checked_arguments), None)
    except Exception:
        raise KernelError("tool_invalid_arguments", "MCP Tool参数验证失败") from None
    if error is not None:
        raise KernelError("tool_invalid_arguments", "MCP Tool参数不符合捕获Schema")
    return McpToolArguments(checked_arguments)


def validate_mcp_structured_output(
    schema: Mapping[str, object], value: object
) -> dict[str, JsonValue]:
    """按Tool的输出Schema校验结构化结果，返回限界后的结果对象。

    Args:
        schema: 目录中捕获的Tool输出Schema。
        value: 服务端返回的`structured_content`；没有结构化结果时为`None`，会以
            `mcp_result_schema_invalid`拒绝。

    Returns:
        限界并往返后的结果对象。

    Raises:
        KernelError: `mcp_result_schema_invalid`（不是对象或不符合Schema）、`mcp_result_invalid`、
            `mcp_result_too_large`、`mcp_tool_schema_invalid`。
    """
    checked_schema = validate_mcp_input_schema(schema)
    checked_value = bounded_mcp_output(value)
    if not isinstance(checked_value, dict):
        raise KernelError("mcp_result_schema_invalid", "MCP Tool结构化结果必须是JSON对象")
    try:
        error = next(_schema_validator(checked_schema).iter_errors(checked_value), None)
    except Exception:
        raise KernelError("mcp_result_schema_invalid", "MCP Tool结果Schema验证失败") from None
    if error is not None:
        raise KernelError("mcp_result_schema_invalid", "MCP Tool结果不符合捕获Schema")
    return checked_value


def bounded_mcp_output(value: object) -> JsonValue:
    """确认值是规范JSON且在字节数、深度与节点数的上限之内，返回往返后的副本。

    Args:
        value: 服务端返回的数据（调用结果、能力对象等），不可信。

    Returns:
        往返后的JSON值副本。

    Raises:
        KernelError: `mcp_result_too_large`（超过字节上限）、`mcp_result_invalid`。
    """
    try:
        encoded = _json_bytes(value, "mcp_result_invalid")
        if len(encoded) > MAX_MCP_OUTPUT_BYTES:
            raise KernelError("mcp_result_too_large", "MCP Tool结果超过字节上限")
        decoded = json.loads(encoded)
    except KernelError:
        raise
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise KernelError("mcp_result_invalid", "MCP Tool结果不是规范JSON") from None
    _validate_json_tree(
        decoded,
        max_depth=MAX_MCP_ARGUMENT_DEPTH,
        max_nodes=MAX_MCP_ARGUMENT_NODES,
        error_code="mcp_result_invalid",
    )
    return cast(JsonValue, decoded)


def _json_bytes(value: object, error_code: str) -> bytes:
    """值的规范JSON字节（键排序、紧凑分隔符、不含NaN）；无法序列化时按`error_code`失败。

    Args:
        value: 待序列化的值。
        error_code: 失败时使用的错误码。

    Returns:
        UTF-8编码的规范JSON字节。

    Raises:
        KernelError: 值含NaN、无穷、非JSON类型或嵌套过深时，以`error_code`抛出。
    """
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise KernelError(error_code, "MCP数据不是规范JSON") from None


def _validate_json_tree(
    value: object,
    *,
    max_depth: int,
    max_nodes: int,
    error_code: str,
) -> None:
    """用显式栈遍历JSON树，限制节点数、深度以及键与字符串的UTF-8字节数。

    显式栈代替递归，任意深的输入都不会触发`RecursionError`；节点数或深度一超过上限就停止遍历。

    Args:
        value: 已往返成规范JSON的值。
        max_depth: 允许的最大嵌套深度；根节点的深度为0。
        max_nodes: 允许的最大节点数，对象、数组与标量各算一个节点。
        error_code: 任何一项检查失败时`KernelError`使用的错误码。

    Raises:
        KernelError: `error_code`；节点数或深度超限、对象键不是字符串或超过
            `_MAX_KEY_BYTES`字节、字符串超过`_MAX_STRING_BYTES`字节。
    """
    # 待访问的（节点，深度）；已访问的节点个数与`max_nodes`比较。
    stack: list[tuple[object, int]] = [(value, 0)]
    visited_count = 0
    while stack:
        current, depth = stack.pop()
        visited_count += 1
        if visited_count > max_nodes or depth > max_depth:
            raise KernelError(error_code, "MCP JSON结构超过复杂度上限")
        if isinstance(current, dict):
            for key, child in current.items():
                if type(key) is not str or len(key.encode("utf-8")) > _MAX_KEY_BYTES:
                    raise KernelError(error_code, "MCP JSON对象键无效")
                stack.append((child, depth + 1))
        elif isinstance(current, list):
            stack.extend((child, depth + 1) for child in current)
        elif isinstance(current, str) and len(current.encode("utf-8")) > _MAX_STRING_BYTES:
            raise KernelError(error_code, "MCP JSON字符串超过字节上限")


def _validate_schema_keywords(schema: dict[str, JsonValue]) -> None:
    """按Schema的结构遍历，拒绝被禁止的关键字，以及把名字表当作Schema来解释的引用。

    Schema对象的键是关键字，逐个按`_validate_schema_keyword`检查。名字表（`_opens_name_table`）的
    键是参数名或定义名，不是关键字：名叫`pattern`或`$id`的参数是合法的，它的值仍是Schema，照常
    检查。默认值、枚举值和未知关键字的值不是名字表，其中的键一律按关键字检查。

    调用前`schema`已通过`_validate_json_tree`，深度与节点数在上限之内。

    Args:
        schema: 已往返成规范JSON的Schema文档。

    Raises:
        KernelError: `mcp_tool_schema_invalid`；出现被拒绝的关键字，或引用指向名字表。
    """
    # 待访问的（节点，节点是不是名字表）。
    stack: list[tuple[object, bool]] = [(schema, False)]
    while stack:
        current, is_name_table = stack.pop()
        if isinstance(current, list):
            stack.extend((child, False) for child in current)
        elif isinstance(current, dict):
            for key, child in current.items():
                if not is_name_table:
                    _validate_schema_keyword(key, child, "mcp_tool_schema_invalid")
                    _validate_reference_target(schema, key, child)
                stack.append((child, _opens_name_table(is_name_table, key)))


def _opens_name_table(parent_is_name_table: bool, key: str) -> bool:
    """Schema对象里键为`key`的成员是不是名字表：键是`_NAME_TABLE_KEYWORDS`之一即是。

    名字表里的键是名字，所以名字表的成员（即使名字恰好叫`properties`）是Schema而不是名字表。
    只有对象才有键可当名字：成员写成数组时，数组里的元素仍按Schema检查。

    Args:
        parent_is_name_table: 成员所在的对象是不是名字表。
        key: 成员在所在对象里的键。

    Returns:
        成员的键应当被当作名字时为True。
    """
    return not parent_is_name_table and key in _NAME_TABLE_KEYWORDS


def _validate_reference_target(schema: dict[str, JsonValue], keyword: str, value: object) -> None:
    """拒绝指向名字表的JSON指针引用。

    名字表里的键不按关键字检查。校验器解析`#/properties`这样的引用时，会把整个名字表当作一份
    Schema，表里名叫`pattern`的键就成了正则关键字；所以引用的目标不能是名字表。

    Args:
        schema: 引用所在的整份Schema文档。
        keyword: Schema对象成员的键。
        value: 成员的值；只在`keyword`是引用关键字且值是`#/`开头的字符串时检查。

    Raises:
        KernelError: `mcp_tool_schema_invalid`；引用指向名字表。
    """
    if keyword not in _REFERENCE_KEYWORDS or type(value) is not str or not value.startswith("#/"):
        return
    if _pointer_reaches_name_table(schema, value[1:]):
        raise KernelError("mcp_tool_schema_invalid", "MCP Tool Schema不得把名字表当作Schema引用")


def _pointer_reaches_name_table(schema: dict[str, JsonValue], pointer: str) -> bool:
    """JSON指针`pointer`在`schema`里指向的位置是不是名字表。

    逐段解析的方式与校验器使用的`referencing`库一致：先整体做百分号解码；数组按整数下标取元素
    （接受负数下标）；对象的键把`~1`、`~0`还原成`/`、`~`。

    Args:
        schema: 整份Schema文档。
        pointer: 以`/`开头的JSON指针（引用里`#`之后的部分）。

    Returns:
        指向名字表时为True；指向Schema或解析不到任何位置时为False（解析不到的引用留给参数校验
        阶段按`tool_invalid_arguments`报告）。
    """
    current: object = schema
    is_name_table = False
    for segment in unquote(pointer[1:]).split("/"):
        if isinstance(current, list):
            try:
                current, is_name_table = current[int(segment)], False
            except (ValueError, IndexError):
                return False
        elif isinstance(current, dict):
            key = segment.replace("~1", "/").replace("~0", "~")
            if key not in current:
                return False
            is_name_table = _opens_name_table(is_name_table, key)
            current = current[key]
        else:
            return False
    return is_name_table


def _validate_schema_keyword(keyword: str, value: object, error_code: str) -> None:
    """拒绝会让JSON Schema校验器执行外来正则或读取文档之外资源的关键字。

    - `$schema`：只接受2020-12。校验器按每个子Schema自己声明的方言解释它，旧方言的`dependencies`、
      `id`、`extends`等关键字不在这里的检查之内，会绕过下面几条。
    - `pattern`与`patternProperties`：校验器会执行服务端给出的正则表达式，运行时间没有上限。
    - `$id`：它改变`$ref`的解析基址，即使`$ref`以`#`开头，也会解析到文档之外的资源。
    - `$ref`与`$dynamicRef`：只接受以`#`开头的字符串，即只引用同一份Schema内部的位置；校验器
      遇到其他形式的引用会去读取文档之外的资源。

    只对Schema对象的键调用；名字表里的键（参数名、定义名）不是关键字，由调用方跳过。

    Args:
        keyword: Schema对象成员的键。
        value: Schema对象成员的值。
        error_code: 失败时使用的错误码。

    Raises:
        KernelError: `error_code`；关键字属于上面几种被拒绝的情况。
    """
    if keyword == "$schema" and (type(value) is not str or value not in _DRAFT_2020_12):
        raise KernelError(error_code, "MCP Tool Schema方言不受支持")
    if keyword in _UNBOUNDED_REGEX_KEYWORDS:
        raise KernelError(error_code, "MCP Tool Schema包含未受支持的正则关键字")
    if keyword == "$id":
        raise KernelError(error_code, "MCP Tool Schema不得改变引用基址")
    if keyword in _REFERENCE_KEYWORDS and (type(value) is not str or not value.startswith("#")):
        raise KernelError(error_code, "MCP Tool Schema不得引用外部资源")
