---
doc_type: change-design
status: current
version: 1
code_revision: b54f2975e21157f95702d9f97c5b9e9d4ed5a158
owners:
  - core
modules:
  - product_config
  - product_ui
related_adrs:
  - docs/adr/0127-host-stdio-mcp-with-per-server-trust.md
  - docs/adr/0128-host-command-approval-rules.md
related_tests:
  - tests/product_config/test_endpoint_probe.py
  - tests/product_config/test_migration_and_store.py
  - tests/product_config/test_mcp_product.py
  - tests/product_ui/test_approval_rules.py
  - tests/product_ui/test_data_cli.py
supersedes: []
---

# 产品命令的几处错误报告与状态目录规则

## 1. 文档摘要

重构会话补全文档时读代码发现、本次逐项复现并修复的五个可用性问题（B7–B11）：探测遇到非预期响应以异常退出、
v1配置报不出“需要迁移”、读不了的`mcp.json`被报成不是合法JSON、保存审批规则丢掉另一种Shell的规则、
`data list/delete`不认状态目录。都不改错误码合同、事件、Schema与配置格式。

## 2. 需求背景

| 项 | 0.10.0b63上的现象 | 复现方式 |
|---|---|---|
| B7 | `doctor --probe-model`在模型列表为数组、`data`为null、`id`不可哈希、`message`为null或整个回复为数组时抛`AttributeError`/`TypeError`退出 | 替换`_request`返回这些形状（本机沙箱禁止回环连接，起本地HTTP服务的旧测试在基线里就失败） |
| B8 | `config diagnose`读v1配置报`product_config_invalid`；其后的`product_config_migration_required`分支走不到 | `config_main(["diagnose", "--config", v1文件])` |
| B9 | 无读权限的`mcp.json`：`harnessix mcp list`输出“mcp.json 不是合法 JSON（或有重复字段）” | 已安装命令，`chmod 000`的文件；路径是目录时相同 |
| B10 | 同一`approval-rules.json`里PowerShell与POSIX的规则，任一边“以后不再询问”或`approvals --remove`后另一边的规则消失 | 先存PowerShell规则，再以POSIX `remember` |
| B11 | 设置`HARNESSIX_PRODUCT_STATE_DIRECTORY`后`data list`输出`[]`；`--state-directory`被拒绝（unrecognized arguments）；`delete`删不掉该目录 | 已安装命令，临时HOME与状态目录 |

## 3. 设计目标与非目标

- 目标：每个问题给出准确的结果或提示；用户按提示能自己处理。
- 非目标：不改错误码合同与Schema；不改`data delete`的确认流程（仍要输入确认口令、仍持有状态锁）；
  B11不允许删除不是Harnessix状态目录的路径。

## 4. 总体架构

改动分属`product_config`（`endpoint_probe`、`cli`、`server`、`mcp_config`、`mcp_status`）与`product_ui`
（`approval_rules`、`data_cli`），彼此独立，各自一个提交。

## 5. 接口设计与数据结构

- B7：两步探测的异常捕获加上`AttributeError`、`TypeError`，结果仍是该步`failed`、详情为异常类型名。
- B8：`config diagnose`与stdio Agent Server读取配置时`allow_legacy=True`，与启动预检相同。（2026-11-30起已被取代：配置v1与
  `allow_legacy`随[Beta删除兼容代码（第一批）](beta-compat-removal-batch-q.md)删除，三处对v1都报
  `product_config_version_unsupported`，见ADR 0200。）
- B9：读取与解析分开；读取的`OSError`报新的显示码`mcp_config_unreadable`（只在`mcp_status`内部映射为中文
  说明，`mcp list`、`code doctor`、会话启动显示文本，不进入任何JSON输出）。
- B10：`_entries`读出文件全部条目；`save_rules`只替换当前Shell的条目，其他条目原样保留，总数上限仍为200。
- B11：`list`、`delete`增加`--state-directory`；`given_state_directory`按`harnessix code`的规则取参数或环境变量；
  `is_state_directory`判断目录有`runtime`子目录与`state_owner_anchor`锁目录。`list`追加该目录一项（带
  `state_directory`）；`delete --workspace`按同一规则找目录，`--fingerprint`仍只指默认目录；默认目录以外的目标
  不是状态目录时报已有的`data_workspace_missing`。确认口令是目录名（默认目录下即指纹）。

## 6. 流程与数据流

B11删除：确定目标 → 默认目录以外先做状态目录判断 → 沿用`delete_workspace_state`：核对确认口令、持状态锁删除
锁目录以外的数据、释放锁后删除锁目录与目录本身。其余四项不涉及新流程。

## 7. 失败、恢复、取消与超时

- B7：探测失败照旧使doctor退出码为2。
- B11：状态锁被占用仍报`data_workspace_busy`；锁取不到报`data_delete_failed`，不删除任何内容。

## 8. 持久化与数据流程

B10改变`approval-rules.json`的写入内容（保留其他Shell的条目），格式不变；其余项不涉及持久化。

## 9. 安全与信任边界

B11把删除扩展到用户给出的目录，这是本次唯一扩大破坏性操作范围的地方。约束：必须是Harnessix状态目录
（`runtime`与状态锁目录都在），否则不删；必须输入目录名确认；仍持有状态锁，运行中的会话拒绝删除；符号链接
目录拒绝。`--fingerprint`保持只能指默认目录下的目录，环境变量不改变它。

## 10. 可观测与错误分类

没有新增错误码。B9新增的`mcp_config_unreadable`是`mcp_status`的显示码，与已有的`mcp_command_unreadable`同类。

## 11. 部署、兼容与回退

不需要迁移。逐个提交可单独回退。

## 12. 限制与风险

- B11的状态目录判断依赖`runtime`与状态锁目录；只创建过目录、产品从未在其中运行过时不列出也不删除，用户可手动删除。
- B7没有用真实端点复现非预期形状（本机沙箱禁止回环连接），由单元测试替换请求覆盖。

## 13. 验证

- 每项新增的测试在修复前失败、修复后通过：`test_unexpected_response_shapes_are_failed_probes_not_crashes`、
  `test_config_diagnose_on_a_v1_file_says_it_must_be_migrated`、`test_an_unreadable_config_is_not_reported_as_invalid_json`、
  `test_saving_rules_keeps_the_rules_of_the_other_shell`，以及`test_data_cli.py`里三条状态目录用例。
- 已安装命令实测：B9修复后`mcp list`显示“mcp.json 无法读取（请检查文件权限，以及它是不是普通文件）”；
  B11修复后`data list`列出用产品创建的自定义状态目录，`data delete`经环境变量删除它，给出项目目录时报
  `data_workspace_missing`且不删除。

## 14. 源码与测试映射

| 项 | 源码 | 测试 |
|---|---|---|
| B7 | `src/harnessix/product_config/endpoint_probe.py` | `tests/product_config/test_endpoint_probe.py` |
| B8 | `src/harnessix/product_config/cli.py`、`server.py` | `tests/product_config/test_migration_and_store.py` |
| B9 | `src/harnessix/product_config/mcp_config.py`、`mcp_status.py` | `tests/product_config/test_mcp_product.py` |
| B10 | `src/harnessix/product_ui/approval_rules.py` | `tests/product_ui/test_approval_rules.py` |
| B11 | `src/harnessix/product_ui/data_cli.py` | `tests/product_ui/test_data_cli.py` |
