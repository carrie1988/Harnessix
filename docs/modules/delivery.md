---
doc_type: module-design
status: current
version: 74
code_revision: b3f5ccc5124c6e6f6268964bc40c4d6f59dd4ca2
owners:
  - core
modules:
  - delivery
related_adrs:
  - docs/adr/0211-environment-files-are-env-and-env-dot-in-every-channel.md
  - docs/adr/0206-protected-workspace-names-have-one-definition.md
  - docs/adr/0200-beta-drops-old-data-compatibility.md
  - docs/adr/0172-key-and-certificate-files-are-writable-with-hidden-diffs.md
  - docs/adr/0170-windows-short-names-are-denied-for-model-paths.md
  - docs/adr/0065-platform-capability-ports-and-execution-plan.md
  - docs/adr/0068-transactional-workspace-and-git-delivery.md
  - docs/adr/0069-unified-coding-action-risk-route.md
  - docs/adr/0080-capability-proven-product-action-composition.md
  - docs/adr/0081-single-coding-agent-product-boundary.md
  - docs/adr/0129-file-tool-leniency-and-correctable-rejections.md
  - docs/adr/0137-create-with-missing-parent-directories.md
  - docs/adr/0141-newline-aware-exact-edits.md
related_tests:
  - tests/delivery/test_trusted_action_patch.py
  - tests/product_actions/test_patch_key_certificate_files.py
  - tests/delivery/test_key_certificate_patch_policy.py
  - tests/delivery/test_windows_short_names.py
  - tests/delivery/test_create_missing_parents.py
  - tests/product_actions/test_patch_missing_parents.py
  - tests/delivery/test_preserved_file_modes.py
  - tests/delivery/test_path_case_aliases.py
  - tests/product_config/test_git_delivery_core_store.py
  - tests/delivery/test_workspace_record_reference.py
  - tests/delivery/test_cas_write_authority.py
  - tests/product_actions/test_product_patch_rollback.py
  - tests/product_runtime/test_product_rollback_sdk.py
  - tests/delivery/test_windows_io_contracts.py
  - tests/delivery/test_planner.py
  - tests/delivery/test_store.py
  - tests/delivery/test_diff.py
  - tests/delivery/test_filesystem.py
  - tests/product_runtime/test_preflight.py
  - tests/trusted_actions/test_schemas.py
  - tests/governance/test_product_runtime_convergence.py
supersedes: []
---

# Delivery模块设计

## 当前增量：补丁只拒绝`.env`与`.env.*`这两种环境变量文件（ADR 0211）

- [`patch_path_denial.protected_path_reason`](../../src/harnessix/delivery/patch_path_denial.py)与[`contracts._touches_protected_component`](../../src/harnessix/delivery/contracts.py)改用`workspace.protected_name_contracts.is_env_file_name`，不再拒绝只是以`.env`开头的名称：`.envrc`、`.environment`、`.envs/`下的文件经审批可以写，`.env`与`.env.*`照旧拒绝。规划拒绝与合同用同一个判定。
- 给模型的拒绝说明：`.env.*`变体改为`its path contains an environment file name (.env.*), which a patch cannot write`；`.env`本身仍按保护名称说明。
- 合同只放宽，已保存的计划照常构造与加载；合同的名称集合不变。本文较早的增量里写的`.env*`指此前的前缀规则。

## 当前增量：补丁的保护名称来自共用定义（ADR 0206）

- [`contracts._touches_protected_component`](../../src/harnessix/delivery/contracts.py)改用`workspace.protected_name_contracts.PATCH_CONTRACT_PROTECTED_NAMES`，取值与此前的`PROTECTED_COMPONENTS`相同（该名字删除），已保存的计划照常加载。
- [`patch_path_denial.protected_path_reason`](../../src/harnessix/delivery/patch_path_denial.py)改用`PATCH_DENIED_NAMES`（合同名称加读取工具的全部名称）与`.env`前缀（ADR 0211改为`.env`与`.env.*`），不再导入`tools.workspace`的私有常量；[`planner._protected`](../../src/harnessix/delivery/planner.py)直接用它的结论，规划拒绝与给模型的说明只有一份规则。判定与说明文字都不变。

## 当前增量：补丁与回滚只按父目录历史规划（ADR 0200）

- [`trusted_action.resolve_workspace_patch`](../../src/harnessix/delivery/trusted_action.py)与
  [`rollback_action.resolve_workspace_rollback`](../../src/harnessix/delivery/rollback_action.py)删除`parent_closure`参数：
  每个目标一项写资源，另有根目录`.`的读资源，父目录由快照的父目录历史覆盖；不再有逐级声明父目录读资源、
  捕获第1代快照的分支。产品装配（`action_composition._product_call_context`）总是把Router的父目录历史端口
  接到这两个工具的规划上下文上，b1–b63的产品从未走到这个分支。
- 两个工具的Resolver先调用`trusted_action.require_parent_history`：规划上下文没有父目录历史端口（宿主装配不完整）
  时以`workspace_closure_unavailable`拒绝，不声明资源、不读工作区、不保存Route。这个码不在Resolver的公开码表里，
  经Router规划时公开为`action_plan_failed`，公开合同不变。
- [`action_transaction_planning`](../../src/harnessix/delivery/action_transaction_planning.py)对冻结第1代快照的Route
  报`delivery_plan_invalid`的检查保留为防御性复核。
- 测试：`tests/delivery/test_trusted_action_patch.py`验证没有父目录历史端口的规划上下文在解析时被拒绝、Router不保存
  Route，补丁与回滚的Resolver各有一例。

## 当前增量：事务领域只保留当前代际（ADR 0200）

- 当前写入的只有两代：补丁与回滚经[`planner_v2.prepare_workspace_transaction_v2`](../../src/harnessix/delivery/planner_v2.py)
  规划Plan v2（带父目录历史的Snapshot v2），涉及0644/0755以外的权限时是保留权限的Plan v4；账本行是装领域v2的
  `stored-record/v3`壳或装领域v4的`stored-record/v4`壳。产品Router自0.10.0b1之前（`d7e8668a`，2026-10-06）起总是
  提供父目录历史端口，b1–b63写下的事务都是这两代。存储版本"2"（新库）、"3"（第一条v2记录）、"4"（第一条v4
  记录）都由当前版本写入，照常接受。
- 删除第1版规划器`planner.prepare_workspace_transaction`（第1代快照，把每级父目录列为快照资源）及其
  `_snapshot_requests`、`_build_plan`；`planner.py`只保留两代共用的输入输出类型、路径检查与前后像计算。
  [`action_transaction_planning`](../../src/harnessix/delivery/action_transaction_planning.py)遇到冻结第1代快照的
  Route在读取工作区之前以`delivery_plan_invalid`拒绝；没有父目录历史端口的规划此后已在解析阶段拒绝，见本文开头的增量。
- 删除只由第1版规划器产生的保留权限代际Plan v3、Record v3；`stored-record/v4`壳的`domain_spec_version`只能是v4。
  [`workspace_record_codec`](../../src/harnessix/delivery/workspace_record_codec.py)只登记壳v3、v4与领域v2、v4：
  装领域v1的`stored-record/v2`壳、装领域v3的v4壳与整条内联的记录一样按`delivery_store_corrupt`报告。
  第1版的`WorkspaceTransactionPlan`/`Record`与`WorkspaceStoredRecord`只作为当前代际的基类保留，字段不变。
- `new_transaction_record`只接受v2/v4计划，`transition_transaction_record`对第1版记录抛出`ValueError`；
  [`filesystem._prepare_publication`](../../src/harnessix/delivery/filesystem.py)只按父目录历史复核来源快照，
  [`parent_directories.planned_new_directories`](../../src/harnessix/delivery/parent_directories.py)只从父目录历史推导
  补建的目录。
- 删除5个Schema：`workspace-transaction-plan-v1`、`-v3`，`workspace-transaction-record-v1`、`-v3`，
  `workspace-stored-record-v2`；`workspace-stored-record-v4`的`domain_spec_version`由两个枚举值收窄为v4。
  当前写入的字节不变。
- 启动前预检与停机备份都按记录形状把这些旧记录报告为旧数据（`product_state_version_unsupported`、
  `product_backup_state_version_unsupported`），见[Product State模块设计](product-state.md)。
- 测试夹具改用当前规划器（[`tests/support/workspace_transactions.py`](../../tests/support/workspace_transactions.py)），
  测试里的Router、执行计划库与审计库按产品装配接上父目录历史端口；只验证第1代的用例删除，两代参数化的用例
  只保留当前一代。

## 当前增量：事务库只读取当前格式（ADR 0200）

- [`workspace_store_schema`](../../src/harnessix/delivery/workspace_store_schema.py)只接受存储版本"2"～"4"：
  0.10.0b1之前的"1"不再在可写打开时升级为"2"，读写与只读打开都以`delivery_store_version`拒绝，库保持原样；
  `admit_*`的版本前移条件同步去掉"1"。
- [`workspace_record_codec._parse_stored_payload`](../../src/harnessix/delivery/workspace_record_codec.py)只按
  `spec_version`解析物理壳：0.10.0b1之前整条内联在行里、没有壳的第1版记录（无`spec_version`或为
  `harnessix.workspace-transaction-record/v1`）按`delivery_store_corrupt`报告，`DecodedWorkspaceRecord.references`
  至少含计划引用。产品启动前的旧数据预检已把这两种情形报告为`product_state_version_unsupported`；停机备份也按
  记录形状识别，以`product_backup_state_version_unsupported`拒绝（见本文开头的增量）。
- 删除不再生成的历史Schema `spec/workspace-patch-input-v1.schema.json`：代码里没有它的读取方。

## 当前增量：删除不被产品调用的宿主回滚API`build_rollback`

- `WorkspaceTransactionRuntime.build_rollback`及其`_build_rollback`、`_rollback_targets`、`_plan_rollback`只有测试调用；
  产品回滚一直经[`rollback_action`](../../src/harnessix/delivery/rollback_action.py)（`rollback_workspace_patch`）。
  2026-11-30按负责人“没有调用方的死代码删除”的决定删除，连同只测它的`tests/delivery/test_rollback_binding.py`。
- 原先借它构造逆向事务的发布测试（父闭包容量、Windows原生创建/替换/删除）改为直接按原前像规划逆向事务，
  覆盖的发布路径不变。变更设计见[Beta删除兼容代码（第一批）](../changes/beta-compat-removal-batch-q.md)。

## 当前增量：旧版本记录的edit事务给出明确结论（ADR 0200）

- [`trusted_action._validate_transaction`](../../src/harnessix/delivery/trusted_action.py)按事务计划的`created_at`判断它是否由0.10.0b40或更早的版本记录：早于`EDIT_NEWLINE_SEMANTICS_RELEASED_AT`（0.10.0b41的标签时间，2026-11-14T15:58:11Z）。这类事务里的edit成员重新应用编辑失败、或后像与记录不等时，`_is_reapplied_edit`报`workspace_patch_recorded_by_old_version`（[`workspace_patch_errors.edit_recorded_by_old_version_error`](../../src/harnessix/delivery/workspace_patch_errors.py)），不再报`workspace_patch_precondition_failed`或编辑错误。缺少前像读取端口仍原样报`delivery_action_mismatch`；发布时间之后创建的事务不受影响。
- [`transaction_action_executor`](../../src/harnessix/delivery/transaction_action_executor.py)：`execute`加载到这类事务时返回`failed`（此时没有取得租约，也没有写入文件）；`reconcile`返回`manual_intervention`，启动恢复因此能结算这条Route，不会以`product_action_recovery_incomplete`阻止启动。
- ADR 0141之前语义的复核已删除（见本文“CRLF与混合换行文件上的edit”一节）：复核只按当前语义重新应用编辑，0.10.0b1–b40里CRLF文件上的单行锚点edit现在得到上面的结论，不能再回滚；工作区文件不受影响。

## 当前增量：补丁可以写密钥与证书文件，其内容从不显示（ADR 0172）

- Workspace事务只服务内置补丁与回滚：[`path_case.reject_case_aliases`](../../src/harnessix/delivery/path_case.py)、[`filesystem`](../../src/harnessix/delivery/filesystem.py)的成员观察与发布、[`parent_directories.remove_empty_directories`](../../src/harnessix/delivery/parent_directories.py)、`planner._target_kind`一律用写目标策略（`PatchTargetPolicy`）；两代规划器与发布前复核以`patch_targets=True`捕获和复核快照。`planner._read_existing_file`新增`patch_targets`，补丁与事务规划传True，Git交付与Git检查点经`_read_existing`照旧用读取策略。
- [`planner._protected`](../../src/harnessix/delivery/planner.py)在补丁合同的保护名称与`.env*`之外拒绝读取工具的全部敏感名称（`.ssh`、`.aws`、`.gnupg`、`id_rsa`、`id_dsa`、`id_ecdsa`、`id_ed25519`等），POSIX与Windows相同；`trusted_action`复用这一个函数。合同的保护名称不改，已保存的计划照常加载（名称的定义见ADR 0206）。
- [`diff.build_workspace_diff`](../../src/harnessix/delivery/diff.py)传`hide_key_files=True`：[`diff_content`](../../src/harnessix/delivery/diff_content.py)对末段以这四个后缀结尾的文件只写`Content hidden (key or certificate file): before=<sha> after=<sha>`。审批Review、`diff_preview`与回滚的Review和结果都来自这份Diff；Git树Diff不变。事务Blob里的明文前后镜像保留。
- 补丁与回滚定义设`patch_targets=True`（见[Trusted Actions模块设计](trusted-actions.md)）。编辑锚点对这类文件不报位置，见[Patch模块设计](patches.md)。
- 回归：`tests/product_actions/test_patch_key_certificate_files.py`、`tests/delivery/test_key_certificate_patch_policy.py`、`tests/product_actions/test_patch_protected_paths.py`。

## 当前增量：Windows上8.3短名称按保护路径拒绝（ADR 0170）

- 保护组件（`.git`、`.harnessix`、`.codex`、`.env*`等）按字符串比较；Windows上`GIT~1`会被系统解析到`.git`。2026-11-17在Windows 11真机上用0.10.0b48复现：Patch新建`GIT~1/hx-probe-83b.txt`写进了`.git\`。
- [`trusted_action._normalized_files`](../../src/harnessix/delivery/trusted_action.py)与[`planner._normalized_targets`](../../src/harnessix/delivery/planner.py)的`_protected`带上平台：Windows上含“`~`数字”的段（[`has_windows_short_name`](../../src/harnessix/workspace/paths.py)）以`delivery_path_denied`拒绝，规划期可修正，本轮继续。POSIX不变。
- 回归：`tests/delivery/test_windows_short_names.py`。

## 当前增量：Windows事务端口新建文件时补建父目录（ADR 0137第2版，Beta Issue #16）

- [`windows_filesystem._parent`](../../src/harnessix/delivery/windows_filesystem.py)新增`create_missing`：自最深的已有目录起在固定的父句柄链下逐段`CreateDirectoryW`（[`WindowsFileOperations.create_directory`](../../src/harnessix/workspace/windows_file_io.py)），重新打开核对目录、非Reparse Point、仍在根下并记下身份；失败时先关闭句柄，再按句柄删除本次补建、身份未变且仍为空的目录。父目录链缺失的成员观察为`absent`。
- 回滚清理在Windows上走`remove_empty_windows_directories`；三个规划入口在Windows上调用[`path_case.reject_parent_file_conflicts`](../../src/harnessix/delivery/path_case.py)，拒绝同批里既是文件又是父目录的路径。
- 回归见`tests/delivery/test_windows_create_missing_parents.py`（Windows 11）、`tests/delivery/test_parent_file_conflicts.py`（所有平台）。

## 当前增量：CRLF与混合换行文件上的edit（ADR 0141）

- `apply_patch_batch`的edit此前只做逐字节匹配：模型从`read_file`读到带`\r\n`的正文，发回的多行`old_text`却是`\n`，在CRLF区永远匹配不上；单行锚点命中后又把`\n`写进CRLF区（Beta测试`state-ocr`事件594–726）。
- 现在锚点先逐字节匹配，一处也没有时忽略CRLF/LF差异再匹配并映射回原始字节区间；`new_text`里的换行按被替换处的风格写入，CRLF处保持CRLF，LF处保持LF。规则在[`patches/planner.py`](../../src/harnessix/patches/planner.py)，见[Patch模块设计](patches.md)的当前增量与[ADR 0141](../adr/0141-newline-aware-exact-edits.md)。
- `expected_sha256`、事务前后像与结果里的`content_sha256`仍按文件的真实字节计算；create与replace写入的字节不变（用LF正文整文件替换CRLF文件，结果是整个文件变为LF）。批次原子性、审批绑定、回滚与各项上限不变；拒绝说明的语言与结构不变。
- [`_validate_mutation`](../../src/harnessix/delivery/trusted_action.py)复核已保存的事务时只按当前语义重新应用编辑（ADR 0200删除了按记录的后像摘要改用此前语义的`recorded_sha256`复核）：0.10.0b40及更早按此前语义（只逐字节匹配、`new_text`原样写入）记录、当前语义复核不通过的事务报`workspace_patch_recorded_by_old_version`，见本文开头的增量；之后创建的事务复核不通过仍按原错误拒绝。
- 提案阶段补SHA的唯一性判定（`agent/call_repair.py`）与规划器同一顺序：先逐字计数，一处也没有时忽略CRLF/LF差异再计数，都要求恰好一处；见[Agent模块设计](agent.md)。
- 测试：[Delivery路径](../../tests/delivery/test_trusted_action_patch.py)、[产品路径换行回归](../../tests/product_actions/test_patch_newlines.py)、[旧版本记录的修改不能回滚](../../tests/product_actions/test_old_version_patch_rollback.py)。改动只处理字节串，没有平台分支；Windows上的结果见ADR 0141的验证一节。

## 当前增量：目标是目录也是可修正的拒绝（0.10.0b16）

- 模型把目录当文件操作时（在已有目录的路径上`create`，或对目录`edit`、`replace`、`delete`），规划前的存在性确认此前认不出目录，交给严格规划器后失败被记为未知效果，整轮任务中断。这在所有平台上都存在（2026-11-11逐项探测模型常见的补丁错误时发现）。
- [`planner._target_kind`](../../src/harnessix/delivery/planner.py)现在返回目标是普通文件、目录还是不存在：`create`遇到目录报`workspace_patch_target_exists`（提示改为目录内的文件路径），其余操作遇到目录报`workspace_patch_target_missing`（提示Patch只处理文件）。设备、FIFO等其他类型与被拒路径仍交严格规划器，结论不变。
- 测试：[同一组断言在各平台宿主上运行](../../tests/delivery/test_trusted_action_patch.py)；[真实产品路径](../../tests/product_actions/test_patch_precondition_rejection.py)新增四个目录用例，在macOS与Windows实机通过。

## 当前增量：Windows上目标存在性不符也是可修正的拒绝（0.10.0b15）

- 补丁规划前先确认目标与操作相符：`create`的目标已是普通文件报`workspace_patch_target_exists`，`edit`、`replace`、`delete`的目标不存在报`workspace_patch_target_missing`。两者都是尚未执行的确定性拒绝，模型收到后可以改正再提交。
- 这一步此前只在POSIX上做。Windows上同样的提案落到严格规划器，失败不属于可修正的拒绝，被审批预览记为未知效果（`uncertain_effect`，原因`trusted_action_review_failed`），整轮任务中断（2026-11-11在Windows实机跑完整测试集时发现）。
- 现在由`planner._target_file_exists`（0.10.0b16起为[`_target_kind`](../../src/harnessix/delivery/planner.py)）按宿主平台观察：POSIX沿用原读根；Windows用`WindowsWorkspaceRoot.observe`只看类型不读内容，父目录不存在与文件不存在同样算缺失。目录、被拒路径和观察失败仍交严格规划器分类，结论不变。
- 测试：[同一组断言在各平台宿主上运行](../../tests/delivery/test_trusted_action_patch.py)；[真实产品路径](../../tests/product_actions/test_patch_precondition_rejection.py)的六个存在性用例在Windows实机通过。

## 完整Core CAS与单次控制边界

[可信准备及耐久恢复设计](../changes/m09-r4-git-agent-preplanning.md)将完整Git Core保存到原Workspace CAS，
不增加Git业务表或批准。原`SQLiteWorkspaceTransactionStore.blob/put_blob`提供可选单次`checkpoint`：
局部组合原Store检查点和调用方检查点，只用原控制标记保留异常身份，默认调用行为不变。
不替换共享`_checkpoint`，不通过堆栈、异常类型或错误码猜测控制来源；原CAS写算法、8MiB上限、
只读门禁、路径与耐久保护不变。组件恢复不能证明Session归属、批准、材料完备或Git外部效果。

## 1. 模块摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/delivery`](../../src/harnessix/delivery/) |
| 当前职责 | 把多文件目标冻结为Workspace Transaction；私有保存before/after Blob；生成完整Diff；共享状态机下分别提供POSIX与本地NTFS文件成员端口；在受管Git Worktree中生成Checkpoint和确定性Commit；把Push作为直接Trusted Action执行并对账 |
| 非职责 | 不生成模型修改意图，不提供编辑器/TUI，不执行任意Shell，不迁移Windows特殊流或自定义安全元数据，不自动Push/建PR，不管理公网凭据，不提供多租户远端服务或跨Store原子事务 |
| 上游调用者 | 默认`agent-server`在本机安全端口探测成立时通过Trusted Workspace Patch消费文件Delivery；Git、Push及其他宿主仍为显式装配 |
| 下游依赖 | Workspace Snapshot/Lease、`tools.workspace.Workspace`、SQLite、宿主文件系统、固定Git可执行文件、Trusted Actions与Execution Plan |
| 持久化 | Workspace Transaction DB与Blob目录、Git Delivery DB、Workspace Lease DB；Push使用Execution Plan与Action Audit，远端Ref作为效果对账权威 |
| 平台 | POSIX与Windows本地固定NTFS普通文件发布共用FSM；Windows原生候选需独立执行证据，不等于R4完整产品支持；Git Worktree/Commit目标支持macOS/Linux/Windows；Push合同跨平台，当前真实验收使用本地bare remote |
| 代码版本 | 已验收基线`e2d8c24b8a09518dc05a4ce113887800cbe4c9fa`；f2b已由CI 35442924441关闭 |
| 当前完成度 | 核心库、恢复测试及默认POSIX Workspace Patch写链已实现；Git Push已直接接入Trusted Action Router，并通过本地bare remote、响应丢失、硬崩溃只对账及七任务CI；公网认证、清理、完整可观测性及若干竞态边界仍未闭环 |

本文描述[`contracts.py`](../../src/harnessix/delivery/contracts.py)、
[`planner.py`](../../src/harnessix/delivery/planner.py)、[`store.py`](../../src/harnessix/delivery/store.py)、
[`filesystem.py`](../../src/harnessix/delivery/filesystem.py)、[`diff.py`](../../src/harnessix/delivery/diff.py)、
`git_contracts.py`、
`git_store.py`、`git.py`和
`git_push.py`的当前实现。Workspace路径、Snapshot与Lease以
[Workspace模块设计](workspace.md)为事实源；统一审批和外部效果恢复以
[Trusted Actions模块设计](trusted-actions.md)为当前审批、路由与外部效果恢复事实源；[Action Plane子系统设计](../subsystems/action-plane.md)只保存已删除体系的冻结历史，不是当前实现或迁移兼容内核。

Git账本新增显式`read_only=True`，复用既有SQLite只读端口，读取原v1模型、拒绝全部写入口，
不创建目录、不初始化或迁移。原DDL职责唯一提取到
`git_store_schema.py`，只读核验版本及原六表结构。
完整接口、字段、流程、数据流、失败、WAL边界和验证见
[`Git账本只读总体与详细设计`](../changes/m09-r4-git-store-readonly.md)。
该模式不等于来源认证或全事件前缀核验，默认产品仍没有Commit/Checkpoint工具，
Git对象材料和完整备份恢复闭合尚未接线，不将领域接口当作产品交付完成。

GitDB v2的[精确结构合同](../changes/m09-r4-git-store-v2-schema.md)已实现于
`git_store_schema_v2.py`：
原六表加七表、唯一13表DDL、23个PK/UNIQUE内部索引，拒绝VIEW/TRIGGER/额外索引与非UTF-8库。
只读核验先结构后版本；创建helper仅在调用者已有同连接事务逐条DDL，不修改metadata或自行提交。
正式363项新测试含UTF-16四项回归，连同原Git/readonly97项共460通过。
[原验证包](../validation/git-store-v2-schema-2026-10-02-v1/README.md)保持冻结，
[集成复核](../validation/git-store-v2-integration-2026-10-02-v1/README.md)记录后继实际候选证据。
默认Store仍使用v1并拒绝v2；结构合同不是自动迁移、认证Writer/Loader、完整Git交付或备份恢复。

Git 完整对象材料新增原 CAS 薄适配：
`git_material_cas.py` 的
`GitObjectMaterialReference` 固定类型、格式、OID、正文 SHA／长度及原 CAS 地址；
`GitMaterialCAS.persist/read` 在原容量内完整写入／回读，不建立业务目录或授权。
原 [`store.py`](../../src/harnessix/delivery/store.py) 的 `put_blob` 重新确认耐久，
全部写入口先拒绝只读／closed，修复 SQL 拒绝前已落正文的真实缺陷。
[`workspace_cas_io.py`](../../src/harnessix/delivery/workspace_cas_io.py)唯一承载原完整回读及耐久确认，
保留 Store 门面、原长度护栏和600／100／20策略。
CAS 排他创建失败不得清理陌生同名临时文件；新增两入口负对照验证 inode／正文保持。
完整接口、三图、字段、伪代码、错误、取消与 Windows 耐久边界见
[材料 CAS 总体与详细设计](../changes/m09-r4-git-material-cas.md)。
材料正文接口已存在；对象图、认证关联、GitDB／Backup v2、默认 Commit／Checkpoint 仍未接通。

## 2. 需求背景

Coding Agent的修改不能以“模型给出文本后直接覆盖文件”作为生产交付。一次真实软件工程任务可能同时
新增、修改和删除多个文件，并经历用户审批、进程中断、磁盘错误、并发编辑、Git对象写入、Branch Ref更新和
远端Push。若这些阶段只靠内存状态或命令返回码判断，会产生以下风险：

1. 审批展示的内容与最终落盘内容不一致；
2. 用户在规划后编辑文件，Agent静默覆盖新内容；
3. 多文件发布在中途崩溃，既不能证明完成，也不能安全重放；
4. Git Hook、Filter、Submodule或外部配置在交付期间执行未批准代码；
5. Commit返回丢失后重复创建Branch或生成不同对象；
6. Push返回丢失后自动重推，覆盖并发远端更新；
7. 文件正文、Commit身份和远端凭据进入公开Plan、日志或模型上下文；
8. macOS/Linux安全写策略被错误外推为Windows原生支持。

Delivery把交付拆成四个可独立证明的层次：

- **Workspace Transaction**：冻结选择资源、before/after版本、顺序和指纹；
- **Durable Publish**：逐成员写入、持久游标和事实对账；
- **External Push**：单独风险路由、审批、远端CAS和`UNKNOWN → reconcile`。

这些层次可组合，但不共享一个伪原子事务。每个效果必须由自己的事实和账本收敛。

## 3. 设计目标、非目标与关键术语

### 3.1 当前设计目标

1. 每个目标路径都绑定规范路径、before版本、after版本和来源Workspace Snapshot；
2. 公开Plan只保存正文摘要，完整before/after正文进入私有内容寻址Blob目录；
3. 文件数量、单文件和总镜像大小均有硬上限；
4. 控制面、Secret、Git元数据和Agent规则路径无条件拒绝写入；
5. 同一`request_id`只能绑定一个确定Plan，重试返回已推进的当前记录；
6. 普通文件系统逐成员发布，不把多文件流程描述为内核原子事务；
7. 每个成员只在观察为before时提交，观察为after时只推进账本；
8. 结果无法归因时进入`diverged`或`unknown`，不盲目覆盖或重放；
9. Rollback生成新的Transaction和新Approval，不改写原记录；
10. Diff完整覆盖新增、修改、删除和精确内容重命名，并区分文本与二进制；
11. Git来源必须是精确、干净、无危险转换配置的仓库根；
12. Git运行只使用固定argv、固定环境、固定可执行文件身份和有界输出；
13. Worktree、Checkpoint和Commit均绑定不可变来源事实与自摘要；
14. Commit对象正文和OID在规划时确定，执行只写相同对象并CAS创建新Branch；
15. Push只更新一个Branch Ref，并绑定Remote URL摘要、Local OID和Expected Remote OID；
16. Push调用开始后的不确定结果只允许远端事实对账，不允许自动第二次Push；
17. macOS/Linux/Windows能力差异在合同、实现和测试证据中明确暴露。

### 3.2 明确非目标

- 不提供模型规划、Patch生成、代码审查或自动合并策略；
- 不创建父目录、目录Mutation、符号链接、硬链接或特殊文件；
- 不承诺跨文件、跨数据库、文件系统与Git对象之间的ACID事务；
- 不阻止所有外部编辑器或同UID恶意进程；
- 不把内容Hash、Snapshot或Lease描述为备份；
- 不在普通文件系统上实现原子“比较旧inode后替换”原语；
- 不在Windows共享卷、非NTFS卷及特殊元数据文件上执行直接发布；
- 不复用仓库Hook、Filter、LFS、Submodule或Sparse Checkout；
- 不修改来源HEAD、来源Index或已有Branch；
- 不清理受管Worktree、不可达Git对象、临时失败目录或未引用Blob；
- 不自动获取远端旧OID、管理SSH Agent、Known Hosts、Token、Keychain或企业代理；
- 不把Commit批准推导为Push批准；
- 默认产品开放受管Workspace Patch及同Thread已成功Patch的独立审批回滚；不自动开放Git Commit、Checkpoint或Push。

### 3.3 关键术语

| 术语 | 定义 |
|---|---|
| Desired File | 宿主提供的目标正文或删除意图，以及目标模式 |
| File Version | `absent`或普通文件的SHA-256、大小和模式 |
| Mutation | 同一路径的before/after版本变化 |
| Transaction Plan | 来源Snapshot、排序Mutation、Request ID和Fingerprint的不可变合同 |
| Blob Store | 以正文SHA-256命名的私有before/after内容目录 |
| Cursor | 已由账本确认达到after状态的Mutation前缀长度 |
| Diverged | 当前事实可观察，但不再属于允许的before/after有序前缀 |
| Unknown | 效果或持久事实无法可靠证明，需要人工处置或更强对账 |
| Checkpoint | Base Commit/Tree、目标Tree、Mutation集合和Worktree绑定的不可变证明 |
| Deterministic Commit | 原始Commit正文、SHA-256和预期Git OID在执行前已冻结的Commit |
| Remote Lease | Push使用Expected Remote OID形成的Git `--force-with-lease`旧值条件 |
| Workspace Lease | 本地受管写者之间的Owner/Fencing能力，与Remote Lease不是同一对象 |

## 4. 当前能力边界

| 能力 | 状态 | 当前入口 | 证据边界 |
|---|---|---|---|
| Workspace Transaction规划 | 已实现 | `prepare_workspace_transaction_v2` | POSIX规划测试；Windows观察代码与CI路径 |
| 私有Blob和事务账本 | 已实现 | `SQLiteWorkspaceTransactionStore` | 重开、幂等、篡改和版本测试 |
| 完整Diff | 已实现 | `build_workspace_diff` | 文本、二进制、模式和重命名测试 |
| POSIX普通目录发布 | 已实现/显式装配 | `WorkspaceTransactionRuntime.publish` | 创建、修改、删除、崩溃和Lease测试 |
| Windows本地NTFS普通文件发布 | 原生端口实现候选 | 同一`WorkspaceTransactionRuntime`选择`windows_filesystem` | 原生创建/替换/删除、硬退出、权限和Root身份验证；不以macOS跳过证明支持 |
| Rollback新事务 | 默认产品实现候选 | `rollback_workspace_patch` | 产品要求同Thread来源、新批准及原after精确匹配；原生结果单独验收 |
| Git Repository Binding | 已实现 | `bind_repository` | 干净状态与危险配置测试 |
| 确定性Commit | 已实现 | `plan_commit/commit/reconcile_commit` | 对象写入/Ref更新硬退出测试 |
| 公网Git认证 | 未实现 | Runner不继承完整宿主凭据环境 | 无真实GitHub/GitLab证据 |
| 产品CLI/TUI写链 | POSIX及Windows本地NTFS候选装配 | 同一Catalog/Review/Approval，不支持的卷省略 | 完整Windows编码、Git及发行仍由R4关闭 |
| Worktree/Blob GC | 未实现 | 无 | 长期运行容量风险 |
| Telemetry | 未实现 | 仅账本事实 | 无统一Metric/Trace |

## 5. 模块上下文与信任边界

```mermaid
flowchart LR
    Intent[模型修改意图] --> Host[受信宿主或Patch桥接]
    Host --> Planner[Transaction Planner]
    Workspace[用户Workspace] --> Snapshot[Workspace Snapshot]
    Snapshot --> Planner
    Planner --> Plan[Transaction Plan]
    Planner --> Blobs[(Private Blob CAS)]
    Plan --> Approval[宿主Approval边界]
    Approval --> FS[共享Publish FSM与原生成员端口]
    Approval --> Git[Managed Git Delivery]
    Lease[(Workspace Lease)] --> FS
    Lease --> Git
    Git --> Commit[Local Branch Commit]
    Commit --> Route[Trusted Action Route]
    Route --> Push[Git Push Executor]
    Push --> Remote[(Remote Git Ref)]
```

**图示说明：** 模型或扩展不能直接获得Filesystem Runtime、Git Runner、Store或Lease。受信宿主先把意图
转换为确定的Desired File集合，再由Planner捕获来源事实。普通发布和Git交付都要求Workspace Lease；但
本地Runtime当前只比较调用方传入的批准指纹，不自行读取Approval Store。Push必须额外经过统一Trusted Action Route；
Router持久化批准与运行状态，Commit完成不构成网络授权。

### 5.1 受信输入

- Workspace根、私有状态根和绝对Git可执行文件；
- Desired File集合、Request ID、Transaction/Worktree/Commit ID；
- Commit作者、邮箱、消息、时间和目标Branch；
- 经上层策略批准的Plan Fingerprint；
- Workspace Lease及其Store；
- Push允许协议、Remote旧OID来源和Trusted Action装配。

### 5.2 不可信输入

- 模型生成的路径和文件正文；
- 用户仓库内容、配置、Git Tree、Worktree和Remote配置；
- SQLite和Blob目录读取出的持久Payload；
- Git stdout/stderr、Remote URL、Ref和OID；
- 扩展发起的Push Invocation；
- 文件系统与远端在任意检查窗口中的并发变化。

### 5.3 禁止旁路

1. 不允许模型直接调用`_apply`、`_GitRunner`或SQLite连接；
2. 不允许仅凭Plan Fingerprint字符串推导“已获批准”，宿主必须先完成正式Approval检查；
3. 不允许把Workspace Lease替代文件before/after复核；
4. 不允许把Transaction Plan用于未绑定的Workspace Root；
5. 不允许把Checkpoint批准、Commit批准或已配置Upstream推导为Push批准；
7. 不允许Push异常后按同一Intent自动再次调用`git push`；
8. 不允许把Git工作目录配置、Hook或Filter作为隐式执行能力；
9. 不允许把POSIX直接发布能力外推为Windows普通目录安全写；
10. 不允许公开记录Blob正文、Diff正文、Commit消息、作者邮箱或Remote凭据。

## 6. 包结构与推荐阅读顺序

| 顺序 | 文件 | 关键符号 | 阅读目的 |
|---:|---|---|---|
| 1 | [`contracts.py`](../../src/harnessix/delivery/contracts.py) | `WorkspaceFileVersion`、`WorkspaceMutation` | 理解文件状态和变化最小单元 |
| 2 | 同上 | `WorkspaceTransactionPlan/Record` | 理解Plan、Fingerprint、状态和Cursor |
| 3 | [`planner.py`](../../src/harnessix/delivery/planner.py)、[`planner_v2.py`](../../src/harnessix/delivery/planner_v2.py) | `DesiredWorkspaceFile`、`prepare_workspace_transaction_v2` | 追踪意图如何冻结为Plan与Blob |
| 4 | [`store.py`](../../src/harnessix/delivery/store.py) | `SQLiteWorkspaceTransactionStore` | 理解Blob耐久写和事务事件CAS |
| 5 | [`filesystem.py`](../../src/harnessix/delivery/filesystem.py) | `WorkspaceTransactionRuntime` | 理解逐成员发布、崩溃和对账 |
| 6 | [`diff.py`](../../src/harnessix/delivery/diff.py) | `build_workspace_diff` | 理解文本/二进制/重命名投影 |
| 11 | 同上 | `git_push_descriptor`、`git_push_binding`、`build_git_push_definition` | 理解Route如何直接绑定Executor、资源与恢复模式 |
| 12 | [`test_filesystem.py`](../../tests/delivery/test_filesystem.py) | 效果切点和硬退出夹具 | 对照普通目录恢复语义 |

包根[`__init__.py`](../../src/harnessix/delivery/__init__.py)只提供模块说明，不导出稳定公共API。当前调用者从
具体子模块导入，说明Delivery仍是内部生产库，不是已经承诺兼容性的独立SDK。

## 7. 组件架构

```mermaid
flowchart TB
    subgraph Transaction[Workspace Transaction]
        Contracts[contracts.py]
        Planner[planner.py]
        Store[store.py]
        Filesystem[filesystem.py]
        Diff[diff.py]
    end
    subgraph GitLocal[Managed Git Delivery]
        GitContracts[git_contracts.py]
        GitStore[git_store.py]
        GitRuntime[git.py]
    end
    subgraph GitRemote[External Push]
        Push[git_push.py]
        Trusted[Trusted Action Router]
        Audit[Execution Plan and Action Audit]
    end
    Workspace[Workspace Snapshot and Lease] --> Planner
    Planner --> Contracts --> Store
    Store --> Filesystem
    Store --> Diff
    Store --> GitRuntime
    GitContracts --> GitRuntime --> GitStore
    GitRuntime --> Push
    Trusted --> Audit
    Audit --> Push --> Remote[(Remote Git Ref)]
```

Workspace Transaction合同和Blob是两个本地交付分支的共同输入。普通目录Runtime直接消费Plan和Blob；Git
Runtime把同一Mutation集合转换为Git Tree。Git Push不消费Transaction Record状态，而消费已经存在的本地
Branch/OID与Repository Binding，并通过独立Route执行。

## 8. 总体数据与控制流程

```mermaid
sequenceDiagram
    participant H as Trusted Host
    participant P as Transaction Planner
    participant W as Workspace
    participant S as Transaction Store
    participant A as Approval Boundary
    participant D as Delivery Runtime
    H->>P: desired files and request identity
    P->>W: capture selected source snapshot
    P->>W: read before images and final verify
    P-->>H: immutable plan and private blobs
    H->>S: save plan and blobs
    S-->>H: prepared record
    H->>A: review fingerprint and diff
    A-->>H: approved fingerprint
    H->>D: publish or managed Git flow
    loop each effect boundary
        D->>W: verify fact and lease
        D->>S: persist state or cursor
    end
    D-->>H: terminal record or recoverable state
```

Planner返回的`PreparedWorkspaceTransaction.blobs`仍位于内存；只有`store.save`成功后才具有持久恢复基础。
本地批准机制不属于Delivery Store，调用方必须先将Plan/Diff送入正式审批系统，再把相同Fingerprint传给
Runtime。默认产品通过同一Workspace Patch装配POSIX端口与Windows本地NTFS候选；Git交付仍未进入默认产品。

Windows成员端口、Win32/NT ABI、数据流、类/接口、元数据边界、失败与恢复时序及源码/测试映射统一见
[R4专项详细设计](../changes/m09-r4-windows-native-file-transactions.md)。
该端口不增加第二FSM或Store；Windows模式仅逻辑0644，创建不覆盖，替换需权限一致，恢复只观察。
名称提交固定采用NT同目录源句柄语义；普通观察和删除保持只共享Read，替换源只额外共享Delete，
不共享Write。父链仍固定，名称提交前重核当前叶File ID和before；一旦请求Rename，不清理可能已经成为目标的句柄。
此替换不是对任意不合作同UID写者的原子Compare-and-Swap；未经原生验收的候选不广告Windows商用支持。
Windows执行语义证明采用`windows-ntfs-v2`并绑定NT同目录Rename、替换源共享模式及提交后禁止清理；
不能复用初始Win32候选的执行摘要。POSIX证明及公共Action/Transaction Schema不变。
固定源码的回归、真实原生专项、历史失败与完整发布边界见[验证报告](../validation/windows-native-file-transactions-2026-09-28-v1/README.md)。

## 9. Workspace文件与Mutation合同

所有Delivery合同继承`DeliveryContract`，使用`extra="forbid"`、`frozen=True`、`strict=True`和
`allow_inf_nan=False`。

### 9.1 WorkspaceFileVersion

| 字段 | 类型/限制 | 语义 |
|---|---|---|
| `presence` | `absent/file` | 只支持缺失或普通文件 |
| `sha256` | 文件必填 | 完整正文SHA-256 |
| `size` | 0～8 MiB | 完整正文大小 |
| `mode` | 原代际`0644/0755`；保留权限代际0～0777 | 缺失为空；Windows规划的现存文件统一投影为0644；带setuid/setgid/sticky位的文件拒绝（ADR 0068第2版） |

`absent`必须同时满足摘要为空、大小为0、模式为空；`file`必须同时提供摘要和模式。

### 9.2 WorkspaceMutation

| 字段 | 语义 | 不变量 |
|---|---|---|
| `path` | 1～4096字符逻辑路径 | Plan校验时再按Snapshot平台规范化 |
| `before` | 规划时来源版本 | 发布和对账的旧值条件 |
| `after` | 批准后的目标版本 | 最终效果证明 |

`before == after`被拒绝。新增、修改、删除分别是`absent→file`、`file→file`、`file→absent`。重命名不是
执行原语，而是Diff层对“相同版本的一删一增”的展示推断；普通发布仍执行两个独立Mutation。

## 10. WorkspaceTransactionPlan合同

| 字段 | 类型/来源 | 语义与约束 |
|---|---|---|
| `transaction_id` | UUID | Transaction稳定身份 |
| `request_id` | 1～128字符 | Store级幂等键；当前允许纯空白 |
| `source` | `WorkspaceSnapshot` | Root、cwd、父目录和目标文件来源事实 |
| `mutations` | 1～256个 | 按平台Path Key排序且唯一 |
| `created_at` | 含时区时间 | 规划事实，不参与运行时Clock控制 |
| `fingerprint` | SHA-256 | 除自身外完整Plan的规范摘要 |

Plan拒绝根路径`.`、平台语义重复路径、未排序Mutation、镜像合计超过32 MiB以及任何组件为
`.agents/.codex/.git/.gitattributes/.gitmodules/.harnessix/.lfsconfig`或以`.env`开头的路径。

Transaction Fingerprint同时绑定Snapshot、Request ID、Mutation、时间和ID。它是批准对象身份，不是“批准
已经发生”的证明；Delivery Runtime当前只做字符串相等检查。

## 11. Transaction Planner

### 11.1 输入规范化

`prepare_workspace_transaction_v2`要求非空Desired Mapping、1～128字符Request ID和含时区时间。每个
`DesiredWorkspaceFile`只允许：

- `content=None, mode=None`表示删除；
- 精确`bytes`与普通权限位表示目标文件：模型新建或替换仍只给0644/0755，`edit`与回滚使用现有文件的真实权限。

路径经过Workspace逻辑路径规范化、平台比较去重和控制面拒绝。Planner不创建父目录。POSIX上新建文件的目标
可以位于尚不存在的目录之下：这些目录以`missing`进入来源快照，发布该成员时补建
（[ADR 0137](../adr/0137-create-with-missing-parent-directories.md)，见本文“新建文件时补建缺失的父目录”）；
修改与删除的目标、以及Windows上的全部目标，父目录都必须已经存在且可安全观察。

### 11.2 Snapshot资源集合

快照资源只有两类：

1. 每个目标路径的`write` Observation；
2. Workspace Snapshot自动要求的cwd `read` Observation。

各级父目录的观察编码为父目录历史写入私有CAS（Snapshot v2），不占快照资源。父目录历史可以发现规划到执行
之间父目录被替换或权限变化（目录里无关成员的增减不算，ADR 0143）。快照资源上限256，因此一笔事务最多
255个目标，与目录深浅无关。按第1代快照把每级父目录列为资源的规划器已删除（ADR 0200）。

### 11.3 Before/After与最终复核

对现存普通文件，Planner使用安全Workspace端口再次读取完整正文和模式，并与Snapshot中的内容摘要/大小
交叉核对；对缺失目标生成`absent`。before和after正文都进入按SHA-256去重的内存Blob Mapping。所有
Mutation构造完成后再次执行完整Snapshot验证，防止规划窗口内来源漂移。

```mermaid
sequenceDiagram
    participant H as Host
    participant P as Planner
    participant S as Snapshot Port
    participant F as Safe File Reader
    H->>P: desired mapping and request id
    P->>P: normalize sort and reject protected paths
    P->>S: capture targets and write parent history to CAS
    loop each target
        P->>F: read existing before image when present
        P->>P: compare observation and build before after versions
        P->>P: add content-addressed blobs
    end
    P->>S: verify complete snapshot again
    P->>P: derive immutable plan fingerprint
    P-->>H: PreparedWorkspaceTransaction
```

### 11.4 当前输入错误边界

部分类型错误和最终Pydantic合同错误没有统一映射为`KernelError`。例如非Mapping、错误Target对象、某些
时间边界或父目录使Snapshot资源数超限时，调用者可能收到Python/Pydantic异常或Workspace错误。产品协议
接线前需要统一错误投影。

## 12. 私有Blob与Workspace Transaction Store

### 12.1 Blob耐久写

`SQLiteWorkspaceTransactionStore.save`先按Digest排序保存全部Blob，再写Transaction记录。Blob文件名为
64位小写SHA-256，单个不超过8 MiB。新Blob写入流程为：

1. 在私有`blobs/`创建唯一临时文件；
2. 分块写入并`fsync`文件；
3. `os.replace`到Digest目标；
4. POSIX上`fsync`Blob目录；
5. 重新以`O_NOFOLLOW`读取并校验类型、Owner、0600、大小和摘要。

已存在Blob必须重新读取并与正文相等。Blob正文不进入Plan JSON，但Store保存完整用户代码，必须按高敏感
源码数据保护。

### 12.2 SQLite Schema

```mermaid
erDiagram
    DELIVERY_METADATA {
        text key PK
        text value
    }
    WORKSPACE_TRANSACTIONS {
        text transaction_id PK
        text request_id UK
        text plan_fingerprint
        text state
        integer sequence
        text payload
    }
    WORKSPACE_TRANSACTION_EVENTS {
        text transaction_id FK
        integer sequence PK
        text state
        text payload
    }
    WORKSPACE_TRANSACTIONS ||--o{ WORKSPACE_TRANSACTION_EVENTS : appends
```

存储版本：新库为"2"，保存第一条带父目录历史的记录后为"3"，保存第一条保留权限代际的记录后为"4"；0.10.0b1之前的
"1"打开时以`delivery_store_version`拒绝（ADR 0200）。数据库启用Foreign Key、WAL、`synchronous=FULL`和5秒busy timeout。POSIX私有目录、
Blob目录和数据库分别校验0700/0700/0600。Windows没有模块内DACL配置。

### 12.3 Save与CAS Transition

- `request_id`唯一；相同Request只有Transaction ID和完整Plan都相等时返回现有当前记录；
- 初始Record和sequence 0事件在`BEGIN IMMEDIATE`中原子插入；
- Transition要求完整当前Payload、State和Sequence与数据库一致；
- Updated Record必须保持Plan，Sequence恰好加一，Cursor不回退且State边合法；
- 当前投影和新事件在一个SQLite事务中提交。

Blob保存早于记录事务；数据库写失败可能留下未引用Blob。当前没有引用计数或GC。

### 12.4 持久完整性边界

加载时Store校验Pydantic合同、冗余列、当前Sequence事件和事件总数`sequence + 1`。事件没有前序Hash或
签名，加载也不重放检查每个历史Payload与状态边。因此它能发现常见损坏和缺事件，但不是防同UID篡改的
不可变审计链。

## 13. WorkspaceTransactionRecord状态机

```mermaid
stateDiagram-v2
    [*] --> prepared
    prepared --> publishing: publish after snapshot verify
    prepared --> diverged: unowned effect or explicit conflict
    prepared --> unknown: fact unavailable
    publishing --> publishing: member cursor advances
    publishing --> interrupted: recoverable before after prefix
    publishing --> published: all members confirmed after
    publishing --> diverged: third fact or order conflict
    publishing --> unknown: effect cannot be proven
    interrupted --> publishing: approved resume
    interrupted --> published: all after during reconcile
    interrupted --> diverged: fact conflict
    interrupted --> unknown: fact unavailable
```

| 状态 | Cursor/时间要求 | 可继续性 |
|---|---|---|
| `prepared` | sequence=0、cursor=0、无started | 可首次执行 |
| `publishing` | sequence>0、有started、无finished | 必须先对账再继续 |
| `interrupted` | 同上 | before/after有序前缀已证明，可恢复 |
| `published` | cursor=Mutation数、有started/finished | 终态，表示历史发布完成 |
| `diverged` | 有started/finished | 终态，事实已偏离可恢复集合 |
| `unknown` | 有started/finished | 终态，效果无法可靠证明 |

`published/diverged/unknown`不可迁出。`published`后的`publish/reconcile`直接返回历史Record，不重新证明
当前文件仍保持after；后续用户修改不会改写已经完成的历史事实。

## 14. POSIX普通Workspace发布

`WorkspaceTransactionRuntime.publish`的入口顺序为：

1. 加载Transaction并比较Approval Fingerprint；
2. 本节描述POSIX端口，要求Plan平台和宿主一致；Windows原生成员实现见R4专项设计；
3. 已发布直接返回，风险终态拒绝；
4. 校验Lease Workspace ID并调用`assert_current`；
5. `prepared`时完整验证Snapshot，再进入`publishing`；
6. 非prepared时先`reconcile`，仅`interrupted`可恢复；
7. 对Cursor之后的每个Mutation重新校验Lease和当前File Version；
8. 当前为after则只推进Cursor；当前不是before则终结为diverged；
9. 当前为before时调用安全父目录端口执行删除或同目录临时文件替换；
10. 提交后观察after并推进Cursor；全部完成后进入published。

```mermaid
sequenceDiagram
    participant H as Host
    participant R as WorkspaceTransactionRuntime
    participant L as Lease Store
    participant S as Snapshot Port
    participant F as POSIX Filesystem
    participant J as Transaction Store
    H->>R: publish transaction approval and lease
    R->>L: assert current owner and fence
    R->>S: verify source snapshot for prepared record
    R->>J: prepared to publishing
    loop cursor to final mutation
        R->>L: assert lease before member
        R->>F: observe current version
        alt current equals after
            R->>J: advance cursor only
        else current equals before
            R->>F: apply delete or same-directory replace
            R->>F: observe and prove after
            R->>J: advance cursor
        else third fact
            R->>J: mark diverged
        end
    end
    R->>J: mark published
```

### 14.1 安全父目录定位

`_parent`复用`tools.workspace.Workspace`：从保留Root FD逐段`lstat/openat`，拒绝链接、跨设备、非目录和
身份变化，并在作用域结束时复核Root与父目录链。目标只允许普通单链接文件或缺失。新建文件的成员以
`create_missing=True`进入：缺失段先`mkdir`（不跟随链接）再走同一套检查；其余成员遇到缺失段时，
观察结果是“文件不存在”。

### 14.2 创建与替换

新正文从Blob Store读取，在目标同目录创建唯一0600临时普通文件，完整写入、`fchmod`为记录的权限并
`fsync`。第二次观察目标仍等于before后，使用`os.replace`提交，再`fsync`父目录。删除在before复核后
使用`unlink`并`fsync`父目录。

### 14.3 精确竞态边界

当前实现是“提交前乐观检查”，不是内核原子Compare-And-Swap。第二次`_observe_at`与`os.replace`或
`unlink`之间仍存在窗口：外部非协议写者若在该窗口替换目标，Delivery可能覆盖或删除新对象，且最终after
观察无法证明被覆盖的中间事实。Workspace Lease只能协调遵守同一协议的写者。该缺口必须在生产默认写链
开放前通过平台原子能力、FD绑定提交或受管Git Worktree策略闭环。

## 15. 普通Workspace对账与恢复

`reconcile`一次观察所有Mutation路径，并分类为before、after或第三事实：

| 当前事实 | Record状态 | 结果 |
|---|---|---|
| 全部after | `prepared` | `diverged/delivery_unowned_effect`，拒绝认领无账本效果 |
| 全部after | 其他非终态 | `published` |
| 全部before | `prepared` | 保持prepared |
| 全部before | `publishing` | `interrupted`，cursor=0 |
| after为严格前缀、before为剩余后缀 | `publishing` | `interrupted`，cursor=前缀长度 |
| 与现有`interrupted.cursor`一致 | `interrupted` | 原Record不变 |
| before/after顺序交错 | 任意非终态 | `diverged/delivery_order_diverged` |
| 任一路径为第三版本 | 任意非终态 | `diverged/delivery_source_changed` |
| 观察本身失败 | 任意 | 抛稳定错误；当前并不总是落盘为unknown |

父目录不存在的成员观察为`absent`，不属于观察失败（ADR 0137）：尚未补建目录的新建成员算before，
目录在中途消失的已有文件成员算第三事实。

```mermaid
flowchart TD
    Load[load nonterminal record] --> Observe[observe every mutation]
    Observe --> AllAfter{all after}
    AllAfter -- yes and prepared --> Unowned[diverged unowned effect]
    AllAfter -- yes and started --> Published[published]
    AllAfter -- no --> Known{every fact is before or after}
    Known -- no --> Diverged[diverged source changed]
    Known -- yes --> Prefix{after is exact prefix}
    Prefix -- no --> Order[diverged order conflict]
    Prefix -- yes --> Prepared{record is prepared}
    Prepared -- yes --> Keep[keep prepared]
    Prepared -- no --> Interrupted[interrupted at prefix length]
```

发布阶段的`KernelError`会触发一次对账；如果对账证明全部完成则返回published，否则保留对账结论并重新
抛出原错误。非`KernelError`和进程硬退出依靠重启后的显式`reconcile`。

## 16. Rollback语义

### 16.1～16.4 宿主回滚API（已删除）

宿主组件API`WorkspaceTransactionRuntime.build_rollback`从未进入默认stdio/SDK工具目录，只有测试调用，已于2026-11-30删除。
它的根身份绑定修正、验证报告与“第三内容成为新before”的语义只是历史记录，见
[验证报告](../validation/rollback-workspace-binding-2026-09-30-v1/README.md)。产品回滚只有16.5的`rollback_workspace_patch`。

### 16.5 正式产品回滚总体与详细接线

[`rollback_workspace_patch`](../../src/harnessix/delivery/rollback_action.py)采用独立Tool Binding，
只接受本认证Thread成功`apply_patch_batch`返回的原事务UUID；不接受正文、根或原批准。
[`authorize_workspace_rollback`](../../src/harnessix/product_actions/workspace_rollback.py)先核对原调用的
Thread/Turn/Call确定性ID、配对成功效果、Router成功终态以及原Patch计划/事务，之后才允许逆向规划。
跨Thread、Fork继承调用和未知UUID拒绝，不读取原Blob，不创建新Route。

纯Resolver从原File Version构造原after到before的资源，不限制原Blob编码；Review从原私有Blob
构造目标，复用原Planner并精确匹配每个版本，完整Diff由原Session Artifact发布器生成。
新的Action/Transaction ID及Fingerprint要求新批准；第三内容、存在性或模式漂移均拒绝。
原修改已撤销也属于前置版本冲突；尚未批准的冲突Route持久变为denied，不进入Executor或假报UNKNOWN。

[`WorkspaceTransactionActionExecutor`](../../src/harnessix/delivery/transaction_action_executor.py)
抽取原Patch单租约、逐成员发布和只观察恢复逻辑。原Patch构造签名保持；回滚只提供自己的计划加载器。
等待未批准取消仅在pending_approval下证明零执行，使用无虚构效果的普通cancelled结果；
已批准或开始执行仍沿原保守UNKNOWN恢复，不以取消意图证明文件未改。
部分硬退出保持人工处置；全after但Cursor未完成时只更新对账事实，不重写文件。
逆向事务发布后、仍持有租约时，Executor的`after_publish`收尾删除原Patch补建且此刻为空的父目录（ADR 0137）。

完整接口、字段、时序、伪代码、失败与兼容见[专项详细设计](../changes/m09-r4-product-patch-rollback.md)，
[产品与默认SDK测试](../../tests/product_actions/test_product_patch_rollback.py)、
[硬退出及完整备份恢复](../../tests/product_runtime/test_product_rollback_sdk.py)使用正式Key、Store和文件端口。
[验证包](../validation/product-patch-rollback-2026-09-30-v1/README.md)区分本地结果与新候选原生待验。
无新DB或迁移，原事务与Blob仍由原六库完整产品备份覆盖；不关闭R1/R4或Git交付缺口。

## 17. Diff生成

`build_workspace_diff`从Plan和Blob Store生成`WorkspaceDiffDocument`：

- 一删一增且完整`WorkspaceFileVersion`相同，且只有一个候选时推断为`renamed`；
- NUL或非法UTF-8任一出现即视为二进制；
- 文本使用`difflib.unified_diff`生成完整Patch；
- 模式变化单独写`new/deleted/old/new file mode`；
- 事务要补建的父目录在全部文件段之前各占一行`new directory <路径>`（ADR 0137）；没有新目录时正文不变；
- 二进制文本段只写before/after摘要，结构化Entry仍含完整大小与模式；
- Entry按原路径/目标路径排序；正文记录UTF-8字节数和SHA-256；
- 文档正文上限64 MiB，不做分页或模型视图裁剪。

```mermaid
flowchart LR
    Plan[Transaction Plan] --> Pair[match exact delete and add]
    Blob[(Private Blob CAS)] --> Decode[UTF-8 and NUL classification]
    Pair --> Entries[Structured Diff Entries]
    Decode --> Text[Unified text or binary summary]
    Entries --> Document[WorkspaceDiffDocument]
    Text --> Document
    Document --> Review[Host review or Artifact boundary]
```

模块本身只返回包含完整正文的内存对象，不自动写入Artifact Store，也不生成有界模型视图。调用者必须在
审批UI、协议和日志边界避免直接暴露超大或敏感Diff。多个相同内容新增会使重命名推断保持保守，不选择
歧义候选。重命名展示不改变执行时的两个Mutation及其中断语义。

## 18–26. 已移出主干的内置Git交付

受管Git Worktree、Checkpoint、确定性Commit、Git Delivery Store与单Ref Push不在1.0范围内。其源码、测试和
接口描述已自主干移除，完整保留在标签`archive/parked-features-b62`；决策见
[ADR 0192](../adr/0192-parked-features-leave-main-and-stay-under-an-archive-tag.md)。本文其余章节只描述仍在
主干的Workspace事务、Diff、回滚与受管Patch交付；用户提交代码经批准的沙箱外命令完成。

## 27. 跨Store一致性与事务边界

Delivery路径涉及最多六个独立事实域：

| 事实域 | 持久位置 | 原子范围 |
|---|---|---|
| Transaction Plan/Record/Event | `transactions.db` | 单SQLite事务 |
| before/after正文 | `blobs/<sha256>` | 单文件原子替换；先于Plan记录 |
| Workspace Owner/Fence | Lease DB | 单Lease行事务 |
| Git Object/Ref/Worktree | Git Common Directory与受管路径 | Git单命令或对象内容寻址语义 |
| Push Route/外部Action | Execution Plan、Action Audit与Remote Ref | 两个SQLite Store分别事务；Remote使用Git CAS |

```mermaid
flowchart LR
    Tx[(Transaction DB)] -. no cross-store transaction .- Blob[(Blob Directory)]
    Tx -. no cross-store transaction .- Lease[(Lease DB)]
    Tx -. no cross-store transaction .- GitDB[(Git Delivery DB)]
    GitDB -. reconcile by facts .- GitFS[(Git Objects and Refs)]
    GitFS -. remote CAS .- Remote[(Remote Ref)]
    Remote -. reconcile by stable intent .- Action[(Execution Plan and Action Audit)]
```

系统不使用分布式事务，而使用“先持久意图、再效果、再持久证明”和事实对账。当前Git流程读取Transaction
Plan/Blob但不推进Workspace Transaction Record，后者通常保持`prepared`；Git Worktree/Checkpoint/Commit
账本才是该分支的执行真相。调用者不能把两个Record状态混为同一生命周期。

任何跨Store写失败都可能留下不可达Plan、孤立Blob、已写Git对象或已完成远端效果。恢复必须从各自稳定ID
读取事实，不得删除证据或按异常重放外部效果。

## 28. 并发与竞态模型

| 竞态 | 当前控制 | 剩余边界 |
|---|---|---|
| 相同Request重复规划 | `request_id`唯一+完整Plan相等 | Blob可能先成为孤儿 |
| 两Owner推进同Transaction | 完整Payload/Sequence CAS | 无显式Transaction Owner Lease，使用Workspace Lease协作 |
| 用户在规划后改文件 | Snapshot执行前复核 | POSIX最终observe到replace/unlink仍有窗口 |
| Lease在多文件中途过期 | 每个普通FS成员前检查 | 成员提交内部和状态写后未再原子绑定Fence |
| 状态写在文件效果后失败 | before/after对账和Cursor | 观察失败可能未落unknown |
| 同名外部文件在提交窗口替换 | 二次observe | 非原子旧对象CAS，可覆盖并发新对象 |
| Worktree注册后进程退出 | creating状态+Git登记对账 | 无自动清理和Owner Lease |
| Checkpoint期间Lease过期 | 仅入口检查 | 长Checkpoint可越过有效期继续写对象/Worktree |
| Branch并发创建 | `update-ref`全零旧值CAS | Commit对象可能成为不可达垃圾 |
| Commit返回丢失 | OID正文+Ref对账 | Git命令超时后的子进程树边界有限 |
| Remote并发更新 | Expected OID+force-with-lease | Expected OID来源尚无正式观察合同 |
| Push响应丢失 | UNKNOWN后只读对账 | 网络长期不可用需人工/运维恢复 |
| 历史事件篡改 | 当前事件+计数+Payload Digest | 无全链Hash或签名 |

## 29. Timeout、取消与资源释放

| 组件 | Timeout | 取消 | 资源释放 |
|---|---|---|---|
| Planner/Snapshot | POSIX底层ReadOperation单次时限 | 无统一外部Token | Context Manager关闭FD/Handle |
| Transaction Store | SQLite busy 5秒 | 同步不可取消 | 显式close/context manager |
| POSIX Publish | 无整体Deadline | 同步不可取消 | FD与临时文件finally清理 |
| Diff | 无Deadline | 同步不可取消 | 内存对象 |
| Git本地命令 | 默认20秒 | 无协作Token | `subprocess.run`结束后回收直接子进程 |
| Git Remote读取 | 60秒 | 无协作Token | 同上 |
| Git Push | 120秒 | Async只把同步调用放入线程 | 线程内Git命令无法因Task取消安全中止 |
| Git Store | SQLite busy 5秒 | 同步不可取消 | 显式close/context manager |

Git命令没有独立Process Group/Job Object Owner合同，超时和Task取消不等同完整后代树清理。Push Async包装
使用`asyncio.to_thread`，上层取消Task时同步线程和Git命令可能继续执行。Trusted Action Router会把Route
记为unknown并重新抛出取消；后台线程仍可能在取消后完成Push，因此调用方只能等待线程自然结束或稍后按Remote
Ref事实执行Reconcile，不能据取消异常推导“未发生效果”。当前尚无Push取消与后代清理专项测试。

## 30. 错误分类与恢复建议

### 30.1 Transaction/Store

| 错误码 | 触发 | 恢复 |
|---|---|---|
| `delivery_plan_invalid/no_change/plan_limit` | 输入、无变化、大小不合法 | 修正意图并重新规划 |
| `delivery_path_denied/metadata_unsupported` | 控制路径、根/目录、模式不支持 | 缩小能力，不自动放宽 |
| `delivery_source_changed` | Snapshot或before事实漂移 | 丢弃旧批准，重新规划 |
| `delivery_request_conflict/transaction_conflict` | 幂等身份错绑 | 使用原Record或新Request ID |
| `delivery_store_version/store_corrupt` | 未知Schema或Payload/事件损坏 | 停止写入，恢复受信备份 |
| `delivery_blob_invalid/conflict/corrupt` | Blob摘要、类型、权限或正文错误 | 停止执行，修复私有Store |
| `delivery_transition_invalid/transaction_stale` | 非法状态边或并发推进 | 重载Record并对账 |
| `delivery_approval_mismatch` | 指纹不相等 | 返回审批层，不复用旧批准 |
| `workspace_lease_lost` | Owner/Fence/Expiry失效 | 停止效果，获取新Lease后对账 |
| `delivery_effect_unknown` | 提交后无法证明after | 不重放，人工/增强对账 |
| `delivery_platform_unsupported` | Windows普通目录发布 | 使用受管Git路径或等待原生端口 |

### 30.2 Git本地

| 错误族 | 语义 |
|---|---|
| `git_executable_* / git_process_failed / git_command_failed` | Git身份、启动、超时、返回码或输出上限 |
| `git_repository_* / git_binding_changed` | Root、Common Directory、HEAD、Status、Config或实现漂移 |
| `git_*_unsupported` | Filter、Attributes、Submodule、LFS、Sparse或Alternates被拒绝 |
| `git_worktree_*` | Path、登记、Binding、状态或对账冲突 |
| `git_checkpoint_*` | Base Tree、目标Tree、物化或持久身份不一致 |
| `git_commit_* / git_ref_changed` | Commit合同、对象、Branch Ref、状态或批准不一致 |
| `git_delivery_store_*` | Git SQLite版本、损坏或私有目录失败 |

部分Git Runtime方法以终态Record返回`diverged/unknown`，部分路径抛`KernelError`；产品协议必须统一把终态和
异常投影为用户可理解、可恢复且不泄露宿主细节的结果。

### 30.3 Git Push

| 错误/结论 | 语义 | 后续 |
|---|---|---|
| `git_push_intent_invalid` | Ref、Remote、OID或幂等输入无效 | 重新构造Intent |
| `git_repository_changed/git_remote_changed/git_push_local_changed` | 本地批准事实漂移 | 新Plan和新批准 |
| `git_push_remote_changed` | 远端旧OID不符 | 刷新远端观察并重新审批 |
| `git_push_non_fast_forward` | 快进策略失败 | 不自动Force；显式新策略 |
| `git_push_rejected` | 命令失败且远端未变化 | 可按修正原因重新规划 |
| `git_push_uncertain`或`UncertainEffectError` | 调用后事实非预期/不可读 | 只Reconcile |
| `git_push_not_applied` | 对账证明仍为旧OID | 确定失败 |
| `git_push_remote_diverged` | 第三OID | 人工处置 |

## 31. 安全分析

### 31.1 已实现控制

- 严格、冻结、自摘要的Plan/Record/Binding/Checkpoint/Commit/Push合同；
- Workspace规范路径、父目录选择、链接/硬链接拒绝和来源Snapshot；
- 控制面、Secret路径和Git元数据写入拒绝；
- 私有Blob、文件权限、摘要重读和SQLite冗余列交叉校验；
- Workspace Lease与逐成员Fencing；
- POSIX Root FD和同目录耐久临时文件；
- Git可执行文件身份、固定argv、空白环境Allowlist和协议Allowlist；
- 干净Repository、无Hook/Filter/外部Config/Submodule/LFS/Sparse/Alternates；
- 确定性Commit正文与新Branch Ref零旧值CAS；
- Remote URL去凭据、规范Host/Path和单Ref Force-With-Lease；
- Push必须通过统一Route、持久Approval和Action Audit；
- 非幂等远端效果不确定时进入UNKNOWN，只读对账。

### 31.2 当前安全缺口

| 风险 | 当前影响 | 处置方向 |
|---|---|---|
| POSIX目标检查到替换/删除非原子 | 外部写者可在极小窗口被覆盖 | 内核CAS能力、绑定FD提交或默认受管Worktree |
| 本地Runtime只比较Fingerprint | 持有Plan的受信代码可自报批准 | 产品统一接入Execution Approval Store/Trusted Route |
| Worktree创建未重验完整Workspace Snapshot | 非Git Binding覆盖的Snapshot变化可能不使批准失效 | 创建前调用Snapshot Verify并补漂移测试 |
| Reconcile Worktree可执行Reset但无Lease | 直接恢复入口可修改受管路径 | 拆只读Observe与Authorized Repair |
| Checkpoint仅入口校验Lease | 长操作可能越过Lease继续写 | 阶段复核/续租和可中断Owner |
| Worktree路径仅合同绝对、不绑定Store Root | 私有DB被重写后可指向其他绝对路径 | 合同加入State Root摘要与运行时Containment复核 |
| Event无Hash链/签名 | 同UID篡改历史不一定被发现 | 前序Hash、Checkpoint签名或受控远端审计 |
| 同UID宿主可改Store/Git对象 | 本地文件权限不抵御同UID恶意进程 | 进程隔离、独立Service身份和权限边界 |
| Public Push认证未实现 | 无法安全使用真实私有Remote | Secret Scope、SSH Known Hosts、Agent/Keychain适配 |
| Push取消时线程继续且内层Action可停在running | Route为unknown但Effect Action未立即进入可对账态 | 可取消Process Owner和跨账本取消恢复协调 |
| Remote旧OID来源未建合同 | 调用方可误用过期或未授权观察 | 独立Remote Read Action和Observation Fingerprint |
| 完整Diff/Commit数据误记录 | 源码、PII或Secret可泄露 | Artifact权限、脱敏、模型视图和日志Guard |

## 32. 数据、隐私与保留

| 数据 | 保存位置 | 敏感性 | 当前保护/缺口 |
|---|---|---|---|
| 逻辑路径、Snapshot摘要、Mutation | Transaction Payload | 项目结构敏感 | 私有DB；无字段加密/TTL |
| before/after完整正文 | Blob目录 | 高敏源码/可能含Secret | 0600+Hash；无加密、TTL、GC |
| 完整Diff正文 | 调用进程内存 | 高敏源码 | 不自动持久；调用者可能误日志 |
| Worktree绝对路径 | Git Plan Payload | 机器环境敏感 | 私有DB；无路径Token化 |
| Commit作者/邮箱/消息 | Git Commit Spec/DB与Git对象 | PII/业务内容 | 无脱敏；属于交付必要数据 |
| Repository/Remote路径 | 仅摘要进入Binding/Intent | 可离线枚举 | SHA-256不等同匿名化 |
| Remote URL凭据 | 明确拒绝 | Secret | 不进入合同/argv |
| Push OID/Ref | Intent、Receipt、Audit | 项目元数据 | 私有Store；Metric不得作高基数Label |

Store没有Retention、Secure Delete、Backup、Export或Key Rotation。Blob以内容Hash去重意味着相同正文跨
Transaction共享文件；删除一个Transaction时不能直接删除其Blob。正式多用户部署必须按Tenant/Workspace
隔离状态根，并建立引用扫描、保留策略和加密边界。

## 33. 可观测性

Delivery包当前没有直接统一Trace或Metric。可诊断事实主要来自持久Record、Error Code、Cursor、Fingerprint、
Git OID和Action Audit。

| 阶段 | 建议低基数信号 | 禁止默认记录 |
|---|---|---|
| Plan | 目标数、before/after字节Bucket、平台、耗时、错误码 | 路径、正文、Diff |
| Blob | 命中/新增数、写入字节Bucket、校验失败 | Digest作为Metric Label、正文 |
| Publish | State、Cursor Bucket、恢复次数、Lease Lost、耗时 | 文件名、绝对Root |
| Git | 命令类别、返回类别、超时、Worktree/Commit状态 | argv中的路径/Ref全文、stderr原文 |
| Push | Force Mode、协议、结果类别、UNKNOWN/对账次数 | Remote URL、Host、Ref、OID、凭据 |
| Store | CAS冲突、Corrupt、Busy、Schema版本 | Payload正文 |

Trace可在受限属性中记录Transaction/Plan/Route ID，但Metric Label保持低基数。Git stderr可能包含Remote URL、
用户名或服务器信息，当前Runtime只返回固定中文错误而不暴露stderr，这一边界应保持。

## 34. 重点类与生命周期

| 符号 | 职责 | 生命周期 | 并发/资源边界 |
|---|---|---|---|
| `DesiredWorkspaceFile` | 内存目标正文 | 单次规划 | 正文`repr=False`，仍在内存 |
| `PreparedWorkspaceTransaction` | Plan+Blob Mapping | Save前短生命周期 | Mapping只读，正文未耐久前不可恢复 |
| `WorkspaceTransactionPlan` | 不可变批准对象 | 长期持久 | 可跨进程JSON传递 |
| `WorkspaceTransactionRecord` | 当前执行投影 | CAS状态机 | Sequence防并发推进 |
| `SQLiteWorkspaceTransactionStore` | Plan/Event/Blob持久化 | 长期连接，必须close | 多进程靠SQLite；同实例未声明线程安全 |
| `WorkspaceTransactionRuntime` | POSIX发布与Rollback | 宿主装配生命周期 | 无内部Owner线程或取消Token |
| `WorkspaceDiffDocument` | 完整Diff | 短生命周期/可外置Artifact | 最多64 MiB UTF-8 |
| `_GitRunner` | 固定Git子进程能力 | Git/Push Runtime生命周期 | 身份每次复核；无进程树Owner |
| `git_push_descriptor/git_push_binding` | 固定模型合同、风险与恢复身份 | Definition构造时 | Tool版本绑定实现和Schema摘要 |
| `build_git_push_definition` | 绑定仓库根、Resolver与Executor | 受信宿主装配生命周期 | 规划Workspace必须精确匹配 |

## 35. 公共接口合同

| 接口 | 前置/后置 | 幂等与顺序 | Timeout/取消 | 权限边界 |
|---|---|---|---|---|
| `prepare_workspace_transaction_v2` | 安全Root、目标、Request、CAS端口；返回Plan+Blob | 稳定输入可确定内容，但默认ID/时间随机 | 经`checkpoint`取消与限时 | 受信Planner |
| `TransactionStore.save` | Blob完整；返回prepared或现有当前Record | Request ID幂等 | SQLite 5秒 | 私有状态根 |
| `TransactionStore.transition` | 相邻合法Record | 完整Payload CAS | 同步 | Runtime专用 |
| `build_workspace_diff` | Plan Blob均存在 | 纯读取确定性输出 | 无Deadline | 完整源码读取 |
| `WorkspaceTransactionRuntime.publish` | 指纹、Lease、POSIX Root | Published重复返回；中断先对账 | 无整体取消 | 必须由已批准宿主调用 |
| `reconcile` | Transaction ID和Root | 事实收敛，不回退Cursor | 无 | 当前可推进Record |
| `bind_repository` | 绝对精确干净Git Root | 同事实确定Binding | 每命令20秒 | 固定Git能力 |
| `plan_commit` | Checkpoint、新Branch和作者信息 | Commit正文确定 | 多命令 | 只读计算OID |
| `commit/reconcile_commit` | Spec指纹、Binding、Lease | 对象内容寻址+Ref CAS | 多命令 | 创建本地Branch |
| `prepare_intent` | Local Ref、Remote配置和旧OID | 构造不可变Intent | 本地命令 | 不连接Remote |

## 36. 核心业务逻辑伪代码

### 36.1 Transaction规划

```text
prepare(root, desired, request, platform):
    validate request and desired file contracts
    normalize and platform-sort target paths
    reject root, duplicates and protected components
    build write target plus read parent resource set
    snapshot = capture selected workspace facts
    for each target:
        derive before from safe current read or absent
        derive after from desired content or absent
        reject no-op and store both bodies by sha256
    verify snapshot again
    derive immutable plan fingerprint
    return plan plus private blob mapping
```

### 36.2 POSIX逐成员发布

```text
publish(transaction, root, approval, lease):
    load record and require exact plan fingerprint
    require POSIX and current workspace lease
    if prepared:
        verify full source snapshot
        persist publishing cursor zero
    else:
        reconcile filesystem facts
        continue only from interrupted
    for each mutation after cursor:
        assert lease
        current = safely observe target
        if current equals after:
            persist next cursor
            continue
        if current differs from before:
            persist diverged and stop
        safely write temp plus fsync then replace, or unlink
        if current target cannot be proven after:
            persist unknown and stop
        persist next cursor
    persist published
```

## 37. 源码与测试映射

| 设计元素 | 源码 | 关键符号 | 测试 | 测试符号/证明 |
|---|---|---|---|---|
| 多文件Plan和Blob | [`planner_v2.py`](../../src/harnessix/delivery/planner_v2.py) | `prepare_workspace_transaction_v2` | [`test_planner.py`](../../tests/delivery/test_planner.py) | `test_prepares_complete_multi_file_plan_and_private_blob_set` |
| 控制路径拒绝 | 同上 | `_protected` | 同上 | `test_planner_rejects_control_plane_and_secret_paths` |
| 规划最终复核 | 同上 | `verify_workspace_snapshot` | 同上 | `test_planner_detects_source_change_during_final_recheck` |
| Blob/Event/CAS | [`store.py`](../../src/harnessix/delivery/store.py) | `SQLiteWorkspaceTransactionStore.save`、`SQLiteWorkspaceTransactionStore.transition`、`SQLiteWorkspaceTransactionStore.blob` | [`test_store.py`](../../tests/delivery/test_store.py) | `test_store_persists_blobs_events_and_progressed_idempotency` |
| Store损坏关闭 | 同上 | `SQLiteWorkspaceTransactionStore._decode`、`SQLiteWorkspaceTransactionStore._initialize` | 同上 | `test_store_rejects_request_conflict_and_blob_tampering`、`test_store_fails_closed_on_unknown_version_and_payload_corruption` |
| 完整Diff | [`diff.py`](../../src/harnessix/delivery/diff.py) | `build_workspace_diff` | [`test_diff.py`](../../tests/delivery/test_diff.py) | `test_diff_covers_text_binary_mode_and_exact_rename` |
| POSIX发布 | [`filesystem.py`](../../src/harnessix/delivery/filesystem.py) | `WorkspaceTransactionRuntime.publish` | [`test_filesystem.py`](../../tests/delivery/test_filesystem.py) | `test_publish_create_modify_delete_and_idempotent_result` |
| Snapshot漂移 | 同上 | `verify_workspace_snapshot` | 同上 | `test_source_drift_before_first_effect_preserves_workspace` |
| 效果后崩溃恢复 | 同上 | `reconcile`、`_fault` | 同上 | `test_reconcile_effect_after_crash_and_resume_remaining_members`、`test_real_process_exit_after_replace_reconciles_without_repeating_effect` |
| 顺序/第三事实 | 同上 | `reconcile` | 同上 | `test_reconcile_rejects_unowned_or_out_of_order_effects` |
| Lease中途过期 | 同上 | `_assert_lease` | 同上 | `test_expired_lease_stops_before_next_member_effect` |
| Approval/Fencing | 同上 | `WorkspaceTransactionRuntime.publish`、`WorkspaceTransactionRuntime._assert_lease` | 同上 | `test_approval_and_fencing_mismatch_fail_before_effect` |
| 危险Git配置 | 同上 | `_reject_unsafe_configuration` | 同上 | `test_dirty_repository_and_configured_filter_fail_closed`、`test_git_repository_control_planes_fail_closed` |
| 未批准旁路 | 同上 | `TrustedActionRouter.execute` | 同上 | `test_git_push_cannot_execute_before_router_approval` |
| URL/argv/输出边界 | 同上 | `canonical_git_remote_url`、`_decode_single_line` | 同上 | `test_remote_url_rejects_protocol_credentials_and_ambiguous_paths`、`test_prepare_intent_rejects_unsafe_command_fields_before_git_runs` |

## 38. 测试设计与验证范围

### 38.1 定向回归

```bash
uv run pytest \
  tests/delivery \
  tests/workspace \
  tests/trusted_actions/test_router.py \
  tests/trusted_actions/test_schemas.py \
  tests/execution/test_plans.py \
  tests/governance/test_product_runtime_convergence.py
```

普通Filesystem测试在非POSIX平台Skip；Git测试要求本机存在Git。Push场景使用本地bare remote并显式开启
`file`协议，不发生公网访问、不验证凭据、TLS、SSH Host Key或企业代理。Windows CI能证明Git合同和受管
Worktree路径，不证明Windows普通目录发布。

### 38.2 当前测试缺口

- POSIX目标在最终observe与replace/unlink之间被外部替换的确定性竞态；
- Rollback面对原after之外第三内容的产品语义；
- Worktree创建前完整Workspace Snapshot漂移而Git Binding仍相等；
- Checkpoint期间Lease过期、被新Owner接管或SQLite不可用；
- 256 Mutation与父目录资源扩张后的稳定错误投影；
- Blob写成功但Transaction DB失败后的GC；
- Worktree、Admin记录、临时Index、不可达Git对象和终态记录清理；
- Store旧事件Payload篡改、Event State边伪造和Hash链；
- 磁盘满、fsync失败、WAL损坏、备份恢复和Schema Migration；
- 网络文件系统、APFS大小写模式、Linux多文件系统和Windows不同Git版本；
- Git LFS/Filter/Attributes拒绝的大小写、编码和复杂配置攻击；
- Push Task取消、内层Effect Action停在running、Git后代进程泄漏和120秒超时后UNKNOWN收敛；
- HTTPS/SSH真实Remote、认证轮换、Known Hosts、代理和限流；
- Force-With-Lease第三方并发更新和非快进多分支矩阵；
- Expected Remote OID受控观察与Approval绑定；
- Workspace Transaction、Diff、Worktree、Checkpoint和Commit Schema自动漂移测试；
- 默认产品从模型修改、Diff审批到本地Commit/Push的端到端场景。

## 39. Schema、版本与兼容

Delivery的公共合同在`spec/`下各有一份生成的JSON Schema，同一合同的各个版本并存：

| 合同 | 版本 |
|---|---|
| Workspace文件版本 | [`v1`](../../spec/workspace-file-version-v1.schema.json)、[`v2`](../../spec/workspace-file-version-v2.schema.json) |
| Workspace Mutation | [`v1`](../../spec/workspace-mutation-v1.schema.json)、[`v2`](../../spec/workspace-mutation-v2.schema.json) |
| Workspace事务Plan | [`v2`](../../spec/workspace-transaction-plan-v2.schema.json)、[`v4`](../../spec/workspace-transaction-plan-v4.schema.json) |
| Workspace事务Record | [`v2`](../../spec/workspace-transaction-record-v2.schema.json)、[`v4`](../../spec/workspace-transaction-record-v4.schema.json) |
| Workspace事务账本行（物理壳） | [`v3`](../../spec/workspace-stored-record-v3.schema.json)、[`v4`](../../spec/workspace-stored-record-v4.schema.json) |
| Workspace Diff条目 | [`v1`](../../spec/workspace-diff-entry-v1.schema.json) |
| Workspace Diff文档 | [`v1`](../../spec/workspace-diff-v1.schema.json)、[`v2`](../../spec/workspace-diff-v2.schema.json) |

Schema由[`scripts/generate_specs.py`](../../scripts/generate_specs.py)从Python合同生成；`make contracts`与CI用
`--check`逐字节比较生成结果与`spec/`中的文件，合同变化而未重新生成会失败。

任何字段、排序、摘要输入、状态边、实现Digest文件集合或错误语义变化，都需要判断是否升级公共
Spec、SQLite Schema和Tool Version，不能只修改Python类型。

## 40. 部署与平台约束

### 40.1 状态目录

Workspace Transaction、Git Delivery、Lease、Execution Plan和Action Audit应位于Workspace
之外的当前用户私有状态根。Git Managed Worktree也位于Git Store Root下，不能落入来源仓库，否则会使
来源Status变脏并扩大信任边界。当前构造器未统一检查所有目录互不包含，产品装配必须执行。

### 40.2 平台矩阵

| 能力 | macOS | Linux | Windows |
|---|---|---|---|
| Transaction规划 | POSIX端口 | POSIX端口 | Windows Handle端口 |
| 普通目录Publish | 支持 | 支持 | 明确拒绝 |
| File Mode | 0644/0755 | 0644/0755 | Planner投影0644，Git模式由Tree语义控制 |
| 私有权限 | chmod 0700/0600 | chmod 0700/0600 | 依赖宿主ACL |
| Process隔离 | 无专用Owner | 无专用Owner | 无Job Object封装 |
| 公网Push | 未完成认证 | 未完成认证 | 未完成认证 |

### 40.3 Git兼容

实现避免依赖旧macOS Git不支持的`--path-format`、`--show-object-format`和`worktree list -z`。对象格式通过
OID长度识别SHA-1/SHA-256。Git二进制身份和版本进入Binding，但没有正式声明最低/最高Git版本矩阵。

## 41. 已知限制、风险与后续工作

| 优先级 | 缺口 | 当前影响 | 建议归属 |
|---|---|---|---|
| P0 | POSIX最终提交不是原子旧对象CAS | 可覆盖检查后出现的外部内容 | 0.9默认写链安全门禁 |
| P0 | Git Commit/Checkpoint未装配默认Agent/CLI/TUI | Patch与审批回滚已接线，但尚不能完成正式Git交付闭环 | R4产品交付接线 |
| P0 | 本地Publish/Commit只比较Fingerprint参数 | 库本身不证明批准来源 | 统一Trusted Action接线 |
| P0 | Worktree创建未重验完整Snapshot | 部分批准事实漂移可能未失效 | Git执行前复核修复 |
| P0 | Push缺少公网Secret/Known Hosts边界 | 不能安全发布私有仓库 | 0.9.5 |
| P0 | Push取消/超时无完整进程Owner，Route可停在running | 用户取消后效果仍可能继续；重开只能保守转unknown再对账 | Process/Sandbox统一Owner与取消恢复协调 |
| P1 | Checkpoint Lease只检查一次 | 长操作可能越过Fencing期限 | 阶段续租与复核 |
| P1 | Worktree Reconcile可写但不要求Lease | 恢复入口权限边界不清 | Observe/Repair拆分 |
| P1 | 宿主Rollback第三内容与产品Tool语义不同 | 产品冲突拒绝，宿主可重新规划；直接宿主调用不是产品入口 | 保持分层说明与回归 |
| P1 | Store事件无Hash链且只验证当前事件 | 历史审计防篡改不足 | Ledger完整性升级 |
| P1 | 无Worktree/Blob/Git对象GC | 长期运行磁盘增长 | 0.9.5运维生命周期 |
| P1 | 无跨Store恢复协调器 | 运维需逐账本人工判断 | Recovery Coordinator |
| P1 | Diff无Artifact/模型视图接线 | 审批与模型上下文可能过大/泄漏 | Product UI与Artifact |
| P1 | Expected Remote OID无正式观察合同 | Push旧值来源不可追溯 | Remote Read Action |
| P2 | Implementation Digest覆盖不完整 | 依赖变化未必使旧Binding失效 | 能力版本规范 |
| P2 | Schema漂移门禁在Windows尚未执行 | Windows发布前可能遗漏平台相关生成差异 | 1.1+评估开发生成器原生适配；R4验证Windows消费及核心产品链 |
| P2 | Request ID允许纯空白 | 诊断和幂等质量不足 | 输入合同收紧 |
| P2 | 错误异常/终态返回风格不统一 | 协议映射复杂 | 统一Delivery Result |

## 42. 生产化演进约束

1. 默认产品开放写工具前，必须闭环P0提交竞态、Approval来源和执行前Snapshot复核；
3. 所有本地写入口必须从统一Execution/Trusted Action边界获得批准，不接受“知道Fingerprint即可执行”；
4. 任何Reconcile若可能写入或修复，必须重新验证Owner、Lease和权限；
5. Checkpoint、Commit和Push的每个不可逆边界都必须有稳定故障切点和真实进程退出测试；
6. Push认证只能通过短生命周期Secret Scope注入，不得进入URL、Intent、Plan、argv、日志或Receipt；
7. SSH必须显式管理Host Key和Agent/Key路径，HTTPS必须显式管理Token Header/AskPass能力；
8. Worktree、Blob、Git对象和终态Record清理必须以引用证明和保留策略驱动；
9. 跨Store协调不得伪装为ACID，应持久记录Saga身份并逐事实域对账；
10. Diff完整正文必须进入私有Artifact，审批UI和模型只消费有界、可验证视图；
11. Git命令升级必须重新验证旧Git、Windows Git、SHA-256仓库和危险配置矩阵；
12. 所有合同变化同步Pydantic、Schema、Store版本、Tool版本、文档和兼容测试；
13. 多租户服务必须按Tenant隔离状态根、Git进程身份、Network和Remote凭据；
14. 可观测性默认只输出低基数结果，不得暴露源码、路径、作者邮箱、Remote URL或Git stderr。

## 43. 验收标准

### 43.1 当前文档切片

- [x] 九个生产文件的职责、边界和调用关系已映射；
- [x] Transaction、Worktree、Commit和Push状态/恢复语义已与源码核对；
- [x] Workspace/Blob/Git/Remote数据流及跨Store非原子边界已说明；
- [x] 正常发布、崩溃恢复、Rollback、Checkpoint、Commit和Push时序已覆盖；
- [x] 关键合同、字段、接口、错误和伪代码已给出；
- [x] 全部Delivery测试文件和关键测试符号已映射；
- [x] POSIX/Windows、Secret、权限、竞态和数据保留边界已明确；
- [x] 当前实现与历史设计不一致、未装配能力和生产风险已登记；
- [x] 相对链接、Mermaid、Schema生成、定向回归与全仓门禁通过后方可提交。

### 43.2 产品生产完成条件

- [ ] 默认Agent的Patch及回滚可由版本化Tool Contract生成Transaction并展示完整可验证Diff，且同候选原生验收完成；Patch原能力保持，本回滚候选原生验收仍开放；
- [ ] Approval Store而非调用方字符串证明本地Publish/Worktree/Commit授权；
- [ ] POSIX提交竞态被关闭或默认产品只在受管Worktree中交付；
- [ ] Windows、macOS、Linux真实仓库与长任务恢复均通过；
- [ ] 取消、Timeout、断电、磁盘满、数据库损坏和并发外部编辑测试完备；
- [ ] Worktree、Blob、Object、Record有安全Retention和GC；
- [ ] 公网GitHub/GitLab至少一种HTTPS和SSH认证路径通过Secret零暴露验收；
- [ ] Push Remote Observation、Approval、CAS和UNKNOWN对账形成产品闭环；
- [ ] 低基数Telemetry、诊断、备份、升级和恢复Runbook完成；
- [ ] 大型真实仓库Dogfooding与容量基线达到发布门槛。

## 44. 推荐源码阅读路线

1. 从`WorkspaceFileVersion`和`WorkspaceMutation`手工推演新增、修改、删除；
2. 阅读`WorkspaceTransactionPlan.complete_plan`，列出排序、Protected Path和32 MiB不变量；
3. 跟踪`prepare_workspace_transaction_v2`的Target资源集合、父目录历史和最终Snapshot复核；
4. 阅读`SQLiteWorkspaceTransactionStore._put_blob/save/transition/_decode`，区分Blob原子性与跨Store边界；
5. 阅读`WorkspaceTransactionRuntime.publish`，逐行标记效果前、效果后和记账后切点；
6. 阅读`_parent/_observe_at/_apply`，定位最后一次检查到replace/unlink的竞态窗口；
7. 用`test_reconcile_effect_after_crash_and_resume_remaining_members`验证Cursor前缀模型；
8. 阅读`rollback_action.resolve_workspace_rollback`，确认原after之后被改过的文件使整笔回滚以`workspace_rollback_conflict`拒绝；
9. 阅读`build_workspace_diff`，区分Rename展示推断与实际两个Mutation；
10. 阅读`_GitRunner`的固定参数、环境、协议、超时和输出上限；
11. 阅读`bind_repository/_reject_unsafe_configuration`，理解来源仓库能力收缩；
14. 手工构造`_commit_bytes`，理解预期OID与`update-ref`零旧值CAS；
15. 对照两个硬退出测试理解Object写入后与Ref更新后的不同恢复结论；
16. 阅读Remote URL规范化和Git Push Intent合同；
17. 从`git_push_descriptor/git_push_binding/build_git_push_definition`进入Trusted Router，验证合同、资源和恢复身份同源；
19. 最后检查默认Bootstrap/Product Config，区分已接线Patch/审批回滚与未接线Git Commit/Checkpoint；
20. 按第38节运行测试，并用第41节审查尚未满足的生产门槛。

## 45. 维护规则

以下变化必须在同一重大提交更新本文：

- File Version、Mutation、Plan、Record、Diff字段或摘要输入变化；
- 文件数、单文件、总镜像、Diff或Git输出预算变化；
- Protected Path、模式、目录、链接或平台支持策略变化；
- Planner资源集合、Snapshot验证或Blob保存顺序变化；
- Transaction状态、Cursor、对账矩阵、Rollback或幂等语义变化；
- POSIX父目录定位、临时文件、fsync、replace/unlink或竞态控制变化；
- Git Runner环境、argv、协议、Timeout、身份或危险配置规则变化；
- Repository/Worktree/Checkpoint/Commit合同、状态和恢复变化；
- Push URL、Ref、Remote Lease、Route Binding、Receipt或UNKNOWN变化；
- SQLite Schema、Migration、事件完整性、权限、备份、Retention或GC变化；
- 默认产品、CLI/TUI、SDK、Artifact、Approval、Secret或Observability接线变化；
- Windows/macOS/Linux、Git版本、远端认证或真实场景证据变化。

长期安全与兼容取舍进入ADR；现行模块事实留在本文；具体代码提交的评审材料进入`docs/changes/`。不得把
乐观检查描述为原子CAS，不得把Plan Fingerprint描述为Approval证明，不得把本地Commit批准描述为Push
授权，也不得把本地bare remote测试描述为公网Git生产证据。

## 46. 默认Trusted Workspace Patch组合（0.9.1e3）

### 46.1 输入与事务身份

[`trusted_action_contracts.py`](../../src/harnessix/delivery/trusted_action_contracts.py)定义严格`WorkspacePatchInput`和Review JSONL。提案最多16个文件、512 KiB UTF-8正文，操作必须为带前置条件的`create/replace/delete`。每个规范文件生成写资源，另有根目录读资源，父目录由快照的父目录历史覆盖；操作、before/after SHA及模式进入Action资源属性。

模型可见Schema通过三个`oneOf`分支发布既有操作组合：create需要非null完整content和mode，
expected_sha256省略或null；replace需要非null完整expected_sha256、content和mode；
delete需要expected_sha256，content/mode省略或null。原`operation_shape`仍是实际解码边界，
宿主不补默认mode。mode必须是JSON十进制整数420或493，空正文合法；Windows只支持420。
Descriptor明确说明完整正文不是Diff；两类Adapter原样发布同一Schema。
总UTF-8字节、控制字符、重复路径和平台能力仍由运行时检查，不能仅凭Schema合法授予执行权限。

调用组发布前，Agent的[提案阶段调用修复](../../src/harnessix/agent/call_repair.py)只做可唯一确定的改写：
外层单文件字段并入`files`、只有edits时补`operation=edit`、去掉edit上的默认mode与null content、文本权限`"420"`/`"0644"`
换算为整数。edit的`expected_sha256`缺失或过期、而每段`old_text`都在当前文件中唯一出现时，宿主读取当前文件补上其
SHA-256：精确锚定已证明模型看到的是要改的当前内容，规划与执行前仍按该SHA核对（TOCTOU照旧拒绝）。
修复后的规范参数才进入审批、审计与执行，对外Schema不变。

**2026-11-11修订（[ADR 0129](../adr/0129-file-tool-leniency-and-correctable-rejections.md)）。**
replace与delete缺`expected_sha256`时，宿主补上本线程历史中模型最近一次读到的该文件摘要（不是当前文件的摘要），
随后与模型给出的SHA走同一条核对路径；模型给出的SHA不改写。未执行拒绝的说明改为写给模型的英文，并指出出错项在
`files`中的下标：[`workspace_patch_errors.py`](../../src/harnessix/delivery/workspace_patch_errors.py)的
`locating_patch_file`在`_desired_files`与`_validate_transaction`逐文件处理时记下下标，
[`preparation_rejection.py`](../../src/harnessix/trusted_actions/preparation_rejection.py)在公开边界用
`located_patch_message`加上`files[i]`前缀——SHA不符与无变化仍重建固定正文，只附加经校验的下标。
精确编辑的拒绝再带`edits[j]`与宿主核对到的行号（[`patches/planner.py`](../../src/harnessix/patches/planner.py)），
整文件替换过短给出两边字节数。目标现状与操作不符的两类拒绝（`target_exists_error`、`target_missing_error`）同样是英文，
按目标是文件、目录还是缺失给出不同的改法；判定沿用规划器的`_target_kind`，POSIX与Windows相同。
事务原子性、来源标记、Route关闭顺序与恢复语义不变。

**2026-11-12修订（[ADR 0141](../adr/0141-newline-aware-exact-edits.md)；第二轮分支上记为ADR 0129第2版，整批未应用的说明仍见ADR 0129）。** edit的锚点先逐字节匹配，一处也没有时忽略CRLF/LF差异再匹配并映射回原始字节区间；
`new_text`里的换行按被替换处的风格写入，CRLF处保持CRLF，LF处保持LF（规则见[Patch模块设计](patches.md)的当前增量）。
`expected_sha256`、事务前后像与结果里的`content_sha256`仍按文件的真实字节计算；create与replace写入的字节不变
（用LF正文整文件替换CRLF文件，结果是整个文件变为LF）。`_validate_mutation`复核已保存的事务时只按当前语义重新
应用编辑；按此前语义记录的旧事务的处理见本文开头的ADR 0200增量。
已定位的拒绝由`located_patch_message`在正文后追加`unapplied_batch_notice`：批次是原子的，没有任何文件写入，
同批的其余文件项也没有；未定位的拒绝（准备超时、权限位无法保留、路径只差大小写）正文已写明未执行，不变。
回归见[Delivery路径测试](../../tests/delivery/test_trusted_action_patch.py)、
[产品路径换行测试](../../tests/product_actions/test_patch_newlines.py)与
[回滚测试](../../tests/product_actions/test_product_patch_rollback.py)。

[操作Schema详设](../changes/m09-r3-workspace-patch-operation-schema.md)说明原真实失败、
字段矩阵和身份兼容。Schema/描述改变Tool Fingerprint及Binding，但不改变字段导出、Tool版本或数据表。
旧Invocation/持久Route由原合同变化错误拒绝，不迁移旧批准或自动重放；重新提案必须使用当前Workspace并再次审批。

[`WorkspacePatchTransactionPlanner`](../../src/harnessix/delivery/trusted_action.py)令`transaction_id == plan_id`、`request_id == action:<plan_id>`，从Execution Plan中复核工具、Executor、Invocation、参数、资源和Snapshot，再调用既有Delivery Store保存Prepared计划与内容寻址Blob。重放只返回逐字段相同的既有事务，任何差异拒绝覆盖。

### 46.2 Review、执行与恢复

Review Provider先物化事务，再调用既有Diff构造并发布确定性`action_review` Artifact。批准后Executor持有Workspace Lease并循环调用[`publish_next`](../../src/harnessix/delivery/filesystem.py)；一次调用最多提交一个成员，内部保留目录FD/no-follow、exclusive temp、文件与父目录fsync、replace/unlink、after复核和游标CAS。

**Review规划读取期限（2026-11-10，0.10.0b6）。** Review物化事务要观察全部目标及其父目录并写入内容Blob，
原来沿用模型读工具的5秒上限（`READ_TIMEOUT_SECONDS`）。b5的macOS CI在xdist并行负载下，16个文件×24层父目录的
补丁超过5秒，Review失败；事务未保存、也没有写入，但整轮被收尾为`uncertain_effect`。本机单跑耗时0.7秒，
10进程并发时10次全部复现。现在
[`action_transaction_planning`](../../src/harnessix/delivery/action_transaction_planning.py)
与`_desired_files`使用`ACTION_PLANNING_READ_TIMEOUT_SECONDS=30`，用户取消仍经checkpoint即时生效；逆向规划共用同一入口。
若仍超时，`WorkspacePatchTransactionPlanner.prepare`在保存事务前把读取超时转成
`workspace_patch_preparation_timeout`准备错误，按原确定性拒绝路径关闭Route，并返回“本次Patch未执行，工作区没有变化”的
失败结果，交模型重试或拆小。执行期的Snapshot复核仍是原5秒，因为它属于可信动作执行语义，本次未改。回归测试见
[`test_patch_review_budget.py`](../../tests/product_runtime/test_patch_review_budget.py)。

取消只在成员之间检查。Router进入`unknown`后，Reconciler只比较before/after镜像：全after证明published，全before且游标为0证明未应用，严格after前缀与before后缀标记interrupted并映射人工处理，第三状态或无法观察保持diverged/unknown。恢复不调用`publish_next`，因此不会自动补写剩余成员。

**成功结果v2（2026-11-09）。** holdout part 1步数分析中，成功结果只有五字段，模型对同一文件的下一次Patch
只能先重读文件取SHA。现在共享执行器的
[`_published_output`](../../src/harnessix/delivery/transaction_action_executor.py)
（apply_patch_batch与rollback_workspace_patch共用）输出
[`PublicWorkspacePatchOutputV2`](../../src/harnessix/execution/public_tool_contracts.py)
（[Schema](../../spec/workspace-patch-output-v2.schema.json)）：原五字段不变，另加
`spec_version=harnessix.workspace-patch-output/v2`、按计划成员顺序的`changes[{path, content_sha256}]`和`diff_preview`。

| 字段 | 来源与约束 |
|---|---|
| `changes[].content_sha256` | 成员`after.sha256`；删除为`null`。`published`只在每个成员发布后的磁盘观察（完整字节SHA、大小、权限）等于计划after版本时记录，恢复也只在全部after时才判published，所以它是已发布字节的摘要，不是前镜像，与`read_file`完整读取的`content_sha256`同义，可直接作同一文件下一次`expected_sha256` |
| `diff_preview.text` | `diff_sha256`所指完整Diff的前缀，含截断标记最多4096 UTF-8字节（`MAX_WORKSPACE_PATCH_DIFF_PREVIEW_BYTES`），优先在行尾截断，无换行时只在完整字符处截断；截断时以固定标记`…[Diff预览已截断]`结尾 |
| `diff_preview.total_bytes`、`truncated` | 完整Diff字节数；未截断时DTO要求正文字节数等于`total_bytes`且SHA-256等于`diff_sha256` |

公开校验（[`builtin_success.py`](../../src/harnessix/trusted_actions/builtin_success.py)）按`spec_version`选择闭合v2或v3 DTO，
没有`spec_version`的五字段v1输出不再接受（ADR 0200，v1自2026-11-08停写，v1 Schema已删除）；
另要求`changes`路径与冻结计划的Workspace写资源逐一对应（`{"location":"workspace","path"}`的规范摘要），
文件数和事务ID检查不变。预览是审批前已经过`protect_review_jsonl`
扫描的同一Review正文的前缀，提交Tool Result时又经Session公开输出保护扫描；Diff本身仍可经`diff_artifact`完整读取。
回归见[执行器结果](../../tests/delivery/test_patch_result_output.py)、[产品链](../../tests/product_actions/test_patch_result_feedback.py)
与[公开合同](../../tests/execution/test_public_tool_contracts.py)。

### 46.3 平台与验证

该组合按当前能力证据装配：POSIX复核no-follow，Windows使用已交付的原生NTFS端口并拒绝不支持的模式和元数据。
原生专项通过不等于Windows11消费者完整编码验收。默认状态位于`workspace-transactions/transactions.db`与`blobs/`，必须和Execution、Audit、Lease、Session数据库一致备份。

专项回归[`test_trusted_action_patch.py`](../../tests/delivery/test_trusted_action_patch.py)覆盖合同、正常链、提交确认丢失、审批孤儿、Lease竞争、取消部分效果、来源漂移和不重放；既有[`test_filesystem.py`](../../tests/delivery/test_filesystem.py)继续证明逐故障点文件系统语义。

### 46.4 e5同源Binding诊断

[`workspace_patch_binding`](../../src/harnessix/delivery/trusted_action.py)从正式Descriptor构造稳定
`TrustedToolBinding`。Runtime的`build_workspace_patch_definition`与Doctor的无状态能力诊断均调用该入口，
避免在诊断层重复手写Source、Tool、Risk、Policy、Recovery和Executor身份。Doctor只取Binding
摘要和平台能力证据，不创建Transaction Store、Workspace Lease或文件效果。

[`test_preflight.py`](../../tests/product_runtime/test_preflight.py)验证当前POSIX/Windows能力证据及不满足准入时的
`verified/omitted`语义；无状态诊断不修改Delivery事务、发布、取消或恢复算法。

## 47. 变更记录

| 文档版本 | 代码版本 | 日期 | 变更摘要 |
|---|---|---|---|
| 74 | ADR 0211 | 2026-12-07 | 补丁规划与补丁合同只拒绝`.env`与`.env.*`两种环境变量文件，`.envrc`、`.environment`、`.envs/`经审批可写；`.env.*`的拒绝说明改为“environment file name” |
| 72 | ADR 0200增量 | 2026-11-30 | 补丁与回滚的Resolver删除`parent_closure`参数与逐级声明父目录读资源的第1代分支，只按父目录历史规划；规划上下文没有父目录历史端口时以`workspace_closure_unavailable`在解析阶段拒绝（经Router公开为`action_plan_failed`），不保存Route |
| 71 | ADR 0200增量 | 2026-11-30 | 事务领域只保留当前代际：删除第1版规划器、Plan/Record v3、装领域v1的`stored-record/v2`壳与v4壳里的领域v3及5个Schema，`stored-record/v4`只装领域v4；第1代快照的Route规划报`delivery_plan_invalid`；发布复核与补建目录只读父目录历史；停机备份按记录形状拒绝旧数据；测试夹具改用当前规划器 |
| 70 | ADR 0200增量 | 2026-11-30 | 删除ADR 0141之前编辑语义的复核：`_apply_workspace_exact_edits`与`_reapply_edits`不再传记录的后像摘要，0.10.0b40及更早按旧语义记录的edit事务得到`workspace_patch_recorded_by_old_version` |
| 69 | ADR 0200增量 | 2026-11-30 | 删除旧数据兼容：事务库不再接受与升级存储版本"1"，不再读取整条内联、没有壳的第1版记录；删除不再生成的`workspace-patch-input-v1` Schema |
| 68 | Beta删除兼容代码（第一批）增量 | 2026-11-30 | 删除只有测试调用的宿主回滚API`WorkspaceTransactionRuntime.build_rollback`及其辅助函数与`test_rollback_binding.py`；借它构造逆向事务的发布测试改为直接按原前像规划，产品回滚仍经`rollback_workspace_patch` |
| 67 | ADR 0200增量 | 2026-11-30 | 0.10.0b40及更早记录、当前语义复核不通过的edit事务报`workspace_patch_recorded_by_old_version`；执行为`failed`、对账为`manual_intervention`，不阻塞启动 |
| 66 | ADR 0179增量 | 2026-11-28 | 补丁规划的路径类拒绝按模型所发参数定位到`files[i]`（[`patch_path_denial.py`](../../src/harnessix/delivery/patch_path_denial.py)，规则与`trusted_action._normalized_files`、`planner._protected`一致，只引用下标与固定保护名称）；成功结果在有说明时为`harnessix.workspace-patch-output/v3`（`transaction_action_executor._published_output`，说明来自`workspace_patch_notes`），没有说明时仍是v2、字节不变；事务、租约、游标与恢复不变 |
| 63 | 第二轮合入 | 2026-11-14 | replace与delete缺`expected_sha256`时补本线程历史里最近读到的摘要；未执行拒绝的说明改为写给模型的英文并带`files[i]`、`edits[j]`下标与整批未应用的事实，目标是目录或缺失时各有改法（ADR 0129）；规划前的路径冲突与目标种类判断沿用主线的Windows实现 |
| 62 | `33f91ad7` 增量 | 2026-11-13 | Windows事务端口新建文件时补建缺失的父目录，失败与回滚时按句柄清理本次补建的空目录；Windows批次的文件与父目录冲突在规划期拒绝（ADR 0137第2版，Beta Issue #16） |
| 61 | `ce5b7386` 增量 | 2026-11-12 | 审批期间工作区里出现或消失无关的文件、目录，不再使已批准的补丁过期：快照对父目录只绑定对象与权限（ADR 0143） |
| 60 | `d387a5cd` 增量 | 2026-11-12 | 新建文件时由事务补建缺失的父目录，失败只清理自己建的空目录，回滚清理原补丁补建的空目录；Windows不补建（0.10.0b21，ADR 0137） |
| 59 | `d387a5cd` 增量 | 2026-11-12 | edit的锚点忽略CRLF/LF差异再匹配，写入沿用被替换处的换行风格；复核已保存事务时认得此前语义算出的后像（ADR 0141） |
| 58 | `2574a498` 增量 | 2026-11-12 | 目标是目录时同样判为可修正的拒绝，所有平台（0.10.0b16） |
| 57 | `152c9c28` 增量 | 2026-11-11 | 补丁规划前的目标存在性确认补上Windows宿主，不符时是可修正的拒绝而不再中断整轮（0.10.0b15） |
| 39 | `0f1948c3a258943698a8fe3e4309b81e78b8d5b3` | 2026-10-04 | 同步固定0f三组Windows材料原生Job结果、核心Job可读性失败与Snapshot候选本机回归边界；完整Git与Backup v2仍开放 |
| 30 | `871dc3c12deb5fbea227af3dd628b39fea545622` | 2026-10-01 | 同步完整对象目录实际CAS回读、七字段／直接边、两树／并集核验及原8MiB tree补验；来源、授权及默认交付另行接线 |
| 29 | `9e176d7be18dea2ba98106cdbeb2c72c0e41ff3c` | 2026-10-01 | 同步七个完整对象目录模型、八个纯接口、规范字节、失败／取消与后继CAS及业务授权边界；固定新增源码身份见专项验证包 |
| 18 | `6a686fdd00162babd0dbaa8b0785186dd15c3cbc` | 2026-09-29 | 发布Workspace Patch操作必填Schema与描述；焦点及受影响双Python通过，原校验/序列化/旧批准拒绝保持；线上认证另行验证 |
| 7 | `e2d8c24b8a09518dc05a4ce113887800cbe4c9fa` | 2026-09-19 | 记录f2b直接Trusted Git Push由CI 35442924441完成七任务全矩阵验收并关闭 |
| 6 | `b835fcef06803bf0e957a59a50bd5535e127502b` | 2026-09-19 | 同步f2b直接Trusted Git Push、硬崩溃只对账与旧Action依赖删除候选；等待全矩阵CI |
| 5 | `e5b7a8a4072dcb0ed4992ea94e2e0a8420f24a58` | 2026-09-19 | 记录同源Workspace Patch Binding诊断由CI 35439332019验收关闭 |
| 4 | `27e0b5918c6497dfe9df10e3f5a9d4c0ed08d8f7` | 2026-09-19 | 同步e5无状态Doctor与Runtime复用正式Workspace Patch Binding的实现候选 |
| 3 | `71a479439edcdd29b863ec3a9bad7a52586dd1bf` | 2026-09-13 | 接入默认Trusted Workspace Patch，定义Action/Delivery同身份、Review Artifact、逐成员提交、取消与只观察恢复 |
| 2 | `991b6f267671f5a86870672e9c97a5fbb3991a39` | 2026-09-13 | 同步DOC-1.6公共合同漂移门禁及Windows已知平台限制；Delivery运行合同不变 |
| 1 | `ac05a74fb953ff6f56c8bc8a6736dd2f95fe9ce7` | 2026-09-12 | 建立Delivery现行模块设计，覆盖Workspace Transaction、私有Blob、POSIX发布与恢复、Rollback、Diff、Git Worktree/Checkpoint/Commit、Push统一Route和生产缺口 |

## 正式来源成功反馈合同与纯合同层

[完整详细设计](../changes/m09-4a-builtin-success-contracts.md)给出架构、流程、时序、数据流、五字段Patch摘要、
Git批准意图、MCP封套、Skill目录/清单/路径绑定及Process/Eval语义。
[共享DTO](../../src/harnessix/execution/public_tool_contracts.py)只定义字段与值约束，
Git/MCP/Skill原路径显式重导出同一类，四个既有Schema不变；当时新增的五字段Patch摘要Schema
（`workspace-patch-output-v1`）已按ADR 0200删除，现行结果是v2与v3。Producer仍负责实际效果、Secret与工件所属域。

[来源校验](../../src/harnessix/trusted_actions/builtin_success.py)使用冻结Plan/Binding，而非正文自报version选择权限；
[Gateway](../../src/harnessix/trusted_actions/agent_gateway_output.py)为内联正文补齐预算、当前Audit Hash、正式摘要、
同步期限及取消协作。已有成功摘要在Owner发布前验证，恢复重建后再次验证；公开故障不改Audit SUCCEEDED，
不Execute/Reconcile确定成功。无Owner且正文缺失的恢复只投影成功效果元数据，Turn仍保留固定投影失败。

专项167项包含原48项Owner矩阵及119项新增；独立旧版35个未拒绝负例已复现。
六种入口分别在新Python进程导入，复用DTO不引入反向包依赖或新增依赖环，不放宽可读性门禁。
custom成功正文、Secret端到端公开权限、Owner/Store内部资源及完整发布门禁仍开放，不据此关闭0.9.4a。

## Workspace Transaction与CAS Blob的完整备份

[`SQLiteWorkspaceTransactionStore`](../../src/harnessix/delivery/store.py)提供显式只读构造模式，
在受管目录初始化、权限修改和DDL之前返回。候选库先通过Schema检查，再复用原Record/History Reader；
该模式不会创建`blobs`目录或修复缺失文件。

[`state_backup_records.py`](../../src/harnessix/product_state/state_backup/records.py)验证当前事务、连续历史版本、
Plan身份及每个before/after文件引用的长度与SHA。所有受管Blob以原CAS路径复制并重新验真，
单独复制事务数据库不构成完整备份。备份不得落入原认证Thread所属Git Workspace，避免原Key进入项目仓库。
备份不写Workspace、不Commit、不回滚业务文件；整个产品状态恢复仍需后续独立实现。
详见[产品备份的接口、数据流和失败语义](../changes/m09-r1-product-state-backup.md)。

## Windows私有状态与完整恢复增量

[总体与详细设计](../changes/m09-r1-windows-private-state.md)统一Windows产品Root、SQLite、
事务Blob及Process目录/输出的创建与备份验权：新受管目录采用用户Owner、protected用户/SYSTEM
可继承双ACE；非Key子文件采用有限TokenOwner和精确私有继承形态。
原Key目录/Key仍要求用户Owner、protected、双ACE flags=0，不能使用状态例外。
既有旧式或公开权限目录只拒绝，不自动修改ACL。原Root锁、SQLite锁、备份清单、来源验真及恢复状态机不变。
原生默认SDK验收扩展至完整备份、同机Root恢复及重开读取旧事实；部分断言或本地skip不构成通过。

## Windows低层IO共享与兼容导入

[`windows_io.py`](../../src/harnessix/delivery/windows_io.py)保留`WindowsFileOperations`、原NT结构/编码函数
及Windows版本支持声明。实现归属迁到
[`workspace/windows_file_io.py`](../../src/harnessix/workspace/windows_file_io.py)，Delivery文件事务、
Owner Receipt和私有备份目录发布共享同一个类；原事务效果状态机及Executor证据内容不变。

[完整详设](../changes/m09-r1-windows-private-state.md#203-总体架构模块归属与源码定位)说明归属、
同目录发布及失败恢复；[原IO回归](../../tests/delivery/test_windows_io_contracts.py)同时验证
原导入身份、权限共享、ABI、部分写入、完成状态和构建边界。没有新增Delivery到Process的业务耦合。

## 操作Schema的有限线上验收

[固定`c8033e0`的真实模型报告](../validation/product-provider-operation-schema-2026-09-29-v1/README.md)
复用原默认产品和验收驱动，一次通过审批精确修改及等待审批取消两个场景。原认证Session读取证明
模型显式提供mode420、原读取SHA及正确完整正文；宿主未补参数，原Router和文件执行边界未改。
五次官方请求Usage完整、原周期结算无未决。该证据不计完整工程20 Trial，也不追认旧批准、旧FAIL或商用支持。


## 完整目标文件树纯规划

`prepare_git_tree_projection`先从原CAS完整验真base，
再次按路径展开目录集合，核对每项首before，再回读全部必要末after，计算完整目标。
对象工厂`GitObjectMaterial.from_body`只计算完整正文/OID。
重复子树不共享可变目录，未修改成员与无关空tree保留；只有删除触及的空目录可以递归移除。
目标路径仍用原POSIX/Windows合同，净Mutation镜像32MiB、单对象8MiB及四项显式限额不变。

输出包含完整root材料、去重新增tree、全部目标文件及容量统计，不是持久化回执或批准。
失败/取消无部分返回，无CAS/SQL/Git/工作树/Ref写效果；材料并集与目标路径展开分别计数。
接口、字段、实际源码调用顺序、流程/时序/数据流程及负对照详见
[总体与详细设计](../changes/m09-r4-git-tree-projection.md)与[统一验证包](../validation/git-tree-projection-2026-10-01-v1/README.md)。
完整Diff、新批准、认证目录/角色、GitDB全前缀、原Runtime及Backup v2仍需接通；默认Commit/Checkpoint未开放。

## 完整Git树与Diff同源内容规划

`prepare_git_tree_diff`先使用原严格验证器
`snapshot_git_tree_mutations`深层重建净变化，完整目标树和Diff同时消费这一快照。
原完整Projection检查全部base、after、路径、模式和四项限额；展示正文再次从原CAS完整回读。
外部Mutation及内层版本别名不能在两阶段之间改变计划内容，坏正文也不能借缓存通过。

[`build_diff_content`](../../src/harnessix/delivery/diff_content.py)是唯一生产编码器，
逐片记账完整UTF-8输出；取消/超时原异常传播，超限整体拒绝，不返回截断内容。
旧`build_workspace_diff`保留原事务身份、Document及历史表示；新Git格式明确缺尾LF标记。
结果隐藏正文repr且不携带批准、MAC、Artifact或Workspace事务身份。

[总体与详细设计](../changes/m09-r4-git-tree-diff.md)与
[统一验证包](../validation/git-tree-diff-2026-10-01-v1/README.md)提供源码映射、接口与字段、
四图、业务伪代码、原八项失败及修复对照、原版golden和实际候选证据。
本实现没有CAS/SQL/Git/Ref写效果；新批准、认证目录、默认Checkpoint/Commit及Backup v2仍需接通。

## Workspace完整Plan的版本化物理记录（当前）

[`workspace_record_contracts.py`](../../src/harnessix/delivery/workspace_record_contracts.py)定义物理壳的基类
`WorkspaceStoredRecord`与`WorkspacePlanReference`，将完整Plan从每条SQL事件移入原私有CAS；当前写入的壳是
装领域v2的`stored-record/v3`（[`workspace_record_v3_contracts.py`](../../src/harnessix/delivery/workspace_record_v3_contracts.py)）
与装领域v4的`stored-record/v4`。`plan_ref`同时绑定原字节SHA、完整大小和领域fingerprint，全部Record状态字段
及原record_digest仍保留。

[`workspace_record_codec.py`](../../src/harnessix/delivery/workspace_record_codec.py)统一新旧读取。
写入先完整领域校验、构造物理壳并检查原512 KiB UTF-8边界，原Blob耐久回读之后再提交当前行／事件；
读取依次验证wire版本、引用SHA／大小、完整Plan与fingerprint及原Record状态／digest。
[`Store.decode_payload`](../../src/harnessix/delivery/store.py)供当前行与备份历史共同使用。
缺Blob、篡改、跨事务Plan替换和未知版本固定拒绝；引用验证不等于MAC来源认证或执行授权。

0.10.0b1之前的格式不再读取（ADR 0200）：整条内嵌的v1记录、装领域v1的`stored-record/v2`壳与装领域v3的v4壳
按`delivery_store_corrupt`报告，"1"库以`delivery_store_version`拒绝打开，读取不重写任何行。推进使用原实际SQL字符串进行CAS，不用重编码的结果
覆盖原字符串比较。
同一不可变Plan只存一次，状态事件使用同一引用；旧非法超限行不会被自动修复。
总体架构、字段、伪代码、数据流、失败及兼容设计见
[完整闭包与引用记录详设第10节](../changes/m09-r4-workspace-parent-closure.md#10-架构决策与正式实施合同)。

该层关闭长路径SQL重复内嵌造成的可读性缺陷，但不删除任何父目录观察。
事务规划只用带父目录历史的Snapshot v2，不再受第1代快照128个分散叶的容量限制。


## 完整父历史新代际消费者

默认产品Patch与Rollback使用Snapshot v2、Execution Plan v3、Action Route v2以及Workspace事务领域v2／物理壳v3。
完整父观察通过同一私有CAS验证，人工批准仍绑定完整新指纹；旧领域Schema和历史字节不扩张、不重签。
Execution数据库首次新记录提升至2，Audit首次新Route提升至3，Workspace首次新事务提升至3；
只读Reader与全状态备份必须共同完整解引用，不捕获、迁移、执行或补签。
旧Process及Git Bridge尚未联合切换，不能将新Patch链路或本机测试解释为其生产验收。
模型接口、16文件公开Patch上限、取消、Lease／Root／Owner和错误语义保持。
字段、部署升级、接口、源码调用链及验证范围见
[联合接入详细设计](../changes/m09-r4-workspace-parent-closure.md#13-联合接入的实现与源码阅读入口)。


## 原 CAS 与 Audit 的同步末端读取控制

[终端只读控制](../../src/harnessix/workspace/terminal_read_control.py)只用于待审批 Git
关联全集的同步末端重验。原 Store `_check` 和原 Audit 父闭包 Reader 在操作局部 ContextVar
内消费同次内部控制；所有普通 SDK 读取保留原构造检查点，退出后原对象属性与回调身份不变。
Audit 父闭包在该作用域直接借原 Store 严格 CAS IO，避免任意构造 Reader 的读后副作用。
原 CAS/Record/Route/父闭包校验并未取消；Core、完整对象图、双树与 Diff 仍沿原唯一算法重验。
作用域拒绝跨任务／线程、延迟使用、重入及两个原 Store 的业务写准入。

[原 Store 与 Audit 专项](../../tests/delivery/test_terminal_read_control.py)覆盖读后删除反例、
无共享回调对照、原父闭包缺失拒绝、控制异常实例保留及上下文生命周期。
这不是认证收据、跨库快照、外部进程 CAS 文件锁或默认 Git 执行权；最终安装及完整业务验证仍独立。

## Git 声明纯计算与材料 I/O 边界

`GitAuthenticationControl`为唯一轻量控制实现，
由产品 Ledger 装配本地频检和完整来源认证；Delivery 不反向引用产品层。
`snapshot_git_inventory_scope`
仅对原控制确切类型启用同步声明图纯段，全部字段和图校验仍执行原算法。
材料 verifier 的前后快照可以消费该边界，原 CAS 与实际双树读取不进入纯段。
生命周期、异常首失败、跨所有者降级及源码映射复用[分层控制设计](../changes/m09-r4-git-approved-link.md#136-异常包装与纯算法边界)，
实际 I/O 接线见`编解码负控`。
创建期 Task／线程／两闭包与实际段 token 固定在私有 slot，声明字段或实例方法 shadow 不能重绑定；
先校验原生字典 items 的确切字符串键，再重建字典，避免稀疏复制执行键比较。失败清理不遮盖原异常。
`创建绑定负控`已在非 editable 包通过；
这不证明任意私有内存改写防护、深路径期限或默认 Git Writer 已通过。
Projection 的净变更快照、无 CAS 目录 DFS、before／并集登记和 apply／namespace／tree 编码现已分段；
树投影读后解析单独分段，CAS 与 after 仍保持完整认证，边界见[树投影详设](../changes/m09-r4-git-tree-projection.md#132-分层控制与实际-io-分界)。
Closure 仅对候选声明与 CAS 读后解析启用分层；DFS 和真实读取保持原顺序，读后成功出口认证前不登记 observed。
正式边界、异常时序及负控见[闭包详设](../changes/m09-r4-git-tree-closure.md#114-分层控制的实际计算io-边界)。

准备器另将无 I/O 的 Scope 引用资格／完整并集规划设为纯段；根事实捕获使用不同的 `io_progress` 契约，段内保留原生只读保护与本地频检、段首末完整认证。两者复用私有 token 生命周期，不缓存认证，不将 CAS 或任意 I/O 放入 pure。准确调用链、错误时序及负控见[准备分段](../changes/m09-r4-git-checkpoint-preparation.md#15-引用纯规划与原生只读端口进度)。

Git 控制适配复用[原创建绑定与异常边界](../changes/m09-r4-git-checkpoint-preparation.md#16-来源读取子-task-与-review-的原生控制)：原生只读捕获不是 pure；未知回调沿旧完整路径，嵌套控制错误保留原对象。完整 Writer／恢复屏障及原生平台门禁仍独立开放。

Inventory 的 CAS 后字节解析、完整 Closure 返回后的统计和精确并集采用[同创建 Task 分层](../changes/m09-r4-git-object-inventory-materials.md#101-材料读后计算的分层控制)；原实际读序与重复次数不变。外来 Task／线程及未知回调不追加首末检查，不扩大原期限或宣称完整恢复通过。

Transaction Store／Record Codec 的[可选归属读进度](../changes/m09-r4-git-checkpoint-preparation.md#18-原-patch-归属-reader-的显式计算进度与异常归属)仅覆盖原父历史读后计算，保留 Store 原观察及完整 CAS。异常运输只解本次自建标记，Plan／Manifest／Chunk 首失败保留原对象及真实读前缀；编码／写入未分层。Blob 同码来源按[显式读端口契约](../changes/m09-r4-git-checkpoint-preparation.md#19-blob-控制来源端口与审批内存投影)在原观察入口标记；`blob`原签名与物理 CAS 验证不变，未知 Callable 保留旧行为，不以局部绿例宣称完整恢复通过。

### 当前增量：原Mutation无变化拒绝的来源证明

原`_prepare_mutations`仍在第一个无变化条目立即拒绝；只有普通文件全文和mode都相同时产生专用来源标记，不继续读后续条目、不删项执行其余文件。类型仍继承KernelError并保持`delivery_no_change`；缺失／删除等未经证明情形保持原错误。完整调用链、字段／失败顺序和负控见[共享整改详设第14.2节](../changes/m09-r3-coding-workflow-instructions.md)。

### 当前增量：新建文件时补建缺失的父目录（ADR 0137）

- 缺陷：`apply_patch_batch`在不存在的目录里新建文件时整批以`workspace_parent_missing`失败（两轮Beta 7次）；
  父路径上已有的段是普通文件时Turn被中断。
- 规划：写目标及其祖先可以位于不存在的目录之下，快照记为`missing`
  （[workspace模块](workspace.md)）。同批里“一个路径既是新建文件又是另一项要补建的目录”，以及不区分大小写的
  文件系统上新目录里的别名，由[`path_case.reject_case_aliases`](../../src/harnessix/delivery/path_case.py)
  在规划期整批拒绝：遇到不存在的目录时，余下的整段路径按最近已有目录的语义比较。
- 发布：[`filesystem._parent`](../../src/harnessix/delivery/filesystem.py)只为新建文件的成员补建目录
  （`mkdir`带`dir_fd`、权限0755并受umask收窄、`fsync`父目录）；成员在换入文件前失败时由深到浅`rmdir`本次
  补建的目录，原有目录与非空目录不受影响。恢复仍只观察。
- 清单：目录不是事务成员。[`parent_directories.planned_new_directories`](../../src/harnessix/delivery/parent_directories.py)
  从计划的父目录历史推导，供审批Diff的`new directory`行与回滚清理共用。
- 回滚：`rollback_workspace_patch`发布后清理原Patch补建且为空的目录（`remove_empty_directories`）。
- 残留：进程在补建目录后、换入文件前硬退出时留下空目录和事务自己的临时文件，恢复不写入、不清理。
- Windows事务端口不补建父目录，行为不变。合同、Schema、账本与指纹算法均未修改。

### 当前增量：保留现有文件的真实权限（ADR 0068第2版）

- 缺陷：原合同只用0644/0755记录文件版本，修改0664（umask 002检出）、0777等已有文件一律被拒。
- 规划逐项经`file_modes.observed_permission_mode`按真实权限记录成员，原逐项fail-fast顺序与读取次数不变；
  只有涉及0644/0755以外的权限时，整笔事务才使用`preserved_mode_contracts`中的保留权限代际（Plan v4、
  Record v4、stored-record v4、Diff v2、Review v2），否则是v2计划、成员无损转换为原代际，字节与指纹不变。
  承接第1代快照的Plan v3/Record v3随第1版规划器删除（ADR 0200）。
  原Mutation/Plan拒绝夹带新代际成员。公开保护把Review v2按已知格式重建全文后扫描（`domain/review_text.py`）。
- `edit`保留原权限，`replace`/`create`沿用模型给出的0644/0755，回滚恢复原权限；发布、复核与崩溃对账
  按字段比较观察到的真实权限与记录（`filesystem.same_file_version`）。
- 新代际记录在原业务事务内把账本升级为Schema4，旧程序打开时失败关闭；状态备份接受Schema4。
- Git交付在`git_delivery_source`读入原Patch后以`git_delivery_source_mode_unsupported`拒绝新代际，不进入`git.py`。
- Diff在保留0644/0755以外的权限时追加`preserved mode`行。
- 大小写不敏感的文件系统：两个规划入口与补丁规划先经`path_case.reject_case_aliases`按目录的实际语义识别
  同一文件的不同写法，以`delivery_path_case_conflict`整批拒绝并给出磁盘上的真实路径；区分大小写的
  文件系统行为不变。

