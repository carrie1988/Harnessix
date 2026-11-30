"""内置Coding Tool：校验Glob和Grep模式的长度及语法边界，并按Grep的include筛选候选文件。"""

from __future__ import annotations

from collections.abc import Iterator
from fnmatch import fnmatchcase
from typing import Protocol

from harnessix.tools.contracts import ReadToolError
from harnessix.tools.search_contracts import GrepInput, GrepSnapshotInput, validate_pattern

# 进入Grep合同摘要的include语义：与此前“静默返回空结果”的版本不是同一合同。
GREP_INCLUDE_RULE = "not-applied-to-file-start-and-fails-when-no-file-matches"


def relative_to_start(path: str, start: str) -> str:
    """候选路径相对搜索起点的写法；起点本身是文件时取文件名。

    Args:
        path: 候选文件相对工作区根的路径，位于起点之下或就是起点。
        start: 搜索起点，相对工作区根；“.”表示根。

    Returns:
        起点是根时原样返回；`path` 就是起点时返回文件名；否则返回去掉“起点/”前缀的部分。
    """
    if start == ".":
        return path
    if path == start:
        return path.rsplit("/", 1)[-1]
    return path[len(start) + 1 :]


def grep_include(args: GrepInput) -> PathPattern | BasenamePattern:
    """快照与正则Grep的include按文件名匹配任意深度；原字面量合同保持逐段路径语义。

    Args:
        args: 本次 Grep 的输入。

    Returns:
        快照与正则 Grep 为 `include_pattern(args.include)` 的结果；原字面量 Grep 为 `PathPattern`。
    """
    if isinstance(args, GrepSnapshotInput):
        return include_pattern(args.include)
    return PathPattern(args.include)


class _Located(Protocol):
    """带工作区相对路径的候选文件；POSIX与Windows的候选类型都满足。"""

    @property
    def path(self) -> str:
        """相对工作区根的路径。"""
        ...


def select_included[C: _Located](candidates: list[C], args: GrepInput, start: str) -> list[C]:
    """按include筛选要搜索的文件；POSIX与原生读取端共用。

    起点本身是文件时不筛选：模型已点名要搜的文件，include若写成相对仓库根的通配会把它筛掉。
    起点下有文件却无一匹配include时如实失败：一个文件也没搜的空结果会被读成“文件里没有”。

    Args:
        candidates: 遍历得到的全部候选文件。
        args: 本次 Grep 的输入。
        start: 搜索起点，相对工作区根。

    Returns:
        要搜索的候选，保持原顺序；起点本身是文件时原样返回；没有候选时为空列表。

    Raises:
        ReadToolError: `no_files_searched`，有候选但无一符合 include。
    """
    if len(candidates) == 1 and candidates[0].path == start:
        return candidates
    pattern = grep_include(args)
    selected = [node for node in candidates if pattern.matches(relative_to_start(node.path, start))]
    if candidates and not selected:
        raise ReadToolError("no_files_searched")
    return selected


def included_while_walking[C: _Located](
    candidates: Iterator[C], args: GrepInput, start: str
) -> Iterator[C]:
    """快照与正则Grep边遍历边筛选（ADR 0162第2版），规则与select_included相同；其余Grep先遍历完。

    起点本身是文件时不筛选；整棵树走完、有文件却无一符合include时失败。时限先到或已达max_results时
    调用方不再取，不判断“没有文件符合”。

    Args:
        candidates: 遍历按完整路径字典序给出的候选。
        args: 本次 Grep 的输入；不是快照 Grep 时先把 `candidates` 全部取完再筛选。
        start: 搜索起点，相对工作区根。

    Yields:
        符合 include 的候选，保持遍历顺序。

    Raises:
        ReadToolError: `no_files_searched`，走完整棵树、有候选但无一符合 include。
    """
    if not isinstance(args, GrepSnapshotInput):
        yield from select_included(list(candidates), args, start)
        return
    # `seen` 表示遍历给出过候选；`selected` 表示至少有一个候选符合 include。
    pattern, seen, selected = grep_include(args), False, False
    for node in candidates:
        if node.path == start:
            yield node
            return
        seen = True
        if pattern.matches(relative_to_start(node.path, start)):
            selected = True
            yield node
    if seen and not selected:
        raise ReadToolError("no_files_searched")


def include_pattern(pattern: str) -> PathPattern | BasenamePattern:
    """grep的include：不含“/”时按文件名匹配任意深度（与rg -g一致），否则按起点相对路径逐段匹配。

    Args:
        pattern: 已通过合同校验的 include。

    Returns:
        `BasenamePattern` 或 `PathPattern`。
    """
    if "/" in pattern:
        return PathPattern(pattern)
    return BasenamePattern(pattern)


class BasenamePattern:
    """只匹配相对路径的最后一段，目录深度不限。

    快照与正则 Grep 中不含“/”的 include 使用它；构造后不可变。
    """

    def __init__(self, pattern: str) -> None:
        """校验并保存模式。

        Args:
            pattern: 不含“/”的文件名模式，语法见 `validate_pattern`。

        Raises:
            PydanticCustomError: 模式语法不受支持。
        """
        self._pattern = validate_pattern(pattern)

    def matches(self, path: str) -> bool:
        """路径最后一段是否匹配模式（大小写敏感）。

        Args:
            path: 相对搜索起点的路径。

        Returns:
            最后一段匹配时为 True，否则为 False。
        """
        return fnmatchcase(path.rsplit("/", 1)[-1], self._pattern)


class PathPattern:
    """按“/”分段的路径模式：标准库处理单段通配；有界状态表处理 **，不递归展开文件系统。

    Glob 的 pattern 与含“/”的 include 使用它；构造后不可变，可在线程间共享。
    """

    def __init__(self, pattern: str) -> None:
        """校验模式并按“/”切成段。

        Args:
            pattern: 相对路径模式，语法见 `validate_pattern`。

        Raises:
            PydanticCustomError: 模式语法不受支持。
        """
        self._parts = tuple(validate_pattern(pattern).split("/"))

    def matches(self, path: str) -> bool:
        """相对路径是否被整个模式匹配（大小写敏感）。

        `previous[i]`表示模式已处理的前缀能否恰好匹配路径的前i段；`**`可以吃下零到多段，
        其余段各匹配恰好一段。时间与空间都是模式段数乘路径段数，不回溯。

        Args:
            path: 相对搜索起点的路径，以“/”分隔。

        Returns:
            整个模式恰好匹配全部路径段时为 True，否则为 False。
        """
        names = path.split("/")
        previous = [True] + [False] * len(names)
        for pattern in self._parts:
            current = [False] * (len(names) + 1)
            if pattern == "**":
                current[0] = previous[0]
                for index in range(1, len(current)):
                    current[index] = previous[index] or current[index - 1]
            else:
                for index, name in enumerate(names, start=1):
                    current[index] = previous[index - 1] and fnmatchcase(name, pattern)
            previous = current
        return previous[-1]

    def may_contain(self, directory: str) -> bool:
        """这个目录（相对搜索起点）下是否可能有匹配的文件；不可能时子树不必遍历（ADR 0165）。

        与matches同一张状态表：目录的各段被模式的前若干段完全吃下、且还剩至少一段时，才可能有匹配；
        `**`结尾的模式也算。不剪枝时`tests/format/**/*.ts`从仓库根遍历全仓，触发扫描上限而没有任何结果。

        Args:
            directory: 目录相对搜索起点的路径；空串或“.”表示起点本身。

        Returns:
            目录下可能有匹配的文件时为 True；确定不可能时为 False。
        """
        if directory in {"", "."}:
            return True
        names = directory.split("/")
        previous = [True] + [False] * len(names)
        for pattern in self._parts:
            if previous[-1]:
                return True
            current = [False] * (len(names) + 1)
            if pattern == "**":
                current[0] = previous[0]
                for index in range(1, len(current)):
                    current[index] = previous[index] or current[index - 1]
            else:
                for index, name in enumerate(names, start=1):
                    current[index] = previous[index - 1] and fnmatchcase(name, pattern)
            previous = current
        return self._parts[-1] == "**" and previous[-1]
