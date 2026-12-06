"""Session库的当前格式：随程序发布的迁移清单，以及当前写入的事件与投影格式版本。

`sessions.db`的表结构由`harnessix.session.migrations`里的迁移文件逐个建成，库里的`agent_migrations`
表记下每个已应用版本的SQL摘要。本模块是这份清单的唯一读取入口：`session/sqlite.py`据此应用迁移，
产品的旧数据预检（`product_config/state_format`）据此判断一个已有的库是不是由当前格式写成。

beta阶段的当前格式冻结为：32 个迁移、事件格式版本 22、投影版本 22（ADR 0200）。迁移文件一个字节都
不能改（包括注释），否则已有用户的库在打开时以`migration_changed`拒绝。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from importlib.resources import files
from typing import Final

# 当前版本写入的事件格式版本（`AgentEvent.schema_version`）；签发端只为这个版本的事件签发来源证明。
CURRENT_EVENT_SCHEMA_VERSION: Final = 22
# 当前版本写入的Thread投影版本（`agent_threads.projection_version`与投影检查点里的版本）。
CURRENT_PROJECTION_VERSION: Final = 22


@dataclass(frozen=True, slots=True)
class SessionMigration:
    """一个随程序发布的Session迁移文件。

    由`session_migrations`按文件名顺序创建，不可变。

    Attributes:
        version: 迁移版本号，取自文件名`<版本号>_<说明>.sql`的前缀，从 1 起连续编号。
        sql: 迁移文件的完整文本（UTF-8 解码）。
        checksum: `sql`按UTF-8编码后的SHA-256（小写十六进制），写入`agent_migrations.checksum`。
    """

    version: int
    sql: str
    checksum: str


def session_migrations() -> tuple[SessionMigration, ...]:
    """按文件名顺序读出随程序发布的全部Session迁移。

    每次调用都重新读取包资源，不缓存；32 个文件合计约 10 KiB，读取耗时可以忽略。

    Returns:
        迁移元组，按文件名（即版本号）升序排列。
    """
    root = files("harnessix.session.migrations")
    resources = sorted(
        (item for item in root.iterdir() if item.name.endswith(".sql")), key=lambda item: item.name
    )
    migrations = []
    for resource in resources:
        sql = resource.read_text(encoding="utf-8")
        migrations.append(
            SessionMigration(
                version=int(resource.name.split("_", 1)[0]),
                sql=sql,
                checksum=hashlib.sha256(sql.encode()).hexdigest(),
            )
        )
    return tuple(migrations)


def current_migration_checksums() -> dict[int, str]:
    """返回当前格式的完整迁移集合：版本号到SQL摘要。

    一个由当前格式写成的库，其`agent_migrations`表的内容恰好等于这个字典。

    Returns:
        版本号（从 1 起）到SHA-256摘要的字典。
    """
    return {migration.version: migration.checksum for migration in session_migrations()}
