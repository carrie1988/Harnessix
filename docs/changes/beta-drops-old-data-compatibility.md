---
doc_type: change-design
status: reviewing
version: 1
code_revision: 7a9386e0d58a238d1bfbae6bcc8ff62ea7d57e1e
owners:
  - core
modules:
  - product_config
  - product_ui
  - session
  - delivery
  - trusted_actions
related_adrs:
  - docs/adr/0200-beta-drops-old-data-compatibility.md
  - docs/adr/0141-newline-aware-exact-edits.md
  - docs/adr/0194-one-entry-point-for-sqlite-connections.md
related_tests:
  - tests/product_config/test_old_state_format.py
  - tests/product_ui/test_old_state_messages.py
  - tests/delivery/test_old_version_edit_transactions.py
  - tests/product_config/test_old_version_patch_rollback.py
  - tests/unit/test_sqlite_database.py
supersedes: []
---

# beta阶段不兼容旧数据：旧数据预检、提示与兼容代码的分批删除

## 1. 文档摘要

产品负责人2026-11-30决定：beta阶段不考虑旧数据的兼容性，只为兼容而存在、新版本已经不走的代码逻辑与配置
全部删除。本设计描述整个删除计划：

- 第1批（本次实现）：只读的旧数据预检、各入口的用户提示、停机备份只接受当前版本、配置版本提示、0.10.0b40及
  更早记录的edit事务的“不能回滚”提示。兼容读取代码全部保留。
- 第2–7批（之后实现）：按第14节的顺序删除兼容读取、历史合同、冻结Schema、测试夹具与文档。

决策见ADR 0200。

## 2. 需求背景

首个公开版本0.10.0b1起，产品写出的格式没有变过（事件v22、投影与Seal 22、32个Session迁移、配置v2）。
仓库里的兼容代码绝大多数服务于b1之前的开发数据或已删除功能留下的记录，盘点约8,000行源码、11,000行测试与
夹具、72个冻结Schema文件、约1,000行文档。唯一涉及公开版本的是ADR 0141之前（b1–b40）的edit语义复核（B5）。

直接删除兼容读取会让旧数据落到各种含糊的错误上：`publication_history_unproven`、`execution_store_corrupt`、
`delivery_store_corrupt`、`artifact_corrupt`，或在启动恢复扫描里崩溃。用户会以为数据坏了。因此先落检测与提示，
再删读取代码。

负责人的决定（2026-11-30）：

1. 当前格式保持不变：事件v22、投影与Seal 22、32个Session迁移、各Store当前存储版本；不压缩、不重新编号。
2. 不支持的旧数据：只读预检，以明确消息拒绝，绝不移动或修改用户文件。消息告诉用户这是旧版本的数据、当前
   版本不能读取或导出它，请用原版本`harnessix data export`导出、再用`harnessix data delete`清理，或者改用
   另一个状态目录。

## 3. 设计目标与非目标

目标：

- 在任何Store打开、任何启动恢复扫描读取之前识别旧数据（启动恢复会经`action_recovery.py`加载全部Route，
  停机备份会加载全部计划与事件）；
- 每条规则只依据存储版本、迁移集合和记录里的版本标记，不依赖后续批次要删除的读取器；
- 当前格式的状态目录启动代价可以忽略；
- 各入口（`code`、`exec`、`agent-server`、`data`、`doctor`、`state`）给出一致、可照做的说明；
- 原数据逐字节不变，`harnessix data delete`照样能清理当前版本读不了的目录。

非目标：

- 不读取、迁移或导出旧数据；不自动改名归档；
- 不压缩迁移、不改当前格式的任何字段或版本号；
- 不识别比当前更新的版本（仍由各Store的`schema_too_new`、`*_store_version`拒绝）；
- 不在启动时逐条扫描全部事件的版本与内容类型（第7节说明理由）。

## 4. 总体架构

```mermaid
flowchart TB
    subgraph Before[变更前]
        B1[启动] --> B2[打开各Store]
        B2 --> B3[启动恢复扫描<br/>加载全部Route与计划]
        B3 --> B4[兼容读取器读旧格式]
        B4 -. 删除读取器后 .-> B5[损坏、未证明或崩溃]
    end
    subgraph After[变更后]
        A1[启动] --> A2[只读旧数据预检<br/>product_config/state_format]
        A2 -->|当前格式| A3[打开各Store]
        A3 --> A4[启动恢复扫描]
        A2 -->|旧格式| A5[product_state_version_unsupported<br/>导出与清理的说明]
    end
```

组件：

| 组件 | 职责 |
|---|---|
| `session/migration_catalog.py` | 当前格式的迁移清单与摘要、当前事件与投影版本；`_apply_migrations`与预检共用 |
| `sqlite_database.inspection_database` | 只读打开状态库，库旁没有WAL辅助文件时以`immutable=1`打开，不创建任何文件 |
| `product_config/state_format/` | 旧数据判定规则（`session_store`、`action_stores`）与入口（`inspection`） |
| `product_config/preflight/state_format.py` | 把判定登记为预检项`product_state_format` |
| `product_config/server.py` | `agent-server`取得状态目录独占锁后、打开Store之前调用`require_current_state_format` |
| `product_ui/data_cli.py` | `data export/diagnostics`启动服务端之前调用同一检查 |
| `product_ui/startup_failure.py`、`preflight_text.py` | 说明文字与该工作区的完整清理命令 |
| `state_backup/validation.py` | 备份、验真与恢复只接受当前版本，旧版本给专门错误码 |
| `product_config/codec.py` | 配置的其他版本报`product_config_version_unsupported` |
| `delivery/trusted_action.py`等 | B5：旧版本记录、复核不通过的edit事务给出明确结论 |

## 5. 接口设计

- `find_old_state_format(directory, *, interrupt=None) -> OldStateFormat | None`：只读检查状态目录，返回第一个
  由旧版本写成的Store（`store`为相对路径，`reason`为判定依据）。
- `require_current_state_format(directory)`：命中时抛出`product_state_version_unsupported`。
- `old_state_error(finding)`、`old_backup_error(finding)`：构造两个错误；消息一行、不超过300个字符，以便
  服务端写在stderr最后一行后客户端原样采用。
- `ProductPreflightRequest.store_directory`：用户入口传状态目录下的`runtime`；`agent-server`不传。
- `startup_failure_text(report, config, *, cleanup_command=None)`与`data_delete_command(workspace, state_directory,
  *, explicit_state_directory)`：启动说明附上可直接复制的清理命令（Windows按`list2cmdline`、其他平台按
  `shlex.join`加引号）。
- `inspection_database(path)`：只读连接，见第9节。

## 6. 数据结构与领域契约

不新增或修改任何持久化合同与Schema（`spec/`不变）。新增的公开错误码：

| 错误码 | 出现位置 | 含义 |
|---|---|---|
| `product_state_version_unsupported` | 启动、`agent-server`、`data export/diagnostics`、预检项`product_state_format` | 状态目录里有旧版本写下的数据 |
| `product_backup_state_version_unsupported` | `harnessix state backup/verify/restore` | 备份或待恢复的状态里有旧版本写下的数据 |
| `product_config_version_unsupported` | 预检、`config diagnose`、启动重载 | 配置的`spec_version`是产品配置的其他版本 |
| `workspace_patch_recorded_by_old_version` | 回滚的规划上下文、补丁执行与对账 | 0.10.0b40及更早记录的edit事务，当前语义复核不通过 |

预检新增检查项`product_state_format`（类别`state`、必需）：通过时原因码`product_state_format_current`；
失败时`product_state_version_unsupported`，修复标识`export_and_delete_old_state`。配置版本失败使用新修复标识
`regenerate_config`。

## 7. 流程与数据流：判定规则

| Store | 旧格式 | 读取量 |
|---|---|---|
| `sessions.db` | 已应用的迁移不是当前的完整32个（真子集或摘要不同；含更高版本的不算） | 至多32行 |
| `sessions.db` | 签名检查点里的投影版本低于22，或检查点没有这个字段 | 每个Thread一份检查点（不到4 KiB） |
| `sessions.db` | 某个Thread的序号1事件`schema_version`低于22 | 每个Thread按主键取一个事件 |
| `sessions.db` | `agent_artifacts.purpose`为`process_output`、`batch_plan`、`batch_effect` | 一个覆盖索引 |
| `action-audit.db` | 存储版本"1" | 一行 |
| `execution-plans.db` | 第1版执行计划（`harnessix.execution-plan/v1`） | 每行一次JSON字段提取 |
| `workspace-transactions/transactions.db` | 存储版本"1"；`record/v1`内联记录、`stored-record/v2`壳、装领域v3的`stored-record/v4`壳（当前记录与事件两张表） | 每行至多三次JSON字段提取 |
| `process-owner/process-leases.db` | 存储版本"1" | 一行 |

取舍：

- 投影版本从检查点读，不读`agent_threads.projection_version`：那一列排在投影原文之后，SQLite要越过每个投影的
  原文才能读到，大库上慢一个数量级；检查点与投影行的版本在读取时逐一核对。
- 不在启动时逐条扫描全部事件：一个Thread的事件版本只随升级升高，首个事件版本最低；中间夹着的旧事件与只在旧事件
  里出现的内容类型（盘点中的第8、9条）只可能出现在b1之前的开发库里。停机备份不在乎耗时，逐行核对全部事件与
  投影版本。
- 不检查的项：从未被任何版本写过的形状（无标签计划，A1）——它们出现时是损坏而不是旧数据；在途Route的执行器
  已不存在（由`product_action_recovery_binding_unavailable`报告，配置变化也会导致，不能断定是旧数据）。
- 不在本批检查的项：`product-config.db`里≤0.10.0b13的Windows PowerShell参数快照（P3）与配置审计字段（P1b），
  留给删除它们的批次。

时序（正常与失败）：

```mermaid
sequenceDiagram
    participant U as 用户
    participant C as harnessix code / exec
    participant P as 启动预检
    participant F as state_format
    participant S as agent-server
    U->>C: 启动
    C->>P: run_product_preflight(store_directory=runtime)
    P->>F: find_old_state_format(runtime)
    alt 当前格式
        F-->>P: None
        P-->>C: ready
        C->>S: 启动子进程
        S->>S: 取得状态目录独占锁
        S->>F: require_current_state_format(state_root)
        F-->>S: 通过
        S->>S: 打开Store、启动恢复扫描、开放协议
    else 旧格式
        F-->>P: OldStateFormat(store, reason)
        P-->>C: product_state_format失败
        C-->>U: 说明 + 清理命令，退出码2，原数据不动
    end
```

```mermaid
sequenceDiagram
    participant U as 用户
    participant D as harnessix data export
    participant F as state_format
    participant X as harnessix data delete
    U->>D: export
    D->>D: 状态锁未被占用
    D->>F: require_current_state_format(runtime)
    F-->>D: product_state_version_unsupported
    D-->>U: JSON {code, message}，不启动服务端
    U->>X: delete --workspace ... --confirm ...
    X->>X: 持锁删除锁目录以外的全部内容，再删目录
    X-->>U: {"deleted": 目录名}
```

## 8. 失败、恢复、取消与超时

- 检查本身只读；打开或查询时的任何`sqlite3.Error`（库损坏、被锁、被中断）都视为“不能断定是旧数据”，交给
  Store自己打开时报出确切错误，不会把损坏报成旧数据。
- 预检项出现意外异常记为`product_internal_failure`（必需项失败，没有修复标识）。
- 停机备份把`MaintenanceIOControl.interrupt`装成SQLite进度回调，检查受备份期限与取消约束；被中断后
  `control.checkpoint()`给出确切的超时或取消错误。
- B5：旧版本记录的edit事务在执行时以`failed`结束（此时没有取得租约、没有写文件）；对账以
  `manual_intervention`结算，启动恢复不会因“仍有未知效果”拒绝启动；回滚的规划上下文以固定消息“不能回滚”
  结束这一轮。判定依据是事务创建时间早于0.10.0b41的发布时间（2026-11-14T15:58:11Z，标签时间），且edit成员按
  当前语义复核不通过；发布时间之后创建的事务复核不通过时仍是原来的错误。

## 9. 持久化与事务

- 不写任何库。`inspection_database`在库旁没有`-wal`与`-shm`时以`immutable=1`打开，SQLite不加锁、不创建辅助
  文件；已有辅助文件时以`mode=ro`打开，能看到WAL里已提交的内容，可能更新已有的`-shm`共享内存索引，库文件与
  `-wal`的内容不变。`readonly_database`（停机备份使用）打开关闭的WAL库会留下两个辅助文件，所以预检不用它。
- `agent-server`在持有状态目录独占锁之后检查，没有其他当前版本的写入者；用户入口的预检不持锁，与另一进程的
  写入并发时，`immutable`读取在极短窗口内可能读到不一致的页，结果只会是“无法断定”或误判；误判时服务端在持锁
  之后的检查给出最终结论。
- 迁移清单由`migration_catalog.session_migrations()`统一读取；`_apply_migrations`改用它，行为不变。

## 10. 安全与信任边界

- 判定只读版本标记，不解析会话正文、不验证或签发来源证明、不需要Session密钥。
- 错误消息只含Store的相对路径与固定的判定依据，不含用户内容、绝对路径或异常原文；清理命令只出现在本机终端的
  启动说明里。
- `data delete`的确认口令与持锁规则不变；删除不读取数据，因此能清理当前版本读不了的目录。

## 11. 可观测与错误分类

- `harnessix code doctor`与`data diagnostics`的报告列出`product_state_format`检查；诊断信息里会话读取失败记为
  `threads_error: product_state_version_unsupported`。
- 新错误码登记在[诊断手册](../operations/diagnostics.md)与[配置说明](../operations/configuration.md)；B5的码登记在
  Trusted Action的公开码表（补丁的执行、对账与回滚的规划上下文）与F1任务失败帮助。

## 12. 测试与验证

| 测试 | 证明 |
|---|---|
| `tests/product_config/test_old_state_format.py` | 13种旧格式（每条规则至少一个夹具）被识别，产品启动以`product_state_version_unsupported`拒绝，消息点名Store、导出与清理办法、一行不超过300字符，状态目录逐字节不变；当前格式通过并能再次打开；更新的版本与损坏的库不报成旧数据；预检项；备份的专门错误码；配置的其他版本 |
| `tests/product_ui/test_old_state_messages.py` | `code`与`exec`的说明与完整清理命令、不启动界面或服务端；`data export`的JSON错误；`data diagnostics`两部分都点名；`data delete`清理旧目录 |
| `tests/delivery/test_old_version_edit_transactions.py` | 模拟兼容读取删除后：加载报错误码、执行为`failed`、对账为`manual_intervention`；发布时间之后的事务保持原错误 |
| `tests/product_config/test_old_version_patch_rollback.py` | 同一模拟下，回滚这一轮以“不能回滚”的固定消息结束，文件不变；对照组保持修改前的`trusted_action_context_failed` |
| `tests/unit/test_sqlite_database.py` | `inspection_database`不创建辅助文件、能读WAL里已提交的内容 |
| `tests/product_config/test_startup_failure.py` | 旧数据说明的文字与清理命令；清理命令按平台加引号 |
| `tests/product_config/test_rejection_backup_versions.py` | 备份只接受完整的32个迁移；30/31个迁移与v20记录的备份以旧数据错误拒绝 |

启动代价（macOS，Apple Silicon，Python 3.13，`find_old_state_format`整体耗时）在两个合成的状态目录上测量：

| 状态目录 | 规模 | 文件已在系统缓存中 | 进程首次读取 |
|---|---|---|---|
| 常见 | `sessions.db` 17.6 MiB（30个Thread、各200个事件），500条Route与执行计划，300笔事务与1,200条事件 | 约5 ms | 约35 ms |
| 很重 | `sessions.db` 601 MiB（300个Thread、各400个事件与200 KiB投影，3,000个Artifact），5,000条Route与执行计划，3,000笔事务与12,000条事件 | 约33 ms | 约0.3 s |

很重的目录上首次读取的时间主要花在执行计划与事务记录的JSON字段提取，以及`sessions.db`的首次页读取；
启动恢复扫描本身就要完整解析同一批Route、计划与全部会话投影。

## 13. 源码与测试映射

| 源码 | 测试 |
|---|---|
| [`state_format/inspection.py`](../../src/harnessix/product_config/state_format/inspection.py)、[`session_store.py`](../../src/harnessix/product_config/state_format/session_store.py)、[`action_stores.py`](../../src/harnessix/product_config/state_format/action_stores.py) | `test_old_state_format.py` |
| [`preflight/state_format.py`](../../src/harnessix/product_config/preflight/state_format.py)、[`preflight/runner.py`](../../src/harnessix/product_config/preflight/runner.py) | `test_old_state_format.py`、`test_old_state_messages.py` |
| [`server.py`](../../src/harnessix/product_config/server.py)`_require_owned_current_state` | `test_old_state_format.py` |
| [`state_backup/validation.py`](../../src/harnessix/product_config/state_backup/validation.py) | `test_old_state_format.py`、`test_rejection_backup_versions.py` |
| [`codec.py`](../../src/harnessix/product_config/codec.py)、[`preflight/configuration.py`](../../src/harnessix/product_config/preflight/configuration.py) | `test_old_state_format.py` |
| [`product_ui/startup_failure.py`](../../src/harnessix/product_ui/startup_failure.py)、[`preflight_text.py`](../../src/harnessix/product_ui/preflight_text.py)、[`cli.py`](../../src/harnessix/product_ui/cli.py)、[`data_cli.py`](../../src/harnessix/product_ui/data_cli.py)、[`exec_cli.py`](../../src/harnessix/exec_cli.py) | `test_old_state_messages.py` |
| [`session/migration_catalog.py`](../../src/harnessix/session/migration_catalog.py)、[`sqlite_database.py`](../../src/harnessix/sqlite_database.py) | `tests/session`、`tests/unit/test_sqlite_database.py` |
| [`delivery/trusted_action.py`](../../src/harnessix/delivery/trusted_action.py)、[`transaction_action_executor.py`](../../src/harnessix/delivery/transaction_action_executor.py)、[`workspace_patch_errors.py`](../../src/harnessix/delivery/workspace_patch_errors.py)、[`trusted_actions/public_errors.py`](../../src/harnessix/trusted_actions/public_errors.py)、[`public_outcomes.py`](../../src/harnessix/trusted_actions/public_outcomes.py)、[`product_ui/error_help.py`](../../src/harnessix/product_ui/error_help.py) | `test_old_version_edit_transactions.py`、`test_old_version_patch_rollback.py`、`tests/product_ui/test_error_help_f1.py` |

## 14. 部署、兼容与回退：分批删除计划

| 批次 | 内容（盘点编号） | 删除前必须已有的提示 |
|---|---|---|
| 1（本次） | 预检、提示、备份只接受当前版本、配置版本提示、B5提示 | — |
| 2 | 存储与计划的旧版本接纳：A1、A2、B1、B2、B4、B6、C11（部分迁移集合原地升级改为拒绝）、P5；已完成（见下） | 审计库"1"、事务库"1"与旧形状、迁移真子集 |
| 3 | 事件v1–v21兼容层、投影1–21、Seal 20–21的范围与缺省值（C1、C2、C8、C9）与对应spec；已完成（见下） | 首个事件与检查点的版本规则 |
| 4 | 已删除功能的历史合同：C4、C5、C6、C10、受管副本Patch、旧Process审批链、`process_output`（跨thread、patches、processes、artifacts、protocol、product_ui同步）；已完成（见下） | 历史Artifact用途规则；读取路径对旧内容类型的确切错误 |
| 5 | 配置v1与`config migrate`（P1）、旧Action Plane归档（P6/R2）、协议旧通知解码、HostSandboxProbe v1（S1）；另一工作线并行进行，已完成（见下） | `product_config_version_unsupported` |
| 6 | 事务领域v1/v3代际（B3，单独一轮）、Process输出v1–v3（C1 actions区）、Execution Plan v1（A3）、`legacy_projection`（A4）、B5的旧语义复核；已完成（见下） | 执行计划v1、事务旧壳、`workspace_patch_recorded_by_old_version` |
| 7 | 仓库层：升级探针、0.1.0升级验收、`generate_specs`严格模式、测试夹具、文档改写；仓库外正式验收的升级标记同步；除仓库外的同步外已完成（见下） | — |

第5批与第7批中的升级探针（R1）、0.1.0升级验收（R3）已由另一工作线的[第一批独立删除](beta-compat-removal-batch-q.md)
完成，它还删除了不依赖旧数据提示的条目（配置按字面生效P2a/P2b、旧PowerShell参数P3、协议1.0冻结Schema C3、Git交付残留U3、
无调用方的宿主回滚API U4、重复的安装Extra K7/C6、测试旧模块名别名T3/K8等），2026-11-30在本批之后合入。合入后配置v1不再
迁移，与产品配置的其他版本一样报`product_config_version_unsupported`，`allow_legacy`参数随之删除。

第2批的A1、A2、B1、B2、B4、B6与第6批除B3外的各项（A3、A4、B5、C1 actions区）由actions区的核心删除完成，2026-11-30
在第一批独立删除之后合入：Route计划与执行计划只按`spec_version`读取，审计库与事务库不再接受"1"，Execution Plan v1、
`legacy_projection`、Patch输出v1解码、B5的旧语义复核与Process公开输出v1–v3删除。`verify_execution_plan_v2`已由第一批
（U4）删除，合入后Planner不再提供整体复核计划的函数，执行前复核由各消费方完成。

B3与P5由最后一轮兼容删除完成：删除第1版事务规划器（第1代快照）、只由它产生的保留权限Plan/Record v3、装领域
v1的`stored-record/v2`壳与v4壳里的领域v3，以及5个冻结Schema；`stored-record/v4`只装领域v4，它的Schema
里`domain_spec_version`随之收窄。当前写入的是Plan/Record v2（壳v3）与保留权限的v4（壳v4），存储版本
"2"/"3"/"4"都由当前版本写入，照常接受：产品Router自`d7e8668a`（2026-10-06，早于0.10.0b1）起总是提供父目录历史
端口，b1–b63的补丁与回滚都经第2版规划器规划。停机备份的记录形状检查随之打开（此前只在启动预检里检查，规则见
第7节）；P5里备份对30、31个迁移集合与事务库"1"的接纳已在第1批删除，本轮只清理仍说接受它们的文档。测试夹具改用
当前规划器，测试里的Router、执行计划库与审计库按产品装配接上父目录历史端口。

第2批的C11、第3批与第4批的会话侧由会话侧的核心删除完成，2026-11-30在actions区之后合入：只应用了一部分迁移的
`sessions.db`不再原地升级（Store报`schema_too_old`），事件v1–v21、投影1–21与Seal 20–21的兼容删除（投影低于22报
`projection_too_old`），连同39份冻结的历史Schema（`agent-event-v1`–`v21`、`agent-thread-v1`–`v21`、`thread-fork-v1`）；
受管副本Patch的审批与效果、旧Process审批与状态观察、`WAITING_ACTION`、早期Compaction摘要条目、公开Item
`process_action_state`与`context_compaction`、`approval_type=patch`以及第一版Fork快照删除。artifacts对历史
`process_output`与整组Patch的读取分支、它们引用的Thread历史类型（构造即拒绝）与patches、processes里的历史合同
留给后续批次。

第4批的artifacts侧与第7批的`generate_specs`严格模式由最后一批删除完成（C1）：
- artifacts不再读取`process_output`、`batch_plan`、`batch_effect`三种用途（引用证明、正文校验与模型历史用途），
  `ArtifactPublicationSeal.artifact_purpose`只剩`tool_result`、`action_review`、`action_output`；Thread里为它们保留的
  `PatchBatchApprovalRequestContent`、`ProcessApprovalRequestContent`、`PatchBatchEffect`、`ProcessActionEffect`与
  `ToolResultContent.patch_batch`、`process`字段，domain里只剩它们使用的`ActionStatus`与转移图，processes的
  `bridge_contracts`、`test_contracts`、`output_artifact`，patches的六个受管副本合同模块与单文件准备入口
  （`prepare_patch`等）全部删除，连同17份Schema。当前格式不变：用删除前的源码生成的状态目录，在删除前后逐行
  重新序列化事件、投影与Artifact Seal，字节、`thread_sha256`与MAC输入逐字相同，删除后的源码能完整导出它。
- `scripts/generate_specs.py --check`遇到`spec/`里生成器不产出的文件即失败；删除7份只描述旧数据的Schema
  （`provider-event-v1`–`v3`、`grep-input-v1`、`grep-output-v1`、`archived-grep-output-v1`、`artifact-policy-v1`）。
  `context-inspection-v2`是单个动态来源时仍会写出的当前格式，改由生成器产出（字节不变）。
- 迁移文件里`agent_artifacts.purpose`的CHECK约束不变（迁移冻结）；含历史用途的行仍由启动前的旧数据检查拒绝。

兼容性：b1–b63写下的当前格式数据升级后照常可用；只有b1之前的开发数据与（B5删除之后）b1–b40里CRLF文件的单行锚点
edit的回滚受影响。回退：本批不写任何数据，回到上一版本不需要额外步骤。

## 15. 风险与取舍

- B5按创建时间判定：b40用户在b41发布之后仍用旧版本创建的事务不会被识别为“旧版本记录”，读取兼容删除后这类
  事务回滚时报的是原来的错误；接受这一风险，因为没有其他可靠的标记，且只影响CRLF文件的单行锚点edit。
- 用户入口的预检不持锁，与写入并发时可能误判（第9节）；服务端持锁后的检查是最终结论。
- `harnessix code`的终端界面在预检通过后才打开；只有在预检与服务端检查之间数据被换成旧格式时，界面状态栏才会
  显示服务端的原因（错误码`server_closed`附带消息），F1帮助仍是连接类条目。
- 当前格式冻结后，以后改变写入格式必须同时扩展本设计的检测规则。
