"""Artifact表写入细节：集中维护列顺序和新增元数据。"""

from __future__ import annotations

import hashlib
from datetime import datetime
from uuid import UUID

import aiosqlite

from harnessix.artifacts.contracts import MAX_ARTIFACT_BYTES, ArtifactRef
from harnessix.artifacts.publication import ArtifactPublicationGuard

# SQLite substr在返回Python前截断受攻击者控制的正文、Manifest和Seal；上限+1使超限仍可检测。
ARTIFACT_READ_SELECT = (
    "SELECT artifact_id,thread_id,turn_id,call_id,workspace_scope,"
    "substr(manifest_json,1,8193) AS manifest_json,size_bytes,expires_at,state,"
    f"CASE WHEN body=x'' THEN x'' ELSE substr(body,1,{MAX_ARTIFACT_BYTES + 1}) "
    "END AS body,purpose,created_at,"
    "publication_epoch,publication_policy,"
    "substr(publication_seal,1,4097) AS publication_seal FROM agent_artifacts"
)


async def insert_artifact(
    database: aiosqlite.Connection,
    ref: ArtifactRef,
    *,
    thread_id: UUID,
    turn_id: UUID,
    call_id: UUID,
    workspace_scope: str,
    body: bytes,
    purpose: str,
    created_at: datetime,
    publication: ArtifactPublicationGuard | None = None,
) -> None:
    """使用显式列名写入正文与Manifest，避免Migration扩列破坏调用方。

    在调用方的写事务内执行，不提交。给出`publication`时先检查正文可以公开（未通过则什么都不写），
    行内记下发布Epoch与保护策略；认证Session再对刚写入的原行签发Seal并写回同一行。

    Args:
        database: 调用方写事务的连接。
        ref: 本次的Manifest，序列化后写入`manifest_json`。
        thread_id: 所属Thread。
        turn_id: 所属Turn。
        call_id: 发布这份正文的调用；`UNIQUE(call_id, purpose)`拒绝同一用途重复发布。
        workspace_scope: Workspace Scope。
        body: 正文字节。
        purpose: 用途：`tool_result`、`batch_plan`、`batch_effect`、`action_review`或
            `action_output`。
        created_at: 发布时刻（带时区），以ISO 8601文本写入。
        publication: 发布保护；None表示不检查正文、发布Epoch与策略列写NULL、不签发Seal。

    Raises:
        KernelError: 保护检查拒绝正文时的错误码（例如`public_output_limit`）。
        sqlite3.IntegrityError: 主键或唯一约束冲突。
        RuntimeError: 插入后读不回原行，无法签发Seal。
    """

    if publication is not None:
        await publication.check_body(body, purpose=purpose)
    await database.execute(
        "INSERT INTO agent_artifacts "
        "(artifact_id,thread_id,turn_id,call_id,workspace_scope,manifest_json,size_bytes,"
        "expires_at,state,body,purpose,created_at,publication_epoch,publication_policy) "
        "VALUES (?,?,?,?,?,?,?,?,'published',?,?,?,?,?)",
        (
            str(ref.artifact_id),
            str(thread_id),
            str(turn_id),
            str(call_id),
            workspace_scope,
            ref.model_dump_json(),
            ref.size_bytes,
            ref.expires_at.isoformat(),
            body,
            purpose,
            created_at.isoformat(),
            publication.epoch if publication is not None else None,
            publication.policy if publication is not None else None,
        ),
    )
    if publication is not None and publication.binding is not None:
        cursor = await database.execute(
            "SELECT * FROM agent_artifacts WHERE artifact_id = ?", (str(ref.artifact_id),)
        )
        row = await cursor.fetchone()
        if row is None:
            raise RuntimeError("Artifact插入后无法读取原行")
        seal = publication.issue_proof(row)
        await database.execute(
            "UPDATE agent_artifacts SET publication_seal = ? WHERE artifact_id = ?",
            (seal, str(ref.artifact_id)),
        )


def is_stored_action_row(
    row: aiosqlite.Row,
    *,
    purpose: str,
    thread_id: UUID,
    turn_id: UUID,
    call_id: UUID,
    workspace_scope: str,
    artifact_id: UUID,
) -> bool:
    """判断存档行是否正是这次Action发布要的那一行。

    只有行已发布（`published`），用途是`purpose`，且Thread、Turn、调用、Workspace作用域与
    Artifact身份都与给出的值相同时才返回True。

    Args:
        row: 存档行。
        purpose: 期望的用途。
        thread_id: 期望的Thread。
        turn_id: 期望的Turn。
        call_id: 期望的调用。
        workspace_scope: 期望的Workspace Scope。
        artifact_id: 期望的Artifact ID。

    Returns:
        全部相同时为True。
    """
    return bool(
        row["state"] == "published"
        and row["purpose"] == purpose
        and row["thread_id"] == str(thread_id)
        and row["turn_id"] == str(turn_id)
        and row["call_id"] == str(call_id)
        and row["workspace_scope"] == workspace_scope
        and row["artifact_id"] == str(artifact_id)
    )


def is_manifest_of_body(
    ref: ArtifactRef, *, artifact_id: UUID, body: bytes, record_count: int
) -> bool:
    """判断Manifest是否描述这份正文：Artifact身份、SHA-256、字节数与记录数都相同。

    Args:
        ref: 存档行里的Manifest。
        artifact_id: 期望的Artifact ID。
        body: 期望的正文。
        record_count: 期望的记录数。

    Returns:
        四项都相同时为True。
    """
    return (
        ref.artifact_id == artifact_id
        and ref.sha256 == hashlib.sha256(body).hexdigest()
        and ref.size_bytes == len(body)
        and ref.records == record_count
    )
