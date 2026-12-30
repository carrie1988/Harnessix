"""保护会话开始前工作区已有的改动：开始时告诉模型，准备结束时检查它们是否还在。

模型在 `git status` 中看到这些改动时分不清是谁改的，收尾清理时可能把用户的文件还原或删除。
"""

import re
from collections.abc import Sequence
from itertools import accumulate

from langchain_core.messages import AnyMessage, HumanMessage

from harnessix.coding.machine import Machine
from harnessix.protocol.host_notices import HOST_NOTICE

# 开始时的提示，后面列出改动。
_FOUND = (
    f"{HOST_NOTICE}Before this session started, the workspace already had the uncommitted changes"
    " listed below (git status --short). They are not your changes. Leave these files as they"
    " are: do not revert, delete or clean them up, unless the user asks you to change them. Some"
    " may look like build output or leftovers of your own commands; they were there before you ran"
    " anything, and a deleted untracked file cannot be recovered."
)
# 改动太多，没有全部列出时的补充。
_MORE = (
    " The list is incomplete: treat any other modified or untracked file that you did not create"
    " or change yourself as pre-existing too."
)
# 准备结束时改动已经不在的提示，后面列出路径。
_LOST = (
    f"{HOST_NOTICE}The files listed below had uncommitted changes before this session started, and"
    " those changes are gone now: the files were reverted or deleted. If you did that, restore each"
    " file to the content it had before the session (for example re-apply the diff you saw, or run"
    " git stash pop if you stashed it), then reply with your final summary. If the user asked for"
    " this change, or a file cannot be restored, leave it and say so in the summary."
)
# 随提示保存、不发给模型的数据：开始时的提交与改动，已经提示过不在了的路径。
_BEFORE, _TOLD = "harnessix_before", "harnessix_told"

# 不使用仓库自己指定的监视程序，也不改写索引；中文文件名按原样显示。
_GIT = "git --no-optional-locks -c core.fsmonitor=false -c core.quotePath=false"
# 大仓库可能很慢，超过这个时长就放弃。
_TIMEOUT_S = 30
# `git status --short` 的一行：两个状态字符，一个空格，然后是路径。其余是 git 的警告。
_CHANGE = re.compile(r"[ MTADRCU?!]{2} \S")
# 最多列出多少改动。
_MAX_CHANGES, _MAX_CHARS = 64, 4000


class ExistingChanges:
    """一个工作区在会话开始前已有的改动。"""

    def __init__(self, machine: Machine) -> None:
        """指定工作区。

        Args:
            machine: 本机环境。
        """
        self.machine = machine

    async def found(self) -> HumanMessage | None:
        """在会话开始时列出已有的改动。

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
        before = {"head": await self._head(), "changes": listed}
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
        if not lost:
            return None
        return HumanMessage("\n".join([_LOST, *lost]), additional_kwargs={_TOLD: lost})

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
