---
doc_type: adr
status: reviewing
version: 1
code_revision: 7a9386e0d58a238d1bfbae6bcc8ff62ea7d57e1e
owners: [core]
modules: [product_config, product_ui, session, delivery, trusted_actions]
related_adrs:
  - docs/adr/0141-newline-aware-exact-edits.md
  - docs/adr/0194-one-entry-point-for-sqlite-connections.md
  - docs/adr/0195-product-config-clusters-become-sub-packages.md
related_tests:
  - tests/product_config/test_old_state_format.py
  - tests/product_ui/test_old_state_messages.py
  - tests/delivery/test_old_version_edit_transactions.py
  - tests/product_config/test_old_version_patch_rollback.py
supersedes: []
---

# ADR 0200 beta阶段不兼容旧数据：当前格式冻结，旧数据只读拒绝并给出处理办法

- 状态：评审中
- 日期：2026-11-30
- 修订：产品负责人决定beta阶段删除只为兼容旧数据而存在的代码与配置；当前格式保持不变；旧格式的数据在任何
  读取之前只读识别，拒绝并告诉用户用原版本导出、再清理

## 背景

首个公开版本0.10.0b1（2026-11-10）起，产品写出的格式没有变过：事件格式v22、Thread投影与来源证明的版本22、
`sessions.db`的32个迁移、配置v2，各Store的当前存储版本也都在b1之前定型。仓库里仍有大量只为读取更早格式而
存在的代码：事件v1–v21、投影1–21、部分迁移集合的原地升级、无标签计划、旧事务壳、旧Process输出与审批链、
配置v1与`config migrate`等（盘点约8,000行源码、11,000行测试、72个冻结Schema）。这些格式几乎都只出现在
b1之前的开发数据里；唯一涉及公开版本的是0.10.0b1–b40记录的、在ADR 0141之前语义下的edit事务。

产品负责人2026-11-30的决定：当前只是产品beta阶段，不需要考虑旧数据的兼容性；只为兼容而存在、新版本已经不走的
代码逻辑与配置全部删除。删除之后，旧数据不能让产品崩溃，也不能被报成“数据损坏”。

## 候选方案

1. **保留兼容读取。** 不采纳：违背负责人决定；兼容代码占用评审与测试成本，却只服务开发数据。
2. **压缩迁移、重新编号版本，把现有数据全部判为旧数据。** 不采纳：b1–b63用户的数据都是当前格式，压缩会让
   所有现有用户升级后都要清理状态，而换来的只是Schema少几个历史细节。
3. **检测到旧数据时自动改名归档、重新开始。** 不采纳：用户不知情时会“丢”掉会话，自动改名本身又是新代码。
4. **冻结当前格式，旧数据只读拒绝并给出可照做的处理办法（本决策）。**

## 决策

1. **当前格式不变。** 事件v22、投影与Seal 22、32个Session迁移及其文件、各Store当前写入的存储版本（含按需前移的
   审计库"2"/"3"、执行计划库"1"/"2"、事务库"2"/"3"/"4"）、配置v2都保持原样，不压缩、不重新编号。
2. **旧数据只读拒绝。** 在任何Store打开、任何启动恢复扫描读取之前，按存储版本、迁移集合和记录里的版本标记
   只读判断状态目录是否含旧版本写下的数据；规则不依赖各Store读取旧格式的代码，那些代码删除后检测照样成立。
   命中时拒绝，原数据一个字节都不改，不移动、不删除。
3. **一个错误码族，一种处理办法。**
   - 状态目录：`product_state_version_unsupported`，消息写明哪个Store与判定依据；
   - 停机备份、验真与恢复：`product_backup_state_version_unsupported`，备份只接受当前版本；
   - 配置文件：`product_config_version_unsupported`（`spec_version`是产品配置的其他版本，包括早期开发版本的v1：
     v1不再迁移，`harnessix config migrate`随兼容代码删除），建议重新运行`harnessix code configure`；
   - ADR 0141之前（0.10.0b40及更早）记录、当前语义复核不通过的edit事务：
     `workspace_patch_recorded_by_old_version`，回滚说“不能回滚”，执行结束为未执行，恢复对账结算为需要人工
     处理，不阻塞启动。
   给用户的处理办法：这是较早版本写下的数据，当前版本不能读取，也不能导出（`harnessix data export`要经当前
   版本的服务端读取）；需要保留时用写入它的版本运行`harnessix data export`导出，再用`harnessix data delete`
   清理（删除不读取数据），或改用另一个状态目录。
4. **各入口一致。** `harnessix code`与`harnessix exec`在启动预检里给出说明与该工作区的完整清理命令；
   `agent-server`在取得状态目录独占锁之后检查，以一行JSON报告；`harnessix data export/diagnostics`在启动服务端
   之前检查，以JSON报告；`harnessix code doctor`列出这项检查。
5. **检查的代价。** 启动只读迁移集合、每个Thread的首个事件与签名检查点、一个覆盖索引，以及Action相关Store的
   存储版本与记录标记，不逐条解析全部事件；停机备份逐行核对全部事件与投影版本。
6. **分批删除。** 本决策的检测与提示先落地，兼容读取按变更设计里的顺序分批删除；每批删除前确认对应的旧数据
   已有明确提示。

## 后果

- 正面：旧数据得到可照做的说明，而不是崩溃、`publication_history_unproven`或“账本损坏”；兼容代码可以放心删除；
  b1–b63用户的当前格式数据升级后照常可用。
- 负面：0.10.0b1–b40里对CRLF文件做的单行锚点edit，在读取兼容删除之后不能再回滚（工作区文件不受影响）；
  b1之前的开发数据只能用写入它的版本导出。
- 以后再改变写入格式时，旧格式不再保留读取代码：需要同时扩展本决策的检测规则，并在发布页写明。

## 验证

- `tests/product_config/test_old_state_format.py`：13种旧格式各一个夹具，产品启动以`product_state_version_unsupported`
  拒绝且状态目录逐字节不变；当前格式通过并能再次打开；更新的版本不报成旧数据；预检、备份与配置版本的提示。
- `tests/product_ui/test_old_state_messages.py`：`code`、`exec`的说明与清理命令，`data export/diagnostics`的
  JSON错误，`data delete`清理当前版本读不了的目录。
- `tests/delivery/test_old_version_edit_transactions.py`、`tests/product_config/test_old_version_patch_rollback.py`：
  模拟兼容读取删除后，旧版本edit事务的加载、执行、对账与回滚给出明确结论。
- 详细设计与分批计划见[变更设计](../changes/beta-drops-old-data-compatibility.md)。
