---
doc_type: deployment-design
status: current
version: 13
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - host
  - product_state
  - coding
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/host/test_turns.py
  - tests/product_state/test_backup_and_restore.py
supersedes: []
---

# Harnessix Code 故障恢复

## 1. 原则

1. 不重复可能已经发生的操作。
2. 服务异常退出后，下次启动自动继续；不需要手动修复数据库。
3. 恢复备份之前，原来的数据始终保留。

## 2. 会自动处理的情况

| 情况 | 处理 |
|---|---|
| 服务被强行结束、断电 | 重新运行 `harnessix code`，没有结束的一轮从中断的位置继续 |
| 中断时有命令正在执行 | 这条命令不会重做；Agent 会先检查现状，再决定是否重做 |
| 等待你批准时退出 | 重新打开后继续等待 |
| 你主动退出 | 正在执行的一轮会取消，会话可以继续 |
| 界面与服务的连接中断 | 界面提示后按 `Ctrl+R` 重新连接，从已保存的位置继续显示 |
| 模型服务故障 | 自动重试，之后改用配置中的备用模型 |

## 3. 撤销 Agent 的修改

让 Agent 撤销它对某个文件最近一次的修改即可。批准之前会显示差异；文件在之后又被改过时不会撤销。

- 每次撤销一个文件的一次修改。
- 修改记录保留 7 天。
- 命令造成的改动不能这样撤销，使用 `git diff` 查看并手动还原。

## 4. 备份与恢复

先退出 `harnessix code`。备份与恢复都要求产品已经停止。

```bash
harnessix state backup --state-directory "$STATE_DIRECTORY" --backup-directory "$BACKUP_DIRECTORY"
harnessix state verify --state-directory "$STATE_DIRECTORY" --backup-directory "$BACKUP_DIRECTORY"
harnessix state restore --state-directory "$STATE_DIRECTORY" --backup-directory "$BACKUP_DIRECTORY" \
  --restore-id "$RESTORE_ID" --confirm-backup "$BACKUP_ID"
```

- 备份命令输出备份编号，恢复时用它确认。
- `RESTORE_ID` 是你为这次恢复生成的 UUID。同一编号重复执行时只返回原来的结果，不会再次替换。
- 恢复之后，原来的数据保留在同一位置旁边的目录中。
- 备份中有完整的对话与代码片段，不要提交到 Git。
- 备份只能在创建它的电脑上恢复，也不包含工作区中的文件。

恢复中途断电时，产品会拒绝启动并报告 `product_state_restore_pending`。选择继续或回退：

```bash
harnessix state recover --state-directory "$STATE_DIRECTORY" --confirm-restore "$RESTORE_ID" --mode complete
harnessix state recover --state-directory "$STATE_DIRECTORY" --confirm-restore "$RESTORE_ID" --mode rollback
```

两个方向只能选择一个。

## 5. 不能自动处理的情况

| 错误码 | 原因 | 处理 |
|---|---|---|
| `product_state_busy` | 另一个进程正在使用这个工作区 | 退出另一个 `harnessix`；不要删除锁文件 |
| `product_state_version_unsupported` | 数据由其他版本写入 | 见 [升级说明](upgrade-and-rollback.md) |
| `product_backup_changed`、`product_backup_untrusted` | 备份被改动，或不是本机创建的 | 使用其他备份 |
| `turn_context_expired` | 要分叉的一轮已超过 7 天，上下文已经清理 | 从最近一轮继续 |

## 6. 源码与测试

- 任务恢复：[`src/harnessix/host/engine.py`](../../src/harnessix/host/engine.py)、[`tests/host/test_turns.py`](../../tests/host/test_turns.py)
- 备份与恢复：[`src/harnessix/product_state/restore.py`](../../src/harnessix/product_state/restore.py)、[`tests/product_state/test_backup_and_restore.py`](../../tests/product_state/test_backup_and_restore.py)
- 强行结束后的重启：[`scripts/host_benchmark.py`](../../scripts/host_benchmark.py)
