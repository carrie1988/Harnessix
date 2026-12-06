"""`sessions.db`的旧格式判定：迁移集合、Thread投影版本、事件格式版本与历史Artifact用途。

当前格式（ADR 0200）：`agent_migrations`恰好是随程序发布的 32 个迁移且摘要逐一相同，投影版本与事件
格式版本都是 22。每条规则只读几行或一个索引，不逐条解析全部事件：

- 迁移集合：至多读 32 行。每个实际初始化过的库都记录了迁移集合，这是最确定的依据；
- 投影版本：每个Thread读一份签名检查点（`agent_projection_publications`，每份不到 4 KiB）。检查点与
  投影行记录同一个版本，读取时逐一核对；当前写入方固定写 22，旧版本写入的更低，最早的检查点没有这个
  字段。不直接读`agent_threads.projection_version`：那一列排在投影原文之后，SQLite要越过每个投影的
  原文（可达数百 KiB）才能读到它，大库上慢一个数量级；
- 首个事件：每个Thread读序号 1 的事件，按主键直接定位。一个Thread的事件版本只会随产品升级而升高，
  最早的事件版本最低；
- Artifact用途：读一个覆盖索引。`process_output`、`batch_plan`、`batch_effect`只由首个公开版本
  之前的版本写入。

不做的检查：逐条扫描全部事件的版本与内容类型。它的耗时随事件数线性增长（每次启动都要解析全部事件
正文），而按各格式的停写时间线（变更设计`docs/changes/beta-drops-old-data-compatibility.md`），
Thread中间夹着旧事件、只在旧事件里出现的内容类型，都只可能出现在首个公开版本之前的开发库里。停机
备份不在乎耗时，逐行核对全部事件与投影的版本（`state_backup/validation.py`）。
"""

from __future__ import annotations

import sqlite3
from typing import Final

from harnessix.session.migration_catalog import (
    CURRENT_EVENT_SCHEMA_VERSION,
    CURRENT_PROJECTION_VERSION,
    current_migration_checksums,
)

# `sessions.db`文件头`application_id`的值（ASCII“HXSK”），与`session/sqlite.py`的
# `_APPLICATION_ID`相同。
# 其他值说明文件不是本产品的Session库，不按旧数据判定。
_SESSION_APPLICATION_ID: Final = 0x4858534B
# 只由首个公开版本之前的版本写入的Artifact用途：受管整组Patch的计划与效果、0.5时期的进程输出。
_HISTORICAL_ARTIFACT_PURPOSES: Final = ("process_output", "batch_plan", "batch_effect")
# 投影版本低于当前版本时的判定依据；停机备份的逐行核对使用同一句话。
OLD_PROJECTION_REASON: Final = f"Thread投影版本低于 {CURRENT_PROJECTION_VERSION}"
# 事件格式版本低于当前版本时的判定依据；停机备份的逐行核对使用同一句话。
OLD_EVENT_REASON: Final = f"事件格式版本低于 {CURRENT_EVENT_SCHEMA_VERSION}"


def old_session_format(database: sqlite3.Connection) -> str | None:
    """判断`sessions.db`是否由旧版本写成。

    流程：
    1. 文件头不是本产品的Session库，或还没有迁移记录（新库）时，不判为旧数据；
    2. 迁移集合不是当前的完整集合、且不含比当前更新的版本时，判为旧数据；
    3. 依次检查投影版本、每个Thread的首个事件版本、历史Artifact用途。

    Args:
        database: `inspection_database`打开的只读连接。

    Returns:
        判定依据（一句中文短语）；是当前格式、比当前更新或不是本产品的库时为None。

    Raises:
        sqlite3.Error: 查询失败（例如表结构与预期不符），由调用方当作“无法断定”处理。
    """
    if not _is_session_database(database):
        return None
    applied = _applied_migrations(database)
    if not applied:
        return None
    current = current_migration_checksums()
    if applied != current:
        # 含有比当前更新的版本时由更新的程序写过，不是旧数据；Store打开时报`schema_too_new`。
        if max(applied) > max(current):
            return None
        return f"已应用的迁移不是当前版本的 {len(current)} 个"
    return _old_record_versions(database)


def _is_session_database(database: sqlite3.Connection) -> bool:
    """判断文件头标识与表结构是否表明这是一个本产品的、已建过表的Session库。

    Args:
        database: 只读连接。

    Returns:
        `application_id`是本产品的值且存在`agent_migrations`表时为True。
    """
    (application_id,) = database.execute("PRAGMA application_id").fetchone()
    if application_id != _SESSION_APPLICATION_ID:
        return False
    row = database.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'agent_migrations'"
    ).fetchone()
    return row is not None


def _applied_migrations(database: sqlite3.Connection) -> dict[int, str]:
    """读出库里已应用的迁移版本与摘要。

    Args:
        database: 只读连接，库里有`agent_migrations`表。

    Returns:
        版本号到摘要的字典；表为空时为空字典。版本号或摘要的类型不对（库被改坏）时也返回空字典，
        交给Store打开时报出`invalid_migration`等确切错误。
    """
    rows = database.execute("SELECT version, checksum FROM agent_migrations").fetchall()
    if any(type(version) is not int or type(checksum) is not str for version, checksum in rows):
        return {}
    return dict(rows)


def _old_record_versions(database: sqlite3.Connection) -> str | None:
    """在迁移集合是当前集合的库里，检查投影版本、首个事件版本与历史Artifact用途。

    版本高于当前的记录由更新的程序写入，不在这里判定（读取时报`projection_too_new`等错误）。

    Args:
        database: 只读连接。

    Returns:
        第一条命中规则的判定依据；都没有命中时为None。
    """
    # 检查点Seal是UTF-8 JSON；没有`projection_version`字段的最早检查点按 0 比较，即判为旧版本。
    old_projection = database.execute(
        "SELECT 1 FROM agent_projection_publications WHERE json_valid(CAST(seal AS TEXT)) "
        "AND IFNULL(json_extract(CAST(seal AS TEXT), '$.projection_version'), 0) < ? LIMIT 1",
        (CURRENT_PROJECTION_VERSION,),
    ).fetchone()
    if old_projection is not None:
        return OLD_PROJECTION_REASON
    # 每个Thread的序号 1 事件按主键`(thread_id, sequence)`直接定位，不扫描事件表。`CROSS JOIN`
    # 让SQLite固定以Thread表为外层循环：库里没有统计信息时，普通`JOIN`会被规划成扫描整个事件表。
    old_event = database.execute(
        "SELECT 1 FROM agent_threads AS thread CROSS JOIN agent_events AS event "
        "ON event.thread_id = thread.thread_id AND event.sequence = 1 "
        "WHERE json_extract(event.event_json, '$.schema_version') < ? LIMIT 1",
        (CURRENT_EVENT_SCHEMA_VERSION,),
    ).fetchone()
    if old_event is not None:
        return OLD_EVENT_REASON
    placeholders = ", ".join("?" for _ in _HISTORICAL_ARTIFACT_PURPOSES)
    historical_artifact = database.execute(
        f"SELECT 1 FROM agent_artifacts WHERE purpose IN ({placeholders}) LIMIT 1",
        _HISTORICAL_ARTIFACT_PURPOSES,
    ).fetchone()
    if historical_artifact is not None:
        return "含有只由旧版本写入的历史Artifact用途"
    return None
