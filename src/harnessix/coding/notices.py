"""主动告诉模型它自己看不出来的事：开始前已有的改动、它们后来不见了、上一轮已取消、限额快用完。

每条提示在一轮中只给一次，写入对话后不再改动，模型服务因此可以继续使用前面内容的缓存。
时间限额由 dcode 提醒，这里只管模型调用次数与令牌。
"""

from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import hook_config
from langchain_core.messages import AIMessage, HumanMessage

from harnessix.coding.existing_changes import ExistingChanges
from harnessix.coding.supervision import Turn, in_main_agent
from harnessix.protocol.host_notices import HOST_NOTICE

# 上一轮被用户取消。对话中看不出它是被取消的，模型会接着做。
_CANCELLED = (
    f"{HOST_NOTICE}The user cancelled the previous task before it finished. Do not resume it"
    " unless the latest message asks for that; respond to the latest message."
)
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
    """在模型调用之前与准备结束时加入提示，只给主 Agent。"""

    def __init__(self, turn: Turn) -> None:
        """指定所属的一轮对话。

        Args:
            turn: 共用对象。
        """
        self.turn = turn
        self.existing = ExistingChanges(turn.machine)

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
        transcript = self.turn.transcript
        if transcript.steps == 0:
            return await self._say(state, await self._at_start())
        due = self._on_budget()
        # 次数用完时立即中止，不会经过 `aafter_model` 的检查，因此最后几次调用之前都检查。
        if transcript.task.limits.max_steps - transcript.steps <= _FINAL_CALLS:
            due["lost"] = await self.existing.lost(state["messages"])
        return await self._say(state, due)

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """模型准备结束时，检查开始前已有的改动是否还在，不在时让它处理。

        Args:
            state: 对话状态。
            runtime: 上游传入，没有使用。

        Returns:
            加入的提示与跳转目标；可以结束时为 None。
        """
        reply = state["messages"][-1]
        if not in_main_agent() or not isinstance(reply, AIMessage) or reply.tool_calls:
            return None
        transcript = self.turn.transcript
        limits = transcript.task.limits
        spent = transcript.steps >= limits.max_steps or transcript.tokens >= limits.max_tokens
        # 限额已经用完或不能再调用工具时，不再提示，按完成处理。
        if spent or transcript.wrapping_up:
            return None
        lost = await self.existing.lost(state["messages"])
        said = await self._say(state, {"lost": lost})
        return said | {"jump_to": "model"} if said else None

    async def _say(self, state: Any, due: dict[str, HumanMessage | None]) -> dict[str, Any] | None:
        """把本轮还没有给过的提示加入对话。

        Args:
            state: 对话状态。
            due: 提示，键是它在本轮中的名称；None 表示不需要提示。

        Returns:
            加入的消息；没有新的提示时为 None。
        """
        transcript, messages = self.turn.transcript, []
        seen = {message.id for message in state["messages"]}
        for topic, notice in due.items():
            notice_id = transcript.identify(f"notice:{topic}")
            if notice and str(notice_id) not in seen:
                await transcript.said(notice_id, notice.text, origin="harnessix")
                messages.append(notice.model_copy(update={"id": str(notice_id)}))
        return {"messages": messages} if messages else None

    async def _at_start(self) -> dict[str, HumanMessage | None]:
        """得出一轮开始时的提示。

        Returns:
            提示，键是它在本轮中的名称。
        """
        task = self.turn.transcript.task
        if task.after_cancellation:
            return {"cancelled": HumanMessage(_CANCELLED)}
        # 接着之前的对话时，工作区里可能已经有 Agent 自己的改动。
        return {"changes": await self.existing.found()} if task.continues is None else {}

    def _on_budget(self) -> dict[str, HumanMessage | None]:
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
        text = f"{HOST_NOTICE}Budget checkpoint: {facts} are left. {advice}"
        return {stage: HumanMessage(text)}
