"""公共Agent Protocol的命令幂等账本：记录每条命令的参数指纹、状态与公开结果。

记录的身份是（client_instance_id，request_id）。
App Server执行命令前先在这里认领：第一次认领写入`accepted`记录，命令结算后改为`completed`或
`failed`并存下公开结果；同一身份再次认领时取回已有记录，调用方据此重放结果。账本只保存参数的
SHA-256与有界的公开结果，不保存参数原文。

本模块不负责：建表与迁移（`protocol_requests`表由Session库的迁移创建）、记录的清理、执行命令
本身、公开数据保护。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol
from uuid import UUID

import aiosqlite
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, ValidationError

from harnessix.sqlite_database import SESSION_LOCK_WAIT_MILLISECONDS

# 一条结果按规范JSON编码后的字节上限（1 MiB）；计算参数指纹时参数也受同一上限约束。
MAX_REQUEST_OUTCOME_BYTES = 1_048_576


# 账本里的一条命令记录，身份是（client_instance_id，request_id），由Store写入、App Server读取。
# state：accepted表示已认领、尚未结算，此时outcome为None；completed与failed是终态，outcome分别是
# 命令的公开结果与公开失败（code、message、retryable）。
# params_sha256是方法名与规范化参数的指纹，用来发现同一request_id被用于另一条命令。
class ProtocolRequestRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    client_instance_id: UUID
    request_id: str = Field(min_length=1, max_length=256)
    method: str = Field(min_length=1, max_length=128)
    params_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    state: Literal["accepted", "completed", "failed"]
    outcome: JsonValue = None
    created_at: AwareDatetime
    updated_at: AwareDatetime


# 一次认领的结果。created为True表示这次调用新建了记录；False表示同一命令此前已经认领过，
# record是当时留下的记录。
class ProtocolRequestClaim(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    record: ProtocolRequestRecord
    created: bool


class ProtocolRequestError(RuntimeError):
    """命令账本的失败，以稳定的`code`区分。

    `code`取值：`invalid_request`（身份或方法名不合法）、`invalid_outcome`（数据不能表示为JSON）、
    `outcome_too_large`（超过`MAX_REQUEST_OUTCOME_BYTES`）、`idempotency_conflict`（request_id已
    绑定另一条命令）、`request_not_found`（结算一条没有认领过的命令）、`request_state_conflict`
    （终态与已记录的不同）、`request_corrupt`（库里的记录损坏）。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ProtocolRequestStore(Protocol):
    """命令幂等账本的端口；App Server只通过它认领与结算命令。

    实现必须保证：同一（client_instance_id，request_id）只有一条记录；记录一旦进入终态不再改变；
    失败以`ProtocolRequestError`报告。
    """

    async def claim(
        self,
        client_instance_id: UUID,
        request_id: str,
        method: str,
        params: JsonValue,
    ) -> ProtocolRequestClaim:
        """认领一条命令：没有记录时新建`accepted`记录，已有记录时原样取回。

        Args:
            client_instance_id: 客户端在握手时给出的身份。
            request_id: 调用方为这条命令生成的幂等身份。
            method: 协议方法名。
            params: 线上形状的参数；只用来计算指纹，不保存。

        Returns:
            记录以及它是否由这次调用新建。

        Raises:
            ProtocolRequestError: `idempotency_conflict`——request_id已绑定另一方法或另一组参数；
                `invalid_request`——身份或方法名不合法。
        """
        ...

    async def complete(
        self, client_instance_id: UUID, request_id: str, outcome: JsonValue
    ) -> ProtocolRequestRecord:
        """把已认领的命令结算为`completed`并存下公开结果；以相同结果重复结算返回已有记录。

        Raises:
            ProtocolRequestError: `request_not_found`——命令没有认领过；
                `request_state_conflict`——已经以另一终态或另一结果结算。
        """
        ...

    async def fail(
        self, client_instance_id: UUID, request_id: str, outcome: JsonValue
    ) -> ProtocolRequestRecord:
        """把已认领的命令结算为`failed`并存下公开失败；其余语义与`complete`相同。"""
        ...

    async def get(self, client_instance_id: UUID, request_id: str) -> ProtocolRequestRecord | None:
        """读取一条命令记录；没有认领过时返回`None`。"""
        ...


def _json(value: JsonValue) -> str:
    """规范化编码（键排序、紧凑分隔、拒绝非有限数值），使相同的值总得到相同的字节。

    指纹与结果摘要都建立在这份编码上；超过`MAX_REQUEST_OUTCOME_BYTES`时拒绝。
    """
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError):
        raise ProtocolRequestError("invalid_outcome", "协议请求数据不是有效JSON") from None
    if len(encoded.encode()) > MAX_REQUEST_OUTCOME_BYTES:
        raise ProtocolRequestError("outcome_too_large", "协议请求结果超过持久化限制")
    return encoded


def request_fingerprint(method: str, params: JsonValue) -> str:
    """计算一条命令的幂等指纹：方法名与规范化参数的SHA-256（十六进制）。

    参数只要语义相同（与键的顺序无关）指纹就相同；方法或任一参数不同则指纹不同。

    Raises:
        ProtocolRequestError: `invalid_request`——方法名为空或超过128字符；`invalid_outcome`——
            参数不能表示为JSON；`outcome_too_large`——参数编码后超过`MAX_REQUEST_OUTCOME_BYTES`。
    """
    if not method or len(method) > 128:
        raise ProtocolRequestError("invalid_request", "协议方法名长度无效")
    return hashlib.sha256(f"{method}\n{_json(params)}".encode()).hexdigest()


class SQLiteProtocolRequestStore:
    """`ProtocolRequestStore`的SQLite实现：账本与Session同在一个数据库文件里。

    对象本身不持有连接：每次操作各开一个连接、各自提交，因此可以被多个协程共用。写操作以
    `BEGIN IMMEDIATE`先取得写锁再读后写，同一命令的并发认领只有一个能新建记录。等锁上限与
    Session库的其他连接相同（`SESSION_LOCK_WAIT_MILLISECONDS`）。表由Session库的迁移创建，
    这里不建表。

    Args:
        path: Session数据库文件的路径。
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[aiosqlite.Connection]:
        """打开一个只用于本次操作的连接；操作抛出时先回滚再关闭，不留下半个事务。"""
        async with aiosqlite.connect(self.path) as database:
            database.row_factory = aiosqlite.Row
            await database.execute("PRAGMA foreign_keys = ON")
            await database.execute(f"PRAGMA busy_timeout = {SESSION_LOCK_WAIT_MILLISECONDS}")
            try:
                yield database
            except BaseException:
                await database.rollback()
                raise

    @staticmethod
    def _validate_identity(client_instance_id: UUID, request_id: str) -> None:
        if type(request_id) is not str or not 1 <= len(request_id) <= 256:
            raise ProtocolRequestError("invalid_request", "requestId长度无效")
        if not isinstance(client_instance_id, UUID):
            raise ProtocolRequestError("invalid_request", "clientInstanceId无效")

    @staticmethod
    def _record(row: aiosqlite.Row) -> ProtocolRequestRecord:
        """把一行还原成记录，并核对结果正文与它的SHA-256摘要一致。

        Raises:
            ProtocolRequestError: `request_corrupt`——摘要缺失或不符、结果不是合法JSON，
                或记录不符合合同。
        """
        outcome_json: str | None = row["outcome_json"]
        outcome_sha256: str | None = row["outcome_sha256"]
        if (outcome_json is None) != (outcome_sha256 is None):
            raise ProtocolRequestError("request_corrupt", "协议请求结果摘要不完整")
        if outcome_json is not None:
            if hashlib.sha256(outcome_json.encode()).hexdigest() != outcome_sha256:
                raise ProtocolRequestError("request_corrupt", "协议请求结果摘要校验失败")
            try:
                outcome = json.loads(outcome_json)
            except (json.JSONDecodeError, RecursionError):
                raise ProtocolRequestError("request_corrupt", "协议请求结果JSON损坏") from None
        else:
            outcome = None
        try:
            return ProtocolRequestRecord.model_validate_json(
                json.dumps(
                    {
                        "client_instance_id": row["client_instance_id"],
                        "request_id": row["request_id"],
                        "method": row["method"],
                        "params_sha256": row["params_sha256"],
                        "state": row["state"],
                        "outcome": outcome,
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    },
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                )
            )
        except (ValidationError, TypeError, ValueError):
            raise ProtocolRequestError("request_corrupt", "协议请求记录损坏") from None

    async def _get(
        self, database: aiosqlite.Connection, client_instance_id: UUID, request_id: str
    ) -> ProtocolRequestRecord | None:
        cursor = await database.execute(
            "SELECT * FROM protocol_requests WHERE client_instance_id=? AND request_id=?",
            (str(client_instance_id), request_id),
        )
        row = await cursor.fetchone()
        return None if row is None else self._record(row)

    async def get(self, client_instance_id: UUID, request_id: str) -> ProtocolRequestRecord | None:
        """读取一条命令记录；没有认领过时返回`None`。

        Raises:
            ProtocolRequestError: `invalid_request`——身份不合法；`request_corrupt`——记录损坏。
        """
        self._validate_identity(client_instance_id, request_id)
        async with self._connection() as database:
            return await self._get(database, client_instance_id, request_id)

    async def claim(
        self,
        client_instance_id: UUID,
        request_id: str,
        method: str,
        params: JsonValue,
    ) -> ProtocolRequestClaim:
        """认领一条命令（见`ProtocolRequestStore.claim`）：在一个写事务里查重并新建记录。

        Raises:
            ProtocolRequestError: `idempotency_conflict`、`invalid_request`、`request_corrupt`，
                以及`request_fingerprint`的错误。
            sqlite3.Error: 数据库不可用，或等写锁超过上限。
        """
        self._validate_identity(client_instance_id, request_id)
        fingerprint = request_fingerprint(method, params)
        async with self._connection() as database:
            await database.execute("BEGIN IMMEDIATE")
            existing = await self._get(database, client_instance_id, request_id)
            if existing is not None:
                if existing.method != method or existing.params_sha256 != fingerprint:
                    raise ProtocolRequestError(
                        "idempotency_conflict", "requestId已绑定其他协议命令"
                    )
                await database.commit()
                return ProtocolRequestClaim(record=existing, created=False)
            now = datetime.now(UTC).isoformat()
            await database.execute(
                "INSERT INTO protocol_requests "
                "(client_instance_id,request_id,method,params_sha256,state,outcome_json,"
                "outcome_sha256,created_at,updated_at) VALUES (?,?,?,?,?,NULL,NULL,?,?)",
                (
                    str(client_instance_id),
                    request_id,
                    method,
                    fingerprint,
                    "accepted",
                    now,
                    now,
                ),
            )
            await database.commit()
        record = await self.get(client_instance_id, request_id)
        assert record is not None
        return ProtocolRequestClaim(record=record, created=True)

    async def _finish(
        self,
        client_instance_id: UUID,
        request_id: str,
        state: Literal["completed", "failed"],
        outcome: JsonValue,
    ) -> ProtocolRequestRecord:
        """把`accepted`记录改为终态并存下结果及其摘要；已是同一终态同一结果时原样返回。

        更新语句带`state='accepted'`条件：终态记录即使被并发结算也不会被改写。
        """
        self._validate_identity(client_instance_id, request_id)
        encoded = _json(outcome)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        async with self._connection() as database:
            await database.execute("BEGIN IMMEDIATE")
            existing = await self._get(database, client_instance_id, request_id)
            if existing is None:
                raise ProtocolRequestError("request_not_found", "协议请求尚未受理")
            if existing.state != "accepted":
                if existing.state == state and existing.outcome == outcome:
                    await database.commit()
                    return existing
                raise ProtocolRequestError("request_state_conflict", "协议请求终态冲突")
            await database.execute(
                "UPDATE protocol_requests SET state=?,outcome_json=?,outcome_sha256=?,"
                "updated_at=? WHERE client_instance_id=? AND request_id=? AND state='accepted'",
                (
                    state,
                    encoded,
                    digest,
                    datetime.now(UTC).isoformat(),
                    str(client_instance_id),
                    request_id,
                ),
            )
            await database.commit()
        record = await self.get(client_instance_id, request_id)
        assert record is not None
        return record

    async def complete(
        self, client_instance_id: UUID, request_id: str, outcome: JsonValue
    ) -> ProtocolRequestRecord:
        """把已认领的命令结算为`completed`（见`ProtocolRequestStore.complete`）。

        Raises:
            ProtocolRequestError: `request_not_found`、`request_state_conflict`、`invalid_outcome`、
                `outcome_too_large`、`request_corrupt`。
            sqlite3.Error: 数据库不可用，或等写锁超过上限。
        """
        return await self._finish(client_instance_id, request_id, "completed", outcome)

    async def fail(
        self, client_instance_id: UUID, request_id: str, outcome: JsonValue
    ) -> ProtocolRequestRecord:
        """把已认领的命令结算为`failed`；错误与`complete`相同。"""
        return await self._finish(client_instance_id, request_id, "failed", outcome)
