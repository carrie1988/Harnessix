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
    """同事务追加需要的内部端口：只暴露`append_in_transaction`要用的私有成员，
    不扩大公共`SessionStore`合同。

    由`SQLiteSessionStore`实现；只在本包内部使用。

    Attributes:
        _publication: 来源认证Binding；`None`表示无认证Store。
        _fault: 故障注入钩子，以阶段名调用；只供崩溃恢复测试使用。
    """

    _publication: SessionPublicationBinding | None
    _fault: Callable[[str], None]

    async def _snapshot(self, database: aiosqlite.Connection, thread_id: UUID) -> Thread | None:
        """在调用方的事务内读取并核对Thread的投影（见`SQLiteSessionStore._snapshot`）。

        Args:
            database: 调用方处于事务中的连接。
            thread_id: 要读取的Thread。

        Returns:
            核对通过的投影；Thread没有任何事件与投影时返回`None`。
        """
        ...

    async def _save(
        self,
        database: aiosqlite.Connection,
        thread: Thread,
        *,
        prefix: str | None = None,
        history_bytes: int | None = None,
    ) -> None:
        """在调用方的写事务内写入投影及其签名检查点（见`SQLiteSessionStore._save`）。

        Args:
            database: 调用方处于写事务中的连接。
            thread: 要保存的Thread。
            prefix: 到`thread.sequence`为止的链前缀；`None`表示沿用现有检查点。
            history_bytes: 到`thread.sequence`为止的累计认证字节数；`None`表示沿用现有检查点。
        """
        ...


def parse_event_row(row: aiosqlite.Row) -> AgentEvent:
    """解析无认证Store的一条事件行，并核对载荷里的身份与行索引一致。

    Args:
        row: `agent_events`的整行（含`thread_id`、`sequence`、`event_id`、`event_json`）。

    Returns:
        解析出的事件。

    Raises:
        KernelError: `event_corrupt`——`event_json`结构不合法或版本不支持，或载荷里的Thread、序号、
            事件ID与行索引不一致。
    """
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
    """把调用方给出的事件草稿深拷贝成一个不可变批次，并核对批次合法。

    先经JSON做值拷贝，冻结调用方可能持有的嵌套`arguments`，使调用方之后修改原对象不影响已提交的内
    容。

    Args:
        drafts: 调用方给出的事件草稿，按写入顺序排列。

    Returns:
        逐个深拷贝后的草稿元组，顺序不变。

    Raises:
        KernelError: `invalid_batch`——草稿不能按`EventDraft`合同往返序列化、批次为空，
            或批内有重复的事件ID。
    """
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
    """在调用方已开启的写事务内追加一批事件，不提交。先验证重复事实与原投影，
    再对真正的新事件逐个保护并写入证明。

    判定顺序：
    1. 批内任一事件ID已经存在时，必须整批都已存在、内容与所属Thread相同、
       序号恰好是`expected_sequence`之后的连续区间；这是一次幂等重放，不写入。否则`event_conflict`。
    2. 全是新事件时，Thread当前序号必须等于`expected_sequence`，否则`sequence_conflict`。
    3. 逐个归约并写入事件（认证Store同时写入Seal与链前缀），整批归约完再核对拒绝闭合，
       最后写投影与签名检查点。
    任一步失败时抛出的异常让调用方的连接回滚整批，库保持原样。第3步在写事件后、
    写投影后各经过一个故障注入点（`session.after_events`、`session.after_projection`）。

    Args:
        store: 提供读写投影与故障注入的Store。
        database: 调用方以`BEGIN IMMEDIATE`开启写事务的连接。
        thread_id: 要追加的Thread。
        batch: 经`freeze_batch`冻结的非空批次。
        expected_sequence: 调用方读到的Thread序号（CAS的期望值）；新Thread为0。

    Returns:
        追加后的Thread（幂等重放时是当前投影，可能已包含这批之后的事件），以及本次是否写入了新事件。

    Raises:
        KernelError: `event_conflict`、`sequence_conflict`、`publication_history_limit`，以及归约、
            事件保护、拒绝闭合检查与读取投影时的错误码。
    """
    # 第1步：批内有已存在的事件时只能是整批幂等重放。
    matched = await _read_stored_duplicates(store, database, thread_id, batch)
    if matched:
        _require_whole_batch_replayed(matched, batch, expected_sequence)
        thread = await store._snapshot(database, thread_id)
        assert thread is not None
        return thread, False
    # 第2步：全是新事件时按期望序号做CAS。
    thread = await store._snapshot(database, thread_id)
    sequence = thread.sequence if thread else 0
    if sequence != expected_sequence:
        raise KernelError("sequence_conflict", "Thread 已更新，请重新读取 sequence")
    # 第3步：从当前链尾开始逐个归约、写事件；`sequence`是下一条事件的序号。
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

    认证Store只取`event_json`的前1048577个字符（1 MiB加一个字符），
    交给`verified_event`读取并核对Seal；无认证Store读取整行并用`parse_event_row`解析。

    Args:
        store: 提供认证Binding的Store。
        database: 调用方处于写事务中的连接。
        thread_id: 这批事件要追加到的Thread。
        batch: 冻结后的草稿批次。

    Returns:
        已经存在的事件，顺序与它们在批内的顺序相同；全是新事件时为空列表。

    Raises:
        KernelError: `event_conflict`——同一事件ID已经绑定了不同的载荷或其他Thread；
            以及读取与核对事件时的错误码。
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
    """要求幂等重放是整批重放：批内事件全部已经存在，且序号恰好是`expected_sequence`之后的连续区间。

    Args:
        matched: `_read_stored_duplicates`读出的已存在事件。
        batch: 冻结后的草稿批次。
        expected_sequence: 调用方给出的期望序号。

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

    无认证Store或Thread还不存在时从空前缀`EMPTY_PREFIX`与0字节开始；
    否则取该Thread签名检查点里记录的值。

    Args:
        store: 提供认证Binding的Store。
        database: 调用方处于写事务中的连接。
        thread_id: 要追加的Thread。
        thread: 刚读到的当前投影；`None`表示Thread还不存在。

    Returns:
        （链前缀，累计认证字节数）。

    Raises:
        KernelError: `publication_history_unproven`——检查点Seal验证失败。
    """
    if store._publication is None or thread is None:
        return EMPTY_PREFIX, 0
    proof = await checkpoint(database, store._publication, thread_id)
    assert proof is not None
    return proof.prefix_sha256, proof.history_bytes
