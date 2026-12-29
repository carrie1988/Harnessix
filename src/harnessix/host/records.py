"""保存与读取一轮对话的附属内容：追加的说明、已经开始的调用、修改与差异、审批决定。"""

import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

from agentweft.storage.database import Database
from psycopg.types.json import Jsonb

from harnessix.coding.edits import Edit
from harnessix.coding.records import Note, SavedEdit
from harnessix.protocol.contracts import PublicArtifactRef

# 差异附件的上限与保留时间。超过上限时只保存开头，这样的差异不能用来批准。
_MAX_DIFF_BYTES, _KEEP_DIFF = 1024 * 1024, timedelta(days=7)
# 一条差异记录的字符数，保证一页能放下多条。
_RECORD_CHARS = 2000


class SavedRecords:
    """实现 `harnessix.coding.records.Records`，并供协议服务读写。"""

    def __init__(self, database: Database) -> None:
        """指定数据库。

        Args:
            database: 已经打开的连接池，表已由 `Store.prepare` 创建。
        """
        self.database = database

    async def add_note(self, turn_id: UUID, note: Note) -> bool:
        """保存用户追加的说明。

        Args:
            turn_id: 一轮对话。
            note: 说明。

        Returns:
            本轮已经给出最后的回复、不能再追加时为 False。
        """
        rows = await self.database.call(
            "WITH open AS (SELECT 1 FROM harnessix.turns WHERE turn_id = %s AND NOT sealed"
            " LIMIT 1 FOR UPDATE) INSERT INTO harnessix.notes (note_id, turn_id, text)"
            " SELECT %s, %s, %s FROM open RETURNING note_id",
            *(turn_id, note.note_id, turn_id, note.text),
        )
        return bool(rows)

    async def notes(self, turn_id: UUID) -> Sequence[Note]:
        """读取说明，见 `Records.notes`。

        Args:
            turn_id: 一轮对话。

        Returns:
            说明，按提交顺序排列。
        """
        rows = await self.database.call(
            "SELECT note_id, text FROM harnessix.notes WHERE turn_id = %s ORDER BY position",
            turn_id,
        )
        return [Note(row["note_id"], row["text"]) for row in rows]

    async def seal(self, turn_id: UUID, heard: int) -> bool:
        """停止接受说明，见 `Records.seal`。

        Args:
            turn_id: 一轮对话。
            heard: 模型已经读到几条说明。

        Returns:
            还有模型没读到的说明时为 False，此时仍然接受说明。
        """
        async with self.database.session() as conn, conn.transaction():
            # 先锁定再计数，正在追加的说明一定会被数到。
            await conn.execute(
                "SELECT 1 FROM harnessix.turns WHERE turn_id = %s FOR UPDATE", (turn_id,)
            )
            sealed = await conn.execute(
                "UPDATE harnessix.turns SET sealed = true WHERE turn_id = %s AND"
                " (SELECT count(*) FROM harnessix.notes WHERE turn_id = %s) = %s",
                (turn_id, turn_id, heard),
            )
            return sealed.rowcount > 0

    async def begin(self, turn_id: UUID, call_id: UUID) -> bool:
        """登记开始执行，见 `Records.begin`。

        Args:
            turn_id: 一轮对话。
            call_id: 调用。

        Returns:
            此前已经登记过时为 False，说明上次执行到一半时进程退出。
        """
        rows = await self.database.call(
            "INSERT INTO harnessix.calls (call_id, turn_id) VALUES (%s, %s)"
            " ON CONFLICT DO NOTHING RETURNING call_id",
            *(call_id, turn_id),
        )
        return bool(rows)

    async def save_edit(self, turn_id: UUID, call_id: UUID, edit: Edit) -> None:
        """保存修改前后的内容，见 `Records.save_edit`。

        Args:
            turn_id: 一轮对话。
            call_id: 执行修改的调用。
            edit: 修改前后的内容。
        """
        await self.database.call(
            "INSERT INTO harnessix.edits (call_id, turn_id, path, before, after)"
            " VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            *(call_id, turn_id, str(edit.path), edit.before, edit.after),
        )

    async def last_edit(self, thread_id: UUID, path: Path) -> SavedEdit | None:
        """读取一个会话中对一个文件最近的一次修改，见 `Records.last_edit`。

        Args:
            thread_id: 会话。
            path: 文件的绝对路径。

        Returns:
            修改；没有可以撤销的修改时为 None。
        """
        rows = await self.database.call(
            "SELECT call_id, before, after FROM harnessix.edits"
            " JOIN harnessix.turns USING (turn_id) WHERE thread_id = %s AND path = %s"
            " ORDER BY edits.position DESC LIMIT 1",
            *(thread_id, str(path)),
        )
        if not rows:
            return None
        return SavedEdit(rows[0]["call_id"], Edit(path, rows[0]["before"], rows[0]["after"]))

    async def forget_edit(self, call_id: UUID) -> None:
        """去掉一次已经撤销的修改，见 `Records.forget_edit`。

        Args:
            call_id: 执行修改的调用。
        """
        await self.database.call("DELETE FROM harnessix.edits WHERE call_id = %s", call_id)

    async def save_diff(self, thread_id: UUID, edit: Edit, workspace: Path) -> PublicArtifactRef:
        """保存差异，见 `Records.save_diff`。

        Args:
            thread_id: 会话。
            edit: 修改前后的内容。
            workspace: 工作区，差异中的路径相对于它。

        Returns:
            差异附件的引用。
        """
        lines, complete = _diff_records(edit, workspace)
        content = "".join(lines)
        digest = hashlib.sha256(content.encode()).hexdigest()
        reference = PublicArtifactRef(
            artifact_id=uuid5(thread_id, f"diff:{digest}"),
            sha256=digest,
            size_bytes=len(content.encode()),
            records=len(lines),
            format="jsonl/v1",
            complete=complete,
            expires_at=datetime.now(UTC) + _KEEP_DIFF,
        )
        # 同样的差异只保存一份，沿用首次保存的引用：客户端会核对引用是否变化。
        rows = await self.database.call(
            "INSERT INTO harnessix.artifacts VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (thread_id, artifact_id) DO UPDATE SET content = excluded.content"
            " RETURNING reference",
            *(thread_id, reference.artifact_id, Jsonb(reference.model_dump(mode="json")), content),
        )
        return _reference(rows[0]["reference"])

    async def artifact(
        self, thread_id: UUID, artifact_id: UUID
    ) -> tuple[PublicArtifactRef, str] | None:
        """读取差异。

        Args:
            thread_id: 会话。
            artifact_id: 附件。

        Returns:
            附件引用与内容；不存在时为 None。
        """
        rows = await self.database.call(
            "SELECT reference, content FROM harnessix.artifacts"
            " WHERE thread_id = %s AND artifact_id = %s",
            *(thread_id, artifact_id),
        )
        return (_reference(rows[0]["reference"]), rows[0]["content"]) if rows else None

    async def approval(self, run_id: UUID, approval_id: UUID) -> dict[str, Any] | None:
        """读取已经作出的审批决定。

        Args:
            run_id: 任务。
            approval_id: 审批。

        Returns:
            决定；还没有决定或审批不存在时为 None。
        """
        rows = await self.database.call(
            "SELECT payload #> '{data,item,content,decision}' AS decision"
            " FROM agentweft.run_events WHERE tenant_id = 'local' AND run_id = %s"
            " AND payload #>> '{data,type}' = 'item_finished'"
            " AND payload #>> '{data,item,itemId}' = %s",
            *(run_id, str(approval_id)),
        )
        return rows[0]["decision"] if rows else None


def _reference(saved: Any) -> PublicArtifactRef:
    """还原附件引用。

    Args:
        saved: 数据库中的 JSON 值。

    Returns:
        附件引用。
    """
    return PublicArtifactRef.model_validate_json(json.dumps(saved))


def _diff_records(edit: Edit, workspace: Path) -> tuple[list[str], bool]:
    """把差异拆成记录，每条一行 JSON，便于分页读取。

    Args:
        edit: 修改。
        workspace: 工作区。

    Returns:
        各条记录，以及是否完整。
    """
    text = edit.diff(workspace)
    entry = {"kind": edit.kind, "path": edit.shown_path(workspace)}
    records: list[dict[str, Any]] = [{"record_type": "entry", "entry": entry}]
    records += [
        {"record_type": "text", "sequence": start, "text": text[start : start + _RECORD_CHARS]}
        for start in range(0, len(text), _RECORD_CHARS)
    ]
    lines: list[str] = []
    size = 0
    for record in records:
        line = json.dumps(record, ensure_ascii=False) + "\n"
        size += len(line.encode())
        if size > _MAX_DIFF_BYTES:
            return lines, False
        lines.append(line)
    return lines, True
