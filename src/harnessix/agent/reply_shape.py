"""无工具调用回复的形态判定：只看正文，区分答复与几类不是答复的文本。

职责：去掉模型误写的线上文本外壳；把正文归为答复、空回复、宿主记录、写成文本的工具调用或没写完的
结构化片段；判断正文是否宣布还要继续。供完成守卫（completion_guard）决定是否补发提示。

非职责：不读Turn状态，不决定是否补发，也不解析、修复或执行正文里的工具调用。宿主只执行Provider
工具调用通道交来的调用：正文可能只是引用了工具输出或文件内容，且没有调用身份、目录校验与审批。
"""

from __future__ import annotations

import json
import re
from typing import Literal

# 无工具调用回复的正文形态（`reply_shape`的返回值）：`answer`是答复；`empty`只有空白；
# `host_record`照抄了宿主记录或整条回复是一个JSON对象；`call_as_text`把工具调用写成了正文；
# `cut_off`是被截断或写坏的结构化片段。`completion_guard`按形态选择补发的提示。
ReplyShape = Literal["answer", "empty", "host_record", "call_as_text", "cut_off"]

# 宿主写进模型历史的记录：上下文摘要（v1 JSON的schema、v2说明头）与被替换回复的占位。照抄不是答复。
HOST_RECORD_MARKERS = (
    "harnessix.compaction-summary",
    "[Host summary of earlier history",
    "[Harnessix host placeholder",
)

# 模型手写的JSON常在字符串里带原始换行；宽松解码只放行控制字符，结构仍须完整。
_DECODER = json.JSONDecoder(strict=False)
# 包住整段正文的Markdown代码围栏的开头：三个反引号、可选的语言标记（字母、数字、下划线、
# 短横线）、可选的空格或制表符，然后换行。
_FENCE_OPENING = re.compile(r"```[\w-]*[ \t]*\n")
# 以带引号的键开头的对象（可在数组内）是JSON记录或工具调用的开头，自然语言不这样起头。
_RECORD_OPENING = re.compile(r"""\[?\s*\{\s*["'](?:[^"'\\\n]|\\.)*["']\s*:""")
# 对话模板的工具调用标记出现在行首，说明模型把调用写进了正文；行内提及（如反引号里）不算。
_CALL_MARKUP = re.compile(
    r"^[ \t]*(?:<\|?(?:tool_calls?|function_calls?|tool_use|invoke\b|function=)|\[TOOL_CALLS\])",
    re.MULTILINE | re.IGNORECASE,
)
# 线上格式中表示工具调用的内容块`type`取值；内容块的`type`是其中之一即视为工具调用。
_CALL_BLOCK_TYPES = ("tool_use", "tool_call", "function_call", "function")
# 工具调用内容块里承载参数的键；内容块同时有字符串`name`和其中任一键即视为工具调用。
_CALL_ARGUMENT_KEYS = ("arguments", "parameters", "input")
# 外壳套外壳的层数上限；超过后按最后一层的原文判定。
_MAX_ENVELOPE_DEPTH = 3

# 宣布下一步的开头（英文与中文，小写比较）。
_CONTINUATION_OPENINGS = (
    "next step",
    "next,",
    "next i",
    "let me",
    "let's",
    "i'll",
    "i will",
    "i need to",
    "now i",
    "now let",
    "下一步",
    "接下来",
    "让我",
    "我将",
    "我先",
    "我需要",
    "现在我",
)
# 结尾句里的第一人称继续意图。结尾句常是给用户的建议或客套（“Let me know…”“Next steps: …”），
# 所以只认说话人自己要做的事，不认泛指的“next step”。
_CLOSING_INTENT = re.compile(
    r"\b(?:my next step|next,? i\b|let me(?! know)|let's|i'll|i will|i(?: a|')m going to"
    r"|i (?:(?:just|still|now|first|also|only) )*need\b)"
    r"|让我|我将|我先|我需要|接下来我|下一步我",
    re.IGNORECASE,
)
# 切分句子的位置：半角或全角句末标点（`.`、`!`、`?`、`。`、`！`、`？`）之后的空白，或一个及以上
# 换行；`_closing_sentence`用它取出结尾句。
_SENTENCE_BREAK = re.compile(r"(?<=[.!?。！？])\s+|\n+")
# 首句里把前后两个分句隔开的破折号（中文破折号，或两侧带空格的短横与长横）。
_CLAUSE_DASH = re.compile(r"——|\s[—–-]\s")


def reply_text(reply: str) -> str:
    """去掉线上文本外壳后的正文；外壳里带着工具调用、或回复不是外壳时原样返回。

    模型偶尔把答复包成内容块JSON（{"type":"text","text":…}）或整条消息外壳。壳里只有文本时没有
    任何动作被漏掉，判定应针对壳内正文；持久化的回复不变。

    流程（至多`_MAX_ENVELOPE_DEPTH`层，每层一次）：
    1. 去掉首尾空白与包住整段的代码围栏，解析开头的完整JSON容器；解析失败或JSON之后还有其他
       文本时，返回本层文本；
    2. 把JSON拆成线上外壳（`_wire_parts`）；不是外壳，或外壳里含工具调用时，返回本层文本；
    3. 否则以壳内文本块拼接的正文作为下一层继续。
    达到层数上限后返回最后一层的文本，即使它仍是外壳。

    Args:
        reply: 模型本步的完整回复正文。

    Returns:
        去壳后的正文；`reply`不是只含文本的外壳时返回`reply`本身（未去空白）。
    """
    text = reply
    for _ in range(_MAX_ENVELOPE_DEPTH):
        decoded = _leading_json(_unfenced(text.strip()))
        if decoded is None or decoded[1]:
            return text
        parts = _wire_parts(decoded[0])
        if parts is None or parts[1]:
            return text
        text = parts[0]
    return text


def reply_shape(text: str) -> ReplyShape:
    """正文的形态；text应先经reply_text去壳。

    - empty：只有空白；
    - host_record：照抄宿主记录，或整条回复是一个JSON对象；
    - call_as_text：整条回复是带工具调用的线上外壳，或行首调用标记后跟着完整JSON；
    - cut_off：以JSON记录开头却无法解析，或调用标记后没有完整JSON（被截断或写坏）；
    - answer：其余，包括以JSON开头、后面还有说明文字的正文。

    判定顺序：先判空白；再判是否含`HOST_RECORD_MARKERS`中的任一标记；再找行首工具调用标记，
    找到时只看标记之后的文本（`_marked_up_call_shape`）；最后去掉代码围栏，按开头是否为JSON
    容器判定。整条回复是一个不含工具调用的JSON数组时归为`answer`。

    Args:
        text: 去壳后的正文（`reply_text`的结果）。

    Returns:
        正文形态，取值见`ReplyShape`。
    """
    stripped = text.strip()
    if not stripped:
        return "empty"
    if any(marker in stripped for marker in HOST_RECORD_MARKERS):
        return "host_record"
    markup = _CALL_MARKUP.search(stripped)
    if markup is not None:
        return _marked_up_call_shape(stripped[markup.end() :])
    body = _unfenced(stripped)
    if not body.startswith(("{", "[")):
        return "answer"
    decoded = _leading_json(body)
    if decoded is None:
        return "cut_off" if _RECORD_OPENING.match(body) else "answer"
    value, rest = decoded
    if rest:
        return "answer"
    parts = _wire_parts(value)
    if parts is not None and parts[1]:
        return "call_as_text"
    return "host_record" if isinstance(value, dict) else "answer"


def announces_next_step(text: str) -> bool:
    """判断正文是否宣布还要继续：开头或结尾句说了自己的下一步，或以冒号结尾；后面本应跟着工具调用。

    完整模式（`full`）的完成守卫使用本函数。比较前把弯撇号（`’`）换成直撇号，使“I’ll”与“I'll”
    同样匹配。开头的判定见`_opens_with_a_step`；结尾句（`_closing_sentence`）只认
    `_CLOSING_INTENT`里第一人称的继续意图，“Let me know…”与泛指的“next step”不算。

    Args:
        text: 去壳后的正文。

    Returns:
        开头或以冒号结尾表明下一步，或结尾句含第一人称继续意图时为True；否则为False。
    """
    stripped = text.strip().replace("’", "'")
    return (
        _opens_with_a_step(stripped)
        or _CLOSING_INTENT.search(_closing_sentence(stripped)) is not None
    )


def leaves_a_step_undone(text: str) -> bool:
    """交互模式：回复宣布了下一步却没有任何动作。

    只认开头的说法与结尾的冒号，另认首句破折号之后以宣布的说法开头的分句
    （“No existing files — I'll build …”）；结尾句的意图不认，给用户的答复常以建议收尾。
    以问号结尾的回复是在等用户回答，不算。

    交互模式（`interactive`，ADR 0147）的完成守卫使用本函数。首句指正文的第一行；破折号之后的
    每个分句去掉首尾空白、转小写后与`_CONTINUATION_OPENINGS`比较开头。

    Args:
        text: 去壳后的正文。

    Returns:
        正文为空或以半角、全角问号结尾时为False；开头或结尾冒号表明下一步，或首行破折号之后
        有分句以宣布的说法开头时为True；否则为False。
    """
    stripped = text.strip().replace("’", "'")
    if not stripped or stripped.endswith(("?", "？")):
        return False
    later_clauses = _CLAUSE_DASH.split(stripped.splitlines()[0])[1:]
    return _opens_with_a_step(stripped) or any(
        clause.strip().lower().startswith(_CONTINUATION_OPENINGS) for clause in later_clauses
    )


def _opens_with_a_step(stripped: str) -> bool:
    """判断正文开头宣布了下一步，或正文以冒号结尾。

    Args:
        stripped: 去掉首尾空白、已把弯撇号换成直撇号的正文。

    Returns:
        去掉开头的Markdown标记字符（`*`、`#`、`>`、`-`、`_`、反引号、空格）并转小写后以
        `_CONTINUATION_OPENINGS`中的任一说法开头，或原文以半角、全角冒号结尾时为True。
    """
    # 去掉行首Markdown标记（如“**Next step:**”）后再比较开头。
    opening = stripped.lstrip("*#>-_` ").lower()
    return opening.startswith(_CONTINUATION_OPENINGS) or stripped.endswith((":", "："))


def _closing_sentence(text: str) -> str:
    """取出正文的最后一句。

    Args:
        text: 去掉首尾空白的正文。

    Returns:
        按`_SENTENCE_BREAK`切分后最后一个非空白片段；正文没有非空白内容时为空字符串。
    """
    sentences = [part for part in _SENTENCE_BREAK.split(text) if part.strip()]
    return sentences[-1] if sentences else ""


def _unfenced(stripped: str) -> str:
    """去掉包住整段正文的Markdown代码围栏；没有围栏时原样返回，缺少收尾围栏说明正文被截断。

    Args:
        stripped: 已去掉首尾空白的正文。

    Returns:
        正文以围栏开头时，返回去掉开头围栏、去掉末尾“```”（存在时）并去掉首尾空白的内容；
        缺少收尾围栏时仍返回开头围栏之后的全部内容，交给后续判定识别截断。正文不以围栏开头时
        原样返回。
    """
    opening = _FENCE_OPENING.match(stripped)
    if opening is None:
        return stripped
    return stripped[opening.end() :].removesuffix("```").strip()


def _leading_json(text: str) -> tuple[object, str] | None:
    """解析正文开头的完整JSON对象或数组，并返回其后的剩余文本。

    使用宽松解码器`_DECODER`：字符串里的原始控制字符（例如换行）不算错误，结构仍须完整。

    Args:
        text: 待解析的正文；只有以`{`或`[`开头时才尝试解析。

    Returns:
        `(解析出的值, 去掉首尾空白的剩余文本)`；开头不是`{`或`[`、JSON不完整或写坏、嵌套过深
        （`RecursionError`）时为None。
    """
    if not text.startswith(("{", "[")):
        return None
    try:
        value, end = _DECODER.raw_decode(text)
    except (ValueError, RecursionError):
        return None
    return value, text[end:].strip()


def _marked_up_call_shape(after_markup: str) -> ReplyShape:
    """调用标记之后跟着完整JSON对象，即是写成文本的调用；否则调用没有写完或写坏了。

    Args:
        after_markup: 正文中第一个行首工具调用标记之后的全部文本。

    Returns:
        从其中第一个`{`起能解析出完整JSON容器时为`call_as_text`；没有`{`或解析失败时为
        `cut_off`。
    """
    start = after_markup.find("{")
    complete = start != -1 and _leading_json(after_markup[start:]) is not None
    return "call_as_text" if complete else "cut_off"


def _wire_parts(value: object) -> tuple[str, bool] | None:
    """把线上外壳拆成（壳内文本，是否含工具调用）；value不是内容块、内容块数组或消息外壳时为None。

    外壳里的每个内容块必须是工具调用（`_is_call`）或文本块（`_block_text`）；出现其他块时整个值
    不算外壳。

    Args:
        value: 从正文开头解析出的JSON值。

    Returns:
        `(各文本块按原顺序直接拼接的正文, 是否至少有一个工具调用块)`；`value`不是外壳或含无法
        识别的块时为None。
    """
    blocks = _content_blocks(value)
    if blocks is None:
        return None
    texts: list[str] = []
    has_call = False
    for block in blocks:
        if _is_call(block):
            has_call = True
            continue
        text = _block_text(block)
        if text is None:
            return None
        texts.append(text)
    return "".join(texts), has_call


def _content_blocks(value: object) -> list[dict[str, object]] | None:
    """取出线上外壳中的内容块列表：单个内容块、内容块数组，或消息外壳content数组里的内容块。

    Args:
        value: 从正文开头解析出的JSON值。

    Returns:
        `value`是对象且`content`不是列表时，返回只含`value`本身的列表（单个内容块或正文是字符串
        的消息）；`value`是对象且`content`是列表时，取该列表；列表非空且元素全是对象时返回该
        列表。其他形状（空列表、含非对象元素、标量）为None。
    """
    if isinstance(value, dict):
        content = value.get("content")
        if not isinstance(content, list):
            return [value]
        value = content
    if isinstance(value, list) and value and all(isinstance(entry, dict) for entry in value):
        return value
    return None


def _is_call(block: dict[str, object]) -> bool:
    """判断一个内容块是否是工具调用的线上形状。

    工具调用的线上形状：调用类型标记、name加参数、function对象或非空tool_calls数组。

    Args:
        block: 线上外壳中的一个内容块。

    Returns:
        满足任一条件时为True：`type`属于`_CALL_BLOCK_TYPES`；`name`是字符串且带有
        `_CALL_ARGUMENT_KEYS`中的任一键；`function`是带字符串`name`的对象；`tool_calls`是非空
        列表。否则为False。
    """
    function = block.get("function")
    return (
        block.get("type") in _CALL_BLOCK_TYPES
        or (isinstance(block.get("name"), str) and any(k in block for k in _CALL_ARGUMENT_KEYS))
        or (isinstance(function, dict) and isinstance(function.get("name"), str))
        or (isinstance(block.get("tool_calls"), list) and bool(block["tool_calls"]))
    )


def _block_text(block: dict[str, object]) -> str | None:
    """取出文本内容块的text，或只带字符串正文的助手消息的content；其他块为None。

    Args:
        block: 线上外壳中的一个内容块，已确认不是工具调用。

    Returns:
        `type`为`text`时取`text`，`role`为`assistant`时取`content`；取到的值是字符串时返回它，
        其他情况（其他块类型、值不是字符串）为None。
    """
    if block.get("type") == "text":
        text = block.get("text")
    elif block.get("role") == "assistant":
        text = block.get("content")
    else:
        text = None
    return text if isinstance(text, str) else None
