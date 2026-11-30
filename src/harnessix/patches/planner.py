"""精确编辑的规划算法，以及历史受管Patch的单文件准备与复核。

`apply_exact_edits`把一组精确编辑应用到完整前镜像：每条old_text必须唯一出现（逐字节找不到时忽略
CRLF/LF差异再找一次），编辑之间不能重叠，写入的换行风格跟随被替换处。拒绝信息以edits下标开头并给出
可行动的定位事实；密钥与证书文件不报行号或片段。现行工作区补丁动作（`delivery.trusted_action`）只用
这个函数；`prepare_patch`、`validate_prepared`与`verify_prepared`是历史受管Patch的准备与复核。

不负责：写文件、审批，以及与写入原子关联的compare-and-swap。
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from bisect import bisect_left
from functools import cached_property

from harnessix.domain.digests import digest
from harnessix.domain.errors import KernelError
from harnessix.patches.contracts import (
    MAX_PATCH_BYTES,
    ExactEdit,
    PatchManifest,
    PatchProposal,
    PreparedPatch,
)
from harnessix.tools.contracts import ReadToolError
from harnessix.tools.files import _decode
from harnessix.tools.workspace import ReadOperation, Workspace, revision_state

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


def _read_image(
    workspace: Workspace, path: str, operation: ReadOperation, expected_revision: str
) -> tuple[bytes, str, int]:
    """读取Patch前镜像，返回(字节, revision, 权限)。

    revision必须等于expected_revision；文件不超过MAX_PATCH_BYTES、没有特殊权限位，且是UTF-8文本。

    Args:
        workspace: 已打开的Workspace。
        path: 相对路径。
        operation: 读取操作，提供期限与取消。
        expected_revision: 模型读取该文件时得到的revision（Workspace范围、路径与修订状态的摘要）。

    Returns:
        `(完整正文, revision, 权限位)`。

    Raises:
        KernelError: `patch_source_changed`、`patch_limit_exceeded`、`patch_unsupported_mode`，以及
            读取失败映射出的`patch_<原因>`（如`patch_not_found`、`patch_path_denied`、
            `patch_invalid_utf8`）。
    """
    try:
        with workspace.open(path, operation, directory=False) as fd:
            info = os.fstat(fd)
            mode = stat.S_IMODE(info.st_mode)
            if mode & ~0o777:
                raise KernelError("patch_unsupported_mode", "Patch 不支持特殊文件权限")
            if info.st_size > MAX_PATCH_BYTES:
                raise KernelError("patch_limit_exceeded", "Patch 完整前镜像超限")
            revision = digest((workspace.scope, path, revision_state(info)))
            if revision != expected_revision:
                raise KernelError("patch_source_changed", "前镜像 revision 已变化，请重新读取")
            body = _read_bounded(fd, operation)
            _decode(body)
        return body, revision, mode
    except ReadToolError as error:
        raise KernelError(f"patch_{error.code}", "Patch 前镜像读取未完成") from None
    except OSError as error:
        code = _OS_ERROR_CODES.get(error.errno or 0, "io_failed")
        raise KernelError(f"patch_{code}", "Patch 前镜像读取未完成") from None


# 读取前镜像时操作系统错误到`patch_<原因>`错误码的映射；表外的错误一律为`io_failed`。
_OS_ERROR_CODES = {
    errno.ENOENT: "not_found",
    errno.EACCES: "path_denied",
    errno.EPERM: "path_denied",
    errno.ENOTDIR: "wrong_file_type",
}
# 读取前镜像时每次`os.read`最多读取的字节数。
_READ_CHUNK_BYTES = 65536


def _read_bounded(fd: int, operation: ReadOperation) -> bytes:
    """从`fd`读完整个文件，最多`MAX_PATCH_BYTES`字节；每读一块之前检查读取期限。

    每次请求的字节数不超过剩余额度加 1：`fstat`之后文件仍可能变大，总量一超过`MAX_PATCH_BYTES`
    就停止并拒绝，最多多读 1 个字节。

    Args:
        fd: 已打开的文件描述符。
        operation: 读取操作。

    Returns:
        完整正文，不超过`MAX_PATCH_BYTES`（1 MiB）。

    Raises:
        KernelError: `patch_limit_exceeded`，内容超过`MAX_PATCH_BYTES`。
        ReadToolError: 超过读取期限（由调用方映射成`patch_<原因>`）。
    """
    content = bytearray()
    while True:
        operation.checkpoint()
        chunk = os.read(fd, min(_READ_CHUNK_BYTES, MAX_PATCH_BYTES - len(content) + 1))
        if not chunk:
            return bytes(content)
        content.extend(chunk)
        if len(content) > MAX_PATCH_BYTES:
            raise KernelError("patch_limit_exceeded", "Patch 完整前镜像超限")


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
    newline_aware: bool,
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
        newline_aware: 为假时不做第二步（ADR 0141之前的语义）。
        conceal_content: 为真时拒绝信息不含行号或片段。

    Returns:
        `(起点, 终点)`：原始正文里要替换的字节区间，左闭右开。

    Raises:
        KernelError: `patch_context_not_found`、`patch_ambiguous_context`，消息以`edits[i]:`开头。
    """
    old, new = edit
    exact = _exact_range(before, old, index, newline_aware=newline_aware, conceal=conceal_content)
    if exact is not None:
        return exact
    return _folded_range(
        folded, old, new, index, newline_aware=newline_aware, conceal=conceal_content
    )


def _exact_range(
    before: bytes, old: bytes, index: int, *, newline_aware: bool, conceal: bool
) -> tuple[int, int] | None:
    """逐字节查找`old`：恰好命中一处时返回它的区间，一处也没有时返回None。

    Args:
        before: 原始正文。
        old: 锚点字节。
        index: 编辑下标。
        newline_aware: 为真时，以LF开头的锚点命中CRLF的后半时区间向前扩一个字节，把CR包含进来。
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
    if newline_aware and old.startswith(_LF) and before[start - 1 : start] == b"\r":
        return start - 1, start + len(old)
    return start, start + len(old)


def _folded_range(
    folded: _FoldedNewlines,
    old: bytes,
    new: bytes,
    index: int,
    *,
    newline_aware: bool,
    conceal: bool,
) -> tuple[int, int]:
    """把`old`与正文里的CRLF都折成LF后再查找，恰好命中一处时返回它在原始字节里的区间。

    `newline_aware`为False（ADR 0141之前的语义）时不做这一步，直接按找不到拒绝。

    Args:
        folded: 正文的折叠视图。
        old: 锚点字节。
        new: new_text字节（只用于找不到时的说明）。
        index: 编辑下标。
        newline_aware: 是否做折叠查找。
        conceal: 为真时拒绝只用通用说明。

    Returns:
        `(起点, 终点)`：映射回原始正文的区间；区间端点不会落在CRLF中间。

    Raises:
        KernelError: `patch_context_not_found`，折叠后仍找不到；`patch_ambiguous_context`，
            折叠后命中不止一处。`conceal`为True时两者都只用通用说明。
    """
    needle = old.replace(_CRLF, _LF)
    start = folded.text.find(needle) if newline_aware else -1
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


def _located_ranges(
    before: bytes,
    edits: tuple[ExactEdit, ...],
    operation: ReadOperation,
    max_bytes: int,
    *,
    newline_aware: bool,
    conceal_content: bool = False,
) -> list[tuple[int, int, bytes]]:
    """每条拒绝以edits下标开头：模型只需改正这一处，其余编辑原样重发。

    重叠与大小上限都按真实字节判定。newline_aware为False时是ADR 0141之前的语义
    （只逐字节匹配、new_text原样写入），只用于复核此前保存的计划。

    Args:
        before: 原始正文。
        edits: 精确编辑。
        operation: 读取操作，提供期限与取消。
        max_bytes: 编辑后文件的字节上限。
        newline_aware: 是否使用ADR 0141的换行感知语义。
        conceal_content: 为真时拒绝信息不含行号或片段。

    Returns:
        按起点排序、互不重叠的`(起点, 终点, 写入字节)`；跳过不改变文件的编辑。

    Raises:
        KernelError: 见`_locate_edits`与`_check_overlaps_and_size`。
    """
    located = _locate_edits(
        before, edits, operation, newline_aware=newline_aware, conceal_content=conceal_content
    )
    _check_overlaps_and_size(before, located, max_bytes, conceal_content=conceal_content)
    return [(start, stop, new) for start, stop, new, _ in located]


def _locate_edits(
    before: bytes,
    edits: tuple[ExactEdit, ...],
    operation: ReadOperation,
    *,
    newline_aware: bool,
    conceal_content: bool,
) -> list[tuple[int, int, bytes, int]]:
    """为每条会改变文件的编辑找出要替换的原始区间与实际写入的文本，按区间起点排序。

    Args:
        before: 原始正文。
        edits: 精确编辑。
        operation: 读取操作，每条编辑前检查期限。
        newline_aware: 是否使用换行感知语义。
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
        start, stop = _anchor_range(
            before,
            folded,
            index,
            texts,
            newline_aware=newline_aware,
            conceal_content=conceal_content,
        )
        new = _written_text(before, start, stop, texts) if newline_aware else texts[1]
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


def _edit_ranges(
    before: bytes,
    edits: tuple[ExactEdit, ...],
    operation: ReadOperation,
    max_bytes: int,
    recorded_sha256: str | None = None,
    *,
    conceal_content: bool = False,
) -> list[tuple[int, int, bytes]]:
    """各条编辑的原始字节区间与写入文本，按起点排序。

    recorded_sha256是已保存计划的后像摘要，只在复核时传入：ADR 0141之前保存的计划
    按当时的语义算出后像，升级后的回滚、恢复与Diff仍须认得它们；当时的语义算不出该摘要时
    按当前语义计算，由调用方照常比较。

    Args:
        before: 原始正文。
        edits: 精确编辑。
        operation: 读取操作。
        max_bytes: 编辑后文件的字节上限。
        recorded_sha256: 已保存计划的后像摘要；规划新计划时为`None`。
        conceal_content: 为真时拒绝信息不含行号或片段（只作用于当前语义）。

    Returns:
        按起点排序、互不重叠的`(起点, 终点, 写入字节)`。

    Raises:
        KernelError: 当前语义下的拒绝，见`_located_ranges`。
    """
    if recorded_sha256 is not None:
        try:
            ranges = _located_ranges(before, edits, operation, max_bytes, newline_aware=False)
        except KernelError:
            # 当时的语义下编辑不成立，或已超时：交给下面按当前语义重算，超时会在那里再次抛出。
            pass
        else:
            if hashlib.sha256(_spliced(before, ranges, operation)).hexdigest() == recorded_sha256:
                return ranges
    return _located_ranges(
        before, edits, operation, max_bytes, newline_aware=True, conceal_content=conceal_content
    )


def apply_exact_edits(
    before: bytes,
    edits: tuple[ExactEdit, ...],
    operation: ReadOperation,
    *,
    max_bytes: int | None = None,
    recorded_sha256: str | None = None,
    conceal_content: bool = False,
) -> bytes:
    """把唯一锚定且不重叠的精确编辑应用到完整UTF-8前镜像；recorded_sha256见_edit_ranges。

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
        recorded_sha256: 复核已保存计划时传入其后像摘要，见`_edit_ranges`；规划时为`None`。
        conceal_content: 是否隐藏位置（密钥与证书文件）。

    Returns:
        编辑后的完整字节。

    Raises:
        KernelError: `patch_context_not_found`、`patch_ambiguous_context`、
            `patch_overlapping_edits`，消息以edits下标开头；`patch_limit_exceeded`，结果超过上限；
            `patch_no_change`，编辑后与原文相同；`patch_timeout`，超过读取期限。
    """

    limit = MAX_PATCH_BYTES if max_bytes is None else max_bytes
    ranges = _edit_ranges(
        before, edits, operation, limit, recorded_sha256, conceal_content=conceal_content
    )
    after = _spliced(before, ranges, operation)
    if before == after:
        raise KernelError(
            "patch_no_change",
            "these edits leave the file exactly as it is; remove this entry or change new_text",
        )
    return after


def _target(
    before: bytes,
    proposal: PatchProposal,
    operation: ReadOperation,
    recorded_sha256: str | None = None,
) -> bytes:
    """保留受管Patch内部验证接缝，并把实际编辑委托给通用精确编辑器。

    Args:
        before: 完整前镜像。
        proposal: 受管Patch提案。
        operation: 读取操作。
        recorded_sha256: 复核时传入的已记录后像摘要；规划时为`None`。

    Returns:
        编辑后的完整正文。

    Raises:
        KernelError: 见`apply_exact_edits`。
    """

    return apply_exact_edits(before, proposal.edits, operation, recorded_sha256=recorded_sha256)


def _manifest(
    workspace: Workspace, proposal: PatchProposal, before: bytes, after: bytes, mode: int
) -> PatchManifest:
    """由提案与前后镜像构造计划清单，fingerprint取其余字段的摘要。

    Args:
        workspace: Workspace，提供`scope`。
        proposal: 受管Patch提案。
        before: 前镜像。
        after: 后镜像。
        mode: 文件的权限位。

    Returns:
        完整校验过的计划清单。
    """
    data = {
        "version": "patch-plan/v1",
        "path": proposal.path,
        "workspace_scope": workspace.scope,
        "source_revision": proposal.expected_revision,
        "source_mode": mode,
        "proposal_sha256": digest(proposal.model_dump(mode="json")),
        "before_sha256": hashlib.sha256(before).hexdigest(),
        "after_sha256": hashlib.sha256(after).hexdigest(),
        "before_bytes": len(before),
        "after_bytes": len(after),
        "edit_count": len(proposal.edits),
    }
    return PatchManifest.model_validate({**data, "fingerprint": digest(data)})


def prepare_patch(
    workspace: Workspace, proposal: PatchProposal, operation: ReadOperation
) -> PreparedPatch:
    """读取前镜像并应用提案的编辑，返回宿主私有的准备结果。

    同步、协作取消的宿主准备器；调用方在线程中运行时必须等待其退出。现行产品不调用它
    （受管副本Patch的运行时已删除，ADR 0197），只有`tests/patches`与`examples/patch_plan.py`使用。

    Args:
        workspace: 已打开的Workspace。
        proposal: 受管Patch提案（会重新严格校验一次）。
        operation: 读取操作，提供期限与取消。

    Returns:
        清单、提案与前后镜像组成的准备结果。

    Raises:
        KernelError: 前镜像读取与编辑规划的`patch_*`错误（见`_read_image`与`apply_exact_edits`）。
    """
    _checkpoint(operation)
    proposal = PatchProposal.model_validate_json(proposal.model_dump_json())
    before, _, mode = _read_image(workspace, proposal.path, operation, proposal.expected_revision)
    after = _target(before, proposal, operation)
    _checkpoint(operation)
    return PreparedPatch(
        _manifest(workspace, proposal, before, after, mode), proposal, before, after
    )


def validate_prepared(
    workspace: Workspace, prepared: PreparedPatch, operation: ReadOperation
) -> None:
    """只核对计划内部内容与工作区绑定，不观察当前文件。

    Args:
        workspace: 当前Workspace。
        prepared: 要核对的准备结果。
        operation: 读取操作。

    Raises:
        KernelError: `patch_plan_corrupt`，提案、正文与清单不一致；`patch_workspace_changed`，工作区
            范围已变化；`patch_timeout`，超过读取期限。
    """
    _checkpoint(operation)
    try:
        proposal = PatchProposal.model_validate_json(prepared.proposal.model_dump_json())
        manifest = PatchManifest.model_validate_json(prepared.manifest.model_dump_json())
    except ValueError:
        raise KernelError("patch_plan_corrupt", "Patch 计划契约不一致") from None
    if not _are_bounded_images(prepared):
        raise KernelError("patch_plan_corrupt", "Patch 私有内容不符合契约")
    if workspace.scope != manifest.workspace_scope:
        raise KernelError("patch_workspace_changed", "Patch 工作区能力已变化")
    try:
        expected = _manifest(
            workspace, proposal, prepared.before, prepared.after, manifest.source_mode
        )
        _decode(prepared.before)
        # 传入已记录的后像摘要：此前版本保存的计划按当时的编辑语义复核，见_edit_ranges。
        if expected != manifest or (
            _target(prepared.before, proposal, operation, manifest.after_sha256) != prepared.after
        ):
            raise ValueError("载荷不一致")
    except KernelError as error:
        if error.code == "patch_timeout":
            raise
        raise KernelError("patch_plan_corrupt", "Patch 提案、正文或 manifest 不一致") from None
    except (ValueError, ReadToolError):
        raise KernelError("patch_plan_corrupt", "Patch 提案、正文或 manifest 不一致") from None


def _are_bounded_images(prepared: PreparedPatch) -> bool:
    """判断计划保存的前后镜像都确是`bytes`，且都不超过`MAX_PATCH_BYTES`字节。

    Args:
        prepared: 准备结果。

    Returns:
        两个镜像都合规时为`True`。
    """
    return (
        type(prepared.before) is bytes
        and type(prepared.after) is bytes
        and len(prepared.before) <= MAX_PATCH_BYTES
        and len(prepared.after) <= MAX_PATCH_BYTES
    )


def verify_prepared(
    workspace: Workspace, prepared: PreparedPatch, operation: ReadOperation
) -> None:
    """在`validate_prepared`之上重新读取文件，确认前镜像、revision与权限都没变。

    只读复核，不是与未来文件提交原子关联的 compare-and-swap。

    Args:
        workspace: 当前Workspace。
        prepared: 要复核的准备结果。
        operation: 读取操作。

    Raises:
        KernelError: `patch_source_changed`，文件已变化；以及`validate_prepared`与`_read_image`
            的错误。
    """
    validate_prepared(workspace, prepared, operation)
    manifest = prepared.manifest
    current, revision, mode = _read_image(
        workspace, manifest.path, operation, manifest.source_revision
    )
    if (
        current != prepared.before
        or revision != manifest.source_revision
        or mode != manifest.source_mode
    ):
        raise KernelError("patch_source_changed", "Patch 前镜像已变化，未修改文件")
    _checkpoint(operation)
