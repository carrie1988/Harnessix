---
doc_type: change-design
status: reviewing
version: 1
code_revision: 0bd1f7e7d3cb17ffcb238be1b39643b59090ce89
owners:
  - core
modules:
  - session
  - protocol
  - delivery
  - execution
  - trusted_actions
  - processes
  - workspace
  - mcp
  - skills
  - product_config
  - sandbox
related_adrs:
  - docs/adr/0194-one-entry-point-for-sqlite-connections.md
  - docs/adr/0183-session-database-connections-wait-up-to-sixty-seconds-for-a-lock.md
related_tests:
  - tests/unit/test_sqlite_database.py
  - tests/governance/test_sqlite_entry_point.py
  - tests/session/test_lock_wait.py
supersedes: []
---

# 结构整理第四阶段：SQLite连接的单一入口

## 1. 文档摘要

九个Store各自复制的“打开SQLite连接并设置”的代码收敛到`harnessix/sqlite_database.py`；同时收敛父目录
准备、存储版本核对和`sessions.db`的等锁上限。各库的等锁时间、日志模式、落盘级别与文件权限不变。
决策见ADR 0194。

## 2. 需求背景

同一段七步的打开代码存在九份，另有七处目录准备和七处存储版本核对的重复。重复带来两类问题：改动要
逐份同步（ADR 0183调整等锁时间时已经体会到），副本之间会悄悄出现差异（Lease库打开失败时不关闭连接）。

## 3. 设计目标与非目标

目标：连接设置、目录准备、存储版本核对各只有一份实现；入口的唯一性由测试保证。

非目标：不改变任何库的等锁时间或其他设置；不统一各Store的事务封装、行解码与只读模式；不处理
`sessions.db`的异步连接逻辑（WAL切换见ADR 0021）。

## 4. 总体架构

```text
delivery  execution  trusted_actions  processes  workspace  mcp  skills  product_config  sandbox
    │          │            │             │          │       │      │          │            │
    └──────────┴────────────┴─────────────┴────┬─────┴───────┴──────┴──────────┴────────────┘
                                               ▼
                               harnessix.sqlite_database
            open_private_database · readonly_database · prepare_private_parent · ensure_schema_version
                                               ▲
                 session.sqlite、protocol.requests 只取 SESSION_LOCK_WAIT_MILLISECONDS
```

`sqlite_database`只依赖`domain.errors`。

## 5. 接口设计

| 函数或常量 | 作用 |
|---|---|
| `open_private_database(path, *, foreign_keys=True)` | 读写连接：自动提交模式、等锁5秒、外键、WAL、`synchronous=FULL`、POSIX上0600；失败时关闭连接 |
| `readonly_database(path)` | 只读连接：`mode=ro`加`query_only`，等锁0.1秒；原有函数 |
| `prepare_private_parent(path)` | 创建父目录，POSIX上收为0700 |
| `ensure_schema_version(database, *, metadata_table, current, accepted=(), mismatch)` | 建元数据表；新库写入`current`并返回`None`；已有库的版本须为`current`或`accepted`之一，返回原有版本，否则抛出`mismatch` |
| `STORE_LOCK_WAIT_SECONDS` | 5.0 |
| `SESSION_LOCK_WAIT_MILLISECONDS` | 60000；Session Store与协议命令账本共用 |

## 6. 数据结构与领域契约

没有变化。各库的元数据表名、存储版本值、错误码与消息原样保留，只是由公共函数执行。

## 7. 流程与数据流

Store构造时：准备父目录 → `open_private_database` → `ensure_schema_version` → 建表。只读模式仍走
`readonly_database`加各自的版本核对。

## 8. 失败、恢复、取消与超时

- 连接设置任一步失败：公共函数关闭连接后抛出原异常；此前Lease库在这种情况下不关闭连接。
- 存储版本不被接受：抛出各Store原有的`KernelError`，不修改库内容。
- 等锁超时的行为不变：`sessions.db`60秒，其余库5秒。

## 9. 持久化与事务

库文件格式、表结构、事务边界均不变。连接仍为自动提交模式，事务由各Store显式开启。

## 10. 安全与信任边界

文件与目录权限的收紧逻辑不变（文件0600、目录0700）；delivery与product_config保留更严格的目录核对。
`ensure_schema_version`把表名拼入SQL，只接受小写字母、数字和下划线组成的标识符，表名都来自代码常量。

## 11. 可观测与错误分类

错误码不变。

## 12. 测试与验证

| 检查 | 结果 |
|---|---|
| `tests/unit/test_sqlite_database.py` | 连接设置、权限、关闭外键的变体、失败不留连接、只读连接、存储版本核对、等锁常量 |
| `tests/governance/test_sqlite_entry_point.py` | 入口唯一；例外清单无多余条目；Store不重复连接设置 |
| `tests/session/test_lock_wait.py` | `sessions.db`上三类连接的等锁上限相同；慢提交期间等待后完成；等锁有上限 |
| 全量功能测试 | 失败集合与改动前一致 |
| `ruff`、`mypy`、可读性策略、接口描述冻结 | 通过 |

## 13. 源码与测试映射

| 变更 | 位置 |
|---|---|
| 连接入口 | `src/harnessix/sqlite_database.py`（原`sqlite_readonly.py`） |
| 调用方 | `delivery/store.py`、`execution/store.py`、`trusted_actions/store.py`、`processes/supervision_store.py`、`workspace/leases.py`、`mcp/store.py`、`skills/store.py`、`product_config/store.py`、`sandbox/store.py` |
| 等锁常量 | `session/sqlite.py`、`protocol/requests.py` |
| 已批准依赖边 | `governance/readability-policy-v1.json`：各包到`sqlite_database`的边替换原`sqlite_readonly`的边 |

## 14. 部署、兼容与回退

模块`harnessix.sqlite_readonly`更名为`harnessix.sqlite_database`，仓库内的导入已全部更新。已有状态目录
无需迁移。回退即撤销本次提交。

## 15. 风险与取舍

- 其余库继续使用5秒等锁上限。它们大多由长期持有的单个连接访问，但执行计划库在Windows的Git读取时会
  另开写连接，产品配置库有服务端与命令行两个写者；是否需要更长的等待留待单独判断，届时只改一个常量。
- 没有引入公共基类：各Store的事务与只读语义差别较大，共用的只有“取得连接”这一步。
