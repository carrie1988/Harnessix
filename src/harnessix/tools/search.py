"""内置Coding Tool：执行有界文件发现、Glob与文本搜索。

POSIX上glob与grep的实现。遍历经`Workspace`逐段无链接跟随地打开目录，按完整路径的字典序给出候选
文件；每个候选再打开一次并核对身份，遍历后被替换的文件报`workspace_changed`。逐行匹配、预览截取、
字面量回退与结果组装也在这里，Windows实现（`tools.windows_search`）复用它们。

本模块不负责：路径校验（见`tools.workspace`）、模式与include的匹配规则（见`tools.patterns`）、
正则引擎（见`tools.grep_matcher`）和Artifact的发布（只把完整记录收进`SearchCapture`）。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal, Protocol

from harnessix.artifacts.contracts import MAX_ARTIFACT_BYTES, MAX_ARTIFACT_RECORDS
from harnessix.domain.digests import digest
from harnessix.tools.contracts import MAX_LINE_BYTES, ReadToolError
from harnessix.tools.files import _decode
from harnessix.tools.grep_matcher import (
    LineMatcher,
    build_line_matcher,
    literal_fallback_args,
    whole_text_decides,
)
from harnessix.tools.patterns import PathPattern, included_while_walking, relative_to_start
from harnessix.tools.search_contracts import (
    IGNORED_DIRECTORIES,
    MAX_MATCH_BYTES,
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
    GrepContext,
    GrepContextLine,
    GrepInput,
    GrepMatch,
    GrepOutput,
    GrepSnapshotContext,
    GrepSnapshotInput,
    GrepSnapshotMatch,
    GrepSnapshotOutput,
    SearchInput,
    SearchStats,
    SnapshotSearchStats,
    WholeRepositoryGlobInput,
    WholeRepositoryGlobOutput,
)
from harnessix.tools.workspace import ReadOperation, Workspace, identity, revision_state


class SearchCapture:
    """预览之外的记录仍有硬上限；不将超过预算的前缀当作完整正文。

    收集一次搜索的全部结果记录（每条一行JSON），供运行时另存为Artifact。`complete`由搜索在结束时
    设置：只有扫描没有缺口、也没有因时限提前结束时才为真。只在一次搜索内由一个线程使用。
    """

    def __init__(self) -> None:
        self.body = bytearray()
        self.records = 0
        self.complete = False

    def append(self, encoded: str) -> None:
        """追加一条已编码的记录。

        Raises:
            ReadToolError: `limit_exceeded`，超过Artifact的字节数或记录数上限；此时整次搜索失败，
                不返回部分结果。
        """
        data = (encoded + "\n").encode("utf-8")
        if len(self.body) + len(data) > MAX_ARTIFACT_BYTES or self.records >= MAX_ARTIFACT_RECORDS:
            raise ReadToolError("limit_exceeded")
        self.body.extend(data)
        self.records += 1


@dataclass
class _Scan:
    """一次搜索的可变扫描计数与所用上限；结束时用`snapshot()`冻结为公开统计。"""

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
        """按本次合同的统计类型返回当前计数；只包含公开字段。"""
        return self.stats_type.model_validate(
            {name: getattr(self, name) for name in SearchStats.model_fields}
        )


def whole_repository(args: SearchInput) -> bool:
    """快照与正则Grep、以及同一模式下的Glob（ADR 0165）用整仓库上限；其余沿用原合同上限。"""
    return isinstance(args, GrepSnapshotInput | WholeRepositoryGlobInput)


def glob_walk(args: GlobInput, pattern: PathPattern) -> GlobWalk:
    """整仓库Glob只进入可能有命中的目录并输出整仓库统计；原Glob的遍历与输出合同不变。"""
    if isinstance(args, WholeRepositoryGlobInput):
        return GlobWalk(pattern.may_contain, WholeRepositoryGlobOutput)
    return GlobWalk(None, GlobOutput)


@dataclass(frozen=True, slots=True)
class GlobWalk:
    """一种Glob合同的遍历方式与输出类型。

    Attributes:
        descend: 判断某个目录（相对起点）之下是否可能有命中；None表示进入全部目录。
        output: 结果合同类型。
    """

    descend: Callable[[str], bool] | None
    output: type[GlobOutput]


def _scan_for(args: SearchInput) -> _Scan:
    """整仓库搜索用整仓库上限，其余沿用原合同上限；运行时读取模块常量。"""
    if whole_repository(args):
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


@dataclass(frozen=True)
class _Candidate:
    """遍历时看到的一个条目：相对工作区根的路径与当时`lstat`的结果，用于再次打开时核对身份。"""

    path: str
    info: os.stat_result


@contextmanager
def _open_candidate(
    workspace: Workspace, node: _Candidate, operation: ReadOperation, *, directory: bool
) -> Iterator[int]:
    """打开遍历时看到的条目并确认仍是同一个对象。

    条目已消失、变成被拒绝的路径或换了类型，说明遍历与读取之间工作区被改动，一律报
    `workspace_changed`；`PermissionError`原样上抛，由调用方计入unreadable_entries。
    """
    try:
        with workspace.open(node.path, operation, directory=directory) as fd:
            if identity(os.fstat(fd)) != identity(node.info):
                raise ReadToolError("workspace_changed")
            yield fd
    except FileNotFoundError:
        raise ReadToolError("workspace_changed") from None
    except ReadToolError as error:
        if error.code in {"path_denied", "wrong_file_type"}:
            raise ReadToolError("workspace_changed") from None
        raise


def _collect(
    workspace: Workspace,
    args: SearchInput,
    operation: ReadOperation,
    scan: _Scan,
    descend: Callable[[str], bool] | None = None,
) -> Iterator[_Candidate]:
    """按完整路径的字典序逐个给出候选文件，边遍历边交给调用方（ADR 0162第2版，Beta Issue #24）。

    每个目录的条目按“名称”（目录为“名称/”）排序后深度优先：给出的顺序与收集完再按完整路径
    排序相同，调用方可以先读已经遍历到的文件，读取时限到了也有命中可返回。
    """

    try:
        with workspace.open(args.path, operation, directory=False) as fd:
            info = os.fstat(fd)
            scan.entries_scanned = 1
            scan.names_bytes = len(os.fsencode(args.path.rsplit("/", 1)[-1]))
            yield _Candidate(args.path, info)
            return
    except ReadToolError as error:
        if error.code != "wrong_file_type":
            raise

    walk = _DirectoryWalk(workspace, args, operation, scan, descend)
    yield from walk.visit(args.path, 0)


@dataclass(frozen=True, slots=True)
class _DirectoryWalk:
    """一次深度优先遍历的固定参数；`visit`按完整路径的字典序给出候选文件。

    遍历期间只修改`scan`里的计数。`descend`给出时，对每个子目录（相对起点的路径）调用它，
    返回False的子树不进入。
    """

    workspace: Workspace
    args: SearchInput
    operation: ReadOperation
    scan: _Scan
    descend: Callable[[str], bool] | None

    def visit(
        self, path: str, depth: int, expected: _Candidate | None = None
    ) -> Iterator[_Candidate]:
        """先列完`path`目录并关闭它，再按名称顺序给出文件、递归子目录。

        同时打开的目录描述符不随深度累积。`expected`是父目录遍历时看到的条目，重新打开时据此
        确认子目录未被替换。子目录因`PermissionError`无法读取时计入`unreadable_entries`并跳过；
        起点目录本身的`PermissionError`原样传出。

        Raises:
            ReadToolError: `limit_exceeded`（深度超过`MAX_SEARCH_DEPTH`，或条目数、名字字节数
                超过本次扫描的上限）、`workspace_changed`，以及打开目录时的各错误码。
        """
        self.operation.checkpoint()
        if depth > MAX_SEARCH_DEPTH:
            raise ReadToolError("limit_exceeded")
        members = self._list_members(path, expected)
        for _, is_directory, node in sorted(members, key=lambda member: member[0]):
            if not is_directory:
                yield node
                continue
            if self.descend is not None and not self.descend(
                relative_to_start(node.path, self.args.path)
            ):
                continue  # 子树里不可能有命中（Glob的固定目录前缀，Beta Issue #35）
            try:
                yield from self.visit(node.path, depth + 1, node)
            except PermissionError:
                self.scan.unreadable_entries += 1

    def _list_members(
        self, path: str, expected: _Candidate | None
    ) -> list[tuple[str, bool, _Candidate]]:
        """读出一个目录里要继续处理的条目：`(排序键, 是否目录, 候选)`；目录的排序键带结尾`/`。

        排序键让“名称/”排在同名前缀的文件之后，于是按键排序后深度优先给出的顺序，就等于全部
        收集后再按完整路径排序的顺序。
        """
        context = (
            _open_candidate(self.workspace, expected, self.operation, directory=True)
            if expected
            else self.workspace.open(path, self.operation, directory=True)
        )
        members: list[tuple[str, bool, _Candidate]] = []
        with context as fd, os.scandir(fd) as entries:
            for entry in entries:
                self.operation.checkpoint()
                member = self._classify(path, entry)
                if member is not None:
                    members.append(member)
        return members

    def _classify(self, path: str, entry: os.DirEntry[str]) -> tuple[str, bool, _Candidate] | None:
        """计入一个目录条目，并决定它是要进入的子目录、要给出的文件，还是跳过。

        每个条目都计入`entries_scanned`与名字字节数，超过上限即报`limit_exceeded`。跳过的条目：
        工作区拒绝的路径与被忽略的目录（`include_ignored`为False时）、符号链接、特殊文件以及
        硬链接数大于 1 的文件计入`ignored_entries`；`lstat`被拒绝的计入`unreadable_entries`。

        Raises:
            ReadToolError: `limit_exceeded`；`workspace_changed`（条目在列出与`lstat`之间消失）。
        """
        scan = self.scan
        scan.entries_scanned += 1
        scan.names_bytes += len(os.fsencode(entry.name))
        if scan.entries_scanned > scan.max_entries or scan.names_bytes > scan.max_names_bytes:
            raise ReadToolError("limit_exceeded")
        relative = entry.name if path == "." else f"{path}/{entry.name}"
        try:
            self.workspace.parts(relative)
        except ReadToolError:
            scan.ignored_entries += 1
            return None
        try:
            info = entry.stat(follow_symlinks=False)
        except PermissionError:
            scan.unreadable_entries += 1
            return None
        except FileNotFoundError:
            raise ReadToolError("workspace_changed") from None
        node = _Candidate(relative, info)
        if stat.S_ISDIR(info.st_mode):
            if not self.args.include_ignored and entry.name.casefold() in IGNORED_DIRECTORIES:
                scan.ignored_entries += 1
                return None
            return entry.name + "/", True, node
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            return entry.name, False, node
        scan.ignored_entries += 1
        return None


class _Records:
    """可见结果的预算：条数不超过max_results，记录字节数不超过本合同的记录上限。

    第一次放不下时记下原因（result_limit或output_limit），此后一律拒绝。
    """

    def __init__(self, args: SearchInput) -> None:
        self.maximum = args.max_results
        self.max_bytes = (
            MAX_SNAPSHOT_SEARCH_RECORD_BYTES
            if isinstance(args, GrepSnapshotInput)
            else MAX_SEARCH_RECORD_BYTES
        )
        self.count = self.bytes = 0
        self.reason: Literal["result_limit", "output_limit"] | None = None

    def accept(self, encoded: str) -> bool:
        """预算内时计入这条记录并返回True；否则记下截断原因并返回False。"""
        if self.count >= self.maximum:
            self.reason = "result_limit"
        elif self.bytes + len(encoded.encode("utf-8")) + 1 > self.max_bytes:
            self.reason = "output_limit"
        if self.reason is not None:
            return False
        self.count += 1
        self.bytes += len(encoded.encode("utf-8")) + 1
        return True


def glob(
    workspace: Workspace,
    args: GlobInput,
    operation: ReadOperation,
    *,
    capture: SearchCapture | None = None,
) -> GlobOutput:
    """列出起点下与pattern匹配的普通文件，按路径升序。

    先完整遍历，再逐个打开匹配的文件确认仍可读。给出`capture`时把全部匹配写入其中，可见结果
    照样按预算截断；不给时预算用尽即停止。

    Raises:
        ReadToolError: `limit_exceeded`（遍历超出条目、名字或深度上限，或`capture`超限）、
            `workspace_changed`、`timeout`，以及打开起点时的各错误码。
    """
    scan, pattern, records = _scan_for(args), PathPattern(args.pattern), _Records(args)
    walk, paths = glob_walk(args, pattern), []
    for node in list(_collect(workspace, args, operation, scan, walk.descend)):
        operation.checkpoint()
        if not pattern.matches(relative_to_start(node.path, args.path)):
            continue
        try:
            with _open_candidate(workspace, node, operation, directory=False):
                pass
        except PermissionError:
            scan.unreadable_entries += 1
            continue
        encoded = json.dumps(node.path, ensure_ascii=False)
        if capture is not None:
            capture.append(encoded)
        if records.accept(encoded):
            paths.append(node.path)
        elif capture is None:
            break
    stats = scan.snapshot()
    if capture is not None:
        capture.complete = not stats.has_gaps
    return walk.output(
        path=args.path,
        paths=tuple(paths),
        stats=stats,
        scan_complete=records.reason is None and not stats.has_gaps,
        truncated=records.reason is not None,
        truncation_reason=records.reason,
    )


def _read(fd: int, operation: ReadOperation, scan: _Scan) -> str | None:
    """读取并解码一个候选文件；过大、不是UTF-8或是二进制时计入统计并返回None。

    Raises:
        ReadToolError: `limit_exceeded`，读取中文件长过单文件上限，或本次搜索的读取总量超限。
    """
    if os.fstat(fd).st_size > MAX_SEARCH_FILE_BYTES:
        scan.oversized_files += 1
        return None
    data = bytearray()
    while True:
        operation.checkpoint()
        remaining = min(MAX_SEARCH_FILE_BYTES - len(data), scan.max_total_bytes - scan.bytes_read)
        chunk = os.read(fd, min(65536, remaining + 1))
        scan.bytes_read += len(chunk)
        data.extend(chunk)
        if len(data) > MAX_SEARCH_FILE_BYTES or scan.bytes_read > scan.max_total_bytes:
            raise ReadToolError("limit_exceeded")
        if not chunk:
            break
    scan.files_read += 1
    try:
        return _decode(bytes(data))
    except ReadToolError as error:
        if error.code == "invalid_utf8":
            scan.invalid_utf8_files += 1
        elif error.code == "binary_file":
            scan.binary_files += 1
        else:
            raise
        return None


def _preview(text: str, index: int) -> tuple[str, bool]:
    """返回一行的有界片段与是否截断；`index`是命中位置，超长行从它之前16个字符处开始截取。"""
    # 整行放得下就原样返回（含行首缩进），模型可直接复制为精确编辑锚点；超长行才从匹配点前截取。
    fits = len(text.encode("utf-8")) <= MAX_MATCH_BYTES
    start = 0 if fits else max(0, index - 16)
    # text 已严格验证 UTF-8；这里只丢弃切片末尾不完整的编码单元，不修复非法源数据。
    snippet = text[start:].encode("utf-8")[:MAX_MATCH_BYTES].decode("utf-8", errors="ignore")
    return snippet, start > 0 or len(snippet) < len(text)


class _LineStats(Protocol):
    """逐行匹配需要累加的统计：只有超长行计数。"""

    long_lines: int


def _line_text(raw: str) -> str:
    """去掉行尾的换行符（以及其前的回车），只用于匹配和显示。"""
    return raw[:-1].removesuffix("\r") if raw.endswith("\n") else raw


def grep_line_matches(
    path: str,
    revision: str,
    text: str,
    args: GrepInput,
    operation: ReadOperation,
    scan: _LineStats,
    *,
    content: bytes | None = None,
    matcher: LineMatcher | None = None,
) -> Iterator[GrepMatch]:
    """单一内容观察内用有界滚动窗口生成命中；POSIX与原生读取端复用。

    整份文本即可断定无命中时直接返回，不逐行扫描。否则每行只报告首个命中；超过`MAX_LINE_BYTES`
    的行不匹配，计入`scan.long_lines`。前后各保留
    context_lines行组成上下文。快照Grep的每个命中带上整份内容的SHA-256与字节数：`content`给出时
    用它（原生端的原始字节），否则把`text`重新编码（严格解码保证能还原原始字节）。

    Args:
        path: 文件相对工作区根的路径。
        revision: 这次观察的修订号，写入每个命中。
        text: 文件的完整文本。
        args: Grep输入。
        operation: 取消与时限。
        scan: 累加超长行计数的统计对象。
        content: 文件的原始字节；None时由`text`编码得到。
        matcher: 已编译的匹配器；None时按`args`现建一个。

    Raises:
        RegexSearchError: 匹配器构建失败或单行匹配超时。
        ReadToolError: `timeout`。
        TurnCancelled: 调用方取消。
    """
    if matcher is None:
        matcher = build_line_matcher(args, operation)
    operation.checkpoint()
    if whole_text_decides(args) and matcher(text) < 0:
        # 整份文本都不命中：不必逐行扫描、不必计算摘要，其中也没有可能藏着命中的超长行。
        return
    builder = _prepare_match_builder(path, revision, text, args, operation, content)
    before: deque[str] = deque(maxlen=args.context_lines)
    ahead: deque[str] = deque()
    # 滚动窗口：`before`保存当前行之前至多`context_lines`行，`ahead`保存当前行及其后的
    # `context_lines`行；每处理一行就从文本里再读一行补进`ahead`，内存只与上下文行数有关。
    with io.StringIO(text, newline="\n") as lines:
        for _ in range(args.context_lines + 1):
            operation.checkpoint()
            raw = lines.readline()
            if not raw:
                break
            ahead.append(raw)
        number = 0
        while ahead:
            operation.checkpoint()
            raw = ahead.popleft()
            number += 1
            if _is_long_line(raw):
                scan.long_lines += 1
            else:
                line = _line_text(raw)
                index = matcher(line)
                operation.checkpoint()
                if index >= 0:
                    yield builder.build(number, line, index, raw, before, ahead)
            before.append(raw)
            operation.checkpoint()
            following = lines.readline()
            if following:
                ahead.append(following)


def _is_long_line(raw: str) -> bool:
    """判断一行（含行尾换行符）的UTF-8字节数是否超过`MAX_LINE_BYTES`；超长行不参与匹配。"""
    # UTF-8每个字符至多4字节：字符数不超过上限的四分之一时不必编码就知道没有超长。
    return len(raw) > MAX_LINE_BYTES // 4 and len(raw.encode("utf-8")) > MAX_LINE_BYTES


@dataclass(frozen=True, slots=True)
class _MatchBuilder:
    """为一个文件构造命中记录：记录类型、文件路径与修订号，以及快照Grep附加的整份内容摘要。"""

    path: str
    revision: str
    context_lines: int
    match_type: type[GrepMatch]
    context_type: type[GrepContext]
    snapshot_fields: dict[str, str | int]

    def build(
        self,
        number: int,
        line: str,
        index: int,
        raw: str,
        before: deque[str],
        ahead: deque[str],
    ) -> GrepMatch:
        """构造第`number`行的命中；片段从命中位置`index`附近截取，有上下文时附上前后各行的预览。

        Args:
            number: 命中行的行号，从 1 开始。
            line: 去掉行尾换行符的命中行。
            index: 命中在`line`里的字符位置。
            raw: 带行尾换行符的命中行原文。
            before: 命中行之前的行（原文）。
            ahead: 命中行之后的行（原文）。
        """
        snippet, truncated = _preview(line, index)
        context = None
        if self.context_lines:
            views = []
            for position, neighbor in enumerate((*before, raw, *ahead)):
                # 命中行本身沿用命中片段；其余行从行首截取预览。
                preview = (
                    (snippet, truncated)
                    if position == len(before)
                    else _preview(_line_text(neighbor), 0)
                )
                views.append(GrepContextLine(text=preview[0], text_truncated=preview[1]))
            context = self.context_type(start_line=number - len(before), lines=tuple(views))
        return self.match_type.model_validate(
            {
                "path": self.path,
                "line": number,
                "text": snippet,
                "text_truncated": truncated,
                "revision": self.revision,
                "context": context,
                **self.snapshot_fields,
            }
        )


def _prepare_match_builder(
    path: str,
    revision: str,
    text: str,
    args: GrepInput,
    operation: ReadOperation,
    content: bytes | None,
) -> _MatchBuilder:
    """按Grep种类准备命中记录的构造器；快照Grep另算整份内容的SHA-256与字节数。

    快照Grep的摘要取`content`（原生端读到的原始字节）；没有`content`时把`text`按UTF-8重新编码。
    严格`_decode`不去BOM、不转换CRLF、不归一化Unicode，所以重新编码得到的正是同一次读取的字节。
    计算摘要的前后各检查一次取消与时限。
    """
    if not isinstance(args, GrepSnapshotInput):
        return _MatchBuilder(path, revision, args.context_lines, GrepMatch, GrepContext, {})
    operation.checkpoint()
    raw_content = text.encode("utf-8") if content is None else content
    snapshot_fields: dict[str, str | int] = {
        "content_sha256": hashlib.sha256(raw_content).hexdigest(),
        "file_bytes": len(raw_content),
    }
    operation.checkpoint()
    return _MatchBuilder(
        path,
        revision,
        args.context_lines,
        GrepSnapshotMatch,
        GrepSnapshotContext,
        snapshot_fields,
    )


@dataclass
class LineGaps:
    """字面量回退扫描不重复计入长行等缺口；缺口只由正则扫描统计。"""

    long_lines: int = 0


class LiteralFallback:
    """正则查询含元字符时，在同一次内容观察内另按字面量收集命中；正则整次无命中才采用。

    模型常把含括号、点号的源码片段当字面量查找，按正则解释后静默无命中。回退不增加文件读取；
    字面量捕获超出上限时放弃回退，正则结果不受影响。
    """

    def __init__(
        self, args: GrepInput, operation: ReadOperation, capture: SearchCapture | None
    ) -> None:
        self.args = args
        self.matcher = build_line_matcher(args, operation)
        self.records = _Records(args)
        self.matches: list[GrepMatch] = []
        self.capture = None if capture is None else SearchCapture()
        self.abandoned = False

    @classmethod
    def start(
        cls, args: GrepInput, operation: ReadOperation, capture: SearchCapture | None
    ) -> LiteralFallback | None:
        """查询需要字面量回退时建立回退收集器，否则返回None；有`capture`时回退另有自己的捕获。"""
        literal = literal_fallback_args(args)
        return None if literal is None else cls(literal, operation, capture)

    def observe(self, hits: Iterator[GrepMatch]) -> None:
        """收集一个文件的字面量命中；捕获超限时放弃回退，不影响正则结果。"""
        if self.abandoned:
            return
        try:
            for hit in hits:
                encoded = hit.model_dump_json()
                if self.capture is not None:
                    self.capture.append(encoded)
                if self.records.accept(encoded):
                    self.matches.append(hit)
                elif self.capture is None:
                    break
        except ReadToolError as error:
            if error.code != "limit_exceeded":
                raise
            self.abandoned = True

    def replaces(self, regex_matches: list[GrepMatch]) -> bool:
        """正则没有任何命中、回退未被放弃且找到了字面量命中时，结果改用回退。"""
        return not regex_matches and not self.abandoned and bool(self.matches)

    def publish_to(self, capture: SearchCapture | None) -> None:
        """把回退捕获的记录并入整次搜索的捕获；任一方不存在时不做任何事。"""
        if capture is not None and self.capture is not None:
            capture.body.extend(self.capture.body)
            capture.records += self.capture.records


def timed_out_with_results(
    error: ReadToolError,
    args: GrepInput,
    matches: Sequence[GrepMatch],
    fallback: LiteralFallback | None,
) -> bool:
    """读取时限到了：快照与正则Grep已经找到命中时返回这些命中（ADR 0162，Beta Issue #24）。

    Windows上第一次搜索新检出的大仓库，读文件内容要先经Defender扫描，同类工具同样要十几秒；
    此前超时一律没有结果。没有命中、或原字面量Grep，照旧以超时失败。
    """
    return (
        error.code == "timeout"
        and isinstance(args, GrepSnapshotInput)
        and bool(matches or (fallback is not None and fallback.matches))
    )


def grep_result(
    args: GrepInput,
    stats: SearchStats,
    matches: list[GrepMatch],
    reason: Literal["result_limit", "output_limit"] | None,
    fallback: LiteralFallback | None,
    capture: SearchCapture | None,
    *,
    timed_out: bool = False,
) -> GrepOutput:
    """组装搜索结果；正则无命中而字面量有命中时改用字面量结果并标记。

    timed_out：读取时限到了还没搜完，结果只含已找到的命中，标为time_limit（ADR 0162）。
    """
    fields: dict[str, object] = {}
    final: Literal["result_limit", "output_limit", "time_limit"] | None = reason
    if fallback is not None and fallback.replaces(matches):
        fallback.publish_to(capture)
        matches, final = fallback.matches, fallback.records.reason
        fields["literal_fallback"] = True
    if timed_out and final is None:
        final = "time_limit"
    output_type = GrepSnapshotOutput if isinstance(args, GrepSnapshotInput) else GrepOutput
    return output_type.model_validate(
        {
            "path": args.path,
            "matches": tuple(matches),
            "stats": stats,
            "scan_complete": final is None and not stats.has_gaps,
            "truncated": final is not None,
            "truncation_reason": final,
            **fields,
        }
    )


def grep(
    workspace: Workspace,
    args: GrepInput,
    operation: ReadOperation,
    *,
    capture: SearchCapture | None = None,
) -> GrepOutput:
    """在起点下按include选出的文件里逐行查找query，命中按(路径, 行号)升序。

    边遍历边读：候选按完整路径字典序给出，命中顺序与全部收集后排序相同。快照Grep要求文件在读取
    前后修订状态不变。正则查询完整扫描无命中时可改用字面量回退的结果；快照Grep读取超时而已有命中
    时返回这些命中并标为time_limit。

    Raises:
        ReadToolError: `no_files_searched`（起点下有文件但无一符合include）、`limit_exceeded`、
            `workspace_changed`、`timeout`（没有可返回的命中时），以及打开起点时的各错误码。
        RegexSearchError: `tool_regex_unavailable`、`tool_regex_invalid`、`tool_regex_timeout`。
    """
    run = _GrepRun.start(workspace, args, operation, capture)
    timed_out = False
    try:
        walk = _collect(workspace, args, operation, run.scan)
        for node in included_while_walking(walk, args, args.path):
            operation.checkpoint()
            try:
                run.search_file(node)
            except PermissionError:
                run.scan.unreadable_entries += 1
            # 没有捕获时，可见结果的预算用完就不必再读后面的文件；有捕获时要读完整个范围。
            if run.records.reason is not None and capture is None:
                break
    except ReadToolError as error:
        if not timed_out_with_results(error, args, run.matches, run.fallback):
            raise
        timed_out = True
    stats = run.scan.snapshot()
    if capture is not None:
        capture.complete = not stats.has_gaps and not timed_out
    return grep_result(
        args, stats, run.matches, run.records.reason, run.fallback, capture, timed_out=timed_out
    )


@dataclass(slots=True)
class _GrepRun:
    """一次Grep的累积状态：匹配器、字面量回退、扫描统计、可见结果预算、已接受的命中与捕获。"""

    workspace: Workspace
    args: GrepInput
    operation: ReadOperation
    capture: SearchCapture | None
    matcher: LineMatcher
    fallback: LiteralFallback | None
    scan: _Scan
    records: _Records
    matches: list[GrepMatch]

    @classmethod
    def start(
        cls,
        workspace: Workspace,
        args: GrepInput,
        operation: ReadOperation,
        capture: SearchCapture | None,
    ) -> _GrepRun:
        """先构建匹配器（正则无效时在读任何文件之前就报错），再建立字面量回退与各项预算。"""
        matcher = build_line_matcher(args, operation)
        fallback = LiteralFallback.start(args, operation, capture)
        scan, records = _scan_for(args), _Records(args)
        return cls(workspace, args, operation, capture, matcher, fallback, scan, records, [])

    def search_file(self, node: _Candidate) -> None:
        """读一个候选文件并收集命中；文件不是文本时跳过。

        快照Grep要求读取前后文件的修订状态不变，否则报`workspace_changed`。正则在此前所有文件里
        都还没有命中时，同一份文本再交给字面量回退收集（不增加文件读取）。

        Raises:
            ReadToolError: `workspace_changed`、`limit_exceeded`、`timeout`等。
            PermissionError: 文件不可读，由调用方计入`unreadable_entries`。
        """
        with _open_candidate(self.workspace, node, self.operation, directory=False) as fd:
            state = revision_state(os.fstat(fd))
            revision = digest((self.workspace.scope, node.path, state))
            text = _read(fd, self.operation, self.scan)
            if isinstance(self.args, GrepSnapshotInput) and state != revision_state(os.fstat(fd)):
                raise ReadToolError("workspace_changed")
            if text is None:
                return
            self._accept_hits(
                grep_line_matches(
                    node.path,
                    revision,
                    text,
                    self.args,
                    self.operation,
                    self.scan,
                    matcher=self.matcher,
                )
            )
            if self.fallback is not None and not self.matches:
                self.fallback.observe(
                    grep_line_matches(
                        node.path,
                        revision,
                        text,
                        self.fallback.args,
                        self.operation,
                        LineGaps(),
                        matcher=self.fallback.matcher,
                    )
                )

    def _accept_hits(self, hits: Iterator[GrepMatch]) -> None:
        """把一个文件的命中依次放进可见结果；有捕获时每个命中都进捕获。

        可见结果的预算用完后，没有捕获就停止读取这个文件后面的命中；有捕获时继续，让捕获完整。
        """
        for hit in hits:
            encoded = hit.model_dump_json()
            if self.capture is not None:
                self.capture.append(encoded)
            if self.records.accept(encoded):
                self.matches.append(hit)
            elif self.capture is None:
                break
