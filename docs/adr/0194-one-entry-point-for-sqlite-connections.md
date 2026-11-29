---
doc_type: adr
status: reviewing
version: 1
code_revision: 0bd1f7e7d3cb17ffcb238be1b39643b59090ce89
owners: [core]
modules: [session, protocol, delivery, execution, trusted_actions, processes, workspace, mcp, skills, product_config, sandbox, governance]
related_adrs:
  - docs/adr/0021-session-wal-initialization.md
  - docs/adr/0183-session-database-connections-wait-up-to-sixty-seconds-for-a-lock.md
  - docs/adr/0193-shared-vocabulary-lives-in-the-domain-package.md
related_tests:
  - tests/unit/test_sqlite_database.py
  - tests/governance/test_sqlite_entry_point.py
  - tests/session/test_lock_wait.py
supersedes: []
---

# ADR 0194 SQLite连接只有一个入口

- 状态：评审中
- 日期：2026-11-29
- 修订：各Store的同步SQLite连接统一由`harnessix.sqlite_database`打开；连接设置、父目录准备和存储版本
  核对各只保留一份实现；`sessions.db`的等锁上限只定义一次。各库现有的等锁时间不变

## 背景

除`sessions.db`使用异步连接外，九个Store各自写了一遍同样的打开步骤：

```text
sqlite3.connect(path, isolation_level=None, timeout=5)
PRAGMA busy_timeout = 5000
PRAGMA foreign_keys = ON
PRAGMA journal_mode = WAL
PRAGMA synchronous = FULL
chmod 0600（POSIX）
失败时关闭连接
```

另有三类重复：七处“创建父目录并收为0700”的代码（五个函数、两处内联）；七处“建元数据表、写入或核对
存储版本”的代码块（其中五处完全相同）；`sessions.db`的60秒等锁上限在`session/sqlite.py`与`protocol/requests.py`
各定义一次，靠一条测试断言两者相等。

重复的直接后果已经出现过：ADR 0183把`sessions.db`的等锁上限从5秒提高到60秒时，只需要改这一个库，
但如果以后要调整其余库的等锁时间，需要改九处并且逐个确认没有漏掉。九份副本之间也已经有不一致：
`workspace/leases.py`打开失败时不关闭连接。

## 候选方案

1. **维持现状。** 不采纳：同一设置九份副本，改动与核对成本随Store数量增长。
2. **抽出一个公共基类`SQLiteStore`。** 各Store的事务方式、只读模式、Owner检查差别较大，基类要么很薄
   要么带很多开关；只有打开连接这一步是真正相同的。不采纳。
3. **一个模块提供函数：打开连接、准备父目录、核对存储版本（本决策）。** Store仍然自己决定表结构、事务
   与查询，只在取得连接和核对版本时调用公共函数。

## 决策

1. `harnessix/sqlite_readonly.py`更名为`harnessix/sqlite_database.py`，提供：
   - `readonly_database(path)`：原有的只读连接，行为不变；
   - `open_private_database(path, foreign_keys=True)`：读写连接及上面列出的全部设置，失败时关闭连接；
   - `prepare_private_parent(path)`：创建父目录并在POSIX上收为0700；
   - `ensure_schema_version(database, metadata_table, current, accepted, mismatch)`：建立元数据表，
     新库写入当前版本，已有的库核对版本，返回库里原有的版本；
   - `STORE_LOCK_WAIT_SECONDS = 5.0`与`SESSION_LOCK_WAIT_MILLISECONDS = 60_000`。
2. 九个Store改为调用这些函数：delivery、execution、trusted_actions、processes（Supervision）、
   workspace（Lease）、mcp、skills、product_config、sandbox。delivery与product_config保留各自更严格的
   目录准备（所有者与符号链接核对），只换打开连接这一步。
3. `session/sqlite.py`与`protocol/requests.py`都从`sqlite_database`导入`SESSION_LOCK_WAIT_MILLISECONDS`，
   各自的常量定义删除。
4. 各库的等锁时间保持现值（`sessions.db`60秒，其余5秒）。其余库是否也需要更长的等待是产品判断，
   不在本决策内；现在改它只需要改一个常量。
5. `workspace/leases.py`与`sandbox/store.py`原来不开启外键约束，继续不开启（`foreign_keys=False`）。
   `workspace/leases.py`打开失败时现在会关闭连接。
6. `tests/governance/test_sqlite_entry_point.py`保证入口唯一：源码中只有登记的模块可以直接调用
   `sqlite3.connect`（入口本身、停机备份、受管Patch副本的账本），清单里出现多余条目同样失败；
   Store里不得再出现连接设置的`PRAGMA`。

## 后果

- 正面：连接设置只有一处；新增Store不需要再抄一遍；调整等锁时间、日志模式或权限是单点修改。
- 行为变化仅一处：`workspace/leases.py`在连接设置失败时关闭连接，不再留下打开的句柄。
- `harnessix.sqlite_readonly`这个模块名不再存在，导入方已全部更新。

## 验证

- `tests/unit/test_sqlite_database.py`：读写连接的五项设置与文件权限；关闭外键的变体；打开失败不留连接；
  只读连接能读已提交内容并拒绝写入；存储版本的写入、复核、接受旧版本与拒绝未知版本；两个等锁常量。
- `tests/governance/test_sqlite_entry_point.py`：入口唯一、例外清单无多余条目、Store不重复连接设置。
- `tests/session/test_lock_wait.py`：`sessions.db`上的三类连接等锁上限相同，慢提交期间Turn与协议命令
  等待后完成，等锁有上限并以可重试的`storage_busy`结束。
- 全量功能测试的失败集合与改动前一致。
