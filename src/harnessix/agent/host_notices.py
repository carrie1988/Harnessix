"""宿主说明的发布：在模型步骤的边界把宿主要告诉模型的事实落为用户消息Item。

三类说明都由Turn循环在固定位置触发，内容各由对应模块判定，这里只负责读取Session、复核时机并提交：

- 请求说明（`request_notes`）：下一次模型请求之前，预算关口、上限与工具目录的说明；
- 工具步骤说明（`step_notices`）：一步的工具结果全部落账之后，宿主已观察到的事实；
- 会话基线说明（`session_baseline`）：Turn开始时已有的未提交改动，以及完成前发现的丢失。

本模块不负责：判定说明的内容与身份（见上述模块）、预算准入、改变可执行工具，也不决定Turn在
说明之后如何继续——说明与用户Steering一样是新输入，由Turn循环按既有规则重入。
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.request_notes import catalog_note, request_note_events
from harnessix.agent.session_baseline import BaselineNotice
from harnessix.agent.step_notices import step_notice_events
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.models import utc_now
from harnessix.thread.models import EventDraft, Turn, TurnStatus
from harnessix.thread.reducer import get_turn


class HostNoticePublisher:
    """把到期的宿主说明写入Session；每条说明的身份由Turn与位置派生，重入不会重复发布。

    生命周期：`AgentRuntime.__init__`创建一次，随Runtime存续。
    所有权：没有自己的状态；“哪些说明已经发过”只从Turn的持久Item判断。
    并发：由驱动该Turn的Task在步骤边界顺序调用。`append_request_notes`自己取Thread锁，其余
    方法经`KernelServices.commit`提交；调用方不得已持有该Thread的锁。
    """

    def __init__(self, services: KernelServices) -> None:
        """记下共用依赖。"""
        self._services = services

    async def append_request_notes(self, thread_id: UUID, turn: Turn) -> None:
        """为下一步模型请求补记到期的请求说明；两个开关（history_notes、limits_notice）都没开时不做任何事。

        先用调用方手里的Turn快照判断，绝大多数步骤没有到期的说明，不加锁也不读Session；
        有到期的说明时在线程CAS内重读并重判后追加。Turn已离开准备阶段（如正在取消）时不写。

        Args:
            thread_id: 目标Thread。
            turn: 调用方刚读到的Turn快照，处于准备阶段。

        Raises:
            KernelError: 工具视图返回了不合法的选择，或Session拒绝追加。
        """
        now = utc_now()
        if not self._due_notes(turn, now):
            return
        async with self._services.thread_lock(thread_id):
            thread = await self._services.store.get_thread(thread_id)
            current = get_turn(thread, turn.turn_id)
            if current.status != TurnStatus.PREPARING_CONTEXT:
                return
            events = self._due_notes(current, now)
            if events:
                await self._services.store.append(
                    thread_id, events, expected_sequence=thread.sequence
                )

    def _due_notes(self, turn: Turn, now: datetime) -> list[EventDraft]:
        """按宿主开关判断本步到期的说明；只开limits_notice时不写目录说明（仍由Provider映射附加）。"""
        options = self._services.options
        if options.history_notes:
            catalog = self._catalog_note(turn)
            return request_note_events(turn, catalog, now, limits=options.limits_notice)
        if options.limits_notice:
            return request_note_events(turn, None, now, limits=True)
        return []

    def _catalog_note(self, turn: Turn) -> str | None:
        """本步的目录说明正文；没有工具视图时可执行集合整轮不变，不需要说明。"""
        catalog = self._services.catalog
        if catalog.view is None:
            return None
        selection = catalog.model_tools_for_turn(turn)
        return catalog_note(turn, selection, catalog.model_facing_definitions())

    async def append_step_notice(self, thread_id: UUID, turn_id: UUID) -> None:
        """在一步的全部工具结果落账之后调用；来源有事实时追加一条宿主说明，否则不产生事件。

        未注入说明来源时立即返回。说明的身份由Turn与步骤派生，本步已发过或达到每Turn上限时
        不再发（见`step_notice_text`）。

        Raises:
            KernelError: 公开保护拒绝说明正文，或提交失败。
        """
        source = self._services.step_notices
        if source is None:
            return
        thread = await self._services.store.get_thread(thread_id)
        turn = get_turn(thread, turn_id)
        drafts = step_notice_events(source, thread, turn)
        if not drafts:
            return
        await self._services.commit(thread_id, turn_id, [draft.payload for draft in drafts])

    async def session_baseline_notice(
        self, notice: BaselineNotice, thread_id: UUID, turn_id: UUID, token: CancelToken
    ) -> None:
        """会话基线的宿主说明有内容才落为用户消息，未启用会话基线时不做任何事。

        完成前的复核先于终结判定落账：补发的说明与运行中Steering一样使本步重入，而不是完成Turn。

        Args:
            notice: 产生说明事件的函数（开场公告或丢失复核，见`session_baseline`）。
            thread_id: 目标Thread。
            turn_id: 当前Turn。
            token: 取消令牌，观察工作区时使用。

        Raises:
            KernelError: 公开保护拒绝说明正文，或提交失败。
            TurnCancelled: 观察工作区期间Turn被取消。
        """
        if self._services.session_baseline is None:
            return
        thread = await self._services.store.get_thread(thread_id)
        events = await notice(self._services.session_baseline, thread, turn_id, token)
        if events:
            await self._services.commit(thread_id, turn_id, [event.payload for event in events])
