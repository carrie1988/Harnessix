"""Turn执行期间的用户输入：补充输入（Steering）与提问的回答。

`TurnInputs`承担`AgentRuntime.steer_turn`与`reply_question`两个公共入口。两者都只把用户输入写入
Session，不唤醒、不打断、也不继续驱动Turn：Steering由执行中的Turn在下一个模型步骤边界看到，提问的
回答由调用方随后以`resume_turn`续跑时消费。

本模块不负责：查找与核对提问的纯函数（`interaction_replies`）、回答事件的构造（`question_events`）、
审批的答复（`approval_replies`）。
"""

from __future__ import annotations

from uuid import UUID, uuid5

from harnessix.agent.interaction_replies import (
    find_question,
    find_question_answer,
    require_answerable_question,
)
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.public_boundary import PublicBoundary
from harnessix.agent.question_events import question_answer_events
from harnessix.agent.runtime_state import RuntimeState
from harnessix.domain.errors import KernelError
from harnessix.thread.models import (
    EventDraft,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    TextContent,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn


class TurnInputs:
    """把用户在Turn执行期间给出的输入原子写入Session。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类没有状态。
    并发：状态判断与追加在Thread锁内完成；写入不登记为正在执行的Turn。调用方不得已持有该Thread
    的锁（锁不可重入）。
    """

    def __init__(
        self, services: KernelServices, state: RuntimeState, boundary: PublicBoundary
    ) -> None:
        """记下共用依赖、调度状态与入站保护。

        Args:
            services: Runtime的共用依赖；本类用到其中的Session、工具目录与提问能力开关。
            state: Runtime的调度状态；本类用它核对Runtime已经打开并取得Thread锁。
            boundary: 公共边界的保护检查；写入之前检查用户输入。
        """
        self._services = services
        self._state = state
        self._boundary = boundary

    async def steer_turn(
        self,
        thread_id: UUID,
        turn_id: UUID,
        text: str,
        *,
        request_id: str,
    ) -> Turn:
        """把用户补充输入原子追加到当前Turn；不创建新Turn或取消当前Provider。

        流程：
        1. 校验`request_id`长度为 1 至 256、`text`长度为 1 至 1000000（两者都按Unicode字符数
           计），并做入站保护检查。
        2. 由Turn与`request_id`派生用户消息Item的ID，同一请求总是同一个Item。
        3. 在Thread锁内读取Turn：Turn不在可接受Steering的状态（`finalizing`、`cancelling`或
           终态）时拒绝；同一Item已存在时，内容相同则原样返回（幂等），不同则拒绝。
        4. 以CAS在同一事务中追加该用户消息Item的开始与完成事件。

        本方法不唤醒、不打断正在执行的Turn：执行中的Turn在下一个模型步骤边界看到这条消息
        （`ModelStepCloser.close_model_step`据此重入，见`docs/modules/agent.md`第13.3节）；停在
        等待边界的Turn在续跑后看到它。

        Args:
            thread_id: 见`AgentRuntime.steer_turn`的同名参数。
            turn_id: 见`AgentRuntime.steer_turn`的同名参数。
            text: 见`AgentRuntime.steer_turn`的同名参数。
            request_id: 见`AgentRuntime.steer_turn`的同名参数。

        Returns:
            见`AgentRuntime.steer_turn`。

        Raises:
            KernelError: 见`AgentRuntime.steer_turn`。
        """

        self._state.ensure_open()
        if not request_id or len(request_id) > 256:
            raise KernelError("steering_invalid", "Steering request_id长度必须为1到256")
        if not text or len(text) > 1_000_000:
            raise KernelError("steering_invalid", "Steering正文长度必须为1到1000000")
        await self._boundary.validate_input({"text": text, "request_id": request_id})
        content = TextContent(kind="user_message", text=text)
        item_id = uuid5(turn_id, f"harnessix.turn-steering/v1:{request_id}")
        # 第 3、4 步在同一把锁内：状态判断与追加之间Turn不会被本Runtime的其他命令改变。
        async with self._state.lock(thread_id):
            thread = await self._services.store.get_thread(thread_id)
            turn = get_turn(thread, turn_id)
            if turn.status not in {
                TurnStatus.ACCEPTED,
                TurnStatus.PREPARING_CONTEXT,
                TurnStatus.CALLING_MODEL,
                TurnStatus.EXECUTING_TOOLS,
                TurnStatus.WAITING_APPROVAL,
                TurnStatus.WAITING_INPUT,
            }:
                raise KernelError("steering_closed", "Turn已经关闭，不再接受Steering")
            existing = next((item for item in turn.items if item.item_id == item_id), None)
            if existing is not None:
                if existing.status != ItemStatus.COMPLETED or existing.content != content:
                    raise KernelError("steering_conflict", "Steering身份已经绑定其他输入")
                return turn
            updated = await self._services.store.append(
                thread_id,
                [
                    EventDraft(
                        turn_id=turn_id,
                        payload=ItemStarted(item_id=item_id, content=content),
                    ),
                    EventDraft(
                        turn_id=turn_id,
                        payload=ItemFinished(
                            item_id=item_id,
                            content=content,
                            status=ItemStatus.COMPLETED,
                        ),
                    ),
                ],
                expected_sequence=thread.sequence,
            )
            return get_turn(updated, turn_id)

    async def reply_question(
        self,
        thread_id: UUID,
        turn_id: UUID,
        question_id: UUID,
        *,
        answer: str,
    ) -> Turn:
        """把Question、Answer和ask_user Tool Result按同一Session事务结算。

        流程：
        1. 核对Runtime启用了提问能力，`answer`长度为 1 至 4000 个Unicode字符，并做入站保护检查。
        2. 在Thread锁内：找到提问；已有回答时，回答相同则原样返回（幂等），不同则拒绝。
        3. 核对提问仍可回答（`require_answerable_question`）与`ask_user`工具契约未变。
        4. 以CAS在同一事务中追加回答Item、Turn从`waiting_input`回到`executing_tools`、`ask_user`
           调用的Tool Result（`question_answer_events`）。

        本方法不继续驱动Turn；之后由调用方以`resume_turn`续跑。

        Args:
            thread_id: 见`AgentRuntime.reply_question`的同名参数。
            turn_id: 见`AgentRuntime.reply_question`的同名参数。
            question_id: 见`AgentRuntime.reply_question`的同名参数。
            answer: 见`AgentRuntime.reply_question`的同名参数。

        Returns:
            见`AgentRuntime.reply_question`。

        Raises:
            KernelError: 见`AgentRuntime.reply_question`。
        """

        self._state.ensure_open()
        if not self._services.options.questions_enabled:
            raise KernelError("question_not_enabled", "当前Runtime未启用提问能力")
        if not answer or len(answer) > 4000:
            raise KernelError("question_answer_invalid", "提问回答长度必须为1到4000")
        await self._boundary.validate_input({"answer": answer})
        async with self._state.lock(thread_id):
            thread = await self._services.store.get_thread(thread_id)
            turn = get_turn(thread, turn_id)
            question_item = find_question(turn, question_id)
            existing = find_question_answer(turn, question_id)
            if existing is not None:
                if existing.answer != answer:
                    raise KernelError("question_conflict", "提问已经绑定其他回答")
                return turn
            call = require_answerable_question(turn, question_item)
            self._services.catalog.validate_contract(call)
            updated = await self._services.store.append(
                thread_id,
                question_answer_events(turn_id, question_id, call.call_id, answer),
                expected_sequence=thread.sequence,
            )
            return get_turn(updated, turn_id)
