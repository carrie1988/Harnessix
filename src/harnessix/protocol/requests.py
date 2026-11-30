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

# 一条结果按`_json`规范编码后的UTF-8字节上限：1048576字节（1 MiB），
# 与协议默认单帧上限`ProtocolLimits.max_message_bytes`的默认值相同；计算参数指纹时参数的规范编码也受
# 同一上限约束。
MAX_REQUEST_OUTCOME_BYTES = 1_048_576


# 账本里的一条命令记录，身份是（`client_instance_id`，`request_id`），
# 由Store写入`protocol_requests`表（Session库迁移`0020_protocol_requests.sql`创建），
# 由App Server的命令执行读取。
# 状态迁移只有两条：`accepted`→`completed`、`accepted`→`failed`；终态不再改变。
# `accepted`时`outcome`为`None`；`completed`时`outcome`是命令结果合同按camelCase序列化的JSON，
# `failed`时是公开失败（code、message、retryable）。
# `params_sha256`是方法名与规范化参数的指纹，用来发现同一`request_id`被用于另一条命令。
class ProtocolRequestRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # 客户端在握手时给出的实例身份。
    client_instance_id: UUID
    # 调用方为这条命令生成的幂等身份，1到256字符。
    request_id: str = Field(min_length=1, max_length=256)
    # 协议方法名，例如`turn/start`，1到128字符。
    method: str = Field(min_length=1, max_length=128)
    # `request_fingerprint(method, params)`的结果，64位小写十六进制。
    params_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 记录状态：accepted已认领未结算，completed成功结算，failed失败结算。
    state: Literal["accepted", "completed", "failed"]
    # 结算时存下的公开结果或公开失败；`accepted`时为`None`。
    outcome: JsonValue = None
    # 认领时间（UTC，带时区）。
    created_at: AwareDatetime
    # 最后一次写入时间（UTC，带时区）；未结算时等于`created_at`。
    updated_at: AwareDatetime


# 一次认领的结果。created为True表示这次调用新建了记录；False表示同一命令此前已经认领过，
# record是当时留下的记录。
class ProtocolRequestClaim(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # 认领后账本里的记录。
    record: ProtocolRequestRecord
    # 为真表示这次调用新建了记录，调用方应执行命令；为假表示命令此前已认领，
    # 调用方按`record`重放或等待。
    created: bool


class ProtocolRequestError(RuntimeError):
    """命令账本的失败，以稳定的`code`区分。

    `code`取值：`invalid_request`（身份或方法名不合法）、`invalid_outcome`（数据不能表示为JSON）、
    `outcome_too_large`（超过`MAX_REQUEST_OUTCOME_BYTES`）、`idempotency_conflict`（request_id已
    绑定另一条命令）、`request_not_found`（结算一条没有认领过的命令）、`request_state_conflict`
    （终态与已记录的不同）、`request_corrupt`（库里的记录损坏）。
    """

    def __init__(self, code: str, message: str) -> None:
        """创建一个带稳定错误码的账本失败。

        Args:
            code: 稳定错误码，取值见类文档。
            message: 可以展示的中文说明；只用于日志与展示，调用方按`code`分支。
        """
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

        Args:
            client_instance_id: 客户端在握手时给出的身份。
            request_id: 认领时使用的幂等身份。
            outcome: 命令结果合同的线上JSON形状。

        Returns:
            结算后的记录（状态为`completed`）。

        Raises:
            ProtocolRequestError: `request_not_found`——命令没有认领过；
                `request_state_conflict`——已经以另一终态或另一结果结算。
        """
        ...

    async def fail(
        self, client_instance_id: UUID, request_id: str, outcome: JsonValue
    ) -> ProtocolRequestRecord:
        """把已认领的命令结算为`failed`并存下公开失败；其余语义与`complete`相同。

        Args:
            client_instance_id: 客户端在握手时给出的身份。
            request_id: 认领时使用的幂等身份。
            outcome: 公开失败的JSON形状（code、message、retryable）。

        Returns:
            结算后的记录（状态为`failed`）。

        Raises:
            ProtocolRequestError: 条件与`complete`相同。
        """
        ...

    async def get(self, client_instance_id: UUID, request_id: str) -> ProtocolRequestRecord | None:
        """读取一条命令记录。

        Args:
            client_instance_id: 客户端在握手时给出的身份。
            request_id: 命令的幂等身份。

        Returns:
            账本里的记录；这条命令没有认领过时返回`None`。
        """
        ...


def _json(value: JsonValue) -> str:
    """把值编码成规范JSON文本（键排序、紧凑分隔、不转义非ASCII字符、拒绝NaN与无穷大），
    使相同的值总得到相同的文本。

    指纹与结果摘要都建立在这份编码上。

    Args:
        value: 要编码的JSON值：命令参数或结算结果。

    Returns:
        规范JSON文本，其UTF-8编码不超过`MAX_REQUEST_OUTCOME_BYTES`字节。

    Raises:
        ProtocolRequestError: `invalid_outcome`——值不能表示为JSON（含非有限数值）；
            `outcome_too_large`——UTF-8编码超过`MAX_REQUEST_OUTCOME_BYTES`字节。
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
    """计算一条命令的幂等指纹：对“方法名 + 换行 + 规范化参数”求SHA-256。

    参数只要语义相同（与键的顺序无关）指纹就相同；方法或任一参数不同则指纹不同。

    Args:
        method: 协议方法名，1到128字符。
        params: 线上形状（camelCase）的命令参数。

    Returns:
        64位小写十六进制的SHA-256摘要。

    Raises:
        ProtocolRequestError: `invalid_request`——方法名为空或超过128字符；
            `invalid_outcome`——参数不能表示为JSON；
            `outcome_too_large`——参数编码后超过`MAX_REQUEST_OUTCOME_BYTES`字节。
    """
    if not method or len(method) > 128:
        raise ProtocolRequestError("invalid_request", "协议方法名长度无效")
    return hashlib.sha256(f"{method}\n{_json(params)}".encode()).hexdigest()


class SQLiteProtocolRequestStore:
    """`ProtocolRequestStore`的SQLite实现：账本与Session同在一个数据库文件（sessions.db）里。

    对象本身不持有连接：每次操作各开一个连接、各自提交，因此可以被多个协程共用。
    写操作以`BEGIN IMMEDIATE`先取得数据库写锁再“读后写”，同一命令的并发认领只有一个能新建记录，
    其余的读到已有记录。等锁上限与Session库的其他连接相同（`SESSION_LOCK_WAIT_MILLISECONDS`，
    60000 毫秒，见ADR 0183）。表由Session库的迁移创建，这里不建表，也不清理旧记录。

    Attributes:
        path: Session数据库文件解析后的绝对路径。
    """

    def __init__(self, path: str | Path) -> None:
        """记录Session数据库文件的位置；不打开连接，也不检查文件是否存在。

        Args:
            path: Session数据库文件（sessions.db）的路径；相对路径按当前工作目录解析成绝对路径。
        """
        self.path = Path(path).resolve()

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[aiosqlite.Connection]:
        """打开一个只用于本次操作的连接，并在退出时关闭它。

        流程：
        1. 连接数据库，行以`aiosqlite.Row`返回（可按列名取值）；
        2. 打开外键约束，把等锁上限设为`SESSION_LOCK_WAIT_MILLISECONDS`毫秒；
        3. 交出连接；调用方代码抛出任何异常（包括取消）时先回滚未提交的事务再向上抛出，
           不留下半个事务。

        Yields:
            已配置好的连接；事务的开始与提交由调用方负责。

        Raises:
            sqlite3.Error: 数据库文件无法打开，或执行PRAGMA失败。
        """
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
        """核对命令身份的类型与长度，在访问数据库之前拒绝非法身份。

        Args:
            client_instance_id: 必须是`UUID`实例。
            request_id: 必须恰好是`str`类型（不接受子类），长度1到256字符。

        Raises:
            ProtocolRequestError: `invalid_request`——`request_id`类型或长度不对，
                或`client_instance_id`不是`UUID`。
        """
        if type(request_id) is not str or not 1 <= len(request_id) <= 256:
            raise ProtocolRequestError("invalid_request", "requestId长度无效")
        if not isinstance(client_instance_id, UUID):
            raise ProtocolRequestError("invalid_request", "clientInstanceId无效")

    @staticmethod
    def _record(row: aiosqlite.Row) -> ProtocolRequestRecord:
        """把`protocol_requests`表的一行还原成记录，并核对结果正文与它的SHA-256摘要一致。

        流程：
        1. `outcome_json`与`outcome_sha256`必须同时为空或同时非空；
        2. 非空时重算`outcome_json`的SHA-256并与`outcome_sha256`比较，再解析JSON；
        3. 把各列组装成JSON后按`ProtocolRequestRecord`严格校验（经JSON一次，
           UUID与时间按线上语义解析）。

        Args:
            row: `SELECT *`读出的一行。

        Returns:
            校验通过的记录。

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
        """在调用方给出的连接（可能处于事务中）上按身份读取一条记录。

        Args:
            database: 调用方打开的连接；在`BEGIN IMMEDIATE`之后调用时，
                读到的是持有写锁时的最新状态。
            client_instance_id: 客户端实例身份，按字符串形式匹配`client_instance_id`列。
            request_id: 命令的幂等身份。

        Returns:
            还原后的记录；没有这一行时返回`None`。

        Raises:
            ProtocolRequestError: `request_corrupt`——行内容损坏（见`_record`）。
        """
        cursor = await database.execute(
            "SELECT * FROM protocol_requests WHERE client_instance_id=? AND request_id=?",
            (str(client_instance_id), request_id),
        )
        row = await cursor.fetchone()
        return None if row is None else self._record(row)

    async def get(self, client_instance_id: UUID, request_id: str) -> ProtocolRequestRecord | None:
        """读取一条命令记录（见`ProtocolRequestStore.get`），不开启显式事务。

        Args:
            client_instance_id: 客户端在握手时给出的身份。
            request_id: 命令的幂等身份。

        Returns:
            账本里的记录；没有认领过时返回`None`。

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

        流程：
        1. 核对身份并计算参数指纹；失败时抛错，不访问数据库；
        2. `BEGIN IMMEDIATE`取得写锁，读已有记录；
        3. 已有记录：方法名与指纹都相同时提交（只读事务）并返回`created=False`；
           任一不同时抛`idempotency_conflict`，连接退出时回滚；
        4. 没有记录：插入`accepted`记录（结果与摘要为NULL，创建与更新时间相同）并提交；
        5. 用新连接读回刚插入的记录，返回`created=True`。

        Args:
            client_instance_id: 客户端在握手时给出的身份。
            request_id: 调用方为这条命令生成的幂等身份。
            method: 协议方法名。
            params: 线上形状的参数；只用来计算指纹，不保存原文。

        Returns:
            记录以及它是否由这次调用新建。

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
            # 第一次认领：创建与更新时间相同，结果与摘要留空，直到`_finish`结算。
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

        流程：
        1. 核对身份，规范编码结果并计算SHA-256；编码失败时抛错，不访问数据库；
        2. `BEGIN IMMEDIATE`取得写锁，读已有记录；没有记录时抛`request_not_found`；
        3. 已是终态：状态与结果都相同时提交并原样返回（幂等重放），否则抛`request_state_conflict`；
        4. 仍是`accepted`：更新状态、结果、摘要与更新时间并提交。更新语句带`state='accepted'`条件，
           终态记录即使被并发结算也不会被改写；
        5. 用新连接读回记录并返回。

        Args:
            client_instance_id: 客户端在握手时给出的身份。
            request_id: 认领时使用的幂等身份。
            state: 目标终态，`completed`或`failed`。
            outcome: 要存下的公开结果或公开失败。

        Returns:
            结算后的记录。

        Raises:
            ProtocolRequestError: `invalid_request`、`invalid_outcome`、`outcome_too_large`、
                `request_not_found`、`request_state_conflict`、`request_corrupt`。
            sqlite3.Error: 数据库不可用，或等写锁超过上限。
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

        Args:
            client_instance_id: 客户端在握手时给出的身份。
            request_id: 认领时使用的幂等身份。
            outcome: 命令结果合同的线上JSON形状。

        Returns:
            结算后的记录（状态为`completed`）。

        Raises:
            ProtocolRequestError: `request_not_found`、`request_state_conflict`、`invalid_outcome`、
                `outcome_too_large`、`request_corrupt`。
            sqlite3.Error: 数据库不可用，或等写锁超过上限。
        """
        return await self._finish(client_instance_id, request_id, "completed", outcome)

    async def fail(
        self, client_instance_id: UUID, request_id: str, outcome: JsonValue
    ) -> ProtocolRequestRecord:
        """把已认领的命令结算为`failed`（见`ProtocolRequestStore.fail`）。

        Args:
            client_instance_id: 客户端在握手时给出的身份。
            request_id: 认领时使用的幂等身份。
            outcome: 公开失败的JSON形状（code、message、retryable）。

        Returns:
            结算后的记录（状态为`failed`）。

        Raises:
            ProtocolRequestError: 与`complete`相同。
            sqlite3.Error: 数据库不可用，或等写锁超过上限。
        """
        return await self._finish(client_instance_id, request_id, "failed", outcome)
