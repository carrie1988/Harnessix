"""内置Coding Tool：执行有界、无链接跟随的Workspace文件读取。

POSIX上list_files与read_file的实现，以及供补丁提案核对用的完整字节读取与权限位读取。所有读取都
经`Workspace.open`取得描述符，在同一个描述符上计算`revision`并读取内容，结果与那次观察绑定。
这里的函数是同步的，在`run_read_operation`的工作线程中执行，每个步骤之间检查取消与时限。

本模块不负责：路径校验与打开（见`tools.workspace`）、Windows上的同名实现（见
`tools.windows_file_read`）、结果大小限制与错误说明（见`tools.runtime`）。
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from typing import BinaryIO, Literal

from harnessix.domain.digests import digest
from harnessix.tools.contracts import (
    MAX_DIRECTORY_ENTRIES,
    MAX_LINE_BYTES,
    MAX_SCAN_BYTES,
    MAX_TEXT_BYTES,
    DirectoryEntry,
    ListFilesInput,
    ListFilesOutput,
    ReadFileInput,
    ReadFileInputV2,
    ReadFileInputV3,
    ReadFileOutput,
    ReadFileSnapshotOutput,
    ReadToolError,
)
from harnessix.tools.workspace import ReadOperation, Workspace, revision_state


def _check_revision(expected: str | None, actual: str) -> None:
    """调用方给出了先前的revision而当前修订不同时报`page_changed`。

    Args:
        expected: 调用方给出的 `expected_revision`；None 表示独立的新观察，不检查。
        actual: 这次观察计算出的修订号。

    Raises:
        ReadToolError: `page_changed`，两者都给出且不同。
    """
    if expected is not None and expected != actual:
        raise ReadToolError("page_changed")


# 除制表、回车、换行以外的C0控制字符和DEL；出现任意一个即按二进制文件处理。
# 用一次正则扫描而不是逐字符判断：整仓搜索要解码上百MB文本，逐字符循环占去大半时间。
_CONTROL_CHARACTER = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _decode(data: bytes) -> str:
    """把原始字节严格解码为文本：read_file 逐行调用，搜索对整个文件调用。

    不去 BOM、不转换换行、不替换非法字节，所以解码结果按 UTF-8 编码能还原原始字节。

    Args:
        data: 一行或整个文件的原始字节。

    Returns:
        解码后的文本。

    Raises:
        ReadToolError: `invalid_utf8`（不是合法UTF-8）或`binary_file`（含控制字符）。
    """
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise ReadToolError("invalid_utf8") from None
    if _CONTROL_CHARACTER.search(text) is not None:
        raise ReadToolError("binary_file")
    return text


def list_files(
    workspace: Workspace,
    args: ListFilesInput,
    operation: ReadOperation,
) -> ListFilesOutput:
    """按名字排序后返回目录的一页条目；被读取策略拒绝的名字不出现，也不计入revision。

    先扫描整个目录（有条目数与名字字节数上限）计算revision，再按offset与limit切页；
    条目类型按`lstat`判断，不跟随链接。

    流程：
    1. 打开目录；逐个条目计数（被拒绝的名字也计入条目数与名字字节数），条目超过 10000 个或
       名字合计超过 2 MiB 时失败；
    2. 跳过被读取策略拒绝的名字；其余记下名字、类型与身份；
    3. 由工作区范围、路径、目录的修订状态与条目身份计算修订号，与 `expected_revision` 核对；
    4. 按名字排序后切出一页；`offset` 超过条目数时失败；
    5. 离开 `with` 块时 `Workspace.open` 复核目录与路径未被替换。

    Args:
        workspace: POSIX 工作区能力。
        args: 已校验的 list_files 输入。
        operation: 本次读取的取消与时限。

    Returns:
        一页目录条目；之后还有条目时 `truncated` 为 True 并给出 `next_offset`。

    Raises:
        ReadToolError: `limit_exceeded`（目录过大）、`page_changed`（expected_revision不符）、
            `offset_out_of_range`（offset超过条目数），以及`Workspace.open`的各错误码。
    """
    with workspace.open(args.path, operation, directory=True) as fd:
        # `entries` 是可见条目；`observed` 是参与修订号的 `(名字, 身份与类型)`；
        # `scanned_bytes` 是已计入的名字字节数。
        entries: list[DirectoryEntry] = []
        observed: list[tuple[str, tuple[int, ...]]] = []
        scanned_bytes = 0
        with os.scandir(fd) as iterator:
            for count, entry in enumerate(iterator, start=1):
                operation.checkpoint()
                scanned_bytes += len(os.fsencode(entry.name))
                if count > MAX_DIRECTORY_ENTRIES or scanned_bytes > MAX_SCAN_BYTES:
                    raise ReadToolError("limit_exceeded")
                relative = entry.name if args.path == "." else f"{args.path}/{entry.name}"
                try:
                    workspace.parts(relative)
                except ReadToolError:
                    continue
                info = entry.stat(follow_symlinks=False)
                kind: Literal["file", "directory", "symlink", "special"] = (
                    "directory"
                    if stat.S_ISDIR(info.st_mode)
                    else "file"
                    if stat.S_ISREG(info.st_mode)
                    else "symlink"
                    if stat.S_ISLNK(info.st_mode)
                    else "special"
                )
                entries.append(DirectoryEntry(name=entry.name, kind=kind))
                # 目录页不绑定子文件内容，但替换同名对象或改变类型会使游标失效。
                observed.append((entry.name, (info.st_dev, info.st_ino, info.st_mode)))
        revision = digest(
            (workspace.scope, args.path, revision_state(os.fstat(fd)), sorted(observed))
        )
        _check_revision(args.expected_revision, revision)
        entries.sort(key=lambda entry: entry.name)
        if args.offset > len(entries):
            raise ReadToolError("offset_out_of_range")
        page = tuple(entries[args.offset : args.offset + args.limit])
        next_offset = args.offset + len(page)
        truncated = next_offset < len(entries)
        result = ListFilesOutput(
            path=args.path,
            entries=page,
            revision=revision,
            truncated=truncated,
            next_offset=next_offset if truncated else None,
        )
    return result


def read_file(
    workspace: Workspace,
    args: ReadFileInput,
    operation: ReadOperation,
) -> ReadFileOutput:
    """读取文本文件的一页；v3输入给出锚点时先定位到锚点所在行，并要求该行出现在页内。

    库级旧接口，返回 v1 输出；默认运行时改用 `read_file_snapshot`。

    Args:
        workspace: POSIX 工作区能力。
        args: 已校验的 read_file 输入（v1、v2 或 v3）。
        operation: 本次读取的取消与时限。

    Returns:
        一页文本（v1 输出合同）。

    Raises:
        ReadToolError: `page_changed`、`limit_exceeded`（文件或单行超限）、`invalid_utf8`、
            `binary_file`、`offset_out_of_range`、`anchor_not_found`、`anchor_ambiguous`、
            `anchor_outside_page`，以及`Workspace.open`的各错误码。
    """
    with workspace.open(args.path, operation, directory=False) as fd:
        revision = digest((workspace.scope, args.path, revision_state(os.fstat(fd))))
        _check_revision(args.expected_revision, revision)
        args, anchor_line = _resolve_fd_anchor(fd, args, operation)
        result = _read_file_page(fd, args, revision, operation)
        _require_visible_anchor(result, anchor_line)
    return result


def _resolve_read_anchor(
    stream: BinaryIO, args: ReadFileInput, operation: ReadOperation
) -> tuple[ReadFileInput, int | None]:
    """扫描整个文件找出锚点所在的唯一一行，把锚点换算成起始行。

    完整有界扫描才能证明唯一；重复、非法尾部和取消都不返回部分成功。同一行内出现两次（含
    重叠出现）也算重复。

    Args:
        stream: 位于文件开头的二进制流。
        args: read_file 输入；只有 v3 且给出 `anchor` 时才扫描。
        operation: 本次读取的取消与时限，每读一行检查一次。

    Returns:
        `(换算后的输入, 锚点行号)`：换算后的输入 `start_line = max(1, 锚点行 - lines_before)`，
        `anchor` 置为 None、`lines_before` 置为 0。没有锚点时返回原输入与 None。

    Raises:
        ReadToolError: `limit_exceeded`（扫描超过 2 MiB 或某行超过 4096 字节）、`invalid_utf8`、
            `binary_file`、`anchor_ambiguous`、`anchor_not_found`、`timeout`。
        TurnCancelled: 调用方取消。
    """
    if not isinstance(args, ReadFileInputV3) or args.anchor is None:
        return args, None
    # `found` 是锚点所在行号；`scanned` 是已读字节数；`number` 是当前行号。
    found = None
    scanned = number = 0
    while True:
        operation.checkpoint()
        raw = stream.readline(min(MAX_LINE_BYTES + 1, MAX_SCAN_BYTES - scanned + 1))
        scanned += len(raw)
        if scanned > MAX_SCAN_BYTES or len(raw) > MAX_LINE_BYTES:
            raise ReadToolError("limit_exceeded")
        if not raw:
            break
        number += 1
        text = _decode(raw)
        offset = text.find(args.anchor)
        if offset >= 0:
            if found is not None or text.find(args.anchor, offset + 1) >= 0:
                raise ReadToolError("anchor_ambiguous")
            found = number
    if found is None:
        raise ReadToolError("anchor_not_found")
    return args.model_copy(
        update={"start_line": max(1, found - args.lines_before), "anchor": None, "lines_before": 0}
    ), found


def _resolve_fd_anchor(
    fd: int, args: ReadFileInput, operation: ReadOperation
) -> tuple[ReadFileInput, int | None]:
    """在描述符上解析锚点，返回换成start_line的输入与锚点行号，并把读位置移回文件开头。

    没有锚点时原样返回且锚点行号为None；描述符仍归调用方所有。

    Args:
        fd: 目标文件的描述符，读位置在文件开头。
        args: read_file 输入。
        operation: 本次读取的取消与时限。

    Returns:
        `(换算后的输入, 锚点行号或 None)`，见 `_resolve_read_anchor`。

    Raises:
        ReadToolError: 同 `_resolve_read_anchor`。
        TurnCancelled: 调用方取消。
    """
    if not isinstance(args, ReadFileInputV3) or args.anchor is None:
        return args, None
    with os.fdopen(fd, "rb", buffering=8192, closefd=False) as stream:
        resolved = _resolve_read_anchor(stream, args, operation)
    os.lseek(fd, 0, os.SEEK_SET)
    return resolved


def _require_visible_anchor(page: ReadFileOutput, anchor_line: int | None) -> None:
    """锚点行不在返回的页内（max_lines不大于lines_before或字节上限先用尽）时报`anchor_outside_page`。

    Args:
        page: 已读出的一页。
        anchor_line: 锚点所在行号；None 表示没有锚点，不检查。

    Raises:
        ReadToolError: `anchor_outside_page`。
    """
    if anchor_line is not None and not (
        page.end_line is not None and page.start_line <= anchor_line <= page.end_line
    ):
        raise ReadToolError("anchor_outside_page")


def _read_file_page(
    fd: int, args: ReadFileInput, revision: str, operation: ReadOperation
) -> ReadFileOutput:
    """复用旧文本分页规则；FD仍由外层Workspace观察统一拥有和复核。

    从文件开头逐行读到页满为止（见`_collect_page`）。页里没有任何行，并且起始行不是第一行或
    文件不是空文件时，说明`start_line`越过了文件末尾，报`offset_out_of_range`；空文件的第一页
    是合法的空页。

    Args:
        fd: 目标文件的描述符，读位置在文件开头。
        args: read_file 输入；锚点已换算为起始行。
        revision: 这次观察的修订号，写入结果。
        operation: 本次读取的取消与时限。

    Returns:
        一页文本（v1 输出合同）；`next_line` 在截断时为 `end_line + 1`。

    Raises:
        ReadToolError: `offset_out_of_range`；`_collect_page`的`limit_exceeded`与解码错误。
    """

    # 本页文本的字节预算：v2 及以上取 `max_utf8_bytes`，v1 固定 24 KiB。
    text_limit = args.max_utf8_bytes if isinstance(args, ReadFileInputV2) else MAX_TEXT_BYTES
    # 有界预读最多额外8 KiB；closefd=False，不转移FD所有权。
    with os.fdopen(fd, "rb", buffering=8192, closefd=False) as stream:
        page = _collect_page(stream, args, text_limit, operation)
    lines = page.lines
    if not lines and (args.start_line > 1 or page.lines_read > 0):
        raise ReadToolError("offset_out_of_range")
    reason = page.truncation_reason
    return ReadFileOutput(
        path=args.path,
        text="".join(lines),
        start_line=args.start_line,
        end_line=args.start_line + len(lines) - 1 if lines else None,
        utf8_bytes=page.utf8_bytes,
        revision=revision,
        truncated=reason is not None,
        truncation_reason=reason,
        next_line=args.start_line + len(lines) if reason else None,
    )


@dataclass(frozen=True, slots=True)
class _PageLines:
    """一页读取的结果：页内各行、页内UTF-8字节数、一共读过的行数（含页前与触发停止的行）与截断原因。

    Attributes:
        lines: 页内各行的文本，保留行尾换行符。
        utf8_bytes: 页内文本的 UTF-8 字节数之和。
        lines_read: 一共读过的行数，含页前的行与触发停止的那一行；为 0 表示文件是空的。
        truncation_reason: `line_limit`（行数用尽）、`byte_limit`（字节预算用尽）；读到文件末尾
            时为 None。
    """

    lines: list[str]
    utf8_bytes: int
    lines_read: int
    truncation_reason: Literal["line_limit", "byte_limit"] | None


def _collect_page(
    stream: BinaryIO, args: ReadFileInput, text_limit: int, operation: ReadOperation
) -> _PageLines:
    """从`stream`开头逐行读，收集从`start_line`起的一页。

    每读一行前检查一次取消与时限。规则依次是：累计读取超过`MAX_SCAN_BYTES`时报`limit_exceeded`；
    读到文件末尾时停止；页里已有`max_lines`行时停止，原因是`line_limit`（触发停止的这一行不再
    解码）；单行超过`MAX_LINE_BYTES`时报`limit_exceeded`；每一行（包括页前的行）都必须能严格解码；
    加入这一行会让页内字节数超过`text_limit`时停止，原因是`byte_limit`。每次最多读
    `MAX_LINE_BYTES + 1`字节，所以超长行在读满上限加 1 字节时就能被发现，不必读完整行。

    Args:
        stream: 位于文件开头的二进制流。
        args: read_file 输入；使用 `start_line` 与 `max_lines`。
        text_limit: 页内文本的 UTF-8 字节预算。
        operation: 本次读取的取消与时限。

    Returns:
        本页各行、字节数、读过的行数与截断原因。

    Raises:
        ReadToolError: `limit_exceeded`（扫描超过 2 MiB 或某行超过 4096 字节）、`invalid_utf8`、
            `binary_file`、`timeout`。
        TurnCancelled: 调用方取消。
    """
    # `scanned` 是已读字节数（含页前的行）；`returned` 是页内字节数；`line_number` 是当前行号。
    lines: list[str] = []
    scanned = returned = line_number = 0
    while True:
        operation.checkpoint()
        raw = stream.readline(min(MAX_LINE_BYTES + 1, MAX_SCAN_BYTES - scanned + 1))
        scanned += len(raw)
        if scanned > MAX_SCAN_BYTES:
            raise ReadToolError("limit_exceeded")
        if not raw:
            break
        line_number += 1
        if line_number >= args.start_line and len(lines) >= args.max_lines:
            return _PageLines(lines, returned, line_number, "line_limit")
        if len(raw) > MAX_LINE_BYTES:
            raise ReadToolError("limit_exceeded")
        text = _decode(raw)
        if line_number < args.start_line:
            continue
        if returned + len(raw) > text_limit:
            return _PageLines(lines, returned, line_number, "byte_limit")
        returned += len(raw)
        lines.append(text)
    return _PageLines(lines, returned, line_number, None)


def _complete_content_digest(fd: int, file_bytes: int, operation: ReadOperation) -> str:
    """计算有界完整原始摘要；文件增长或缩小不能成为部分成功结果。

    按块读取（每块至多 64 KiB），比剩余字节多读 1 字节：读到的总量超过 `file_bytes`（文件变长）
    或提前读到末尾（文件变短）都失败。

    Args:
        fd: 目标文件的描述符，读位置在文件开头；调用方随后自行把读位置移回开头。
        file_bytes: 观察时的文件大小，单位字节，不超过 2 MiB。
        operation: 本次读取的取消与时限，每块检查一次。

    Returns:
        完整原始内容的 SHA-256 十六进制串。

    Raises:
        ReadToolError: `workspace_changed`（读到的字节数与 `file_bytes` 不符）、`timeout`。
        TurnCancelled: 调用方取消。
    """

    hasher = hashlib.sha256()
    scanned = 0
    while True:
        operation.checkpoint()
        chunk = os.read(fd, min(65536, file_bytes - scanned + 1))
        scanned += len(chunk)
        if scanned > file_bytes or (not chunk and scanned != file_bytes):
            raise ReadToolError("workspace_changed")
        if not chunk:
            return hasher.hexdigest()
        hasher.update(chunk)


def read_complete_bytes(workspace: Workspace, path: str, operation: ReadOperation) -> bytes | None:
    """同一FD观察中读取完整原始字节；超过扫描上限返回None，读取期间变化视为失败。

    供提案修复核对编辑锚点并补 SHA-256；路径策略与链接拒绝与 read_file 相同。

    Args:
        workspace: POSIX 工作区能力。
        path: 文件相对工作区根的路径。
        operation: 本次读取的取消与时限。

    Returns:
        文件的完整原始字节；文件超过 `MAX_SCAN_BYTES`（2 MiB）时为 None。

    Raises:
        ReadToolError: `workspace_changed`（读取期间大小或修订状态变化），以及
            `Workspace.open` 的错误码。
        FileNotFoundError: 文件不存在。
        PermissionError: 无权访问。
        TurnCancelled: 调用方取消。
    """

    with workspace.open(path, operation, directory=False) as fd:
        observed = os.fstat(fd)
        if observed.st_size > MAX_SCAN_BYTES:
            return None
        chunks: list[bytes] = []
        scanned = 0
        while True:
            operation.checkpoint()
            chunk = os.read(fd, min(65536, observed.st_size - scanned + 1))
            scanned += len(chunk)
            if scanned > observed.st_size or (not chunk and scanned != observed.st_size):
                raise ReadToolError("workspace_changed")
            if not chunk:
                break
            chunks.append(chunk)
        if revision_state(observed) != revision_state(os.fstat(fd)):
            raise ReadToolError("workspace_changed")
    return b"".join(chunks)


def file_permission_mode(workspace: Workspace, path: str, operation: ReadOperation) -> int:
    """经同一无链接跟随的打开路径返回普通文件的权限位，不读取内容。

    Args:
        workspace: POSIX 工作区能力。
        path: 文件相对工作区根的路径。
        operation: 本次读取的取消与时限。

    Returns:
        `stat.S_IMODE` 给出的权限位（如 0o644）。

    Raises:
        ReadToolError: `Workspace.open` 的错误码（如 `path_denied`、`wrong_file_type`）。
        FileNotFoundError: 文件不存在。
        PermissionError: 无权访问。
    """

    with workspace.open(path, operation, directory=False) as fd:
        return stat.S_IMODE(os.fstat(fd).st_mode)


def read_file_snapshot(
    workspace: Workspace,
    args: ReadFileInput,
    operation: ReadOperation,
) -> ReadFileSnapshotOutput:
    """在同一FD观察中取得分页与完整前镜像摘要，不改变旧读取API。

    默认运行时的 read_file 走这里。

    流程：
    1. 打开文件，由修订状态计算修订号并与 `expected_revision` 核对；
    2. 文件不超过 2 MiB 时计算完整内容的 SHA-256，再把读位置移回开头；超过时省略摘要；
    3. 有锚点时扫描定位并换算起始行；
    4. 读出一页，锚点行必须在页内；
    5. 再取一次修订状态，与开头不同即失败；
    6. 组装快照输出；离开 `with` 块时 `Workspace.open` 复核路径未被替换。

    Args:
        workspace: POSIX 工作区能力。
        args: 已校验的 read_file 输入（v1、v2 或 v3）。
        operation: 本次读取的取消与时限。

    Returns:
        快照输出：一页文本，加完整文件字节数与摘要状态（`complete` 或 `omitted_limit`）。

    Raises:
        ReadToolError: `page_changed`、`workspace_changed`、`limit_exceeded`、`invalid_utf8`、
            `binary_file`、`offset_out_of_range`、`anchor_not_found`、`anchor_ambiguous`、
            `anchor_outside_page`、`timeout`，以及 `Workspace.open` 的错误码。
        FileNotFoundError: 文件不存在。
        PermissionError: 无权访问。
        TurnCancelled: 调用方取消。
    """

    with workspace.open(args.path, operation, directory=False) as fd:
        observed = os.fstat(fd)
        revision = digest((workspace.scope, args.path, revision_state(observed)))
        _check_revision(args.expected_revision, revision)
        content_sha256 = None
        if observed.st_size <= MAX_SCAN_BYTES:
            content_sha256 = _complete_content_digest(fd, observed.st_size, operation)
            os.lseek(fd, 0, os.SEEK_SET)
        args, anchor_line = _resolve_fd_anchor(fd, args, operation)
        page = _read_file_page(fd, args, revision, operation)
        _require_visible_anchor(page, anchor_line)
        if revision_state(observed) != revision_state(os.fstat(fd)):
            raise ReadToolError("workspace_changed")
        result = ReadFileSnapshotOutput(
            **page.model_dump(),
            file_bytes=observed.st_size,
            content_sha256=content_sha256,
            digest_status="complete" if content_sha256 is not None else "omitted_limit",
        )
    return result
