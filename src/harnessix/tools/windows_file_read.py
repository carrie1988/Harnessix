"""Windows原生List/Read工具实现，复用公共分页与revision合同。"""

from __future__ import annotations

import hashlib
import io
from typing import Literal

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
    ReadFileOutput,
    ReadFileSnapshotOutput,
    ReadToolError,
)
from harnessix.tools.files import (
    _check_revision,
    _decode,
    _require_visible_anchor,
    _resolve_read_anchor,
)
from harnessix.tools.windows_read_port import (
    Observation,
    WindowsReadPort,
    file_revision,
    require_kind,
    same_observation,
)
from harnessix.tools.workspace import ReadOperation


def list_files(
    port: WindowsReadPort,
    args: ListFilesInput,
    operation: ReadOperation,
) -> ListFilesOutput:
    """列出一个稳定目录快照，并在返回前复查目录身份。

    流程：
    1. 校验路径并观察目录，取得全部成员；
    2. 逐个计数（被拒绝的名字也计入），超过 10000 个或名字合计超过 2 MiB 时失败；跳过被读取
       策略拒绝的名字；
    3. 按名字排序，由工作区范围、路径、目录身份与可见条目的名字和类型计算修订号，与
       `expected_revision` 核对；
    4. 切出一页；`offset` 超过条目数时失败；
    5. 再观察一次目录，与第一次不同即失败。

    Args:
        port: Windows 读取端口。
        args: 已校验的 list_files 输入。
    operation: 本次读取的取消与时限。

    Returns:
        一页目录条目。

    Raises:
        ReadToolError: `path_denied`、`not_found`、`wrong_file_type`、`io_failed`（目录没有成员
            列表）、`limit_exceeded`、`page_changed`、`offset_out_of_range`、`workspace_changed`、
            `timeout`。
        TurnCancelled: 调用方取消。
    """

    path = port.path(args.path)
    observed = port.observe(path, operation, include_content=False)
    require_kind(observed, "directory")
    if observed.entries is None:
        raise ReadToolError("io_failed")
    entries: list[DirectoryEntry] = []
    scanned_bytes = 0
    for count, (name, kind) in enumerate(observed.entries, start=1):
        operation.checkpoint()
        scanned_bytes += len(name.encode("utf-8"))
        if count > MAX_DIRECTORY_ENTRIES or scanned_bytes > MAX_SCAN_BYTES:
            raise ReadToolError("limit_exceeded")
        relative = name if path == "." else f"{path}/{name}"
        try:
            port.policy.parts(relative)
        except ReadToolError:
            continue
        entries.append(DirectoryEntry(name=name, kind=kind))
    entries.sort(key=lambda entry: entry.name)
    revision = digest(
        (
            port.scope,
            path,
            observed.identity,
            tuple((entry.name, entry.kind) for entry in entries),
        )
    )
    _check_revision(args.expected_revision, revision)
    if args.offset > len(entries):
        raise ReadToolError("offset_out_of_range")
    page = tuple(entries[args.offset : args.offset + args.limit])
    next_offset = args.offset + len(page)
    truncated = next_offset < len(entries)
    after = port.observe(path, operation, include_content=False)
    if not same_observation(observed, after):
        raise ReadToolError("workspace_changed")
    return ListFilesOutput(
        path=args.path,
        entries=page,
        revision=revision,
        truncated=truncated,
        next_offset=next_offset if truncated else None,
    )


def _read_lines(
    content: bytes,
    args: ReadFileInput,
    operation: ReadOperation,
) -> tuple[list[str], int, int, Literal["line_limit", "byte_limit"] | None]:
    """按与`files._read_file_page`相同的分页规则切出一页。

    Args:
        content: 文件的完整原始字节（同一次稳定观察）。
        args: read_file 输入，锚点已换算为起始行。
    operation: 本次读取的取消与时限。

    Raises:
        ReadToolError: `limit_exceeded`（扫描超过 2 MiB 或某行超过 4096 字节）、`invalid_utf8`、
            `binary_file`、`timeout`。
        TurnCancelled: 调用方取消。

    Returns:
        (本页各行, 本页字节数, 已扫描到的行号, 截断原因)。
    """
    # `text_limit` 是本页字节预算；`scanned` 是已读字节数；`returned` 是页内字节数。
    lines: list[str] = []
    text_limit = args.max_utf8_bytes if isinstance(args, ReadFileInputV2) else MAX_TEXT_BYTES
    scanned = returned = line_number = 0
    reason: Literal["line_limit", "byte_limit"] | None = None
    with io.BytesIO(content) as stream:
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
                reason = "line_limit"
                break
            if len(raw) > MAX_LINE_BYTES:
                raise ReadToolError("limit_exceeded")
            text = _decode(raw)
            if line_number < args.start_line:
                continue
            if returned + len(raw) > text_limit:
                reason = "byte_limit"
                break
            returned += len(raw)
            lines.append(text)
    return lines, returned, line_number, reason


def read_file(
    port: WindowsReadPort,
    args: ReadFileInput,
    operation: ReadOperation,
) -> ReadFileOutput:
    """读取UTF-8文本页并绑定文件内容revision。

    Args:
        port: Windows 读取端口。
        args: 已校验的 read_file 输入。
    operation: 本次读取的取消与时限。

    Returns:
        一页文本（v1 输出合同）。
    """

    path = port.path(args.path)
    observed = port.observe(path, operation, max_bytes=MAX_SCAN_BYTES)
    return _read_file_page(port, path, args, observed, operation)


def _read_file_page(
    port: WindowsReadPort,
    path: str,
    args: ReadFileInput,
    observed: Observation,
    operation: ReadOperation,
) -> ReadFileOutput:
    """在一次完整内容观察上核对revision、解析锚点并切出文本页。

    Args:
        port: Windows 读取端口，用于计算修订号。
        path: 规范后的文件路径。
        args: read_file 输入。
        observed: 带完整内容的文件观察。
    operation: 本次读取的取消与时限。

    Returns:
        一页文本（v1 输出合同）。

    Raises:
        ReadToolError: `not_found`、`wrong_file_type`、`io_failed`（内容缺失或长度与大小不符）、
            `page_changed`、`offset_out_of_range`、锚点相关错误码，以及分页的错误码。
        TurnCancelled: 调用方取消。
    """
    require_kind(observed, "file")
    if observed.content is None or len(observed.content) != observed.size:
        raise ReadToolError("io_failed")
    revision = file_revision(port, path, observed)
    _check_revision(args.expected_revision, revision)
    with io.BytesIO(observed.content) as stream:
        args, anchor_line = _resolve_read_anchor(stream, args, operation)
    lines, returned, line_number, reason = _read_lines(observed.content, args, operation)
    if not lines and (args.start_line > 1 or line_number > 0):
        raise ReadToolError("offset_out_of_range")
    page = ReadFileOutput(
        path=args.path,
        text="".join(lines),
        start_line=args.start_line,
        end_line=args.start_line + len(lines) - 1 if lines else None,
        utf8_bytes=returned,
        revision=revision,
        truncated=reason is not None,
        truncation_reason=reason,
        next_line=args.start_line + len(lines) if reason else None,
    )
    _require_visible_anchor(page, anchor_line)
    return page


def regular_file_mode(port: WindowsReadPort, path: str, operation: ReadOperation) -> int:
    """Windows没有POSIX权限位：普通文件按0644记，与Windows工作区事务的约定相同（不模拟可执行位）。

    Args:
        port: Windows 读取端口。
        path: 文件相对工作区根的路径。
    operation: 本次读取的取消与时限。

    Returns:
        0o644。

    Raises:
        ReadToolError: `path_denied`、`not_found`、`wrong_file_type`，以及观察映射后的错误码。
    """

    observed = port.observe(port.path(path), operation, include_content=False)
    require_kind(observed, "file")
    return 0o644


def read_complete_bytes(port: WindowsReadPort, path: str, operation: ReadOperation) -> bytes:
    """同一原生稳定观察中的完整原始字节；超过扫描上限按limit_exceeded失败。

    Args:
        port: Windows 读取端口。
        path: 文件相对工作区根的路径。
    operation: 本次读取的取消与时限。

    Returns:
        文件的完整原始字节。

    Raises:
        ReadToolError: `limit_exceeded`（超过 2 MiB）、`io_failed`（内容缺失或长度不符），以及
            路径与观察的错误码。
    """

    observed = port.observe(port.path(path), operation, max_bytes=MAX_SCAN_BYTES)
    require_kind(observed, "file")
    if observed.content is None or len(observed.content) != observed.size:
        raise ReadToolError("io_failed")
    return observed.content


def read_file_snapshot(
    port: WindowsReadPort,
    args: ReadFileInput,
    operation: ReadOperation,
) -> ReadFileSnapshotOutput:
    """从同一原生稳定字节观察生成文本页及完整摘要，保留原快照上限。

    与 POSIX 不同，超过 2 MiB 的文件在观察时就失败（`limit_exceeded`），不返回省略摘要的页。

    Args:
        port: Windows 读取端口。
        args: 已校验的 read_file 输入。
    operation: 本次读取的取消与时限。

    Returns:
        快照输出，`digest_status` 总是 `complete`。

    Raises:
        ReadToolError: 同 `_read_file_page`，以及观察的 `limit_exceeded`、`timeout`。
        TurnCancelled: 调用方取消。
    """

    path = port.path(args.path)
    observed = port.observe(path, operation, max_bytes=MAX_SCAN_BYTES)
    page = _read_file_page(port, path, args, observed, operation)
    assert observed.content is not None
    operation.checkpoint()
    content_sha256 = hashlib.sha256(observed.content).hexdigest()
    operation.checkpoint()
    return ReadFileSnapshotOutput(
        **page.model_dump(),
        file_bytes=observed.size,
        content_sha256=content_sha256,
        digest_status="complete",
    )
