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
    ReadFileInputV4,
    ReadFileOutput,
    ReadFileSnapshotOutput,
    ReadFileViewOutput,
    ReadToolError,
)
from harnessix.tools.definition_view import definition_page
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
    """列出一个稳定目录快照，并在返回前复查目录身份。"""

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
    """读取UTF-8文本页并绑定文件内容revision。"""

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
    """Windows没有POSIX权限位：普通文件按0644记，与Windows工作区事务的约定相同（不模拟可执行位）。"""

    observed = port.observe(port.path(path), operation, include_content=False)
    require_kind(observed, "file")
    return 0o644


def read_complete_bytes(port: WindowsReadPort, path: str, operation: ReadOperation) -> bytes:
    """同一原生稳定观察中的完整原始字节；超过扫描上限按limit_exceeded失败。"""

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
    """从同一原生稳定字节观察生成文本页及完整摘要，保留原快照上限。"""

    path = port.path(args.path)
    observed = port.observe(path, operation, max_bytes=MAX_SCAN_BYTES)
    if isinstance(args, ReadFileInputV4) and args.view == "definition":
        return _read_definition_snapshot(port, path, args, observed, operation)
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


def _read_definition_snapshot(
    port: WindowsReadPort,
    path: str,
    args: ReadFileInputV4,
    observed: Observation,
    operation: ReadOperation,
) -> ReadFileViewOutput:
    require_kind(observed, "file")
    if observed.content is None or len(observed.content) != observed.size:
        raise ReadToolError("io_failed")
    revision = file_revision(port, path, observed)
    _check_revision(args.expected_revision, revision)
    if not args.path.endswith((".py", ".pyi")):
        raise ReadToolError("definition_unavailable")
    with io.BytesIO(observed.content) as stream:
        _, anchor_line = _resolve_read_anchor(stream, args, operation)
    if anchor_line is None:
        raise ReadToolError("definition_unavailable")
    return definition_page(observed.content, args, anchor_line, revision, operation, _decode)
