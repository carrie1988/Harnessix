"""保护会话开始前工作区已有的改动：开始时告诉模型并留下副本，准备结束时检查它们是否还在。

模型在 `git status` 中看到这些改动时分不清是谁改的，收尾清理时可能把用户的文件还原或删除。提示不能
完全避免这种情况，而没有提交的内容在 Git 中找不回来，因此保存副本。
"""

import asyncio
import json
import re
import shutil
import tempfile
from collections.abc import Sequence
from itertools import accumulate
from pathlib import Path

from langchain_core.messages import AnyMessage, HumanMessage

from harnessix.coding.machine import Machine
from harnessix.protocol.host_notices import HOST_NOTICE

# 开始时的提示，后面列出改动。
_FOUND = (
    f"{HOST_NOTICE}Before this session started, the workspace already had the uncommitted changes"
    " listed below (git status --short). They are not your changes. Leave these files as they"
    " are: do not revert, delete or clean them up, unless the user asks you to change them. Some"
    " may look like build output or leftovers of your own commands; they were there before you ran"
    " anything."
)
# 改动太多，没有全部列出时的补充。
_MORE = (
    " The list is incomplete: treat any other modified or untracked file that you did not create"
    " or change yourself as pre-existing too."
)
# 准备结束时改动已经不在的提示，后面列出路径与副本。
_LOST = (
    f"{HOST_NOTICE}The files listed below had uncommitted changes before this session started, and"
    " those changes are gone now: the files were reverted or deleted. If you did that, restore each"
    " file now: copy it back from the copy shown after it, which holds its content from before the"
    " session, and do not rebuild it. Without a copy, re-apply the diff you saw, or run git stash"
    " pop if you stashed it. Then reply with your final summary. If the user asked for this change,"
    " or a file cannot be restored, leave it and say so in the summary."
)
# 随提示保存、不发给模型的数据：开始时的提交、改动与副本目录，已经提示过不在了的路径。
_BEFORE, _TOLD = "harnessix_before", "harnessix_told"

# 不使用仓库自己指定的监视程序，也不改写索引；中文文件名按原样显示。
_GIT = "git --no-optional-locks -c core.fsmonitor=false -c core.quotePath=false"
# 大仓库可能很慢，超过这个时长就放弃。
_TIMEOUT_S = 30
# `git status --short` 的一行：两个状态字符，一个空格，然后是路径。其余是 git 的警告。
_CHANGE = re.compile(r"[ MTADRCU?!]{2} \S")
# 最多列出多少改动。
_MAX_CHANGES, _MAX_CHARS = 64, 4000
# 一次会话的副本最多占用多少字节，放不下的文件不保存；一个工作区保留最近几次会话的副本。
_MAX_COPY_BYTES, _KEPT_SESSIONS = 256 * 1024 * 1024, 5


class ExistingChanges:
    """一个工作区在会话开始前已有的改动。"""

    def __init__(self, machine: Machine) -> None:
        """指定工作区。

        Args:
            machine: 本机环境。
        """
        self.machine = machine

    async def found(self) -> HumanMessage | None:
        """在会话开始时列出已有的改动，并保存副本。

        Returns:
            提示；没有改动、不是 Git 仓库或无法读取时为 None。
        """
        changes, _ = await self._changes()
        if not changes:
            return None
        sizes = accumulate(len(change) + 1 for change in changes[:_MAX_CHANGES])
        listed = [
            change for change, size in zip(changes, sizes, strict=False) if size <= _MAX_CHARS
        ]
        prose = _FOUND if len(listed) == len(changes) else _FOUND + _MORE
        copies = await asyncio.to_thread(self._save, listed)
        before = {"head": await self._head(), "changes": listed, "copies": str(copies)}
        return HumanMessage("\n".join([prose, *listed]), additional_kwargs={_BEFORE: before})

    async def lost(self, messages: Sequence[AnyMessage]) -> HumanMessage | None:
        """找出已经被还原或删除的改动。改成别的内容不算，每个文件只提示一次。

        Args:
            messages: 对话中的全部消息，包括之前各轮。

        Returns:
            提示；改动都在、开始时没有改动，或无法判断时为 None。
        """
        kept = [message.additional_kwargs for message in messages]
        before = next((data[_BEFORE] for data in kept if _BEFORE in data), None)
        if before is None:
            return None
        changes, complete = await self._changes()
        # 有了新的提交或换了分支时，不能根据状态判断改动去了哪里。
        if not complete or await self._head() != before["head"]:
            return None
        told = {path for data in kept for path in data.get(_TOLD, ())}
        lost = [path for path in _missing(before["changes"], changes) if path not in told]
        return _gone(lost, Path(before["copies"])) if lost else None

    def _save(self, changes: Sequence[str]) -> Path:
        """把有改动的文件复制到工作区的私有目录，并清理更早的副本。

        不能提供给模型的文件（例如 `.env`）与放不下的文件不保存；单个文件复制失败不影响会话。

        Args:
            changes: `git status --short` 的各行。

        Returns:
            这次会话的副本所在的目录，其中的相对路径与工作区相同。
        """
        boundary, left = self.machine.boundary, _MAX_COPY_BYTES
        kept = boundary.private / "existing"
        kept.mkdir(mode=0o700, parents=True, exist_ok=True)
        copies = Path(tempfile.mkdtemp(dir=kept))
        for name in (_file_name(change[3:]) for change in changes):
            source, target = boundary.workspace / name, copies / name
            try:
                size = source.lstat().st_size
                if source.is_dir() or size > left or boundary.refuses_reading(source.resolve()):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target, follow_symlinks=False)
            except OSError:
                continue
            left -= size
        sessions = sorted(kept.iterdir(), key=lambda path: path.stat().st_mtime_ns, reverse=True)
        for old in sessions[_KEPT_SESSIONS:]:
            shutil.rmtree(old, ignore_errors=True)
        return copies

    async def _changes(self) -> tuple[list[str], bool]:
        """列出工作区中没有提交的改动。

        Returns:
            每个文件一行，以及是否完整。
        """
        command = f"{_GIT} status --short --untracked-files=all -- ."
        done = await self.machine.aexecute(command, timeout=_TIMEOUT_S)
        if done.exit_code != 0:
            return [], False
        lines = [line for line in done.output.splitlines() if _CHANGE.match(line)]
        return lines, not done.truncated

    async def _head(self) -> str:
        """读取当前的提交。

        Returns:
            提交的编号；还没有提交时是 git 的错误信息，同样可以比较。
        """
        done = await self.machine.aexecute(f"{_GIT} rev-parse HEAD", timeout=_TIMEOUT_S)
        return done.output.strip()


def _file_name(path: str) -> str:
    """得出 `git status --short` 中的路径所指的文件。

    Args:
        path: 路径，改名时包含新旧两个名称。

    Returns:
        相对路径。改名时是新的名称；git 给含有空格等字符的名称加上的引号已经去掉。
    """
    name = path.rpartition(" -> ")[2]
    try:
        return json.loads(name) if name.startswith('"') else name
    except ValueError:
        return name


def _gone(lost: list[str], copies: Path) -> HumanMessage:
    """生成改动已经不在的提示，有副本的注明位置。

    Args:
        lost: `git status --short` 中的路径。
        copies: 副本目录。

    Returns:
        提示。
    """
    lines = [_LOST]
    for path in lost:
        copy = copies / _file_name(path)
        saved = copy.is_file() or copy.is_symlink()
        lines.append(f"{path} (copy: {copy})" if saved else path)
    return HumanMessage("\n".join(lines), additional_kwargs={_TOLD: lost})


def _missing(before: Sequence[str], now: Sequence[str]) -> list[str]:
    """比较两次的改动，找出已经不在的。

    Args:
        before: 之前 `git status --short` 的各行。
        now: 现在的各行。

    Returns:
        已经没有改动的路径，以及后来被删除的路径。
    """
    codes = {change[3:]: change[:2] for change in now}
    earlier = ((change[:2], change[3:]) for change in before)
    return [
        path
        for code, path in earlier
        if path not in codes or ("D" in codes[path] and "D" not in code)
    ]
