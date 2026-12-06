---
doc_type: deployment-design
status: current
version: 13
code_revision: 7a9386e0d58a238d1bfbae6bcc8ff62ea7d57e1e
owners:
  - core
modules:
  - deployment
  - storage
  - session
  - product_config
related_adrs:
  - docs/adr/0200-beta-drops-old-data-compatibility.md
  - docs/adr/0090-plan-first-store-maintenance-and-backup.md
related_tests:
  - tests/product_config/test_old_state_format.py
  - tests/product_ui/test_old_state_messages.py
  - tests/product_config/test_product_state_restore.py
supersedes: []
---

# Harnessix Code升级说明（beta）

## 1. beta阶段的数据格式

- 0.10.0b1起，Harnessix写入的数据格式没有变过：会话库`sessions.db`的32个迁移、事件格式v22、Thread投影与
  来源证明22、配置文件`harnessix.product-config/v2`，以及各个状态库的当前存储版本。beta期间保持这个格式
  不变（ADR 0200）。0.10.0b1及以后版本写入的数据，升级后直接打开，不需要迁移。
- beta阶段不兼容更早版本（0.10.0b1之前的开发版本）留下的数据。当前版本不读取、不迁移、不导出这类数据，
  也不会改动或移走它们。
- 降级不在beta的支持范围内：旧版本可能读不懂新版本写入的内容。

## 2. 升级步骤

1. 在正在运行的`harnessix code`里按`Ctrl+Q`退出；`harnessix exec`等到结束。
2. 需要保险时，先做一份完整的停机备份：
   `harnessix state backup --state-directory <状态目录>/runtime --backup-directory <备份目录>`。
3. 升级安装包，例如`uv tool upgrade harnessix`或`pip install --upgrade harnessix`。
4. 重新运行`harnessix code`。启动前检查会核对配置、运行环境和状态目录里已有数据的格式。

## 3. 提示“状态目录里有旧版本写入的数据”

启动、`harnessix exec`、`harnessix data export`或`agent-server`报告`product_state_version_unsupported`时，
说明这个工作区的状态目录里有较早版本写入的数据。消息会写明是哪个库（例如`sessions.db`）。原数据没有被改动。

当前版本读不了这些数据，所以也导不出来。可以这样处理：

1. 需要保留会话时，安装写入这些数据的旧版本（例如`uv tool install harnessix==<旧版本>`），用它运行
   `harnessix data export <工作区> --output <导出文件>`。
2. 回到当前版本，运行启动说明里给出的清理命令，例如
   `harnessix data delete --workspace <工作区> --confirm <状态目录名>`（启动时用过`--state-directory`的话，
   命令里也带上它）。`data delete`只删除目录，不读取其中的数据，所以能清理当前版本读不了的目录。
3. 不想删除时，用`--state-directory`给当前版本指定另一个状态目录。

`harnessix code doctor`的`product_state_format`检查报告同一个问题；判定规则见
[变更设计](../changes/beta-drops-old-data-compatibility.md)第7节。

## 4. 其他提示

| 错误码 | 含义 | 处理 |
|---|---|---|
| `product_config_version_unsupported` | 配置文件由其他版本写入（包括早期开发版本的v1格式），格式不是`harnessix.product-config/v2` | 运行`harnessix code configure`重新生成；API Key在环境变量里，不受影响 |
| `product_backup_state_version_unsupported` | 要备份、验真或恢复的状态里有较早版本写入的数据 | 用写入它的旧版本处理，或者放弃这份备份 |
| `workspace_patch_recorded_by_old_version` | 要撤销的修改由0.10.0b40或更早的版本记录，当前版本无法复核 | 不能自动回滚；用`git diff`查看并手动还原。工作区文件没有被改动 |

## 5. 完整备份与恢复

`harnessix state backup`、`verify`、`restore`与`recover`在产品停止时复制并核验完整的状态目录（含Session密钥），
只接受当前格式的状态。用法与失败语义见[故障恢复](recovery.md)和[恢复设计](../changes/m09-r1-product-state-restore.md)。
恢复只把状态目录换回备份时的内容，不是程序版本的回退。

## 6. 相关文档

- [ADR 0200：beta阶段不兼容旧数据](../adr/0200-beta-drops-old-data-compatibility.md)
- [变更设计：旧数据预检、提示与兼容代码的分批删除](../changes/beta-drops-old-data-compatibility.md)
- [诊断手册](diagnostics.md)
- 0.10.0b1之前的升级做法与历史命令见[部署里程碑历史](../deployment-milestone-history.md)
