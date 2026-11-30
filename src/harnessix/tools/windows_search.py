"""Windows原生Glob/Grep：有界遍历、稳定复查与可选Artifact捕获。

与`tools.search`的POSIX实现遵守同一组合同与上限，区别在观察方式：Windows上经`WindowsReadPort`的
句柄观察取得目录成员与文件身份，每个目录在列出并观察完候选文件后再观察一次，前后不同即
`workspace_changed`；文件内容读取时再核对身份与大小。逐行匹配、字面量回退与结果组装复用
`tools.search`。

本模块不负责：句柄级的路径安全与Reparse Point拒绝（见`tools.windows_read_port`与
`workspace.windows`），也不负责Artifact的发布。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Literal

from harnessix.tools import search
from harnessix.tools.contracts import ReadToolError
from harnessix.tools.files import _decode
from harnessix.tools.grep_matcher import LineMatcher, build_line_matcher
from harnessix.tools.patterns import PathPattern, grep_include
from harnessix.tools.search_contracts import (
    IGNORED_DIRECTORIES,
    MAX_SEARCH_DEPTH,
    MAX_SEARCH_ENTRIES,
    MAX_SEARCH_FILE_BYTES,
    MAX_SEARCH_NAMES_BYTES,
    MAX_SEARCH_RECORD_BYTES,
    MAX_SEARCH_TOTAL_BYTES,
    MAX_SNAPSHOT_SEARCH_ENTRIES,
    MAX_SNAPSHOT_SEARCH_NAMES_BYTES,
    MAX_SNAPSHOT_SEARCH_RECORD_BYTES,
    MAX_SNAPSHOT_SEARCH_TOTAL_BYTES,
    GlobInput,
    GlobOutput,
    GrepInput,
    GrepMatch,
    GrepOutput,
    GrepSnapshotInput,
    SearchInput,
    SearchStats,
    SnapshotSearchStats,
)
from harnessix.tools.windows_read_port import (
    Observation,
    WindowsReadPort,
    file_revision,
    relative_path,
    require_kind,
    same_observation,
)
from harnessix.tools.workspace import ReadOperation


@dataclass(slots=True)
class _Scan:
    """一次搜索的可变扫描计数与所用上限，字段与`tools.search`的同名类相同。

    区别只在两处：名字字节数按 UTF-8 编码计（POSIX 按文件系统编码）；不可读的条目来自
    `io_failed` 观察错误（POSIX 来自 `PermissionError`）。

    Attributes:
        entries_scanned: 已计入的目录条目数，包括被忽略与不可读的条目；超过 `max_entries` 时失败。
        files_read: 已读入内容并尝试解码的文件数。
        bytes_read: 本次搜索累计读取的内容字节数；读之前按收集时的大小预判总量上限。
        ignored_entries: 按策略跳过的条目数：被拒绝的路径、默认忽略的目录、链接与特殊条目、
            多硬链接文件。不算缺口。
        unreadable_entries: 观察报 `io_failed` 而跳过的条目数；算缺口。
        oversized_files: 大小超过 `MAX_SEARCH_FILE_BYTES`（2 MiB）而未搜索的文件数；算缺口。
        invalid_utf8_files: 不是合法 UTF-8 而未搜索的文件数；算缺口。
        binary_files: 含控制字符、按二进制处理而未搜索的文件数；算缺口。
        long_lines: UTF-8 字节数超过 `MAX_LINE_BYTES`（4096）而未参与匹配的行数；算缺口。
        names_bytes: 已计入条目名的 UTF-8 字节数之和；超过 `max_names_bytes` 时失败。
        max_entries: 本次搜索的条目数上限：原合同 10000，整仓库合同 200000。
        max_names_bytes: 本次搜索的条目名字节数上限：原合同 2 MiB，整仓库合同 32 MiB。
        max_total_bytes: 本次搜索的内容读取总量上限：原合同 16 MiB，整仓库合同 256 MiB。
        stats_type: `snapshot()` 生成的统计合同类型：`SearchStats` 或 `SnapshotSearchStats`。
    """

    entries_scanned: int = 0
    files_read: int = 0
    bytes_read: int = 0
    ignored_entries: int = 0
    unreadable_entries: int = 0
    oversized_files: int = 0
    invalid_utf8_files: int = 0
    binary_files: int = 0
    long_lines: int = 0
    names_bytes: int = 0
    max_entries: int = 0
    max_names_bytes: int = 0
    max_total_bytes: int = 0
    stats_type: type[SearchStats] = SearchStats

    def snapshot(self) -> SearchStats:
        """按本次合同的统计类型冻结当前计数。

        Returns:
            `stats_type` 的实例，只含 `SearchStats` 的公开计数字段。
        """
        return self.stats_type.model_validate(
            {name: getattr(self, name) for name in SearchStats.model_fields}
        )


def _scan_for(args: SearchInput) -> _Scan:
    """整仓库搜索（search.whole_repository）用整仓库上限，其余沿用原合同上限；运行时读取模块常量。

    Args:
        args: 已通过合同校验的 Glob 或 Grep 输入。

    Returns:
        计数全为 0 的 `_Scan`，上限取值与 `tools.search._scan_for` 相同。
    """
    if search.whole_repository(args):
        return _Scan(
            max_entries=MAX_SNAPSHOT_SEARCH_ENTRIES,
            max_names_bytes=MAX_SNAPSHOT_SEARCH_NAMES_BYTES,
            max_total_bytes=MAX_SNAPSHOT_SEARCH_TOTAL_BYTES,
            stats_type=SnapshotSearchStats,
        )
    return _Scan(
        max_entries=MAX_SEARCH_ENTRIES,
        max_names_bytes=MAX_SEARCH_NAMES_BYTES,
        max_total_bytes=MAX_SEARCH_TOTAL_BYTES,
    )


@dataclass(frozen=True, slots=True)
class _Candidate:
    """收集时观察到的普通文件：路径、身份与大小，读取内容时据此核对未被替换。

    Attributes:
        path: 文件相对工作区根的路径。
        identity: 收集时观察到的对象身份。
        size: 收集时观察到的文件大小，单位字节；也用于预判单文件与总量上限。
    """

    path: str
    identity: tuple[object, ...]
    size: int


class _Records:
    """可见结果的条数与字节预算，规则与`tools.search`的同名类相同。

    Attributes:
        maximum: 可见结果的最大条数，取自 `args.max_results`。
        max_bytes: 可见记录的字节预算：快照与正则 Grep 为 48 KiB，其余为 24 KiB。
        count: 已接受的记录条数。
        bytes: 已接受记录的 UTF-8 字节数之和，每条另加 1 字节换行。
        reason: 第一次拒绝的原因（`result_limit` 或 `output_limit`）；None 表示尚未截断。
    """

    def __init__(self, args: SearchInput) -> None:
        """按输入建立空的可见结果预算。

        Args:
            args: Glob 或 Grep 输入；使用 `max_results`，并按是否为 `GrepSnapshotInput` 选择
                字节预算。
        """
        self.maximum = args.max_results
        self.max_bytes = (
            MAX_SNAPSHOT_SEARCH_RECORD_BYTES
            if isinstance(args, GrepSnapshotInput)
            else MAX_SEARCH_RECORD_BYTES
        )
        self.count = 0
        self.bytes = 0
        self.reason: Literal["result_limit", "output_limit"] | None = None

    def accept(self, encoded: str) -> bool:
        """预算内时计入这条记录并返回True；否则记下截断原因并返回False。

        Args:
            encoded: 一条记录的 JSON 文本，按其 UTF-8 字节数另加 1 计入。

        Returns:
            True 表示记录已计入；False 表示可见结果已截断，原因记在 `reason`。
        """
        # 这条记录占用的字节预算：UTF-8 字节数加 1 字节换行。
        size = len(encoded.encode("utf-8")) + 1
        if self.count >= self.maximum:
            self.reason = "result_limit"
        elif self.bytes + size > self.max_bytes:
            self.reason = "output_limit"
        if self.reason is not None:
            return False
        self.count += 1
        self.bytes += size
        return True


def _candidate(
    port: WindowsReadPort,
    path: str,
    operation: ReadOperation,
    scan: _Scan,
) -> _Candidate | None:
    """收集时观察一个列出的普通文件。

    与POSIX的收集相同：有多个硬链接（或其间被换成Reparse Point）的文件只计入忽略条目，不读，
    也不让整次搜索失败。消失或变成目录仍是workspace_changed。

    Args:
        port: 本次搜索所用的读取端口。
        path: 列出的文件相对工作区根的路径。
        operation: 本次读取的取消与时限。
        scan: 被累加跳过计数的扫描状态。

    Returns:
        带身份与大小的候选；观察报 `path_denied`（计入 `ignored_entries`）或 `io_failed`（计入
        `unreadable_entries`）时为 None。

    Raises:
        ReadToolError: `workspace_changed`（文件消失或类型变化），以及其他错误码（如 `timeout`）
            原样上抛。
        TurnCancelled: 调用方取消。
    """
    try:
        observed = port.observe(
            path, operation, include_content=False, max_bytes=MAX_SEARCH_FILE_BYTES
        )
    except ReadToolError as error:
        if error.code == "path_denied":
            scan.ignored_entries += 1
            return None
        if error.code == "io_failed":
            scan.unreadable_entries += 1
            return None
        if error.code in {"not_found", "wrong_file_type"}:
            raise ReadToolError("workspace_changed") from None
        raise
    if observed.kind != "file":
        raise ReadToolError("workspace_changed")
    return _Candidate(path=path, identity=observed.identity, size=observed.size)


def _collect(
    port: WindowsReadPort,
    args: SearchInput,
    operation: ReadOperation,
    scan: _Scan,
    wanted: Callable[[str], bool],
    descend: Callable[[str], bool] | None = None,
) -> Iterator[_Candidate]:
    """按完整路径的字典序逐个给出候选文件，边遍历边交给调用方（ADR 0162第2版）。

    不符合模式（wanted，按相对搜索起点的路径）的文件只计入扫描条目、不打开：Windows上观察
    一个文件就要打开它并取最终路径，真实的Dify检出16,108个文件里只有2,866个.ts。
    每个目录列出成员、观察完其中的候选文件后即核对目录未变，再按“名称”（目录为“名称/”）的
    顺序给出文件、进入子目录。

    流程：
    1. 校验并规范起点；起点是文件时它就是唯一候选，计 1 个条目后结束；
    2. 起点不是目录时失败；
    3. 递归访问每个目录：观察目录取得成员，逐个计数并筛选，对符合模式的文件观察身份与大小，
       再观察一次目录，与之前不同即失败；然后按排序键给出文件、递归子目录。

    Args:
        port: 本次搜索所用的读取端口。
        args: Glob 或 Grep 输入；使用 `path`（起点）与 `include_ignored`。
        operation: 本次读取的取消与时限。
        scan: 被累加计数的扫描状态。
        wanted: 判断文件（相对起点的路径）是否需要观察；返回 False 的文件只计入条目数。
        descend: 判断子目录（相对起点的路径）下是否可能有命中，返回 False 的子树不进入；
            None 表示进入全部子目录。

    Yields:
        符合 `wanted` 的候选文件，按完整相对路径的字典序。

    Raises:
        ReadToolError: `path_denied`（起点被拒绝）、`not_found`、`wrong_file_type`（起点不是
            文件也不是目录）、`limit_exceeded`（深度超过 32、条目数或名字字节数超限）、
            `workspace_changed`、`io_failed`（起点目录无法列出）、`timeout`。
        TurnCancelled: 调用方取消。
    """
    root = port.path(args.path)
    observed = port.observe(root, operation, include_content=False)
    if observed.kind == "file":
        scan.entries_scanned = 1
        scan.names_bytes = len(root.rsplit("/", 1)[-1].encode("utf-8"))
        yield _Candidate(path=root, identity=observed.identity, size=observed.size)
        return
    require_kind(observed, "directory")

    def visit(path: str, depth: int) -> Iterator[_Candidate]:
        """访问一个目录：观察、筛选、复查目录未变，再按顺序给出文件并递归子目录。

        Args:
            path: 目录相对工作区根的路径。
            depth: 相对起点的深度，起点为 0。

        Yields:
            该目录之下的候选文件，按完整相对路径的字典序。
        """
        # 子目录无法读取（io_failed）时计入unreadable_entries并跳过，不让整次搜索失败。
        operation.checkpoint()
        if depth > MAX_SEARCH_DEPTH:
            raise ReadToolError("limit_exceeded")
        # `before` 是这个目录的第一次观察；起点目录复用前面已做的观察。
        before = (
            observed
            if depth == 0 and path == root
            else port.observe(path, operation, include_content=False)
        )
        require_kind(before, "directory")
        if before.entries is None:
            raise ReadToolError("io_failed")
        # `members` 收集要继续处理的成员：`(排序键, 子目录路径或候选文件)`。
        members: list[tuple[str, str | _Candidate]] = []
        for name, kind in before.entries:
            relative = _scan_entry(port, args, path, name, kind, operation, scan)
            if relative is None:
                continue
            if kind == "directory":
                members.append((name + "/", relative))
            elif kind == "file" and wanted(relative_path(relative, root)):
                found = _candidate(port, relative, operation, scan)
                if found is not None:
                    members.append((name, found))
        # 观察完候选文件后再观察一次目录：成员在此期间增删或目录被替换都不能当作完整遍历。
        after = port.observe(path, operation, include_content=False)
        if not same_observation(before, after):
            raise ReadToolError("workspace_changed")
        for _, member in sorted(members, key=lambda item: item[0]):
            if isinstance(member, _Candidate):
                yield member
                continue
            if descend is not None and not descend(relative_path(member, root)):
                continue  # 子树里不可能有命中（Glob的固定目录前缀，ADR 0165）
            try:
                yield from visit(member, depth + 1)
            except ReadToolError as error:
                if error.code != "io_failed":
                    raise
                scan.unreadable_entries += 1

    yield from visit(root, 0)


def _scan_entry(
    port: WindowsReadPort,
    args: SearchInput,
    parent: str,
    name: str,
    kind: str,
    operation: ReadOperation,
    scan: _Scan,
) -> str | None:
    """计入一个目录成员并返回其相对工作区根的路径；被策略拒绝、被忽略或不是文件与目录时返回None。

    Args:
        port: 提供读取策略的端口。
        args: Glob 或 Grep 输入；使用 `include_ignored`。
        parent: 成员所在目录，相对工作区根；“.”表示根。
        name: 成员名（长名称）。
        kind: 目录观察给出的成员类型：`file`、`directory`、`symlink` 或 `special`。
        operation: 本次读取的取消与时限。
        scan: 被累加计数的扫描状态。

    Returns:
        成员相对工作区根的路径；路径被读取策略拒绝、是默认忽略的目录（`include_ignored` 为
        False 时）、或类型是链接与特殊条目时计入 `ignored_entries` 并返回 None。

    Raises:
        ReadToolError: `limit_exceeded`，扫描条目数或名字字节数超过本次上限；`timeout`。
        TurnCancelled: 调用方取消。
    """
    operation.checkpoint()
    scan.entries_scanned += 1
    scan.names_bytes += len(name.encode("utf-8"))
    if scan.entries_scanned > scan.max_entries or scan.names_bytes > scan.max_names_bytes:
        raise ReadToolError("limit_exceeded")
    relative = name if parent == "." else f"{parent}/{name}"
    try:
        port.policy.parts(relative)
    except ReadToolError:
        scan.ignored_entries += 1
        return None
    if kind == "directory" and not args.include_ignored and name.casefold() in IGNORED_DIRECTORIES:
        scan.ignored_entries += 1
        return None
    if kind not in {"directory", "file"}:
        scan.ignored_entries += 1
        return None
    return relative


def _stable_metadata(
    port: WindowsReadPort,
    candidate: _Candidate,
    operation: ReadOperation,
) -> Observation:
    """不读内容地再观察一次候选文件，身份或大小与收集时不同即报`workspace_changed`。

    Args:
        port: 本次搜索所用的读取端口。
        candidate: 收集时观察到的候选文件。
        operation: 本次读取的取消与时限。

    Returns:
        不含内容的文件观察。

    Raises:
        ReadToolError: `workspace_changed`（消失、类型变化、身份或大小不同）、`io_failed`、
            `timeout`，以及其他映射后的错误码。
        TurnCancelled: 调用方取消。
    """
    observed = port.observe_candidate(
        candidate.path,
        operation,
        content=False,
        max_bytes=MAX_SEARCH_FILE_BYTES,
    )
    if observed.identity != candidate.identity or observed.size != candidate.size:
        raise ReadToolError("workspace_changed")
    return observed


def _capture_status(
    capture: search.SearchCapture | None,
    scan: _Scan,
    records: _Records,
) -> tuple[SearchStats, bool]:
    """冻结统计并返回(统计, scan_complete)；有捕获时按是否有缺口设置其`complete`。

    Args:
        capture: 整次搜索的 Artifact 捕获；None 表示不另存。
        scan: 本次扫描状态。
        records: 可见结果预算，提供截断原因。

    Returns:
        `(冻结的统计, 是否完整)`；只有未截断且没有缺口时第二项为 True。
    """
    stats = scan.snapshot()
    if capture is not None:
        capture.complete = not stats.has_gaps
    return stats, records.reason is None and not stats.has_gaps


def glob_files(
    port: WindowsReadPort,
    args: GlobInput,
    operation: ReadOperation,
    *,
    capture: search.SearchCapture | None,
) -> GlobOutput:
    """返回模式匹配路径，并在加入结果前复查文件身份。

    流程：
    1. 先完整遍历起点，只观察符合模式的文件，整仓库 Glob 只进入可能有命中的目录；
    2. 按路径顺序再观察每个匹配文件的元数据，身份或大小变化即失败，`io_failed` 只计入缺口；
    3. 有捕获时每个匹配都写入捕获，可见结果按预算截断；没有捕获时预算用尽即停止；
    4. 冻结统计并组装输出；有捕获时扫描无缺口才把捕获标为完整。

    Args:
        port: 本次搜索所用的读取端口。
        args: 已通过合同校验的 Glob 输入。
        operation: 本次读取的取消与时限。
        capture: 收集全部匹配路径的 Artifact 捕获；None 表示不另存。

    Returns:
        原 Glob 为 `GlobOutput`，整仓库 Glob 为 `WholeRepositoryGlobOutput`。

    Raises:
        ReadToolError: `limit_exceeded`（遍历超限或捕获超限）、`workspace_changed`、`timeout`，
            以及起点的 `path_denied`、`not_found`、`wrong_file_type`。
        TurnCancelled: 调用方取消。
    """

    scan, pattern, records = _scan_for(args), PathPattern(args.pattern), _Records(args)
    paths: list[str] = []
    root, walk = port.path(args.path), search.glob_walk(args, pattern)
    # Glob 先遍历完再逐个复查；遍历时只观察符合模式的文件。
    for candidate in list(_collect(port, args, operation, scan, pattern.matches, walk.descend)):
        operation.checkpoint()
        if not pattern.matches(relative_path(candidate.path, root)):
            continue
        try:
            _stable_metadata(port, candidate, operation)
        except ReadToolError as error:
            if error.code != "io_failed":
                raise
            scan.unreadable_entries += 1
            continue
        encoded = json.dumps(candidate.path, ensure_ascii=False)
        if capture is not None:
            capture.append(encoded)
        if records.accept(encoded):
            paths.append(candidate.path)
        elif capture is None:
            break
    stats, complete = _capture_status(capture, scan, records)
    return walk.output(
        path=args.path,
        paths=tuple(paths),
        stats=stats,
        scan_complete=complete,
        truncated=records.reason is not None,
        truncation_reason=records.reason,
    )


def _decode_search(content: bytes, scan: _Scan) -> str | None:
    """解码文件内容；不是UTF-8或是二进制时计入统计并返回None。

    Args:
        content: 文件的完整内容。
        scan: 被累加跳过计数的扫描状态。

    Returns:
        解码后的文本；不是合法 UTF-8（计入 `invalid_utf8_files`）或含控制字符（计入
        `binary_files`）时为 None。
    """
    try:
        return _decode(content)
    except ReadToolError as error:
        if error.code == "invalid_utf8":
            scan.invalid_utf8_files += 1
        elif error.code == "binary_file":
            scan.binary_files += 1
        else:
            raise
        return None


def _candidate_content(
    port: WindowsReadPort, candidate: _Candidate, operation: ReadOperation
) -> Observation:
    """读取候选文件的内容并核对身份与大小未变；不一致或读时超限都报`workspace_changed`。

    Args:
        port: 本次搜索所用的读取端口。
        candidate: 收集时观察到的候选文件。
        operation: 本次读取的取消与时限。

    Returns:
        带完整内容的文件观察。

    Raises:
        ReadToolError: `workspace_changed`（消失、类型变化、读时超过 2 MiB、身份或大小不同）、
            `io_failed`、`timeout`。
        TurnCancelled: 调用方取消。
    """
    try:
        observed = port.observe_candidate(
            candidate.path,
            operation,
            content=True,
            max_bytes=MAX_SEARCH_FILE_BYTES,
        )
    except ReadToolError as error:
        # 收集时未超上限，读时超了：文件在其间变化。
        if error.code == "limit_exceeded":
            raise ReadToolError("workspace_changed") from None
        raise
    if candidate.identity != observed.identity or candidate.size != observed.size:
        raise ReadToolError("workspace_changed")
    return observed


def _load_text(
    port: WindowsReadPort,
    candidate: _Candidate,
    operation: ReadOperation,
    scan: _Scan,
) -> tuple[Observation, str] | None:
    """读取并解码一个候选文件；过大、无权读取、不是UTF-8或是二进制时计入统计并返回None。

    流程：
    1. 收集时的大小超过单文件上限时计入 `oversized_files`，不读；
    2. 加上这个文件会超过读取总量上限时整次失败；
    3. 读取内容并核对身份与大小；`io_failed` 计入 `unreadable_entries` 并跳过；
    4. 计入读取量并解码。

    Args:
        port: 本次搜索所用的读取端口。
        candidate: 收集时观察到的候选文件。
        operation: 本次读取的取消与时限。
        scan: 被累加读取量与跳过计数的扫描状态。

    Returns:
        `(带内容的观察, 文本)`；跳过时为 None。

    Raises:
        ReadToolError: `limit_exceeded`（本次搜索的读取总量超限）、`workspace_changed`；
            `io_failed`（观察成功却没有内容）；`timeout`。
        TurnCancelled: 调用方取消。
    """
    # 大小上限用收集时记下的大小，读内容时照旧核对身份与大小，不为核对元数据再多打开一次
    # （ADR 0160 第 3 版）。
    if candidate.size > MAX_SEARCH_FILE_BYTES:
        scan.oversized_files += 1
        return None
    if scan.bytes_read + candidate.size > scan.max_total_bytes:
        raise ReadToolError("limit_exceeded")
    try:
        observed = _candidate_content(port, candidate, operation)
    except ReadToolError as error:
        if error.code != "io_failed":
            raise
        scan.unreadable_entries += 1
        return None
    if observed.content is None:
        raise ReadToolError("io_failed")
    scan.files_read += 1
    scan.bytes_read += len(observed.content)
    text = _decode_search(observed.content, scan)
    return None if text is None else (observed, text)


def _append_matches(
    port: WindowsReadPort,
    candidate: _Candidate,
    observed: Observation,
    text: str,
    args: GrepInput,
    operation: ReadOperation,
    scan: _Scan,
    records: _Records,
    matches: list[GrepMatch],
    capture: search.SearchCapture | None,
    matcher: LineMatcher,
    fallback: search.LiteralFallback | None = None,
) -> None:
    """把一个文件的命中计入结果与捕获；还没有任何正则命中时，同一内容也交给字面量回退。

    Args:
        port: 本次搜索所用的读取端口，用于计算修订号。
        candidate: 被搜索的候选文件。
        observed: 带内容的文件观察。
        text: 解码后的文件文本。
        args: 本次 Grep 的输入。
        operation: 本次读取的取消与时限。
        scan: 累加超长行计数的扫描状态。
        records: 主扫描的可见结果预算。
        matches: 主扫描已接受的可见命中，本函数向其末尾追加。
        capture: 整次搜索的 Artifact 捕获；None 表示不另存。
        matcher: 按 `args` 构建的逐行匹配器。
        fallback: 字面量回退收集器；None 表示本次查询没有回退。

    Raises:
        ReadToolError: `limit_exceeded`（捕获超限）、`io_failed`（观察没有内容）、`timeout`。
        RegexSearchError: 单行匹配超时。
        TurnCancelled: 调用方取消。
    """
    # 快照 Grep 计算修订号（含整份内容的 SHA-256）前后各检查一次取消与时限。
    if isinstance(args, GrepSnapshotInput):
        operation.checkpoint()
    revision = file_revision(port, candidate.path, observed)
    if isinstance(args, GrepSnapshotInput):
        operation.checkpoint()
    for hit in search.grep_line_matches(
        candidate.path,
        revision,
        text,
        args,
        operation,
        scan,
        content=observed.content,
        matcher=matcher,
    ):
        encoded = hit.model_dump_json()
        if capture is not None:
            capture.append(encoded)
        if records.accept(encoded):
            matches.append(hit)
        elif capture is None:
            break
    if fallback is not None and not matches:
        fallback.observe(
            search.grep_line_matches(
                candidate.path,
                revision,
                text,
                fallback.args,
                operation,
                search.LineGaps(),
                content=observed.content,
                matcher=fallback.matcher,
            )
        )


def _included(
    port: WindowsReadPort, args: GrepInput, operation: ReadOperation, scan: _Scan
) -> Iterator[_Candidate]:
    """要搜索的文件，规则与POSIX端的select_included相同（ADR 0129），筛选在收集时完成。

    起点本身是文件时不按include筛选；起点下有文件却无一符合include时如实失败，
    一个文件也没搜的空结果会被读成“文件里没有”。不符合include的文件不打开。
    快照与正则Grep边遍历边给出（ADR 0162第2版）；其余Grep先遍历完。

    起点是文件时 `_collect` 不调用 `wanted`，`seen` 保持 0，所以不会报“没有文件被搜索”。

    Args:
        port: 本次搜索所用的读取端口。
        args: 本次 Grep 的输入；使用 `include`（快照与正则 Grep 不含“/”时按文件名匹配）。
        operation: 本次读取的取消与时限。
        scan: 被累加计数的扫描状态。

    Yields:
        要搜索的候选文件，按完整相对路径的字典序。

    Raises:
        ReadToolError: `no_files_searched`（遍历过文件却无一符合 include），以及 `_collect` 的
            错误码。调用方提前停止取用时（时限或结果上限）不做这项判断。
        TurnCancelled: 调用方取消。
    """
    # `seen` 是交给 `wanted` 判断过的文件数，`found` 是给出的候选数。
    pattern, seen, found = grep_include(args), 0, 0

    def wanted(path: str) -> bool:
        """计入一个被判断的文件，并返回它是否符合 include。

        Args:
            path: 文件相对搜索起点的路径。

        Returns:
            符合 include 时为 True。
        """
        nonlocal seen
        seen += 1
        return pattern.matches(path)

    walk = _collect(port, args, operation, scan, wanted)
    for candidate in walk if isinstance(args, GrepSnapshotInput) else list(walk):
        found += 1
        yield candidate
    if seen and not found:
        raise ReadToolError("no_files_searched")


def grep_files(
    port: WindowsReadPort,
    args: GrepInput,
    operation: ReadOperation,
    *,
    capture: search.SearchCapture | None,
) -> GrepOutput:
    """共享匹配器查找文本行，逐文件执行元数据—内容双重观察；字面量回退规则与POSIX端相同。

    流程：
    1. 先构建匹配器，正则无效时在读任何文件之前失败；建立字面量回退与预算；
    2. 按 include 逐个取候选，读取内容（核对身份与大小）并收集命中；
    3. 没有捕获时可见结果预算用完即停止；有捕获时读完整个范围；
    4. 快照与正则 Grep 超时而已有命中时返回这些命中，其余读取错误原样上抛；
    5. 冻结统计；有捕获时无缺口且未超时才标为完整；由 `search.grep_result` 组装输出。

    Args:
        port: 本次搜索所用的读取端口。
        args: 已通过合同校验的 Grep 输入。
        operation: 本次读取的取消与时限。
        capture: 收集全部命中的 Artifact 捕获；None 表示不另存。

    Returns:
        原字面量 Grep 为 `GrepOutput`，快照与正则 Grep 为 `GrepSnapshotOutput`。

    Raises:
        ReadToolError: `no_files_searched`、`limit_exceeded`、`workspace_changed`、`timeout`
            （没有可返回的命中时），以及起点的错误码。
        RegexSearchError: `tool_regex_unavailable`、`tool_regex_invalid`、`tool_regex_timeout`。
        TurnCancelled: 调用方取消。
    """

    matcher = build_line_matcher(args, operation)
    fallback = search.LiteralFallback.start(args, operation, capture)
    scan, records = _scan_for(args), _Records(args)
    matches: list[GrepMatch] = []
    timed_out = False
    try:
        for candidate in _included(port, args, operation, scan):
            operation.checkpoint()
            loaded = _load_text(port, candidate, operation, scan)
            if loaded is not None:
                observed, text = loaded
                _append_matches(
                    port,
                    candidate,
                    observed,
                    text,
                    args,
                    operation,
                    scan,
                    records,
                    matches,
                    capture,
                    matcher,
                    fallback,
                )
            if records.reason is not None and capture is None:
                break
    except ReadToolError as error:
        if not search.timed_out_with_results(error, args, matches, fallback):
            raise
        timed_out = True
    stats, _ = _capture_status(capture, scan, records)
    if capture is not None and timed_out:
        capture.complete = False
    return search.grep_result(
        args, stats, matches, records.reason, fallback, capture, timed_out=timed_out
    )
