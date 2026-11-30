"""精确编辑的规划算法。

`apply_exact_edits`把一组精确编辑应用到完整前镜像：每条old_text必须唯一出现（逐字节找不到时忽略
CRLF/LF差异再找一次），编辑之间不能重叠，写入的换行风格跟随被替换处。拒绝信息以edits下标开头并给出
可行动的定位事实；密钥与证书文件不报行号或片段。使用者是现行工作区补丁动作（`delivery.trusted_action`）。

不负责：读写文件、审批，以及与写入原子关联的compare-and-swap。
"""

from __future__ import annotations

from bisect import bisect_left
from functools import cached_property

from harnessix.domain.errors import KernelError
from harnessix.patches.contracts import MAX_PATCH_BYTES, ExactEdit
from harnessix.tools.contracts import ReadToolError
from harnessix.tools.workspace import ReadOperation

# 两种换行的字节串：LF与CRLF。
_LF, _CRLF = b"\n", b"\r\n"
# 密钥与证书文件的内容从不显示（ADR 0172）：锚点拒绝不报行号、处数或片段，只给出可行的改法。
_CONCEALED_ADVICE = (
    "locations in key and certificate files are not reported; send the whole new content with "
    "operation replace instead"
)
# 密钥与证书文件里找不到锚点时的固定说明。
_CONCEALED_MISSING = f"old_text was not found in this key or certificate file; {_CONCEALED_ADVICE}"
# 密钥与证书文件里锚点不唯一时的固定说明。
_CONCEALED_AMBIGUOUS = (
    f"old_text matches more than one place in this key or certificate file; {_CONCEALED_ADVICE}"
)


def _checkpoint(operation: ReadOperation) -> None:
    """检查读取期限；超时映射为`patch_timeout`。

    Args:
        operation: 本次规划共用的读取操作。

    Raises:
        KernelError: `patch_<原因>`，读取操作报出`ReadToolError`（超时为`patch_timeout`）。
        TurnCancelled: 调用方已取消（原样传出）。
    """
    try:
        operation.checkpoint()
    except ReadToolError as error:
        raise KernelError(f"patch_{error.code}", "Patch 准备或复核已超时") from None


class _FoldedNewlines:
    """CRLF折成LF后的正文及其到原始字节偏移的映射；用到时才计算，同一文件的各条编辑共用。

    由`_locate_edits`为每个文件创建一个实例，只在一次规划内使用。
    """

    def __init__(self, raw: bytes) -> None:
        """保存原始正文；折叠与偏移表在第一次用到时计算。

        Args:
            raw: 文件的原始字节。
        """
        self._raw = raw

    @cached_property
    def text(self) -> bytes:
        """CRLF全部折成LF后的正文。"""
        return self._raw.replace(_CRLF, _LF)

    @cached_property
    def _breaks(self) -> list[int]:
        """各CRLF在折叠正文中的位置（升序），供`raw_offset`二分查找。"""
        # 各CRLF在折叠正文中的位置：它之前的每个CRLF都已少一个字节。
        breaks: list[int] = []
        position = self._raw.find(_CRLF)
        while position >= 0:
            breaks.append(position - len(breaks))
            position = self._raw.find(_CRLF, position + len(_CRLF))
        return breaks

    def raw_offset(self, offset: int) -> int:
        """折叠正文偏移对应的原始偏移；落在换行上时指向CRLF的起点，映射出的区间不拆开换行。

        公式：原始偏移 = 折叠偏移 + 折叠偏移之前（不含恰在该处）的CRLF个数。

        Args:
            offset: 折叠正文里的字节偏移。

        Returns:
            原始正文里的字节偏移。
        """
        return offset + bisect_left(self._breaks, offset)


def _line_number(before: bytes, offset: int) -> int:
    """返回字节偏移所在的行号（从1开始，按LF计数，与`read_file`的分页一致）。

    Args:
        before: 正文。
        offset: 字节偏移。

    Returns:
        行号。
    """
    return before.count(_LF, 0, offset) + 1


def _missing_anchor_message(folded: bytes, old: bytes, new: bytes) -> str:
    """锚点缺失时给出可行动的定位事实：改动是否已在文件中、首个锚点行是否仍存在及其行号。

    调用前已确认忽略CRLF/LF差异也找不到old_text；这里同样在折叠正文上比较，
    不把换行风格的差异说成内容不一致。行号按LF计数，与read_file的分页一致。

    依次判断：new_text（非空白）已出现在文件里时说明编辑看起来已应用；否则找old_text第一个
    非空行（去掉首尾空白）在文件里出现的行号，最多列出5个；都没有时建议重新读取。

    Args:
        folded: 折叠了CRLF的正文。
        old: 编辑的old_text字节。
        new: 编辑的new_text字节。

    Returns:
        英文说明，以“old_text was not found in the file”开头。
    """
    message = "old_text was not found in the file"
    applied = folded.find(new.replace(_CRLF, _LF)) if new.strip() else -1
    if applied >= 0:
        return (
            f"{message}, but its new_text is already there at line "
            f"{_line_number(folded, applied)}: this edit looks already applied, so remove it "
            "and resend the other edits"
        )
    first = next((line.strip() for line in old.splitlines() if line.strip()), b"")
    lines = [line.strip() for line in folded.split(_LF)]
    numbers = [index + 1 for index, line in enumerate(lines) if first and line == first]
    if not numbers:
        return (
            f"{message}, and neither was its first non-blank line; read_file the part you "
            "want to change and copy old_text from the current text"
        )
    shown = ", ".join(str(number) for number in numbers[:5])
    return (
        f"{message}: its first non-blank line (whitespace aside) is at line {shown}, but "
        "old_text differs from the file there in more than line endings (an earlier patch may "
        "have changed these lines); read_file from that line and copy old_text from the "
        "current text"
    )


def _ambiguous_anchor_message(before: bytes, old: bytes) -> str:
    """锚点不唯一时给出各处行号：模型按行号补上相邻行即可唯一定位。

    Args:
        before: 被查找的正文（逐字节或折叠后的）。
        old: 锚点字节。

    Returns:
        英文说明，列出至多5处命中的行号，更多时加“and more”。
    """
    numbers: list[str] = []
    start = before.find(old)
    while start >= 0 and len(numbers) < 5:
        numbers.append(str(_line_number(before, start)))
        start = before.find(old, start + 1)
    more = " and more" if start >= 0 else ""
    return (
        f"old_text matches more than one place (lines {', '.join(numbers)}{more}); add the "
        "line before or after the place you mean to old_text and new_text until it matches once"
    )


def _anchor_range(
    before: bytes,
    folded: _FoldedNewlines,
    index: int,
    edit: tuple[bytes, bytes],
    *,
    conceal_content: bool = False,
) -> tuple[int, int]:
    """一条编辑要替换的原始字节区间：先逐字节匹配；一处也没有时忽略CRLF/LF差异再匹配一次。

    两步各自要求唯一：逐字节命中多处、或忽略换行后命中多处，都按锚点不唯一拒绝，不从中挑选。
    conceal_content用于密钥与证书文件：拒绝只用通用说明。

    第二步只在逐字节一处也没有命中时才做：逐字节命中一处的编辑不会因为折叠换行后还有别的
    命中而被拒绝。

    Args:
        before: 原始正文。
        folded: 同一正文的折叠视图。
        index: 编辑在`edits`里的下标，写进拒绝信息。
        edit: `(old_text字节, new_text字节)`。
        conceal_content: 为真时拒绝信息不含行号或片段。

    Returns:
        `(起点, 终点)`：原始正文里要替换的字节区间，左闭右开。

    Raises:
        KernelError: `patch_context_not_found`、`patch_ambiguous_context`，消息以`edits[i]:`开头。
    """
    old, new = edit
    exact = _exact_range(before, old, index, conceal=conceal_content)
    if exact is not None:
        return exact
    return _folded_range(folded, old, new, index, conceal=conceal_content)


def _exact_range(before: bytes, old: bytes, index: int, *, conceal: bool) -> tuple[int, int] | None:
    """逐字节查找`old`：恰好命中一处时返回它的区间，一处也没有时返回None。

    以LF开头的锚点命中CRLF的后半时，区间向前扩一个字节，把CR包含进来。

    Args:
        before: 原始正文。
        old: 锚点字节。
        index: 编辑下标。
        conceal: 为真时拒绝只用通用说明。

    Returns:
        `(起点, 终点)`，或没有命中时的`None`。

    Raises:
        KernelError: `patch_ambiguous_context`，命中不止一处；`conceal`为True时只用通用说明。
    """
    start = before.find(old)
    if start < 0:
        return None
    if before.find(old, start + 1) >= 0:
        detail = _CONCEALED_AMBIGUOUS if conceal else _ambiguous_anchor_message(before, old)
        raise KernelError("patch_ambiguous_context", f"edits[{index}]: {detail}")
    # 以LF开头的old_text命中CRLF的后半时把\r一并纳入：区间不拆开换行，改写后不会留下孤立的\r。
    if old.startswith(_LF) and before[start - 1 : start] == b"\r":
        return start - 1, start + len(old)
    return start, start + len(old)


def _folded_range(
    folded: _FoldedNewlines,
    old: bytes,
    new: bytes,
    index: int,
    *,
    conceal: bool,
) -> tuple[int, int]:
    """把`old`与正文里的CRLF都折成LF后再查找，恰好命中一处时返回它在原始字节里的区间。

    Args:
        folded: 正文的折叠视图。
        old: 锚点字节。
        new: new_text字节（只用于找不到时的说明）。
        index: 编辑下标。
        conceal: 为真时拒绝只用通用说明。

    Returns:
        `(起点, 终点)`：映射回原始正文的区间；区间端点不会落在CRLF中间。

    Raises:
        KernelError: `patch_context_not_found`，折叠后仍找不到；`patch_ambiguous_context`，
            折叠后命中不止一处。`conceal`为True时两者都只用通用说明。
    """
    needle = old.replace(_CRLF, _LF)
    start = folded.text.find(needle)
    if start < 0:
        detail = _CONCEALED_MISSING if conceal else _missing_anchor_message(folded.text, old, new)
        raise KernelError("patch_context_not_found", f"edits[{index}]: {detail}")
    if folded.text.find(needle, start + 1) >= 0:
        detail = _CONCEALED_AMBIGUOUS if conceal else _ambiguous_anchor_message(folded.text, needle)
        raise KernelError("patch_ambiguous_context", f"edits[{index}]: {detail}")
    return folded.raw_offset(start), folded.raw_offset(start + len(needle))


def _newline_style(before: bytes, start: int, stop: int) -> bytes | None:
    """被替换处的换行风格；整个文件没有换行时为None。

    区域内有换行时取占多数的一种，持平取其中第一个；区域内没有换行时取所在行的行尾，
    所在行是没有行尾的末行时取上一行的行尾。

    Args:
        before: 原始正文。
        start: 被替换区间的起点。
        stop: 被替换区间的终点。

    Returns:
        CRLF或LF的字节串（`_CRLF`、`_LF`），或整个文件没有换行时的`None`。
    """
    crlf = before.count(_CRLF, start, stop)
    lf = before.count(_LF, start, stop) - crlf
    if crlf != lf:
        return _CRLF if crlf > lf else _LF
    position = before.find(_LF, start)
    if position < 0:
        position = before.rfind(_LF, 0, start)
    if position < 0:
        return None
    return _CRLF if before[position - 1 : position] == b"\r" else _LF


def _written_text(before: bytes, start: int, stop: int, edit: tuple[bytes, bytes]) -> bytes:
    """new_text实际写入的字节：其中的换行按被替换处的风格写入，CRLF处保持CRLF，LF处保持LF。

    模型看到的文本与它发回的文本换行风格并不可靠（同一处编辑会混用两种），所以换行风格由文件决定。
    例外：折叠换行后old_text与new_text相同的编辑只可能是有意转换换行，原样写入。

    Args:
        before: 原始正文。
        start: 被替换区间的起点。
        stop: 被替换区间的终点。
        edit: `(old_text字节, new_text字节)`。

    Returns:
        实际写入的字节。
    """
    old, new = edit
    if old.replace(_CRLF, _LF) == new.replace(_CRLF, _LF):
        return new
    style = _newline_style(before, start, stop)
    return new if style is None else new.replace(_CRLF, _LF).replace(_LF, style)


def _edit_ranges(
    before: bytes,
    edits: tuple[ExactEdit, ...],
    operation: ReadOperation,
    max_bytes: int,
    *,
    conceal_content: bool = False,
) -> list[tuple[int, int, bytes]]:
    """各条编辑的原始字节区间与写入文本，按起点排序（ADR 0141的换行感知语义）。

    每条拒绝以edits下标开头：模型只需改正这一处，其余编辑原样重发。重叠与大小上限都按真实
    字节判定。规划新计划与复核已保存的计划用同一套语义；ADR 0141之前（0.10.0b40及更早）只逐字节
    匹配、new_text原样写入的语义不再保留（ADR 0200）。

    Args:
        before: 原始正文。
        edits: 精确编辑。
        operation: 读取操作，提供期限与取消。
        max_bytes: 编辑后文件的字节上限。
        conceal_content: 为真时拒绝信息不含行号或片段。

    Returns:
        按起点排序、互不重叠的`(起点, 终点, 写入字节)`；跳过不改变文件的编辑。

    Raises:
        KernelError: 见`_locate_edits`与`_check_overlaps_and_size`。
    """
    located = _locate_edits(before, edits, operation, conceal_content=conceal_content)
    _check_overlaps_and_size(before, located, max_bytes, conceal_content=conceal_content)
    return [(start, stop, new) for start, stop, new, _ in located]


def _locate_edits(
    before: bytes,
    edits: tuple[ExactEdit, ...],
    operation: ReadOperation,
    *,
    conceal_content: bool,
) -> list[tuple[int, int, bytes, int]]:
    """为每条会改变文件的编辑找出要替换的原始区间与实际写入的文本，按区间起点排序。

    Args:
        before: 原始正文。
        edits: 精确编辑。
        operation: 读取操作，每条编辑前检查期限。
        conceal_content: 为真时拒绝信息不含行号或片段。

    Returns:
        每项是（起点，终点，写入的字节，编辑在`edits`里的下标）。

    Raises:
        KernelError: 锚点错误见`_anchor_range`；`patch_timeout`超过读取期限。
    """
    located: list[tuple[int, int, bytes, int]] = []
    folded = _FoldedNewlines(before)
    for index, edit in enumerate(edits):
        _checkpoint(operation)
        texts = edit.old_text.encode(), edit.new_text.encode()
        if texts[0] == texts[1]:
            # 逐字节相同的编辑不改变文件，不定位锚点也不参与重叠判定（ADR 0179）；其余编辑的
            # 下标仍是模型所发edits数组里的下标。全部编辑都是这种时由调用方按无变化拒绝。
            continue
        start, stop = _anchor_range(before, folded, index, texts, conceal_content=conceal_content)
        new = _written_text(before, start, stop, texts)
        located.append((start, stop, new, index))
    located.sort(key=lambda item: item[0])
    return located


def _check_overlaps_and_size(
    before: bytes,
    located: list[tuple[int, int, bytes, int]],
    max_bytes: int,
    *,
    conceal_content: bool,
) -> None:
    """检查已排序的区间互不重叠，且全部替换后的文件不超过`max_bytes`字节。

    按起点依次扫描：一个区间的起点小于上一个区间的终点即为重叠，拒绝信息给出两条编辑的下标；
    文件大小按“原长度 + 每处写入的字节数 − 被替换的字节数”累计。

    Args:
        before: 原始正文。
        located: 按起点排序的`(起点, 终点, 写入字节, 编辑下标)`。
        max_bytes: 编辑后文件的字节上限。
        conceal_content: 为真时重叠拒绝不含行号。

    Raises:
        KernelError: `patch_overlapping_edits`、`patch_limit_exceeded`。
    """
    end, previous, size = 0, 0, len(before)
    for start, stop, new, index in located:
        if start < end:
            where = (
                ""
                if conceal_content
                else f": both old_text cover line {_line_number(before, start)}"
            )
            raise KernelError(
                "patch_overlapping_edits",
                f"edits[{previous}] and edits[{index}] overlap{where}; merge them into one edit",
            )
        end, previous = stop, index
        size += len(new) - (stop - start)
    if size > max_bytes:
        raise KernelError(
            "patch_limit_exceeded",
            "the file would exceed the patch size limit after these edits; make the change "
            "smaller or use the command tool",
        )


def _spliced(
    before: bytes, ranges: list[tuple[int, int, bytes]], operation: ReadOperation
) -> bytes:
    """按排好序、互不重叠的区间把替换文本拼进前镜像。

    Args:
        before: 原始正文。
        ranges: 按起点排序、互不重叠的`(起点, 终点, 写入字节)`。
        operation: 读取操作，每段之前检查期限。

    Returns:
        编辑后的完整正文。

    Raises:
        KernelError: `patch_timeout`，超过读取期限。
    """
    chunks: list[bytes] = []
    offset = 0
    for start, stop, new in ranges:
        _checkpoint(operation)
        chunks.extend((before[offset:start], new))
        offset = stop
    chunks.append(before[offset:])
    return b"".join(chunks)


def apply_exact_edits(
    before: bytes,
    edits: tuple[ExactEdit, ...],
    operation: ReadOperation,
    *,
    max_bytes: int | None = None,
    conceal_content: bool = False,
) -> bytes:
    """把唯一锚定且不重叠的精确编辑应用到完整UTF-8前镜像。

    conceal_content用于密钥与证书文件（ADR 0172）：锚点缺失、不唯一与重叠的拒绝
    不含行号、处数或片段。

    流程：
    1. 逐条定位锚点（逐字节唯一命中优先，否则忽略CRLF/LF差异再找唯一命中），跳过old_text与
       new_text逐字节相同的编辑；第一条失败的编辑即拒绝。
    2. 按起点排序，拒绝重叠的区间，并按真实字节核对编辑后的大小。
    3. 按区间拼出后像；结果与前像相同时拒绝。
    纯计算，不读写文件。

    Args:
        before: 完整前镜像（调用方已确认是UTF-8文本）。
        edits: 精确编辑，按模型发送的顺序；拒绝信息里的下标就是这里的下标。
        operation: 读取操作，提供期限与取消检查。
        max_bytes: 编辑后文件的字节上限；`None`时取`MAX_PATCH_BYTES`（1 MiB）。
        conceal_content: 是否隐藏位置（密钥与证书文件）。

    Returns:
        编辑后的完整字节。

    Raises:
        KernelError: `patch_context_not_found`、`patch_ambiguous_context`、
            `patch_overlapping_edits`，消息以edits下标开头；`patch_limit_exceeded`，结果超过上限；
            `patch_no_change`，编辑后与原文相同；`patch_timeout`，超过读取期限。
    """

    limit = MAX_PATCH_BYTES if max_bytes is None else max_bytes
    ranges = _edit_ranges(before, edits, operation, limit, conceal_content=conceal_content)
    after = _spliced(before, ranges, operation)
    if before == after:
        raise KernelError(
            "patch_no_change",
            "these edits leave the file exactly as it is; remove this entry or change new_text",
        )
    return after
