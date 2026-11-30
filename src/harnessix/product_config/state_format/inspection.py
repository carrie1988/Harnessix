"""旧数据预检的入口：逐个只读检查状态目录里的Store，给出第一个由旧版本写成的Store。

检查顺序与判定规则见`_STORE_RULES`。每个Store用`inspection_database`只读打开：库旁没有WAL辅助文件时
以`immutable=1`打开，不创建任何文件；已有辅助文件时以`mode=ro`打开。检查不写库、不迁移、不移动或删除
任何文件。

判定只回答“是不是旧版本写的”，不负责其他错误：Store不存在、不是本产品的库、库损坏、版本比当前更新，
都不算旧数据，留给该Store自己打开时报出原有的错误码。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from harnessix.domain.errors import KernelError
from harnessix.product_config.state_format.action_stores import (
    old_action_audit_format,
    old_execution_plan_format,
    old_process_lease_format,
    old_workspace_transaction_records,
    old_workspace_transaction_version,
)
from harnessix.product_config.state_format.session_store import old_session_format
from harnessix.sqlite_database import inspection_database

# 状态目录里有旧版本写下的数据时的错误码：产品启动、`harnessix data export`与`diagnostics`共用。
OLD_STATE_ERROR_CODE: Final = "product_state_version_unsupported"
# 备份或待恢复的状态里有旧版本写下的数据时的错误码（`harnessix state backup/verify/restore`）。
OLD_BACKUP_ERROR_CODE: Final = "product_backup_state_version_unsupported"

# 一条Store规则：读取已打开的只读连接，库由旧版本写成时返回一句判定依据，否则返回None。
StoreRule = Callable[[sqlite3.Connection], str | None]

# 要检查的Store（相对状态目录的POSIX路径）与各自的规则，按检查顺序排列。`sessions.db`排在最前：
# 它的迁移集合是判断整个目录是否来自旧版本最确定的依据。`product-config.db`从来只有存储版本"1"，
# `workspace-leases.db`没有存储版本记录，兼容盘点里两者都没有需要识别的旧格式，因此不在表中。
_STORE_RULES: Final[tuple[tuple[str, StoreRule], ...]] = (
    ("sessions.db", old_session_format),
    ("action-audit.db", old_action_audit_format),
    ("execution-plans.db", old_execution_plan_format),
    ("workspace-transactions/transactions.db", old_workspace_transaction_version),
    ("workspace-transactions/transactions.db", old_workspace_transaction_records),
    ("process-owner/process-leases.db", old_process_lease_format),
)
# SQLite每执行这么多条虚拟机指令调用一次进度回调；与停机备份的只读核验取同一个值。
_PROGRESS_INSTRUCTIONS: Final = 1000


@dataclass(frozen=True, slots=True)
class OldStateFormat:
    """状态目录里一个由旧版本写成的Store。

    由`find_old_state_format`创建，只用来构造给用户看的错误，不可变。

    Attributes:
        store: 相对状态目录的Store路径（POSIX写法），例如`sessions.db`或
            `workspace-transactions/transactions.db`。
        reason: 判定依据，一句中文短语，不含用户内容，例如“已应用的迁移不是当前版本的 32 个”。
    """

    store: str
    reason: str


def find_old_state_format(
    directory: Path,
    *,
    interrupt: Callable[[], int] | None = None,
    transaction_records: bool = True,
) -> OldStateFormat | None:
    """按`_STORE_RULES`的顺序只读检查状态目录，返回第一个由旧版本写成的Store。

    流程：
    1. 对每个Store：路径不存在、是符号链接或不是普通文件时跳过（交给Store自己打开时处理）；
    2. 用`inspection_database`只读打开，给出`interrupt`时装上进度回调；
    3. 运行该Store的规则；规则返回判定依据时立即返回结果，不再检查后面的Store；
    4. 打开或查询时出现任何`sqlite3.Error`（库损坏、被锁、被`interrupt`中断）都视为“不能断定是
       旧数据”，继续检查下一个Store。被中断时调用方应随后检查自己的期限，得到确切的超时或取消原因。

    Args:
        directory: 产品状态目录，即`agent-server`的`--state-directory`（`harnessix code`状态目录下的
            `runtime`）。目录不存在时没有任何Store，返回None。
        interrupt: SQLite进度回调，返回非 0 时中断正在执行的查询；None表示不限时。停机备份传入
            `MaintenanceIOControl.interrupt`，使检查受备份的期限与取消约束。
        transaction_records: 是否检查Workspace事务记录的形状
            （`old_workspace_transaction_records`）。启动与`data`命令总是检查；停机备份传False：
            第1版事务规划器仍在代码里，测试夹具用它造出的正是这种旧形状，删除第1版规划器的批次
            （变更设计第14节第6批）改写夹具时一并打开。

    Returns:
        第一个由旧版本写成的Store及判定依据；全部是当前格式（或无法断定）时为None。
    """
    for relative, rule in _STORE_RULES:
        if rule is old_workspace_transaction_records and not transaction_records:
            continue
        path = directory.joinpath(*relative.split("/"))
        if path.is_symlink() or not path.is_file():
            continue
        reason = _inspect_store(path, rule, interrupt)
        if reason is not None:
            return OldStateFormat(relative, reason)
    return None


def _inspect_store(path: Path, rule: StoreRule, interrupt: Callable[[], int] | None) -> str | None:
    """只读打开一个Store并运行它的规则。

    Args:
        path: Store文件，调用方已确认是普通文件。
        rule: 该Store的判定规则。
        interrupt: SQLite进度回调；None表示不装。

    Returns:
        规则给出的判定依据；规则判定为当前格式，或打开、查询时出现`sqlite3.Error`时为None。
    """
    try:
        with closing(inspection_database(path)) as database:
            if interrupt is not None:
                database.set_progress_handler(interrupt, _PROGRESS_INSTRUCTIONS)
            return rule(database)
    except sqlite3.Error:
        # 读不了的库不归为旧数据：Store自己打开时会报出损坏、被占用等确切原因。
        return None


def require_current_state_format(directory: Path) -> None:
    """要求状态目录里没有旧版本写下的数据，否则以`product_state_version_unsupported`拒绝。

    产品宿主在取得状态目录独占锁之后、打开任何Store之前调用；`harnessix data export`与`diagnostics`
    在启动读取会话的服务端之前调用。只读，不改动任何文件。

    Args:
        directory: 产品状态目录（含`sessions.db`等Store的那一层）。

    Raises:
        KernelError: `product_state_version_unsupported`，消息写明哪个Store、判定依据，以及用原版本
            导出、再用`harnessix data delete`清理或改用另一个状态目录的做法。
    """
    finding = find_old_state_format(directory)
    if finding is not None:
        raise old_state_error(finding)


def old_state_error(finding: OldStateFormat) -> KernelError:
    """构造“状态目录里有旧版本数据”的错误；消息是一行、不超过 300 个字符的用户说明。

    服务端启动失败时把这条消息写到stderr的最后一行，客户端只采用不超过 300 个字符、不含控制字符的
    说明（见`sdk/subprocess.py`），所以消息不换行。

    Args:
        finding: `find_old_state_format`的结果。

    Returns:
        错误码为`product_state_version_unsupported`的`KernelError`，由调用方抛出。
    """
    return KernelError(
        OLD_STATE_ERROR_CODE,
        f"状态目录里的 {finding.store} 由较早的 Harnessix 版本写入（{finding.reason}），"
        "当前版本不能读取，也不能导出它。需要保留时，请用写入它的旧版本运行 harnessix data export "
        "导出，再运行 harnessix data delete 清理；也可以用 --state-directory 改用另一个状态目录",
    )


def old_backup_error(finding: OldStateFormat) -> KernelError:
    """构造“备份或待恢复的状态里有旧版本数据”的错误。

    Args:
        finding: 对备份副本运行`find_old_state_format`得到的结果。

    Returns:
        错误码为`product_backup_state_version_unsupported`的`KernelError`，由调用方抛出。
    """
    return KernelError(
        OLD_BACKUP_ERROR_CODE,
        f"这份状态里的 {finding.store} 由较早的 Harnessix 版本写入（{finding.reason}），"
        "当前版本不能校验、备份或恢复它。请用写入它的旧版本处理，或者放弃这份备份",
    )
