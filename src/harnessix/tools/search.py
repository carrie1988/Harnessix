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
    """收集一次 glob 或 grep 的全部结果记录（每条一行 JSON），供运行时另存为 Artifact。

    预览之外的记录仍有硬上限：正文不超过 `MAX_ARTIFACT_BYTES`（1 MiB），记录不超过
    `MAX_ARTIFACT_RECORDS`（10000 条）；超限时整次搜索失败，不把超过预算的前缀当作完整正文。
    `CodingToolRuntime.execute_scoped` 为每次 glob 或 grep 新建一个捕获，搜索函数在工作线程里
    追加记录；搜索成功后运行时把 `body` 与 `complete` 交给 `ArtifactToolResult` 发布。
    一个捕获只在一次搜索内由一个线程使用，不加锁。

    Attributes:
        body: 已追加的记录，每条是一行 JSON 的 UTF-8 编码，以换行结尾。
        records: 已追加的记录条数。
        complete: 捕获是否覆盖了全部结果，初始为 False。搜索在结束时设置：只有扫描没有缺口、
            Grep 也没有因读取时限提前结束时才为 True。
    """

    def __init__(self) -> None:
        """建立空捕获：正文为空，记录数为 0，`complete` 为 False。"""
        self.body = bytearray()
        self.records = 0
        self.complete = False

    def append(self, encoded: str) -> None:
        """在正文末尾追加一条记录，记录数加 1。

        Args:
            encoded: 一条记录的 JSON 文本，不含换行；Glob 是路径字符串的 JSON，Grep 是命中的
                `model_dump_json()`。本方法加上换行后按 UTF-8 编码写入 `body`。

        Raises:
            ReadToolError: `limit_exceeded`，追加后正文将超过 `MAX_ARTIFACT_BYTES`，或已有
                `MAX_ARTIFACT_RECORDS` 条记录；这条记录不写入。glob 与 grep 的主扫描因此整次
                失败，不返回部分结果；字面量回退的捕获超限时只放弃回退（见 `LiteralFallback`）。
        """
        data = (encoded + "\n").encode("utf-8")
        if len(self.body) + len(data) > MAX_ARTIFACT_BYTES or self.records >= MAX_ARTIFACT_RECORDS:
            raise ReadToolError("limit_exceeded")
        self.body.extend(data)
        self.records += 1


@dataclass
class _Scan:
    """一次搜索的可变扫描计数与所用上限；结束时用 `snapshot()` 冻结为公开统计。

    由 `_scan_for` 按输入种类创建；遍历（`_DirectoryWalk`）、读取（`_read`）与逐行匹配在同一个
    工作线程里累加计数。计数字段与 `SearchStats` 的同名字段一一对应；上限字段只在本模块内使用，
    不进入公开统计。“缺口”指没有被搜过的内容，任一缺口计数大于 0 时 `scan_complete` 为 False。

    Attributes:
        entries_scanned: 已计入的目录条目数，包括被忽略与不可读的条目；超过 `max_entries` 时失败。
        files_read: 已完整读入并尝试解码的文件数。
        bytes_read: 本次搜索累计读取的文件字节数；超过 `max_total_bytes` 时失败。
        ignored_entries: 按策略跳过的条目数：被工作区拒绝的路径、默认忽略的目录、符号链接、
            特殊文件与硬链接数大于 1 的文件。不算缺口。
        unreadable_entries: 因 `PermissionError` 无法读取或列出的条目数；算缺口。
        oversized_files: 大小超过 `MAX_SEARCH_FILE_BYTES`（2 MiB）而未搜索的文件数；算缺口。
        invalid_utf8_files: 不是合法 UTF-8 而未搜索的文件数；算缺口。
        binary_files: 含控制字符、按二进制处理而未搜索的文件数；算缺口。
        long_lines: UTF-8 字节数超过 `MAX_LINE_BYTES`（4096）而未参与匹配的行数；算缺口。
        names_bytes: 已计入条目名的文件系统编码字节数之和；超过 `max_names_bytes` 时失败。
        max_entries: 本次搜索的条目数上限：原合同 10000，整仓库合同 200000。
        max_names_bytes: 本次搜索的条目名字节数上限：原合同 2 MiB，整仓库合同 32 MiB。
        max_total_bytes: 本次搜索的文件读取总量上限：原合同 16 MiB，整仓库合同 256 MiB。
        stats_type: `snapshot()` 生成的统计合同类型：原合同为 `SearchStats`，整仓库合同为上限
            更宽的 `SnapshotSearchStats`。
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
            `stats_type` 的实例，只含 `SearchStats` 的公开计数字段，不含上限字段。
        """
        return self.stats_type.model_validate(
            {name: getattr(self, name) for name in SearchStats.model_fields}
        )


def whole_repository(args: SearchInput) -> bool:
    """判断这次搜索是否使用整仓库上限。

    快照与正则 Grep（`GrepSnapshotInput` 及其子类 `RegexGrepInput`），以及同一模式下的 Glob
    （`WholeRepositoryGlobInput`，ADR 0165）用整仓库上限；原字面量 Grep 与原 Glob 沿用原合同
    上限。POSIX 与 Windows 搜索共用这条判定。

    Args:
        args: 已通过合同校验的 Glob 或 Grep 输入。

    Returns:
        使用整仓库上限时为 True，否则为 False。
    """
    return isinstance(args, GrepSnapshotInput | WholeRepositoryGlobInput)


def glob_walk(args: GlobInput, pattern: PathPattern) -> GlobWalk:
    """按 Glob 合同选出遍历方式与输出类型；POSIX 与 Windows 的 glob 共用。

    整仓库 Glob 只进入可能有命中的目录（`PathPattern.may_contain`）并输出整仓库统计；原 Glob
    进入全部目录，遍历与输出合同不变。

    Args:
        args: 已通过合同校验的 Glob 输入。
        pattern: 由 `args.pattern` 构造的路径模式。

    Returns:
        整仓库 Glob 返回 `GlobWalk(pattern.may_contain, WholeRepositoryGlobOutput)`；原 Glob
        返回 `GlobWalk(None, GlobOutput)`。
    """
    if isinstance(args, WholeRepositoryGlobInput):
        return GlobWalk(pattern.may_contain, WholeRepositoryGlobOutput)
    return GlobWalk(None, GlobOutput)


@dataclass(frozen=True, slots=True)
class GlobWalk:
    """一种 Glob 合同的遍历方式与输出类型，由 `glob_walk` 创建。

    Attributes:
        descend: 判断某个目录（相对起点的路径）之下是否可能有命中，返回 False 的子树不进入；
            None 表示进入全部目录。
        output: 结果合同类型：`GlobOutput` 或 `WholeRepositoryGlobOutput`。
    """

    descend: Callable[[str], bool] | None
    output: type[GlobOutput]


def _scan_for(args: SearchInput) -> _Scan:
    """按输入种类建立一次搜索的扫描计数与上限。

    上限在每次调用时从模块常量读取，测试替换模块属性即可缩小上限。

    Args:
        args: 已通过合同校验的 Glob 或 Grep 输入。

    Returns:
        计数全为 0 的 `_Scan`。整仓库搜索（见 `whole_repository`）的上限为 200000 个条目、
        32 MiB 条目名、256 MiB 读取总量，统计类型为 `SnapshotSearchStats`；其余为 10000 个
        条目、2 MiB 条目名、16 MiB 读取总量，统计类型为 `SearchStats`。
    """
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
    """遍历时看到的一个条目，用于再次打开时核对身份。

    Attributes:
        path: 条目相对工作区根的路径，以“/”分隔。
        info: 遍历时观察到的状态：目录条目为不跟随链接的 `lstat` 结果，起点本身是文件时为打开后的
            `fstat` 结果。再次打开时比较其中的 `(st_dev, st_ino)`。
    """

    path: str
    info: os.stat_result


@contextmanager
def _open_candidate(
    workspace: Workspace, node: _Candidate, operation: ReadOperation, *, directory: bool
) -> Iterator[int]:
    """打开遍历时看到的条目并确认仍是同一个对象。

    条目已消失、变成被拒绝的路径或换了类型，说明遍历与读取之间工作区被改动，一律报
    `workspace_changed`；`PermissionError`原样上抛，由调用方计入unreadable_entries。

    Args:
        workspace: 本次搜索所在的工作区能力。
        node: 遍历时看到的条目。
        operation: 本次读取的取消与时限。
        directory: 条目应为目录（True）还是普通文件（False）。

    Yields:
        条目的只读文件描述符；描述符归 `Workspace.open` 所有，调用方不得关闭，也不得在 `with`
        块外使用。

    Raises:
        ReadToolError: `workspace_changed`（条目消失、身份变化、变成被拒绝的路径或换了类型）；
            `Workspace.open` 的其他错误码（如 `timeout`）原样上抛。
        PermissionError: 无权打开条目。
        TurnCancelled: 调用方取消。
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
    """按完整路径的字典序逐个给出候选文件，边遍历边交给调用方（ADR 0162 第 2 版）。

    流程：
    1. 先把起点当作普通文件打开：起点是文件时它就是唯一候选，计 1 个条目与其末段名的字节数，
       给出后结束；
    2. 起点是目录（打开时报 `wrong_file_type`）时深度优先遍历：每个目录的条目按“名称”
       （目录为“名称/”）排序，给出的顺序与收集完再按完整路径排序相同。调用方因此可以先读已经
       遍历到的文件，读取时限到了也有命中可返回。
    打开起点的其他错误原样上抛。

    Args:
        workspace: 本次搜索所在的工作区能力。
        args: Glob 或 Grep 输入；使用 `path`（起点，相对工作区根）与 `include_ignored`。
        operation: 本次读取的取消与时限。
        scan: 被累加条目数、名字字节数与跳过计数的扫描状态。
        descend: 判断子目录（相对起点的路径）下是否可能有命中，返回 False 的子树不进入；
            None 表示进入全部子目录。

    Yields:
        普通且硬链接数为 1 的候选文件，按完整相对路径的字典序。

    Raises:
        ReadToolError: 打开起点时除 `wrong_file_type` 以外的错误码（如 `path_denied`、
            `timeout`），以及遍历时的 `limit_exceeded`、`workspace_changed`。
        FileNotFoundError: 起点不存在，由运行时映射为 `not_found`。
        PermissionError: 起点不可读，由运行时映射为 `path_denied`。
        TurnCancelled: 调用方取消。
    """

    # 起点是普通文件：唯一候选就是它自己。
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

    # 起点是目录：深度优先遍历整棵子树。
    walk = _DirectoryWalk(workspace, args, operation, scan, descend)
    yield from walk.visit(args.path, 0)


@dataclass(frozen=True, slots=True)
class _DirectoryWalk:
    """一次深度优先遍历的固定参数；`visit`按完整路径的字典序给出候选文件。

    遍历期间只修改`scan`里的计数。`descend`给出时，对每个子目录（相对起点的路径）调用它，
    返回False的子树不进入。由 `_collect` 在起点是目录时创建，只用于一次遍历。

    Attributes:
        workspace: 本次搜索所在的工作区能力。
        args: Glob 或 Grep 输入；使用 `path`（起点）与 `include_ignored`。
        operation: 本次读取的取消与时限，每个目录与每个条目各检查一次。
        scan: 被累加计数的扫描状态，同时提供条目数与名字字节数上限。
        descend: 子目录剪枝判定，参数为相对起点的路径；None 表示进入全部子目录。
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

        Args:
            path: 要遍历的目录，相对工作区根；“.”表示根。
            depth: `path` 相对起点的深度，起点为 0；超过 `MAX_SEARCH_DEPTH`（32）时失败。
            expected: 父目录遍历时看到的该目录条目，重新打开时据此核对身份；None 表示 `path`
                是起点，直接按路径打开。

        Yields:
            `path` 之下的候选文件，按完整相对路径的字典序。

        Raises:
            ReadToolError: `limit_exceeded`（深度超过`MAX_SEARCH_DEPTH`，或条目数、名字字节数
                超过本次扫描的上限）、`workspace_changed`，以及打开目录时的各错误码。
            PermissionError: 起点目录不可读。
            TurnCancelled: 调用方取消。
        """
        self.operation.checkpoint()
        if depth > MAX_SEARCH_DEPTH:
            raise ReadToolError("limit_exceeded")
        # 先列完这个目录并关闭描述符，再按排序键依次给出文件、递归子目录。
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

        Args:
            path: 要列出的目录，相对工作区根。
            expected: 父目录遍历时看到的该目录条目；给出时经 `_open_candidate` 打开并核对身份，
                None 时按路径直接打开（起点目录）。

        Returns:
            未被跳过的条目，未排序；每项为 `(排序键, 是否目录, 候选)`。

        Raises:
            ReadToolError: `_classify` 的 `limit_exceeded`、`workspace_changed`，以及打开目录时
                的错误码。
            PermissionError: 无权打开或列出该目录。
            TurnCancelled: 调用方取消。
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
        符号链接与硬链接不进入候选：跟随它们会读到工作区策略之外或被拒绝名称下的内容。

        Args:
            path: 条目所在目录，相对工作区根；“.”表示根。
            entry: `os.scandir` 给出的目录条目。

        Returns:
            子目录返回 `(名称 + "/", True, 候选)`；普通且硬链接数为 1 的文件返回
            `(名称, False, 候选)`；跳过的条目返回 None。

        Raises:
            ReadToolError: `limit_exceeded`；`workspace_changed`（条目在列出与`lstat`之间消失）。
        """
        # 先计数再判断：被跳过的条目同样占用条目数与名字字节数预算。
        scan = self.scan
        scan.entries_scanned += 1
        scan.names_bytes += len(os.fsencode(entry.name))
        if scan.entries_scanned > scan.max_entries or scan.names_bytes > scan.max_names_bytes:
            raise ReadToolError("limit_exceeded")
        # 工作区读取策略拒绝的路径（敏感名称、私钥与证书后缀、宿主拒绝前缀）只计为忽略，不报错。
        relative = entry.name if path == "." else f"{path}/{entry.name}"
        try:
            self.workspace.parts(relative)
        except ReadToolError:
            scan.ignored_entries += 1
            return None
        # 不跟随链接取条目类型；按类型决定进入、给出还是跳过。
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

    第一次放不下时记下原因（result_limit或output_limit），此后一律拒绝。每条记录按其 UTF-8
    字节数另加 1 字节（换行）计入。

    Attributes:
        maximum: 可见结果的最大条数，取自 `args.max_results`（1～200）。
        max_bytes: 可见记录的字节预算：快照与正则 Grep 为 48 KiB
            （`MAX_SNAPSHOT_SEARCH_RECORD_BYTES`），Glob（含整仓库 Glob）与原字面量 Grep 为
            24 KiB（`MAX_SEARCH_RECORD_BYTES`）。
        count: 已接受的记录条数。
        bytes: 已接受记录的字节数之和，单位字节，每条含 1 字节换行。
        reason: 第一次拒绝的原因，记下后不再改变；None 表示尚未截断。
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
        self.count = self.bytes = 0
        self.reason: Literal["result_limit", "output_limit"] | None = None

    def accept(self, encoded: str) -> bool:
        """预算内时计入这条记录并返回True；否则记下截断原因并返回False。

        条数先于字节数判断：已有 `maximum` 条时原因为 `result_limit`；否则再加这条会超过
        `max_bytes` 时原因为 `output_limit`。原因记下后，后续调用都返回 False。

        Args:
            encoded: 一条记录的 JSON 文本，按其 UTF-8 字节数另加 1 计入。

        Returns:
            True 表示记录已计入、应放进可见结果；False 表示可见结果已截断，这条记录不计入。
        """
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

    流程：
    1. 先完整遍历起点，整仓库 Glob 只进入可能有命中的目录；遍历超限即整次失败；
    2. 按路径顺序用模式匹配每个候选相对起点的路径；
    3. 逐个打开匹配的文件，确认仍是遍历时的对象且可读；无权读取的计入
       `unreadable_entries` 并跳过；
    4. 给出`capture`时把全部匹配写入其中，可见结果照样按预算截断；不给时预算用尽即停止；
    5. 用扫描统计与截断原因组装输出；有 `capture` 时，扫描无缺口才把捕获标为完整。

    Args:
        workspace: 本次搜索所在的工作区能力。
        args: 已通过合同校验的 Glob 输入（`GlobInput` 或 `WholeRepositoryGlobInput`）。
        operation: 本次读取的取消与时限。
        capture: 收集全部匹配路径的 Artifact 捕获；None 表示不另存，只返回可见结果。

    Returns:
        原 Glob 为 `GlobOutput`，整仓库 Glob 为 `WholeRepositoryGlobOutput`；`scan_complete`
        只在未截断且没有缺口时为 True。

    Raises:
        ReadToolError: `limit_exceeded`（遍历超出条目、名字或深度上限，或`capture`超限）、
            `workspace_changed`、`timeout`，以及打开起点时的各错误码。
        FileNotFoundError: 起点不存在。
        PermissionError: 起点不可读。
        TurnCancelled: 调用方取消。
    """
    # `scan` 累加扫描计数，`records` 管理可见结果预算，`paths` 收集可见的匹配路径。
    scan, pattern, records = _scan_for(args), PathPattern(args.pattern), _Records(args)
    walk, paths = glob_walk(args, pattern), []
    # Glob 先遍历完再匹配（与边遍历边读的快照 Grep 不同），这里用 list 把遍历一次走完。
    for node in list(_collect(workspace, args, operation, scan, walk.descend)):
        operation.checkpoint()
        if not pattern.matches(relative_to_start(node.path, args.path)):
            continue
        # 重新打开匹配的文件：遍历之后被替换的报 `workspace_changed`，无权读取的只计入缺口。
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

    流程：
    1. `fstat` 报告的大小超过 `MAX_SEARCH_FILE_BYTES`（2 MiB）时计入 `oversized_files`，不读；
    2. 按块读到文件末尾，每块之前检查取消与时限，读到的字节计入 `scan.bytes_read`；
    3. 读取中文件长过单文件上限、或本次搜索的读取总量超过 `scan.max_total_bytes` 时整次失败；
    4. 读完计入 `files_read`，按严格 UTF-8 解码；非法 UTF-8 与二进制只计入统计。

    Args:
        fd: 已核对身份的普通文件描述符，读位置在文件开头；归调用方所有，本函数不关闭。
        operation: 本次读取的取消与时限。
        scan: 被累加读取量与跳过计数的扫描状态，同时提供读取总量上限。

    Returns:
        文件的完整文本；超过单文件上限、不是合法 UTF-8 或含控制字符时返回 None。

    Raises:
        ReadToolError: `limit_exceeded`，读取中文件长过单文件上限，或本次搜索的读取总量超限；
            `timeout`，读取时限已到。
        TurnCancelled: 调用方取消。
    """
    if os.fstat(fd).st_size > MAX_SEARCH_FILE_BYTES:
        scan.oversized_files += 1
        return None
    data = bytearray()
    while True:
        operation.checkpoint()
        # `remaining` 是单文件上限与总量上限中更紧的剩余字节数；每块至多 64 KiB，并比剩余
        # 预算多读 1 字节：读到这 1 字节即说明越界，读到空块说明已到文件末尾。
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
    """截取一行的有界片段，并说明是否截断。

    整行的 UTF-8 字节数不超过 `MAX_MATCH_BYTES`（384）时原样返回整行；超长行从命中位置之前
    16 个字符处开始，取至多 384 字节，丢弃末尾不完整的 UTF-8 编码单元。

    Args:
        text: 去掉行尾换行符的一行文本，已通过严格 UTF-8 校验。
        index: 命中在 `text` 中的字符位置，从 0 开始；上下文行传 0，表示从行首截取。

    Returns:
        `(片段, 是否截断)`；片段的开头或结尾被裁掉时第二项为 True。
    """
    # 整行放得下就原样返回（含行首缩进），模型可直接复制为精确编辑锚点；超长行才从匹配点前截取。
    fits = len(text.encode("utf-8")) <= MAX_MATCH_BYTES
    start = 0 if fits else max(0, index - 16)
    # text 已严格验证 UTF-8；这里只丢弃切片末尾不完整的编码单元，不修复非法源数据。
    snippet = text[start:].encode("utf-8")[:MAX_MATCH_BYTES].decode("utf-8", errors="ignore")
    return snippet, start > 0 or len(snippet) < len(text)


class _LineStats(Protocol):
    """逐行匹配需要累加的统计：只有超长行计数。

    本模块的 `_Scan`、`LineGaps` 与 `tools.windows_search` 的扫描状态都满足此协议。

    Attributes:
        long_lines: 因超过 `MAX_LINE_BYTES` 而未参与匹配的行数，逐行匹配时每遇到一行加 1。
    """

    long_lines: int


def _line_text(raw: str) -> str:
    """去掉行尾的换行符（以及其前的回车），只用于匹配和显示。

    Args:
        raw: 一行原文；文件最后一行可以没有换行符。

    Returns:
        `raw` 以换行符（LF）结尾时，去掉该 LF 及紧挨其前的一个回车符（CR）；否则原样返回
        （此时末尾的 CR 也保留）。
    """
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

    流程：
    1. 没有给出匹配器时按 `args` 构建；
    2. 可以按整份文本判断（见 `whole_text_decides`）且整份文本不命中时，直接结束；
    3. 准备命中构造器（快照 Grep 此时计算整份内容的摘要）；
    4. 逐行扫描：超长行只计数；其余行去掉行尾换行后匹配，命中即生成一条记录。

    Args:
        path: 文件相对工作区根的路径。
        revision: 这次观察的修订号，写入每个命中。
        text: 文件的完整文本，已通过严格 UTF-8 解码，保留原换行。
        args: Grep输入；使用 `query`、`context_lines`（原字面量 Grep 为 0～3，快照与正则 Grep
            为 0～20）与匹配模式。
        operation: 取消与时限，每读一行、每匹配一行都检查一次。
        scan: 累加超长行计数的统计对象，满足 `_LineStats`。
        content: 文件的原始字节；None时由`text`编码得到。
        matcher: 已编译的匹配器；None时按`args`现建一个。

    Yields:
        每个命中行一条记录，按行号升序：原字面量 Grep 为 `GrepMatch`，快照与正则 Grep 为
        `GrepSnapshotMatch`。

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
        # 预读：先放入第一行及其后 `context_lines` 行。
        for _ in range(args.context_lines + 1):
            operation.checkpoint()
            raw = lines.readline()
            if not raw:
                break
            ahead.append(raw)
        # `number` 是当前处理行的行号，从 1 开始。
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
    """判断一行（含行尾换行符）的UTF-8字节数是否超过`MAX_LINE_BYTES`；超长行不参与匹配。

    Args:
        raw: 一行原文，含行尾换行符。

    Returns:
        UTF-8 字节数超过 `MAX_LINE_BYTES`（4096）时为 True，否则为 False。
    """
    # UTF-8每个字符至多4字节：字符数不超过上限的四分之一时不必编码就知道没有超长。
    return len(raw) > MAX_LINE_BYTES // 4 and len(raw.encode("utf-8")) > MAX_LINE_BYTES


@dataclass(frozen=True, slots=True)
class _MatchBuilder:
    """为一个文件构造命中记录：记录类型、文件路径与修订号，以及快照Grep附加的整份内容摘要。

    由 `_prepare_match_builder` 按 Grep 种类为每个文件创建一次，`grep_line_matches` 对每个命中
    调用 `build`。

    Attributes:
        path: 文件相对工作区根的路径。
        revision: 本次文件观察的修订号，写入每个命中。
        context_lines: 命中前后各附上的行数；0 表示不带上下文。
        match_type: 命中记录的合同类型：原字面量 Grep 为 `GrepMatch`，快照与正则 Grep 为
            `GrepSnapshotMatch`。
        context_type: 与 `match_type` 配套的上下文合同类型：`GrepContext` 或
            `GrepSnapshotContext`。
        snapshot_fields: 快照 Grep 附加到每个命中的字段：`content_sha256`（整份原始内容的
            SHA-256 十六进制串）与 `file_bytes`（原始字节数）；其他 Grep 为空字典。
    """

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
            before: 命中行之前的行（原文），至多 `context_lines` 行。
            ahead: 命中行之后的行（原文），至多 `context_lines` 行；文件末尾附近可以更少。

        Returns:
            经合同校验的命中记录。`context_lines` 为 0 时 `context` 为 None；否则
            `context.start_line` 是 `before` 第一行的行号，`context.lines` 依次是 `before`、
            命中行与 `ahead` 的预览。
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

    Args:
        path: 文件相对工作区根的路径。
        revision: 本次文件观察的修订号。
        text: 文件的完整文本。
        args: Grep 输入；是否为 `GrepSnapshotInput` 决定记录类型与是否计算摘要。
        operation: 本次读取的取消与时限。
        content: 文件的原始字节；None 时由 `text` 按 UTF-8 编码得到。

    Returns:
        该文件的命中构造器；原字面量 Grep 的 `snapshot_fields` 为空字典。

    Raises:
        ReadToolError: `timeout`，读取时限已到。
        TurnCancelled: 调用方取消。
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
    """字面量回退扫描专用的超长行计数，满足 `_LineStats`；计数扫描后即丢弃。

    字面量回退扫描不重复计入长行等缺口；缺口只由正则扫描统计。回退与正则扫描读的是同一份
    文本，所以 POSIX 与 Windows 的 Grep 每次回退扫描都传入一个新的 `LineGaps`，之后不再读取它。

    Attributes:
        long_lines: 回退扫描遇到的超长行数，不进入公开统计。
    """

    long_lines: int = 0


class LiteralFallback:
    """正则查询含元字符时，在同一次内容观察内另按字面量收集命中；正则整次无命中才采用。

    模型常把含括号、点号的源码片段当字面量查找，按正则解释后静默无命中。回退不增加文件读取；
    字面量捕获超出上限时放弃回退，正则结果不受影响。POSIX 的 `_GrepRun` 与 Windows 的 grep
    都经 `start` 创建，只在正则主扫描尚无命中时调用 `observe`，结束时由 `grep_result` 决定是否采用。

    Attributes:
        args: 回退使用的输入：原正则输入的副本，`match_mode` 改为 `literal`。
        matcher: 按 `args` 构建的字面量匹配器。
        records: 回退自己的可见结果预算，与主扫描的预算分开计算。
        matches: 回退已接受的可见命中，按路径与行号升序。
        capture: 回退自己的 Artifact 捕获；整次搜索没有捕获时为 None。
        abandoned: 回退捕获超限后为 True；此后不再收集，回退也不会被采用。
    """

    def __init__(
        self, args: GrepInput, operation: ReadOperation, capture: SearchCapture | None
    ) -> None:
        """建立回退收集器；调用方应经 `start` 创建。

        Args:
            args: 字面量模式的 Grep 输入，即 `literal_fallback_args` 的结果。
            operation: 本次读取的取消与时限，用于构建匹配器。
            capture: 整次搜索的 Artifact 捕获；不为 None 时回退另建一个空捕获，None 时回退也不
                捕获。
        """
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
        """查询需要字面量回退时建立回退收集器，否则返回None；有`capture`时回退另有自己的捕获。

        只有正则模式（`RegexGrepInput` 且 `match_mode` 为 `regex`）且查询含正则元字符时才需要
        回退，判定见 `literal_fallback_args`。

        Args:
            args: 本次 Grep 的输入。
            operation: 本次读取的取消与时限。
            capture: 整次搜索的 Artifact 捕获；None 表示不另存。

        Returns:
            需要回退时为新的 `LiteralFallback`，否则为 None。
        """
        literal = literal_fallback_args(args)
        return None if literal is None else cls(literal, operation, capture)

    def observe(self, hits: Iterator[GrepMatch]) -> None:
        """收集一个文件的字面量命中；捕获超限时放弃回退，不影响正则结果。

        已放弃时直接返回。没有捕获时，回退的可见预算用完即停止消费这个文件的命中；有捕获时
        继续消费，让回退捕获完整。

        Args:
            hits: 一个文件的字面量命中（`grep_line_matches` 的结果），按行号升序；本方法消费它。

        Raises:
            ReadToolError: 除 `limit_exceeded` 以外的错误码（如 `timeout`）原样上抛；
                `limit_exceeded`（回退捕获超限）被吸收并把 `abandoned` 置为 True。
            TurnCancelled: 调用方取消。
        """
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
        """判断结果是否改用回退：正则没有任何命中、回退未被放弃且找到了字面量命中。

        Args:
            regex_matches: 正则主扫描接受的可见命中。

        Returns:
            三个条件同时成立时为 True，否则为 False。
        """
        return not regex_matches and not self.abandoned and bool(self.matches)

    def publish_to(self, capture: SearchCapture | None) -> None:
        """把回退捕获的记录并入整次搜索的捕获；任一方不存在时不做任何事。

        只在决定改用回退结果时调用；正则主扫描此时没有命中，整次捕获里也没有正则记录。
        并入时不再检查 Artifact 上限：回退捕获在追加时已受同样的上限约束。

        Args:
            capture: 整次搜索的 Artifact 捕获；None 表示不另存。
        """
        if capture is not None and self.capture is not None:
            capture.body.extend(self.capture.body)
            capture.records += self.capture.records


def timed_out_with_results(
    error: ReadToolError,
    args: GrepInput,
    matches: Sequence[GrepMatch],
    fallback: LiteralFallback | None,
) -> bool:
    """判断一次读取错误能否改为返回已找到的命中（ADR 0162）。

    读取时限到了而快照与正则 Grep 已经找到命中时，返回这些命中，不以超时失败：Windows 上第一次
    搜索新检出的大仓库，读文件内容要先经 Defender 扫描，同类工具同样要十几秒。没有命中、
    或原字面量 Grep，照旧以超时失败。

    Args:
        error: 搜索过程中抛出的读取错误。
        args: 本次 Grep 的输入。
        matches: 主扫描已接受的可见命中。
        fallback: 字面量回退收集器；None 表示本次查询没有回退。

    Returns:
        错误码是 `timeout`、输入是 `GrepSnapshotInput`（含正则 Grep），且主扫描或回退已有命中时
        为 True；否则为 False，调用方应重新抛出该错误。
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

    POSIX 与 Windows 的 grep 共用。

    流程：
    1. 回退可以替换时（见 `LiteralFallback.replaces`），把回退捕获并入整次捕获，命中与截断
       原因都改用回退的，并设 `literal_fallback` 为 True；
    2. 读取时限到了而结果尚未因预算截断时，截断原因为 `time_limit`（ADR 0162）；
    3. 按输入种类选输出合同并校验。

    Args:
        args: 本次 Grep 的输入。
        stats: 本次扫描的冻结统计。
        matches: 主扫描接受的可见命中，按路径与行号升序。
        reason: 主扫描可见结果的截断原因；None 表示未截断。
        fallback: 字面量回退收集器；None 表示本次查询没有回退。
        capture: 整次搜索的 Artifact 捕获；None 表示不另存。
        timed_out: 读取时限到了还没搜完、结果只含已找到的命中时为 True。

    Returns:
        快照与正则 Grep 为 `GrepSnapshotOutput`，原字面量 Grep 为 `GrepOutput`；
        `scan_complete` 只在未截断且没有缺口时为 True。
    """
    # `fields` 收集只在改用回退时才出现的附加字段；`final` 是最终的截断原因。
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

    流程：
    1. 建立本次运行状态：先构建匹配器，正则无效时在读任何文件之前失败；
    2. 边遍历边按 include 筛选，逐个读取候选并收集命中；无权读取的文件计入
       `unreadable_entries`；
    3. 没有捕获时可见结果预算用完即停止读取后续文件；有捕获时读完整个范围；
    4. 读取错误中只有“快照与正则 Grep 超时且已有命中”被吸收并记为超时，其余原样上抛；
    5. 冻结统计；有捕获时，无缺口且未超时才把捕获标为完整；由 `grep_result` 组装输出。

    Args:
        workspace: 本次搜索所在的工作区能力。
        args: 已通过合同校验的 Grep 输入（`GrepInput`、`GrepSnapshotInput` 或 `RegexGrepInput`）。
        operation: 本次读取的取消与时限。
        capture: 收集全部命中的 Artifact 捕获；None 表示不另存，只返回可见结果。

    Returns:
        原字面量 Grep 为 `GrepOutput`，快照与正则 Grep 为 `GrepSnapshotOutput`。

    Raises:
        ReadToolError: `no_files_searched`（起点下有文件但无一符合include）、`limit_exceeded`、
            `workspace_changed`、`timeout`（没有可返回的命中时），以及打开起点时的各错误码。
        RegexSearchError: `tool_regex_unavailable`、`tool_regex_invalid`、`tool_regex_timeout`。
        FileNotFoundError: 起点不存在。
        PermissionError: 起点或遍历中的起点目录不可读。
        TurnCancelled: 调用方取消。
    """
    run = _GrepRun.start(workspace, args, operation, capture)
    # 为 True 表示读取时限到了、结果只含已找到的命中。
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
    """一次Grep的累积状态：匹配器、字面量回退、扫描统计、可见结果预算、已接受的命中与捕获。

    由 `grep` 经 `start` 创建，只在一个工作线程里使用。

    Attributes:
        workspace: 本次搜索所在的工作区能力。
        args: 本次 Grep 的输入。
        operation: 本次读取的取消与时限。
        capture: 整次搜索的 Artifact 捕获；None 表示不另存。
        matcher: 按 `args` 构建的逐行匹配器。
        fallback: 字面量回退收集器；查询不需要回退时为 None。
        scan: 扫描计数与上限。
        records: 主扫描的可见结果预算。
        matches: 主扫描已接受的可见命中，按路径与行号升序。
    """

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
        """先构建匹配器（正则无效时在读任何文件之前就报错），再建立字面量回退与各项预算。

        Args:
            workspace: 本次搜索所在的工作区能力。
            args: 本次 Grep 的输入。
            operation: 本次读取的取消与时限。
            capture: 整次搜索的 Artifact 捕获；None 表示不另存。

        Returns:
            计数为 0、命中为空的运行状态。

        Raises:
            RegexSearchError: 正则引擎不可用或表达式无效，见 `build_line_matcher`。
            ReadToolError: `timeout`。
            TurnCancelled: 调用方取消。
        """
        matcher = build_line_matcher(args, operation)
        fallback = LiteralFallback.start(args, operation, capture)
        scan, records = _scan_for(args), _Records(args)
        return cls(workspace, args, operation, capture, matcher, fallback, scan, records, [])

    def search_file(self, node: _Candidate) -> None:
        """读一个候选文件并收集命中；文件不是文本时跳过。

        快照Grep要求读取前后文件的修订状态不变，否则报`workspace_changed`。正则在此前所有文件里
        都还没有命中时，同一份文本再交给字面量回退收集（不增加文件读取）。

        流程：
        1. 打开候选并核对身份；记下读取前的修订状态，修订号是工作区范围、路径与该状态的摘要；
        2. 读取并解码；快照 Grep 再取一次修订状态，与读取前不同即失败；
        3. 文件过大、不是 UTF-8 或是二进制时跳过（已计入统计）；
        4. 逐行匹配，把命中放进可见结果与捕获；
        5. 有回退且主扫描至今（含本文件）没有命中时，把同一份文本交给回退收集。

        Args:
            node: 遍历给出、已通过 include 筛选的候选文件。

        Raises:
            ReadToolError: `workspace_changed`、`limit_exceeded`、`timeout`等。
            RegexSearchError: 单行匹配超时（`tool_regex_timeout`）。
            PermissionError: 文件不可读，由调用方计入`unreadable_entries`。
            TurnCancelled: 调用方取消。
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

        Args:
            hits: 一个文件的命中（`grep_line_matches` 的结果），按行号升序；本方法消费它。

        Raises:
            ReadToolError: `limit_exceeded`（捕获超过 Artifact 上限）、`timeout`。
            RegexSearchError: 单行匹配超时（`tool_regex_timeout`）。
            TurnCancelled: 调用方取消。
        """
        for hit in hits:
            encoded = hit.model_dump_json()
            if self.capture is not None:
                self.capture.append(encoded)
            if self.records.accept(encoded):
                self.matches.append(hit)
            elif self.capture is None:
                break
