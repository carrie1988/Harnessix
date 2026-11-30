---
doc_type: change-design
status: current
version: 1
code_revision: 7a9386e0d58a238d1bfbae6bcc8ff62ea7d57e1e
owners:
  - core
modules:
  - product_config
  - product_ui
  - protocol
  - sandbox
  - models
  - tools
  - processes
  - delivery
  - execution
  - workspace
  - trusted_actions
related_adrs:
  - docs/adr/0200-beta-drops-old-data-compatibility.md
  - docs/adr/0075-provider-profile-secret-and-safe-fallback.md
  - docs/adr/0146-thinking-intensity-tiers.md
related_tests:
  - tests/product_config/test_config_store.py
  - tests/product_config/test_preflight.py
  - tests/product_config/test_server_and_cli.py
  - tests/product_config/test_schemas.py
  - tests/product_config/test_literal_thinking_config.py
  - tests/product_config/test_reasoning_transport_limits.py
supersedes: []
---

# Beta删除只为兼容而存在的代码（第一批）

## 1. 文档摘要

产品负责人2026-11-30决定：Beta阶段不兼容旧数据，“只是为了兼容性的代码逻辑/配置（新版本已经不走了）请删除”。
当前格式保持不变（事件v22、32个Session迁移、各Store的当前存储版本）；旧数据由另一批改动在启动前识别并给出明确提示
（ADR 0200，[旧数据预检、提示与兼容代码的分批删除](beta-drops-old-data-compatibility.md)，下称“预检批次”），
本批不做识别。本批删除可以独立完成、不依赖Thread/Session旧事件决定的条目，盘点依据见
`build/refactor-logs/compat-inventory/`的四份报告（条目编号沿用报告）。本批覆盖预检批次第14节第5批的全部条目与第7批中的
升级探针、0.1.0升级验收；两批于2026-11-30先后合入，合入后配置版本的错误码按预检批次的规则（见第5、6、10节）。

## 2. 需求背景

| 条目 | 删除内容 | 只为兼容的依据 |
|---|---|---|
| P1 | 产品配置v1合同、`allow_legacy`解码、`migration.py`、`harnessix config migrate`、`record_migration`、迁移收据合同与两份Schema | v1与v2在同一提交（2026-09-09）引入，早于首个公开版本0.10.0b1（2026-11-10）；没有任何发布版本写过v1配置 |
| P2a | `reasoning_models.effective_timeouts`：默认思考模型上恰为30秒/120秒的等待时间运行时放宽到180秒/900秒 | 只为0.10.0b8之前向导写下的配置；负责人决定配置按字面生效 |
| P2b | `default_thinking.with_default_thinking_effort`：没有强度的配置运行时补预设协议与`medium` | 只为0.10.0b23之前向导写下的配置；它还把`--thinking-protocol none`的配置改成发送思考参数 |
| P3 | `native_shells.fixed_shell`接受的0.10.0b13及更早PowerShell参数（`_LEGACY_POWERSHELL_ARGUMENTS`） | 只为b1–b13写下的显式Action配置与零配置快照 |
| P4 | `action_composition.build_workspace_patch_composition` | 原样转调`build_product_action_composition`的测试别名，产品不调用 |
| C1 | `protocol/compatibility.py`（`decode_known_notification`与9个旧通知方法名）及包级导出 | 服务端从不推送通知；SDK与界面不调用，只有它自己的测试 |
| C3/C3b | 6份生成器已不输出的协议1.0 Schema与单独的字节冻结测试`tests/protocol/test_v1_frozen_schemas.py` | 服务端只接受协议2.0；仍在生成的8份v1由生成器检查与`tests/protocol/test_schemas.py`逐字比对 |
| S1 | `sandbox/capabilities.HostSandboxProbe`（v1）、`probe_host_sandbox`、Seatbelt/bubblewrap预检与`spec/host-sandbox-probe-v1.schema.json` | 已被`HostSandboxProbeV2`取代；产品不读写，只剩生成器与测试引用 |
| E1 | `models/tool_result_text.TOOL_RESULT_TEXT_VERSION` | 没有任何引用 |
| U3 | Git交付基准读取用途：`GitReadRuntime(for_delivery=True)`、`_run_baseline`、`_run_git_baseline`、`git_observation.GitBaselineReadResult`与`git_reader_binding`、`WindowsGitReadProcess.run_baseline`与交付用途绑定、`HostProcessRuntime`白名单里的三个交付专用`GIT_*`键名 | Git交付功能已删除，源码里只有测试构造交付端口；普通读取端口逐项不变 |
| U4 | `WorkspaceTransactionRuntime.build_rollback`与`_build_rollback`、`_rollback_targets`、`_plan_rollback`；`execution.planner.verify_execution_plan_v2` | 没有产品调用方的死代码（产品回滚走`rollback_action`）；负责人决定一并删除 |
| R1 | 8个`scripts/*_upgrade_probe.py`（旧Wheel建库再升级的探针） | 已失效（断言迁移数为22，实际32）；CI、Makefile与测试都不引用 |
| R3 | `scripts/installed_product_upgrade_acceptance.py`（0.1.0→候选的不同版本升级验收）、它的两项治理测试与手动工作流里的升级步骤和上传 | 验证的正是“新版本读取旧版本数据”；工作流只能手动触发，不是发布门禁 |
| P6 | `scripts/archive_legacy_action_state.py`与`tests/governance/test_legacy_action_archive.py`；`docs/operations/legacy-action-archive.md`改为历史说明（保留路径） | Action Plane在0.10.0b1之前已删除，没有Beta用户持有其数据库 |
| K7/C6 | `pyproject.toml`的`openai`、`anthropic`、`tui`三个Extra，`uv.lock`里对应条目，文档与Harbor脚本里的`--extra tui/openai` | 内容与基础依赖完全相同，只为兼容旧安装命令保留 |
| T3/K8 | `tests/conftest.py`的旧模块名别名表（`LEGACY_MODULE_NAMES`等）与注册；`tests/governance/test_vocabulary_layer.py`里只为别名存在的旧名解析测试（旧名扫描门禁保留，ADR 0193/0195/0198要求、质量棘轮守护其`_ALLOWED`，允许清单只剩该测试文件）；执行旧Git修订或冻结旧实现的对照测试（`test_custom_success_legacy_binary.py`、`tests/workspace/fixtures/`、路径差分、快照请求与父闭包对照） | 只在测试进程里让旧模块名可导入，供重构前源码对照；保留“移动过的模块只在新位置”与“当前代码不出现旧名”两项测试（映射表移入该测试文件） |
| T6 | `tests/delivery/fixtures/workspace-patch-descriptor-pre-discovery-v1.json` | 旧补丁工具描述夹具；两项测试改为现场构造另一合同版本的Descriptor，或只断言当前合同 |

## 3. 设计目标与非目标

- 目标：删除上表代码、测试、Schema与现行文档中的描述；当前格式与当前数据上的行为不变，唯一例外是P2a/P2b：
  配置按字面生效（负责人决定）。
- 非目标：不识别旧数据、不改错误码合同以外的提示（另一批负责）；不动Thread/Session/Agent事件与投影兼容、
  执行计划与事务代际、Process输出版本、Artifact旧读取与历史事件Schema（后续批次）。

## 4. 总体架构

不新增组件。配置解码收敛为单一路径：`decode_product_config_bytes`只接受v2，`load_product_config`只返回快照。

## 5. 接口设计与数据结构

- `decode_product_config_bytes(body) -> ProductConfigV2`、`load_product_config(path) -> ProductConfigSnapshot`：删除
  `allow_legacy`参数；产品配置的其他版本（包括v1）报`product_config_version_unsupported`（预检批次的规则，
  `_is_unsupported_config_version`随之去掉`allow_legacy`），缺少版本或内容不符合合同报`product_config_invalid`。
- `harnessix config`只剩`diagnose`子命令。
- 包根`harnessix.product_config`不再导出`ProductConfigV1`、`ConfigMigrationReceipt`。
- 领域契约：`ConfigAuditEvent`的`migrated`取值与`migration_receipt_sha256`字段保留（进入事件`digest`，删除会让现有
  `product-config.db`审计链校验失败）；当前版本只写`loaded`、`activated`，字段恒为None。

删除的`spec/`文件（都不随Wheel发布，运行时不读取）：

- P1：`product-config-v1.schema.json`、`config-migration-receipt-v1.schema.json`；
- C3：`agent-protocol-event-v1`、`agent-protocol-initialize-params-v1`、`agent-protocol-initialize-result-v1`、
  `agent-protocol-item-v1`、`agent-protocol-next-result-v1`、`agent-protocol-replay-result-v1`（`.schema.json`）。
- S1：`host-sandbox-probe-v1.schema.json`。

## 6. 流程与数据流

预检、`config diagnose`与Server重载三处原先用`allow_legacy=True`认出v1并报`product_config_migration_required`；
现在与产品配置的其他版本相同，报`product_config_version_unsupported`并提示运行`harnessix code configure`重新生成
（预检修复动作`regenerate_config`），不读取后改写文件。

模型Provider装配（`runtime._openai_chat_provider`）不再改写端点定义与Profile：思考协议、思考强度与两项等待时间都取
配置里写的值。没有思考协议时不发送任何思考参数。

## 7. 失败、恢复、取消与超时

删除的迁移事务（锁、备份、原子替换）不再存在，配置文件只由配置向导写入；其余失败语义不变。

## 8. 持久化与数据流程

不改任何持久格式：配置v2、配置审计事件、配置快照、Session迁移与各Store存储版本都不变。
K7/C6改变发行元数据：`uv.lock`只删去三个Extra的条目（`uv lock --offline`，解析出的79个包不变）；
`governance/sbom.cyclonedx.json`、`governance/license-scan-v2.json`与`governance/license-evidence-v2/index.json`
只变了`pyproject.toml`与`uv.lock`的摘要字段。
U3不改Owner回执格式：回执v2的`raw_stdout`/`raw_stderr`由Owner照常写入并进入MAC，删除的只是读取它们的Git交付基准；
它们与`SupervisedProcess._terminal_owner_receipt`现在只有测试使用，是否收窄回执格式留给Process输出相关批次决定。

## 9. 安全与信任边界

不放宽任何检查；删除的是只读旧格式的分支，拒绝范围只会变大。

## 10. 可观测与错误分类

不再产生`product_config_migration_required`、`product_config_busy`、`product_config_backup_conflict`、
`product_config_migration_failed`、`product_config_migration_invalid`、`product_config_migration_mismatch`；
v1配置归入`product_config_version_unsupported`。

## 11. 部署、兼容与回退

Beta不承诺兼容旧数据。v1配置文件需要重新运行`harnessix code configure`。回退到旧版本时旧版本照常读取v2配置。
0.10.0b22及更早向导写下的配置（没有思考强度或思考协议、等待时间为30秒/120秒）照常加载，但按字面生效：
百炼qwen3.8按服务端默认的最强档思考、等待时间较短；CHANGELOG提示这些用户重新运行`harnessix code configure`。

## 12. 风险与取舍

- `config migrate`与包根导出减少属于公开接口收缩，Beta阶段接受。
- 保留`migrated`/`migration_receipt_sha256`是为了不让所有用户的配置审计库失效；代价是合同里留一个当前不写的取值。
- P2a/P2b：旧配置的用户若不重新配置，会回到当年的慢思考或较短等待（可能被当成断线）；换来的是配置含义唯一、
  `--thinking-protocol none`名实相符。产品启动时没有对此的提示（`config_hints.py`早已删除）。

## 13. 验证

ruff、mypy、`generate_specs.py --check`、可读性门禁、注释检查、文档门禁；`tests/product_config`、`tests/product_ui`、
`tests/governance`与相关目录的测试失败集合与基线相同（只剩本机沙箱禁止套接字与进程组信号造成的既有失败）。

## 14. 源码与测试映射

| 条目 | 源码 | 测试 |
|---|---|---|
| U3 | [`tools/git.py`](../../src/harnessix/tools/git.py)、[`processes/git_read_windows.py`](../../src/harnessix/processes/git_read_windows.py)、[`processes/git_observation.py`](../../src/harnessix/processes/git_observation.py)、[`processes/runtime.py`](../../src/harnessix/processes/runtime.py) | [`test_git_read_port_offline.py`](../../tests/tools/test_git_read_port_offline.py)、[`test_windows_git.py`](../../tests/tools/test_windows_git.py) |
| U4 | [`delivery/filesystem.py`](../../src/harnessix/delivery/filesystem.py)、[`execution/planner.py`](../../src/harnessix/execution/planner.py) | [`test_parent_closure_runtime.py`](../../tests/delivery/test_parent_closure_runtime.py)、[`test_windows_filesystem.py`](../../tests/delivery/test_windows_filesystem.py)、[`test_container.py`](../../tests/sandbox/test_container.py) |
| R1/R3/P6 | [`installed-product-acceptance.yml`](../../.github/workflows/installed-product-acceptance.yml) | [`test_installed_product_acceptance.py`](../../tests/governance/test_installed_product_acceptance.py)、[`test_ci_test_paths.py`](../../tests/governance/test_ci_test_paths.py) |
| T3/K8/T6 | [`tests/conftest.py`](../../tests/conftest.py) | [`test_vocabulary_layer.py`](../../tests/governance/test_vocabulary_layer.py)、[`test_snapshot_v2_capture_progress.py`](../../tests/workspace/test_snapshot_v2_capture_progress.py)、[`test_trusted_action_patch.py`](../../tests/delivery/test_trusted_action_patch.py) |
| S1/E1 | [`sandbox/capabilities.py`](../../src/harnessix/sandbox/capabilities.py)、[`models/tool_result_text.py`](../../src/harnessix/models/tool_result_text.py) | [`tests/sandbox/test_capabilities.py`](../../tests/sandbox/test_capabilities.py) |
| C1/C3 | [`protocol/__init__.py`](../../src/harnessix/protocol/__init__.py)、[`generate_specs.py`](../../scripts/generate_specs.py) | [`tests/protocol/test_schemas.py`](../../tests/protocol/test_schemas.py)、[`tests/agent/test_schemas.py`](../../tests/agent/test_schemas.py) |
| P3 | [`native_shells.py`](../../src/harnessix/product_config/native_shells.py) | [`test_windows_host_command.py`](../../tests/product_config/test_windows_host_command.py) |
| P4 | [`action_composition.py`](../../src/harnessix/product_config/action_composition.py) | [`test_trusted_action_patch.py`](../../tests/delivery/test_trusted_action_patch.py) |
| P2a/P2b | [`runtime.py`](../../src/harnessix/product_config/runtime.py)、[`reasoning_models.py`](../../src/harnessix/product_config/reasoning_models.py) | [`test_literal_thinking_config.py`](../../tests/product_config/test_literal_thinking_config.py)、[`test_reasoning_transport_limits.py`](../../tests/product_config/test_reasoning_transport_limits.py)、[`test_thinking_config.py`](../../tests/product_config/test_thinking_config.py) |
| P1 | [`codec.py`](../../src/harnessix/product_config/codec.py)、[`cli.py`](../../src/harnessix/product_config/cli.py)、[`store.py`](../../src/harnessix/product_config/store.py)、[`contracts.py`](../../src/harnessix/product_config/contracts.py) | [`test_config_store.py`](../../tests/product_config/test_config_store.py)、[`test_preflight.py`](../../tests/product_config/test_preflight.py)、[`test_server_and_cli.py`](../../tests/product_config/test_server_and_cli.py)、[`test_old_state_format.py`](../../tests/product_config/test_old_state_format.py)（v1与其他版本报`product_config_version_unsupported`） |
