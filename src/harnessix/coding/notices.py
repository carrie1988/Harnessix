"""主动告诉模型它自己看不出来的事：开始前已有的改动、上一轮已取消、限额快用完。

每条提示在一轮中只给一次，写入对话后不再改动，模型服务因此可以继续使用前面内容的缓存。
时间限额由 dcode 提醒，这里只管模型调用次数与令牌。
"""

import re
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage

from harnessix.coding.supervision import Turn, in_main_agent
from harnessix.protocol.host_notices import HOST_NOTICE

# 上一轮被用户取消。对话中看不出它是被取消的，模型会接着做。
_CANCELLED = (
    f"{HOST_NOTICE}The user cancelled the previous task before it finished. Do not resume it"
    " unless the latest message asks for that; respond to the latest message."
)
# 会话开始前已有的改动。模型分不清是谁改的，收尾清理时可能把用户的改动还原。
_CHANGES = (
    f"{HOST_NOTICE}Before this session started, the workspace already had the uncommitted changes"
    " listed below (git status --short). They are not your changes. Leave these files as they"
    " are: do not revert, delete or clean them up, unless the user asks you to change them."
)
# 改动太多，没有全部列出时的补充。
_MORE_CHANGES = (
    " The list is incomplete: treat any other modified or untracked file that you did not create"
    " or change yourself as pre-existing too."
)
# 列出改动的命令。不使用仓库自己指定的监视程序，也不改写索引。
_STATUS = "git --no-optional-locks -c core.fsmonitor=false status --short -- ."
# 大仓库可能很慢，超过这个时长就不列出。
_STATUS_TIMEOUT_S = 30
# `git status --short` 的一行：两个状态字符，一个空格，然后是路径。其余是 git 的警告。
_CHANGE = re.compile(r"[ MTADRCU?!]{2} \S")
# 最多列出多少改动。
_MAX_CHANGES, _MAX_CHANGE_CHARS = 64, 4000

# 限额剩到一半时的建议。
_HALF = (
    "About half of the budget is used. Decide what is still needed to finish and verify the work,"
    " and leave out the rest."
)
# 剩到四分之一时的建议。
_QUARTER = "About a quarter of the budget is left. Finish the work now and verify it."
# 只够收尾时的建议。
_FINAL = (
    "When the budget runs out the task is cut off at once and ends as failed, without a final"
    " answer. Stop exploring: make sure your work is in place, check it once with the most relevant"
    " test or command, then reply with your final summary."
)
# 剩下的次数或令牌比例少到只够收尾。
_FINAL_CALLS, _FINAL_TOKENS = 10, 0.1


class Notices(AgentMiddleware[Any, Any, Any]):
    """在模型调用之前加入到期的提示，只给主 Agent。"""

    def __init__(self, turn: Turn) -> None:
        """指定所属的一轮对话。

        Args:
            turn: 共用对象。
        """
        self.turn = turn

    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """加入还没有给过的提示。

        Args:
            state: 对话状态。
            runtime: 上游传入，没有使用。

        Returns:
            加入的消息；没有新的提示时为 None。
        """
        if not in_main_agent():
            return None
        transcript, messages = self.turn.transcript, []
        seen = {message.id for message in state["messages"]}
        due = self._on_budget() if transcript.steps else await self._at_start()
        for topic, text in due.items():
            notice_id = transcript.identify(f"notice:{topic}")
            if str(notice_id) not in seen:
                await transcript.said(notice_id, text, origin="harnessix")
                messages.append(HumanMessage(text, id=str(notice_id)))
        return {"messages": messages} if messages else None

    async def _at_start(self) -> dict[str, str]:
        """得出一轮开始时的提示。

        Returns:
            提示，键是它在本轮中的名称。
        """
        task = self.turn.transcript.task
        if task.after_cancellation:
            return {"cancelled": _CANCELLED}
        # 接着之前的对话时，工作区里可能已经有 Agent 自己的改动。
        changes = await self._changes() if task.continues is None else []
        if not changes:
            return {}
        listed = "\n".join(changes[:_MAX_CHANGES])[:_MAX_CHANGE_CHARS]
        complete = listed == "\n".join(changes)
        return {"changes": f"{_CHANGES}{'' if complete else _MORE_CHANGES}\n{listed}"}

    async def _changes(self) -> list[str]:
        """列出工作区中没有提交的改动。

        Returns:
            每个文件一行；没有改动、不是 Git 仓库或无法读取时为空。
        """
        done = await self.turn.machine.aexecute(_STATUS, timeout=_STATUS_TIMEOUT_S)
        lines = done.output.splitlines() if done.exit_code == 0 else []
        return [line for line in lines if _CHANGE.match(line)]

    def _on_budget(self) -> dict[str, str]:
        """得出剩余限额到达的关口。

        Returns:
            提示，键是关口的名称；用掉不到一半时为空。
        """
        transcript = self.turn.transcript
        limits = transcript.task.limits
        calls, tokens = limits.max_steps - transcript.steps, limits.max_tokens - transcript.tokens
        tokens_left = tokens / limits.max_tokens
        left = min(calls / limits.max_steps, tokens_left)
        if left > 1 / 2:
            return {}
        stage, advice = "half", _HALF
        if left <= 1 / 4:
            ending = calls <= _FINAL_CALLS or tokens_left <= _FINAL_TOKENS
            stage, advice = ("final", _FINAL) if ending else ("quarter", _QUARTER)
        facts = f"{calls} of {limits.max_steps} model calls"
        if tokens_left <= 1 / 2:
            facts += f" and {tokens:,} of {limits.max_tokens:,} tokens"
        return {stage: f"{HOST_NOTICE}Budget checkpoint: {facts} are left. {advice}"}
