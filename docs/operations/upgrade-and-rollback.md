---
doc_type: deployment-design
status: current
version: 14
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - product_state
  - product_runtime
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/product_state/test_state_version.py
  - tests/product_state/test_backup_and_restore.py
  - tests/product_ui/test_old_state_messages.py
supersedes: []
---

# Harnessix Code 升级说明

## 1. 从使用 SQLite 的版本升级

本版本把会话保存在内嵌的 PostgreSQL 中，**不会导入 0.10.0b65 以及更早版本的会话**。旧数据不会被读取、改动或删除。

升级之前，用旧版本导出需要保留的会话：

```bash
harnessix data export <工作区> --output <导出文件>
```

升级之后：

1. 安装 Python 3.14，再升级 `harnessix`。
2. 运行 `harnessix code`。工作区中有旧数据时会报告 `product_state_version_unsupported`，并给出清理命令。
3. 按提示运行 `harnessix data delete` 删除旧数据，或者用 `--state-directory` 指定另一个目录，保留旧数据。

产品配置与执行配置继续有效，不需要重新填写；API Key 仍然从环境变量读取。

## 2. 行为变化

| 内容 | 变化 |
|---|---|
| 工具名称 | 使用 dcode 的名称，例如 `read_file`、`edit_file`、`execute` |
| 撤销 | 每次撤销一个文件的一次修改，保留 7 天 |
| 分叉 | 7 天前的一轮不能再分叉；会话随时可以继续 |
| Skill | 除原来的位置外，还会读取 `~/.agents` 与 `~/.claude` 中的 Skill；同名时工作区中的优先 |
| 备份 | 格式改变，旧备份不能恢复到本版本 |
| 平台 | Linux 需要 glibc 2.34 以上；Windows 正在适配，完成前不可用 |

## 3. 平时的升级

1. 按 `Ctrl+Q` 退出 `harnessix code`，等待 `harnessix exec` 结束。
2. 需要保险时先备份，见 [故障恢复](recovery.md)。
3. 升级安装包后重新运行。

内嵌数据库的主版本改变时，旧数据需要先用原来的版本导出。

## 4. 退回旧版本

旧版本不能读取本版本写入的数据。需要退回时，安装旧版本，并用 `--state-directory` 指定原来保留的旧数据目录。

## 5. 相关文档

- [ADR 0214](../adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md)
- [故障恢复](recovery.md)、[诊断](diagnostics.md)
- 更早版本的升级办法见 [部署里程碑历史](../deployment-milestone-history.md)
