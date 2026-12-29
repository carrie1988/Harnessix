"""协议操作的实现：会话、各轮对话、审批与事件。

写操作的编号都由客户端的请求编号推导，重复发送同一个请求得到同样的结果，不需要另外保存请求记录。
"""

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID, uuid5

from harnessix.app_server.preview_streams import NO_PREVIEWS, PreviewStreams
from harnessix.coding.contracts import Limits
from harnessix.coding.records import Note
from harnessix.domain.errors import KernelError
from harnessix.host.engine import Engine
from harnessix.host.records import SavedRecords
from harnessix.host.retention import KEEP, context_dropped
from harnessix.host.store import Row, Store
from harnessix.host.timeline import (
    FIRST_CURSOR,
    is_finished,
    last_cursor,
    thread_event,
    thread_view,
    turn_event,
    turn_view,
)
from harnessix.protocol.contracts import (
    ApprovalRespondParams,
    ArtifactPageResult,
    ArtifactReadParams,
    EventsNextParams,
    EventsNextResult,
    EventsReplayParams,
    EventsReplayResult,
    PublicApprovalDecision,
    PublicBudget,
    PublicEvent,
    QuestionRespondParams,
    ThreadArchiveParams,
    ThreadCreateParams,
    ThreadForkParams,
    ThreadGetParams,
    ThreadListParams,
    ThreadListResult,
    ThreadResult,
    ThreadResumeParams,
    TurnCancelParams,
    TurnResult,
    TurnResumeParams,
    TurnRetryParams,
    TurnStartParams,
    TurnSteerParams,
)

# 自动作出的审批决定使用这个前缀，用户不能冒用。
SYSTEM_APPROVAL_ACTOR_PREFIX = "harnessix:"
# 重试时代替用户要求的内容。
RETRY_INSTRUCTIONS = (
    "继续完成上一轮未完成的请求。不要重复已完成的副作用；先核对当前Workspace与持久效果事实。"
)
# 一页事件的字节数上限，留出余量，使响应不超过协商的一帧。
_PAGE_BYTES = 256 * 1024
# 一页差异的字符数上限，由协议规定。
_PAGE_CHARS = 24 * 1024
# 没有收到通知时，重新检查的间隔。
_RECHECK_S = 1.0
# 重新启动后，等待任务恢复执行的时限。
_RESTART_S = 10.0


class AgentServiceError(KernelError):
    """协议操作被拒绝，错误码供客户端判断。"""


class AgentApplicationService:
    """本机会话的全部操作。"""

    def __init__(self, engine: Engine, workspace: Path) -> None:
        """指定引擎与工作区。

        Args:
            engine: 执行对话的引擎。
            workspace: 本进程负责的工作区，已解析符号链接。
        """
        self.engine = engine
        self.store = engine.store
        self.records = SavedRecords(engine.store.database)
        self.desk = engine.desk
        self.workspace = workspace
        self._locks: defaultdict[UUID, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._closed = asyncio.Event()

    async def close(self) -> None:
        """不再等待新的事件，正在等待的客户端立即得到响应。"""
        self._closed.set()

    async def create_thread(self, params: ThreadCreateParams, *, client: UUID) -> ThreadResult:
        """创建会话。不同客户端可以使用相同的请求编号。

        Args:
            params: 请求参数。
            client: 客户端的编号，与请求编号共同决定会话的编号。

        Returns:
            新的会话；同一请求重复发送时为已经创建的会话。

        Raises:
            AgentServiceError: 工作区不是启动产品时指定的工作区。
        """
        if await asyncio.to_thread(Path(params.workspace).resolve) != self.workspace:
            message = "Thread Workspace不属于当前产品运行时"
            raise AgentServiceError("workspace_not_configured", message)
        thread_id = uuid5(client, f"harnessix.protocol-thread/v1:{params.request_id}")
        await self.store.create(thread_id, str(self.workspace))
        return await self._thread(thread_id)

    async def get_thread(self, params: ThreadGetParams | ThreadResumeParams) -> ThreadResult:
        """读取会话。

        Args:
            params: 请求参数。

        Returns:
            会话。

        Raises:
            AgentServiceError: 会话不存在。
        """
        return await self._thread(params.thread_id)

    async def list_threads(self, params: ThreadListParams) -> ThreadListResult:
        """分页列出会话。

        Args:
            params: 请求参数。

        Returns:
            一页会话；还有更多时带有下一页的游标。

        Raises:
            AgentServiceError: 游标无效。
        """
        try:
            after = UUID(params.cursor) if params.cursor else None
        except ValueError:
            raise AgentServiceError("invalid_cursor", "Thread列表游标无效") from None
        found = await self.store.page(after, params.archived, params.limit + 1)
        page = found[: params.limit]
        views = [thread_view(item, await self.store.latest(item["thread_id"])) for item in page]
        more = len(found) > len(page)
        return ThreadListResult(
            threads=tuple(views), next_cursor=str(page[-1]["thread_id"]) if more else None
        )

    async def fork_thread(self, params: ThreadForkParams) -> ThreadResult:
        """分出新的会话，保留到指定的一轮为止的对话。

        Args:
            params: 请求参数。

        Returns:
            新的会话；同一请求重复发送时为已经创建的会话。

        Raises:
            AgentServiceError: 会话或指定的一轮不存在、这一轮还没有结束，或它的上下文已经清理。
        """
        source = params.source_thread_id
        target = uuid5(source, f"harnessix.thread-fork/v1:{params.request_id}")
        async with self._locks[source]:
            if await self.store.thread(target) is None:
                await self._require_thread(source)
                if turn_id := params.through_turn_id:
                    last: Row | None = await self._require_turn(source, turn_id)
                else:
                    last = await self.store.latest(source)
                await self.store.fork(source, target, await _last_kept(self.store, last))
        return await self._thread(target)

    async def archive_thread(self, params: ThreadArchiveParams) -> ThreadResult:
        """归档会话，此后不能继续对话。

        Args:
            params: 请求参数。

        Returns:
            归档后的会话。

        Raises:
            AgentServiceError: 会话不存在、还有没有结束的一轮，或已经用其他原因归档。
        """
        async with self._locks[params.thread_id]:
            thread = await self._require_thread(params.thread_id)
            latest = await self.store.latest(params.thread_id)
            if thread["archived_at"] and thread["archive_reason"] != params.reason:
                raise AgentServiceError("thread_archive_conflict", "Thread已用其他原因归档")
            if latest and not is_finished(latest):
                raise AgentServiceError("thread_busy", "Thread还有没有结束的Turn")
            await self.store.archive(params.thread_id, params.reason)
        self.desk.wake(params.thread_id)
        return await self._thread(params.thread_id)

    async def start_turn(self, params: TurnStartParams) -> TurnResult:
        """开始新的一轮。

        Args:
            params: 请求参数。

        Returns:
            新的一轮；同一请求重复发送时为已经登记的一轮。

        Raises:
            AgentServiceError: 会话不存在、已经归档、正在执行，或请求标识已用于其他内容。
        """
        turn_id = uuid5(params.thread_id, f"harnessix.turn/v1:{params.request_id}")
        return await self._start(params, turn_id, params.prompt, None)

    async def retry_turn(self, params: TurnRetryParams) -> TurnResult:
        """在新的一轮中继续没有完成的一轮。

        Args:
            params: 请求参数。

        Returns:
            新的一轮；同一请求重复发送时为已经登记的一轮。

        Raises:
            AgentServiceError: 除 `start_turn` 的各种情况外，还有来源不是最近一轮，或来源已经完成。
        """
        turn_id = uuid5(params.thread_id, f"harnessix.turn-retry/v1:{params.request_id}")
        return await self._start(params, turn_id, RETRY_INSTRUCTIONS, params.source_turn_id)

    async def _start(
        self,
        params: TurnStartParams | TurnRetryParams,
        turn_id: UUID,
        prompt: str,
        retry_of: UUID | None,
    ) -> TurnResult:
        """登记并提交一轮对话。

        Args:
            params: 请求参数。
            turn_id: 这一轮的编号。
            prompt: 用户的要求。
            retry_of: 重试哪一轮。

        Returns:
            这一轮。
        """
        thread_id, limits = params.thread_id, _limits(params.budget)
        async with self._locks[thread_id]:
            existing = await self.store.turn(thread_id, turn_id)
            if existing is None:
                await self._add_turn(params, turn_id, prompt, retry_of, limits)
            elif (existing["prompt"], existing["retry_of"], existing["limits"]) != (
                *(prompt, retry_of),
                limits.model_dump(),
            ):
                raise AgentServiceError("idempotency_conflict", "请求标识已用于其他内容")
        self.desk.wake(thread_id)
        return TurnResult(turn=turn_view(await self._require_turn(thread_id, turn_id)))

    async def _add_turn(
        self,
        params: TurnStartParams | TurnRetryParams,
        turn_id: UUID,
        prompt: str,
        retry_of: UUID | None,
        limits: Limits,
    ) -> None:
        """核对会话的状态，登记并提交新的一轮。

        Args:
            params: 请求参数。
            turn_id: 这一轮的编号。
            prompt: 用户的要求。
            retry_of: 重试哪一轮；None 表示不是重试。
            limits: 限额。

        Raises:
            AgentServiceError: 会话已经归档、正在执行，或来源不能重试。
        """
        thread = await self._require_thread(params.thread_id)
        latest = await self.store.latest(params.thread_id)
        if thread["archived_at"]:
            raise AgentServiceError("thread_archived", "Thread已经归档")
        if latest and not is_finished(latest):
            raise AgentServiceError("thread_busy", "Thread已有正在执行的Turn")
        if retry_of:
            source = await self._require_turn(params.thread_id, retry_of)
            if latest is None or latest["turn_id"] != retry_of:
                raise AgentServiceError("turn_retry_not_latest", "只能重试最近的Turn")
            if source["state"] == "succeeded":
                raise AgentServiceError("turn_not_retryable", "已完成的Turn不能重试")
        turn = {
            "thread_id": params.thread_id,
            "position": latest["position"] + 1 if latest else 1,
            "turn_id": turn_id,
            "first_cursor": last_cursor(thread, latest),
            "request_id": params.request_id,
            "retry_of": retry_of,
            "prompt": prompt,
            "limits": limits.model_dump(),
        }
        await self.store.add_turn(turn)
        await self.engine.submit(turn)

    async def resume_turn(self, params: TurnResumeParams) -> TurnResult:
        """返回正在执行的一轮。进程重启后会自动继续，不需要客户端驱动。

        Args:
            params: 请求参数。

        Returns:
            这一轮。

        Raises:
            AgentServiceError: 这一轮不存在或已经结束。
        """
        turn = await self._require_turn(params.thread_id, params.turn_id)
        if is_finished(turn):
            raise AgentServiceError("turn_not_resumable", "Turn已经结束")
        return TurnResult(turn=turn_view(turn))

    async def cancel_turn(self, params: TurnCancelParams) -> TurnResult:
        """请求取消一轮对话。已经结束时没有影响。

        Args:
            params: 请求参数。

        Returns:
            这一轮。正在执行的步骤可能还没有停下，结束以事件为准。

        Raises:
            AgentServiceError: 这一轮不存在。
        """
        turn = await self._require_turn(params.thread_id, params.turn_id)
        if not is_finished(turn):
            await self.engine.cancel(turn["run_id"])
            turn = await self._require_turn(params.thread_id, params.turn_id)
        return TurnResult(turn=turn_view(turn))

    async def steer_turn(self, params: TurnSteerParams) -> TurnResult:
        """向正在执行的一轮追加说明。说明立即出现在记录中，模型在下一步读到。

        Args:
            params: 请求参数。

        Returns:
            这一轮。

        Raises:
            AgentServiceError: 这一轮不存在、不再接受说明，或请求标识已用于其他内容。
        """
        turn = await self._require_turn(params.thread_id, params.turn_id)
        note_id = uuid5(params.turn_id, f"harnessix.turn-steering/v1:{params.request_id}")
        sent = {note.note_id: note.text for note in await self.records.notes(params.turn_id)}
        if note_id in sent:
            if sent[note_id] != params.text:
                raise AgentServiceError("steering_conflict", "请求标识已用于其他内容")
        elif is_finished(turn) or not await self.records.add_note(
            params.turn_id, Note(note_id, params.text)
        ):
            raise AgentServiceError("steering_closed", "Turn已经关闭，不再接受Steering")
        await self.desk.tell(params.turn_id, note_id, params.text)
        return TurnResult(turn=turn_view(turn))

    async def respond_approval(self, params: ApprovalRespondParams) -> TurnResult:
        """交付审批决定。

        Args:
            params: 请求参数。

        Returns:
            这一轮。

        Raises:
            AgentServiceError: 审批不存在、已经有其他决定、内容摘要不符，或审批人的名称由系统保留。
        """
        decision, approval_id = params.decision, params.approval_id
        if decision.actor.startswith(SYSTEM_APPROVAL_ACTOR_PREFIX):
            raise AgentServiceError("invalid_params", "审批人不能使用系统保留前缀")
        turn = await self._require_turn(params.thread_id, params.turn_id)
        fingerprint = await self._asked(turn, approval_id)
        if fingerprint is None:
            await self._require_same_decision(turn, approval_id, decision)
        elif fingerprint != params.fingerprint:
            raise AgentServiceError("approval_mismatch", "审批指纹不匹配")
        else:
            await self.desk.decide(approval_id, decision)
        return TurnResult(
            turn=turn_view(await self._require_turn(params.thread_id, params.turn_id))
        )

    async def _asked(self, turn: Row, approval_id: UUID) -> str | None:
        """得出正在等待决定的审批。

        重新启动后，任务要先恢复执行，才会再次提出原来的审批，因此可能需要等待。

        Args:
            turn: 一轮对话。
            approval_id: 审批。

        Returns:
            审批内容的摘要；不在等待时为 None。
        """
        clock = asyncio.get_running_loop()
        ends_at = clock.time() + _RESTART_S
        while (fingerprint := self.desk.waiting(approval_id)) is None:
            current = await self._require_turn(turn["thread_id"], turn["turn_id"])
            decided = await self.records.approval(turn["run_id"], approval_id)
            left_s = ends_at - clock.time()
            if current["status"] != "waiting_approval" or decided or left_s <= 0:
                return None
            with self.engine.services.signals.subscribe(str(turn["run_id"])) as stored:
                if self.desk.waiting(approval_id) is None:
                    await _any_of((stored, self._closed), min(left_s, _RECHECK_S))
        return fingerprint

    async def _require_same_decision(
        self, turn: Row, approval_id: UUID, decision: PublicApprovalDecision
    ) -> None:
        """审批已经不在等待时，核对是否为重复发送的同一个决定。

        Args:
            turn: 一轮对话。
            approval_id: 审批。
            decision: 决定。
        """
        saved = await self.records.approval(turn["run_id"], approval_id)
        if saved is None:
            raise AgentServiceError("approval_not_found", "审批不存在或已经失效")
        if saved != decision.model_dump(mode="json"):
            raise AgentServiceError("approval_closed", "审批已经有了其他决定")

    async def respond_question(self, params: QuestionRespondParams) -> TurnResult:
        """回答提问。当前没有启用提问工具。

        Args:
            params: 请求参数。

        Returns:
            不会返回。

        Raises:
            AgentServiceError: 总是抛出，说明没有启用提问。
        """
        raise AgentServiceError("question_not_enabled", "当前Runtime未启用提问能力")

    async def replay_events(self, params: EventsReplayParams) -> EventsReplayResult:
        """读取一页历史事件。

        Args:
            params: 请求参数。

        Returns:
            一页事件，以及已经读到的游标。

        Raises:
            AgentServiceError: 会话不存在。
        """
        thread = await self._require_thread(params.thread_id)
        latest = await self.store.latest(params.thread_id)
        events: list[PublicEvent] = []
        size, scanned, end = 0, params.after_cursor, last_cursor(thread, latest)
        async for cursor, event in self._events(thread, scanned, end):
            size += len(event.model_dump_json()) if event else 0
            if events and (size > _PAGE_BYTES or len(events) == params.limit):
                break
            scanned = cursor
            if event:
                events.append(event)
        return EventsReplayResult(
            thread_id=params.thread_id,
            events=tuple(events),
            scanned_through=scanned,
            has_more=scanned < end,
        )

    async def _events(
        self, thread: Row, after: int, end: int
    ) -> AsyncIterator[tuple[int, PublicEvent | None]]:
        """按顺序读取会话的事件。

        Args:
            thread: 会话。
            after: 从哪个游标之后开始。
            end: 最后一个事件的游标。

        Yields:
            游标与公开事件；不公开的事件为 None。
        """
        if after < FIRST_CURSOR:
            yield FIRST_CURSOR, thread_event(thread, FIRST_CURSOR)
        for turn in await self.store.turns(thread["thread_id"], after):
            seen = max(0, after - turn["first_cursor"])
            while turn["run_id"] and (found := await self.engine.events(turn["run_id"], seen)):
                for event in found:
                    yield turn["first_cursor"] + event.seq, turn_event(turn, event)
                seen = found[-1].seq
        if thread["archived_at"] and after < end:
            yield end, thread_event(thread, end)

    async def next_events(
        self,
        params: EventsNextParams,
        *,
        include_deltas: bool = True,
        previews: PreviewStreams = NO_PREVIEWS,
    ) -> EventsNextResult:
        """等待新的事件或实时预览。

        Args:
            params: 请求参数。
            include_deltas: 是否需要实时预览。
            previews: 客户端需要哪些附加的预览。

        Returns:
            事件或预览；等待时限内都没有时标记为超时。
        """
        clock = asyncio.get_running_loop()
        ends_at = clock.time() + params.wait_ms / 1000
        replay = EventsReplayParams(
            thread_id=params.thread_id, after_cursor=params.after_cursor, limit=params.limit
        )
        while True:
            latest = await self.store.latest(params.thread_id)
            topic = str(latest["run_id"]) if latest else str(params.thread_id)
            with (
                self.engine.services.signals.subscribe(topic) as stored,
                self.desk.listening(params.thread_id) as live,
            ):
                page = await self.replay_events(replay)
                if page.scanned_through > params.after_cursor or page.has_more:
                    return EventsNextResult(replay=page)
                if include_deltas:
                    deltas, more, gap = self.desk.take(params.thread_id, params.limit)
                    if deltas or gap:
                        found = EventsNextResult(
                            replay=page, deltas=tuple(deltas), live_has_more=more, live_gap=gap
                        )
                        return previews.visible(found)
                left_s = ends_at - clock.time()
                if left_s <= 0 or self._closed.is_set():
                    return EventsNextResult(replay=page, timed_out=True)
                await _any_of((stored, live, self._closed), min(left_s, _RECHECK_S))

    async def read_artifact(self, params: ArtifactReadParams) -> ArtifactPageResult:
        """读取一页差异。

        Args:
            params: 请求参数。

        Returns:
            一页文字；还有更多时带有下一页的起点。

        Raises:
            AgentServiceError: 附件不存在或已经过期。
        """
        found = await self.records.artifact(params.thread_id, params.artifact_id)
        if found is None:
            raise AgentServiceError("artifact_not_found", "Artifact不存在或已过期")
        reference, content = found
        lines = content.splitlines(keepends=True)[params.offset :]
        page: list[str] = []
        size = 0
        for line in lines[: params.limit]:
            size += len(line)
            if page and size > _PAGE_CHARS:
                break
            page.append(line)
        more = len(page) < len(lines)
        return ArtifactPageResult(
            artifact=reference,
            offset=params.offset,
            text="".join(page),
            next_offset=params.offset + len(page) if more else None,
        )

    async def _thread(self, thread_id: UUID) -> ThreadResult:
        """读取会话的公开结构。

        Args:
            thread_id: 会话。

        Returns:
            会话。
        """
        thread = await self._require_thread(thread_id)
        return ThreadResult(thread=thread_view(thread, await self.store.latest(thread_id)))

    async def _require_thread(self, thread_id: UUID) -> Row:
        """读取会话，不存在时报错。

        Args:
            thread_id: 会话。

        Returns:
            会话。
        """
        thread = await self.store.thread(thread_id)
        if thread is None:
            raise AgentServiceError("thread_not_found", "Thread不存在")
        return thread

    async def _require_turn(self, thread_id: UUID, turn_id: UUID) -> Row:
        """读取一轮对话，不存在时报错。

        Args:
            thread_id: 会话。
            turn_id: 一轮对话。

        Returns:
            这一轮与它的执行情况。
        """
        turn = await self.store.turn(thread_id, turn_id)
        if turn is None:
            raise AgentServiceError("turn_not_found", "Turn不存在")
        return turn


def _limits(budget: PublicBudget | None) -> Limits:
    """转换限额。

    Args:
        budget: 客户端给出的限额；None 表示使用默认值。

    Returns:
        限额。
    """
    return Limits.model_validate(budget.model_dump(by_alias=False)) if budget else Limits()


async def _any_of(events: tuple[asyncio.Event, ...], timeout_s: float) -> None:
    """等待其中任意一个事件，或到达时限。

    Args:
        events: 事件。
        timeout_s: 时限。
    """
    waits = [asyncio.create_task(event.wait()) for event in events]
    try:
        await asyncio.wait(waits, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for wait in waits:
            wait.cancel()


async def _last_kept(store: Store, turn: Row | None) -> int:
    """得出分叉时保留的最后一轮。

    Args:
        store: 会话存储。
        turn: 从哪一轮之后分出；会话还没有对话时为 None。

    Returns:
        这一轮的序号；会话还没有对话时为 0。

    Raises:
        AgentServiceError: 这一轮还没有结束，或它的上下文已经清理。
    """
    if turn is None:
        return 0
    if not is_finished(turn):
        raise AgentServiceError("thread_busy", "Turn还没有结束，不能从这里分叉")
    if await context_dropped(store.database, turn["thread_id"], turn["position"]):
        reason = f"这个Turn的上下文已经清理，只能从最近{KEEP.days}天的Turn分叉"
        raise AgentServiceError("turn_context_expired", reason)
    return int(turn["position"])
