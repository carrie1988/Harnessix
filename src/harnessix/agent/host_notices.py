"""宿主说明的发布：在模型步骤的边界，把宿主要告诉模型的事实落为`user_message`文本Item。

三类说明都由Turn循环在固定位置触发；说明的正文与身份由各自的模块判定，本模块只读取Session、
复核时机并提交：

- 请求说明（`request_notes`模块）：下一次模型请求之前，预算关口、时限与调用上限、工具目录的说明；
- 工具步骤说明（`step_notices`模块）：一步的工具结果全部落账之后，宿主已经观察到的事实；
- 会话基线说明（`session_baseline`模块）：Turn开始时Workspace里已有的未提交改动，以及完成前发现的
  改动丢失。

每条说明的Item ID由Turn与触发位置派生，同一位置重入时得到同一个ID，已经落账的说明不会再发。

本模块不负责：判定说明的正文与身份、预算准入、改变可执行的工具，也不决定Turn在说明之后如何继续；
说明与用户Steering一样是新的用户输入，由Turn循环按既有规则重入下一步。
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
from harnessix.thread.models import EventDraft, Thread, Turn, TurnStatus
from harnessix.thread.reducer import get_turn


class HostNoticePublisher:
    """把到期的宿主说明写入Session；每条说明的身份由Turn与位置派生，重入不会重复发布。

    生命周期：`AgentRuntime.__init__`创建一个实例，实例随Runtime存续。
    所有权：本类没有状态；“哪些说明已经发过”只从Turn的持久Item判断。
    并发：驱动该Turn的Task在步骤边界顺序调用本类的方法。`append_request_notes`自己取Thread锁并以
    CAS追加；其余方法经`KernelServices.commit`提交。调用方不得已持有该Thread的锁。
    """

    def __init__(self, services: KernelServices) -> None:
        """记下共用依赖。

        Args:
            services: Runtime的共用依赖；本类用到其中的行为选项、Thread锁、Session、工具目录、
                工具步骤说明来源、会话基线观察端口与`commit`。
        """
        self._services = services

    async def append_request_notes(self, thread: Thread, turn: Turn) -> None:
        """为下一次模型请求补记到期的请求说明；`history_notes`与`limits_notice`两个开关都关闭时不做任何事。

        步骤：
        1. 用调用方手里的Turn快照判断是否有到期的说明（`_build_due_notes`）；绝大多数步骤没有，
           此时不取锁、不读Session，直接返回。
        2. 有到期的说明时，在Thread锁内重读Turn：Turn已经离开`preparing_context`（例如正在取消）时
           不写入；否则按重读的Turn重新判断，再以CAS追加。

        Args:
            thread: 调用方刚读到的Thread快照；`turn`可能比其中的同一Turn更新。
            turn: 调用方刚读到的Turn快照，处于`preparing_context`。

        Raises:
            KernelError: 宿主工具视图返回了不合法的工具选择，或Session拒绝追加。
        """
        # 两次判断用同一时刻，锁外判断与锁内判断对时间预算的结论一致。
        now = utc_now()
        # 第1步：锁外用快照预判，没有到期说明的步骤不取锁。
        if not self._build_due_notes(thread, turn, now):
            return
        thread_id = thread.thread_id
        # 第2步：锁内重读并重新判断，避免与并发的取消或Steering写入交错；CAS保证按重读的序号追加。
        async with self._services.thread_lock(thread_id):
            thread = await self._services.store.get_thread(thread_id)
            current = get_turn(thread, turn.turn_id)
            if current.status != TurnStatus.PREPARING_CONTEXT:
                return
            events = self._build_due_notes(thread, current, now)
            if events:
                await self._services.store.append(
                    thread_id, events, expected_sequence=thread.sequence
                )

    def _build_due_notes(self, thread: Thread, turn: Turn, now: datetime) -> list[EventDraft]:
        """按宿主开关生成本步到期的请求说明事件；没有到期的说明时返回空列表。

        开启`history_notes`时，预算关口、上限（另需开启`limits_notice`）与目录说明都落为历史Item；
        只开启`limits_notice`时，只写预算关口与上限说明，目录说明仍由Provider映射逐请求附加；
        两个开关都关闭时不写任何说明。

        Args:
            thread: `turn`所在Thread的投影；已加载的按需工具从它推出。
            turn: 用于判断的Turn（锁外快照或锁内重读的Turn）。
            now: 判断时间预算所用的当前时刻。

        Returns:
            到期说明的事件草稿（每条说明两条事件）；没有到期的说明或两个开关都关闭时为空列表。

        Raises:
            KernelError: 开启`history_notes`且配置了工具视图时，视图返回了不合法的工具选择
                （错误码`model_tool_view_invalid`）。
        """
        options = self._services.options
        if options.history_notes:
            catalog = self._build_catalog_note(thread, turn)
            return request_note_events(turn, catalog, now, limits=options.limits_notice)
        if options.limits_notice:
            return request_note_events(turn, None, now, limits=True)
        return []

    def _build_catalog_note(self, thread: Thread, turn: Turn) -> str | None:
        """生成本步的工具目录说明正文；没有宿主工具视图时返回None。

        没有工具视图时，整轮可执行的工具集合不变，不需要目录说明。

        Args:
            thread: 当前Thread投影；已加载的按需工具从它推出。
            turn: 当前Turn；工具视图据它选出本步的工具。

        Returns:
            `catalog_note`给出的目录说明正文；没有工具视图，或视图的选择与没有视图时相同且本Turn
            还没有发过目录说明时为None。

        Raises:
            KernelError: 视图返回了不合法的工具选择，错误码`model_tool_view_invalid`
                （由`ToolCatalog.model_tools_for_turn`校验）。
        """
        catalog = self._services.catalog
        if catalog.view is None:
            return None
        selection = catalog.model_tools_for_turn(thread, turn)
        return catalog_note(turn, selection, catalog.advertised_without_view(thread, turn))

    async def append_step_notice(self, thread_id: UUID, turn_id: UUID) -> None:
        """在一步的全部工具结果落账之后调用；说明来源给出事实时追加一条宿主说明，否则不产生事件。

        没有注入说明来源（`step_notices`）时立即返回。说明的身份由Turn与步骤派生；本步已经发过，
        或本Turn的说明数已达到上限时不再发（见`step_notice_text`）。

        Args:
            thread_id: 目标Thread。
            turn_id: 刚执行完一步工具调用的Turn。

        Raises:
            KernelError: 公开输出保护拒绝说明正文，或提交失败。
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

    async def publish_session_baseline_notice(
        self, notice: BaselineNotice, thread_id: UUID, turn_id: UUID, token: CancelToken
    ) -> None:
        """会话基线的说明有正文时落为`user_message`；没有启用会话基线时不做任何事。

        完成前的丢失复核先于终结判定落账：补发的说明与运行中Steering一样使本步重入，而不是让
        Turn完成。

        Args:
            notice: 生成说明事件的函数：开场公告（`baseline_announcement`）或丢失复核
                （`baseline_loss_notice`），见`session_baseline`模块。
            thread_id: 目标Thread。
            turn_id: 当前Turn。
            token: 取消令牌，观察Workspace时使用。

        Raises:
            KernelError: 公开输出保护拒绝说明正文，或提交失败。
            TurnCancelled: 观察Workspace期间Turn被取消。
        """
        if self._services.session_baseline is None:
            return
        thread = await self._services.store.get_thread(thread_id)
        events = await notice(self._services.session_baseline, thread, turn_id, token)
        if events:
            await self._services.commit(thread_id, turn_id, [event.payload for event in events])
