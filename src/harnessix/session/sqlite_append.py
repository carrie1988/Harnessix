"""Session新事件CAS和同事务认证提交；保留原幂等事实，禁止重签重复事件。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Protocol
from uuid import UUID

import aiosqlite
from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.session.sqlite_publication import checkpoint, persist_event, verified_event
from harnessix.session.store_publication import EMPTY_PREFIX, SessionPublicationBinding
from harnessix.thread.models import AgentEvent, EventDraft, Thread
from harnessix.thread.reducer import apply_event
from harnessix.thread.tool_rejections import require_closed_rejections


class AppendStore(Protocol):
    """仅同事务写入需要的内部端口，不扩大公共SessionStore合同。"""

    _publication: SessionPublicationBinding | None
    _fault: Callable[[str], None]

    async def _snapshot(self, database: aiosqlite.Connection, thread_id: UUID) -> Thread | None: ...
    async def _save(
        self,
        database: aiosqlite.Connection,
        thread: Thread,
        *,
        prefix: str | None = None,
        history_bytes: int | None = None,
    ) -> None: ...


def parse_event_row(row: aiosqlite.Row) -> AgentEvent:
    """解析无认证Store的事件行；结构或版本不支持、载荷与索引不一致都按事件损坏失败。"""
    try:
        event = AgentEvent.model_validate_json(row["event_json"])
    except ValidationError:
        raise KernelError("event_corrupt", "事件结构损坏或版本不支持") from None
    if (
        str(event.thread_id) != row["thread_id"]
        or event.sequence != row["sequence"]
        or str(event.event_id) != row["event_id"]
    ):
        raise KernelError("event_corrupt", "事件载荷与索引不一致")
    return event


def freeze_batch(drafts: Sequence[EventDraft]) -> tuple[EventDraft, ...]:
    """先做值拷贝，冻结调用方可能持有的嵌套arguments；空批次与重复事件ID不符合契约。"""
    try:
        batch = tuple(
            EventDraft.model_validate_json(d.model_dump_json(warnings="error")) for d in drafts
        )
    except ValueError:
        raise KernelError("invalid_batch", "事件批次不符合契约") from None
    if not batch or len({d.event_id for d in batch}) != len(batch):
        raise KernelError("invalid_batch", "事件批次为空或包含重复 ID")
    return batch


async def append_in_transaction(
    store: AppendStore,
    database: aiosqlite.Connection,
    thread_id: UUID,
    batch: tuple[EventDraft, ...],
    expected_sequence: int,
) -> tuple[Thread, bool]:
    """先验证重复事实与原Snapshot，再对真正新事件逐个保护并提交证明。

    在调用方已开启的写事务内执行，不提交。判定顺序：

    1. 批内任一事件ID已经存在时，必须整批都已存在、内容与所属Thread相同、序号恰好是
       `expected_sequence`之后的连续区间；这是一次幂等重放，不写入。否则`event_conflict`。
    2. 全是新事件时，Thread当前序号必须等于`expected_sequence`，否则`sequence_conflict`。
    3. 逐个归约并写入事件（认证Store同时写入Seal与链前缀），整批归约完再核对拒绝闭合，
       最后写投影与签名检查点。

    Returns:
        追加后的Thread（幂等重放时是当前投影），以及本次是否写入了新事件。
    """
    matched = await _read_stored_duplicates(store, database, thread_id, batch)
    if matched:
        _require_whole_batch_replayed(matched, batch, expected_sequence)
        thread = await store._snapshot(database, thread_id)
        assert thread is not None
        return thread, False
    thread = await store._snapshot(database, thread_id)
    sequence = thread.sequence if thread else 0
    if sequence != expected_sequence:
        raise KernelError("sequence_conflict", "Thread 已更新，请重新读取 sequence")
    prefix, history_bytes = await _read_history_tip(store, database, thread_id, thread)
    for draft in batch:
        sequence += 1
        event = AgentEvent(**draft.model_dump(), thread_id=thread_id, sequence=sequence)
        thread = apply_event(thread, event)
        prefix, history_bytes = await persist_event(
            database, store._publication, event, prefix, history_bytes
        )
    assert thread is not None
    # 同一批次中允许合法临时前缀，只有全部事件归约后才核验拒绝闭合。
    require_closed_rejections(thread)
    store._fault("session.after_events")
    await store._save(database, thread, prefix=prefix, history_bytes=history_bytes)
    store._fault("session.after_projection")
    return thread, True


async def _read_stored_duplicates(
    store: AppendStore,
    database: aiosqlite.Connection,
    thread_id: UUID,
    batch: tuple[EventDraft, ...],
) -> list[AgentEvent]:
    """按批内顺序读出事件ID已经存在的事件，并要求每一个都与批内的草稿完全相同。

    认证Store只取`event_json`的前 1048577 个字符，交给`verified_event`读取并核对Seal；无认证Store
    读取整行并用`parse_event_row`解析。

    Raises:
        KernelError: `event_conflict`——同一事件ID已经绑定了不同的载荷或其他Thread；以及读取与
            核对事件时的错误码。
    """
    matched: list[AgentEvent] = []
    for draft in batch:
        fields = (
            "thread_id,sequence,event_id,substr(event_json,1,1048577) AS event_json"
            if store._publication is not None
            else "*"
        )
        cursor = await database.execute(
            "SELECT " + fields + " FROM agent_events WHERE event_id=?", (str(draft.event_id),)
        )
        row = await cursor.fetchone()
        if row is None:
            continue
        if store._publication is not None:
            _, event, _ = await verified_event(database, store._publication, row)
        else:
            event = parse_event_row(row)
        stored = EventDraft.model_validate(event.model_dump(exclude={"thread_id", "sequence"}))
        if stored != draft or event.thread_id != thread_id:
            raise KernelError("event_conflict", "同一事件 ID 已绑定不同载荷")
        matched.append(event)
    return matched


def _require_whole_batch_replayed(
    matched: list[AgentEvent], batch: tuple[EventDraft, ...], expected_sequence: int
) -> None:
    """幂等重放必须是整批重放：批内事件全部已经存在，且序号恰好是`expected_sequence`之后的连续区间。

    Raises:
        KernelError: `event_conflict`——只有部分事件已经存在，或已存在事件的序号不连续。
    """
    if len(matched) != len(batch) or any(
        event.sequence != expected_sequence + index for index, event in enumerate(matched, 1)
    ):
        raise KernelError("event_conflict", "事件批次部分重复或顺序冲突")


async def _read_history_tip(
    store: AppendStore,
    database: aiosqlite.Connection,
    thread_id: UUID,
    thread: Thread | None,
) -> tuple[str, int]:
    """读出新事件要接续的认证链前缀与已累计的历史字节数。

    无认证Store或Thread还不存在时从空前缀`EMPTY_PREFIX`与 0 字节开始；否则取该Thread最近的
    签名检查点。
    """
    if store._publication is None or thread is None:
        return EMPTY_PREFIX, 0
    proof = await checkpoint(database, store._publication, thread_id)
    assert proof is not None
    return proof.prefix_sha256, proof.history_bytes
