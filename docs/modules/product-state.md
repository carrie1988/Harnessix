---
doc_type: module-design
status: current
version: 2
code_revision: be6656ab699143fef4acae6e21e502d8730be506
owners:
  - core
modules:
  - product_state
related_adrs:
  - docs/adr/0203-product-config-splits-into-four-packages.md
  - docs/adr/0200-beta-drops-old-data-compatibility.md
  - docs/adr/0195-product-config-clusters-become-sub-packages.md
related_tests:
  - tests/product_state/test_product_state_owner.py
  - tests/product_state/test_product_state_owner_windows.py
  - tests/product_state/test_session_key.py
  - tests/product_state/test_session_key_acl_binding.py
  - tests/product_state/test_session_key_dpapi.py
  - tests/product_state/test_session_key_windows.py
  - tests/product_state/test_managed_session_root.py
  - tests/product_state/test_old_state_format.py
  - tests/product_state/test_product_state_backup.py
  - tests/product_state/test_product_state_restore.py
  - tests/product_state/test_rejection_backup_versions.py
  - tests/product_state/test_workspace_reference_backup.py
  - tests/product_state/test_state_backup_parent_closure.py
  - tests/product_state/test_product_backup_files_windows.py
  - tests/product_state/test_state_database_flush_contracts.py
  - tests/product_state/test_state_fixture_readiness.py
  - tests/product_state/test_state_metadata_listing_contracts.py
  - tests/product_state/test_state_windows_file_contracts.py
  - tests/product_state/test_state_windows_parent_contracts.py
  - tests/product_state/test_state_windows_publication_contracts.py
  - tests/product_state/test_windows_backup_diagnostics.py
  - tests/product_state/test_windows_metadata_contracts.py
  - tests/governance/test_vocabulary_layer.py
supersedes: []
---

# Product State模块设计

> **来源说明**：本包由`harnessix.product_config`按职责拆出
> （[ADR 0203](../adr/0203-product-config-splits-into-four-packages.md)，
> [变更设计](../changes/refactor-product-config-split.md)）。第1～12节按拆包后的包边界编写；第13节的专题设计与
> 第14节的增量记录原样移自[Product Config模块设计](product-config.md)，只调整了标题层级，描述的行为没有变化。
> 测试仍在`tests/product_config/`目录下。

## 1. 模块摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/product_state`](../../src/harnessix/product_state/) |
| 职责 | 产品状态目录的运维：整个状态目录的独占锁（Owner）；Session签名密钥的按平台保管，以及用它打开Session的来源认证Binding；只读判断状态目录里的数据是不是由当前格式写成；产品停止时的完整备份与只读验真；用一份已验真的备份整体替换状态目录，中断后可继续或回退 |
| 非职责 | 不读写用户配置（见[Product Config](product-config.md)）；不装配、不执行Action（见[Product Actions](product-actions.md)）；不启动Agent与stdio服务（见[Product Runtime](product-runtime.md)）；不定义各Store自己的表结构与读写规则（见Session、Artifacts、Trusted Actions、Delivery、Processes各模块设计） |
| 使用者 | `product_runtime`（启动时持锁、打开Session密钥Binding、旧数据预检）、`product_actions`（Action Runtime借用Owner）、`product_ui`（`harnessix data`与旧数据提示）、根命令行`harnessix state`、评测包发布（`packages/harnessix-evals`） |
| 依赖 | 四个产品包里只导入`product_config`（私有目录创建、产品配置库的只读核验、命令行JSON输出）；其余是`domain`、`session`、`artifacts`、`thread`、`trusted_actions`、`delivery`、`execution`、`processes`、`workspace`、`sqlite_database`与`file_lock`，实测边登记在可读性策略的`approved_package_dependencies` |
| 持久化 | 不拥有业务Store。本包自己写入的只有：状态目录旁锚点目录里的锁文件、备份回执与恢复Journal，状态目录里的Session密钥文件，以及备份目录本身 |
| 命令行 | `harnessix state backup`、`verify`、`restore`、`recover`，入口是[`state_backup/cli.py`](../../src/harnessix/product_state/state_backup/cli.py)的`state_main` |

## 2. 需求背景

状态目录的锁、密钥、备份、恢复与旧数据预检原先和配置合同、Action装配、组合根一起放在`product_config`包里。
这些模块回答的是“状态目录归谁、能不能动、怎么整体搬走和搬回”，与“配置是什么”无关；其中备份与恢复只在产品
停止时运行，却和启动路径的代码混在同一个包。拆出之后，本包只依赖配置包，包依赖图上能直接看出这一层。

本包要守住的四个事实：

1. 同一个状态目录同一时间只能被一个产品进程打开；两个进程同时写Store与密钥，会让来源认证与恢复判断失去依据；
2. Session历史的来源认证需要一把不进入Workspace、数据库与配置文件的密钥；
3. 升级之后，旧版本写下的数据必须被明确认出来并告诉用户怎么办，不能被当成损坏；
4. 备份必须能证明“是这台机器上这个状态目录的完整副本”，恢复必须可以中断、可以回退。

## 3. 设计目标与非目标

目标：

1. **一把锁**：Owner覆盖目录准备、全部Store与Provider的生命周期；取锁不等待，另一进程持有时立即失败；
2. **密钥不降级**：缺少密钥、密钥损坏、平台未知时都不生成替代身份，也不落明文；
3. **预检只读**：旧数据检查不创建任何文件，只看存储版本、迁移集合与记录里的版本标记，不依赖各Store读取旧格式的代码；
4. **备份可验真**：信任来自状态目录旁的本机回执，摘要只证明复制一致，自己携带清单的目录不被接受；
5. **恢复可重入**：先写耐久计划，再改名；任何一步中断都能明确地继续或回退，原状态目录保留不删；
6. **有界**：备份、验真与恢复都受期限（不超过300秒）与取消约束，唯一的IO线程结算之后才释放Owner。

非目标：不做不停机备份；不把备份搬到另一台机器或另一个平台上恢复；不替用户决定未决的恢复是继续还是回退；
不迁移、不重签、不升级任何历史数据。

## 4. 模块上下文与架构

```mermaid
flowchart TB
    Runtime["product_runtime 启动与预检"] --> Owner["state_owner 状态目录独占锁"]
    Runtime --> Key["session_key Session签名密钥"]
    Runtime --> Format["state_format 旧数据预检"]
    Actions["product_actions Action Runtime"] --> Owner
    UI["product_ui data命令"] --> Owner
    UI --> Format
    CLI["harnessix state"] --> Backup["state_backup 备份与验真"]
    Backup --> Restore["state_restore 整体恢复"]
    Restore --> Backup
    Backup --> Owner
    Backup --> Format
    Backup --> Key
    Restore --> Owner
    Owner --> Config["product_config private_directory"]
```

**图示说明：** 箭头是导入方向。`state_backup`与`state_restore`互相导入：命令行入口在`state_backup/cli.py`，它调用
恢复操作；恢复复用备份的清单合同、私有文件端口与验真。`state_owner`的POSIX锁端口复用`session_key`的私有文件
校验。本包对`product_config`的三处导入是`private_directory`（逐级创建私有目录）、`action_store`（备份核验时只读
打开产品配置库`product-config.db`）与`cli_json`（命令行输出）。`product_actions`与`product_runtime`导入本包，本包不导入它们。

| 子包 | 职责 | 入口 |
|---|---|---|
| [`state_owner/`](../../src/harnessix/product_state/state_owner/__init__.py) | 整个状态目录的独占锁 | [`owner.product_state_owner`](../../src/harnessix/product_state/state_owner/owner.py)、`ProductStateOwner.require`、`require_ready` |
| [`session_key/`](../../src/harnessix/product_state/session_key/__init__.py) | Session签名密钥的按平台保管与读取 | [`binding.open_product_session_binding`](../../src/harnessix/product_state/session_key/binding.py)、[`loader.load_session_key`](../../src/harnessix/product_state/session_key/loader.py) |
| [`state_format/`](../../src/harnessix/product_state/state_format/__init__.py) | 旧数据预检 | [`inspection.find_old_state_format`](../../src/harnessix/product_state/state_format/inspection.py)、`require_current_state_format` |
| [`state_backup/`](../../src/harnessix/product_state/state_backup/__init__.py) | 停机备份与只读验真 | [`operations.backup_product_state`](../../src/harnessix/product_state/state_backup/operations.py)、`verify_product_backup`、[`cli.state_main`](../../src/harnessix/product_state/state_backup/cli.py) |
| [`state_restore/`](../../src/harnessix/product_state/state_restore/__init__.py) | 用备份整体替换状态目录 | [`operations.restore_product_state`](../../src/harnessix/product_state/state_restore/operations.py)、`recover_product_state_restore` |

## 5. 核心流程与时序

### 5.1 启动时取得状态目录

```mermaid
sequenceDiagram
    participant R as product_runtime.server
    participant O as state_owner
    participant F as state_format
    participant K as session_key
    R->>O: product_state_owner(state_root)
    O-->>R: Owner（另一进程持有时 product_state_busy）
    R->>O: require_ready（有未决恢复时拒绝）
    R->>F: find_old_state_format(state_root)
    F-->>R: None，或第一个旧格式Store与判定依据
    R->>K: open_product_session_binding(root, protection)
    K-->>R: Binding（退出时关闭Binding并清零密钥）
```

Owner在上下文内有效；需要独占状态目录的代码接收Owner，并在动手之前调用`require`（恢复命令）或`require_ready`
（其余入口）。旧数据检查在持锁之后、打开任何Store之前进行，命中时由调用方以`product_state_version_unsupported`
拒绝，原数据不动。完整的启动顺序见[Product Runtime模块设计](product-runtime.md)的“产品启动事务”。

### 5.2 停机备份、验真与恢复

```mermaid
sequenceDiagram
    participant C as harnessix state
    participant B as state_backup
    participant O as state_owner
    participant S as state_restore
    C->>B: backup(state_root, destination)
    B->>O: 取得独占锁并确认没有活动写入者
    B->>B: 复制到临时目录，只读核验，写清单与回执
    B-->>C: 清单（临时目录不可覆盖地改名为destination）
    C->>S: restore(state_root, backup, restore_id, confirm_backup_id)
    S->>B: 验真备份并复制成候选目录
    S->>S: 写恢复计划与活动指针
    S->>S: 原目录改名保留，候选改名为状态目录
    alt 核对新状态成功
        S-->>C: 结果（清除活动指针）
    else 中断或无法确认
        S--xC: 错误；恢复保持未决
        C->>S: recover(confirm_restore_id, complete 或 rollback)
        S-->>C: 该请求的结果
    end
```

备份的顺序是：取锁 → 给全部数据库加写锁确认静默 → 逐个复制受管文件（数据库用SQLite Backup，其余按字节）→ 在副本
上做完整的只读核验 → 写清单 → 在锚点目录写回执 → 把临时目录改名为目标。恢复写入活动指针之后中断，就保持未决：
产品启动、Action Runtime与再次备份都以`product_state_restore_pending`拒绝，直到用`recover`明确完成或回退。
同一个`restore_id`重复调用只返回原结果，不再切换目录；一旦选择过回退，就不能再改为继续。

## 6. 接口、合同与数据结构

| 入口 | 调用者 | 合同要点 |
|---|---|---|
| `product_state_owner(state_root)` | 产品启动、`harnessix data`、备份与恢复 | 上下文管理器；非阻塞；`product_state_busy`、`product_state_owner_unavailable` |
| `open_product_session_binding(root, protection)` | 产品启动 | 异步上下文管理器；加载超过5秒为`publication_key_timeout`；退出时清零密钥 |
| `find_old_state_format(directory, interrupt)` | 启动、预检、备份 | 只读；返回`OldStateFormat`或`None`；读不了的库不算旧数据 |
| `require_current_state_format(directory)` | 产品宿主、`harnessix data export`与诊断 | 命中时`product_state_version_unsupported` |
| `backup_product_state`、`verify_product_backup` | `harnessix state backup`、`verify` | 返回`ProductStateBackupManifest`；期限大于0且不超过300秒 |
| `restore_product_state`、`recover_product_state_restore` | `harnessix state restore`、`recover` | 返回`ProductStateRestoreResult`；按`restore_id`幂等 |

持久合同都是闭合的严格模型：备份清单`ProductStateBackupManifest`、回执`ProductStateBackupReceipt`与文件条目
`ProductStateFile`在[`state_backup/contracts.py`](../../src/harnessix/product_state/state_backup/contracts.py)；恢复计划
`ProductStateRestorePlan`、活动指针`ProductStateRestorePointer`、结果`ProductStateRestoreResult`与回退决定
`ProductStateRollbackDecision`在[`state_restore/contracts.py`](../../src/harnessix/product_state/state_restore/contracts.py)；
Session密钥文件的二进制格式在[`session_key/codec.py`](../../src/harnessix/product_state/session_key/codec.py)。
这些格式没有生成到`spec/`，由各自的测试冻结。

## 7. 失败、恢复、取消与超时

| 场景 | 错误码 | 之后怎么办 |
|---|---|---|
| 另一个产品进程持有状态目录 | `product_state_busy` | 不等待；结束那个进程后重试 |
| 锁文件、锚点或父目录不是私有的原对象 | `product_state_owner_unavailable`、`product_state_owner_invalid` | 失败关闭，不回退到按路径加锁 |
| 密钥缺失、损坏或平台不支持 | `publication_key_unavailable`、`publication_key_busy`、`publication_key_timeout` | 不生成替代密钥；旧库没有密钥时不追认历史 |
| 状态目录里有旧版本写下的数据 | `product_state_version_unsupported`（备份里是`product_backup_state_version_unsupported`） | 用原版本`harnessix data export`导出，再`harnessix data delete`清理，或改用另一个状态目录 |
| 备份时仍有活动写入者或未过期的租约 | `product_backup_not_quiet` | 等产品完全停止后重试 |
| 备份目标已存在或与状态目录、Workspace重叠 | `product_backup_exists`、`product_backup_overlap`、`product_backup_workspace_overlap` | 换一个目标 |
| 备份不是本机这个状态目录做的 | `product_backup_untrusted`、`product_backup_platform_mismatch`、`product_backup_key_mismatch` | 拒绝；不接受自带清单的目录 |
| 恢复中断 | `product_state_restore_pending`（其他入口）、`product_restore_state_changed` | 用`recover`明确继续或回退 |
| 超过期限或被取消 | `maintenance_io_timeout`等 | 等唯一的IO线程结束、清零材料后才抛出并释放Owner |

失败时备份清理临时目录与回执；只有改名可能已经提交而无法确认时才保留回执，供之后验真。副本上的只读核验逐行
读取数据库时，游标随`with`关闭：核验中途抛错时，没关的游标会随异常的调用栈存活并占着副本里的数据库文件，Windows
上临时目录因此删不掉。临时目录仍删不掉时（例如文件被其他程序占用），错误沿用原来的错误码与说明，
并写明临时目录的路径请用户手动删除，不让清理的错误盖掉失败原因。恢复的每一步都以目录
的实际身份判断走到了哪里，错误的返回值不被当作“改名没有发生”的证据。

## 8. 安全与信任边界

- 状态目录、锚点目录、密钥与备份都要求只有当前用户可访问：POSIX检查属主与0700/0600，macOS另查ACL，Windows检查
  Owner与受保护的DACL，并用原生句柄逐段打开，不按路径回退。
- 密钥不进入Workspace、数据库、配置文件与备份清单的明文字段；Windows用DPAPI本机作用域保护，密钥文件只允许当前用户与SYSTEM访问（[ADR 0104](../adr/0104-managed-session-key-and-default-root.md) v2），认证失败不降级。
- 备份与恢复只读核验各Store，不注册、不迁移、不重签、不执行任何Action效果；备份目标不得位于任何受管Workspace内。
- 旧数据预检用只读方式打开数据库，库旁没有WAL辅助文件时以`immutable=1`打开，不创建文件。
- 本包不信任备份目录的内容：清单原字节必须与锚点里的回执相符，目录内容与清单逐项一致。

## 9. 测试与验证

本包的测试在[`tests/product_state/`](../../tests/product_state/)，一个文件测本包的一个主题；产品配置夹具
`config`只在`tests/product_config/conftest.py`定义，本目录的`conftest.py`引入后使用。

| 范围 | 测试 |
|---|---|
| 状态目录独占锁 | [`test_product_state_owner.py`](../../tests/product_state/test_product_state_owner.py)、[`test_product_state_owner_windows.py`](../../tests/product_state/test_product_state_owner_windows.py) |
| Session密钥 | [`test_session_key.py`](../../tests/product_state/test_session_key.py)、[`test_session_key_acl_binding.py`](../../tests/product_state/test_session_key_acl_binding.py)、[`test_session_key_dpapi.py`](../../tests/product_state/test_session_key_dpapi.py)、[`test_session_key_windows.py`](../../tests/product_state/test_session_key_windows.py)、[`test_managed_session_root.py`](../../tests/product_state/test_managed_session_root.py) |
| 旧数据预检 | [`test_old_state_format.py`](../../tests/product_state/test_old_state_format.py)、[`test_rejection_backup_versions.py`](../../tests/product_state/test_rejection_backup_versions.py) |
| 备份与验真 | [`test_product_state_backup.py`](../../tests/product_state/test_product_state_backup.py)、[`test_workspace_reference_backup.py`](../../tests/product_state/test_workspace_reference_backup.py)、[`test_state_backup_parent_closure.py`](../../tests/product_state/test_state_backup_parent_closure.py) |
| 整体恢复 | [`test_product_state_restore.py`](../../tests/product_state/test_product_state_restore.py) |
| 模块只在新位置、包间依赖单向 | [`test_vocabulary_layer.py`](../../tests/governance/test_vocabulary_layer.py)、[`test_readability_policy.py`](../../tests/governance/test_readability_policy.py) |

Windows原生文件、DACL与DPAPI的行为另有一组合同测试（`test_state_windows_*_contracts.py`、
`test_windows_metadata_contracts.py`），在非Windows宿主上只验证调用合同，原生行为以Windows实机为准。

## 10. 源码阅读顺序

`state_owner/owner.py` → `state_owner/posix.py`（或`windows.py`）→ `session_key/binding.py` → `session_key/loader.py` →
`session_key/codec.py` → `state_format/inspection.py` → `state_format/session_store.py` → `state_backup/contracts.py` →
`state_backup/operations.py` → `state_backup/validation.py` → `state_backup/records.py` → `state_restore/contracts.py` →
`state_restore/operations.py` → `state_restore/flow.py` → `state_restore/journal.py`。每个子包的`__init__.py`
写明职责与文件分工。

## 11. 限制与风险

- `state_backup`与`state_restore`互相导入（命令行入口在备份子包里），两个子包只能一起理解；
- 备份只能在同一台机器、同一平台上验真与恢复，换机器迁移不在范围内；
- Windows的原生行为（句柄、DACL、DPAPI、目录改名）只有实机才能证明，非Windows宿主上的合同测试不构成验收；
- 备份、验真与恢复的期限上限是300秒，状态目录很大时需要分批清理后再备份；
- 本包为核验各Store而依赖session、artifacts、trusted_actions、delivery、processes等存储包，这些包的格式变化都要同步
  `state_backup/validation.py`、`records.py`与`state_format`的规则。

## 12. 变更记录

| 文档版本 | 日期 | 变更摘要 |
|---:|---|---|
| 2 | 2026-12-06 | 本包的测试由`tests/product_config/`移到`tests/product_state/`（只移动文件并改写引用，用例不变）；`related_tests`列出本目录的全部测试文件 |
| 1 | 2026-12-05 | 由`harnessix.product_config`拆出本包（ADR 0203）：`state_owner`、`session_key`、`state_format`、`state_backup`、`state_restore`五个子包原名移入，行为不变；专题设计与增量记录由Product Config模块设计移入 |

## 13. 专题设计

以下各小节原样移自Product Config模块设计，按主题排列；小节里的“本模块”“Product Config”指拆包之前的包。

### 产品全状态Owner与完整备份前置静默窗口

默认产品从创建私有Root之前至全部资源关闭之后持有根外稳定Owner；第二宿主在配置、Key、Session或Provider
构造之前拒绝。Action Runtime显式借用原Owner，借用结束不关闭外层Owner。独立组合入口仍使用同一互斥地址。
目录准备复用`run_maintenance_io`，父取消和重复取消结算唯一原线程之后才释放Owner，不遗留无锁写入者。

[完整详设](../changes/m09-r1-product-state-ownership.md)包含背景、七类状态盘点、三种图、字段与接口、
源代码导航、失败/取消及原生平台边界。Root锁不替代原Session/Artifact认证、Audit Generation或静默确认。
后继[整体恢复](../changes/m09-r1-product-state-restore.md)复用同一Owner、候选验真和原Key，
增加根外Journal及明确结算；R1整体和三平台实际恢复仍未关闭。

### 默认产品托管Session Key与原库准入

[总体与详设](../changes/m09-4a-managed-session-key-and-root.md)定义独立Key与默认Root强制认证、
闭合Codec、POSIX/Darwin ACL及Windows用户DPAPI/原生Owner-DACL、唯一线程取消结算。
默认Root先验证原Key及Session再构造Provider；旧库无Key、未证明原历史、缺Key或损坏不生成替代身份。
Key不入Workspace、DB或公共配置；自有副本退出清零。POSIX目录使用dev/ino/mode/uid安全身份，
不因合法DB条目或时间变化误拒绝；读取后仍重验Root与私有子目录的owner、700、Darwin ACL及路径身份。
Key和锁普通文件继续完整状态检查，原目录替换、权限或ACL变化仍拒绝。
新Artifact正文复用托管Session Key完成跨重启来源认证，见[详设](../changes/m09-4a-authenticated-artifact-body.md)。
旧无Seal正文不追认；完整产品同机恢复、Windows原生验收、物理DB归属与整体发布仍未关闭。
跨机Key迁移和通用维护CLI按[首发范围](../changes/m09-to-v1-release-scope-convergence.md)延期；危险未装配入口拒绝。

### 完整产品停机备份与原来源验真

[`state_backup.py`](../../src/harnessix/product_state/state_backup/operations.py)在根外Owner下同时持有全部数据库的保留写锁，
捕获六个固定库、可选Process事实、原独立Key和事务Blob。SQLite使用Backup API消费已提交WAL，
候选不携带OS锁或SQLite生命周期文件。源文件身份、版本和清单前后复核，拒绝备份期间业务文件漂移。

[`state_backup_validation.py`](../../src/harnessix/product_state/state_backup/validation.py)复用原认证Reader，
核对Schema、原Session/Event/Artifact证明及跨Store引用；不迁移、不补签、不初始化新Key。
[`state_backup_contracts.py`](../../src/harnessix/product_state/state_backup/contracts.py)固定路径、容量、Manifest和根外回执合同。
备份发布前先耐久写入原Root外的本机可信回执，再不可覆盖发布私有目录；仅备份自身的Manifest和Key不足以取得恢复来源授权。

正式命令为`harnessix state backup`及`harnessix state verify`；原Root丢失时仍可沿原地址根外回执验真。
取消和超时由唯一工作线程协作，线程结算后才释放Owner；不将客户端确认丢失解释为允许覆盖或重放。
[完整详设](../changes/m09-r1-product-state-backup.md)提供类、字段、接口、三种图、源码导航和失败语义。
正式停机恢复入口为`state restore/recover`，完整契约与目录状态机见下节。
Windows端口测试不能替代Windows完整产品安装、升级和恢复验收。

### 完整产品停机恢复与启动前未决保护

[`state_restore.py`](../../src/harnessix/product_state/state_restore/operations.py)取得根外Owner后先验原回执、
完整副本及当前Key，再通过耐久Plan/活动指针与同父目录Rename替换整个Root，原目录保留。
回退决定先落盘且不可改向；客户端确认丢失按原UUID结算，不重复切换。

[`server.py`](../../src/harnessix/product_runtime/server.py)的`require_ready`先于Root、Key、Store和Provider准备；
[`action_owner.py`](../../src/harnessix/product_actions/action_owner.py)的独立及借用Owner同样拒绝未决恢复。
终态但活动指针仍在时重新核对目录身份和原快照；已清除指针的重复请求只返回原历史元数据。
完整字段、类、接口、状态表、失败/取消/超时和测试映射见[总体与详设](../changes/m09-r1-product-state-restore.md)。
Windows原生安装、升级、完整恢复和R1整体保持开放。

### Windows私有状态与完整恢复增量

[总体与详细设计](../changes/m09-r1-windows-private-state.md)统一Windows产品Root、SQLite、
事务Blob及Process目录/输出的创建与备份验权：新受管目录采用用户Owner、protected用户/SYSTEM
可继承双ACE；非Key子文件采用有限TokenOwner和精确私有继承形态。
原Key目录/Key仍要求用户Owner、protected、双ACE flags=0，不能使用状态例外。
既有旧式或公开权限目录只拒绝，不自动修改ACL。原Root锁、SQLite锁、备份清单、来源验真及恢复状态机不变。
原生默认SDK验收扩展至完整备份、同机Root恢复及重开读取旧事实；部分断言或本地skip不构成通过。

备份父链的原Workspace元数据Handle不具有READ_CONTROL；私有端口另开权限Handle，
执行精确DACL验证并逐一绑定原链身份，不扩大模型Workspace读取权限。
原生候选失败和父链修复边界见同一详设第16节。
Windows叶修订不混用Python的FD ChangeTime与路径兼容创建时间，改为原数据Handle与独立元数据Handle
使用同一原生修订API比较，仍检查原权限、链接、身份及FD读前后变化。
元数据观察无正文读写及DELETE共享，正常或异常退出均关闭；接口、字段和测试见同一详设第17节。
数据库复制关闭全部SQLite连接后，Windows才独占打开可写私有FD同步；原只读端口和POSIX行为不变。
备份目录、Root切换与Restore Journal发布由[state_backup_windows](../../src/harnessix/product_state/state_backup/windows.py)
复用原同目录NT句柄Rename；flags=0，不覆盖、不重试、不绕过权限，资源归原ExitStack回收。
完整字段、流程、失败及测试映射见同一详设第18节；原生未通过前仍是实现候选。
文件集合枚举在Windows只申请原元数据访问，不与原排他运行锁重新争用正文读权；仍逐项检查所有生命周期文件，
随后才由原布局分类排除锁正文复制。不能扩大原锁共享或跳过对象验权，完整合同及正反测试见详设第19节。

### Windows完整业务状态与元数据盘点错误分类

完整备份和恢复共享原正式Runtime、认证Artifact及事务Blob用例，不再整体跳过Windows。
可选Process回执采用实际Windows Job Object及原Windows Plan；CI在宽范围回归前执行84项业务状态用例与26项错误分类正反例。
原生首轮82通过/2失败保持原判定，不能由本地通过或空会话恢复推导全部通过。
固定修复`dc3692a`的实际Windows业务恢复、文件事务、Git和重启步骤均已成功，
证据和完整Job的实际状态见[原生集中报告](../validation/windows-business-state-recovery-2026-09-29-v1/README.md)。
步骤成功不继承旧Wheel安装成绩，不等于Windows11消费者发行或整体R1/R4通过。

[`session_key_windows_files.py`](../../src/harnessix/product_state/session_key/windows_files.py)
的`_raise_open_failure`只在元数据观察模式中将Win32 2/3保留为无私有路径的FileNotFoundError。
[`state_backup_files.py`](../../src/harnessix/product_state/state_backup/files.py)沿用原Transient规则，仅忽略已消失的SQLite生命周期文件；
普通数据库、Key或Blob缺失仍拒绝，权限/共享错误不变成合法删除。原Root、父链、Reparse、单链及DACL检查不减少。
Key正文读取仍保持固定错误；测试使用另一实例的合法原平台编码区分错Key与损坏DPAPI密文，不放宽错误码断言。

完整接口、字段、错误分流图、原始失败及测试映射见[备份详设](../changes/m09-r1-product-state-backup.md#101-windows元数据缺失与合法错key负对照)
和[恢复详设](../changes/m09-r1-product-state-restore.md)。本增量不迁移数据、不换用户Key、不重放效果，
也不关闭Windows11发行、真实模型编码、独立Beta或R1/R4整体。

### Windows Process物理输出与完整备份验真

[`state_backup_records.py`](../../src/harnessix/product_state/state_backup/records.py)继续对原输出文件的
完整物理字节比较原Lease长度/SHA及Receipt MAC，不使用可能文本转换的公开前缀读取规避失败。
Process捕获及读取已改为显式二进制模式；旧摘要不符仍拒绝，不能自动转换或重新签名。
[`state_backup_windows.py`](../../src/harnessix/product_state/state_backup/windows.py)改为复用Workspace
共享原生IO，原不覆盖目录发布合同保持；
[第20节详设](../changes/m09-r1-windows-private-state.md#20-原始字节持久化与windows回执并发发布)
覆盖新捕获、Receipt并发、原生正反例及三平台恢复尚待验收的边界。

### Workspace引用记录的完整备份兼容（当前）

[`state_backup_records._delivery`](../../src/harnessix/product_state/state_backup/records.py)复用正式
`SQLiteWorkspaceTransactionStore.decode_payload`解码每条历史（当前只有壳v3、v4两代）。
原sequence／state／transaction_id／完整Plan一致性校验保留；解码后的每个物理Plan引用，
以及before／after镜像都必须存在于原私有树清单并逐件核对大小和SHA。
缺引用、错字节或遗漏清单不能用“当前行可读”替代完整历史验真。

[`state_backup_validation._schemas`](../../src/harnessix/product_state/state_backup/validation.py)
为Workspace数据库只接受当前写入的存储版本"2"～"4"；其他Store版本、Key、Owner、原64 MiB列累计、
256 MiB单文件及2 GiB总量保护不变。备份只读验真不迁移原数据库、不补签旧MAC、不获得新根执行权。
物理记录合同与联合兼容矩阵见[完整闭包详设第10节](../changes/m09-r4-workspace-parent-closure.md#10-架构决策与正式实施合同)，
新旧及损坏回归见[`test_workspace_reference_backup.py`](../../tests/product_state/test_workspace_reference_backup.py)。
完整Git业务Backup v2与Windows消费者恢复不能由该兼容层替代。

## 14. 增量记录

以下各小节原样移自Product Config模块设计开头的增量小节，按原文顺序排列。

### 当前增量：状态宿主锁不再阻止客户端状态改名（0.10.0b12）

- Windows上服务端运行期间，[`state_owner_windows.open_state_owner`](../../src/harnessix/product_state/state_owner/windows.py)一直固定状态父目录（即工作区状态目录）；此前该句柄只共享读，TUI以“临时文件再改名”保存客户端状态时WinError 32，每次提交任务都报`client_state_write_failed`（2026-11-11实机）。现以`allow_renames_inside=True`固定：允许目录内改名，目录本身、锚点与锁文件的身份复核不变。

### 当前增量：停机备份按记录形状拒绝旧的Workspace事务记录（ADR 0200）

- [`state_backup/validation._require_current_formats`](../../src/harnessix/product_state/state_backup/validation.py)与启动
  预检用完全相同的规则：`find_old_state_format`去掉`transaction_records`参数，Workspace事务记录的形状（整条内联的
  第1版记录、装领域v1的`stored-record/v2`壳、装领域v3的`stored-record/v4`壳，当前记录与事件两张表）在备份、验真
  与恢复里同样按旧数据报`product_backup_state_version_unsupported`，消息点名
  `workspace-transactions/transactions.db`，原状态不变、不生成备份。此前备份不检查记录形状（第1版规划器还被测试
  夹具使用），这类记录落到事务库Reader的`delivery_store_corrupt`。Delivery删除第1版规划器与这些代际的读取之后
  打开（见[Delivery模块设计](delivery.md)开头的增量）。
- 备份接受的存储版本不变，都是当前版本会写入的：Session库完整的32个迁移，审计库"2"/"3"，执行计划库"1"/"2"，
  事务库"2"/"3"/"4"，产品配置库"1"，Process租约库"2"。冻结的30、31个迁移集合与事务库"1"已在第一批旧数据提示时
  删除，本次清理只删掉文档里仍说接受它们的段落。
- `complete_state`测试夹具改用当前规划器（原先用第1版规划器造“备份仍接受、产品启动拒绝”的事务），
  `current_complete_state`随之合并；`tests/product_state/test_old_state_format.py`对13种旧格式各验证一次备份的
  专门错误码，`test_workspace_reference_backup.py`在真实状态的历史行里植入三种旧记录形状。

### 当前增量：旧数据预检与“旧版本数据”的提示（ADR 0200）

- 新子包[`state_format`](../../src/harnessix/product_state/state_format/__init__.py)：`find_old_state_format(directory)`按顺序只读检查`sessions.db`、`action-audit.db`、`execution-plans.db`、`workspace-transactions/transactions.db`与`process-owner/process-leases.db`，返回第一个由旧版本写成的Store与判定依据。规则只看存储版本、迁移集合与记录里的版本标记，不依赖各Store读取旧格式的代码；库用`sqlite_database.inspection_database`打开，库旁没有WAL辅助文件时以`immutable=1`打开，不创建任何文件。读不了的库与比当前更新的版本都不算旧数据，交给Store自己报错。
- 入口：[`server.run_product_stdio`](../../src/harnessix/product_runtime/server.py)在取得状态目录独占锁之后、打开任何Store与启动恢复扫描之前调用`_require_owned_current_state`，命中时以`product_state_version_unsupported`拒绝；消息一行、不超过300个字符，写明Store、判定依据，以及用原版本`harnessix data export`导出、再`harnessix data delete`清理或改用另一个状态目录。`ProductPreflightRequest`新增`store_directory`（用户入口传状态目录下的`runtime`，`agent-server`不传），[`preflight/state_format.py`](../../src/harnessix/product_runtime/preflight/state_format.py)登记必需项`product_state_format`：通过为`product_state_format_current`，失败为`product_state_version_unsupported`、修复动作`export_and_delete_old_state`。
- 停机备份：[`state_backup/validation.py`](../../src/harnessix/product_state/state_backup/validation.py)在完整性与Schema核对之前用同一组规则检查（受备份期限与取消约束），旧数据报`product_backup_state_version_unsupported`。备份与恢复读取原认证投影核对目标不在Workspace内（`require_backup_outside_workspaces`）之前也先做这项检查：Session删除事件与投影的旧版本读取之后，旧版本的投影读不出来，检查放在前面才能给出“旧版本写入”的说明。Session库只接受完整的32个迁移（不再接受冻结的30、31项），全部事件与投影版本逐行必须是22（低于22为旧数据，高于22为`product_backup_state_invalid`）；事务库只接受存储版本"2"～"4"。Workspace事务记录的形状在删除第1版规划器的批次打开，见上一节。
- 配置：[`codec.decode_product_config_bytes`](../../src/harnessix/product_config/codec.py)遇到以`harnessix.product-config/`开头、但不是v2（包括v1）的`spec_version`报`product_config_version_unsupported`，只看版本标记；预检对它使用修复动作`regenerate_config`。
- 回滚归属核对（[`workspace_rollback.authorize_workspace_rollback`](../../src/harnessix/product_actions/workspace_rollback.py)）遇到0.10.0b40及更早记录、当前语义复核不通过的修改时，传出`workspace_patch_recorded_by_old_version`，网关以“不能回滚”的固定消息公开。

### 当前增量：类型化工具拒绝与配套协议升级

产品备份只接受完整的32个Session迁移的checksum集合（ADR 0200起，冻结的30、31个迁移集合按旧数据以
`product_backup_state_version_unsupported`拒绝）；拒绝任意旧前缀、重复/混合集合。恢复原字节，不升级、不重签
历史；配套Protocol 2.0不改变原Provider预算或价格。

完整契约、流程/时序/数据流、异常、迁移与回退见[专项详细设计](../changes/m09-r3-unknown-tool-recovery.md)。
对应回归见[验证用例](../../tests/product_state/test_rejection_backup_versions.py)。此增量不构成R3真实编码质量或R4完整Git交付通过。
以下历史版本小节用于解释演进；新写版本与新连接行为以此节及现行摘要为准。
