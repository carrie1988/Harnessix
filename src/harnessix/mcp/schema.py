"""MCP工具接入：规范化并校验外部JSON Schema参数。

服务端给出的Schema、模型给出的参数、服务端返回的结果都是不可信输入。这里把它们往返成规范JSON，
限制字节数、嵌套深度与节点数，并只接受不会让校验器执行外来正则或解析外部引用的Schema，然后才
交给JSON Schema校验器。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import cast

from jsonschema import Draft202012Validator, SchemaError
from pydantic import ConfigDict, JsonValue, RootModel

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
# 接受的`$schema`取值；Schema没有声明方言时同样按2020-12处理。
_DRAFT_2020_12 = frozenset(
    {
        "https://json-schema.org/draft/2020-12/schema",
        "https://json-schema.org/draft/2020-12/schema#",
    }
)
# 会让校验器执行服务端所给正则表达式的关键字；出现在Schema的任何层级都拒绝。
_UNBOUNDED_REGEX_KEYWORDS = frozenset({"pattern", "patternProperties"})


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

    要求：根类型是object；方言是2020-12或没有声明；字节数、嵌套深度与节点数在上限之内；不含
    `pattern`、`patternProperties`与`$id`，`$ref`只能指向文档内部；符合2020-12的元Schema。
    Tool的输出Schema也用它校验。

    流程：往返成规范JSON；检查字节上限；检查根类型与方言；遍历整棵树检查深度、节点数与被拒绝的
    关键字；最后按2020-12元Schema校验。任何一步失败都以同一错误码抛出。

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
    dialect = schema.get("$schema")
    if dialect is not None and dialect not in _DRAFT_2020_12:
        raise KernelError("mcp_tool_schema_invalid", "MCP Tool Schema方言不受支持")
    _validate_json_tree(
        schema,
        max_depth=MAX_MCP_SCHEMA_DEPTH,
        max_nodes=MAX_MCP_SCHEMA_NODES,
        error_code="mcp_tool_schema_invalid",
        inspect_schema=True,
    )
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise KernelError(
            "mcp_tool_schema_invalid", "MCP Tool Schema不符合JSON Schema 2020-12"
        ) from None
    return schema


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
        inspect_schema=False,
    )
    try:
        error = next(Draft202012Validator(checked_schema).iter_errors(checked_arguments), None)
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
        error = next(Draft202012Validator(checked_schema).iter_errors(checked_value), None)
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
        inspect_schema=False,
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
    inspect_schema: bool,
) -> None:
    """用显式栈遍历JSON树，限制节点数、深度以及键与字符串的UTF-8字节数。

    显式栈代替递归，任意深的输入都不会触发`RecursionError`；节点数或深度一超过上限就停止遍历。
    `inspect_schema`为True时把`value`当作JSON Schema，另外按`_validate_schema_keyword`拒绝
    正则关键字、`$id`与指向文档之外的`$ref`。

    Args:
        value: 已往返成规范JSON的值。
        max_depth: 允许的最大嵌套深度；根节点的深度为0。
        max_nodes: 允许的最大节点数，对象、数组与标量各算一个节点。
        error_code: 任何一项检查失败时`KernelError`使用的错误码。
        inspect_schema: 是否同时检查JSON Schema关键字。

    Raises:
        KernelError: `error_code`；节点数或深度超限、对象键不是字符串或超过
            `_MAX_KEY_BYTES`字节、字符串超过`_MAX_STRING_BYTES`字节，或Schema使用了被拒绝的关键字。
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
                _validate_object_member(
                    key, child, error_code=error_code, inspect_schema=inspect_schema
                )
                stack.append((child, depth + 1))
        elif isinstance(current, list):
            stack.extend((child, depth + 1) for child in current)
        elif isinstance(current, str) and len(current.encode("utf-8")) > _MAX_STRING_BYTES:
            raise KernelError(error_code, "MCP JSON字符串超过字节上限")


def _validate_object_member(
    key: object, value: object, *, error_code: str, inspect_schema: bool
) -> None:
    """检查对象的一个成员：键必须是不超过`_MAX_KEY_BYTES`字节的字符串；Schema还要检查关键字。

    Args:
        key: 成员的键。
        value: 成员的值；只在检查`$ref`时使用。
        error_code: 失败时使用的错误码。
        inspect_schema: 为真时把成员当作JSON Schema关键字检查。

    Raises:
        KernelError: `error_code`；键无效，或`inspect_schema`为True且关键字被拒绝。
    """
    if type(key) is not str or len(key.encode("utf-8")) > _MAX_KEY_BYTES:
        raise KernelError(error_code, "MCP JSON对象键无效")
    if inspect_schema:
        _validate_schema_keyword(key, value, error_code)


def _validate_schema_keyword(keyword: str, value: object, error_code: str) -> None:
    """拒绝会让JSON Schema校验器执行外来正则或读取文档之外资源的关键字。

    - `pattern`与`patternProperties`：校验器会执行服务端给出的正则表达式，运行时间没有上限。
    - `$id`：它改变`$ref`的解析基址，即使`$ref`以`#`开头，也会解析到文档之外的资源。
    - `$ref`：只接受以`#`开头的字符串，即只引用同一份Schema内部的位置。

    检查在Schema的每一层对象上都执行，并且按键名匹配：这些关键字出现在任何嵌套位置都会被拒绝，
    属性名恰好是`pattern`或`$id`时同样被拒绝。

    Args:
        keyword: 对象成员的键。
        value: 对象成员的值。
        error_code: 失败时使用的错误码。

    Raises:
        KernelError: `error_code`；关键字属于上面三种被拒绝的情况。
    """
    if keyword in _UNBOUNDED_REGEX_KEYWORDS:
        raise KernelError(error_code, "MCP Tool Schema包含未受支持的正则关键字")
    if keyword == "$id":
        raise KernelError(error_code, "MCP Tool Schema不得改变引用基址")
    if keyword == "$ref" and (type(value) is not str or not value.startswith("#")):
        raise KernelError(error_code, "MCP Tool Schema不得引用外部资源")
