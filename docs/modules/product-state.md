---
doc_type: module-design
status: current
version: 3
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - product_state
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/product_state/test_backup_and_restore.py
  - tests/product_state/test_state_ownership.py
  - tests/product_state/test_state_version.py
supersedes: []
---

# 产品状态目录（product_state）模块设计

## 模块摘要

[`src/harnessix/product_state`](../../src/harnessix/product_state/) 管理一个工作区的状态目录：同一时间只允许一个进程
使用，拒绝其他版本写入的数据，以及停机后的备份与恢复。

- 上游：`product_runtime` 启动时独占目录；`harnessix state` 命令执行备份与恢复。
- 不负责：数据库的启动与表结构，见 [`host`](host.md)。

## 需求背景

会话、检查点与配置记录都在状态目录中。两个进程同时使用会损坏数据；备份必须能证明与当时完全一致；恢复到一半断电时，
不能既没有旧数据也没有新数据。

## 设计目标

1. 锁随进程退出自动释放，被强行结束也不会残留。
2. 备份包含目录中的全部内容，用摘要证明一致，可以在原数据丢失后单独核对。
3. 恢复整体替换，保留原目录；中断后可以继续或回退。

## 架构

```mermaid
flowchart LR
    R[product_runtime] --> O[owner<br/>独占目录]
    R --> V[version<br/>数据版本]
    CLI[harnessix state] --> B[backup<br/>备份与核对]
    CLI --> S[restore<br/>恢复、继续、回退]
    B & S --> O
```

锁文件与未完成恢复的记录放在状态目录之外，因此目录可以整体替换。

## 恢复的流程

```mermaid
stateDiagram-v2
    [*] --> 核对备份
    核对备份 --> 记录计划: 摘要一致且确认编号正确
    记录计划 --> 复制到旁边
    复制到旁边 --> 替换: 原目录改名保留
    替换 --> [*]
    记录计划 --> 等待处理: 中断
    复制到旁边 --> 等待处理: 中断
    等待处理 --> 替换: recover --mode complete
    等待处理 --> [*]: recover --mode rollback
```

恢复没有完成时，产品拒绝启动，直到用户选择继续或回退。已经开始回退的恢复不能再改为继续。

## 接口

| 命令 | 作用 |
|---|---|
| `harnessix state backup` | 停机备份 |
| `harnessix state verify` | 核对备份，不修改任何文件 |
| `harnessix state restore` | 用备份替换，需要写明备份编号；同一恢复编号重复执行时只返回原来的结果 |
| `harnessix state recover` | 继续或回退中断的恢复 |

命令只输出摘要，不含路径与文件清单。每次操作有时限，默认 120 秒；超时时不留下半份内容。

## 失败处理

| 错误码 | 含义 |
|---|---|
| `product_state_busy` | 另一个进程正在使用 |
| `product_state_version_unsupported` | 数据由其他版本写入，说明中写明如何处理 |
| `product_backup_changed`、`product_backup_untrusted` | 备份被改动，或不是本机创建的 |
| `product_restore_confirmation_mismatch` | 确认编号不符 |
| `product_state_restore_pending` | 有未完成的恢复 |

## 安全

- 状态目录只允许本人访问；目录是符号链接或对其他用户开放时拒绝使用。
- 备份位于工作区内时，自动写入 `.gitignore`，避免误提交。

## 测试

[`tests/product_state/test_backup_and_restore.py`](../../tests/product_state/test_backup_and_restore.py)、[`tests/product_state/test_state_ownership.py`](../../tests/product_state/test_state_ownership.py)、
[`tests/product_state/test_state_version.py`](../../tests/product_state/test_state_version.py)：使用真实文件与子进程，包括强行结束与每个步骤中断。

## 源码阅读顺序

1. [`owner.py`](../../src/harnessix/product_state/owner.py)、[`version.py`](../../src/harnessix/product_state/version.py)
2. [`backup.py`](../../src/harnessix/product_state/backup.py)、[`restore.py`](../../src/harnessix/product_state/restore.py)
3. [`cli.py`](../../src/harnessix/product_state/cli.py)

## 限制

- 只能停机备份。
- 旧版本的会话与备份不能读取；需要时用旧版本打开。
- 备份只能在创建它的电脑上恢复。
