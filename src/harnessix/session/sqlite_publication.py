"""认证Session的SQLite侧表与原字节读取；不拥有事务提交或密钥托管生命周期。

三张证明表与事实表同库、同事务写入：`agent_publication_store`（唯一一行Store身份Seal）、
`agent_event_publications`（每条事件的Seal及到该事件为止的链前缀）、
`agent_projection_publications`（每个Thread一份签名检查点，绑定投影原文摘要、序号、链前缀与
累计认证字节）。读取的信任链是：身份Seal → 检查点 → 事件链前缀 → 每条事件的Seal与原字节。

这里的函数都在调用方给出的连接和事务里执行。`publication`为`None`表示无认证Store，写入函数
只写事实表，读取函数跳过认证。
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Callable
from time import monotonic
from uuid import UUID

import aiosqlite

from harnessix.domain.cancellation import parent_cancel_checkpointer
from harnessix.domain.errors import KernelError
from harnessix.session.event_body_refs import EventBodyRef
from harnessix.session.parsed_projection_cache import (
    ParsedProjectionCache,
    WrittenProjection,
    parse_projection,
)
from harnessix.session.store_publication import (
    EMPTY_PREFIX,
    MAX_HISTORY_BYTES,
    MAX_HISTORY_EVENTS,
    MAX_PROJECTION_BYTES,
    ProjectionPublicationSeal,
    SessionPublicationBinding,
    extend_prefix,
    original_bytes,
    unproven,
)
from harnessix.session.verified_prefix_cache import VerifiedPrefix, VerifiedPrefixCache
from harnessix.thread.models import AgentEvent, Thread
from harnessix.thread.tool_rejections import require_closed_rejections


async def verify_store(
    database: aiosqlite.Connection,
    publication: SessionPublicationBinding | None,
    *,
    enroll: bool = False,
) -> None:
    """核对库的认证状态与调用方是否持有Binding相符，并验证Store身份Seal。

    - 库没有身份Seal、调用方也没有Binding：普通库，通过。
    - 库有身份Seal而调用方没有Binding：拒绝，认证库不能当作无认证库读写。
    - 调用方有Binding而库没有身份Seal：只有`enroll`为真且事实表与证明表全空时，才在调用方的
      事务里写入身份Seal，把空库登记为认证库；其余情况拒绝，已有的事实不会被事后追认。
    - 两者都有：验证Seal的MAC以及Store、Key身份。

    Raises:
        KernelError: `publication_history_unproven`、`publication_key_unavailable`。
    """
    cursor = await database.execute(
        "SELECT name FROM sqlite_master WHERE name='agent_publication_store'"
    )
    if await cursor.fetchone() is None:
        if publication is not None:
            raise unproven()
        return
    cursor = await database.execute(
        "SELECT substr(seal,1,4097) AS seal FROM agent_publication_store WHERE singleton=1"
    )
    row = await cursor.fetchone()
    if row is None:
        if publication is None:
            return
        if not enroll:
            raise unproven()
        for table in (
            "agent_events",
            "agent_threads",
            "agent_artifacts",
            "agent_event_publications",
            "agent_projection_publications",
        ):
            cursor = await database.execute("SELECT 1 FROM " + table + " LIMIT 1")
            if await cursor.fetchone() is not None:
                raise unproven()
        await database.execute(
            "INSERT INTO agent_publication_store VALUES (1,?)", (publication.header(),)
        )
    elif publication is None:
        raise KernelError("publication_key_unavailable", "认证Session必须提供独立持久密钥")
    else:
        publication.verify_header(row["seal"])


async def checkpoint(
    database: aiosqlite.Connection, publication: SessionPublicationBinding, thread_id: UUID
) -> ProjectionPublicationSeal | None:
    """读取并验证Thread的签名检查点。

    Returns:
        验证通过的检查点声明；Thread既没有检查点也没有事件时为`None`。

    Raises:
        KernelError: `publication_history_unproven`——Seal验证失败，或Thread有事件却没有检查点。
    """
    cursor = await database.execute(
        "SELECT substr(seal,1,4097) AS seal FROM agent_projection_publications WHERE thread_id=?",
        (str(thread_id),),
    )
    row = await cursor.fetchone()
    if row is None:
        cursor = await database.execute(
            "SELECT 1 FROM agent_events WHERE thread_id=? LIMIT 1", (str(thread_id),)
        )
        if await cursor.fetchone() is not None:
            raise unproven()
        return None
    return publication.verify_projection(row["seal"], thread_id)


async def verify_snapshot(
    database: aiosqlite.Connection,
    publication: SessionPublicationBinding | None,
    thread_id: UUID,
    row: aiosqlite.Row | None,
    *,
    parsed: ParsedProjectionCache | None = None,
) -> str | None:
    """按签名检查点认证投影原字节，返回已与检查点比对过的原字节SHA-256。

    同一次读取的行内摘要核对复用这个摘要，不再对同一份原字节重算（ADR 0168 D2）；parsed只省去对
    同一份原字节的重复解析（ADR 0133）。

    无认证Store直接返回None。认证Store依次核对，任一步不成立都抛出`unproven()`的错误：

    1. 库的认证状态与本Store的Binding相符（`verify_store`），读出并验证签名检查点。
    2. 没有投影行时也不得有检查点（返回None）；有投影行时检查点必须存在，投影版本与序号相同。
    3. 投影原字节的SHA-256等于检查点记录的摘要，且原字节能按检查点的投影版本解析。
    4. 已认证事件的条数等于检查点的序号，最后一个事件的链前缀等于检查点记录的前缀
       （见`_require_event_chain_tail`）。
    """
    if publication is None:
        return None
    await verify_store(database, publication)
    proof = await checkpoint(database, publication, thread_id)
    if row is None:
        if proof is not None:
            raise unproven()
        return None
    if (
        proof is None
        or row["projection_version"] != proof.projection_version
        or row["sequence"] != proof.sequence
    ):
        raise unproven()
    digest = _verify_projection_bytes(row, thread_id, proof, parsed)
    await _require_event_chain_tail(database, thread_id, proof)
    return digest


def _verify_projection_bytes(
    row: aiosqlite.Row,
    thread_id: UUID,
    proof: ProjectionPublicationSeal,
    parsed: ParsedProjectionCache | None,
) -> str:
    """核对投影原字节与检查点一致，并按检查点的投影版本解析；返回原字节的SHA-256。

    原字节不超过`MAX_PROJECTION_BYTES`，摘要用常数时间比较。

    Raises:
        KernelError: `unproven()`的错误——原字节超限、摘要不符或解析失败。
    """
    body = original_bytes(row["snapshot_json"], MAX_PROJECTION_BYTES)
    digest = hashlib.sha256(body).hexdigest()
    if not hmac.compare_digest(proof.snapshot_sha256, digest):
        raise unproven()
    try:
        parse_projection(parsed, thread_id, row["snapshot_json"], digest, proof.projection_version)
    except ValueError:
        raise unproven() from None
    return digest


async def _require_event_chain_tail(
    database: aiosqlite.Connection, thread_id: UUID, proof: ProjectionPublicationSeal
) -> None:
    """要求Thread已认证的事件恰好有`proof.sequence`条，且序号为`proof.sequence`的事件的链前缀
    等于检查点记录的前缀。

    这里只比对条数与链尾，不逐个重验事件的MAC。

    Raises:
        KernelError: `unproven()`的错误。
    """
    cursor = await database.execute(
        "SELECT COUNT(*) FROM agent_events e JOIN agent_event_publications p "
        "ON e.event_id=p.event_id WHERE e.thread_id=?",
        (str(thread_id),),
    )
    count = await cursor.fetchone()
    if count is None or count[0] != proof.sequence:
        raise unproven()
    cursor = await database.execute(
        "SELECT p.prefix_sha256 FROM agent_events e JOIN agent_event_publications p "
        "ON e.event_id=p.event_id WHERE e.thread_id=? AND e.sequence=?",
        (str(thread_id), proof.sequence),
    )
    tail = await cursor.fetchone()
    if tail is None or tail[0] != proof.prefix_sha256:
        raise unproven()


async def verified_event(
    database: aiosqlite.Connection, publication: SessionPublicationBinding, row: aiosqlite.Row
) -> tuple[bytes, AgentEvent, bytes]:
    """验证一条事件行的Seal与原字节，返回`(Seal字节, 解析出的事件, 事件原字节)`。

    `row`须含`thread_id`、`sequence`、`event_id`与按上限截断读取的`event_json`。事件只在MAC和
    正文摘要都通过之后才解析。没有Seal、原字节超限或身份不符时按`publication_history_unproven`
    失败。
    """
    cursor = await database.execute(
        "SELECT substr(seal,1,4097) AS seal FROM agent_event_publications WHERE event_id=?",
        (row["event_id"],),
    )
    sealed = await cursor.fetchone()
    if sealed is None:
        raise unproven()
    try:
        body = original_bytes(row["event_json"], 1024 * 1024)
        event = publication.verify_event(
            sealed["seal"],
            body,
            UUID(row["event_id"]),
            UUID(row["thread_id"]),
            row["sequence"],
        )
    except (ValueError, TypeError):
        raise unproven() from None
    seal = sealed["seal"]
    if not isinstance(seal, bytes):
        raise unproven()
    return seal, event, body


async def persist_event(
    database: aiosqlite.Connection,
    publication: SessionPublicationBinding | None,
    event: AgentEvent,
    prefix: str,
    history_bytes: int,
) -> tuple[str, int]:
    """在调用方的写事务内插入一条新事件，返回推进后的`(链前缀摘要, 累计认证字节)`。

    认证Store先由Binding保护并签发事件，再把Seal和新的链前缀写入`agent_event_publications`；
    无认证Store只写事件行，原样返回传入的`prefix`与`history_bytes`。不提交事务。

    Raises:
        KernelError: `publication_history_limit`（序号或累计字节超过可认证历史的上限），以及
            事件保护与签发失败的错误码。
    """
    if publication is None:
        body, seal = event.model_dump_json().encode(), None
    else:
        body, seal = await publication.issue_event(event)
    if seal is not None:
        history_bytes += len(body) + len(seal)
        if event.sequence > MAX_HISTORY_EVENTS or history_bytes > MAX_HISTORY_BYTES:
            raise KernelError("publication_history_limit", "Session历史认证超过资源上限")
    await database.execute(
        "INSERT INTO agent_events VALUES (?,?,?,?)",
        (str(event.thread_id), event.sequence, str(event.event_id), body.decode()),
    )
    if seal is not None:
        prefix = extend_prefix(prefix, seal)
        await database.execute(
            "INSERT INTO agent_event_publications VALUES (?,?,?)",
            (str(event.event_id), prefix, seal),
        )
    return prefix, history_bytes


async def persist_projection(
    database: aiosqlite.Connection,
    publication: SessionPublicationBinding | None,
    thread: Thread,
    encoded: str,
    prefix: str,
    history_bytes: int,
) -> None:
    """认证Store为Thread写入（覆盖）签名检查点；无认证Store不做任何事。不提交事务。"""
    if publication is not None:
        await database.execute(
            "INSERT INTO agent_projection_publications VALUES (?,?) "
            "ON CONFLICT(thread_id) DO UPDATE SET seal=excluded.seal",
            (str(thread.thread_id), publication.projection(thread, encoded, prefix, history_bytes)),
        )


async def authenticated_events(
    database: aiosqlite.Connection,
    publication: SessionPublicationBinding,
    thread_id: UUID,
    after: int,
    *,
    history_checkpoint: Callable[[], None] | None = None,
    _body_refs: list[EventBodyRef] | None = None,
    verified_prefixes: VerifiedPrefixCache | None = None,
) -> list[AgentEvent]:
    """返回after之后的认证事件；链与签名检查点一致才交付。

    游标读取命中进程内已验证前缀时只校验本次返回的事件（ADR 0126），否则从根重算完整前缀；
    损坏投影不改变原事件认证依据。
    """
    # 仅原历史协调器传入内建空列表；不让累积器变成可执行的自定义回调。
    if _body_refs is not None and (type(_body_refs) is not list or _body_refs):
        raise unproven()
    await verify_store(database, publication)
    proof = await checkpoint(database, publication, thread_id)
    if proof is None:
        return []
    # 一次认证读取最多占用10秒；它与调用方的history_checkpoint各自独立生效。
    deadline = monotonic() + 10.0

    def check() -> None:
        if history_checkpoint is not None:
            history_checkpoint()
        if monotonic() >= deadline:
            raise KernelError("publication_history_timeout", "Session历史认证超时")

    check_cancel = parent_cancel_checkpointer(check)
    cached = (
        verified_prefixes.prefix(publication, thread_id, after)
        if verified_prefixes is not None and after > 0 and _body_refs is None
        else None
    )
    if cached is not None:
        assert verified_prefixes is not None
        try:
            return await _verified_events(
                database,
                publication,
                thread_id,
                proof,
                after,
                cached,
                check_cancel,
                after,
                verified_prefixes=verified_prefixes,
            )
        except KernelError as error:
            if error.code != "publication_history_unproven":
                raise
            # 增量不成立时不信任缓存，回到从根全量校验。
            verified_prefixes.forget(thread_id)
    root = VerifiedPrefix(EMPTY_PREFIX, 0)
    return await _verified_events(
        database,
        publication,
        thread_id,
        proof,
        0,
        root,
        check_cancel,
        after,
        _body_refs,
        verified_prefixes=verified_prefixes,
    )


async def _verified_events(
    database: aiosqlite.Connection,
    publication: SessionPublicationBinding,
    thread_id: UUID,
    proof: ProjectionPublicationSeal,
    start: int,
    base: VerifiedPrefix,
    check_cancel: Callable[[], None],
    after: int,
    body_refs: list[EventBodyRef] | None = None,
    *,
    verified_prefixes: VerifiedPrefixCache | None = None,
) -> list[AgentEvent]:
    """从第start个事件之后的已验证前缀起逐个验MAC并串链，与签名检查点一致才返回after之后的事件。

    每读一行：先检查取消与事件条数上限，要求序号连续；验证这一行的Seal与正文（`verified_event`），
    累计历史字节数并检查上限，把Seal接到链前缀上，记下这一步的已验证前缀；再要求事件身份与索引
    一致。序号大于`after`的事件放进返回值，给出`body_refs`时同时记下原字节的摘要。全部读完后，
    条数、链前缀与历史字节数必须都等于签名检查点，之后才把这些已验证前缀记入`verified_prefixes`。

    Raises:
        KernelError: `publication_history_limit`——事件条数或历史字节数超过上限；`unproven()`的
            错误——序号不连续、事件与索引不符或与检查点不符；以及`check_cancel`抛出的错误。
    """
    cursor = await database.execute(
        "SELECT thread_id,sequence,event_id,substr(event_json,1,1048577) AS event_json "
        "FROM agent_events WHERE thread_id=? AND sequence>? ORDER BY sequence",
        (str(thread_id), start),
    )
    prefix, size, count = base.prefix_sha256, base.history_bytes, start
    entries, selected = [base], []
    async for row in cursor:
        check_cancel()
        count += 1
        if count > MAX_HISTORY_EVENTS:
            raise KernelError("publication_history_limit", "Session历史认证超过资源上限")
        if row["sequence"] != count:
            raise unproven()
        seal, event, body = await verified_event(database, publication, row)
        size += len(body) + len(seal)
        if size > MAX_HISTORY_BYTES:
            raise KernelError("publication_history_limit", "Session历史认证超过资源上限")
        prefix = extend_prefix(prefix, seal)
        entries.append(VerifiedPrefix(prefix, size))
        _require_event_matches_row(event, row, count)
        if count > after:
            selected.append(event)
            if body_refs is not None:
                body_refs.append(_build_body_ref(event, body))
        check_cancel()
    if count != proof.sequence or prefix != proof.prefix_sha256 or size != proof.history_bytes:
        raise unproven()
    if verified_prefixes is not None:
        verified_prefixes.record(publication, thread_id, start, entries)
    return selected


def _require_event_matches_row(event: AgentEvent, row: aiosqlite.Row, sequence: int) -> None:
    """要求MAC验证后解析出的事件与它所在的索引行一致：Thread、事件ID与序号都相同。

    复用的是MAC成功后唯一一次解析的事件，所以索引与原Body身份也必须一致。

    Raises:
        KernelError: `unproven()`的错误。
    """
    if (
        str(event.thread_id) != row["thread_id"]
        or str(event.event_id) != row["event_id"]
        or event.sequence != sequence
    ):
        raise unproven()


def _build_body_ref(event: AgentEvent, body: bytes) -> EventBodyRef:
    """记下事件原字节的摘要。

    摘要来自刚完成 MAC 核验的原字节，禁止以模型重编码代替。
    """
    return EventBodyRef(
        event.thread_id,
        event.event_id,
        event.sequence,
        hashlib.sha256(body).hexdigest(),
    )


async def save_projection(
    database: aiosqlite.Connection,
    publication: SessionPublicationBinding | None,
    thread: Thread,
    prefix: str | None,
    history_bytes: int | None,
) -> WrittenProjection:
    """原投影与认证Checkpoint共用调用方事务；Rebuild复用已认证原前缀。返回写下的原文与行内摘要，
    供提交成功后预填解析缓存（ADR 0168 D1）。"""
    require_closed_rejections(thread)
    encoded = thread.model_dump_json()
    written = WrittenProjection(encoded, hashlib.sha256(encoded.encode()).hexdigest(), 22)
    await database.execute(
        "INSERT INTO agent_threads "
        "(thread_id, sequence, snapshot_json, snapshot_sha256, projection_version) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(thread_id) DO UPDATE SET sequence = excluded.sequence, "
        "snapshot_json = excluded.snapshot_json, snapshot_sha256 = excluded.snapshot_sha256, "
        "projection_version = excluded.projection_version",
        (
            str(thread.thread_id),
            thread.sequence,
            encoded,
            written.snapshot_sha256,
            written.projection_version,
        ),
    )
    if publication is not None:
        if prefix is None or history_bytes is None:
            proof = await checkpoint(database, publication, thread.thread_id)
            if proof is None:
                raise unproven()
            prefix, history_bytes = proof.prefix_sha256, proof.history_bytes
        await persist_projection(database, publication, thread, encoded, prefix, history_bytes)
    return written
