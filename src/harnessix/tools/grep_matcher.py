"""共享逐行匹配核心；RE2缺失或漂移时失败关闭，不回退到回溯引擎。

google-re2没有Python 3.15的预编译包（ADR 0159）：3.15起改用regex，
按RE2的语法拒绝回溯引擎才有的写法，并给每行的匹配限时，超时按表达式过于复杂报错。3.14及以下不变。
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from importlib import metadata

from harnessix.domain.errors import KernelError
from harnessix.tools.search_contracts import GrepInput, GrepSnapshotInput, RegexGrepInput
from harnessix.tools.workspace import ReadOperation

# 合同指定的google-re2版本；已安装的版本不同即报tool_regex_unavailable，不用其他版本。
RE2_VERSION = "1.1.20251105"
# 每个RE2表达式编译与匹配可用的内存上限（字节）；超出按表达式无效处理。
RE2_MAX_MEM = 1024 * 1024
# Python 3.15起没有google-re2的预编译包，改用regex（见模块说明）。
USE_RE2 = sys.version_info < (3, 15)
# 合同指定的regex版本，规则同RE2_VERSION。
REGEX_VERSION = "2026.11.9"
# regex是回溯引擎：一行超过这个时间仍未匹配完，按表达式过于复杂停止整次搜索（RE2本身是线性时间）。
REGEX_LINE_TIMEOUT_SECONDS = 0.25
# RE2对计数重复的上限。
RE2_MAX_REPEAT = 1000
# 逐行匹配器：返回一行中首个命中的起始下标，没有命中时为-1。
LineMatcher = Callable[[str], int]


class RegexSearchError(KernelError):
    """仅传播固定错误码及修正建议，不保存表达式或第三方异常。"""


# 写给模型的英文说明；界面按错误码另行展示用户文案（product_ui.tool_summary）。
_INVALID = (
    "query is not a valid RE2 pattern (or needs too much memory to compile). Escape "
    "literal ( ) [ ] { } . * + ? | with a backslash, remove backreferences and "
    "lookaround, or set match_mode=literal to search for the text as written"
)


def execution_contract() -> dict[str, object]:
    """当前解释器所用正则引擎的执行合同：引擎、版本、选项与语义；进入正则grep的Tool版本摘要。

    Returns:
        新建的字典；Python 3.14 及以下描述 google-re2，3.15 起描述 regex（见
        `_regex_execution_contract`）。引擎或任一选项变化都会改变正则 grep 的 Tool 版本。
    """
    if not USE_RE2:
        return _regex_execution_contract()
    return {
        "engine": "google-re2",
        "version": RE2_VERSION,
        "options": {
            "max_mem": RE2_MAX_MEM,
            "log_errors": False,
            "case_sensitive": True,
            "never_capture": True,
        },
        "match_mode": "explicit-regex-or-literal-default-regex",
        "literal_fallback": "regex-with-metacharacters-and-no-match-retries-as-literal",
        "semantics": "RE2.search-first-match-per-line-no-pattern-rewriting",
        "text": "UTF-8-no-normalization-CRLF-stripped-for-matching-only",
        "unsupported": "backreferences-and-lookaround-rejected",
        "compile": "once-per-call-before-file-scan",
        # 官方compile的LRU最多128项；每项RE2预算1 MiB，合计最多128 MiB。
        # 仅使用公开API，不绕过或清理该进程共享缓存。
        "engine_cache_entries": 128,
        "engine_cache_max_mem": 128 * RE2_MAX_MEM,
    }


def _regex_execution_contract() -> dict[str, object]:
    """Python 3.15起regex引擎的执行合同。

    Returns:
        新建的字典：引擎 `regex`、合同版本、`VERSION0` 标志与每行时限，以及与 RE2 版本相同
        含义的匹配、回退与文本处理说明。
    """
    return {
        "engine": "regex",
        "version": REGEX_VERSION,
        "options": {
            "flags": "VERSION0",
            "case_sensitive": True,
            "line_timeout_seconds": REGEX_LINE_TIMEOUT_SECONDS,
        },
        "match_mode": "explicit-regex-or-literal-default-regex",
        "literal_fallback": "regex-with-metacharacters-and-no-match-retries-as-literal",
        "semantics": "RE2-syntax-subset-first-match-per-line-unicode-perl-classes",
        "text": "UTF-8-no-normalization-CRLF-stripped-for-matching-only",
        "unsupported": (
            "backreferences-lookaround-atomic-possessive-recursion-conditionals-comments-"
            "verbose-and-repeats-over-1000-rejected"
        ),
        "compile": "once-per-call-before-file-scan",
        "timeout": "per-line-stops-the-search",
    }


# 正则元字符：查询含其中任一字符、且正则整次无命中时，才按字面量重搜。
_REGEX_METACHARACTERS = frozenset(".^$*+?()[]{}|\\")


def literal_fallback_args(args: GrepInput) -> RegexGrepInput | None:
    """正则模式下查询含元字符时给出同一查询的字面量参数，供完整扫描无命中后重搜；否则为None。

    模型常把含括号、点号的源码片段当字面量查找，按正则解释后静默无命中。

    Args:
        args: 本次 Grep 的输入。

    Returns:
        `match_mode` 改为 `literal` 的输入副本；输入不是正则模式的 `RegexGrepInput`，或查询不含
        `_REGEX_METACHARACTERS` 中的字符时为 None。
    """
    if (
        isinstance(args, RegexGrepInput)
        and args.match_mode == "regex"
        and any(character in _REGEX_METACHARACTERS for character in args.query)
    ):
        return args.model_copy(update={"match_mode": "literal"})
    return None


# 行首、行尾与文本首尾锚点：逐行匹配时每行各算一次，整份文本只算一次，两者结论可能不同。
_LINE_ANCHORS = ("^", "$", "\\A", "\\z")


def whole_text_decides(args: GrepInput) -> bool:
    """整份文本不命中时，能否断定其中任何一行都不命中（快照与正则搜索）。

    字面量查询可以：查询不含控制字符，命中不会跨行。不含上述锚点的正则也可以：RE2没有前后查找，
    一行内的命中在整份文本的同一位置同样成立（单词边界在行首行尾两侧的结论相同）。
    含锚点的正则不能，只能逐行判断。原字面量合同不使用这条捷径，扫描与统计口径保持不变。

    Args:
        args: 本次 Grep 的输入。

    Returns:
        快照或正则 Grep 的字面量查询为 True；正则查询不含 `_LINE_ANCHORS` 中任一写法时为 True；
        原字面量 Grep 与含锚点的正则为 False。
    """
    if not isinstance(args, GrepSnapshotInput):
        return False
    if isinstance(args, RegexGrepInput) and args.match_mode == "regex":
        return not any(anchor in args.query for anchor in _LINE_ANCHORS)
    return True


def build_line_matcher(args: GrepInput, operation: ReadOperation) -> LineMatcher:
    """按Grep输入构建逐行匹配器；表达式在扫描任何文件之前编译一次。

    字面量模式（原grep、快照grep，以及match_mode=literal）用大小写敏感的子串查找；正则模式用
    合同指定版本的RE2（Python 3.15起为regex），引擎缺失或版本不符时失败，不回退到`re`。

    Args:
        args: 本次 Grep 的输入。
        operation: 本次读取的取消与时限；正则模式在编译前后各检查一次。

    Returns:
        逐行匹配器：参数是去掉行尾换行的一行，返回首个命中的起始字符下标，没有命中时为 -1。

    Raises:
        RegexSearchError: `tool_regex_unavailable`（引擎缺失或版本不符）、`tool_regex_invalid`
            （表达式无效或RE2不支持）；regex引擎的匹配器在单行匹配超时时报`tool_regex_timeout`。
        ReadToolError: `timeout`。
        TurnCancelled: 调用方取消。
    """
    if not isinstance(args, RegexGrepInput) or args.match_mode == "literal":
        return lambda line: line.find(args.query)

    operation.checkpoint()
    if not USE_RE2:
        return _regex_line_matcher(args.query, operation)
    unavailable = "RE2引擎不可用；安装合同指定的google-re2版本后重试，不回退到其他引擎"
    try:
        if metadata.version("google-re2") != RE2_VERSION:
            raise RegexSearchError("tool_regex_unavailable", unavailable)
        re2 = importlib.import_module("re2")
        options = re2.Options()
        options.max_mem = RE2_MAX_MEM
        options.log_errors = False
        options.case_sensitive = True
        options.never_capture = True
    except (metadata.PackageNotFoundError, ImportError, OSError, AttributeError):
        raise RegexSearchError("tool_regex_unavailable", unavailable) from None
    try:
        compiled = re2.compile(args.query, options=options)
    except re2.error:
        raise RegexSearchError("tool_regex_invalid", _INVALID) from None
    operation.checkpoint()

    def first_match_index(line: str) -> int:
        """用已编译的 RE2 表达式在一行中查找首个命中。

        Args:
            line: 去掉行尾换行的一行。

        Returns:
            首个命中的起始字符下标；没有命中时为 -1。
        """
        match = compiled.search(line)
        return -1 if match is None else int(match.start())

    return first_match_index


def _regex_line_matcher(query: str, operation: ReadOperation) -> LineMatcher:
    """Python 3.15起的匹配：先按RE2语法拒绝，再用regex编译；每行限时。

    流程：
    1. 核对已安装的 regex 版本等于 `REGEX_VERSION` 并导入，失败报 `tool_regex_unavailable`；
    2. 用 `supported_by_re2` 拒绝 RE2 不接受的写法，报 `tool_regex_invalid`；
    3. 以 `VERSION0` 编译，编译失败、溢出或递归过深报 `tool_regex_invalid`；
    4. 返回每行限时 `REGEX_LINE_TIMEOUT_SECONDS`（0.25 秒）的匹配器。

    Args:
        query: 正则表达式原文。
        operation: 本次读取的取消与时限，编译后检查一次。

    Returns:
        逐行匹配器，语义同 `build_line_matcher` 的返回值。

    Raises:
        RegexSearchError: `tool_regex_unavailable`、`tool_regex_invalid`；匹配器在单行超时时报
            `tool_regex_timeout`，整次搜索随之失败。
        ReadToolError: `timeout`。
        TurnCancelled: 调用方取消。
    """

    unavailable = "regex引擎不可用；安装合同指定的regex版本后重试，不回退到其他引擎"
    try:
        if metadata.version("regex") != REGEX_VERSION:
            raise RegexSearchError("tool_regex_unavailable", unavailable)
        engine = importlib.import_module("regex")
    except (metadata.PackageNotFoundError, ImportError, OSError):
        raise RegexSearchError("tool_regex_unavailable", unavailable) from None
    if not supported_by_re2(query):
        raise RegexSearchError("tool_regex_invalid", _INVALID)
    try:
        compiled = engine.compile(query, flags=engine.VERSION0)
    except (engine.error, OverflowError, RecursionError):
        raise RegexSearchError("tool_regex_invalid", _INVALID) from None
    operation.checkpoint()

    def first_match_index(line: str) -> int:
        """在一行中查找首个命中，单行匹配至多 0.25 秒。

        Args:
            line: 去掉行尾换行的一行。

        Returns:
            首个命中的起始字符下标；没有命中时为 -1。

        Raises:
            RegexSearchError: `tool_regex_timeout`，单行匹配超时。
        """
        try:
            match = compiled.search(line, timeout=REGEX_LINE_TIMEOUT_SECONDS)
        except TimeoutError:
            raise RegexSearchError(
                "tool_regex_timeout",
                "表达式在一行上匹配超时（回溯过多）；请简化表达式，避免嵌套的量词（如(a+)+）"
                "与可以互相重叠的重复，或显式使用match_mode=literal查找字面量",
            ) from None
        return -1 if match is None else int(match.start())

    return first_match_index


# (?之后RE2接受的写法：非捕获组、命名组与内联标志（i、m、s，可带-与:）。
_RE2_GROUP_FLAGS = frozenset("ims-:)")


def supported_by_re2(pattern: str) -> bool:
    """回溯引擎才有、RE2不接受的写法返回False。

    逐字符扫描，跳过转义与字符类内部：反向引用（\\1、\\g、\\k）、\\K、前后查找、原子组、占有量词、
    递归、条件分支、注释组、RE2没有的内联标志（如x、a），以及超过1000的计数重复。

    这是语法层面的保守筛查，不是完整的 RE2 解析器；通过筛查的表达式仍可能在编译时失败。

    Args:
        pattern: 正则表达式原文。

    Returns:
        没有发现上述写法时为 True，否则为 False。
    """
    # `index` 是扫描位置；`in_class` 表示当前位于字符类 `[...]` 内部。
    index, in_class = 0, False
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            # 转义序列（反斜杠加下一个字符）整体跳过；字符类之外的反向引用与`\K`直接判为不支持。
            if not in_class and _is_backtracking_escape(pattern[index + 1 : index + 2]):
                return False
            index += 2
        elif in_class:
            in_class = char != "]"
            index += 1
        elif char == "[":
            index = _find_class_body_start(pattern, index)
            in_class = True
        elif _is_unsupported_construct(pattern, index):
            return False
        else:
            index += 1
    return True


def _is_backtracking_escape(following: str) -> bool:
    """反斜杠后的字符是否构成RE2不支持的转义：反向引用`\\1`到`\\9`、`\\g`、`\\k`，或`\\K`。

    `following`为空（反斜杠在模式末尾）时返回False，交给RE2自己报语法错误。

    Args:
        following: 反斜杠之后的一个字符，可以为空字符串。

    Returns:
        构成不支持的转义时为 True，否则为 False。
    """
    return bool(following) and following in "gkK123456789"


def _find_class_body_start(pattern: str, index: int) -> int:
    """返回字符类`[`之后第一个普通成员的位置。

    紧跟`[`的`^`表示取反，紧随其后（或紧跟`[`）的`]`是字面量成员而不是字符类的结尾，
    两者都跳过，扫描才不会把这个`]`误当作字符类结束。

    Args:
        pattern: 正则表达式原文。
        index: `[` 所在的位置。

    Returns:
        字符类第一个普通成员的位置。
    """
    index += 1
    index += pattern[index : index + 1] == "^"
    index += pattern[index : index + 1] == "]"
    return index


def _is_unsupported_construct(pattern: str, index: int) -> bool:
    """判断字符类之外、位置`index`处是否开始一个RE2不支持的写法。

    三种情况：`(?`之后不是RE2接受的组写法（见`_supported_group`）；量词后紧跟`+`（占有量词）；
    `{`开始的计数重复不被RE2接受（见`_supported_repeat`）。

    Args:
        pattern: 正则表达式原文。
        index: 当前扫描位置，位于字符类之外且不是转义。

    Returns:
        从该位置开始的是不支持的写法时为 True，否则为 False。
    """
    char = pattern[index]
    following = pattern[index + 1 : index + 2]
    return (
        (char == "(" and following == "?" and not _supported_group(pattern[index + 2 :]))
        or (char in "*+?}" and following == "+")
        or (char == "{" and not _supported_repeat(pattern[index + 1 :]))
    )


def _supported_group(rest: str) -> bool:
    """“(?”之后的写法RE2是否接受：命名组，或只含i、m、s与“-”的内联标志/非捕获组。

    Args:
        rest: “(?”之后的全部文本。

    Returns:
        以 `P<` 或 `<`（不是 `<=`、`<!` 后向查找）开头，或到第一个“:”或“)”为止只含
        `_RE2_GROUP_FLAGS` 中的字符时为 True；前向查找、原子组、注释组、条件分支与其他标志为 False。
    """
    if rest.startswith(("P<", "<")) and not rest.startswith(("<=", "<!")):
        return True
    flags = rest[: next((i for i, c in enumerate(rest) if c in ":)"), len(rest)) + 1]
    return bool(flags) and all(c in _RE2_GROUP_FLAGS for c in flags)


def _supported_repeat(rest: str) -> bool:
    """{n}、{n,}、{n,m}的计数不超过RE2的上限；不是计数重复的花括号按字面量放行。

    Args:
        rest: “{”之后的全部文本。

    Returns:
        不是计数重复，或各计数都不超过 `RE2_MAX_REPEAT`（1000）时为 True，否则为 False。
    """
    body = rest.split("}", 1)[0]
    counts = body.split(",")
    if "}" not in rest or len(counts) > 2 or not counts[0].isdigit():
        return True
    return all(int(count) <= RE2_MAX_REPEAT for count in counts if count.isdigit())
