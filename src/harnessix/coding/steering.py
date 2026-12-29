"""执行过程中用户追加的说明，以及“请收尾”的处理。"""

from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse, hook_config
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from harnessix.coding.records import Note
from harnessix.coding.supervision import ModelHandler, Turn, in_main_agent
from harnessix.protocol.wrap_up import WRAP_UP_NOTICE


class Steering(AgentMiddleware[Any, Any, Any]):
    """把用户中途追加的说明与收尾的要求送给模型。说明只交给主 Agent。"""

    def __init__(self, turn: Turn) -> None:
        """指定所属的一轮对话。

        Args:
            turn: 共用对象。
        """
        self.turn = turn

    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """把尚未处理的说明加入对话。

        Args:
            state: 对话状态。
            runtime: 上游传入，没有使用。

        Returns:
            加入的消息；没有新的说明时为 None。
        """
        if not in_main_agent():
            return None
        notes = await self._unread(state)
        for note in notes:
            await self.turn.transcript.said(note.note_id, note.text)
        messages = [HumanMessage(note.text, id=str(note.note_id)) for note in notes]
        return {"messages": messages} if messages else None

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """模型准备结束，但还有没处理的说明时，让它继续。

        Args:
            state: 对话状态。
            runtime: 上游传入，没有使用。

        Returns:
            跳转目标；可以结束时为 None。
        """
        last = state["messages"][-1]
        if not in_main_agent() or not isinstance(last, AIMessage) or last.tool_calls:
            return None
        records, turn_id = self.turn.records, self.turn.transcript.task.turn_id
        seen = {message.id for message in state["messages"]}
        heard = sum(str(note.note_id) in seen for note in await records.notes(turn_id))
        return None if await records.seal(turn_id, heard) else {"jump_to": "model"}

    async def awrap_model_call(
        self, request: ModelRequest[Any], handler: ModelHandler
    ) -> ModelResponse[Any]:
        """用户要求收尾后不再提供工具，主 Agent 与子 Agent 都只能给出总结。

        Args:
            request: 模型调用。
            handler: 执行模型调用。

        Returns:
            模型的回复。
        """
        if self.turn.transcript.wrapping_up:
            instructions = f"{request.system_prompt or ''}\n\n{WRAP_UP_NOTICE}"
            request = request.override(
                tools=[], tool_choice=None, system_message=SystemMessage(instructions)
            )
        return await handler(request)

    async def _unread(self, state: Any) -> list[Note]:
        """找出还没有加入对话的说明。

        Args:
            state: 对话状态。

        Returns:
            说明，按提交顺序排列。
        """
        seen = {message.id for message in state["messages"]}
        notes = await self.turn.records.notes(self.turn.transcript.task.turn_id)
        return [note for note in notes if str(note.note_id) not in seen]
