"""严格JSON解析：拒绝重复键与非有限数值；工具参数可以选择先做保意图的修复。"""

from __future__ import annotations

import json

from pydantic import JsonValue

from harnessix.models._bounded_http import InvalidWireData


def _object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    """`json.loads`的`object_pairs_hook`：按出现顺序组装对象，遇到重复键即拒绝。

    Args:
        pairs: 一个JSON对象的键值对，按文本顺序。

    Returns:
        组装好的对象。

    Raises:
        InvalidWireData: 同一对象里出现重复键。
    """
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidWireData("工具参数含重复 JSON key")
        result[key] = value
    return result


def _non_finite(value: str) -> None:
    """`json.loads`的`parse_constant`：遇到`NaN`、`Infinity`或`-Infinity`即拒绝。

    Args:
        value: 解析器遇到的常量文本。

    Raises:
        InvalidWireData: 总是抛出。
    """
    raise InvalidWireData("工具参数含非有限数值")


def strict_json(value: str | bytes, *, control_characters: bool = False) -> JsonValue:
    """严格解析JSON：重复键与NaN/Infinity被拒绝；默认也拒绝字符串内的原始控制字符。

    解析后再以`allow_nan=False`序列化一次，确认结果里没有非有限浮点数（例如超出范围的`1e999`
    解析成的无穷大）。

    Args:
        value: JSON文本；字节时按`json.loads`的规则检测编码。
        control_characters: 为真时允许字符串内出现原始控制字符（只用于参数修复）。

    Returns:
        解析出的JSON值。

    Raises:
        ValueError: 不是合法JSON；重复键或非有限数值时是其子类InvalidWireData。
    """
    result: JsonValue = json.loads(
        value,
        object_pairs_hook=_object,
        parse_constant=_non_finite,
        strict=not control_characters,
    )
    json.dumps(result, allow_nan=False)
    return result


def json_object_or_none(value: str, *, repair: bool = False) -> dict[str, JsonValue] | None:
    """工具参数须是JSON对象；不是时返回None，调用方只拒绝这一次调用（无效果）。

    一次畸形输出不使整个响应失败，模型在原预算内重发；repair只决定是否先尝试保意图的修复。

    Args:
        value: 模型给出的参数文本。
        repair: 为真时严格解析失败后再尝试`repaired_json_object`。

    Returns:
        参数对象；文本不是JSON、或是JSON但不是对象、或修复后仍不是对象时为None。
    """
    try:
        result = strict_json(value)
    except ValueError:
        return repaired_json_object(value) if repair else None
    return result if isinstance(result, dict) else None


# JSON允许跟在反斜杠后面的字符；其他字符前的反斜杠是非法转义。
_JSON_ESCAPES = frozenset('"\\/bfnrtu')


def _escape_stray_backslashes(text: str) -> str:
    """合法转义原样保留；其他字符前的反斜杠按字面量转义（模型写出的正则、路径等）。

    从左到右扫描：反斜杠后面是`_JSON_ESCAPES`里的字符时两个字符原样保留并跳过；否则把这个反斜杠
    写成`\\\\`（文本末尾的单个反斜杠同样处理）。`\\u`后面是否真有四位十六进制数不检查。

    Args:
        text: 参数文本。

    Returns:
        修正了非法反斜杠的文本；没有非法反斜杠时与输入相同。
    """
    out: list[str] = []
    index = 0
    while index < len(text):
        character = text[index]
        if character == "\\":
            following = text[index + 1 : index + 2]
            if following and following in _JSON_ESCAPES:
                out.append(text[index : index + 2])
                index += 2
                continue
            out.append("\\\\")
        else:
            out.append(character)
        index += 1
    return "".join(out)


def repaired_json_object(value: str) -> dict[str, JsonValue] | None:
    """仅修复两类唯一、保意图的错误：字符串内的原始控制字符与非法反斜杠转义。

    截断、括号不配、重复键或非有限数值不修复，返回None交由原严格路径拒绝。

    依次尝试两个候选：原文、修正了非法反斜杠的原文；两者都允许字符串内的原始控制字符。第一个能
    解析的候选决定结果。

    Args:
        value: 严格解析失败的参数文本。

    Returns:
        修复后的参数对象；两个候选都不能解析，或第一个能解析的候选不是对象时为None。
    """
    for candidate in (value, _escape_stray_backslashes(value)):
        try:
            result = strict_json(candidate, control_characters=True)
        except ValueError:
            continue
        return result if isinstance(result, dict) else None
    return None
