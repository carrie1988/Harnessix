---
doc_type: module-design
status: current
version: 175
code_revision: 1db45d3c93e42f25ad0ce6a22c675d170a2277b2
owners:
  - core
modules:
  - product_config
related_adrs:
  - docs/adr/0097-typed-binary-publication-and-owner-protection.md
  - docs/adr/0075-provider-profile-secret-and-safe-fallback.md
  - docs/adr/0079-preflight-and-native-read-port.md
  - docs/adr/0080-capability-proven-product-action-composition.md
  - docs/adr/0086-formal-eval-case-adapter-and-recorded-provider-boundary.md
  - docs/adr/0091-action-runtime-fencing-and-bounded-reconciliation.md
  - docs/adr/0121-external-boundary-native-process-profile.md
  - docs/adr/0111-native-process-sandbox-backends.md
  - docs/adr/0113-sandboxed-command-approval-and-host-escalation.md
  - docs/adr/0134-default-working-habits-and-thin-eval-template.md
  - docs/adr/0135-command-ledger-step-notices.md
  - docs/adr/0168-host-overhead-per-model-step.md
  - docs/adr/0180-unattended-runs-tell-the-model-their-limits-at-the-start.md
related_tests:
  - tests/product_config/test_closing_phase_budget.py
  - tests/product_config/test_optional_pre_edit_profile.py
  - tests/product_config/test_optional_pre_edit_runtime.py
  - tests/product_config/test_grep_snapshot_patch.py
  - tests/product_config/test_planning_workflow.py
  - tests/product_config/test_git_user_collection_progress.py
  - tests/product_config/test_git_source_capture_progress.py
  - tests/product_config/test_git_review_layered_native.py
  - tests/product_config/test_git_review_connection_identity.py
  - tests/product_config/test_git_audit_identity_lifetime.py
  - tests/product_config/test_git_user_native_control.py
  - tests/product_config/test_git_source_native_progress.py
  - tests/product_config/test_git_checkpoint_scope_control.py
  - tests/delivery/test_git_tree_projection_layered.py
  - tests/product_config/test_git_checkpoint_layered_control.py
  - tests/product_config/test_git_core_store_layered_persist.py
  - tests/product_config/test_git_prepared_link_connection.py
  - tests/product_config/test_git_prepared_monitor_identity.py
  - tests/product_config/test_git_decision_recovery.py
  - tests/product_config/test_git_decision_link_ledger_sdk.py
  - tests/product_config/test_git_business_associations.py
  - tests/product_config/test_git_decision_commit_boundary.py
  - tests/product_config/test_git_decision_recovery_observers.py
  - tests/delivery/test_git_prefix_task_owner.py
  - tests/product_config/test_git_decided_source_reader.py
  - tests/product_config/test_git_decision_link_sources.py
  - tests/product_config/test_git_decision_link_rows.py
  - tests/product_config/test_git_linked_decision_reader.py
  - tests/product_config/test_git_linked_decision_sdk.py
  - tests/product_config/test_git_decision_source_sdk.py
  - tests/product_config/test_git_decision_link_contracts.py
  - tests/product_config/test_git_authority_pure_paths.py
  - tests/product_config/test_git_link_user_observation_consumption.py
  - tests/product_config/test_git_user_observation_verification.py
  - tests/product_config/test_git_observation_verification_recipe.py
  - tests/product_config/test_git_review_fresh_owner.py
  - tests/product_config/test_git_fresh_owner_reader.py
  - tests/trusted_actions/test_runtime_owner_observer.py
  - tests/product_config/test_git_review_runtime_fence.py
  - tests/product_config/test_git_checkpoint_preparation_digest.py
  - tests/product_config/test_git_delivery_core_store.py
  - tests/product_config/test_git_delivery_route_core.py
  - tests/product_config/test_workspace_reference_backup.py
  - tests/product_config/test_git_material_snapshot_differential.py
  - tests/governance/test_git_material_snapshot_differential.py
  - tests/product_config/test_git_shared_process_pre_handoff.py
  - tests/product_config/test_session_key_acl_binding.py
  - tests/product_config/test_git_shared_process_startup.py
  - tests/product_config/test_git_shared_process_digest.py
  - tests/product_config/test_git_shared_process_host.py
  - tests/product_config/test_git_shared_process_capacity.py
  - tests/product_config/test_git_material_trace2_binding.py
  - tests/product_config/test_git_trace2_success_observation.py
  - tests/product_config/test_git_object_material.py
  - tests/product_config/test_git_delivery_process.py
  - tests/product_config/test_git_baseline.py
  - tests/product_config/test_profile_argument_feedback.py
  - tests/product_config/test_profile_argument_feedback_sdk.py
  - tests/product_config/test_git_delivery_source.py
  - tests/product_config/test_git_delivery_source_sdk.py
  - tests/product_config/test_coding_workflow_instructions.py
  - tests/product_config/test_product_patch_rollback.py
  - tests/product_config/test_product_rollback_sdk.py
  - tests/product_config/test_product_state_restore.py
  - tests/product_config/test_publication_scope.py
  - tests/product_config/test_action_contracts.py
  - tests/product_config/test_action_catalog.py
  - tests/product_config/test_action_config_runtime.py
  - tests/product_config/test_action_runtime.py
  - tests/product_config/test_contracts_and_codec.py
  - tests/product_config/test_migration_and_store.py
  - tests/product_config/test_product_contracts.py
  - tests/product_config/test_preflight.py
  - tests/product_config/test_process_action.py
  - tests/product_config/test_wizard.py
  - tests/product_config/test_provider_credentials.py
  - tests/product_config/test_runtime.py
  - tests/product_config/test_server_and_cli.py
  - tests/product_config/test_session_baseline_wiring.py
  - tests/product_config/test_agent_context.py
  - tests/integration/test_product_process_profile.py
  - tests/evals/test_task_pack_execution.py
  - tests/integration/test_task_pack_execution.py
  - tests/product_config/test_schemas.py
  - tests/product_ui/test_cli.py
  - tests/evals/test_runner.py
  - tests/product_config/test_action_recovery.py
  - tests/product_config/test_native_process_profile.py
  - tests/product_config/test_native_process_action.py
  - tests/product_config/test_native_sandbox_profile.py
  - tests/product_config/test_native_sandbox_action.py
  - tests/product_config/test_native_host_command.py
  - tests/product_config/test_zero_config.py
  - tests/product_config/test_reasoning_transport_limits.py
  - tests/product_config/test_activation_precondition.py
  - tests/product_ui/test_configure_vendors.py
  - tests/product_config/test_command_rules.py
  - tests/product_config/test_private_directory.py
  - tests/product_config/test_retry_limit.py
  - tests/product_config/test_bailian_workspace_endpoint.py
  - tests/product_config/test_default_thinking_effort.py
  - tests/product_config/test_generic_execution_context.py
  - tests/product_config/test_working_habits.py
  - tests/product_config/test_command_ledger.py
supersedes: []
---

## 当前增量：无人值守的Server让Runtime在Turn开头告知上限（ADR 0180）

- [`server.run_product_stdio`](../../src/harnessix/product_config/server.py)的`unattended`（`harnessix exec`以`--unattended`启动）除完成守卫与用量未知后继续之外，另经`_ProductRuntimeStartup.limits_notice`传给`AgentRuntime(limits_notice=True)`：每个Turn的首个模型请求之前写一条上限说明，预算关口说明对所有Provider落为历史（见Agent模块“无人值守运行在开头告知上限”）。
- 交互启动的Server（终端界面）不开启；是否有稳定前缀（`history_notes`）不影响这一项。配置与Schema不变。
- 回归：`tests/product_config/test_server_and_cli.py`（只有无人值守的Server开启；真实Server上客户端传入的预算出现在首个模型请求里，公开事件标为`harnessix`）。

## 当前增量：产品运行时的Supervisor保有待命Owner（ADR 0168第2版D6）

- [`_process_supervisor`](../../src/harnessix/product_config/action_runtime.py)在POSIX上以`standby_owner=True`构造本次产品启动
  共享的`PosixProcessSupervisor`：每条命令交出Start帧后为下一条命令提前启动Owner，下一条命令不再等解释器启动与
  导入（Linux评测机上约215毫秒）。命令Profile、原生命令Profile和借用该Supervisor的Git进程宿主都经过它；每次启动
  的第一条命令仍现场启动。Windows仍每条命令现场启动Owner。
- 批准、Lease、审计与沙箱前缀的内容和顺序不变：待命Owner不带任何一条命令的配置，读到完整的Start帧之前不创建
  目标进程；产品配置与Action配置的Schema不变，没有新增开关。直接构造Supervisor的用途（独立Git、评测检查Profile）
  默认不开启。细节、安全论证与三平台验证清单见[Process Runtime模块设计](processes.md)开头的增量小节与ADR 0168
  “修订（第2版）”。
- 测试：[`tests/benchmarks/test_command_path_bench.py`](../../tests/benchmarks/test_command_path_bench.py)在真实产品运行时上
  核对三条命令只有第一条现场启动Owner。

## 当前增量：Seatbelt沙箱可写入macOS用户临时目录（ADR 0111第2版，Beta Issue #44）

- `native_sandbox.attest_native_sandbox`在Seatbelt下把`darwin_user_temp_dir()`加入`write_roots`（`_seatbelt_user_temp`）；HOME、工作区或受保护的状态目录位于其中、或取不到该目录时不加，策略与此前相同。负责人2026-11-18选方案A。

## 当前增量：`config`与`state`的JSON输出在管道里只写ASCII

- `product_config.cli`（`config diagnose/migrate`）与`state_backup_cli`经`cli_json.print_json`打印结果与错误：输出流不是终端时只写ASCII，与`exec`、`data`相同（见Product UI模块）。

## 当前增量：收尾由宿主保证（ADR 0148第2版，Beta Issue #4）

- [`wrap_up.WrapUpToolView`](../../src/harnessix/product_config/wrap_up.py)：本轮记入固定收尾说明之后，`select`返回空的工具集，`admit_call`以`tool_wrap_up_requested`拒绝尚未开始、经审批边界的调用；之前照原视图（通用执行时为全部工具）。
- `server._model_tool_view`始终安装它；`WRAP_UP_STEER`、`WRAP_UP_PROMPT`由界面直接引用。回归见`tests/product_config/test_wrap_up_stops_work.py`。
- 没有内层视图（通用执行）时`select`只读本轮用户消息的正文，`reads_turn_in_place`为`True`：Runtime把Session中的Turn直接交给它，
  不先深拷贝（ADR 0168）；有内层编码阶段视图时为`False`，内层视图照旧拿到独立的深拷贝。回归见`tests/agent/test_tool_view_turn.py`。
- 第4版：收尾之后的空目录带上`WRAP_UP_NOTICE`（`ModelToolSelection.notice`），进入请求末尾的目录说明；百炼qwen3.8-flash此前约五分之一的情况下在收尾后仍连续4～6次调用工具。

## 当前增量：按配置告诉模型它是谁（Beta Issue #17）

- [`model_identity.model_identity_fragment`](../../src/harnessix/product_config/model_identity.py)按当前Profile链生成一段运行时指令（`harnessix.model-identity/v1`）：主模型名与服务商（已知厂商写名称加主机名，百炼北京专属域名按`vendors.endpoint_host`归到百炼，自托管与未知端点只写主机名），回退模型依次列出；说明运行在Harnessix Code中，被问到身份时按配置回答，不自称配置以外的模型或厂商。
- `server.py`经`build_product_agent_context(extra_fragments=...)`放在Skill片段之前，主指令正文与版本不变。终端界面与`exec`都走这条装配，三个平台相同。
- 此前运行时指令没有任何身份说明：0.10.0b32上百炼qwen3.8-flash被问到时自称Claude（Issue截图）或Kimi（本机真实请求）；补上后真实请求2/2答“qwen3.8-flash，由阿里云百炼提供”。回归见`tests/product_config/test_model_identity.py`与`test_server_and_cli.py::test_product_server_model_catalog_reflects_verified_workspace_patch`。

## 当前增量：私有记录的“读出→修改→写回”跨进程串行（Beta Issue #15）

- [`private_json.serialized_update`](../../src/harnessix/product_config/private_json.py)在同目录的`<文件名>.lock`上取得跨平台独占锁（复用`domain/file_lock`，Windows `msvcrt.locking`、POSIX `flock`；最多等10秒，取不到时抛`PrivateJsonBusy`），用完显式放开再关闭（新增`release_exclusive_file_lock`：Windows说明关闭描述符后的放开时间不定）。工作区信任、命令免询问规则（保存与`approvals --remove`）、MCP信任的读改写都放进去。此前几个进程同时写，后写的覆盖先写的：0.10.0b32上4个进程同时写只剩1条，三个平台相同。
- `write_private_json`在Windows上替换被拒绝（`PermissionError`，目标正被其他进程读取）时重试至多2秒；POSIX的rename不受读者影响，那里的`PermissionError`照旧立即报出。
- 回归见`tests/product_config/test_private_json_concurrency.py`。

## 当前增量：旧配置在核实过档位的模型上运行时按中档思考（ADR 0146第2版）

- [`default_thinking.with_default_thinking_effort`](../../src/harnessix/product_config/default_thinking.py)：`runtime.default_provider_factory`创建OpenAI Chat适配器前调用。活动模型核实过档位（`wizard.effort_tiers_verified`）、不是自托管、Profile没有强度与思考上限且没有关闭思考、Provider没有思考协议或协议与`wizard.thinking_preset`一致时，补上预设协议（及`omit_tool_choice`）与`medium`；配置文件不变，候选记录的Profile与Provider也不变。
- 此前0.10.0b22及更早的配置在百炼qwen3.8上按服务端默认的最强档思考，只有启动提示建议重新configure；提示（`product_ui/config_hints.py`）已删除。
- 回归见`tests/product_config/test_default_thinking_effort.py`（含真实OpenAI Chat适配器发出的请求带`enable_thinking`与`reasoning_effort=medium`）。

## 当前增量：PowerShell命令带出原生程序的真实退出码

- PowerShell以`-Command`运行时，退出码只看最后一条语句成功与否，原生程序退出2、42都报成1（Beta Issue #12，PowerShell 7.6.9与5.1实测）。[`native_shells.shell_command_text`](../../src/harnessix/product_config/native_shells.py)在命令之后另起一行补上`POWERSHELL_EXIT_TRAILER`：`if (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE } exit 1 }`；`native_process._process_spec`拼参数时调用它（只改这一行，文件行数不变），其他Shell原样。
- 审批显示与执行计划绑定的仍是用户命令本身；补上的一段只出现在交给PowerShell的参数里。
- 边界：先有原生程序非零退出、最后一条cmdlet又出错时，报那个原生退出码而不是1；用户命令自己`exit`时这一段不执行。
- 回归见`tests/product_config/test_windows_host_command.py`：真实PowerShell上的退出码矩阵（Windows上用系统PowerShell，其他平台有`pwsh`或设置`HARNESSIX_TEST_PWSH`时运行）。

## 当前增量：百炼北京的业务空间专属域名按共享域名核对

- [`vendors.endpoint_host`](../../src/harnessix/product_config/vendors.py)：按端点核对的各表用的主机名。`{WorkspaceId}.cn-beijing.maas.aliyuncs.com`（阿里云文档2026-11-13核对，只认一段业务空间标识）归到`dashscope.aliyuncs.com`，其余原样。
- 使用它的地方：`wizard.known_context_window`、`wizard.thinking_preset`、`wizard.effort_tiers_verified`、`reasoning_models.reasons_by_default`（等待时间）与界面的`cost_estimate.list_price_for`。此前专属域名一律按未知端点处理：没有单价、没有窗口、不预设思考（服务端默认最强档）、读取超时30秒（Beta Issue #6）。其他地域不归并。
- 回归见`tests/product_config/test_bailian_workspace_endpoint.py`。

## 当前增量：配置的重试次数决定一次请求的尝试次数（ADR 0144第2版）

- **现象（Beta Issue #2）。** `configure --service-failure-retries 2`之后，端点连续返回HTTP 503时仍发出6次请求。
- **原因。** 两层机制：适配器在一次请求内按Profile的`max_attempts`重试（向导写6）；`service_failure_retries`只限制“用量未知”的失败连续多少次后停止。503、429这类明确拒绝和没建立的连接确定没有计费，记为完整的零用量，不属于“用量未知”，所以这个设置对它们不起作用。
- **修改。** [`runtime_options.request_attempts`](../../src/harnessix/product_config/runtime_options.py)：配置了`service_failure_retries`时，一次请求最多尝试N+1次（上限`MAX_REQUEST_ATTEMPTS = 6`）；没有配置时沿用Profile的`max_attempts`。[`build_provider_bundle`](../../src/harnessix/product_config/runtime.py)把这个次数交给每个候选（含回退Profile）的适配器；候选记录的Profile仍是配置里的原样。
- **边界。** 交互与无人值守模式相同；评测与冒烟直接使用模型配置的`max_attempts=1`，不经过这里。配置的回退模型是另一个Profile，主模型用完次数后仍会按同样的次数尝试回退模型。
- 回归见`tests/product_config/test_retry_limit.py`（含真实OpenAI Chat适配器面对一直503的服务）。

## 当前增量：状态目录缺失的各级父目录都按0700创建

- **现象。** 还没有运行过`harnessix code configure`就先用`harnessix exec --config <别处>`，`~/.harnessix`与`~/.harnessix/workspaces`被建成755，之后`configure`以“配置目录的权限是 755，需要 700”拒绝。
- **原因。** POSIX上`Path.mkdir(mode=0o700, parents=True)`只把权限用在最后一级，缺失的父目录按umask创建。服务端启动时[`state_owner._state_address`](../../src/harnessix/product_config/state_owner.py)准备状态目录的上一级，是先用`exec`的用户第一次创建`~/.harnessix`的地方。Windows分支原本就逐级创建私有目录（`prepare_state_parent`）。
- **修改。** 新增[`private_directory.make_private_directories`](../../src/harnessix/product_config/private_directory.py)：逐级创建缺失的目录，每一级0700；已有的目录不改动；最终不是目录时抛出`OSError`。向上查找到文件系统根（上一级等于自己）就停止：Windows上不存在的盘符或共享由随后的`os.mkdir`报错，而不是无限循环。`_state_address`的POSIX分支改用它。
- **边界。** 显式指定的状态目录（`--state-directory`、`HARNESSIX_PRODUCT_STATE_DIRECTORY`）缺失的父目录同样按0700创建，需要共享的上级目录应事先建好。已经是755的目录不自动修改，`configure`照旧给出`chmod 700`的提示。
- 回归见`tests/product_config/test_private_directory.py`。

## 当前增量：百炼qwen3.8的默认思考预设与声明窗口时的默认输出上限（0.10.0b19）

- **默认思考预设。** [`thinking_preset`](../../src/harnessix/product_config/wizard.py)新增百炼`qwen3.8-max*`、`qwen3.8-flash*`：协议`dashscope_enable_thinking`，照常发送`tool_choice`。新配置默认只在工具步骤思考，摘要等无工具请求不思考。此前这两个型号不预设协议，每个请求都按服务端默认思考：真实运行里32K窗口的摘要请求有1,228 Token的输出额度，其中1,149个被思考占用，摘要因截断作废。0.10.0b16的`explicit_thinking_switch`（只在显式`--thinking`时启用同一协议）因此不再需要，已删除；显式`--thinking`的行为不变。已有配置不变，重新配置后生效。
- **默认输出上限不超过窗口的四分之一。** 声明`context_window_tokens`时，`_output_limits`把默认输出上限收到`_default_output_cap`：窗口允许的最大值与窗口四分之一中较小的一个。此前思考型限额（32768）只按窗口允许的最大值收紧，32K窗口得到14,847（约45%），扣除工具定义与指令后历史只剩约4万字节；真实运行里单次输出最多用到约4千Token。
- **思考是否放得下按同一上限判断。** 思考要求输出上限至少16384（`THINKING_MIN_OUTPUT_TOKENS`）；`_window_fits_thinking`改按默认输出上限判断，窗口小于65536且用户没有显式要求时自动关闭思考（原分界约35.8K）。用户显式写了`tool_steps`或`every_step`时，输出上限仍放到窗口允许的最大值。
- **回归**：[`test_thinking_config.py`](../../tests/product_config/test_thinking_config.py)、[`test_wizard.py`](../../tests/product_config/test_wizard.py)。

## 当前增量：显式思考档位的开关协议（0.10.0b16）

- Beta反馈HX-03：`configure --vendor bailian --model qwen3.8-flash --thinking off`把`thinking: off`写进了Profile，但百炼的qwen3.8系列没有思考协议，设置从未发给模型；该模型在服务端默认思考，首轮4096个输出Token全部是思考内容，没有任何产出。
- [`explicit_thinking_switch`](../../src/harnessix/product_config/wizard.py)列出“服务端默认思考、但已求证可用参数开关”的模型族：百炼`dashscope.aliyuncs.com`上的`qwen3.8-max*`与`qwen3.8-flash*`使用`dashscope_enable_thinking`（百炼文档2026-11-11核对：两者为混合思考、默认开启；同系列另有只能思考的型号，因此按已核对的型号前缀列出）。
- 它与[`thinking_preset`](../../src/harnessix/product_config/wizard.py)分工不同：预设在默认配置里就启用协议；开关只在用户显式写了`--thinking`时由配置命令启用。未写`--thinking`时这两个模型仍不发送思考参数，默认行为、已有配置的序列化与摘要都不变（见[`reasoning_models`](../../src/harnessix/product_config/reasoning_models.py)）。

## 当前增量：Git来源读取的时限放宽到30秒（0.10.0b14）

- 用户决定（2026-11-11）：[`git_user_source_files`](../../src/harnessix/product_config/git_user_source_files.py)复核`.git`里几个小文件的单次读取时限由5秒放宽到30秒（`SOURCE_READ_TIMEOUT_SECONDS`），只限这条路径；执行时快照复核仍为5秒。背景：0.10.0b11起超时已如实报告为`git_user_observation_timeout`，但5秒在系统繁忙或杀毒软件扫描时仍会到期，CI macOS负载下复现并挡住发布。

## 当前增量：命令文本的免询问判定（ADR 0128，0.10.0b14）

- [`command_rules.py`](../../src/harnessix/product_config/command_rules.py)只看命令文本、不执行、不访问文件系统：`simple_command`把一条简单命令切成单词（复合命令、重定向、子表达式、变量、转义和非ASCII字符返回None）；`read_only_paths`识别内置只读命令并返回它引用的工作区相对路径；`rule_prefix`、`rule_matches`、`rule_label`处理“以后不再询问”的命令前缀；`allowed_relative_path`供调用方复核解析符号链接后的路径。路径检查沿用读工具的`WorkspaceReadPolicy`，免询问读到的内容不多于读工具。POSIX与PowerShell两套规则分别用对抗性用例覆盖（引号拼接、通配符、Windows尾点与短名称、`-参数:值`、弯引号等）。
- ADR 0128第2版（2026-11-29）：`read_only_paths`对内置只读命令里会写文件的选项返回None，交给用户：`tree`的`-o`（把列表写进指定文件，可覆盖工作区内任意非敏感文件）与`-R`（在每层子目录写`00Tree.html`），`file`的`-C`（写出`<魔数文件>.mgc`）。短选项逐个字母检查（`tree`接受`-ao`合写），长选项连同缩写检查（`file`的`--comp`即`--compile`）。其余内置只读命令逐个核对过，没有写文件的选项；PowerShell的只读集合不含这两个命令。

## 当前增量：Windows命令运行前补上`ProgramFiles(x86)`（0.10.0b14）

- 用户决定（2026-11-11，方案A）：执行计划的环境变量名合同不允许括号且已冻结，`ProgramFiles(x86)`不能随环境继承（0.10.0b13起不再继承）。[`native_shells.POWERSHELL_ARGUMENTS`](../../src/harnessix/product_config/native_shells.py)的固定前缀在设置UTF-8输出之后增加一句`${env:ProgramFiles(x86)}=[Environment]::GetFolderPath('ProgramFilesX86');`，由PowerShell向系统查询该目录并在命令运行前补上，不依赖继承的环境。合同与Schema不变。0.10.0b13及更早版本写入显式配置的参数仍被`fixed_shell`接受。Windows实机用真实PowerShell命令验证读到的值与系统一致。

## 当前增量：启动前失败归为确定未执行（0.10.0b13）

- 宿主与原生进程执行器在Lease确认不存在时，把`execution_environment_denied`、`process_spec_invalid`归为确定未执行（`process_preflight_failed`）：二者都发生在建立Lease、创建进程之前。此前被报成效果未知并中止整轮，Windows上每条命令都如此。详见[进程模块设计](processes.md)。

## 当前增量：默认工作习惯指令（ADR 0134）

- **内容**：[`agent_context.py`](../../src/harnessix/product_config/agent_context.py)的`_WORKING_HABITS`是运行时指令片段
  `harnessix.working-habits/v2`（2026-11-12，ADR 0134第2版），约1.6 KiB，六条习惯各带适用场合：
  1. 带工具调用的回复先用一句话写出当前判断或下一步；独立的只读查询合并发出（一次回复多个调用，或一条Shell命令多条命令）；
  2. 原因从代码与报告已能看清时先改后验；看不清时先复现，方式取代价最低且在项目默认配置下走到真实代码的那种（项目自己的测试运行器里的临时测试，或小脚本，仓库内外均可），代价高时先改后验；
  3. 改动之后重跑报告的情况与离改动最近的已有测试；这些测试失败即视为本次改动造成的回归（除非见过它在没有本次改动时也失败），改的是改动而不是测试；
  4. 优先采用与代码库里同类情况（兄弟选项、函数或命令，已有约定）一致的改法并完整照做，修根因而不是只修报告的例子，不加无关内容；
  5. 报告的情况与这些测试通过即完成，不为没人提出的情况扩展或重写，发现的其他问题写进最终答复；自己最近一次检查仍显示问题时不结束；
  6. 结束前复查整份改动（如`git status`与`git diff`），去掉只为排查留下的临时文件、调试输出与试验性修改，不动、不还原开始前就有的内容。
- **装配**：`generic_execution=True`（容器、本机沙箱、外部边界三种命令执行方式）时附带同一片段；它与命令在哪里执行无关，
  所以不复制进三份执行指令，单独升版本。Context按来源名排序，片段排在执行指令之后。
  没有命令工具的固定阶段编码工作流不附带，其指令与版本不变。
- **协调**：外部边界指令升为`harnessix.external-boundary-execution-instructions/v3`，删除“临时文件只放/tmp”一句
  （它禁止在仓库内用项目自己的测试方式复现）；通用指令v6不变，本机指令在主线另升为v5（ADR 0149的完成规则），与工作习惯并存。
- **评测与产品**：这些习惯此前只写在评测任务模板里，用户得不到。现在模型的做法只由产品默认指令决定，
  评测任务模板`swebench-task-v4.j2`只含题目与评测自身的事实，不再是评测与产品的差异来源；评测对产品配置的覆盖见§10。
- **回归**：[片段装配与文字](../../tests/product_config/test_working_habits.py)、
  [外部边界指令](../../tests/product_config/test_generic_execution_context.py)、
  [评测模板](../../tests/integrations/test_swebench_task_template.py)。离线测试只证明指令按设计送达，不证明模型遵循；
  效果由评测对照确认。

## 当前增量：命令账本（ADR 0135）

- **问题**：模型改坏了原本通过的检查后把失败归咎于环境，或把同一份补丁应用又回滚、原地重复同一条验证命令直到步数用尽；每条命令的结果和每次补丁事务宿主都已落账，却从不说明。
- **行为**：[`command_ledger.CommandLedgerNotices`](../../src/harnessix/product_config/command_ledger.py)实现Agent内核的`ToolStepNoticeSource`，每步工具结果落账后从本Thread各Turn的原始Item推导，只为刚结束的这一步给出事实：

  | 事实 | 判定 | 说明内容 |
  |---|---|---|
  | 回归 | 同一工具、同一规范化命令文本的上一次有退出码的运行以0退出，其后至少一次补丁或回滚成功，本次非零退出 | 通过发生在第几步（或更早的Turn）、其间最近3次补丁的`transaction_id`与路径；回滚工具通过验证时提示最近一次可回滚或收窄 |
  | 补丁反复 | 成功回滚所指向的补丁，其`diff_sha256`已被回滚过一次 | 同一份补丁已应用并回滚2次及其路径 |
  | 原地重复 | 同一条命令第3次得到相同退出码与相同stdout/stderr观察摘要，其间没有补丁或回滚成功 | 该命令已得到3次逐字节相同的结果 |

- **只说明一次**：回归只看紧邻的上一次运行，命令重新通过之前不重复，从未通过的命令永远不说明，失败早于补丁的不归到补丁上；另两类只在次数恰好到阈值的那一步给出。
- **范围**：只含`exec_command.*`与`host_command.*`；`command_ledger_notices(verified)`在没有通过验证的命令工具时返回`None`，固定Profile流程不启用。超时或被终止的运行不算退出；失败或结果未知的补丁不算工作区变化；Fork继承的历史不进账本。
- **边界**：不读取输出正文。检查的退出码被`| tail`、`; echo exit=$?`掩盖时没有“通过变失败”的事实可说；Shell命令自己对工作区的修改不被观察。
- **装配**：[`server.py`](../../src/harnessix/product_config/server.py)以`step_notices=command_ledger_notices(verified)`注入，没有新增配置字段。

## 当前增量：产品运行时启用会话基线（ADR 0131）

- [`_serve_product_stdio`](../../src/harnessix/product_config/server.py)构造`AgentRuntime`时传入`session_baseline=tools`：会话基线的观察端口就是本进程的`CodingToolRuntime`，与模型所用`git_status`、`git_review`共用同一个Git只读运行时。会话开始前工作区已有的未提交改动由此被记录、告知模型并在完成前复核（见[Agent模块设计](agent.md)“会话基线”）。
- 产品配置与Action配置的Schema不变，没有新增开关。入口没有git可执行文件（`--git-executable`未给出，或`harnessix code`、`harnessix exec`探测不到）时端口返回`None`，行为与此前相同。
- 测试：[`tests/product_config/test_session_baseline_wiring.py`](../../tests/product_config/test_session_baseline_wiring.py)以真实Git仓库核对接线，以及没有git时不生效。

## 当前增量：状态宿主锁不再阻止客户端状态改名（0.10.0b12）

- Windows上服务端运行期间，[`state_owner_windows.open_state_owner`](../../src/harnessix/product_config/state_owner_windows.py)一直固定状态父目录（即工作区状态目录）；此前该句柄只共享读，TUI以“临时文件再改名”保存客户端状态时WinError 32，每次提交任务都报`client_state_write_failed`（2026-11-11实机）。现以`allow_renames_inside=True`固定：允许目录内改名，目录本身、锚点与锁文件的身份复核不变。

## 当前增量：服务商菜单与智谱端点（0.10.0b11）

- **服务商菜单**：[`vendors.py`](../../src/harnessix/product_config/vendors.py)登记配置向导列出的国内服务商——DeepSeek官方、阿里云百炼、智谱——的接口地址、API Key变量名（`DEEPSEEK_API_KEY`、`DASHSCOPE_API_KEY`、`ZAI_API_KEY`，与各家官方文档一致）和推荐模型，每家第一个是默认（便宜且够日常编码）。它只决定“列什么”，上下文窗口、思考方式、等待时间与牌价不在此重复，由下列按端点核对的表决定；测试保证菜单里每个型号都有核对过的价格和窗口。
- **智谱端点**（官方文档核对于2026-11-10）：OpenAI兼容地址`https://open.bigmodel.cn/api/paas/v4`；GLM-5.3系列上下文100万Token，强制思考、不能关闭，因此不声明思考协议，按[`reasoning_models.reasons_by_default`](../../src/harnessix/product_config/reasoning_models.py)使用思考型传输限额；`tool_choice`“默认且仅支持auto”，[`wizard.auto_tool_choice_only`](../../src/harnessix/product_config/wizard.py)使向导写入`omit_tool_choice`；请求只认`max_tokens`，向导对该端点写入`output_token_parameter=max_tokens`。
- `wizard.current_config_digest`读出现有配置的摘要，交互向导询问替换时与原有的替换提示共用。

## 当前增量：旧配置自动使用思考型等待时间（0.10.0b9）

- 用户升级到0.10.0b8后没有重新运行`configure`，配置仍是旧向导写下的空闲读取30秒、单请求120秒，写带注释的长代码时仍报“连不上模型服务”。[`reasoning_models.effective_timeouts`](../../src/harnessix/product_config/reasoning_models.py)在构造Provider时，只把默认思考模型（百炼qwen3.8系列）的这组旧默认值按180秒、900秒使用；用户改过的值、其他模型、自托管端点和输出上限等参数都不变。`reasons_by_default`移到同一模块，向导与运行时共用。

## 当前增量：默认思考模型的传输限额与改配置后的切换（0.10.0b8）

- **传输限额**：百炼qwen3.8系列在服务端默认思考（2026-11-10实测flash与max都推送`reasoning_content`），产品写文件工具`apply_patch_batch`的参数又是整段生成完才一次发出；代码较长时，流中静默常超过默认30秒空闲读取，被当成`provider_transport`断线。用户在macOS上让Agent写带完整注释的拓扑排序，两次都在写文件那一步失败；同一任务探针记录到13～27秒的静默。[`wizard.reasons_by_default`](../../src/harnessix/product_config/wizard.py)对这类模型套用已有的思考型传输限额（空闲读取180秒、单请求900秒、输出32768），只改限额，不声明思考协议、不改请求参数。其他云端模型仍用原默认值。已有配置需要重新运行`configure`才会更新。
- **改配置后的切换**：Agent Server按CAS切换工作区的活动配置（ADR 0075第2.5节），产品入口此前从不提供旧指针，用户用`configure`换了模型后，用过的工作区每次启动都以`product_config_conflict`退出（界面只显示server_closed）。[`product_ui/activation.py`](../../src/harnessix/product_ui/activation.py)在启动前只读当前活动指针并作为前提交出，`harnessix code`、`exec`和`data`共用；用户显式给出前提时不变，全新工作区不加前提。读取与切换之间若有其他进程改动，Server仍按CAS拒绝。

## 当前增量：原生 Profile 扩展到本机沙箱（ADR 0111 第 1 步）

- **合同扩展**：`ProductNativeProcessProfile.backend` 增加 `seatbelt`、`bubblewrap`（本机沙箱）与 `host`（逐条批准的沙箱外命令，ADR 0113）；`workspace_mode` 增加 `read_only`；新增 `write_roots` 与 `allow_workspace_env_files`。
  - 新字段取默认值时不序列化，外部边界 Profile 与已有 Action 配置的摘要不变。
  - 沙箱专属字段只允许沙箱后端使用；非外部边界后端的环境预设不得覆盖 `HOME`、临时目录、`XDG_*` 与缓存变量。
- **bubblewrap 已接线**（第 2 步）：
  - [`native_sandbox.py`](../../src/harnessix/product_config/native_sandbox.py) 用启动时的工作区与状态目录（`NativeSandboxSite`）探测后端、推导策略，并把执行计划绑定为 `host_sandboxed/bubblewrap/none`。
  - 每条命令启动前：复核后端身份，清空私有 TMPDIR，遮盖工作区 `.env`。
  - 资源声明：工作区读或写、`write_roots` 写；断网时不声明网络资源。
  - 启动准备失败按 `process_preflight_failed` 记为未执行：共享宿主执行器现在把派生 `ProcessSpec` 纳入与启动相同的失败判定。
- **Seatbelt 已接线**（第 3 步）：
  - 证明阶段读取 App Server 环境与 `scutil --proxy` 中指向本机的代理端口，计入策略；
  - 用将要执行的同一份策略试运行一次，系统拒绝时报 `seatbelt_preflight_failed` 并省略工具；
  - 放行宿主回环，执行计划如实记为 `host_sandboxed/seatbelt/full`，资源声明包含网络连接。
- **沙箱外命令**（第 4 步，ADR 0113）：
  - `backend: "host"` 的原生 Profile 提供 `host_command.<id>`（执行器 `product.host-command.<id>`），必填 `reason`；
  - 计划如实记为 `host_guarded/host/full`，环境继承白名单并额外继承代理变量；
  - 始终需要人工批准。
- **宿主自动批准**：
  - [`sandbox_approval.py`](../../src/harnessix/product_config/sandbox_approval.py) 只批准按 Router 持久计划复核确为本机沙箱命令的审批，批准人为 `harnessix:sandbox-policy`；
  - 组合根在存在沙箱命令时提供应答器，`server.py` 把它传给 Agent 运行时。
- **零配置**：
  - [`zero_config.py`](../../src/harnessix/product_config/zero_config.py) 在用户入口显式请求时（预检请求的 `zero_config_actions`，App Server 的 `--zero-config-actions`），按本机探测生成命令工具：沙箱可用时为 `exec_command.shell` 加 `host_command.host-shell`，不可用时只有后者，并在说明中写明原因；
  - `load_product_action_config(None, zero_config=True)` 才使用它；不传时仍是原内建配置。
- **系统指令**：存在本机沙箱或沙箱外命令时，使用 `harnessix.native-execution-instructions/v5`（v4起要求工具调用之间的进度说明也使用用户的语言；提交时缺少Git作者身份就询问用户，不得沿用历史里其他人的身份；v5加入完成规则：只做被要求的事，用项目已有的检查验证一次，无法用现有工具验证的要求写进最终回答而不另造检查手段，做完立即给出最终回答，ADR 0149）；只有外部边界命令时使用 `harnessix.external-boundary-execution-instructions/v3`（ADR 0121第2版：命令直接在任务环境运行、改动保留，不断言网络，执行环境一段以外与通用指令逐字相同；v3按ADR 0134删除“临时文件只放/tmp”）；容器使用通用指令（`harnessix.generic-execution-instructions/v6`）。三者自2026-11-09起允许把同一文件最近一次成功`apply_patch_batch`结果中的`changes[].content_sha256`直接用作下一次修改的前置摘要，不必为取摘要重读（v1/v3只认完整read_file结果）。三者之后都附带同一份工作习惯片段（ADR 0134；自2026-11-28为`harnessix.working-habits/v3`，同日通用指令升为v7、外部边界指令升为v4并加入与本机指令相同的完成规则，ADR 0181）。
- **诊断**：Doctor 为沙箱原因码给出修复动作标识，例如 `install_bubblewrap`、`enable_unprivileged_user_namespaces`、`run_outside_sandboxed_parent`。
  - 零配置时 [`preflight_actions.py`](../../src/harnessix/product_config/preflight_actions.py) 用一次探测同时生成命令工具和建议性检查 `product_native_sandbox`（可用：`native_sandbox_<后端>`；不可用：原因码与修复标识），不影响能否启动；`run_product_preflight(sandbox_probe=...)` 可注入探测。可读说明在 `product_ui` 渲染时查表，报告合同不变。
- 进度见[原生进程沙箱变更设计](../changes/native-process-sandbox.md)。

## 当前增量：Skill产品装配（ADR 0125）

`skill_composition.py`在启动时发现`~/.harnessix/skills`和`<工作区>/.harnessix/skills`，把两个只读工具注册到Router，并由`CompositeAgentActionGateway`与内置Action合并。没有可用Skill时不注册工具，也不写提示词。目录快照放在进程私有临时目录，因为状态备份只接受固定文件清单。`skill_diagnostics.py`为`harnessix skills list`生成清单，并反查未被采用的文件。

## 当前增量：外部边界原生命令Profile（ADR 0121）

`ProductActionConfigV1.native_process_profiles`（为空时不序列化，旧配置摘要不变）声明不经容器执行的命令Profile，
本期后端只有`external_boundary`：隔离由启动Harnessix的一方提供（如Harbor任务容器），Harnessix不另加沙箱。
- 装配：配置显式声明且App Server环境`HARNESSIX_EXTERNAL_BOUNDARY=1`时才验证；否则能力报告省略并给出
  `external_boundary_unasserted`或`process_owner_unavailable`，不降级。Doctor与运行时共用同一份无状态证明。
- 执行：工具名`exec_command.<id>`、执行器`product.command-profile.<id>`，与容器命令Profile共用身份（ID互斥），
  公开输出合同、审批规则与启动恢复不变。执行计划记为`host_guarded/host/full`，能力提供方`external-boundary`。
- 语义：命令以工作区根为当前目录直接读写，改动保留；只得到Profile预设环境变量，不继承App Server环境；
  系统指令使用如实描述这些语义的外部边界版本（见上文“系统指令”）；
  非零退出码报`process_nonzero_exit`，超时、输出上限、账本对账与Eval测试Profile共用
  [`host_process_action.py`](../../src/harnessix/product_config/host_process_action.py)宿主执行器。
- 回归：[合同与证明](../../tests/product_config/test_native_process_profile.py)、
  [端到端执行](../../tests/product_config/test_native_process_action.py)。

## v24搜索语义Context（候选默认关闭）

正式合同、接线、失败边界与测试统一见[有界正则搜索设计](../changes/swebench-adapter-verified-25-pilot.md#v36有界正则搜索候选默认关闭)。
未将源码或离线接线通过视为真实质量改善；旧默认合同和指令不变。


## 可选修改前测试候选（默认关闭）

`allow_optional_pre_edit_profile=True`只能与非强制首轮baseline共同使用，要求唯一受控
Profile、Patch和完整Review目录。模型可先调查、复现或修改，但同响应不能Test+Patch；
预测试成功不能抵扣补丁后测试。启动/期限/取消/未知状态失败闭锁；只对确定非零退出开放
调查窗口。默认产品仍遵循既有契约，候选由SWE v8/v9显式装配。调用链与状态表见
[闭环整改详设](../changes/swebench-adapter-verified-25-pilot.md#工具闭环与工作区生命周期整改)。

## 显式搜索快照候选（默认关闭）

`grep` 3.x可返回同次原始文件观察的完整SHA，供已有Patch前置条件使用；旧2.x、
默认装配、权限、任务预算及Session历史不变。上下文只增加独立提示片段，归档省略保留
快照版本及完整性元数据。正式契约、失败边界、调用链、源码及测试映射统一见
[搜索快照设计](../changes/swebench-adapter-verified-25-pilot.md#搜索快照候选同次观察摘要默认关闭)。
离线通过不代表真实质量改善，配对前不得推广。

## 完整 Git 产品执行意图边界

[完整 Git 交付计划设计](../changes/m09-r4-git-delivery-plan.md)已实现无绑定全对象范围、
完整 Core→原 Route→Review 引用封套、严格实际类型快照及 512KiB 规范字节。
材料入口复用原 CAS 全图、父历史、目标树、Diff 及提交编码，不能签发批准或执行 Git。
[审批前准备与Core耐久恢复](../changes/m09-r4-git-agent-preplanning.md)已接入原Gateway：
注册准备器仅在首次规划前运行，完整Core原CAS写入及回读，原Route资源寻址恢复并重验。
原生实际Snapshot2必须等于完整预期，已存原Route不重新生成意图；这不证明Session归属或批准。
默认产品工具未变化；当前 ProductLink 的 Artifact/Session/Router/Transaction/CAS 原归属已由
[`git_business_associations.py`](../../src/harnessix/product_config/git_business_associations.py)只读交叉验真，
不读取外部 Workspace，也不授予恢复后执行权。NativeBridge、A/T2/D 写阶段、实时一致捕获、恢复和默认 Writer
仍须闭合，不将该关联验证当作 R4 或商业发布验收。

# Product Config模块设计

## 可选规划装配（不改变默认产品入口）

[`agent_context.py`](../../src/harnessix/product_config/agent_context.py)通过显式布尔开关新增独立
规划片段；[`coding_tool_view.py`](../../src/harnessix/product_config/coding_tool_view.py)只在
有效调查／修复阶段开放，baseline及强制测试／Review顺序不变。原单Profile选择按职责拆分。
契约、恢复与真实质量边界见[统一设计](../changes/swebench-adapter-verified-25-pilot.md#原生规划控制候选默认关闭真实质量未验收)，
默认字节兼容和阶段负控见[测试](../../tests/product_config/test_planning_workflow.py)。

共享Coding指令当前v21：post-patch-only路径建议40～60行/4096字节、字面量和窄检索，
缺证据允许扩读，不按Case分支、不强迫修改。其他产品装配、默认压缩开关及权限不变；
详见[v26增量设计](../changes/swebench-adapter-verified-25-pilot.md#v26候选输入成本反馈与聚焦源码分页)。


## 当前编码工作流：非零测试退出后的诊断

[`CodingWorkflowToolView.select`](../../src/harnessix/product_config/coding_tool_view.py)在修改后的
受控Profile以`process_nonzero_exit`结束时，开放原目录中的`read_file/grep/glob`及同一个Profile。
测试失败可能需要调查未改动的调用者，也可能需要纠正已观察的公开测试目标；不再限定为反复读取已改文件。
这不是自动重试：是否重测仍由Agent提案，并经过原Profile参数校验、审批、隔离和Turn资源门。

修复Patch仍需在最后一次验证后成功重读已修改的非删除文件；`grep/glob`不能代替该事实。
重新Patch后立即强制同一Profile验证，成功后才开放Git复核；非零失败不会授予Git复核或完成证据。
Artifact只在诊断被截断时广告。超时、启动失败、取消、未知效果、输出不可得和未识别错误仍关闭工具视图，
不开放Shell、网络、安装、Rollback或第二个Profile。
该选择完全从原持久调用/结果重建，没有新增状态、迁移或隐式恢复执行。
正负控见[选择规则](../../tests/product_config/test_coding_tool_view.py)；
离线Runtime覆盖搜索、重新选择验证、重读、修复、强制重测、Git复核及Session重放，见
[完整闭环测试](../../tests/product_config/test_coding_tool_view_runtime.py)。测试通过不等于SWE-bench质量验收。

原准备／审批证明的 Route 回读共用[父闭包进度接线](../changes/m09-r4-git-checkpoint-preparation.md#110-业务证明的原-route-父闭包进度接线)。只补显式计算工厂，真实 CAS、原 Store 观察、终端内部 Full、原首末复核及未知／foreign 调用身份保持；不启用默认 Writer 或据此关闭 R4。

Source 末轮 Snapshot 捕获显式接入[原生读取与纯编码进度](../changes/m09-r4-git-checkpoint-preparation.md#111-原-snapshot-捕获的分层控制)。仅准确 Git 控制的原 Task 可进入局部段；所有 CAS 写入、独立回读与最终成员读取仍执行完整检查。未知回调、子类和 foreign Task/线程保持原轨迹，不延长期限，不据此宣布深目录、默认 Writer 或 R4 验收完成。

## 紧凑模型表面候选（默认关闭）

`compact_instructions=True`把修改后验证路径的编码片段换成`harnessix.coding-instructions/v26`，保留安全、
最小改动、修改后强制测试、非零退出诊断、不弱化测试、Review与终态规则，SHA等细节交给Patch描述。
`patch_contract="compact"`经[`workspace_patch_compact`](../../src/harnessix/delivery/workspace_patch_compact.py)
以独立版本`harnessix.workspace-patch-compact/v1`公布较短英文描述与Schema；Router显式Schema与解码器机制保证
Binding、指纹、目录、审批与恢复一致派生，参数仍由同一`WorkspacePatchInput`严格解码，非法组合照旧以
`tool_invalid_arguments`失败且无审批或效果。离线测量首请求固定输入由3466降至2524 Token（含工作集指引）。
原只由本地SWE-bench显式v14与工作集组合启用，该评测路径已于2026-11-10删除，产品默认不开启；回归见
[紧凑Patch](../../tests/product_config/test_compact_workspace_patch.py)。离线通过不代表质量改善。

## 当前增量：类型化工具拒绝与配套协议升级

产品备份只接受冻结完整Session v30、v31或v32 checksum集合；拒绝任意旧前缀、重复/混合集合，以及旧迁移集合隐藏更新版本（v30→v21+、v31→v22+）事实。恢复原字节后沿正式初始化升级，不重签历史；配套Protocol 2.0不改变原Provider预算或价格。

完整契约、流程/时序/数据流、异常、迁移与回退见[专项详细设计](../changes/m09-r3-unknown-tool-recovery.md)。
对应回归见[验证用例](../../tests/product_config/test_rejection_backup_versions.py)。此增量不构成R3真实编码质量或R4完整Git交付通过。
以下历史版本小节用于解释演进；新写版本与新连接行为以此节及现行摘要为准。

## 1. 模块摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/product_config`](../../src/harnessix/product_config/) |
| 当前职责 | 严格加载和迁移产品配置；安全加载独立Action配置；从非敏感草案原子创建或CAS替换v2文件；选择模型Profile并解析版本化Secret；生成共享Preflight/Doctor与Action能力报告；构造Provider Bundle和同源Action目录；统一装配默认产品及正式Task Pack的Coding指令、动态Context和持久压缩；装配能力受限的Trusted Action组合；取得产品Action组合根Owner、执行跨Store扫描和启动只对账恢复；持久化双配置快照、原子活动指针、恢复扫描/报告及审计事实 |
| 非职责 | 不执行Agent Loop或替代Router审批权威；不保存Secret值；不实现配置热加载、远端配置中心、Keychain/KMS、模型目录发现、价格治理或通用依赖注入容器 |
| 上游调用者 | `harnessix config`、`harnessix agent-server`、0.9.1b的`harnessix code`stdio组合根、历史Eval Runner、自定义产品组合根和测试宿主 |
| 下游依赖 | Model Provider、Secret Provider、Session、Artifact、Coding Tool Runtime、Trusted Action、App Server、SQLite和安全文件读取 |
| 正式输入 | 最大256 KiB的严格UTF-8 Product Config v2；Product Config v1只允许显式迁移；独立Product Action Config v1可显式加载 |
| 持久化 | `product-config.db`保存无明文Product/Action Snapshot、双活动指针原子CAS、两条配置事件Hash链、Fallback事件链、Action恢复扫描及启动恢复报告 |
| 默认产品平台 | 配置、Configure和Doctor跨平台；macOS/Linux使用POSIX安全端口；Windows使用原生Handle读取及本地NTFS Patch候选，其他卷省略Patch；固定Process Profile只有在本机Engine、镜像、Owner、Sandbox与Secret全部验证后才跨平台广告 |
| 公共导出 | 包根导出数据合同；Codec、Store、Runtime、Migration和Server需从具体模块导入 |
| 代码版本 | 固定Profile契约反馈`9723b58688890672ec17ffd8d37d78507ed81ece`；其他已验收基线见各专项材料 |
| 当前完成度 | 0.9.1d、0.9.1e1～e5和f2c均已关闭；0.9.3c产品Action双层Owner、跨Store扫描、期限与只对账恢复已由CI 35691402329六实例验收关闭 |

本文是[`contracts.py`](../../src/harnessix/product_config/contracts.py)、
[`codec.py`](../../src/harnessix/product_config/codec.py)、
[`migration.py`](../../src/harnessix/product_config/migration.py)、
[`store.py`](../../src/harnessix/product_config/store.py)、
[`runtime.py`](../../src/harnessix/product_config/runtime.py)、
[`action_contracts.py`](../../src/harnessix/product_config/action_contracts.py)、
[`action_codec.py`](../../src/harnessix/product_config/action_codec.py)、
[`action_diagnostics.py`](../../src/harnessix/product_config/action_diagnostics.py)、
[`action_store.py`](../../src/harnessix/product_config/action_store.py)、
[`action_owner.py`](../../src/harnessix/product_config/action_owner.py)、
[`action_recovery.py`](../../src/harnessix/product_config/action_recovery.py)、
[`action_runtime.py`](../../src/harnessix/product_config/action_runtime.py)、
[`action_catalog.py`](../../src/harnessix/product_config/action_catalog.py)、
[`eval_process.py`](../../src/harnessix/product_config/eval_process.py)、
[`eval_action.py`](../../src/harnessix/product_config/eval_action.py)、
[`process_profile.py`](../../src/harnessix/product_config/process_profile.py)、
[`process_action.py`](../../src/harnessix/product_config/process_action.py)、
[`workspace_patch_review.py`](../../src/harnessix/product_config/workspace_patch_review.py)、
[`server.py`](../../src/harnessix/product_config/server.py)和
[`cli.py`](../../src/harnessix/product_config/cli.py)的当前事实源。决策理由见
[ADR 0075](../adr/0075-provider-profile-secret-and-safe-fallback.md)，历史研究证据见
[Provider、Profile、配置与安全Fallback源码研究](../research/provider-profile-config-and-safe-fallback.md)。

### 1.1 正式Coding Context装配

默认产品在认证Session、Provider、Tools和Action Owner均就绪后，通过
[`agent_context.py`](../../src/harnessix/product_config/agent_context.py)统一安装编码指令和三类动态Source，
输入上限与压缩阈值由[`context_budget.py`](../../src/harnessix/product_config/context_budget.py)换算。输出预留取当前Fallback链的最大`max_output_tokens`，不从未选用Profile扩大预留。输入估算按UTF-8字节计（一个字节至多一个Token）：链上Profile都声明`context_window_tokens`时取最小窗口，按每Token 3字节换算输入上限（窗口扣除输出预留与1536开销），压缩点由顶层`compaction`选择：默认`half_window`在历史达到窗口一半时压缩、压到四分之一；`third_window`在三分之一时压缩、压到六分之一（单次请求与累计输入更小，但有损压缩更频繁、每次都要等摘要，只用于有累计Token预算的无人值守任务；Harbor评测组别自ADR 0132起不再选择它，沿用产品默认）。摘要预留至多为压缩目标的四分之一（上限20480字节，`half_window`下即窗口的十六分之一），摘要输出至多4096 Token；出站请求整体须通过公开输出保护扫描（规范JSON至多`MAX_SCAN_BYTES`即1 MiB），换算后的窗口与输入上限因此不超过扫描容量的四分之三（786432字节，其余留给稳定线上目录与信封字段），262144 Token窗口恰在此上限（`half_window`触发393216字节、目标196608字节；`third_window`触发262144字节、目标131072字节），声明更大窗口不再提高阈值；任一Profile未声明窗口时沿用固定上限262144、触发131072、目标65536及2048 Token摘要，`compaction`不生效。实测代码与英文约3.5～4字节/Token，偶发超窗由Provider超限后的被动压缩兜底。

固定的每Token 3字节只在还没有真实用量时使用（ADR 0132）。工具结果以紧凑文本发送时，估算字节与真实输入Token之比实测为4.3～6.7（Multilingual正式评测，中位5.35），按3换算的“窗口一半”实际在真实窗口的30%左右触发。声明窗口时`product_context_budget`另给出真实Token口径的窗口（`ProductAgentContext.compaction_window`），产品Server把它交给`AgentRuntime(compaction_window=...)`：Runtime用上一请求的Context检查与Provider报告的输入Token校准触发点、目标与输入上限，使触发时整个请求的真实输入约为窗口的一半。校准只放宽上述数值；输入上限仍不超过786432字节，触发点另在其下留出一次退避的余量（约为输入上限扣除工具定义与指令后的五分之四），观测比例按每Token 8字节封顶。262144 Token窗口按固定比例换算已等于该容量，所以比例高于约4.8时触发点落在窗口一半之前（中位比例下约11.8万Token，45%）。未声明窗口时不校准。

产品Server在当前Profile链含`stable_prompt_prefix`的Provider时另开启`AgentRuntime(history_notes=True)`：预算与目录说明落为历史Item，请求只在末尾追加，服务端前缀缓存可以复用到上一请求末尾（见Agent模块“请求只追加与压缩点校准”）。
Runtime同时接收`async_context`、`compaction`及`summary_provider=bundle`，不创建第二HTTP Client。

正式Task Pack复用同一Factory而非专用解题Prompt；持久Context Inspection、压缩账本、活动窗口、取消、
费用与Secret公开保护沿用已有合同。没有新增配置v3或SQLite迁移，全部公共Schema保持不变。
完整设计、失败语义和测试见[R3产品Context统一装配](../changes/m09-r3-product-context-composition.md)。

编码指令当前为`harnessix.coding-instructions/v5`：替换/删除前置条件只允许使用默认
`read_file`在`digest_status=complete`时返回的`content_sha256`；分页revision和可见片段摘要不得替代。
此规则不授予写权限，审批、事务及写前复核保持原合同；新公开快照合同见
[可信文件快照及受管修改详设](../changes/m09-r3-trusted-file-snapshot.md)。

v4明确最终格式只约束交付正文，不能直接输出完成JSON或把文本工具语法当作真实执行。
同源Factory用于产品和Task Pack；原持久指纹、Source及Compaction不变。
工具目录和历史采用共享可读别名，不迁移原内部工具身份、不解析正文触发执行；
详见[原生工具身份映射与实际执行](../changes/m09-r3-native-tool-invocation.md)。

[共享编码流程详设](../changes/m09-r3-coding-workflow-instructions.md)明确首次受管Patch前的独立基线、
最后修改后的最终检查、正常非零退出与Artifact引用读取的衔接，以及路径/严格参数错误后的新调用。
单次修改后检查不能补为两阶段事实，Prompt不强制状态转换；产品与正式评测共用一份固定正文，
UTF-8不超过原v2的2751字节，Context/Compaction、Tool Schema、批准与Task Pack门槛不变。
实际请求映射和Session重开回归不是模型遵循率、完整20 Trial成绩或R3验收通过。

v5补充通用文件定位策略：文件名/路径模式优先已有有界`glob`，内容线索优先字面量`grep`，
不以非递归`list_files`逐级下降作为源码定位策略；目录规则、权限、截断和原失败语义不变。
共享正文为2747 UTF-8字节，仍在原2751字节护栏内；不扩大Token、步数或Context索引。
[深目录导航详设](../changes/m09-r3-bounded-source-navigation.md)区分指令发布、工具能力反例与真实模型行为：
离线回归不证明模型必然遵循，更不能将BETA-001原四步失败改写为通过。
后继[v5同条件真实复验](../validation/beta-001-readonly-analysis-2026-10-07-v2/README.md)仍四次逐级目录导航、零`read_file`，
没有观察到改善；停止同条件重复发送，完整分析与业务整改门禁保持开放。

后继[新范围与任务计划分析](../validation/beta-001-readonly-analysis-2026-10-07-v3/README.md)成功读取8件源码、9次结果，
但累计103,826 Token超过该独立计划100,000上限，Turn失败；模型末段结论另有关键未读和权限误述。
该新计划不能归因于共享指令v5单一变化，也不能替代完整源码分析或真实编码质量验收。

## 2. 需求背景

Model Adapter只能解决“如何向一个已知端点发请求”，不能独立回答生产产品中的以下问题：

1. 本次进程究竟使用哪个Provider、精确模型和请求资源边界；
2. 用户选择的Profile是否属于已经加载的配置，Fallback链是否被伪造或重排；
3. API Key如何在不进入配置、Session、审计和错误正文的前提下交给SDK；
4. 配置文件被替换、软链接、硬链接或并发改写时应继续启动还是失败关闭；
5. 多个进程同时激活配置时，如何避免丢失同一配置内的Profile切换；
6. Provider失败后何时可以自动切换，何时继续切换会造成重复文本、重复Tool Call或错误计费；
7. v1配置如何在崩溃、重复执行和非协作写入下安全升级；
8. 启动失败时如何保证不会发布活动配置或开放一个内部未就绪的stdio Server；
9. 运维如何区分源文件字节变化、配置语义变化、活动选择变化和运行时Fallback事实。

Product Config以一个独立控制面回答这些问题。它不接管Model Adapter、Agent Runtime或App Server，
而是在产品启动边界把它们装配为一个可验证、可审计、失败关闭的运行实例。

## 3. 设计目标、非目标与术语

### 3.1 当前设计目标

1. 配置合同严格、冻结、可生成JSON Schema，未知字段与类型隐式转换失败关闭；
2. 原始文件字节身份与规范领域语义身份分离，分别服务迁移CAS和运行时绑定；
3. Provider、Profile和Secret Source具有稳定标识、确定排序和完整引用校验；
4. Fallback图无环、无重复展开且受Profile数和全局尝试账本上限约束；
5. Profile选择形成带摘要的不可变证据，诊断和构造前重新与Snapshot核对；
6. 配置只保存Secret名称、声明版本和受信环境变量定位，不保存值；
7. 启动前离线检查能力、依赖、Secret版本和API Key格式，不发送模型请求；
8. Provider候选全有或全无构造，失败与关闭均尽力回收所有已创建Client；
9. 自动Fallback只发生在零响应暴露、失败可重试且审计已提交的边界；
10. 配置加载、激活、迁移和Fallback形成可重放、可校验的持久事实；
11. v1迁移使用源摘要CAS、同目录私有备份、原子替换和目录同步；
12. 默认产品启动在所有组件进入托管生命周期后才CAS激活并开放stdio；
13. 稳定Kernel错误不包含底层异常和Secret，CLI意外错误统一脱敏；
14. 配置、状态目录与模型可操作Workspace保持隔离。
15. Product与Action配置保持独立Schema，但活动指针必须在同一事务中切换；
16. Doctor只读证明Action能力，不创建State Root、Process Lease或业务命令；
17. 启动必须先按上一活动Action配置结算在途Route，再发布候选目录；
18. `running/reconciling/unknown`恢复只调用Reconcile，不自动重放效果。

### 3.2 明确非目标

- 不支持JSONC、YAML、TOML、include、模板替换、命令替换或远端配置URL；
- 不在运行中热替换Provider Bundle，不迁移已开始的Turn；
- 不保存API Key、OAuth Token、自定义Header或供应商响应；
- 不提供系统Keychain、Vault、KMS或云Secret Manager Adapter；
- 不自动探测可用模型、上下文窗口、价格或供应商实时能力；
- 不为失败Provider流做协议续传，Fallback总是新的完整请求；
- 不在响应或Tool Call暴露后透明切换Provider；
- 不把Hash链声明为抵御同用户恶意进程的密码学签名日志；
- 不提供任意配置编辑器、配置热加载、集中式配置服务或多租户控制面；Configure只生成单Provider/单Profile安全起始配置；
- 不默认装配任意Shell、Commit、Push、远端MCP或公网Git认证；
- Windows显式Git进入[原生读取候选](../changes/m09-r4-windows-native-git-read.md)；Workspace Patch只在本地固定NTFS及原生端口检查成立时广告，详见[R4原生文件事务设计](../changes/m09-r4-windows-native-file-transactions.md)。固定Container Process只有能力证明成立才广告。

### 3.3 关键术语

| 术语 | 含义 |
|---|---|
| Source SHA256 | 配置文件原始字节SHA256；空白和键顺序变化也会改变，用于迁移CAS |
| Config SHA256 | 对`ProductConfigV2`规范领域值计算的摘要；语义相同的配置共享身份 |
| Snapshot | 同时绑定Source SHA、Config SHA、加载时间和v2配置的不可变对象 |
| Profile | Provider、精确模型、能力、HTTP资源边界、内部重试和Fallback列表的命名组合 |
| Selection | 从一个Snapshot展开得到的Profile/Provider/Model候选链及其摘要 |
| Environment Secret Source | Secret引用到一个受信宿主环境变量名的白名单映射，不包含Secret值 |
| zero exposure | 当前候选只产生Attempt/Usage内部事实，尚未产生任何其他Provider Event |
| Safe Fallback | 零暴露、可重试、错误码允许、有下一候选且审计成功时进行的候选切换 |
| active pointer | SQLite中唯一的`config_sha256 + profile_id`运行选择 |
| activation CAS | 以期望旧配置摘要和旧Profile同时匹配为前提更新active pointer |
| audit head | 持久事件链最后一项的连续序号和摘要 |
| product composition root | `run_product_stdio`，负责按固定顺序建立和关闭产品依赖 |
| Action Config SHA256 | 独立`ProductActionConfigV1`规范摘要；用于能力目录、活动CAS与恢复配置身份 |
| Action recovery owner | 先以旧配置只对账，再以候选配置构造Gateway的产品生命周期Owner |

## 4. 当前能力与产品边界

| 能力 | 当前实现 | 默认产品使用 | 尚未实现 |
|---|---|---|---|
| v2严格配置 | 完整 | 是 | 多来源合并与热加载 |
| v1读取 | 仅迁移模式 | 否，Server拒绝 | v0或任意未来版本迁移 |
| Schema | 全部版本化提交产物与运行时逐字比较 | CLI/外部工具可用 | Schema兼容自动评估 |
| 安全读取 | 复用`SecureWorkspaceReader`并增加POSIX私有文件检查 | 是 | 非POSIX所有者/ACL等价私有证明 |
| Profile选择 | 绑定完整候选链和摘要 | 是 | 模糊模型查找、能力自动降级 |
| 离线诊断 | 合同、能力、依赖、Secret版本、Key格式 | 启动前执行 | DNS、认证、模型存在性和价格探测 |
| Secret | Environment Source、精确声明版本、可变副本清零 | 是 | Keychain/KMS和真实版本证明 |
| Provider Factory | OpenAI-compatible与Anthropic | 是 | 动态Provider插件 |
| Fallback | 零暴露、三类失败、先审计后切换 | 是 | 熔断、健康评分、跨进程路由 |
| 配置Store | Snapshot、active CAS、双Hash链 | 是 | 容量/保留策略、签名、备份编排 |
| v1→v2迁移 | 文件锁、CAS、备份、原子替换 | CLI显式执行 | 配置DB与文件跨资源原子事务 |
| stdio组合根 | Preflight后固定Workspace只读Tool、条件式Patch及Artifact路径；Windows显式Git读取候选 | macOS/Linux/Windows | 完整编码、安装升级与原生Git验收 |
| Product Action合同/目录 | 严格Action Config、固定Process Profile、短时能力报告、同源Descriptor/Binding目录 | 默认Patch；外部配置可启用已证明Process Profile | 热加载、远端配置与任意命令 |
| Action配置/恢复Store | 来源快照、Hash链、恢复报告、双配置原子CAS | e5已验收 | 签名日志、保留策略和跨机器配置控制面 |
| Artifact | Session绑定的SQLite Store、Tool/Agent共享Owner和Scoped协议Reader | 默认产品已启用`artifact/read` | GC调度、指标和长期容量治理 |
| Telemetry | 稳定错误、诊断和审计可查询 | 未接入Observer | 指标、Trace、SLO和导出接口 |

## 5. 模块上下文与信任边界

```mermaid
flowchart LR
    Operator["用户或进程管理器"] --> CLI["config CLI / agent-server"]
    CLI --> Codec["Strict Codec"]
    Codec --> ConfigFile["私有配置文件"]
    CLI --> Migration["Migration"]
    Migration --> ConfigFile
    CLI --> Runtime["Product Config Runtime"]
    Runtime --> SecretPort["SecretProvider"]
    SecretPort --> Env["受信进程环境"]
    Runtime --> Model["OpenAI / Anthropic Adapter"]
    Runtime --> Store["SQLiteProductConfigStore"]
    Store --> DB[("product-config.db")]
    CLI --> Composition["run_product_stdio"]
    Composition --> Runtime
    Composition --> Session["Session Store"]
    Composition --> Tools["Coding Tool Runtime"]
    Composition --> App["App Server stdio"]
    App --> Client["Agent SDK / CLI"]
```

**图示说明：** 配置文件和环境是启动控制面输入；模型只能通过Runtime构造的Provider访问Secret副本；
`product-config.db`不保存Secret值；Workspace通过Tool Runtime进入模型可操作数据面，因此配置和状态必须位于
Workspace之外。App Server只在配置、Provider、Session和Tool全部就绪且激活成功后开放。

### 5.1 允许依赖

| 方向 | 规则 |
|---|---|
| CLI/Server → Product Config | 允许；只能通过公开合同和应用函数装配 |
| Product Config → Models | 允许；向Adapter传递显式API Key，不让Adapter自行选择产品Secret来源 |
| Product Config → Secrets | 允许；依赖`SecretProvider`端口和Environment实现 |
| Product Config → Workspace Reader | 允许；仅用于安全读取受信配置文件 |
| Product Config → SQLite | 允许；只保存无明文控制面事实 |
| Product Server → Session/Tools/App Server | 允许；组合根拥有创建和关闭顺序 |
| SafeFallbackProvider → Config Store | 允许；切换前同步持久化决策 |

### 5.2 禁止旁路

- Model Adapter不得从Product Config对象中获得任意环境映射或Secret Source列表；
- 配置文件不得直接包含Secret值；
- Profile选择不得由调用方只提交字符串数组后跳过Snapshot重算；
- Server不得在离线诊断失败、Provider部分构造或激活CAS冲突时开放stdout协议；
- Fallback不得由网关或上层在响应暴露后透明执行；
- Store不得保存模型响应、Prompt、Tool参数、环境值或Provider SDK异常正文；
- Tool Runtime不得读取或修改配置文件、状态数据库及其父控制目录；
- 迁移不得在没有完整小写源SHA256的情况下覆盖文件；
- 事件链损坏后不得删除异常行并继续追加。

## 6. 包结构与推荐阅读顺序

| 顺序 | 文件 | 规模 | 阅读目标 |
|---:|---|---:|---|
| 1 | [`contracts.py`](../../src/harnessix/product_config/contracts.py) | 497行 | v1/v2、Snapshot、Selection、Diagnostic、Receipt和两类Audit合同 |
| 2 | [`test_contracts_and_codec.py`](../../tests/product_config/test_contracts_and_codec.py) | 201行 | 严格类型、排序、图、能力、路径与资源上限 |
| 3 | [`codec.py`](../../src/harnessix/product_config/codec.py) | 165行 | JSON解码、私有文件检查、安全读取和双摘要构造 |
| 4 | [`runtime.py`](../../src/harnessix/product_config/runtime.py) | 410行 | 选择核验、诊断、Secret生命周期、Factory和Fallback状态机 |
| 5 | [`test_runtime.py`](../../tests/product_config/test_runtime.py) | 419行 | 零暴露边界、审计门禁、构造回滚和关闭语义 |
| 6 | [`store.py`](../../src/harnessix/product_config/store.py) | 496行 | SQLite Schema、CAS、事务和Hash链校验 |
| 7 | [`migration.py`](../../src/harnessix/product_config/migration.py) | 200行 | 文件锁、源CAS、备份、替换及崩溃点 |
| 8 | [`test_migration_and_store.py`](../../tests/product_config/test_migration_and_store.py) | 334行 | 替换前后恢复、权限、CAS及篡改失败关闭 |
| 9 | [`server.py`](../../src/harnessix/product_config/server.py) | 166行 | 产品组合根、路径隔离、平台门禁和生命周期事务 |
| 10 | [`cli.py`](../../src/harnessix/product_config/cli.py) | 116行 | 命令参数、stdout/stderr与错误脱敏 |
| 11 | [`test_server_and_cli.py`](../../tests/product_config/test_server_and_cli.py) | 311行 | 启动、失败回滚、固定Workspace与CLI输出 |
| 12 | [`test_provider_credentials.py`](../../tests/product_config/test_provider_credentials.py) | 121行 | 真实Adapter显式凭据注入及canary不泄漏 |
| 13 | [`test_schemas.py`](../../tests/product_config/test_schemas.py) | 46行 | 提交Schema和示例与运行时合同同步 |
| 14 | [`action_contracts.py`](../../src/harnessix/product_config/action_contracts.py) | 动态 | 理解固定Process Profile、Secret引用和能力报告合同 |
| 15 | [`process_profile.py`](../../src/harnessix/product_config/process_profile.py) | 动态 | 理解Engine、镜像、Owner、Sandbox和Secret能力如何全部证明后才形成可执行Profile |
| 16 | [`process_action.py`](../../src/harnessix/product_config/process_action.py) | 动态 | 理解公共`profile/selectors`如何派生执行合同、进入Router并发布终态Artifact |
| 17 | [`action_composition.py`](../../src/harnessix/product_config/action_composition.py) | 动态 | 区分已接入的Patch组合与尚未接入Server的Process候选链 |

## 7. 内部架构与责任分层

```mermaid
flowchart TB
    Contract["contracts\n领域合同与跨字段不变量"]
    Codec["codec\n有界解析与安全读取"]
    Migration["migration\nv1到v2文件事务"]
    Store["store\nSnapshot / CAS / Hash链"]
    Runtime["runtime\nSelection / Diagnose / Factory / Fallback"]
    Server["server\n产品组合根"]
    CLI["cli\n参数与进程退出合同"]

    Codec --> Contract
    Migration --> Codec
    Migration --> Contract
    Store --> Contract
    Runtime --> Contract
    Runtime --> Store
    Server --> Codec
    Server --> Runtime
    Server --> Store
    CLI --> Codec
    CLI --> Migration
    CLI --> Runtime
    CLI --> Store
    CLI --> Server
```

`contracts`是稳定数据语义中心；`codec`只负责从字节建立合法对象；`runtime`只在合法Snapshot上工作；
`store`保存不可变事实与当前指针；`server`承担跨子系统生命周期事务；`cli`不复制领域规则。

## 8. 配置聚合与关系模型

```mermaid
classDiagram
    class ProductConfigV2 {
      spec_version
      active_profile
      secret_sources
      providers
      profiles
      profile_chain()
    }
    class EnvironmentSecretSourceConfig {
      secret
      environment_variable
    }
    class SecretReference {
      name
      version
    }
    class ProviderDefinition {
      provider_id
      kind
      base_url
      credential
      output_token_parameter
    }
    class ModelProfile {
      profile_id
      provider_id
      model
      capabilities
      required_capabilities
      fallback_profiles
      request_limits
    }
    class ProductConfigSnapshot {
      source_sha256
      config_sha256
      loaded_at
      config
    }
    class ProfileSelection {
      selected_profile
      profile_chain
      provider_chain
      model_chain
      selection_sha256
    }
    ProductConfigV2 "1" *-- "1..32" EnvironmentSecretSourceConfig
    EnvironmentSecretSourceConfig *-- SecretReference
    ProductConfigV2 "1" *-- "1..16" ProviderDefinition
    ProviderDefinition *-- SecretReference
    ProductConfigV2 "1" *-- "1..32" ModelProfile
    ProductConfigSnapshot *-- ProductConfigV2
    ProductConfigSnapshot --> ProfileSelection : derives
```

配置聚合使用数组而不是以ID为Key的自由对象。数组必须规范排序且ID唯一，使审阅Diff、Schema约束和摘要输入
保持确定。Fallback列表保留声明顺序，因为顺序直接影响运行行为。

## 9. 基础合同与字段设计

所有Product Config合同继承
[`ProductConfigContract`](../../src/harnessix/product_config/contracts.py)，统一使用
`extra="forbid"`、`frozen=True`、`strict=True`和`allow_inf_nan=False`。调用方不能用字符串`"2"`
替代整数，也不能在构造后原地修改对象。

### 9.1 `SecretReference`

| 字段 | 类型/限制 | 语义 | 是否可持久化 |
|---|---|---|---|
| `name` | 1～128字符；字母开头；字母、数字、`_ . -` | 逻辑Secret身份 | 是 |
| `version` | 1～128字符；非空单行；拒绝NUL/CR/LF | 部署者声明的精确版本 | 是 |

`version`不是Secret值摘要，也不会由Environment Provider从外部系统验证。它证明配置和Source声明一致，
不能证明环境变量值没有在同一声明版本下被替换。

### 9.2 `EnvironmentSecretSourceConfig`

| 字段 | 类型/限制 | 语义 |
|---|---|---|
| `secret` | `SecretReference` | 可被Provider精确引用的名称与版本 |
| `environment_variable` | 1～128字符；大写环境变量格式 | 受信宿主中的值定位 |

同一v2配置中，一个环境变量最多对应一个Secret引用；多个Provider共享凭据时必须共享同一个引用。

### 9.3 `ProviderDefinition`

| 字段 | 类型/限制 | 语义 |
|---|---|---|
| `provider_id` | 小写稳定标识，最多64字符 | Profile引用和审计身份 |
| `kind` | `openai_chat`或`anthropic` | Factory选择 |
| `base_url` | 最多2048字符，经`ModelHTTPConfig.validate_url`验证 | 精确Provider端点 |
| `credential` | `SecretReference` | API Key引用 |
| `output_token_parameter` | `max_completion_tokens`、`max_tokens`或空 | OpenAI-compatible输出参数差异 |
| `thinking_protocol` | `dashscope_enable_thinking`、`deepseek_thinking_type`、`vllm_chat_template`或空（默认空、不序列化） | 端点已求证的思考开关格式；空表示不发送任何思考参数，声明后要求`output_token_parameter=max_tokens`；`vllm_chat_template`经`chat_template_kwargs.enable_thinking`交给模型对话模板 |
| `omit_tool_choice` | 布尔，默认`false`、不序列化 | 端点强制工具选择不可靠时不发送`tool_choice`，由可执行集收窄、目录说明与Runtime校验约束 |
| `normalize_tool_arguments` | 布尔，默认`false`、不序列化；向导对所有端点预设`true` | 模型把数组/对象工具参数编码成JSON字符串时，按工具Schema还原后再校验；只在Schema声明该位置为容器且字符串能严格解析成同类容器时还原 |
| `repair_tool_arguments` | 布尔，默认`false`、不序列化 | 映射Model层同名开关：畸形工具参数先做两类保意图修复，仍非法则只拒绝该次调用、回合继续；回环端点预设开启 |
| `compact_tool_results` | 布尔，默认`false`、不序列化；仅`openai_chat` | 映射Model层`tool_result_format="text"`：搜索、读取与命令结果以紧凑文本发给模型，其余结果与持久历史不变；向导不预设，Harbor评测组别显式开启 |
| `stable_prompt_prefix` | 布尔，默认`false`、不序列化 | 开头只放固定指令，逐请求说明（预算、工具目录）以`[Harness note]`末尾user消息发送：前缀跨请求不变以命中自动前缀缓存，也满足只接受开头一条system消息的模板 |
| `pricing` | `unknown`或`free`（默认`unknown`、不序列化） | `free`只允许回环地址端点，用于本机自托管模型按0元计价 |

Anthropic定义禁止配置OpenAI输出Token参数、思考协议与工具选择参数。端点验证复用Model模块，不在Product Config复制网络规则。

### 9.4 `ModelCapabilities`

| 字段 | 默认值 | 不变量 |
|---|---:|---|
| `tool_calls` | `true` | 可声明关闭 |
| `parallel_tool_calls` | `true` | 为真时`tool_calls`必须为真 |
| `streaming_usage` | 固定`true` | 当前产品要求流式用量事实 |

`satisfies(required)`逐项判断候选声明能力是否覆盖首选Profile要求。它不连接Provider验证声明真实性。

### 9.5 `ModelProfile`

| 字段 | 范围/默认 | 运行语义 |
|---|---|---|
| `profile_id` | 稳定小写标识 | 用户选择与Fallback节点身份 |
| `provider_id` | 稳定小写标识 | 引用Provider定义 |
| `model` | 1～256字符，受限模型名字符集 | 发送给Adapter的精确模型 |
| `capabilities` | 默认工具、并行工具、流式用量均开启 | 候选声明能力 |
| `required_capabilities` | 默认只要求流式用量 | 首选Profile对整条链的最低要求 |
| `fallback_profiles` | 最多5个、有序、唯一、不含自身 | 深度优先展开的后继节点 |
| `max_output_tokens` | 1～1,000,000；默认4096 | Adapter输出上限 |
| `context_window_tokens` | 8192～2,097,152；默认空、不序列化 | 模型上下文窗口（真实Token）；声明后Context输入上限与压缩阈值按窗口换算，须大于两倍输出上限与1536之和 |
| `timeout_seconds` | `(0,3600]`；默认120 | 整体请求超时 |
| `io_timeout_seconds` | `(0,300]`；默认30 | 单次I/O超时 |
| `max_attempts` | 1～5；默认2 | 当前Provider内部尝试数 |
| `retry_delay_seconds` | `[0,10]`；默认0.5 | Adapter重试等待 |
| `max_request_bytes` | 1 KiB～16 MiB；默认2 MiB | 序列化请求上限 |
| `max_response_bytes` | 1 KiB～16 MiB；默认2 MiB | 累计响应上限 |
| `max_frame_bytes` | 128 B～1 MiB；默认256 KiB | 单流Frame上限 |
| `max_chunks` | 1～100,000；默认10,000 | 流Chunk数量上限 |
| `thinking` | `tool_steps`、`every_step`、`off`或空（默认空、不序列化） | 空随Provider：声明思考协议时为`tool_steps`（只在提供工具的请求思考，摘要与收尾回复不思考），否则不思考 |

实际思考模式非`off`时，`max_output_tokens`至少16384，且`max_chunks`不低于输出上限、`max_response_bytes`不低于128字节×输出上限（推理计入输出且约一个SSE帧/Token）；Profile声明思考模式而Provider未声明协议时失败关闭。新字段取默认值时不进入序列化，既有配置的Config SHA与运行行为不变。

Profile既是模型选择，也是Provider I/O和重试预算。改变任一字段都会改变Config SHA。

## 10. 顶层v2合同与图不变量

[`ProductConfigV2`](../../src/harnessix/product_config/contracts.py)包含：

| 字段 | 数量 | 规范 |
|---|---:|---|
| `spec_version` | 1 | 固定`harnessix.product-config/v2` |
| `active_profile` | 1 | 必须存在于`profiles` |
| `secret_sources` | 1～32 | 按Secret名称排序，名称唯一，环境变量唯一 |
| `providers` | 1～16 | 按Provider ID排序且唯一；Secret名称和版本精确存在 |
| `profiles` | 1～32 | 按Profile ID排序且唯一；Provider和Fallback引用完整 |
| `completion_guard` | 0～1 | 布尔，默认`false`、不序列化；开启后不像完成的纯文本回复改为宿主补发继续提示，每Turn的补发次数随未完成迹象在2～6次间变化、有硬上限（见Agent模块§13.4，ADR 0124第2版），用于无人值守任务；向导不预设，Harbor评测组别显式开启 |
| `compaction` | 0～1 | `half_window`或`third_window`，默认`half_window`、不序列化；当前Profile链都声明`context_window_tokens`时选择压缩点（见§1.1），未声明窗口时不生效；向导不预设；Harbor评测组别不再覆盖它（ADR 0132），已登记的评测与产品差异只剩`completion_guard`、任务模板与每步输出上限 |

评测对产品配置的覆盖只有上表的`completion_guard`与`compaction`，以及评测Profile放宽的单步输出上限
（[`harnessix_configs.py`](../../integrations/harbor/harnessix_configs.py)的`EVAL_PROFILE_OVERRIDES`）；
运行器一侧的差异（自动审批、预算、任务命令环境）见[评测接入](../operations/evaluation-integrations.md)。
模型的做法不在差异之列：工作习惯是产品默认指令（ADR 0134），评测任务模板只含题目与评测自身的事实。

每个Profile都独立展开整条Fallback链并验证：

1. DFS访问期间再次访问`visiting`节点表示环；
2. 再次访问`visited`节点表示展开重复，即菱形共享也被拒绝；
3. 展开结果最多6个Profile；
4. 所有候选`max_attempts`之和最多32；
5. 所有候选都满足链首Profile的`required_capabilities`。

```mermaid
flowchart LR
    P["primary\nmax_attempts=2"] --> B["backup\nmax_attempts=2"]
    B --> C["cold\nmax_attempts=1"]
    P -. "展开顺序" .-> Order["primary, backup, cold\n总尝试=5"]
```

当前语义是深度优先前序展开，而不是按层广度优先。一个Profile可以列出多个Fallback，但所有分支展开后不得
重复节点。运行时按扁平Selection的相邻候选依次切换。

## 11. v1兼容合同

[`ProductConfigV1`](../../src/harnessix/product_config/contracts.py)只为迁移保留。它与v2的主要差异是
`LegacyProviderDefinition.api_key_env`直接位于Provider定义中，没有独立Secret引用。

v1仍验证Provider/Profile排序、唯一、活动Profile、Provider引用、Fallback引用、环、重复、六候选和32次
尝试上限。普通`decode_product_config_bytes`和`agent-server`不接受v1；只有显式传入`allow_legacy=True`
的迁移路径允许解码。

## 12. 派生合同与身份绑定

### 12.1 `ProductConfigSnapshot`

| 字段 | 语义 |
|---|---|
| `spec_version` | 固定`harnessix.product-config-snapshot/v1` |
| `source_sha256` | 实际读取原始字节的SHA256 |
| `config_sha256` | 规范领域配置摘要 |
| `loaded_at` | UTC有时区加载时间 |
| `config` | 已完整验证的v2配置 |

模型校验器会重算Config SHA，但不会重算Source SHA，因为Snapshot对象不保存原始文件字节。

### 12.2 `ProfileSelection`

| 字段 | 语义 |
|---|---|
| `config_sha256` | 所属Snapshot身份 |
| `selected_profile` | 展开链首项 |
| `profile_chain` | 有序Profile ID链，1～6项且唯一 |
| `provider_chain` | 与Profile链等长的Provider ID链 |
| `model_chain` | 与Profile链等长的精确模型链 |
| `selection_sha256` | 排除自身字段后的规范摘要 |

Selection自身只验证基本结构和摘要；[`_verify_selection`](../../src/harnessix/product_config/runtime.py)
还会从Snapshot重新构造期望Selection并逐字段比较，防止合法摘要包裹伪造链。

### 12.3 `ConfigurationDiagnosticReport`

报告绑定Config SHA、Selection SHA、首选Profile、生成时间和Report SHA。每项Check只包含：

- `scope`：`config|profile|provider|secret|dependency`；
- `subject_id`：受限标识；
- `code`：`config_...`稳定码；
- `status`：`passed|failed`。

Checks按`scope + subject_id + code`排序且唯一，`ready`必须等于所有Check均通过。报告不包含端点、环境变量值、
Secret正文、异常正文或SDK诊断字符串。

### 12.4 `ConfigMigrationReceipt`

收据绑定迁移前后版本、源/目标/备份摘要、是否变化、时间和自身摘要。v1迁移必须满足：

- `changed=true`；
- `backup_sha256 == source_sha256`；
- `target_sha256 != source_sha256`。

对已是v2的文件，`changed=false`、无备份摘要且目标摘要等于源摘要。

### 12.5 `ConfigAuditEvent`

事件操作为`loaded|activated|migrated`。`activated`必须携带Profile；`migrated`必须携带迁移收据摘要；
旧活动配置摘要和旧Profile必须同时存在或同时为空。序号1必须没有前驱摘要，之后必须有前驱。

### 12.6 `ProviderFallbackDecision`

事件绑定Config SHA、Thread、Turn、Step、前后Profile/Provider、失败码、时间和链摘要。
`response_exposed`与`tool_call_exposed`在v1合同中固定为`false`，使持久记录本身证明该决策只允许来自零暴露路径。

## 13. 摘要模型与规范化边界

```mermaid
flowchart LR
    Raw["配置原始字节"] --> RawHash["SHA256\nsource_sha256"]
    Raw --> Decode["严格JSON + Pydantic"]
    Decode --> V2["ProductConfigV2"]
    V2 --> Canonical["canonical_digest\nconfig_sha256"]
    RawHash --> Snapshot["ProductConfigSnapshot"]
    Canonical --> Snapshot
    Snapshot --> Select["ProfileSelection"]
    Select --> SelectHash["selection_sha256"]
    Snapshot --> Report["DiagnosticReport"]
    SelectHash --> Report
    Report --> ReportHash["report_sha256"]
```

Source SHA对格式敏感，Config SHA对解析后的领域值敏感。Store以Config SHA为Snapshot主键，因此同一语义配置若仅
改变空白或JSON键顺序，不会新增第二个Snapshot；Store保留第一次写入的Source SHA和`loaded_at`。这意味着Store
不是全部源文件字节版本的历史档案，迁移CAS必须继续使用当前文件重新计算的Source SHA。

## 14. 严格解码与资源上限

[`decode_product_config_bytes`](../../src/harnessix/product_config/codec.py)按以下顺序处理输入：

```mermaid
flowchart TD
    Input["bytes"] --> Size{"长度 <= 256 KiB"}
    Size -- 否 --> SizeErr["product_config_size"]
    Size -- 是 --> UTF8["严格UTF-8解码"]
    UTF8 --> JSON["json.loads"]
    JSON --> Dup["object_pairs_hook拒绝重复键"]
    JSON --> Finite["parse_constant拒绝NaN和Infinity"]
    Dup --> Shape["深度 <= 32\n节点 <= 20,000"]
    Finite --> Shape
    Shape --> Root{"根是object"}
    Root -- 否 --> Invalid["product_config_invalid"]
    Root -- 是 --> Version{"spec_version"}
    Version -- v2 --> Validate2["ProductConfigV2严格校验"]
    Version -- v1且allow_legacy --> Validate1["ProductConfigV1严格校验"]
    Version -- 其他 --> Invalid
```

结构计数同时遍历对象Key和值；过深、过多、非法UTF-8、JSON错误、重复键、Pydantic错误和不支持版本统一映射为
`product_config_invalid`，避免向外泄漏解析器细节。超过字节上限单独返回`product_config_size`。

规范v2输出由[`canonical_product_config_bytes`](../../src/harnessix/product_config/codec.py)生成：
按Key排序、两空格缩进、UTF-8、不转义中文、拒绝NaN并以换行结束。它用于迁移目标，不是加载时强制要求；
输入可以有不同合法空白和对象Key顺序，但数组领域顺序必须规范。

## 15. 配置文件安全读取

```mermaid
sequenceDiagram
    participant C as Codec
    participant FS as Filesystem
    participant R as SecureWorkspaceReader
    C->>FS: absolute(path), resolve parent strict
    C->>FS: POSIX lstat target before
    Note over C,FS: 普通文件、当前UID、nlink=1、无组/其他权限
    C->>R: read_file(target.name, 256 KiB)
    R->>FS: 句柄链/no-follow安全读取
    FS-->>R: bytes
    R-->>C: bounded bytes
    C->>FS: POSIX lstat target after
    C->>C: 比较dev/ino/mode/uid/nlink/size/mtime_ns/ctime_ns
    C-->>C: 不一致则product_config_changed
```

POSIX额外要求目标是当前UID拥有、单硬链接、无组/其他权限的普通文件。前后身份元组不同即拒绝。
非POSIX路径仍由`SecureWorkspaceReader`执行平台安全读取，但`_private_file`返回空观察，不提供与POSIX相同的
所有者、ACL和前后元数据比较保证。

配置文件本身被作为安全Reader的单文件Workspace读取。父目录必须可严格解析；文件不可用、链接、特殊对象或
Reader拒绝映射为稳定配置错误。安全读取的底层跨平台语义见[Workspace模块设计](workspace.md)。

## 16. Profile展开与选择核验

选择流程分两层：

1. [`select_profile`](../../src/harnessix/product_config/runtime.py)从显式`profile_id`或
   `active_profile`生成Selection；未知Profile或无效图映射为`product_profile_not_found`；
2. 诊断和Provider构造调用`_verify_selection`，比较Config SHA后从Snapshot重新展开并要求对象完全相等。

核心伪代码：

```text
function verify_selection(snapshot, supplied):
    if supplied.config_sha256 != snapshot.config_sha256:
        fail product_config_selection_mismatch
    expected = build_profile_selection(
        snapshot.config,
        snapshot.config_sha256,
        supplied.selected_profile,
    )
    if expected != supplied:
        fail product_config_selection_mismatch
```

调用方即使重新计算了一个伪造Selection的合法摘要，也不能截短、插入或重排候选链。

## 17. 离线诊断流程

```mermaid
sequenceDiagram
    participant Caller as CLI/Server
    participant R as Product Runtime
    participant S as SecretProvider
    participant D as Dependency Finder
    Caller->>R: diagnose(snapshot, selection, secrets)
    R->>R: verify_selection
    loop 每个候选Profile
        R->>R: 检查候选满足首选required_capabilities
        R->>D: find_spec(openai 或 anthropic)
        D-->>R: present / missing
        R->>S: resolve(secret name)
        S-->>R: SecretMaterial(name, version, bytearray)
        R->>R: 精确名称/版本 + API Key格式
        R->>R: finally clear bytearray
    end
    R->>R: 排序去重Checks并计算report_sha256
    R-->>Caller: ready + bounded checks
```

### 17.1 当前检查项

| Scope | Code | 条件 |
|---|---|---|
| config | `config_contract_valid` | 已经成功建立合法Snapshot，固定通过 |
| profile | `config_capabilities_satisfied` | 候选能力覆盖首选要求 |
| dependency | `config_dependency_available` | 对应`openai`或`anthropic`模块可发现 |
| secret | `config_secret_version_available` | 名称、声明版本和非空值匹配 |
| provider | `config_provider_auth_usable` | Key为1～8192字节可打印ASCII、无空格控制字符，且无自定义Header环境污染 |

依赖检查只说明Python模块可导入；Secret检查只读取本地Source。诊断不会解析DNS、建立TLS、验证认证、查询模型、
检查配额或验证声明能力。因此`ready=true`表示“可以进入构造阶段”，不表示真实Provider调用必然成功。

### 17.2 诊断失败语义

单个候选的依赖或Secret失败不会抛出底层错误，而是形成`failed` Check。Selection与Snapshot不一致属于调用方
合同破坏，直接抛出稳定Kernel错误。Server要求`ready=true`；CLI仍输出完整有界报告并以退出码2结束。

## 18. Secret生命周期与数据流

```mermaid
flowchart LR
    Ref["SecretReference\nname + version"] --> Source["EnvironmentSecretSource\nenv variable name"]
    Env["os.environ或显式Mapping"] --> Resolve["resolve(name)"]
    Source --> Resolve
    Resolve --> Material["SecretMaterial\nbytearray"]
    Material --> Validate["ASCII / 8 KiB / custom header guard"]
    Validate --> Text["短期str副本"]
    Text --> SDK["Provider SDK Client"]
    Material --> Clear["finally clear bytearray"]
    SDK --> Close["Bundle close释放Client引用"]
```

[`environment_secret_provider`](../../src/harnessix/product_config/runtime.py)只把配置声明的Source转换为
白名单，不枚举环境。当未显式传入Mapping时，Provider保存对实时`os.environ`对象的引用，而不是启动时副本。
诊断和后续构造会分别解析，因此同一环境变量若在两阶段间改变，构造使用后值；声明版本不会自动变化。

`SecretMaterial.value`是可变`bytearray`，诊断与构造均在`finally`清零。API Key通过ASCII解码形成Python
不可变字符串，并由Provider SDK Client持有到关闭；Python运行时无法保证立即清除该字符串内存。测试保证值不进入
Provider Event、诊断、SQLite和CLI错误，不声称完成进程内存取证防护。

`OPENAI_CUSTOM_HEADERS`或`ANTHROPIC_CUSTOM_HEADERS`存在非空值时，Key验证失败，避免环境中的认证Header
被SDK发送到配置指定的另一个端点。

## 19. Provider Factory映射

[`default_provider_factory`](../../src/harnessix/product_config/runtime.py)把产品合同转换为Model合同：

| Product字段 | OpenAI-compatible | Anthropic |
|---|---|---|
| `base_url` | 原样传入 | 原样传入 |
| `model` | 原样传入 | 原样传入 |
| `capabilities` | 转换为`ChatCapabilities` | 转换为`ChatCapabilities` |
| `max_output_tokens` | 原样传入 | 原样传入 |
| timeout/I/O/attempt/retry | 原样传入 | 原样传入 |
| request/response/frame/chunk上限 | 原样传入 | 原样传入 |
| `output_token_parameter` | 显式值；缺省为`max_completion_tokens` | 不允许配置 |
| `api_key_env` | 固定占位`HARNESSIX_MANAGED_PROVIDER_SECRET` | 同左 |
| `api_key` | 通过构造参数显式注入 | 通过构造参数显式注入 |

占位`api_key_env`仅满足Model Config既有合同；Adapter收到显式`api_key`后不会读取该占位环境变量。
Factory不根据Provider ID推断类型，也不修改Profile模型名。

## 20. Provider Bundle构造事务

```mermaid
sequenceDiagram
    participant B as build_provider_bundle
    participant V as Selection Verifier
    participant S as SecretProvider
    participant F as ProviderFactory
    participant P as Created Providers
    B->>V: verify snapshot and selection
    loop selection.profile_chain
        B->>S: resolve exact credential
        S-->>B: SecretMaterial
        B->>B: verify version and validate key
        B->>F: definition, profile, key
        F-->>B: ModelProvider
        B->>B: clear SecretMaterial
        B->>P: append ProviderCandidate
    end
    alt 任一步失败
        B->>P: reverse aclose every created provider
        Note over B,P: 关闭错误被抑制，保留原始构造错误
    else 全部成功
        B-->>B: SafeFallbackProvider(candidates)
    end
```

构造阶段是内存资源的全有或全无事务。关闭阶段同样逆序尝试所有候选，但与构造回滚不同：Bundle正常
`aclose`会保留并抛出第一个关闭错误，同时继续关闭其他候选。重复关闭幂等；关闭后进入Context返回
`product_provider_closed`，关闭后调用`stream`产生`ResponseFailed(code="invalid_request")`。

## 21. Safe Fallback状态机

```mermaid
stateDiagram-v2
    [*] --> Candidate
    Candidate --> Metadata: Attempt / Usage / AttemptFinished
    Metadata --> Metadata: 更多内部事实
    Candidate --> Exposed: 其他任意Provider Event
    Metadata --> Exposed: 其他任意Provider Event
    Candidate --> Failed: ResponseFailed
    Metadata --> Failed: ResponseFailed
    Exposed --> TerminalFailure: ResponseFailed
    Failed --> TerminalFailure: 不可重试或错误码不允许
    Failed --> TerminalFailure: 无下一候选或无Audit
    Failed --> TerminalFailure: Audit提交失败
    Failed --> Candidate: 零暴露且Audit成功
    Candidate --> Completed: 流结束且未切换
    Exposed --> Completed: 流结束
    TerminalFailure --> [*]
    Completed --> [*]
```

### 21.1 安全元数据白名单

只有以下冻结类型不关闭Fallback窗口：

- `ModelAttemptStarted`；
- `ModelUsageObserved`；
- `ModelAttemptFinished`。

`ResponseStarted`、Text事件、`ToolCallCompleted`、`ResponseCompleted`以及未来新增的任何未知事件都会关闭窗口。
这是默认拒绝策略：新Provider Event不会因未更新Fallback代码而被误判为不可见。

### 21.2 允许切换的失败

必须同时满足：

1. 尚未暴露响应；
2. `ResponseFailed.retryable=true`；
3. Code为`transport|rate_limit|provider_internal`；
4. 当前链中存在下一候选；
5. 注入了Audit Store；
6. Fallback决策成功提交。

审计失败时返回原始`ResponseFailed`，不把审计异常泄漏为模型错误。无Audit的库级Bundle即使有候选链也不会切换。

### 21.3 核心伪代码

```text
global_index = 0
exposed = false
for each candidate in selection order:
    switched = false
    for event in candidate.stream(request, cancel):
        cancellation_checkpoint()
        if event is AttemptStarted:
            global_index += 1
            if global_index > 32:
                emit invalid_request; stop
            emit event with global index and configured provider id
        else if event is ResponseFailed:
            if zero_exposure_retryable_allowed_and_auditable(event):
                persist fallback decision synchronously
                switched = true
                break without emitting intermediate failure
            emit event; stop
        else:
            if event is not frozen internal metadata:
                exposed = true
            emit event
    if not switched:
        stop
```

Fallback是下一Provider的新请求。它不重用旧响应ID、私有签名、流Cursor或半成品Tool Call。

## 22. 尝试序号、用量与取消

各Adapter可以从局部尝试序号1重新开始。Bundle对每个`ModelAttemptStarted`递增步骤内全局序号，并把
`provider`改写为配置中的稳定Provider ID；Attempt ID、模型名、Usage和Finish事实保持不变。

配置加载时已限制候选链`max_attempts`总和不超过32，运行时仍执行第二道`global_index > 32`保护。
若Provider违反自身配置多发Attempt，Bundle返回`invalid_request`并停止。

每个事件消费前调用`cancel.checkpoint()`，取消异常直接向上传播，不参与Fallback。`aclosing`保证退出候选流时调用
异步生成器`aclose`。若Provider生成器直接抛异常而不是发出结构化`ResponseFailed`，当前Bundle不会自动Fallback。

## 23. SQLite持久模型

```mermaid
erDiagram
    PRODUCT_CONFIG_METADATA {
      text key PK
      text value
    }
    PRODUCT_CONFIG_SNAPSHOTS {
      text config_sha256 PK
      text source_sha256
      text payload
    }
    PRODUCT_CONFIG_ACTIVE {
      integer singleton PK
      text config_sha256 FK
      text profile_id
    }
    PRODUCT_CONFIG_EVENTS {
      integer sequence PK
      text digest UK
      text payload
    }
    PRODUCT_CONFIG_EVENT_HEAD {
      integer singleton PK
      integer sequence
      text digest
    }
    PROVIDER_FALLBACK_EVENTS {
      integer sequence PK
      text digest UK
      text payload
    }
    PROVIDER_FALLBACK_HEAD {
      integer singleton PK
      integer sequence
      text digest
    }
    PRODUCT_CONFIG_SNAPSHOTS ||--o| PRODUCT_CONFIG_ACTIVE : selected_by
    PRODUCT_CONFIG_EVENTS ||--o| PRODUCT_CONFIG_EVENT_HEAD : summarized_by
    PROVIDER_FALLBACK_EVENTS ||--o| PROVIDER_FALLBACK_HEAD : summarized_by
```

[`SQLiteProductConfigStore`](../../src/harnessix/product_config/store.py)使用：

- `isolation_level=None`，每个写方法显式`BEGIN IMMEDIATE`；
- `busy_timeout=5000`毫秒；
- `foreign_keys=ON`；
- `journal_mode=WAL`；
- `synchronous=FULL`；
- SQLite STRICT表；
- 元数据`schema_version=1`。

Store是同步对象。所有读取、链校验和写事务都在调用线程执行；默认Server的Fallback流位于asyncio事件循环中，
因此大型数据库或五秒锁等待可能阻塞事件循环。当前没有异步连接、线程卸载或写队列。

## 24. Store路径安全

构造Store前会检查：

1. 最终父目录存在时必须是非链接目录；不存在时以0700递归创建；
2. POSIX最终父目录必须由当前UID拥有且权限精确0700；不会自动收紧已有共享目录；
3. 数据库不存在时用`O_CREAT|O_EXCL`及可用的`O_NOFOLLOW`创建0600文件；
4. 数据库必须是普通文件、单硬链接；POSIX必须当前UID拥有且权限精确0600；
5. SQLite连接成功后再次将主数据库chmod为0600。

直接以包含符号链接祖先、但最终父目录本身不是链接的路径构造Store时，`_prepare_path`不会逐级拒绝祖先链接。
默认产品组合根先把状态根解析为真实路径，因此不经过该别名继续构造数据库；独立库调用仍应传入已规范化受信路径。
WAL/SHM侧文件由SQLite管理，当前实现没有逐次验证其权限、所有者和链接计数。

## 25. Snapshot保存事务

`save_snapshot`先通过JSON round-trip重新验证调用方对象，然后：

```text
BEGIN IMMEDIATE
verify complete config event chain
if config_sha256 exists:
    parse and validate stored snapshot
    require stored config == supplied config
    COMMIT and return stored snapshot
else:
    insert snapshot
    append loaded event and update head
    COMMIT
on any failure:
    ROLLBACK
```

已存在同一Config SHA时不产生新的`loaded`事件。Store比较领域Config，不要求新Snapshot的Source SHA与旧记录相同，
因此会返回首次保存的Snapshot。

## 26. 活动Profile CAS

```mermaid
sequenceDiagram
    participant P as Product Server
    participant S as Config Store
    P->>S: activate(snapshot, profile, expected sha/profile)
    S->>S: validate snapshot and profile chain
    S->>S: BEGIN IMMEDIATE + verify event chain
    S->>S: ensure snapshot exists
    S->>S: read and validate active pointer
    alt 已经是相同config/profile
        S->>S: COMMIT
        S-->>P: None
    else 当前指针等于期望旧指针
        S->>S: upsert active pointer
        S->>S: append activated event with previous pair
        S->>S: COMMIT
        S-->>P: ConfigAuditEvent
    else CAS冲突
        S->>S: ROLLBACK
        S-->>P: product_config_conflict
    end
```

首次激活要求期望摘要和期望Profile都为空。切换同一配置中的Profile也必须同时提交旧摘要和旧Profile。
相同Config/Profile重复激活在检查期望值前直接幂等成功，因此即使调用方传入过时的期望值，也不会为已经成立的目标
制造冲突；它不会新增事件。

激活前若Snapshot不存在，事务会插入Snapshot并追加`loaded`事件。活动索引读取时会重新加载Snapshot并验证Profile
仍属于配置；损坏时失败关闭。

## 27. 配置与Fallback Hash链

每条链都使用全局连续序号、前驱摘要和单行Head：

```text
event[1].previous_digest = null
event[n].previous_digest = event[n-1].digest
head.sequence = count(events)
head.digest = event[last].digest
```

每次配置写入先读取并验证完整配置链；Fallback写入同时先验证完整配置链和完整Fallback链。验证内容包括：

- JSON正文能严格反序列化且对象自身摘要正确；
- 数据库行序号从1连续；
- 行摘要等于正文摘要；
- 正文序号等于行序号；
- 前驱摘要连续；
- 空链与空Head一致；
- 非空Head与最后序号/摘要一致。

Fallback写入还加载目标Config Snapshot，验证前后Profile/Provider与该配置图的某条展开链相邻关系一致。
记录不要求该Config当前处于active状态，因为历史Bundle仍可能持有旧Snapshot；默认产品不热切换Bundle。

Hash链可检测非协调修改和意外损坏，但数据库写权限相同的恶意进程可以重算全部摘要和Head。当前没有HMAC、签名、
远端WORM日志或独立校验锚点。

## 28. v1到v2映射

[`migrate_v1`](../../src/harnessix/product_config/migration.py)按Provider规范顺序处理：

1. 读取`api_key_env`；
2. 若此前未见该环境变量，建立`<provider-id>-api-key`、版本`env-v1`的Secret引用和Source；
3. 若已见，复用首次建立的同一Secret引用；
4. Provider改为引用Secret；
5. Secret Source按名称排序，Provider按ID排序，Profile保持已验证规范顺序；
6. 构造`ProductConfigV2`并执行全部v2不变量。

同一旧环境变量不会在迁移后伪装成多个独立版本身份。生成名称取决于规范Provider列表中首个使用该变量的Provider。

## 29. 文件迁移事务与崩溃恢复

```mermaid
flowchart TD
    Start["校验expected_source_sha256"] --> Parent["严格解析同目录"]
    Parent --> Lock["打开并独占.migration.lock"]
    Lock --> Read["安全读取当前源"]
    Read --> CAS{"源SHA等于期望"}
    CAS -- 否 --> Conflict["product_config_conflict"]
    CAS -- 是 --> Decode["允许v1/v2严格解码"]
    Decode --> IsV2{"已经是v2"}
    IsV2 -- 是 --> Noop["返回changed=false"]
    IsV2 -- 否 --> Convert["内存转换并完整验证v2"]
    Convert --> Temp["同目录随机临时文件0600 + fsync"]
    Temp --> Backup{"绑定源SHA的备份存在"}
    Backup -- 否 --> WriteBackup["写私有备份 + 目录fsync"]
    Backup -- 是 --> VerifyBackup["安全读取并核对源SHA"]
    WriteBackup --> Recheck["锁内重读目标并核对源SHA"]
    VerifyBackup --> Recheck
    Recheck --> Replace["os.replace临时文件到目标"]
    Replace --> DirSync["POSIX目录fsync"]
    DirSync --> Receipt["返回v1迁移收据"]
```

迁移锁名为`.{config-name}.migration.lock`，文件要求普通、单硬链接；POSIX要求当前UID和0600。
底层非阻塞锁原语现由[`domain/file_lock.py`](../../src/harnessix/domain/file_lock.py)唯一实现，
[`harnessix.file_lock`](../../src/harnessix/file_lock.py)保留稳定兼容导入；Product Config的锁文件路径、权限、CAS、
错误码、重试与原子替换语义没有变化。
锁竞争返回`product_config_busy`，锁对象不在成功后删除。临时文件和新备份使用排他创建、0600、文件fsync；
POSIX再同步目录。已存在备份必须通过安全读取且SHA与源一致，否则`product_config_backup_conflict`。

### 29.1 崩溃边界

| 崩溃/失败点 | 文件事实 | 恢复 |
|---|---|---|
| 临时文件fsync前后、替换前 | 原v1仍在；可能已有有效备份 | 以原Source SHA重跑；随机临时文件在正常异常清理，进程硬崩溃可能遗留 |
| 备份完成后、源二次核对失败 | 原源不被覆盖；备份保留 | 核对非协作修改，使用最新SHA重新决策 |
| `os.replace`后、收据返回前 | 目标已经是完整v2 | 计算当前v2 Source SHA重跑，返回`changed=false` |
| 目录fsync失败 | 替换可能已发生，但调用方收到迁移失败 | 检查当前文件版本和SHA，不得继续使用旧期望摘要 |
| 配置文件迁移成功、配置DB审计失败 | 文件已是v2，原v1收据未进入DB | 文件与DB不是跨资源原子事务；需依据备份和外部操作记录人工核对 |

Windows跳过目录fsync；其原子性和持久落盘保证不等价于POSIX目录同步。

## 30. 产品启动事务

```mermaid
sequenceDiagram
    participant CLI as agent-server
    participant C as Config
    participant P as Product Runtime
    participant DB as Config Store
    participant K as Managed Session Key
    participant M as Provider Bundle
    participant S as Session Store
    participant T as Coding Tools
    participant AO as Product Action Owner
    participant A as Agent Runtime
    participant IO as stdio Server
    CLI->>C: 安全加载v2 Snapshot
    CLI->>P: 选择Profile并离线诊断
    CLI->>CLI: 校验Workspace/配置/状态隔离与平台
    CLI->>DB: 打开Store并save_snapshot
    CLI->>K: 冻结Scope并加载原持久Key
    CLI->>S: 强制Binding初始化并验证原库
    CLI->>M: 构造Provider候选
    CLI->>M: 进入Provider托管生命周期
    CLI->>S: 初始化请求账本与Artifact Store
    CLI->>T: 进入固定Workspace工具
    CLI->>AO: 进入恢复与候选目录托管生命周期
    CLI->>A: 取得Runtime Owner并验证恢复事实
    CLI->>DB: 活动指针CAS
    DB-->>CLI: 活动配置已提交
    CLI->>IO: 构造Service并开放stdio
    IO-->>CLI: EOF、关闭或失败
    CLI->>A: 关闭Runtime
    CLI->>AO: 关闭Action Owner
    CLI->>T: 关闭Tools
    CLI->>M: 关闭Provider
    CLI->>K: 清零自有Binding与材料
    CLI->>DB: 关闭Store
```

[`run_product_stdio`](../../src/harnessix/product_config/server.py)的精确顺序为：

1. 执行共享配置、Workspace、平台与依赖预检；
2. 严格重载v2 Product Config，拒绝v1及预检后摘要改变；
3. 选择Profile，严格解析Workspace并拒绝配置/Action文件重叠；
4. 构造Environment Secret Provider、冻结Action快照并校验预检摘要，执行离线诊断；
5. 创建或验证私有状态根，前后拒绝Workspace包含关系，可选解析Git程序；
6. 打开Config Store，保存Product/Action快照，读取上一活动Action配置；
7. 冻结选定Provider材料Scope并加载独立持久Session Key；
8. 以托管Binding初始化并认证Session，未知原历史在Provider工厂之前拒绝；
9. 构造Provider Bundle并进入生命周期，创建Protocol Request和唯一Artifact Store；
10. 进入Coding Tool及默认Product Action Owner，扫描原恢复事实、对账与构造目录；
11. Agent Runtime取得单宿主Owner后，认证Snapshot与恢复事实；
12. 全部组件成功后以调用方期望执行Product/Action双活动指针CAS；
13. 构造固定Workspace Service及Protocol Server，运行stdio；
14. EOF或失败后逆序关闭Runtime、Action、Tools、Bundle、Binding、Scope和Config Store。

Provider构造、Session初始化、Tool/Runtime Owner或CAS任一步失败都不会开放stdio。Snapshot的`loaded`事件可能已
持久化，但active pointer保持不变。

## 31. Workspace、状态与可执行文件隔离

### 31.1 Workspace

Workspace必须已存在且是目录，并解析为真实路径。Application Service被固定到该Root；客户端创建Thread时提交
不同或不存在的Root会返回`workspace_not_configured`，不能用Protocol切换到另一个项目。

### 31.2 配置文件

配置安全读取后，Server再次`resolve(strict=True)`用于重叠判断。该第二次解析只确认路径仍可解析，未重新读取文件、
比较原始字节或核对前次文件身份；即使文件在加载后被替换，当前进程继续使用内存Snapshot。运维展示的路径此时可能
已经指向与运行Snapshot不同的文件内容。

### 31.3 状态目录

创建前后都拒绝：

- State位于Workspace；
- Workspace位于State。

已有State必须是非链接目录；POSIX要求当前UID且无组/其他权限。创建路径使用0700并在最终Root检查。配置文件可以位于
State目录内，当前代码只禁止其位于Workspace。

### 31.4 Git可执行文件

可选路径必须可严格解析且`is_file()`。当前未验证POSIX执行位、所有者、内容摘要、签名或是否通过符号链接解析到目标，
也未把Git身份写入Product Config Snapshot。真正执行时的Process层仍可能失败。

## 32. CLI接口与进程合同

### 32.1 离线诊断

```bash
uv run harnessix config diagnose \
  --config /absolute/private/product-config.json \
  --profile primary \
  --state-database /absolute/private/config-audit.db
```

- `--profile`省略时使用配置`active_profile`；
- `--state-database`可选，提供时保存Snapshot和`loaded`事件，即使报告`ready=false`；
- stdout输出一行排序JSON报告；
- `ready=true`退出0，`ready=false`退出2；
- 稳定错误写stderr并退出2；
- 配置仍是v1时报`product_config_migration_required`，提示先运行`config migrate`（0.10.0b64起；此前按只认v2的方式读取，
  报笼统的`product_config_invalid`）。stdio Agent Server在预检之后读取配置时同样认出v1。

### 32.2 显式迁移

```bash
uv run harnessix config migrate \
  --config /absolute/private/product-config.json \
  --expected-source-sha256 0123456789abcdef... \
  --state-database /absolute/private/config-audit.db
```

成功stdout输出收据并正常返回。可选Store在文件迁移完成后重新加载v2并记录`migrated`事件；二者不是一个事务。

### 32.3 stdio Agent Server

```bash
uv run harnessix agent-server \
  --config /absolute/private/product-config.json \
  --profile primary \
  --workspace /absolute/project \
  --state-directory /absolute/private/runtime/project-id \
  --expected-active-sha256 0123456789abcdef... \
  --expected-active-profile backup \
  --git-executable /usr/bin/git
```

stdout专用于Agent Protocol JSONL。启动错误写stderr JSON并退出2。首次激活省略两个Expected参数；已有活动指针的切换
必须提交二者。CLI未强制“两者同时出现”，不完整组合会在Store CAS中作为不匹配失败。

### 32.4 错误输出

稳定Kernel错误格式为：

```json
{"code":"product_config_invalid","message":"产品配置无效","retryable":false}
```

未知`Exception`不会输出`repr`或底层消息，而统一为`product_internal_failure`。`SystemExit`、`KeyboardInterrupt`
等`BaseException`不由通用分支吞掉。

### 32.5 TUI产品调用方

[`product_ui/cli.py`](../../src/harnessix/product_ui/cli.py)不复制Product Config加载、诊断或Runtime装配逻辑，而是使用
当前Python解释器启动同一Wheel中的`agent-server`：

```text
python -m harnessix agent-server --config CONFIG --workspace WORKSPACE
    --state-directory CLIENT_STATE_ROOT/runtime [--profile ID] [--git-executable PATH]
```

TUI的客户端状态文件保存在`CLIENT_STATE_ROOT`，本模块的配置审计、Session、Request Ledger和运行时账本保存在其
`runtime/`子目录。Workspace、配置和状态的安全重叠检查仍由本模块执行；TUI仅提前拒绝不存在的Workspace。缺少配置、
Secret、Provider SDK或平台能力时，子进程保持现行失败关闭语义，不由View静默降级。

## 33. 主要失败语义与恢复动作

| 错误码/类别 | 触发点 | 自动重试 | 恢复动作 |
|---|---|---:|---|
| `product_config_size` | 原始文件超过256 KiB | 否 | 缩小配置，重新生成Source SHA |
| `product_config_invalid` | JSON、版本、类型或领域不变量失败 | 否 | 依据Schema修复并重新诊断 |
| `product_config_permissions` | 配置文件身份或权限不安全 | 否 | 恢复私有普通单链接文件 |
| `product_config_changed` | 安全读取观察变化或启动期路径不可解析 | 否 | 停止写入者，重新加载 |
| `product_profile_not_found` | 显式Profile不存在或图无效 | 否 | 使用配置中精确Profile ID |
| `product_config_selection_mismatch` | Selection不属于Snapshot | 否 | 丢弃缓存Selection并从Snapshot重建 |
| `product_config_diagnostic_failed` | Server离线诊断未全部通过 | 否 | 运行`config diagnose`查看Check |
| `secret_unavailable` | Secret缺失、编码或Key格式失败 | 否 | 修复Source和值；不在日志粘贴Secret |
| `secret_version_changed` | 构造期返回版本与引用不同 | 否 | 更新受信Source或显式升级配置版本 |
| `product_provider_unavailable` | 候选为空或构造失败映射 | 否 | 修复依赖、Provider定义或Secret |
| `product_config_conflict` | 文件Source CAS或active CAS不匹配 | 否 | 读取最新文件/active pointer后重新决策 |
| `product_config_busy` | 迁移锁被占用 | 有条件 | 等待当前迁移结束，读取最新SHA后重试 |
| `product_config_backup_conflict` | 同名绑定SHA备份正文不一致 | 否 | 隔离并人工核对备份与源 |
| `product_config_migration_failed` | 文件I/O或替换错误 | 否 | 检查当前文件版本、备份和摘要 |
| `product_config_store_permissions` | DB路径不安全 | 否 | 建立当前用户私有0700目录和0600文件 |
| `product_config_store_version` | Store Schema版本未知 | 否 | 使用支持版本或正式迁移Store |
| `product_config_store_corrupt` | Snapshot、active、事件正文/链/Head损坏 | 否 | 停机，从一致备份恢复并审计 |
| `product_config_fallback_invalid` | 决策不属于配置展开图 | 否 | 修复Bundle/Store绑定，不手工追加 |
| `product_state_overlap` | State与Workspace互相包含 | 否 | 移到Workspace外独立私有目录 |
| `product_tools_platform_unsupported` | 未知平台或原生读取端口不可用 | 否 | 使用已验证的POSIX/Windows宿主并检查系统能力 |
| Provider `ResponseFailed` | 模型流失败 | 条件式 | 仅满足Safe Fallback全部条件时切换 |

部分SQLite `OperationalError`、`DatabaseError`或关闭后`ProgrammingError`没有在Store公共方法统一映射为Kernel错误；
CLI会将其脱敏为内部错误，自定义库调用方可能直接观察SQLite异常类型。

## 34. 并发、幂等与一致性

| 场景 | 当前机制 | 一致性边界 |
|---|---|---|
| 同一配置文件并发迁移 | OS独占文件锁 + Source SHA二次核对 | 协作写入串行；非协作写入由二次摘要检测 |
| Snapshot重复保存 | Config SHA主键 + 领域Config比较 | 语义幂等；不同Source字节不另存 |
| 首次/切换激活 | `BEGIN IMMEDIATE` + 旧摘要/旧Profile CAS | 单SQLite文件内原子 |
| 相同目标重复激活 | 目标相同直接返回None | 幂等，不检查调用方旧期望 |
| 配置事件追加 | 事务内全链验证、追加、更新Head | 单Store串行；每次O(n)验证 |
| Fallback追加 | 事务内验证两条链和Snapshot图 | 切换前持久；同步阻塞调用线程 |
| 文件迁移 + Store审计 | 两个顺序操作 | 非原子；文件成功后DB可失败 |
| 多个Server共享State | Config Store可串行，Agent Runtime Owner另行互斥 | 后启动者可能在Owner冲突前保存`loaded`，不会激活 |
| 环境Secret变化 | 每次`resolve`读取Mapping | 无值快照；声明版本由部署者负责同步 |

Store连接默认SQLite线程约束，未设计为跨线程共享。Product Server在单事件循环线程内使用；自定义宿主必须保证
连接所有权。

## 35. 安全控制矩阵

| 威胁 | 当前控制 | 剩余风险 |
|---|---|---|
| JSON键覆盖/拼写被忽略 | 重复键和未知字段拒绝 | 人工语义配置错误仍可能合法 |
| 资源耗尽 | 字节、深度、节点和数组上限 | 诊断和全链校验仍随合法规模/历史线性增长 |
| 路径链接替换 | Secure Reader、POSIX前后观察、State最终路径校验 | 非POSIX私有ACL证明较弱；Store独立调用不逐祖先校验 |
| 配置被模型修改 | 配置/State与Workspace隔离 | 配置位于其他模型可写目录仍由部署负责 |
| Secret落盘 | 配置只保存引用；DB无值；canary测试 | SDK持有不可变字符串；环境和进程内存仍含值 |
| Secret跨端点污染 | 禁Provider自定义Header环境变量 | base URL由配置决定，无域名Allowlist/私网地址控制 |
| 未审批凭据轮换 | 精确声明版本 | Environment Source不验证真实外部版本，值可同版本变化 |
| Fallback重复输出/副作用 | 零暴露白名单、未知事件失败关闭 | Provider若错误分类或不按合同发事件，无法自动证明 |
| Fallback无审计 | 无Store或写失败即不切换 | DB故障直接降低可用性，这是安全优先取舍 |
| 配置并发覆盖 | 文件Source CAS、active双字段CAS | 文件和DB不构成跨资源事务 |
| 审计篡改 | 全链、正文摘要和Head验证 | 同权限攻击者可重算；无签名/WORM |
| 恶意Git二进制 | 仅要求已存在普通文件 | 未绑定摘要、签名、owner或执行权限 |
| 错误泄密 | 稳定消息、未知异常统一脱敏 | 外部Provider/Store自定义调用方可能自行记录异常 |

## 36. 可观测性与审计

### 36.1 已有事实

- Diagnostic Report：启动前一次性健康证据；
- Config Snapshot：运行配置语义与首次源字节身份；
- Config Audit Event：加载、迁移、激活顺序；
- Active Pointer：当前选择；
- Provider Fallback Decision：Thread/Turn/Step级零暴露切换事实；
- 稳定Kernel错误码：CLI和启动失败分类；
- Model Attempt/Usage事件：由Model/Session模块保存实际尝试与用量。

### 36.2 当前缺失

- 没有注入统一`Observer`或Trace Span；
- 没有配置加载、诊断、CAS、迁移、Fallback耗时指标；
- 没有Store锁等待、数据库大小、链长度、Fallback率或失败率指标；
- 没有活动配置查询API或受控审计导出接口；
- 没有链校验定时巡检和外部Head锚定；
- 没有SLO、告警阈值和诊断报告保留策略；
- 默认Product Server未把Product Config字段写入通用Runtime遥测。

运维工具不应直接导出SQLite `payload`作为日志。即使当前合同不含Secret，Provider ID、模型、端点引用、Thread ID和
时间仍是敏感运行元数据，应经过明确访问控制与最小化投影。

## 37. 性能与容量边界

| 资源 | 已有上限 | 当前复杂度/风险 |
|---|---:|---|
| 配置文件 | 256 KiB | 读取和JSON解码有界 |
| JSON深度 | 32 | 递归检查有界 |
| JSON节点 | 20,000 | Key和值都计数 |
| Secret Sources | 32 | 每次诊断按候选而不是Source去重解析 |
| Providers | 16 | Config全量验证线性加图展开 |
| Profiles | 32 | 每个Profile独立DFS，合法上界可接受 |
| 单Selection候选 | 6 | Provider Client数量有界 |
| 单候选内部尝试 | 5 | Adapter控制 |
| 单链总尝试 | 32 | 配置和运行双重保护 |
| Diagnostic Checks | 合同最多256 | 当前每候选4项外加config项 |
| Config/Fallback事件 | 无上限 | 每次写入全表读取并验证，长期为O(n)且同步阻塞 |
| Snapshot数量 | 无上限 | 无保留、压缩或清理策略 |
| SQLite busy wait | 5秒 | async模型流中同步调用可阻塞事件循环 |
| Provider关闭 | 无Product层超时 | SDK关闭卡住会延长退出 |

当前Store适合单用户本地实例和有限配置变化，不构成大量C端实例集中共享数据库的控制面。每个本地实例相互独立；
1.0容量门禁需要用Soak数据确定链长、DB大小、锁等待和关闭时延阈值。

## 38. 平台行为矩阵

| 能力 | macOS/Linux POSIX | Windows | 当前证据 |
|---|---|---|---|
| 严格JSON/合同/Schema | 支持 | 支持 | 平台CI与单元测试 |
| 配置安全读取 | 目录FD/no-follow + 私有UID/mode检查 | Windows安全Reader；无POSIXUID/mode观察 | Codec测试 |
| v1迁移 | 文件/目录fsync、锁、原子替换 | 文件锁和替换；跳过目录fsync | 迁移测试与CI |
| Config Store | 0700/0600/owner/nlink检查 | 普通文件/目录与链接检查，无ACL等价证明 | Store测试 |
| 离线诊断 | 支持 | 支持 | CLI测试 |
| Provider Factory/Fallback | 平台中立Python | 平台中立Python | Runtime测试 |
| 内置`agent-server` | 支持具有`O_NOFOLLOW`的POSIX | 启动前稳定拒绝 | Server测试 |
| 固定Workspace Service | 支持 | 进程内Service合同支持路径大小写等价 | App Server测试 |
| `harnessix code`调用 | 当前Python子进程组合根已实现；Product配置语义不复制到View | View可运行，但Windows上的`agent-server`仍在工具平台门失败关闭 | Product UI CLI与stdio测试；[CI 34721082419](https://github.com/carrie1988/Harnessix/actions/runs/34721082419) |

“配置诊断/迁移支持Windows”不能推导为“默认Coding Agent产品支持Windows”。完整Windows产品Tool Runtime、安装器、
升级和Dogfooding属于后续路线图门禁。

## 39. 测试策略与证据映射

### 39.1 合同与Codec

| 测试 | 覆盖事实 |
|---|---|
| [`test_loads_strict_private_snapshot`](../../tests/product_config/test_contracts_and_codec.py) | 私有文件加载、双摘要、默认链 |
| [`test_rejects_malformed_or_ambiguous_json`](../../tests/product_config/test_contracts_and_codec.py) | 重复键、未知字段、NaN、非object、非法UTF-8和空输入 |
| [`test_rejects_unknown_profile_cycle_and_attempt_overflow`](../../tests/product_config/test_contracts_and_codec.py) | 环、悬空引用和账本上限 |
| [`test_rejects_insecure_file_link_and_hardlink`](../../tests/product_config/test_contracts_and_codec.py) | POSIX权限、硬链接和符号链接 |
| [`test_json_strictness_rejects_scalar_coercion_and_resource_exhaustion`](../../tests/product_config/test_contracts_and_codec.py) | 严格类型、深度、节点和字节上限 |
| [`test_fallback_capability_and_secret_version_mismatch_are_rejected`](../../tests/product_config/test_contracts_and_codec.py) | 能力覆盖与Secret精确版本 |
| [`test_rejects_multiple_secret_references_for_same_environment_variable`](../../tests/product_config/test_contracts_and_codec.py) | 环境变量唯一定位 |

### 39.2 迁移与Store

| 测试 | 覆盖事实 |
|---|---|
| [`test_migrates_with_backup_cas_and_idempotent_reopen`](../../tests/product_config/test_migration_and_store.py) | 备份、摘要、v2目标和幂等重开 |
| [`test_migration_deduplicates_shared_environment_secret`](../../tests/product_config/test_migration_and_store.py) | 共享旧环境变量只生成一个引用 |
| [`test_migration_conflict_and_crash_before_replace_are_recoverable`](../../tests/product_config/test_migration_and_store.py) | Source CAS与替换前崩溃 |
| [`test_crash_after_replace_recovers_as_idempotent_v2`](../../tests/product_config/test_migration_and_store.py) | 替换后未返回收据的恢复 |
| [`test_migration_rejects_linked_or_insecure_lock`](../../tests/product_config/test_migration_and_store.py) | 锁硬链接和权限 |
| [`test_store_activation_cas_hash_chains_and_corruption`](../../tests/product_config/test_migration_and_store.py) | loaded/activated、双字段CAS、链篡改和事务回滚 |
| [`test_active_profile_and_fallback_graph_corruption_fail_closed`](../../tests/product_config/test_migration_and_store.py) | active索引和非法Fallback边失败关闭 |
| [`test_store_rejects_shared_parent_and_linked_database`](../../tests/product_config/test_migration_and_store.py) | 私有父目录和单硬链接DB |
| [`test_fallback_audit_chain_detects_payload_and_head_corruption`](../../tests/product_config/test_migration_and_store.py) | Fallback正文/Head篡改与拒绝后续追加 |

### 39.3 Runtime与凭据

| 测试 | 覆盖事实 |
|---|---|
| [`test_zero_exposure_failure_falls_back_with_global_attempts_and_audit`](../../tests/product_config/test_runtime.py) | 安全切换、全局序号、用量与持久决策 |
| [`test_never_falls_back_after_response_or_tool_exposure`](../../tests/product_config/test_runtime.py) | Response/Text/Tool三类暴露门禁 |
| [`test_non_retryable_or_unaudited_failure_never_falls_back`](../../tests/product_config/test_runtime.py) | 不可重试失败与无Audit降级 |
| [`test_audit_failure_prevents_switch`](../../tests/product_config/test_runtime.py) | Store失败时原失败透传 |
| [`test_selection_snapshot_mismatch_fails_before_secret_resolution`](../../tests/product_config/test_runtime.py) | 伪造Selection在Secret前被拒绝 |
| [`test_provider_construction_failure_closes_every_created_candidate`](../../tests/product_config/test_runtime.py) | 部分构造逆序回收并保留原错误 |
| [`test_bundle_close_attempts_every_provider_even_if_one_close_fails`](../../tests/product_config/test_runtime.py) | 关闭不短路 |
| [`test_diagnostics_are_offline_bounded_and_do_not_expose_secret`](../../tests/product_config/test_runtime.py) | 有界离线报告和canary不泄漏 |
| [`test_openai_adapter_uses_explicit_secret_without_environment_lookup`](../../tests/product_config/test_provider_credentials.py) | OpenAI显式Key和Event脱敏 |
| [`test_anthropic_adapter_uses_explicit_secret_without_environment_lookup`](../../tests/product_config/test_provider_credentials.py) | Anthropic显式Key和Event脱敏 |
| [`test_explicit_secret_validation_is_bounded_and_redacted`](../../tests/product_config/test_provider_credentials.py) | 自定义Header污染和异常脱敏 |

### 39.4 产品组合根与CLI

| 测试 | 覆盖事实 |
|---|---|
| [`test_product_server_starts_and_closes_on_eof_without_model_request`](../../tests/product_config/test_server_and_cli.py) | 启动、EOF关闭、active事实、DB canary和Windows门禁 |
| [`test_provider_construction_failure_does_not_activate_config`](../../tests/product_config/test_server_and_cli.py) | 构造失败仅保存loaded、不激活 |
| [`test_session_initialization_failure_closes_provider_bundle`](../../tests/product_config/test_server_and_cli.py) | 下游初始化失败关闭Bundle |
| [`test_runtime_owner_conflict_does_not_activate_or_open_protocol`](../../tests/product_config/test_server_and_cli.py) | Owner冲突不激活、不输出协议 |
| [`test_product_server_rejects_configuration_inside_workspace`](../../tests/product_config/test_server_and_cli.py) | 配置和State隔离 |
| [`test_fixed_workspace_rejects_other_thread_roots`](../../tests/product_config/test_server_and_cli.py) | Protocol不能切换Workspace |
| [`test_config_diagnose_and_migrate_commands_emit_bounded_json`](../../tests/product_config/test_server_and_cli.py) | CLI成功输出、迁移和canary |
| [`test_config_cli_redacts_unexpected_exception`](../../tests/product_config/test_server_and_cli.py) | 未知异常统一脱敏 |
| [`test_product_command_builds_current_python_stdio_server_argv`](../../tests/product_ui/test_cli.py) | TUI使用当前解释器、固定Workspace和`runtime/`状态子目录调用`agent-server` |

### 39.5 Schema

[`test_committed_product_config_schemas_match_runtime_contracts`](../../tests/product_config/test_schemas.py)
逐项比较8份提交Schema与Pydantic运行时输出；
[`test_committed_v2_example_is_a_valid_strict_product_config`](../../tests/product_config/test_schemas.py)
保证公开示例仍可严格加载并展开预期链。

## 40. Schema、示例与公共面

正式Schema：

- [`product-config-v1.schema.json`](../../spec/product-config-v1.schema.json)；
- [`product-config-v2.schema.json`](../../spec/product-config-v2.schema.json)；
- [`product-config-snapshot-v1.schema.json`](../../spec/product-config-snapshot-v1.schema.json)；
- [`profile-selection-v1.schema.json`](../../spec/profile-selection-v1.schema.json)；
- [`configuration-diagnostic-v1.schema.json`](../../spec/configuration-diagnostic-v1.schema.json)；
- [`config-migration-receipt-v1.schema.json`](../../spec/config-migration-receipt-v1.schema.json)；
- [`config-audit-event-v1.schema.json`](../../spec/config-audit-event-v1.schema.json)；
- [`provider-fallback-decision-v1.schema.json`](../../spec/provider-fallback-decision-v1.schema.json)。

公开示例为[`docs/examples/product-config-v2.json`](../examples/product-config-v2.json)。示例中的端点、模型和环境变量
定位是结构示例，不是可直接投入生产的推荐Provider清单，也不包含Secret值。

[`product_config/__init__.py`](../../src/harnessix/product_config/__init__.py)只导出合同类型；调用方需要从具体模块导入
`load_product_config`、`migrate_product_config_file`、`SQLiteProductConfigStore`、`select_profile`、
`build_provider_bundle`或`run_product_stdio`。当前没有声明稳定的跨语言Product Config管理API。

## 41. 当前已确认的限制与风险

| 优先级 | 限制/风险 | 影响 | 建议归属 |
|---|---|---|---|
| P1 | Environment Source的版本是静态声明，`os.environ`在诊断与构造间可变化 | `ready`证据不绑定最终使用的值，静默同版本轮换不可检测 | Secret产品化切片 |
| P1 | Config Store同步调用位于async Fallback路径，且busy timeout为5秒 | 锁等待或全链扫描可阻塞模型流和取消响应 | 0.9运行时可靠性 |
| P1 | 配置/Fallback事件无限增长，每次写前全链O(n)校验 | 长期Dogfooding后写延迟与内存峰值持续上升 | 0.9容量与运维 |
| P1 | 文件迁移与可选DB迁移审计不是跨资源原子事务 | 文件成功、DB失败时原v1迁移收据可能未持久化 | 配置恢复设计 |
| P1 | 内置Agent Server仍拒绝Windows | 三平台正式产品目标未满足 | 0.9.2/0.9.5 |
| P1 | 无产品级Telemetry、审计查询API和告警 | 无法建立配置/Fallback SLO与规模证据 | 0.9.3 |
| P2 | Server加载后只重新解析配置路径，不复核已加载文件身份/字节 | 路径当前内容可与内存Snapshot不一致，排障容易误判 | 启动一致性切片 |
| P2 | Store独立调用不逐级拒绝符号链接祖先，WAL/SHM未显式复核权限 | 自定义宿主路径安全弱于默认组合根 | Store安全加固 |
| P2 | Git路径仅验证存在普通文件 | 未绑定执行位、owner、摘要和供应链身份 | 0.9.4供应链 |
| P2 | Provider生成器抛异常不会触发Fallback | 非合同化Adapter故障直接中断 | Model端口一致性 |
| P2 | 诊断只做模块发现和Key格式，不验证DNS/TLS/认证/模型/价格 | `ready=true`不能作为真实上线Smoke证据 | 0.9.6 Eval/Smoke |
| P2 | 同Config SHA只保存首个Source SHA | Store不能回答全部字节版本历史 | 配置审计演进 |
| P2 | 无Snapshot/Event保留、备份、导出和恢复工具 | 数据库故障恢复依赖人工操作 | 0.9发布运维 |
| P2 | Store部分SQLite异常未映射稳定Kernel错误 | 库调用方错误合同不完整 | Store API治理 |
| P2 | Provider关闭没有Product层超时 | SDK关闭卡住可拖延进程退出 | 生命周期治理 |
| P3 | `diagnose --state-database`在`ready=false`时仍保存loaded事实 | 使用者可能误把loaded理解为可运行 | 审计语义/文档 |
| P3 | CLI不在参数解析期要求两个Expected Active参数同时出现 | 不完整组合较晚在CAS失败 | CLI体验 |
| P3 | 仅支持两类Provider和Environment Secret Source | 扩展需要改代码和Schema | 后续Provider/Secret插件决策 |

这些条目描述当前实现边界，不等于已承诺的兼容接口。新增修复必须先确定是否改变Schema、错误码、事件序列、
持久化格式或启动副作用，再按重大变更文档工作流实施。

## 42. 部署与操作基线

### 42.1 配置准备

```bash
mkdir -p "$HOME/.harnessix"
chmod 700 "$HOME/.harnessix"
cp docs/examples/product-config-v2.json "$HOME/.harnessix/product-config.json"
chmod 600 "$HOME/.harnessix/product-config.json"
```

修改精确端点、模型、能力和资源上限。环境变量由进程管理器注入；不要把值写入JSON、argv、Workspace、Session、
Shell历史或工单。POSIX下配置和State使用当前用户私有目录。

### 42.2 启动前门禁

1. 安装所选Provider依赖；
2. 注入配置声明的环境变量；
3. 运行`config diagnose`并保存报告摘要；
4. 对v1先计算当前原字节SHA并显式迁移；
5. 为不同Workspace分配不同State目录；
6. 首次激活省略Expected参数，切换时从可信Store读取当前pair；
7. 确认配置/State不在Workspace，且Workspace不在State；
8. 当前只在受支持POSIX宿主启动内置Server；
9. 用受控Provider Smoke另行验证DNS、TLS、认证、模型、工具和计费；
10. 对数据库、备份和失败码建立本地监控，不直接上传原始payload。

### 42.3 恢复原则

- 配置无效或Secret失败：不改active pointer，修复后重启；
- CAS冲突：读取最新事实重新决策，不覆盖；
- 迁移失败：先判断当前文件是v1还是v2，再选择旧SHA或新SHA重跑；
- 链损坏：停止写入，从一致备份恢复，保留损坏副本用于审计；
- Fallback审计失败：保留原Provider失败，不手工伪造切换事件；
- 已暴露响应失败：由用户或Agent上层发起新Turn/正式Retry，不透明续流；
- Provider Bundle部分构造失败：依赖自动关闭已创建Client，不复用半成品Bundle。

## 43. 调试阅读路径

### 43.1 配置无法加载

1. 从[`load_product_config`](../../src/harnessix/product_config/codec.py)确认是读取还是解码阶段；
2. 对照[`ProductConfigV2`](../../src/harnessix/product_config/contracts.py)检查严格类型和排序；
3. 使用提交Schema验证，不跳过重复Key和资源上限；
4. POSIX检查文件owner、0600、普通文件和单硬链接；
5. 不用通用JSON重写器覆盖源后继续沿用旧Source SHA。

### 43.2 诊断未就绪

1. 读取Check的Scope、Subject和Code；
2. `dependency`失败时检查对应可选包；
3. `secret`失败时检查名称、声明版本和Source定位；
4. `provider`失败时检查ASCII格式和自定义Header环境污染；
5. 不从报告寻找底层异常或Secret，报告有意不保存这些信息；
6. `ready=true`后仍需真实受控Smoke验证远端行为。

### 43.3 Fallback没有发生

1. 确认失败最终形成结构化`ResponseFailed`而不是抛异常；
2. 确认`retryable=true`且错误码属于三项白名单；
3. 检查此前是否出现Response、Text、Tool或未知事件；
4. 确认Selection还有下一候选；
5. 确认Bundle注入有效Config Store；
6. 校验配置链和Fallback链未损坏；
7. 检查DB锁等待、空间和写权限；
8. 不在上层绕过Audit强行切换。

### 43.4 Server未开放stdio

按[`run_product_stdio`](../../src/harnessix/product_config/server.py)顺序定位：配置→选择→路径→诊断→平台→State→
Store→Provider→Session→Tool→Runtime Owner→CAS。stdout为空通常表示失败发生在协议开放之前，是预期失败关闭行为。

## 43.5 0.9.1d配置就绪与启动门禁

### 43.5.1 增量架构

```mermaid
flowchart LR
    Draft[ConfigurationDraft] --> Builder[build_product_config]
    Builder --> Writer[write_product_config]
    Writer --> File[(config.json)]
    File --> ConfigChecks[preflight_configuration]
    ConfigChecks --> EnvChecks[preflight_environment]
    EnvChecks --> Report[ProductPreflightReport]
    Report -->|ready| Server[run_product_stdio]
    Server --> Revalidate[重新加载/诊断/路径隔离]
    Revalidate --> Runtime[Provider + Session + Tool + stdio]
    Report -->|not ready| Stop[状态与Transport创建前失败]
```

`ProductPreflightReport`是诊断事实而不是授权票据。产品入口根据报告提前阻断，`run_product_stdio`随后仍重新读取配置、
解析Workspace和State并构造运行组件，以消除把瞬时报告当成可复用授权的TOCTOU旁路。

### 43.5.2 合同与文件边界

| 文件 | 关键符号 | 职责 |
|---|---|---|
| [`product_contracts.py`](../../src/harnessix/product_config/product_contracts.py) | `ConfigurationDraft`、`ConfigurationWriteReceipt`、`ProductPreflightCheck/Report` | 把产品就绪合同从基础配置图拆出，保持每个合同严格、冻结、摘要自校验 |
| [`wizard.py`](../../src/harnessix/product_config/wizard.py) | `ConfigurationWriteRequest`、`build_product_config`、`write_product_config` | 只接收Secret引用；新建或显式`replace + expected_source_sha256`事务 |
| [`preflight.py`](../../src/harnessix/product_config/preflight.py) | `ProductPreflightRequest`、`run_product_preflight` | 编排配置与环境检查并生成有序报告 |
| [`preflight_configuration.py`](../../src/harnessix/product_config/preflight_configuration.py) | `inspect_configuration` | 文件、v2合同、Profile、Provider依赖和Secret引用检查 |
| [`preflight_environment.py`](../../src/harnessix/product_config/preflight_environment.py) | `inspect_environment` | 平台、Workspace、State、TUI和Git检查 |
| [`preflight_support.py`](../../src/harnessix/product_config/preflight_support.py) | `PreflightRecorder` | 稳定耗时、排序和路径脱敏指纹 |
| [`errors.py`](../../src/harnessix/product_config/errors.py) | `ProductConfigError` | 为产品调用方提供稳定错误边界，避免其直接依赖Agent内部包 |

### 43.5.3 Writer事务与失败语义

Writer先严格验证操作组合并生成Canonical v2字节，再校验0700父目录、取得0600单字节非阻塞锁、创建同目录临时文件并
`fsync`。新建通过硬链接发布后删除临时名，替换在锁内前后两次核对源字节摘要后调用`os.replace`；提交后同步目录并
重开执行严格解码、Source SHA、Config SHA和领域值核对。提交前失败返回`product_config_write_failed`并保留旧字节；原子
发布后的任意不确定性返回`product_config_commit_unknown`，禁止自动重试。并发测试在第一个Writer持锁且临时文件已同步时启动
第二个Writer，证明只有一个提交，另一个得到可重试`product_config_lock_timeout`。

### 43.5.4 Preflight检查图和数据约束

Required检查包括配置文件、v2合同、Profile、Provider依赖、Secret引用、平台读取端口、Workspace、State及按入口决定的
TUI/Git。前置失败只跳过依赖项，Workspace、TUI和Git等独立检查继续运行。报告仅包含稳定代码、修复动作ID、毫秒耗时、
Config摘要、Profile ID和不可逆Workspace指纹；不包含绝对路径、环境值、API Key、原始异常或Provider响应。Doctor全程只读，
不创建State、Session、Thread或网络请求。

### 43.5.5 实现与验证证据

- [`test_product_contracts.py`](../../tests/product_config/test_product_contracts.py)：Draft/Receipt/Report不变量和摘要防篡改；
- [`test_wizard.py`](../../tests/product_config/test_wizard.py)：新建、显式替换、CAS冲突、锁竞争、双Writer、fsync/replace/重开故障与Canary脱敏；
- [`test_preflight.py`](../../tests/product_config/test_preflight.py)：缺失/损坏/v1、Profile/依赖/Secret、Workspace/State、TUI/Git、异常隔离和报告round-trip；
- [`test_server_and_cli.py`](../../tests/product_config/test_server_and_cli.py)：Server在创建持久状态前预检，进入组件生命周期后再次校验；
- [`tests/product_ui/test_cli.py`](../../tests/product_ui/test_cli.py)：Configure不读取Secret值、Doctor只读、显式替换及Start在TUI加载前失败。

主体实现绑定提交`532e59b346f50657518d11225102bc6999c301e6`，最终验证Revision为
`93723773676349fbfbe0ef42c26d9000cce379c8`。Windows真实Handle、Server/SDK及全矩阵
[CI 34735529084](https://github.com/carrie1988/Harnessix/actions/runs/34735529084)已通过，0.9.1d正式关闭。

## 44. 设计取舍

### 44.1 严格JSON而非灵活配置合并

选择严格JSON可以复用公共Schema、规范摘要和安全解码，减少来源追踪、注释保留、动态表达式和合并优先级攻击面。
代价是手写体验较弱，后续应由受控向导生成配置，而不是削弱运行时合同。

### 44.2 Secret引用而非0600明文文件

文件权限不能阻止Secret进入备份、同步和误提交。配置仅保存引用能缩小静态泄漏面，但Environment Source仍不是强Secret
服务；更高保证需要独立Keychain/KMS Adapter和真实版本证明。

### 44.3 保守Fallback而非最大可用性

从`ResponseStarted`或任意未知事件开始禁止切换，牺牲部分自动恢复率，换取不重复输出、Tool Call和副作用的可证明
边界。Audit失败同样不切换，明确选择安全和可追溯性高于瞬时可用性。

### 44.4 启动末端激活而非加载即激活

活动指针表示“完整组件已经可服务”，而不是“文件已成功解析”。因此Provider、Session、Tool和Agent Runtime均就绪后
才激活。失败前仍可能留下`loaded`事实，用于审计观察而不伪造可运行状态。

### 44.5 同步SQLite而非独立控制面服务

本地优先单实例阶段使用SQLite减少部署依赖，便于事务与恢复测试。代价是事件循环阻塞、容量和共享能力有限；它不应被
直接扩展为大量用户共享的中心数据库。

## 45. 后续演进约束

### 45.1 新Provider Kind

必须同时更新：

1. `ProviderKind`和Provider专属选项不变量；
2. v1/v2兼容和迁移策略；
3. Dependency Finder映射；
4. API Key或新认证类型的Secret生命周期；
5. Factory字段映射；
6. 暴露事件和Fallback错误码合同；
7. Schema、示例、Mock Wire与真实受控Smoke；
8. License、网络、安全和价格证据。

不能只在Factory增加一个`if`分支。

### 45.2 新Secret Source

必须证明：稳定版本身份、值上限、可变副本清理、取消/超时、缓存与轮换、错误脱敏、离线诊断、平台权限、审计最小化和
Provider构造前再次核验。Source配置不得嵌入可执行代码或任意Header。

### 45.3 配置热加载

热加载会改变当前“新进程绑定一个不可变Bundle”的核心假设。正式设计至少需要：Generation、旧Bundle Drain、进行中
Turn绑定、CAS、失败回滚、Secret轮换、审计顺序、双版本资源关闭和跨平台Soak，不得以文件Watch直接替换对象。

### 45.4 Store演进

Schema版本升级必须有显式迁移、备份、失败恢复和旧版本拒绝语义。事件裁剪需要外部锚点或Checkpoint合同，不能删除链首
后继续把剩余数据声明为完整Hash链。

## 46. 文档完成与验收条件

Product Config模块现行设计满足以下条件时可判定DOC-1.4中的本模块文档完成：

- [x] 七个源码文件和六组测试文件均纳入责任与阅读地图；
- [x] v1/v2、Snapshot、Selection、Diagnostic、Receipt和两类Audit字段已解释；
- [x] 配置图、解码、安全读取、诊断、Secret、Factory、Fallback、Store、迁移和启动主链均有图示及文字；
- [x] 失败、取消、超时、并发、幂等、恢复、安全、平台、容量和可观测性边界已说明；
- [x] 源码符号、测试用例、Schema、示例、ADR和研究资料建立链接；
- [x] 当前能力与规划能力严格分离；
- [x] 已确认限制进入优先级表，不把0.8.6纵向切片误称为1.0生产完成；
- [x] 文档相对链接、源码符号、Mermaid、专项测试、Schema和全量`make check`完成本次提交验证；
- [x] 文档中心、总体架构、追踪矩阵、治理状态和路线图同步到DOC-1.4 4/10。

### 46.1 本次验证记录

| 验证项 | 结果 |
|---|---|
| 文档相对链接 | 全仓3,353项，缺失0项 |
| Product Config测试符号 | 37项反向定位，缺失0项 |
| Product Config关键源码符号 | 31项反向定位，缺失0项 |
| Mermaid | 15/15使用本机Mermaid CLI完整渲染 |
| 专项回归 | `tests/product_config`与`tests/app_server/test_server_sdk.py`共72项通过 |
| Schema | `make spec`成功，提交产物无漂移 |
| 全量门禁 | Ruff Format、Ruff、可读性门禁、Mypy通过；Pytest 3,326 passed、13 skipped |

## 47. 变更触发清单

以下变化必须同步更新本文：

1. Product Config版本、字段、限制、排序或摘要算法变化；
2. Profile图展开、能力要求、尝试预算或Fallback错误码变化；
3. 新Provider、Secret Source、认证形式或Header行为；
4. 配置读取、权限、TOCTOU或跨平台路径语义变化；
5. Migration锁、备份、fsync、replace、收据或恢复语义变化；
6. SQLite表、Schema版本、事务、CAS、Hash链或保留策略变化；
7. SafeFallback暴露事件、审计时机、取消或异常处理变化；
8. Provider构造映射、关闭顺序或超时变化；
9. Server启动顺序、Workspace/State隔离、Runtime Owner或stdio开放边界变化；
10. CLI参数、stdout/stderr、退出码和稳定错误码变化；
11. Windows产品支持、安装器、升级或Dogfooding结论变化；
12. Telemetry、审计导出、Smoke或SLO进入默认产品；
13. 相关Schema、示例、ADR、威胁模型或部署手册变化。

## 48. 0.9.1e1 Action合同、能力目录与默认Artifact组合

### 48.1 需求与边界

0.9.1e1解决的是“产品广告什么，Router就必须能以同一绑定执行什么”以及“大结果如何在默认产品中安全分页”两个前置问题。
本切片不读取Action配置文件、不注册Patch/Process，也不改变Product Config v2；新增合同是独立版本面，避免为尚未稳定的高风险
执行配置触发既有模型配置迁移。

### 48.2 组件与字段

| 源码/类型 | 重点字段 | 约束与用途 |
|---|---|---|
| [`action_contracts.py`](../../src/harnessix/product_config/action_contracts.py) `ProductProcessProfile` | `container_engine`、`image`、`program`、`arguments`、`network_mode`、资源上限、`secret_refs` | Engine必须为绝对路径，镜像必须绑定SHA-256，v1网络固定`none`，参数和Secret引用有界、排序、唯一且不含Secret值 |
| 同上 `ProductActionConfigV1` | `workspace_patch_enabled`、`process_profiles`、`config_sha256` | Patch功能门和固定Profile形成独立规范摘要；Profile按ID排序且唯一 |
| 同上 `ProductActionCapabilityEvidence` | `status`、`reason_code`、`binding_digest`、`executor_evidence_digest`、`expires_at` | `verified`必须同时持有两个摘要，`omitted`不得持有；有效期最多600秒 |
| 同上 `ProductActionCapabilityReport` | `config_sha256`、`capabilities`、`created_at`、`report_sha256` | 报告绑定精确Action配置并按能力ID排序唯一；创建时间必须落在每项证据有效区间内 |
| [`action_catalog.py`](../../src/harnessix/product_config/action_catalog.py) `ProductActionCatalog` | `report`、`entries`、派生Descriptors | Verified集合必须与Entry集合精确相等；Schema、Tool Fingerprint、Binding和Evidence逐项闭合 |

四份合同由[`generate_specs.py`](../../scripts/generate_specs.py)生成并提交到[`spec`](../../spec/)；严格往返、摘要防篡改、
非法Profile、诚实省略和目录漂移分别由[`test_action_contracts.py`](../../tests/product_config/test_action_contracts.py)与
[`test_action_catalog.py`](../../tests/product_config/test_action_catalog.py)覆盖。

### 48.3 目录构造与安装时序

```mermaid
sequenceDiagram
    participant B as Product Builder
    participant C as ProductActionCatalog
    participant R as Capability Report
    participant T as TrustedActionRouter
    B->>C: report + ordered entries
    C->>R: strict round-trip and verified set
    C->>C: verify binding/schema/fingerprint/evidence
    B->>C: install(router)
    C->>C: reject expired evidence
    C->>T: assert harnessix.product namespace empty
    C->>T: register_many(all definitions)
    T->>T: validate all, publish registry once
    C->>T: read exact installed bindings
    C->>C: observed == expected
```

`ProductActionCatalog`属于产品组合层，因此放在`product_config`并单向依赖通用Router；若下沉到`trusted_actions`，会让领域路由
反向依赖产品配置并制造依赖环。`definitions()`返回深复制的模型描述，调用者不能通过修改返回值改变目录内部事实。

### 48.4 默认Artifact所有权

[`run_product_stdio`](../../src/harnessix/product_config/server.py)在Session初始化后创建唯一`SQLiteArtifactStore`，并把同一实例注入
`CodingToolRuntime`、`AgentRuntime`和`ScopedProtocolArtifactReader`。产品只有在这三个消费者均构造成功后才激活配置并开放stdio。
初始化能力因此真实包含`artifact/read`与`artifactPages=true`，正文读取仍需重新验证Thread、Workspace Scope、Artifact摘要及Session
反向引用，客户端不能提交Scope。

```mermaid
flowchart LR
    Session[(sessions.db)] --> Artifact[SQLiteArtifactStore]
    Artifact --> Tools[CodingToolRuntime]
    Artifact --> Agent[AgentRuntime]
    Artifact --> Reader[ScopedProtocolArtifactReader]
    Reader --> Protocol[artifact/read]
```

### 48.5 失败、恢复与兼容

- 目录任一Entry无效、重复，任一Verified/Omitted证据过期、报告来自未来，或命名空间被占用时，在公开部分注册前失败关闭；
- `register_many`先验证全集，再一次替换内存注册表，避免半安装；
- Artifact Reader构造失败时stdio不开放，已持久Session/Artifact事实不删除；
- Product Config v2、既有迁移、Provider Fallback和三平台只读合同不变；
- Windows只获得与平台中立的Artifact分页，不获得Patch、Process、Delivery或Git写能力；
- e1完整实施流程、规划崩溃窗口和后续e2～e5边界见[0.9.1e详细设计](../changes/m09-1e-default-trusted-action-composition.md)。

## 49. 默认统一Action产品组合（0.9.1e3～e4）

[`build_product_action_composition`](../../src/harnessix/product_config/action_composition.py)是当前唯一正式产品组合函数。它把
Workspace Patch能力和每个固定Process Profile的探测结果转换为同一份`ProductActionCapabilityReport`、同一个
`ProductActionCatalog`和同一个`RouterBackedAgentActionGateway`。兼容函数`build_workspace_patch_composition`仅保留给e3专项测试，
不再是默认产品组合根。

Patch在本机安全文件能力成立时生成`apply_patch_batch`及`rollback_workspace_patch`；POSIX需安全文件端口，
Windows需原生本地NTFS准入。不满足本机端口时两者均生成`omitted/platform_not_supported`。Process按Profile逐项探测，任一Engine、镜像、Owner、Sandbox、资源或Secret证据失败只省略
该Profile，不影响已经验证的Patch或其他Profile。Report和Catalog都按Capability ID稳定排序，并在Router批量注册前断言Verified
集合与Entry集合精确相等。

[`open_default_product_action_runtime`](../../src/harnessix/product_config/action_runtime.py)使用一个`AsyncExitStack`拥有Execution Plan
Store、Action Audit Store、Delivery Store、Workspace Lease Store和可选平台Process Supervisor。只有配置包含Profile时才创建
Supervisor并执行阻塞能力探测；Agent Runtime退出后先关闭Gateway，再关闭Supervisor和Store。`run_product_stdio`在全部组件进入
生命周期后才激活Product Config并开放stdio。

```text
state-root/
├── session-auth/
│   └── key.v1                    # 独立原身份与认证Key，不进入诊断包
├── sessions.db
├── execution-plans.db
├── action-audit.db
├── workspace-leases.db
├── workspace-transactions/
│   ├── transactions.db
│   └── blobs/
└── process-owner/                # 仅配置Process Profile时创建
    ├── process-leases.db
    └── runs/<process-id>/
```

Gateway的规划上下文按Tool选择：Patch使用固定Workspace的`host_guarded`能力；Process使用Verified Owner的
`container_strong` Sandbox、Engine Capability、固定环境及Secret版本。Review Provider也按Tool绑定，Patch与回滚生成Diff；Process
使用`presentation=process`且不得携带Diff。这个分派关闭了“多Tool Gateway仍把Process交给Patch Review”的组合错误。

## 50. 固定Container Process默认链（0.9.1e4已验收）

Process公共输入限制为固定`profile`和有界`selectors`。宿主在
[`process_profile.py`](../../src/harnessix/product_config/process_profile.py)中重新证明Container Engine文件身份、平台Owner能力、镜像
Repo Digest、无网络只读Sandbox、资源上限及Secret版本；失败返回稳定省略原因，不降级到Host Shell。

工具名已确定Profile（`run_profile.<id>`、`exec_command.<id>`、`host_command.<id>`），`profile`可省略，
传入时必须等于固定ID（2026-11-10起，`product-process/v2`、`product-command/v2`、`native-command/v2`、
`host-command/v2`；见[R3变更说明第8节](../changes/m09-r3-trusted-input-feedback.md)）。
`selectors`可省略或为空数组；策略`none`广告`maxItems=0`，`bounded_test_selector`保持32。
原严格Decoder、Selector安全验证、镜像与程序绑定不变；省略的`profile`不序列化，显式`null`仍被拒绝。
描述及Schema进入原Fingerprint，旧Binding不得复用新目录或新批准。
无效输入沿Trusted规划前安全反馈持久化；修正调用仍需要精确独立审批。
共同合同、源码链及SDK拒绝/修正/批准/取消/重开验证见
[完整详设](../changes/m09-r3-trusted-input-feedback.md)。这不是实际模型遵循率验收。

[`process_action.py`](../../src/harnessix/product_config/process_action.py)从公共参数确定性派生`ContainerExecutionSpec`，复核Action Route
中的Tool Binding、资源、Workspace、Environment、Sandbox、Capability和Secret Binding，再经`ContainerProcessRuntime`执行。
只有能证明Lease不存在的确定性前置失败才返回`failed/process_preflight_failed`；取消或副作用不可证明先进入`unknown`，恢复只查
Process Ledger并Reconcile，不再次调用`run`。非零退出、超时和输出上限是具有稳定错误码的可证明终态。

```mermaid
flowchart LR
    Config[Action Config Profiles] --> Owner[Action Runtime Owner]
    Owner --> Probe[Engine / Image / Owner / Secret Probe]
    Probe -->|verified| Catalog[统一Catalog]
    Probe -->|omitted| Report[省略事实]
    Catalog --> Gateway[按Tool Context / Review / Output]
    Gateway --> Router[Policy / Approval / Audit]
    Router --> Executor[ProductProcessActionExecutor]
    Executor --> Runtime[ContainerProcessRuntime]
    Runtime --> Ledger[(Process Lease与输出摘要)]
    Ledger --> Artifact[action_output JSONL]
    Artifact --> Result[Session Tool Result引用]
```

终态正文由Owner按Lease中的stdout/stderr摘要重建，再由
[`action_output_store.py`](../../src/harnessix/artifacts/action_output_store.py)查询优先发布。Router Audit只保存公开摘要Hash和Artifact
SHA-256，Session只保存公共摘要及Artifact引用。Artifact发布再次校验Thread、Turn、Call、Workspace Scope、批准的Process ID和
正文摘要；提交确认丢失时返回原收据，不重复插入或刷新TTL。

`run_product_stdio(action_config=...)`已经持有Profile探测、Definition安装和Supervisor生命周期；缺省配置仍不包含Profile，因此
现有CLI不会在e5安全加载外部Action Config前隐式扩大权限。专项测试覆盖危险Selector、能力证明与省略、前置失败、非零退出、
超时、输出上限、取消后Reconcile不重放、Agent审批、Artifact提交确认丢失及Server目录接线。Linux Container CI还执行
[`test_product_process_profile.py`](../../tests/integration/test_product_process_profile.py)，使用固定Digest镜像验证批准后真实运行、只读
Workspace和输出分页。[CI 35434198163](https://github.com/carrie1988/Harnessix/actions/runs/35434198163)已完成Linux
Python 3.12/3.13、macOS、Windows、PostgreSQL、固定镜像Container和Documentation七任务验收，本切片据此关闭。

## 51. Action配置、Doctor与启动恢复Owner（0.9.1e5）

### 51.1 安全加载与无状态诊断

[`action_codec.py`](../../src/harnessix/product_config/action_codec.py)复用`codec.py`的`decode_bounded_config_json`和
`read_product_config_bytes`，因此Product与Action两个JSON合同具有相同字节、深度、节点、重复键、UTF-8和POSIX私有文件边界。
省略路径时构造版本化内建配置；显式路径失败不会降级内建配置。`ProductActionConfigSnapshot`同时保存原始来源摘要和规范配置摘要，
不保存Secret值。

[`preflight_actions.py`](../../src/harnessix/product_config/preflight_actions.py)先加载配置，再调用
[`diagnose_product_actions`](../../src/harnessix/product_config/action_diagnostics.py)。Patch诊断复用正式`workspace_patch_binding`；
Process诊断通过`AttestedProductProcessProfile`验证Owner能力、Engine、固定镜像、Sandbox、资源和Secret版本，但不构造
`ContainerProcessRuntime`、不创建Lease Store、不执行Profile命令。文件/目录错误属于Required；单项能力`omitted`属于Advisory，
允许产品保持只读启动。

### 51.2 SQLite数据模型与原子CAS

```mermaid
erDiagram
    PRODUCT_CONFIG_SNAPSHOTS ||--o| PRODUCT_CONFIG_ACTIVE : points_to
    PRODUCT_ACTION_CONFIG_SNAPSHOTS ||--o| PRODUCT_ACTION_CONFIG_ACTIVE : points_to
    PRODUCT_CONFIG_EVENTS ||--o| PRODUCT_CONFIG_EVENT_HEAD : chains_to
    PRODUCT_ACTION_CONFIG_EVENTS ||--o| PRODUCT_ACTION_CONFIG_EVENT_HEAD : chains_to
    PRODUCT_ACTION_CONFIG_SNAPSHOTS ||--o{ PRODUCT_ACTION_RECOVERY_REPORTS : identifies
    PRODUCT_ACTION_CONFIG_SNAPSHOTS ||--o{ PRODUCT_ACTION_RECOVERY_SCANS : observes
```

[`SQLiteProductRuntimeConfigStore`](../../src/harnessix/product_config/action_store.py)是现有`SQLiteProductConfigStore`的产品运行时扩展，
不改变后者的公共导出。`activate_runtime`在一个`BEGIN IMMEDIATE`事务内验证两条事件链、确保两个快照、读取两个活动指针并校验
所有发生变化的CAS前提；任一冲突回滚Product和Action两侧。重复启动相同组合不产生第二个激活事件。

### 51.3 Owner与恢复顺序

`run_product_stdio`通过私有`_ProductRuntimeStartup`把验证完成的配置、Profile、Action快照、根目录、Git路径和Secret Provider传给
`_serve_product_stdio`。后者先读取上一活动Action快照，再打开[`ProductActionRuntimeOwner`](../../src/harnessix/product_config/action_runtime.py)：

1. 上一配置构造恢复Router和完整Binding；
2. 所有产品来源`running/reconciling` Route持久转为`unknown`；
3. 每个`unknown`只Reconcile一次；任何仍未知结果阻止启动；
4. 上一配置与候选不同才构造第二个候选Router；
5. 候选必须精确承接仍在`pending_approval/ready`的Binding；
6. 保存摘要绑定恢复报告，构造Agent Runtime，最后原子激活双配置并开放stdio。

外部Action文件在Preflight后被重新安全读取，并与报告摘要核对；文件替换为另一个合法配置同样失败。上一配置的Process Profile需要
当前宿主继续提供原Engine、镜像、Owner、Sandbox和Secret版本证明，直至旧Route结算完成。该保守条件避免为了恢复而创建弱化
Executor或向新Binding迁移旧批准。

### 51.4 测试定位

| 关注点 | 测试 |
|---|---|
| 安全读取、双CAS、Hash链 | [`test_action_config_runtime.py`](../../tests/product_config/test_action_config_runtime.py) |
| 冷启动恢复且不执行 | [`test_action_runtime.py`](../../tests/product_config/test_action_runtime.py) |
| Doctor只读、能力省略、目录隔离 | [`test_preflight.py`](../../tests/product_config/test_preflight.py) |
| 真实Server顺序、Action切换、预检漂移 | [`test_server_and_cli.py`](../../tests/product_config/test_server_and_cli.py) |
| CLI与环境变量透传 | [`tests/product_ui/test_cli.py`](../../tests/product_ui/test_cli.py) |
| JSON Schema确定生成 | [`test_schemas.py`](../../tests/product_config/test_schemas.py) |

## 52. 历史Eval专用Trusted Action组合（0.9.1f2c已验收）

历史Eval需要复用产品统一风险路由，但其固定宿主检查不能进入默认C端产品目录。组合根因此位于`product_config`：[`eval_process.py`](../../src/harnessix/product_config/eval_process.py)负责把公开`run_tests {profile}`与Launcher、完整argv、Workspace Snapshot、`host_guarded + network=full`能力及Supervisor证明确定性绑定；[`eval_action.py`](../../src/harnessix/product_config/eval_action.py)负责Catalog、Gateway、Router、Execution Plan Store、Action Audit Store、POSIX Supervisor和Action Output Provider生命周期。Evals包只依赖这一组合根，不直接拼装Execution、Workspace或Trusted Action内部组件。

该组合与默认`ProductActionRuntimeOwner`共享合同和基础组件，但不共享配置、状态目录或能力广告：

| 维度 | 默认产品组合 | Eval组合 |
|---|---|---|
| 入口 | App Server/Agent Protocol | 固定历史Eval Runner |
| Process | 经证明的固定Container Profile | 固定POSIX宿主检查Profile |
| Sandbox声明 | `container_strong` | `host_guarded` |
| 网络 | Profile固定，当前产品为`none` | 诚实声明`full` |
| 状态 | 产品State Root与配置快照 | 每Run私有Plan/Audit/Process目录 |
| 目录 | 用户可见已验证能力 | 单一`run_tests`，不进入产品能力报告 |

Eval组合不接受任意命令、环境或Secret。Process ID固定等于Execution Plan ID；Router已终态但Session响应丢失时只从同一Lease与Artifact补结果投影，不能再次启动。未完成旧`effects.sqlite`运行由Runner在装配前拒绝，避免新旧账本双重消费。

### 52.1 Workspace Patch公共参数的单一解码边界

[`decode_workspace_patch_input`](../../src/harnessix/product_config/workspace_patch_review.py)
是产品`apply_patch_batch`公共参数的单一严格解码入口。它继续以
[`WorkspacePatchInput`](../../src/harnessix/delivery/trusted_action_contracts.py)为唯一数据合同，保留拒绝额外字段、
非法路径、非法操作、非有限JSON值和字段类型错误的原有失败语义，并统一映射为
`trusted_action_review_invalid`。本次抽取没有修改Tool Schema、审批文档、执行计划或产品Runtime行为。

正式Task Pack Case Adapter复用该解码入口，只在成功得到产品合同对象后叠加评测专属自动审批约束：

1. 仅允许Task Pack固定Profile且`selectors`为空；
2. Patch路径必须属于任务的`allowed_changed_paths`，文件数不得超过`max_changed_files`；
3. 自动评测不批准删除操作，且任何合同解析失败均拒绝审批；
4. Adapter不导入Delivery内部解析细节，不复制第二套Patch DTO或宽松JSON解释器。

```mermaid
flowchart LR
    Call[Agent apply_patch_batch参数] --> Decode[decode_workspace_patch_input]
    Decode --> Contract[WorkspacePatchInput严格合同]
    Contract --> ProductReview[产品Review与事务规划]
    Contract --> EvalGuard[Task Pack允许路径与文件数约束]
    EvalGuard --> AutoApproval[固定边界内自动审批]
```

源码与验证映射如下：

| 责任 | 源码 | 验证 |
|---|---|---|
| 产品Patch严格解码与稳定错误 | [`workspace_patch_review.py`](../../src/harnessix/product_config/workspace_patch_review.py) | [`test_trusted_action_patch.py`](../../tests/delivery/test_trusted_action_patch.py) |
| Task Pack附加审批约束 | [`task_pack_trial.py`](../../src/harnessix/evals/task_pack_trial.py) | [`test_task_pack_execution.py`](../../tests/evals/test_task_pack_execution.py) |
| 产品Action、Container Profile与完整恢复链 | [`action_runtime.py`](../../src/harnessix/product_config/action_runtime.py) | [`test_task_pack_execution.py`](../../tests/integration/test_task_pack_execution.py) |

## 53. 产品Action双层Owner与恢复扫描（0.9.3c）

[`open_default_product_action_runtime`](../../src/harnessix/product_config/action_runtime.py)现在先取得
[`product_action_runtime_lock`](../../src/harnessix/product_config/action_owner.py)，再打开Execution Plan、Action Audit、Workspace
Transaction、Workspace Lease和可选Process Supervisor。Action Audit以`require_runtime_owner=True`打开，并立即取得第二层持久
Generation Fence。外层锁避免不同Store各自打开后才发现竞争，内层Fence阻止旧宿主迟到提交Action事实。

现行外层互斥已前移到默认Server的目录准备之前，并放在Root之外；Action子生命周期借用同一
`ProductStateOwner`，独立Action调用则取得同一根外锁。原根内锁不再使用，详见[全状态Owner](../changes/m09-r1-product-state-ownership.md)。

跨Store扫描读取Session和Artifact索引。组合根因此在Product Lock内先对`artifacts.session`执行幂等初始化，再打开Action Store；
正式Server可提前初始化同一Store，Eval/Container等直接组合路径则不再依赖“必须先打开AgentRuntime”的隐式顺序。Session Runtime
Owner仍由后续`AgentRuntime`取得，Action组合根不会因此形成第二个Session执行宿主。

```mermaid
flowchart TD
    ProductLock[Product Runtime Lock] --> SessionInit[Idempotent Session Initialization]
    SessionInit --> Stores[Open Plan and Action Audit Stores]
    Stores --> Fence[Audit Runtime Fence Generation]
    Fence --> Process[Optional Process Supervisor and Profile Probe]
    Process --> Scan[Cross Store Recovery Scan]
    Scan --> Recover[Previous Config Route Recovery]
    Recover --> Candidate[Candidate Catalog and Router]
    Candidate --> Persist[Persist Scan and Recovery Reports]
    Persist --> Agent[Open Agent Runtime and stdio]
```

跨Store扫描由[`scan_product_action_recovery`](../../src/harnessix/product_config/action_recovery.py)完成：

| 引用关系 | 自动动作 | 启动策略 |
|---|---|---|
| Route存在但Execution Plan缺失 | 从Route内嵌不可变Plan修复 | 继续 |
| Route与Execution Plan不同 | 不覆盖 | `product_action_recovery_integrity`失败 |
| Session引用不存在Route | 不删Session | 失败 |
| 产品Route无Session引用 | 只计数 | 继续 |
| Action Review/Output Artifact无Call引用 | 不读/删正文，只计数 | 继续 |
| Active Process Lease无匹配非终态Route | 调用既有Process Reconcile并计数 | 失败，等待人工核对 |
| Active/Expired Action Operation | 只聚合计数，Route恢复另行处理 | 继续到只对账恢复 |

`ActionRecoveryScanReport`只含Owner Generation、计数、时间和摘要；不含Plan、Thread、Call、Artifact、Process身份、路径或正文。
`SQLiteProductRuntimeConfigStore.save_action_recovery_scan`在Agent Runtime开放前保存报告，随后保存既有
`ProductActionStartupRecoveryReport`。Scan发现不可自动修复的Plan冲突、Session悬空引用或Process孤儿时，不激活候选配置，也不开放
stdio。

Route Execute期限由固定Process Profile最大`timeout_seconds + 30`秒决定且不低于300秒，避免Router先于Process Owner完成终止和
输出排空。没有Process Profile时保持300秒默认值。具体Operation、超时和只对账语义属于Trusted Actions模块，见
[0.9.3c详细设计](../changes/m09-3c-action-runtime-fencing-and-recovery.md)及
[ADR 0091](../adr/0091-action-runtime-fencing-and-bounded-reconciliation.md)。

专项测试位于[`test_action_recovery.py`](../../tests/product_config/test_action_recovery.py)、
[`test_server_and_cli.py`](../../tests/product_config/test_server_and_cli.py)和
[`test_router.py`](../../tests/trusted_actions/test_router.py)。实现Revision `0bc942bce8aeb22747a06515732936d1a312cd02`本地
`make check`为3595 passed、32 skipped。CI 35499848035首次发现未初始化Session的Container/Eval组合缺陷；
`test_product_action_runtime_initializes_session_before_recovery_scan`已把该启动顺序转为无Docker回归门禁，修复版本地
`make check`为3597 passed、32 skipped；[CI 35691402329](https://github.com/carrie1988/Harnessix/actions/runs/35691402329)六实例通过，0.9.3c据此关闭。

## 54. 相关文档

- [文档中心](../README.md)
- [总体架构](../architecture.md)
- [源码阅读地图](../guides/source-reading-map.md)
- [0.8产品运行时与扩展详细设计](../m08-product-runtime-and-extensions.md)
- [ADR 0075：Provider Profile、Secret引用与安全Fallback](../adr/0075-provider-profile-secret-and-safe-fallback.md)
- [Provider、Profile、配置与安全Fallback源码研究](../research/provider-profile-config-and-safe-fallback.md)
- [配置参考](../operations/configuration.md)
- [威胁模型](../threat-model.md)
- [测试与评测规范](../testing-and-evals-milestone-history.md#78-086-provider与产品配置候选验收2026-09-09)
- [Model Runtime模块设计](models.md)
- [Secrets模块设计](secrets.md)
- [Workspace模块设计](workspace.md)
- [App Server模块设计](app-server.md)
- [Protocol模块设计](protocol.md)
- [SDK模块设计](sdk.md)


## 55. 变更记录

| 文档版本 | 代码版本 | 日期 | 变更摘要 |
|---:|---|---|---|
| 175 | ADR 0181增量与两处拒绝说明 | 2026-11-28 | 工作习惯升为`harnessix.working-habits/v3`（加一段“按说明从头写新代码”的做法，片段移到[`working_habits.py`](../../src/harnessix/product_config/working_habits.py)）；通用指令v7、外部边界指令v4与本机指令v5以同一段完成规则结尾（`_COMPLETION_AND_DELIVERY`，本机正文逐字节不变）；命令超过16384字节的拒绝改为固定措辞的`harnessix_command_too_long`（实际字节数、上限与改法），空白或含NUL为`harnessix_command_invalid`，`decode_run_command`/`decode_host_command`原样抛出校验错误交给参数反馈；`agent-server --unattended`的注释写明评测协议运行器也传入 |
| 174 | ADR 0180增量 | 2026-11-28 | 无人值守启动的Server以`limits_notice=True`构造Runtime：Turn开头告知时限与调用上限，预算关口说明对所有Provider落为历史；交互启动不变，配置与Schema不变 |
| 173 | ADR 0168第2版D6增量 | 2026-11-18 | `action_runtime._process_supervisor`在POSIX上以`standby_owner=True`构造产品运行时的Supervisor，命令的Owner提前启动；Windows与直接构造的Supervisor不变，配置与Schema不变 |
| 172 | ADR 0168增量 | 2026-11-16 | `wrap_up.WrapUpToolView.reads_turn_in_place`：没有内层视图时为`True`，Runtime不再为它深拷贝整个Turn；选择结果不变 |
| 171 | `e2d758ef` 增量 | 2026-11-18 | Seatbelt沙箱的可写目录加入macOS用户临时目录（`_seatbelt_user_temp`，ADR 0111第2版，Beta Issue #44） |
| 170 | `ef3e467e` 增量 | 2026-11-18 | `config`、`state`的JSON输出经`cli_json.print_json`，输出流不是终端时只写ASCII |
| 169 | `3e2f83d8` 增量 | 2026-11-15 | 沙箱内与宿主Process输出改经`archive_action_output`归档：存得下时公开输出照旧带`artifact`，Artifact存储已满时改为`"artifact_omitted": "storage_full"`，结果按审计终态如实提交，本轮不再以`uncertain_effect`中断（ADR 0163） |
| 168 | `48f5685f` 增量 | 2026-11-14 | 工作区读取时限由`read_time_limit.workspace_read_timeout`决定：配置优先，未配置时Windows为30秒、其他平台5秒（ADR 0162第2版，Beta Issue #24） |
| 167 | 第二轮合入 | 2026-11-14 | 文档版本160～166即第二轮分支上的137～143（与主线同号，合入时顺延）；本机指令保持主线的v5，外部边界指令为v3，三种执行指令之后都附带工作习惯v2；读工具时限字段沿用主线的`WorkspaceReadTimeout`类型 |
| 166 | `68eb6fae` 增量 | 2026-11-12 | 默认工作习惯升为`harnessix.working-habits/v2`：原因清楚时先改后验、改后重跑、不为弄坏的原有测试找例外、自己的检查未过不交付、结束前复查整份改动（ADR 0134第2版） |
| 165 | `57dabb53` 增量 | 2026-11-12 | 配置向导对所有端点预设`normalize_tool_arguments`（原先只对自托管端点），依据Beta真实使用回放 |
| 164 | `b7c7eb01` 增量 | 2026-11-11 | 声明窗口时给出真实Token口径的窗口供Runtime校准压缩点；稳定前缀的Provider开启请求只追加；Harbor评测不再覆盖压缩点（ADR 0132） |
| 163 | `feat/r2-baseline` | 2026-11-11 | 产品服务把读工具运行时作为会话基线的观察端口注入Agent运行时（ADR 0131） |
| 162 | `feat/r2-guard` | 2026-11-11 | `completion_guard`的说明同步完成守卫第2版：补发次数不再固定为2次；字段、默认值与配置摘要不变 |
| 161 | `feat/r2-regress` 增量 | 2026-11-11 | 命令账本：Shell命令通过后又失败、同一补丁反复回滚、同一命令原地重复时补发宿主事实说明（ADR 0135） |
| 160 | `69e1ee03` 增量 | 2026-11-11 | 默认工作习惯指令`harnessix.working-habits/v1`随三种命令执行指令装配；外部边界指令v3删除“临时文件只放/tmp”；评测任务模板v4只含评测事实（ADR 0134） |
| 159 | `e9e5b0cd` 增量 | 2026-11-14 | `codec.read_product_config_bytes`区分配置文件不存在（`product_config_missing`）与读取失败，读取失败（`product_config_unavailable`、`product_config_changed`）在2秒内短暂重试；预检只有文件不存在才给`run_configure`，其余为`retry_config_read`（0.10.0b39 Windows并发首次启动约1/9误报“还没有配置模型”） |
| 158 | `40b90d3b` 增量 | 2026-11-14 | 命令工具说明要求检查命令以检查本身结尾或显式带出退出码（`native_process_text.CHECK_COMMAND_GUIDANCE`，边界说明一并移入该模块）；PowerShell命令最后一条语句成功、而最后一个原生程序失败时，在stderr末尾注明其退出码（`native_shells.NATIVE_EXIT_NOTE`）（Beta Issue #27） |
| 157 | `0fe07db5` 增量 | 2026-11-14 | `native_sandbox`在Seatbelt下以`jvm_temporary_directory`构造沙箱环境，Java临时目录指向私有TMPDIR（Beta Issue #25，见Sandbox模块设计） |
| 156 | `0604e776` 增量 | 2026-11-14 | 沙箱内命令工具的说明写明私有TMPDIR在每条命令开始前清空、跨命令的文件放在工作区（`native_process._boundary_description`，Beta Issue #29） |
| 155 | `bcc92e1c` 增量 | 2026-11-13 | 收尾之后的空工具目录附上说明`wrap_up.WRAP_UP_NOTICE`，告诉模型是用户要求收尾、调用不会执行、应直接总结（ADR 0148第4版，Beta Issue #4） |
| 154 | `9dca9d42` 增量 | 2026-11-13 | `wrap_up.WRAP_UP_TEXTS`改为公开，终端界面据此拒绝收尾之后还在等的审批（ADR 0148第3版，Beta Issue #4） |
| 153 | `76f7dfed` 增量 | 2026-11-13 | 收尾之后不再发起新的修改或检查：`wrap_up.WrapUpToolView`不准入尚未开始、经审批边界的调用，之后的步骤不提供工具（ADR 0148第2版，Beta Issue #4） |
| 147 | `49cf3d92` 增量 | 2026-11-13 | `make_private_directories`向上查找到文件系统根就停止：Windows上不存在的盘符或共享报错而不是无限循环（0.10.0b25） |
| 152 | `458dda3e` 增量 | 2026-11-13 | 运行时指令按Profile链写出模型身份（`model_identity.py`，`harnessix.model-identity/v1`），被问到时按配置回答（Beta Issue #17） |
| 151 | `458dda3e` 增量 | 2026-11-13 | 私有JSON记录的读改写跨进程串行（`private_json.serialized_update`），Windows替换被拒绝时短暂重试（Beta Issue #15） |
| 150 | `9409d884` 增量 | 2026-11-13 | 旧配置在核实过档位的模型上运行时按中档思考（`default_thinking.py`，ADR 0146第2版） |
| 149 | `636f7c9f` 增量 | 2026-11-13 | PowerShell命令带出原生程序的真实退出码（`native_shells.shell_command_text`，Beta Issue #12） |
| 148 | `f24afce5` 增量 | 2026-11-13 | 百炼北京的业务空间专属域名按共享域名核对牌价、窗口、思考预设与等待时间（`vendors.endpoint_host`，Beta Issue #6） |
| 147 | `f24afce5` 增量 | 2026-11-13 | 配置了`service_failure_retries`时，一次模型请求最多尝试N+1次（最多6次），服务端明确拒绝与连接失败也受它限制（`runtime_options.request_attempts`，ADR 0144第2版，Beta Issue #2） |
| 146 | `6d0c6152` 增量 | 2026-11-13 | 状态目录缺失的各级父目录都按0700创建（`private_directory.make_private_directories`）：先用`exec`的用户不再得到755的`~/.harnessix`而被`configure`拒绝 |
| 145 | `ce5b7386` 增量 | 2026-11-12 | 本机命令的系统指令升为v5，加入完成规则（做完就结束、已有检查只验证一次、无法验证的写进最终回答）；容器与外部边界指令不变（ADR 0149） |
| 144 | `74b08375` 增量 | 2026-11-12 | `ModelProfile.thinking_effort`（低、中、高）与`thinking_budget_tokens`：字段类型、端点映射与校验在`profile_options.py`；向导对百炼qwen3.8-max/flash默认中档（`effort_tiers_verified`）；终端界面的完成守卫用交互模式（ADR 0146、0147） |
| 143 | `151ab594` 增量 | 2026-11-12 | 交互模式下服务方故障后连续至多自动重试，次数由配置项`service_failure_retries`决定（0～20，默认5，`configure --service-failure-retries`写入）；向导生成配置的`max_attempts`由4改为6，合同上界由5放宽到6；宿主运行选项的字段类型移到`runtime_options.py`（ADR 0144） |
| 142 | `cf52cadc` 增量 | 2026-11-11 | 百炼qwen3.8-max/flash默认预设`dashscope_enable_thinking`（只在工具步骤思考），取代`explicit_thinking_switch`；声明窗口时默认输出上限不超过窗口的四分之一，思考是否放得下按同一上限判断（0.10.0b19） |
| 141 | `80fb499a` 增量 | 2026-11-11 | `explicit_thinking_switch`：百炼qwen3.8-max/flash在用户显式指定思考档位时启用`enable_thinking`开关（0.10.0b16，Beta反馈HX-03） |
| 140 | `7d847780` 增量 | 2026-11-11 | Git用户来源读取时限5秒放宽到30秒，仅此路径（0.10.0b14） |
| 139 | `b3bf0da1` 增量 | 2026-11-11 | `command_rules`：只读命令识别与命令前缀规则（ADR 0128，0.10.0b14） |
| 138 | `dd13503b` 增量 | 2026-11-11 | PowerShell固定前缀补上`ProgramFiles(x86)`；旧参数仍接受（0.10.0b14） |
| 137 | `b86793a7` 增量 | 2026-11-11 | 启动前的环境与进程规格错误归为确定未执行（0.10.0b13） |
| 136 | `0a05e8c3` 增量 | 2026-11-11 | Windows状态宿主锁允许状态目录内改名，TUI可保存客户端状态（0.10.0b12） |
| 135 | `00848577` 增量 | 2026-11-10 | 服务商菜单目录`vendors.py`；智谱端点的上下文窗口、强制思考限额、只发auto的工具选择与`max_tokens`（0.10.0b11） |
| 134 | `098c1b55` 增量 | 2026-11-10 | 旧向导写下的默认等待时间对默认思考模型在运行时自动放宽（0.10.0b9） |
| 133 | `384ff28d` 增量 | 2026-11-10 | 百炼qwen3.8系列套用思考型传输限额；产品入口以当前活动指针作为切换前提，改配置后工作区不再无法打开（0.10.0b8） |
| 132 | `6a2fd39272ef2bba6fee5108bff577c0154183a9` | 2026-11-10 | Windows沙箱外命令（W2）：[`native_shells.py`](../../src/harnessix/product_config/native_shells.py)集中Shell规则，POSIX仍为sh/bash/dash/zsh加`-c`/`-lc`，Windows只允许沙箱外`powershell.exe`或`pwsh.exe`配固定参数（不加载配置、不交互、UTF-8输出）；零配置在Windows上生成`host_command.host-shell`，Windows Process Owner只证明沙箱外命令；环境继承增加Windows系统与用户目录变量 |
| 131 | `44d044fe12a04cb33482143bd5a03b1183685394` | 2026-11-10 | 本机MCP（ADR 0127）：`mcp_config.py`解析`~/.harnessix/mcp.json`并计算信任指纹，`mcp_trust.py`保存信任，`mcp_status.py`汇总状态供`harnessix mcp`、`code doctor`和会话启动共用，`mcp_composition.py`把工具按需审批接入；`extension_composition.py`把Skill与MCP作为一个扩展资源交给Action运行时；`private_json.py`供工作区信任与MCP信任共用私有原子写入 |
| 130 | `d761381c3f5abf0000296efabeb734ad1257b0e1` | 2026-11-10 | `ProviderDefinition.proxy_url`与向导`--proxy-url`：云端点经显式本机HTTP代理访问（优先于环境变量），本机与内网自托管端点拒绝代理；按ADR 0014修订，未显式配置时读取`HTTPS_PROXY`/`HTTP_PROXY`/`NO_PROXY`；OpenAI Chat与Anthropic请求、`doctor --probe-model`使用同一代理选择 |
| 129 | `4992c2e7937ef7da35fad6468e0acee7940a9cbc` | 2026-11-10 | 本地SWE-bench评测包`harnessix.evals.swebench`与`coding-eval-swebench`命令删除：相关测试从映射中移除，紧凑Patch回归不再借用该包的自动审批规则；只由该路径开启的复现提示、复现门禁（`coding_reproduction_gate`）和工作流视图草稿开关删除，`coding_scratch`只保留供候选交叉检查使用的命名约定 |
| 128 | `6dca857c7d1e9c4352e37a5043f225007289692b` | 2026-11-09 | `ProviderDefinition.self_hosted`与向导`--self-hosted`：内网自托管端点可用本地预设和免费计价；未声明时维持原严格校验。预检新增`product_self_hosted_key_length`，拒绝短于16字节的本地占位Key。向导默认为OpenAI Chat开启紧凑工具结果，并为已核对的DeepSeek、百炼模型填写上下文窗口；`agent-server --unattended`由`harnessix exec`传入，开启完成守卫并在费用未知时按预留额继续；向导配置重试4次；声明上下文窗口时按窗口收紧输出上限，放不下思考时自动关闭思考，手写配置违反约束时校验失败；原生执行指令v3允许在用户要求时经`host_command`提交，内置Git交付移至1.1 |
| 67 | `0f1948c3a258943698a8fe3e4309b81e78b8d5b3` | 2026-10-04 | 同步固定0f Windows材料三组Job实际结果、核心Job可读性失败及Snapshot候选本机回归边界；安装升级治理仅为门禁例证 |
| 17 | `33fcf02a5dc7b9a4fc6ca6afaa0956b47180b2d6` | 2026-09-22 | 修复Action组合根在恢复扫描前初始化Session，并记录固定Container/文档六实例CI关闭证据 |
| 16 | `0bc942bce8aeb22747a06515732936d1a312cd02` | 2026-09-20 | 0.9.3c增加产品Action最外层Owner、Audit Generation Fence、跨Store恢复扫描、低敏报告持久化与Process期限余量 |
| 15 | `7bebf3eb4567db321ffefd82fba1c6c13e8f9f86` | 2026-09-20 | 同步Workspace Patch公共参数单一解码入口及正式Task Pack Adapter复用边界；产品Schema与运行语义保持不变 |
| 14 | `17e20691cf38c5dd1e2130de5f31c002dd6ac261` | 2026-09-20 | 同步跨平台锁原语下沉到Domain；Product Config兼容导入和迁移语义保持不变 |
| 13 | `89485f321b1a0f73a2e552818298c24b30e3cb3e` | 2026-09-19 | 记录历史Eval专用Trusted Action组合根由CI 35446341997完成七任务全矩阵验收 |
| 12 | `c67f48dfffb683d61c3a91d813c0add25596202f` | 2026-09-19 | 增加历史Eval专用Trusted Action组合根，分离公开Profile到Process物化与Catalog/Router/Owner生命周期，等待验收 |
| 11 | `e5b7a8a4072dcb0ed4992ea94e2e0a8420f24a58` | 2026-09-19 | 记录Action安全加载、Doctor、双配置原子CAS、上一配置恢复Router和统一产品Owner由CI 35439332019验收关闭 |
| 10 | `27e0b5918c6497dfe9df10e3f5a9d4c0ed08d8f7` | 2026-09-19 | 同步e5实现候选：Action安全加载、无状态Doctor、双配置原子CAS、上一配置恢复Router和统一产品Owner；等待关闭CI |
| 9 | `4b28fa4010bf1f9590f86a3c2e639916043894c2` | 2026-09-19 | 记录0.9.1e4固定Container Process由CI 35434198163完成七任务全矩阵验收并关闭 |
| 8 | `030deeb31bb9f2ff64b6ecbd8fd7c98c3419ed86` | 2026-09-19 | 默认产品组合扩展为Patch与固定Container Process共享的单一Catalog/Gateway，增加Supervisor生命周期、按Tool上下文、故障恢复与真实镜像验收接线 |
| 7 | `809ed2b1a10f5cb462989a12dddf44f83a9d01ab` | 2026-09-19 | 登记固定Container Process候选链的能力证明、执行、UNKNOWN、输出Artifact及尚未完成的产品装配和专项测试边界 |
| 6 | `71a479439edcdd29b863ec3a9bad7a52586dd1bf` | 2026-09-13 | 装配默认POSIX Workspace Patch、Action/Delivery/Lease状态Owner、Review Provider及Windows诚实省略 |
| 5 | `82e247a8d083f3f8a7d68ee091a43d59096f298d` | 2026-09-13 | 交付0.9.1e1 Action配置/能力报告、同源目录、默认Artifact所有权与失败关闭边界；[CI 34739842959](https://github.com/carrie1988/Harnessix/actions/runs/34739842959)全矩阵通过 |
| 4 | `93723773676349fbfbe0ef42c26d9000cce379c8` | 2026-09-13 | 记录0.9.1d三平台只读产品链完成全矩阵CI验收 |

## 现行Secret快照与组合生命周期

[版本化公开详设](../changes/m09-4a-versioned-secret-publication.md)在[统一装配](../../src/harnessix/product_config/action_composition.py)中只捕获已验证Process Profile显式引用；同一SecretPublicationScope传入Executor和Gateway，构造失败清零，Gateway拥有并关闭。
[产品Owner](../../src/harnessix/product_config/action_runtime.py)用AsyncExitStack登记候选/恢复组合关闭，启动扫描或绑定验证失败也回收。旧配置JSON、能力指纹和恢复原Approval不变；Secret绑定的旧Hash正文不追认安全，只恢复效果元数据。真实产品测试使用Lease合同替身，不等于真实Container或Windows发行验收。

## 模型原凭据与产品公开作用域

`provider_secret_references`核验Snapshot/Selection后只返回所选Profile链name/version引用；组合根在任何模型工厂前捕获原值，同一Scope用于Provider构造、Runtime和Artifact Store。Process原作用域保持独立，模型引用不授予Process注入权限。正常退出与启动故障均关闭Scope；环境旋转不会替换运行中快照。

完整架构、接口、数据与失败语义见[产品公开边界详细设计](../changes/m09-4a-product-publication-boundary.md)，对应[ADR-0096](../adr/0096-product-credential-and-artifact-publication-boundary.md)。

## 0.9.4a 类型化二进制公开与持久前保护

产品模型工厂前原快照经Action Runtime依赖生命周期传至实际POSIX/Windows Supervisor的保护端口。原Process Secret Provider和环境批准仍独立；启动失败及退出回收快照，配置不含新材料字段或新增服务。

[完整增量详设](../changes/m09-4a-typed-binary-output-publication.md)提供接口/字段、四种图、伪代码和逐步源码阅读路径；
[固定版本验收](../validation/typed-binary-publication-2026-09-28-v1/README.md)区分真实本机Owner、产品合同替身、独立旧版负例及完整回归。
普通自定义Base64、历史Session、跨重启正文证明、其他出口与整体发布仍开放，不能从当前切片推导全部Secret安全。


## 0.9.4a 模型直接文本公开保护

模型流式文本使用纯可选保护器，所有content_id共享输入字节和模式工作预算，独立尾窗保留跨增量模式，
对齐UTF8后发布原文安全前缀。完整原事件批次在CAS前检查，主模型/摘要模型完整请求在消费Provider前检查。
保留原尝试意图、用量结算、批准身份、原Hash与公开Schema，失败或取消均关闭流和窗口。

[完整详细设计](../changes/m09-4a-model-text-publication.md)包含架构、流程、时序、数据流、类/接口/字段、
伪代码、错误、取消、预算及源码导航；[ADR-0098](../adr/0098-model-stream-publication-boundary.md)说明取舍。
当前值旧历史出站拒绝不授权旧正文；直接store.append入口、历史Replay、跨重启证明和全部公开出口仍独立开放。

## 默认产品托管Session Key与原库准入

[总体与详设](../changes/m09-4a-managed-session-key-and-root.md)定义独立Key与默认Root强制认证、
闭合Codec、POSIX/Darwin ACL及Windows用户DPAPI/原生Owner-DACL、唯一线程取消结算。
默认Root先验证原Key及Session再构造Provider；旧库无Key、未证明原历史、缺Key或损坏不生成替代身份。
Key不入Workspace、DB或公共配置；自有副本退出清零。POSIX目录使用dev/ino/mode/uid安全身份，
不因合法DB条目或时间变化误拒绝；读取后仍重验Root与私有子目录的owner、700、Darwin ACL及路径身份。
Key和锁普通文件继续完整状态检查，原目录替换、权限或ACL变化仍拒绝。
新Artifact正文复用托管Session Key完成跨重启来源认证，见[详设](../changes/m09-4a-authenticated-artifact-body.md)。
旧无Seal正文不追认；完整产品同机恢复、Windows原生验收、物理DB归属与整体发布仍未关闭。
跨机Key迁移和通用维护CLI按[首发范围](../changes/m09-to-v1-release-scope-convergence.md)延期；危险未装配入口拒绝。

## 产品全状态Owner与完整备份前置静默窗口

默认产品从创建私有Root之前至全部资源关闭之后持有根外稳定Owner；第二宿主在配置、Key、Session或Provider
构造之前拒绝。Action Runtime显式借用原Owner，借用结束不关闭外层Owner。独立组合入口仍使用同一互斥地址。
目录准备复用`run_maintenance_io`，父取消和重复取消结算唯一原线程之后才释放Owner，不遗留无锁写入者。

[完整详设](../changes/m09-r1-product-state-ownership.md)包含背景、七类状态盘点、三种图、字段与接口、
源代码导航、失败/取消及原生平台边界。Root锁不替代原Session/Artifact认证、Audit Generation或静默确认。
后继[整体恢复](../changes/m09-r1-product-state-restore.md)复用同一Owner、候选验真和原Key，
增加根外Journal及明确结算；R1整体和三平台实际恢复仍未关闭。

## 完整产品停机备份与原来源验真

[`state_backup.py`](../../src/harnessix/product_config/state_backup.py)在根外Owner下同时持有全部数据库的保留写锁，
捕获六个固定库、可选Process事实、原独立Key和事务Blob。SQLite使用Backup API消费已提交WAL，
候选不携带OS锁或SQLite生命周期文件。源文件身份、版本和清单前后复核，拒绝备份期间业务文件漂移。

[`state_backup_validation.py`](../../src/harnessix/product_config/state_backup_validation.py)复用原认证Reader，
核对Schema、原Session/Event/Artifact证明及跨Store引用；不迁移、不补签、不初始化新Key。
[`state_backup_contracts.py`](../../src/harnessix/product_config/state_backup_contracts.py)固定路径、容量、Manifest和根外回执合同。
备份发布前先耐久写入原Root外的本机可信回执，再不可覆盖发布私有目录；仅备份自身的Manifest和Key不足以取得恢复来源授权。

正式命令为`harnessix state backup`及`harnessix state verify`；原Root丢失时仍可沿原地址根外回执验真。
取消和超时由唯一工作线程协作，线程结算后才释放Owner；不将客户端确认丢失解释为允许覆盖或重放。
[完整详设](../changes/m09-r1-product-state-backup.md)提供类、字段、接口、三种图、源码导航和失败语义。
正式停机恢复入口为`state restore/recover`，完整契约与目录状态机见下节。
Windows端口测试不能替代Windows完整产品安装、升级和恢复验收。

## 完整产品停机恢复与启动前未决保护

[`state_restore.py`](../../src/harnessix/product_config/state_restore.py)取得根外Owner后先验原回执、
完整副本及当前Key，再通过耐久Plan/活动指针与同父目录Rename替换整个Root，原目录保留。
回退决定先落盘且不可改向；客户端确认丢失按原UUID结算，不重复切换。

[`server.py`](../../src/harnessix/product_config/server.py)的`require_ready`先于Root、Key、Store和Provider准备；
[`action_owner.py`](../../src/harnessix/product_config/action_owner.py)的独立及借用Owner同样拒绝未决恢复。
终态但活动指针仍在时重新核对目录身份和原快照；已清除指针的重复请求只返回原历史元数据。
完整字段、类、接口、状态表、失败/取消/超时和测试映射见[总体与详设](../changes/m09-r1-product-state-restore.md)。
Windows原生安装、升级、完整恢复和R1整体保持开放。

## Windows Git默认产品装配候选

[`server.py`](../../src/harnessix/product_config/server.py)从原产品私有Root注入Git状态及公开输出保护，
在Root Owner持有下、开放Agent协议前核对旧只读Git查询的原签名终态。
[`preflight_environment.py`](../../src/harnessix/product_config/preflight_environment.py)只读检查实际EXE及Owner能力，
不启动Git或新建Process数据库；模拟平台不能充当原生证明。
完整设计和SDK/备份验收入口见[Windows Git读取设计](../changes/m09-r4-windows-native-git-read.md)。

## Windows私有状态与完整恢复增量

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
备份目录、Root切换与Restore Journal发布由[state_backup_windows](../../src/harnessix/product_config/state_backup_windows.py)
复用原同目录NT句柄Rename；flags=0，不覆盖、不重试、不绕过权限，资源归原ExitStack回收。
完整字段、流程、失败及测试映射见同一详设第18节；原生未通过前仍是实现候选。
文件集合枚举在Windows只申请原元数据访问，不与原排他运行锁重新争用正文读权；仍逐项检查所有生命周期文件，
随后才由原布局分类排除锁正文复制。不能扩大原锁共享或跳过对象验权，完整合同及正反测试见详设第19节。

## Windows完整业务状态与元数据盘点错误分类

完整备份和恢复共享原正式Runtime、认证Artifact及事务Blob用例，不再整体跳过Windows。
可选Process回执采用实际Windows Job Object及原Windows Plan；CI在宽范围回归前执行84项业务状态用例与26项错误分类正反例。
原生首轮82通过/2失败保持原判定，不能由本地通过或空会话恢复推导全部通过。
固定修复`dc3692a`的实际Windows业务恢复、文件事务、Git和重启步骤均已成功，
证据和完整Job的实际状态见[原生集中报告](../validation/windows-business-state-recovery-2026-09-29-v1/README.md)。
步骤成功不继承旧Wheel安装成绩，不等于Windows11消费者发行或整体R1/R4通过。

[`session_key_windows_files.py`](../../src/harnessix/product_config/session_key_windows_files.py)
的`_raise_open_failure`只在元数据观察模式中将Win32 2/3保留为无私有路径的FileNotFoundError。
[`state_backup_files.py`](../../src/harnessix/product_config/state_backup_files.py)沿用原Transient规则，仅忽略已消失的SQLite生命周期文件；
普通数据库、Key或Blob缺失仍拒绝，权限/共享错误不变成合法删除。原Root、父链、Reparse、单链及DACL检查不减少。
Key正文读取仍保持固定错误；测试使用另一实例的合法原平台编码区分错Key与损坏DPAPI密文，不放宽错误码断言。

完整接口、字段、错误分流图、原始失败及测试映射见[备份详设](../changes/m09-r1-product-state-backup.md#101-windows元数据缺失与合法错key负对照)
和[恢复详设](../changes/m09-r1-product-state-restore.md)。本增量不迁移数据、不换用户Key、不重放效果，
也不关闭Windows11发行、真实模型编码、独立Beta或R1/R4整体。

## Windows Process物理输出与完整备份验真

[`state_backup_records.py`](../../src/harnessix/product_config/state_backup_records.py)继续对原输出文件的
完整物理字节比较原Lease长度/SHA及Receipt MAC，不使用可能文本转换的公开前缀读取规避失败。
Process捕获及读取已改为显式二进制模式；旧摘要不符仍拒绝，不能自动转换或重新签名。
[`state_backup_windows.py`](../../src/harnessix/product_config/state_backup_windows.py)改为复用Workspace
共享原生IO，原不覆盖目录发布合同保持；
[第20节详设](../changes/m09-r1-windows-private-state.md#20-原始字节持久化与windows回执并发发布)
覆盖新捕获、Receipt并发、原生正反例及三平台恢复尚待验收的边界。

## 固定Process Profile资源能力准入

[`process_profile.py`](../../src/harnessix/product_config/process_profile.py)的Doctor Attestation与正式装配
继续共用Engine探测。内存、CPU CFS或PIDs机制缺失、超时或响应无效时，
`sandbox_resources_unavailable`映射到原`profile_limits_unenforceable`省略原因；此时不继续证明镜像或
解析Secret，也不广告执行Tool、不提供Host回退。

Profile通过启动探测后，每次执行仍由Builder实时复核资源能力；旧Probe不能越过后续拒绝。原Profile、
Plan、Approval、Store与错误公开合同均不增加字段。
[完整详设](../changes/m09-r1-container-resource-admission.md)说明固定字段、接口、流程、失败和测试；
该增量不构成真实编码质量或R1整体发布验收。

## 正式Patch回滚与同源能力目录

同一`workspace_patch_enabled`控制原Patch与`rollback_workspace_patch`，不新增配置版本、数据库或第二套权限。
[`_rollback_component`](../../src/harnessix/product_config/action_composition.py)复用Patch能力及执行器证明，
捕获独立Rollback Binding；Report、Catalog和Router始终按同一verified集合构造。
[`diagnose_product_actions`](../../src/harnessix/product_config/action_diagnostics.py)使用相同Descriptor/Binding及平台门，
不创建事务、Lease、Process或Session状态；专项在固定同一探测时间时比较Doctor和真实运行组合报告的全部字段，包含有效期与摘要。

回滚上下文在Router规划前调用[`authorize_workspace_rollback`](../../src/harnessix/product_config/workspace_rollback.py)。
使用本认证Thread原成功调用和效果，不把共享Workspace、模型UUID或Fork继承历史当作授权。
同Thread来源通过后，专用Review Provider复用[`publish_workspace_review`](../../src/harnessix/product_config/workspace_patch_review.py)
发布完整逆向Diff，使用原Artifact作用域、稳定ID及Session序列校验；CLI/TUI/SDK不新增审批协议。

默认`run_product_stdio`专项以真实产品Root、Session Key、SDK及文件执行器验证等待后重开、
新批准、三文件回滚、完整备份恢复与两个硬退出窗口，只有Provider由ScriptedProvider替代。
产品备份沿用六库与Key布局；不从离线结果推导真实模型质量、消费者Windows11或最终新Wheel原生验收。
部署、错误码、恢复边界和源码映射见[总体详细设计](../changes/m09-r4-product-patch-rollback.md)
及[统一验证材料](../validation/product-patch-rollback-2026-09-30-v1/README.md)。


## 42. 产品Git交付来源与共用Patch归属Reader

[`完整总体与详细设计`](../changes/m09-r4-product-git-delivery-source.md)把实际产品Patch成功后的
修改归属、连续版本链和当前最终版本冻结为[`正式来源合同`](../../src/harnessix/product_config/workspace_patch_source_contracts.py)。
[`workspace_patch_source.py`](../../src/harnessix/product_config/workspace_patch_source.py)是唯一同Thread成功Patch归属Reader，
既有[`Rollback入口`](../../src/harnessix/product_config/workspace_rollback.py)复用该Reader，原公开错误、新Diff、新批准与执行恢复保持。

[`git_delivery_source.py`](../../src/harnessix/product_config/git_delivery_source.py)先完成整个显式选择集合的会话预检，
再沿原Route和Transaction验证published来源；按成功Result持久顺序合并同路径before/after，遗漏中间修改拒绝。
当前Workspace根在读成员前核验，成员完整存在性、SHA、长度与模式必须等于最终after，读取后再复核Snapshot。
净零路径也核验；无关用户文件正文不读取，Model给出的事务顺序不影响合并顺序。

该来源不含正文和绝对根路径，规范Digest只证明完整性，不是MAC或新Approval。
宿主必须从原认证Session Reader取得Thread，重新验证来源而非缓存后转交；取消与期限由必需checkpoint回调传播。
无新DB、目录、配置字段、依赖、Catalog广告或SDK执行方法。原Git宿主仍拒绝脏来源，
**Commit/Checkpoint产品接线与R4仍开放**，后续Git基准绑定、完整状态备份、Diff/批准、Lease与Ref CAS不得跳过。

[`统一验证材料`](../validation/git-delivery-source-2026-09-30-v1/README.md)包含真实产品Patch、默认认证SDK重开、
原Git HEAD/Index不变、负对照、安装包字节与回归结果；离线ScriptedProvider不计为真实模型质量。

## 43. 原认证来源与Git HEAD基准绑定

[`git_baseline.py`](../../src/harnessix/product_config/git_baseline.py)先调用上述唯一来源Reader，
再核对宿主Git端口与原Thread的原生Workspace根身份。没有来源归属或根身份一致性时，不发出Git查询。
独立交付读取用途固定禁止对象替换、自动抓取及Git协议；不新增模型命令、配置开关或Catalog工具。

流程为：固定Commit及其Tree → 完整Index/Status观察 → 各选中路径的stage、flags与HEAD普通blob
→ 完整流SHA/长度/模式匹配首before → 再次Git观察与最终Workspace Snapshot核验。
不把所有当前文件或用户Index作为交付集合，无关暂存/未暂存内容只观察摘要、不读正文进入凭证。
[`git_baseline_contracts.py`](../../src/harnessix/product_config/git_baseline_contracts.py)定义严格冻结对象及规范Digest；
SHA-1/256对象ID不代替Workspace内容SHA-256，凭证也不代替认证、新Diff或新批准。

单命令仍为5秒、全流程60秒；超时、取消、完整流失败、配置拒绝或状态漂移不签发对象，不自动修复Index。
前缀仍至多1MiB；交付专用停流护栏9MiB，仅用于完整观察原合法8MiB对象，不放宽镜像容量。
Windows沿原Job Owner事实，不把本地模拟或平台skip视为原生验收。
Windows pipe Owner已增加单一MAC覆盖的v2原始双流统计；正式基准通过同次句柄重验原认证事实。
带保护源仍保持脱敏落盘，blob/全量Index/Status消费原始摘要，需要解析的正文须与原始长度及SHA一致。
旧v1回执、缺少双EOF或非正常终态继续拒绝，ConPTY仍为v1，不授予pipe原始证明。
完整合同与源码映射见[原始观察认证与安全发布分离](../changes/m09-r4-authenticated-raw-git-observation.md)。
接线不代替原生Windows、完整产品交付或商用验收。
该对象不新增业务持久化、迁移或备份路径；后续Git写入必须先完成正式备份闭合布局。

总体图、数据流、时序、字段、伪代码、失败及部署边界见
[`正式详设`](../changes/m09-r4-product-git-baseline.md)，真实Git与原产品Patch专项见
[`test_git_baseline.py`](../../tests/product_config/test_git_baseline.py)。**本模块仍未接入产品Commit/Checkpoint，R4保持开放。**


## 44. Git交付受控命令IO

[`git_delivery_process.py`](../../src/harnessix/product_config/git_delivery_process.py)提供显式内部
`GitDeliveryProcess`端口。`prepare`由原Runner固定材料派生新ProcessSpec；`run`消费原ExecutionPlan
及批准，不生成ALLOW，不发布任意Git模型工具。命令、环境、stdin摘要、实现和原Owner能力全部绑定。

一个`GitOperationBudget`共享整个操作的单调期限，旧材料不能换新对象刷新时间。启动、输入与等待期
取消均先通知并排空原任务；原POSIX Session/Windows Job负责进程树回收，未知效果优先于普通取消/超时。
原Plan与Lease按原目录持久化；正常结果必须原V2回执与完整原始双流等长同摘要，否则拒绝。

[`总体与详细设计`](../changes/m09-r4-git-supervised-command-io.md)说明类/接口、字段、流程、
时序、数据流、伪代码、持久化、安全、部署和测试。当前原stdin合同仍为1MiB，较大业务材料明确拒绝；
8MiB对象通道和完整Git产品桥仍是后继必做项，不降低业务容量或把内部端口当默认产品能力。
此模块未改默认Catalog、六库备份布局、Provider预算、评测器或R3成绩。

## 45. 受控Git对象材料读取用途

[完整对象读取详设](../changes/m09-r4-git-object-material-read.md)沿
[`git_delivery_process.py`](../../src/harnessix/product_config/git_delivery_process.py)新增`prepare_object_read`。
受信宿主仅提供明确类型、完整OID和格式；固定`cat-file --batch`和一个OID加LF，小输入仍沿原控制预算。
`PreparedGitProcess.material`额外绑定原Plan及批准；普通prepare不能升级到更大捕获额度。
材料stdout限额为原8MiB正文加有界框架，stderr仍1MiB；ProcessSpec全局64MiB与输入1MiB不变。

运行仍先核验根cwd、同一总期限、原批准、物理绑定和Owner能力；原进程回收/未知优先级保持。
只有正常退出、原MAC V2、双流EOF/完整长度/SHA一致后，纯解码才核对固定类型/格式及Git OID并返回内部材料。
每次执行与原Owner共用一次性保护快照；正文改写或模式命中均拒绝，包括等字节占位符命中。
不改原封套/MAC格式，没有新增模型Tool、业务写入、CAS登记或备份白名单。
消费者Windows11、R3、8MiB输入、完整对象/业务恢复闭包须继续独立验收。

固定Windows候选的原受控IO62项已原生通过；材料209项中208通过、1项输出保护测试先因控制输入竞争失败。
响应注入夹具现按[输入完成合同](../changes/m09-r4-git-object-material-read.md#91-原生响应注入夹具的输入完成合同)
消费唯一OID及EOF后输出，生产控制通道和保护断言不变。旧失败保持，新候选原生结果单独验证；
不把夹具同步整改当作生产Git写入或Windows消费者验收。


## 固定完整对象输入的产品装配

[`GitMaterialPreparation`](../../src/harnessix/product_config/git_material_process.py)向原受控端口
增加内部 `prepare_object_write`，不取得执行批准、不注册默认模型 Tool。
`GitDeliveryProcess.run`仍核对原Plan、批准、环境和物理绑定；原Owner启动并冻结保护集合后，
宿主才检查完整正文、创建私有stage并发送小manifest。线程取消必须排空，不能留下后台正文写入者。

`input_sent`用途标志在原控制发送前设置，覆盖整个Supervisor退出。
可能送达后的控制写失联、关闭异常、证明失败或清理失败统一保持 `git_material_effect_unknown`，
不能被调用取消或超时降级。stage只按自有物理身份删除；拒绝清理陌生实体。
原实际Lease与Owner回执不被业务错误码改写，原关闭失败不解释为回收成功。

原1MiB普通输入、批准与Owner协议不变。对象过程证明与新批准完整回读分开；
来源桥接、默认Commit/Checkpoint、CAS耐久业务登记和完整备份恢复仍未接线。
接口、字段、三图及失败/恢复详见[完整对象输入设计](../changes/m09-r4-git-object-material-input.md)，
不从内部能力推导R1/R4或商用门禁完成。

## Git材料显式诊断装配

[`GitDeliveryProcess`](../../src/harnessix/product_config/git_delivery_process.py)的内部构造参数
`material_trace2_mode`默认`off`；它不是新增公共配置字段或模型参数。
[`GitMaterialPreparation`](../../src/harnessix/product_config/git_material_process.py)只为
完整对象写入派生固定模式／profile、原环境及原ProcessSpec。
显式诊断必须消费同一原ExecutionPlan的`REQUIRE_APPROVAL`检查点；普通`ALLOW`、旧批准、
模式或环境漂移均拒绝，不能将只读材料用途升级为写入或把观察信号当作授权。

原prepare不签发批准，原run仍通过Owner、完整输入证明、输出保护和原未知效果规则。
成功的验证侧观察消费真实Completion的`input_proof`，缺失证明不得假报诊断完整。
诊断无新后台任务、数据库、服务、默认模型Tool或恢复重放；未改六库备份布局、
Provider请求预算或固定R3评分。接口、装配时序、七字段投影、安全与测试范围见
[Git材料Trace2总体与详细设计](../changes/m09-r4-git-material-trace2.md)。

## Git IO原产品宿主共享候选

`GitDeliveryProcess(...,runtime_host=GitProcessRuntimeHost(...))`显式借用原产品Owner、
Process Supervisor、Execution Plan Store与同一个冻结SecretPublicationScope，不创建或关闭
第二套共享资源。实际原计划、环境、能力、审批、原生回执和完整材料保护约束保持。
端口关闭只排空自己的调用；Root、Store、Supervisor或Scope失效在原启动前或返回前拒绝，
完整输入已可能送达后的不明结算仍拒绝自动重放。
原Supervisor启动由托管Task持有，外层Task取消先shield排空本次交接；即使Owner已创建、
请求已送达但句柄未登记，也不得提前结束回收。重复取消继续等待本次启动和停止任务。
启动交接异常由`start_git_process`只回收本次新登记句柄；不得停止原同ID调用或
关闭共享宿主。停止结算失败保持`git_process_unknown`，原异常与结算异常均保留在原因组。
等待正常返回UNKNOWN也属未验真停止；外层取消或超时重抛已归一化的原强错误，不能丢失原因组。
源码接口、完整流程/时序/数据流、字段、伪代码、失败、安全、部署和测试见
[共享产品宿主总体与详细设计](../changes/m09-r4-git-shared-process-host.md)。
该内部接缝不表示默认完整Git父意图/效果命令已装配，A/T/D、Checkpoint/Commit、
业务Backup v2、消费者Windows及商用门禁仍按完整Git业务合同实施。


### Windows材料诊断角色与固定源码身份

内部原生探针复用原PE/PDB验真，将已验证wrapper/core关联到实际命令和请求物理身份。
wrapper只改变Trace2解释器的预期首项，原Worker argv、批准、Owner及完整raw守卫不变。
角色仅在当前fixture内存保存，结算清空；缺来源不猜测，原公开七字段与正式gate不扩充。
原16件输入重新固定四件已知源码字节，整体冻结检查和旧失败保留。
后继精确静态格式目录由六项增至九项；失败Sibling仅增加三个固定enum，不接受动态errno尾部。
当前完整发行合同保留原16件身份并追加profile和失败发布器两件源码，共18件；
原预算、selector、PE/PDB、13 hooks与正式成功门不变，旧角色阶段合同和失败保持。
接口、字段、流程、时序、失败、源码映射及限定767项离线结果见
[Windows Trace2角色与发行输入详设](../changes/m09-r4-windows-trace2-role-input-binding.md)。
离线接线不证明Windows Git128已修复或消费者安装通过。


固定9a0d84a的[原生结果](../validation/windows-trace2-role-native-2026-10-03-v1/README.md)
已取得两Case的start、hash-object分派和仓库事件有限信号；仍Git128/Worker2、proof缺失及SDK未通过，
不能将内部诊断接线标记为Windows材料写入完成。

### Darwin私有ACL静态绑定

`session_key_posix._private_acl`保留每次原FD/ACL/errno查询，只惰性复用同进程静态系统ABI。
无Key、Root、权限结果或Owner缓存，原检查点和期限不变；实际ACL在一次成功后新增仍失败关闭。
接口、选型、时序、字段、伪代码和异常边界见
[托管Key设计4.1.2](../changes/m09-4a-managed-session-key-and-root.md#412-darwin静态ffi绑定与持续acl复核)。
仪器化Git热点用于定位重复绑定，不构成材料超时已解决或商用性能SLA。

### Git只读快照和对象写入的真实对照边界

既有最低SHA256 Commit手动工作流增加四个独立测试步骤，分别比较原RO普通文件输入的无写／写入
与原namespace持有／不额外持有。每格复用原材料fixture、_command、_snapshot和_git，
仅无写臂删除唯一-w；stderr在同步调用范围内重定向空设备，stdout仍走原66字节和完整OID守卫。
测试域_GitInvocation只描述直接helper读取的五项参数，不是正式GitMaterialInput或批准请求，
不能交给worker握手或作为MAC／Owner证明。原操作期限与20秒命令期限取min，回读不重置预算。
效果检查前后及最终发行身份复核后都检查同一剩余预算，防止尾部超时后仍报告成功。

Windows现场先复用既有observe仅预检及固定官方PE／PDB；每格前后复核18输入和选中映像。
符号根在步骤env解析runner.temp，job env只放显式诊断标志；GitHub语法拒绝不记为实际原生运行。
只使用GitHub原步骤结论元数据，不增设采集器或读取业务日志。原两SDK及13接点继续独立执行，
其五分钟和全部业务门不变；四格直接helper成功也不能替代原Supervisor链或默认Git交付。
完整需求、架构、流程／时序／数据流、源码、字段、异常及测试见
[最低Commit对照设计第13节](../changes/m09-r4-windows-minimum-commit-probe.md#13-真实快照输入与对象写入的单变量对照)。
固定9dc4647原生三格步骤成功，持有写入和原SDK步骤失败；后继集中检查持有后的写入路径，
不从步骤结论推断具体共享调用或两SDK各自退出码，不放宽生产权限。

新增[同源控制设计第14节](../changes/m09-r4-windows-minimum-commit-probe.md#14-既有fanout目录与单对象持有的同源控制)
复用_run_diagnostic保持原四格节点及真实I/O；一次seed仓库copy2到两份独立workspace，
先验证完整对象字节、目录形状、单链接及非同inode，再分别直接写入和仅持有目标fanout／baseline blob。
Windows单持有只调用原api.open，不增加父目录链；POSIX沿原有限目录／文件持有，不外推其共享效果。
初始ffc653e不修改生产保护；真实NTFS创建、CreateHardLinkW和share1拒绝／仅补share3的测试域反例另列步骤，
测试包装仍调用原真实DLL并保留原访问及路径／inode检查，初始控制没有生产代码或批准合同变更。
新的两个配对步骤各二分钟，新OS控制各一分钟；原四格一分钟和原SDK五分钟保持。
POSIX跳过三个Windows控制不记为成功；创建／链接反例的结果必须由固定原生候选实际证明。

固定ffc653e原生创建及blob配对成功，目录配对和链接失败，共享因果反例成功。
后继[目录兼容设计第15节](../changes/m09-r4-windows-minimum-commit-probe.md#15-windows目录写共享兼容与原保护保留)
只在原Windows_open以_held_share区分目录3／文件1，不增加当前句柄写权限；文件禁写和双方禁删除共享保持。
原reparse、类型、inode、完整路径、DACL、单链接和worker后验不变；三个原生控制保留历史share1真实错误32反例。
原Windows写／改名／删除保护负例另列步骤，原SDK及所有旧节点不弱化。固定244f9c2控制与保护步骤通过，SDK加侧车仍失败；
不将初始整体failure、具体链接机制或本机成绩改写为完整Windows产品通过。

### 原SDK符号根的装配一致性

最低Commit工作流的preflight将固定PDB放在RUNNER_TEMP下的git-minimum-identity加Run／Attempt私有根。
[原侧车_bind_trace2_roles](../../tests/product_config/git_minimum_commit_probe.py#L526)只从pytest基目录父节点的symbols
严格验真wrapper及core，且缺少完整观察仍由原pytest_sessionfinish拒绝成功退出。
SDK基目录现为同一身份根的fresh子目录minimum-commit-fixture，原Test-Path异常／已存在拒绝段保持；
pytest仅管理child，不删除存放符号的parent。没有新增搜索fallback、符号环境入口或插件改动。

[治理路径测试](../../tests/governance/test_git_material_snapshot_differential.py)锁定同一父根及原Trace2模式，
原两个业务selector、五分钟、13接点和18输入门不变。需求、架构／时序／数据流、字段及失败语义见
[详细设计第16节](../changes/m09-r4-windows-minimum-commit-probe.md#16-原sdk诊断侧车的符号根装配一致性)。
旧Run失败保留；本机路径通过不证明SDK业务或新的Windows原生通过，正式结论见
[原生验证资料](../validation/windows-directory-write-share-2026-10-03-v1/README.md)。

固定0583b53的Run37134072312整体及所有原节点success；原两SDK加侧车步骤通过，原插件完成门未更改。
本专项的最低SHA256 Commit材料及CAS独立回读原生验收完成，旧聚合failure保持为历史事实。
[正式验证范围](../validation/windows-directory-write-share-2026-10-03-v1/README.md#6-sdk符号根修复的固定原生通过)
不外推完整容量、默认Git交付、消费者Windows或商用发布。

## Windows完整Git材料并行原生验收（当前）

本模块的既有材料准备、认证raw、Git基准及对象材料测试保持现行实现；旧CI认证raw／Git合并的27个选择器迁至
`windows-git-native-material`的三个独立Windows矩阵组，且每个选择器恰好保留一次：
`authenticated-raw`（16项）、`object-input`（6项）和`cas-reference`（5项）。
三个成员使用同一CI候选提交、锁定依赖，
`fail-fast=false`，每个pytest步骤仍为5分钟；原`windows-trusted-execution` job其余所有步骤保持。

本次仅调整CI调度与验收边界，不改变生产材料流程。原完整8MiB容量、对象格式和原断言不变，
原材料源码与原最低专项18输入均不改。并行矩阵可能增加总runner分钟，不声称原CI总预算保持。

固定`0f1948c3a258943698a8fe3e4309b81e78b8d5b3`的[CI Run37136790041](https://github.com/carrie1988/Harnessix/actions/runs/37136790041)、attempt 1中，
三个完整Windows材料Job均为`success`：authenticated-raw的[Job111242837376](https://github.com/carrie1988/Harnessix/actions/runs/37136790041/job/111242837376)为141秒，
object-input的[Job111242837311](https://github.com/carrie1988/Harnessix/actions/runs/37136790041/job/111242837311)为180秒，
cas-reference的[Job111242837410](https://github.com/carrie1988/Harnessix/actions/runs/37136790041/job/111242837410)为119秒。
27个selector保持不变；1306个参数化节点是本地collect-only集合证据，不得表述为Windows原生1306节点无跳过通过。

核心Windows [Job111242837353](https://github.com/carrie1988/Harnessix/actions/runs/37136790041/job/111242837353)的五个业务步骤均成功，随后readability检查失败，Run仍为FAIL，后续广泛回归未运行；
[容器沙箱Job111242837229](https://github.com/carrie1988/Harnessix/actions/runs/37136790041/job/111242837229)和[文档Job111242837340](https://github.com/carrie1988/Harnessix/actions/runs/37136790041/job/111242837340)成功。
旧[Run37134036729](https://github.com/carrie1988/Harnessix/actions/runs/37134036729)及308秒失败保留，不认定308秒为唯一超时根因。

当前Snapshot候选不改变Product Config、Action Catalog、完整材料输入或原容量合同。修复后的三组本机回归为1283通过、23个Windows-only跳过、零失败／错误；Snapshot相关测试现为12项，最终关联回归为58节点、54通过／4个Windows-only跳过／零失败或错误，见私有验证目录中的`snapshot-related-sequence.xml`。
这些结果仅证明候选源码本机行为；固定0f原生`PASS`不证明该Snapshot候选的原生`PASS`。新安装与升级治理2文件41项通过只覆盖门禁正反例，不构成实际安装或升级验收。
本记录不据此关闭产品Commit/Checkpoint、完整Git／Backup v2、消费者Windows11或R4/R1～R6。

完整的分组、选择器多重集合、步骤保持、失败语义、依赖锁定与验收边界见
[Windows完整Git材料的并行原生验收详设](../changes/m09-r4-windows-native-material-acceptance.md)。

## Workspace引用记录的完整备份兼容（当前）

[`state_backup_records._delivery`](../../src/harnessix/product_config/state_backup_records.py)复用正式
`SQLiteWorkspaceTransactionStore.decode_payload`解码每条历史，不再直接假设SQL列永远内嵌领域Record v1。
原sequence／state／transaction_id／完整Plan一致性校验保留；解码后的每个物理Plan引用，
以及before／after镜像都必须存在于原私有树清单并逐件核对大小和SHA。
缺引用、错字节或遗漏清单不能用“当前行可读”替代完整历史验真。

[`state_backup_validation._schemas`](../../src/harnessix/product_config/state_backup_validation.py)
仅为Workspace数据库接受Schema1／2；其他Store版本、Key、Owner、原64 MiB列累计、
256 MiB单文件及2 GiB总量保护不变。备份只读验真不迁移原数据库、不补签旧MAC、不获得新根执行权。
物理记录合同与联合兼容矩阵见[完整闭包详设第10节](../changes/m09-r4-workspace-parent-closure.md#10-架构决策与正式实施合同)，
新旧及损坏回归见[`test_workspace_reference_backup.py`](../../tests/product_config/test_workspace_reference_backup.py)。
完整Git业务Backup v2与Windows消费者恢复不能由该兼容层替代。


## 完整父历史新代际消费者

默认产品Patch与Rollback使用Snapshot v2、Execution Plan v3、Action Route v2以及Workspace事务领域v2／物理壳v3。
完整父观察通过同一私有CAS验证，人工批准仍绑定完整新指纹；旧领域Schema和历史字节不扩张、不重签。
Execution数据库首次新记录提升至2，Audit首次新Route提升至3，Workspace首次新事务提升至3；
只读Reader与全状态备份必须共同完整解引用，不捕获、迁移、执行或补签。
旧Process及Git Bridge尚未联合切换，不能将新Patch链路或本机测试解释为其生产验收。
模型接口、16文件公开Patch上限、取消、Lease／Root／Owner和错误语义保持。
字段、部署升级、接口、源码调用链及验证范围见
[联合接入详细设计](../changes/m09-r4-workspace-parent-closure.md#13-联合接入的实现与源码阅读入口)。


## Git来源与基准的完整父历史消费者

完整总体与详细设计见[Git父历史消费者](../changes/m09-r4-git-parent-consumers.md)。
默认Patch／Rollback的Record2进入来源2／基准2，宿主显式提供原唯一Workspace CAS端口，
只追加不可变历史；旧Source1／Baseline1的纯只读入口、旧Schema和错误语义保持。
原Git领域`plan_worktree`按实际Snapshot代际复核完整历史后才保存计划，缺失或错SHA不得重捕获补签。
真实私有A中的T2保持prepared；原D物化、Checkpoint、Commit独立批准及Lease边界不变。
该能力不表示默认认证GitBridge、业务Backup2或R3／R4发布门禁已经完成。


## GitDB v2完整物理认证前缀

[总体与详细设计](../changes/m09-r4-git-prefix-ledger.md)实现专用SQL检查点、固定全部表/列/事件捕获、
唯一epoch与连续MAC前缀、独立规范全集尾锚、同事务有限发布及只验真Reader。
认证适配位于本产品包，不新增delivery到session依赖，不扩容量/期限，不导出Key。
当前不解释完整ProductLink/Approval/CAS业务语义，拒绝新增原生桥接索引；
默认GitBridge、业务Backup2及R1—R6商用门禁仍开放。

## 原共享宿主下的Git仓库绑定观察

[`observe_product_git_repository`](../../src/harnessix/product_config/git_repository_observation.py)
只借原`GitProcessRuntimeHost`，不隐式创建Owner或Supervisor。
宿主提供每条固定读取的正式`ExecutionPlanV2`与原批准检查点，原`prepare/run`完成完整参数、
能力、保护和进程结算核验；计划等待及命令共用原`CancelToken`与绝对`GitOperationBudget`。
观察结束核验根/commonDir、执行文件及实现身份；结果不是会话MAC、Git业务成功或原子快照。
完整[总体与详细设计](../changes/m09-r4-git-repository-observation.md)同时列出尚未接入的产品写流程和Backup2。

## 用户 Git 完整只读观察边界

[用户 Git 观察详设](../changes/m09-r4-git-user-observation.md)新增原Session完整认证历史到Source2/
Baseline2/物理Index/common/admin及完整配置值观察的内部入口。它冻结同一原Session/Router/CAS/
Scope和固定Reader配方，保留全部父引用，来源只捕获一次，末端重验历史、HEAD、Index和完整来源。
原干净A的RepositoryBinding及旧Core1字节不变；新观察合同不签发MAC、归属或批准，不替代
正式规划/Review/ProductLink/NativeBridge、A/T2/D、独立Commit、Backup2和发布验收。

### 既有观察的阶段无关只读复核

[`verify_product_git_user_observation`](../../src/harnessix/product_config/git_user_observation.py#L188)
已包含在 `7fca4a526bbbd3cde7e7c66552704126757171c2` 基线，现行 Ledger/审批历史消费者进一步接通该依赖；
不代表正式决定 Writer、完整 B3 批准认证或正式上线。
实际接口及完整时序见[观察详设第 10 节](../changes/m09-r4-git-user-observation.md#10-阶段无关的原观察只读复核)，
不使用另一个 CoreStore 签名或独立认证算法。

| 必需输入/输出 | 实际边界 |
|---|---|
| `expected`、`history` | 既有完整 U 与完整认证历史；深快照原观察，本次从原 Session 重读完整历史，传入历史只用于相等比对 |
| `router`、`transactions: SQLiteWorkspaceTransactionStore`、`reader` | 原 Router、Workspace 事务 Store 与固定 Git Reader；不是 `ProductGitDeliveryCoreStore`，由原 Session/Router/Ports 共同绑定 |
| keyword-only `session: SQLiteSessionStore`、`snapshot_ports` | 显式原 Session 与原唯一 CAS 端口，缺失不回退；`AuthenticatedThreadHistory` 不持有 Session 连接 |
| keyword-only `cancel`、`budget`、`checkpoint` | 保留同一绝对期限、取消和父 Task 异常；外部检查点返回后重验控制及宿主，不刷新预算 |
| `None` | 仅表示本次既有 U 复核未发现不一致，不生成新观察、批准或执行能力 |

[`_verify_observed_git_state`](../../src/harnessix/product_config/git_user_observation.py#L376)
是准备器与 verifier 共用的私有末轮配方：目录事实 → 逻辑 Git/完整配置 → 历史 → Source → 物理 Index → 控制检查。
各入口以闭包保留原历史/Source 校验；helper 本身不承担独立来源认证。
阶段无关 verifier 不要求准备阶段 pending Call，不重新 collect、写 CAS、发布 Artifact 或调用批准/执行入口。
collector 保留原历史与物理前后观察窗口，不为复用该 helper 改变顺序。

用例位置为[实际认证资源只读复核](../../tests/product_config/test_git_user_observation_verification.py)
与[共享配方顺序/准备器委托](../../tests/product_config/test_git_observation_verification_recipe.py)；
后者的模拟端口不是实际认证成功证据。结果以[专项证据发布原件](../validation/git-user-observation-verification-2026-10-07-v1/README.md)为准，
不由源码或用例存在推导安装验收、测试通过数量、完整 B3、B4/B7、同步响应性 P1 或 approved Writer 已闭合。

## 完整用户观察的正式Core2与耐久恢复

[完整详细设计](../changes/m09-r4-git-observed-core.md)定义独立Core2/Plan2。新代际唯一保存完整UserObservation，
原CAS存读、Route恢复和原材料算法均保留所有字段，不把配置值塞入旧名称字段。
原Core1/Plan1字节兼容，错代际拒绝，不新建Store、SQL或认证用途。
本组件仅闭合数据与IO边界；默认Planner/Executor及Git业务写与恢复仍待实施；正式Review组件见下文。

[正式组件验收](../validation/git-core-observation-2026-10-07-v1/README.md)留存同候选安装、原Schema及门禁字节、完整测试和失败证据；
声明合同/原CAS验证与真实认证SDK回归分别记录，不据此关闭默认Git业务或商业发布门禁。


## 正式Git Review与原Artifact审批链

[完整详细设计](../changes/m09-r4-git-review.md)将完整Core2和同次全Diff接入正式Git审阅合同与原认证Artifact。
生产者借同一原Session/Router/CAS/Scope/Owner，复核真实成功Patch连续链和当前Source2，
按唯一JSONL及24KiB/200条/50页原算法预检。完整原文先保护，禁止跨正文块规避敏感材料检查。
旧Workspace Review字节与公共审批形状保持，Git不虚构Workspace事务ID或新增存储。

[组件验证](../validation/git-review-2026-10-07-v1/README.md)区分严格声明级测试与真实认证SDK发布、分页和审批回指。
此组件没有默认注册Git写工具，没有业务Git写效果；默认Planner/Executor、业务关联、
A/T2/D、独立Commit、Backup2及商业验收继续开放。CLI/UI当前显示原始JSONL，
SDK没有用户必须阅读全部材料才可批准的强制规则。

## 实际 Checkpoint 可信准备入口

[详细设计](../changes/m09-r4-git-checkpoint-preparation.md)落实 `ProductGitCheckpointPreparer`：
原认证Session、成功Patch完整历史和同一用户观察进入有限全对象采集、原Scope/Diff与Core2耐久CAS；
原首次Route入口、Git Review和认证Artifact继续使用既有实现。对象读取只用原受控
`cat-file --batch`、正式ExecutionPlan、共享Owner/Lease完整回执，不遍历提交历史或修改用户Index。
同一60秒覆盖观察、材料、持久化和首末事实复核；A/D原UUID首末都必须缺失。
已有Route重试仍查询优先，不再次生成意图。原取消托管显式保留结算失败，公开错误仍按原固定码表处理。

原准备器 `_verify_observation` 委托同一 `_verify_observed_git_state`，其历史闭包仍通过 `_history`
调用 `ToolExecutionScope.for_pending_call`，Source 仍从原 `core_store.store` 核验。
这不将准备器变为阶段无关入口，也不放宽 pending Call 或替换 collector 原窗口。

准备实现摘要仅预计算原四份源码的固定字段名与安装路径；每次原控制点仍完整重读、SHA256及规范封签。
不缓存字节或文件元数据，不改检查点频率，POSIX／Windows字段名沿原平台规则；
参见[热路径设计与失败边界](../changes/m09-r4-git-checkpoint-preparation.md#13-同步准备热路径的候选整改)。
原 60 秒及公开保护 10 秒期限保持，安装整套失败与单例通过必须分别登记。

此组件尚未默认注册。验证中只读命令授权来自原正式Plan的合成批准夹具，不能视为默认策略
或用户Git业务批准。Checkpoint业务执行、ProductLink/NativeBridge、独立Commit和Backup2仍未闭合。

## 待审批 Git 业务关联的实际认证边界

[业务关联详设](../changes/m09-r4-git-prepared-link.md)新增内部
[`ProductGitPreparedLinkLedger`](../../src/harnessix/product_config/git_prepared_link_ledger.py)。
它从原实际资源形成完整 Plan2/审批请求，在原已有 GitDB v2 事务内写一条 prepared 事件及原 MAC/尾锚，
不接受任意外部模型作为签发来源。调用方拥有原锁、连接及最终提交/回滚。

[`业务证明`](../../src/harnessix/product_config/git_prepared_link_proof.py)使用真实认证等待审批历史、
首个 pending Call、唯一 started 审批项目、原 build_approval、完整 Core/CAS 和 Review 全页；
[`业务回读`](../../src/harnessix/product_config/git_prepared_link_rows.py)先核验原全部物理认证，
再核对全部正文、所有冗余归属列及 claims。任意错误关联或未实现业务表均拒绝，不修复或补签。

全集末端复核使用[操作局部同步只读控制](../../src/harnessix/workspace/terminal_read_control.py)，
只绑定原事务 Store、Audit 与同次 Ledger 内部控制。Core、Source、Route 父闭包和完整 CAS
仍沿原算法重读；不覆盖共享构造回调、不重新打开替身 Store，也不在该作用域执行写入。
正常异步认证继续执行原 SDK 回调。实际认证 SDK 与最终安装候选仍须另行验收。

组件只覆盖当前 prepared 阶段，默认未注册。Ledger `_authenticate` 已在原 pending Proof 后消费完整 U，覆盖 prepare、重试、全部关联及发布后回读。原 TTL、512KiB、60秒及 Native18保持；
后续真实业务批准、Bridge/A/T2/D、独立 Commit、完整生命周期 Loader 和 Backup2仍未闭合。

## Git 原 Owner 与短只读新鲜观察

[详细设计](../changes/m09-r4-git-readonly-owner-fence.md)复用唯一原
[`_read_runtime_owner`](../../src/harnessix/trusted_actions/ownership_store.py#L48)算法；默认仍查询原 `_db`，
新增 keyword-only `database` 仅用于内部观察视图，不赋值或替换原连接。原 `_assert_runtime_owner`
仍先执行终端写保护，并在原 BEGIN IMMEDIATE 写事务内核验。
[`Git Host`](../../src/harnessix/product_config/git_delivery_review_host.py#L64)首末验证原 Audit/连接/Fence/字段、
原 Session/Scope 与显式事务门禁；先查原连接，再由
[`短观察`](../../src/harnessix/product_config/git_delivery_review_host.py#L35)打开同路径原 `readonly_database`，
在独立新快照中复用原算法，并在本次检查内关闭。已有文件的 dev/ino 门禁仅检测可观察路径替换，不证明原 DB FD 来源。

观察初始化执行连接级 `query_only`、`foreign_keys` 两项 PRAGMA，随后唯一原 Owner SELECT；
不创建业务 Store、Token、Schema、账本或业务行，不进入共享 checkpoint、不复用连接或缓存通过结论。
mode=ro 与 query_only 禁止业务写入，但保留 SQLite WAL/SHM 锁协调，不能称物理零触碰。
观察入口显式接收构造阶段冻结的原连接；工厂重绑当前 `_db` 后返回原连接也会拒绝，且不关闭原连接。
独立 Connection 子类拒绝前由原生基类关闭，不执行可覆盖的清理回调。
原隐式旧快照反例在固定安装件中拒绝；原失败仍作为历史证据保留。
[限定验证报告](../validation/git-owner-fresh-view-2026-10-07-v1/README.md)列出源码、实际SDK、安装与资源清理成绩。
这不证明查询后的永久 Owner、ABA、OS 锁/FD或完整 B7，也不启用 approved Writer 或关闭商业门禁。


## 原 prepared Git 审批历史只读核验

[完整详设](../changes/m09-r4-git-prepared-approval-history.md)新增独立
[`历史 Reader`](../../src/harnessix/product_config/git_prepared_approval_history.py)，
先复用原全前缀 Row Reader 验真全部 Git MAC 与尾锚，再通过
[`原资源 Proof`](../../src/harnessix/product_config/git_approval_history_proof.py)读取原完整认证 Session、
原 Route 全链、Execution 检查点、Core/CAS/Source 和 Review。
[`纯解释器`](../../src/harnessix/product_config/git_approval_history_projection.py)不自行认证 MAC，
只检查完整合法历史中唯一请求与原三方决定；不能单独作为认证或执行入口。

原 pending-only Reader/Writer 不变。新 Reader 的结果并列保存原 prepared 与审批历史，
已经决定但 Git 行仍是 sequence 0 时明确 `decision_not_linked`，不冒充 Git approved 事件。
同一原控制窗口、四库无变化监视、全 SQL 行和尾锚、末端原材料及决定重验继续生效；
pending/approved 还要求原 Turn 当前未超时，不刷新原预算。
内部只读调用不补审批、不签发决定、不 execute/reconcile，不默认注册 Git 写工具。
历史 `_read_all` 已在 `read_original_approval_evidence` 后逐关联调用原完整 U verifier；
既有 U 异步复核到同步终端/COMMIT 的外部 Git 一致性 B4、全部宿主/dispatch 的 B7、协作锁与同步响应性 P1 仍开放。
不据此启用决定 Writer、A/T2/D、Commit、Backup2 或正式发行。

## 正式 Git 决定认证的待实施边界

[approved-link 设计](../changes/m09-r4-git-approved-link.md)保持 `draft`；正式决定 Writer、发布 Proof 与审批后/重启恢复屏障仍为 `planned`；严格 Wire 和已存决定窄域只读 Reader 已实现。B3 的只读依赖落地不产生 Git approved 事件，也不改变原 prepared 的 pending-only 合同。
决定事实接线必须显式复用原 Session/transactions/ports，不能重新准备或签发新材料继承原批准。
B3 正式决定消费、B4、B7、P1 与 approved Writer 未闭合，不关闭默认 Git 写入、R3、三平台、独立 Beta 或 R1～R6 门禁。


### 完整 U 消费的控制与失败边界

两处协调层均传入原 `core_store.store`、Git Reader、显式 Session/snapshot_ports，与同次已有
`GitOperationBudget`、CancelToken 和 `check`；不新增预算、Store、收集器、CAS 或 Review 发布。
Ledger 返回原 Evidence，历史 Reader 保存原 Evidence 后仍走原同步终端/SQL 全集重验。
verifier 原固定错误分类与外部控制异常直接传播；prepared 发布后失败由调用方回滚原事件、MAC、尾锚。
历史 read_all 不写业务行、不 sync_decision，原 Router-first 恢复仍先原协调器补 Session 后再新读。
完整 U 的异步观察不是同步终端/COMMIT 的锁或执行权，B4/B7 与 P1 继续开放。
实际回归见[消费者测试](../../tests/product_config/test_git_link_user_observation_consumption.py)；源码通过不表示安装、三平台或 approved Writer 验收。

### 核心链与原生工具完成门复核

第四次[独立核心链读取计划](../validation/beta-001-readonly-analysis-2026-10-07-v4/README.md)在两次模型请求后Turn completed，
但仅核心1/5文件首页，最后文字是工具标记而非分析；宿主技术门正确拒绝，未将文字执行为工具。
四次共21请求、累计估算0.620748元、预留0、账单未确认；实际任务完成仍0。原失败保留，停止同类重复调用并先定位协议/模型行为。

## Git 决定数据边界与纯值成本整改

[决定数据详设](../changes/m09-r4-git-decision-data-contract.md)新增
[`ProductGitApprovedLink/ProductGitDeniedLink/ProductGitCancelledLink`](../../src/harnessix/product_config/git_decision_link_contracts.py)。
每个完整封套保留原 Plan2、原未决定审批请求、两域决定检查点及事件索引；
approved使用approved存储投影，denied/cancelled使用failed，不更改GitDB v2 DDL。
[`严格 Wire`](../../src/harnessix/product_config/git_decision_link_wire.py)沿原深快照及512KiB编码器，
拒绝额外/缺失字段、重复键、非规范字节和保留在对象中的construct/copy篡改；控制异常保持原实例。
这些是纯声明，不认证MAC/Session/Owner、无数据库效果，原prepared/v1仍只接受pending/sequence0。
声明类型本身不接线认证或写入；当前内部 Ledger/恢复见文末，默认 Git 写工具仍未注册。

[固定期望路径详设](../changes/m09-r4-git-authority-pure-paths.md)仅改变
[`require_git_user_authority`](../../src/harnessix/product_config/git_user_authority.py)内四个纯右值Path：
确切原生Path在原短路条件位置首次懒构造并于同closure复用；子类仍每次原构造。
全部live左字段、Owner/短新连接/physical/MAC/SQL/callback与终端检查保持，URI和认证结果不缓存。
单组候选完整回读35.719→31.602秒仍有约14.300秒事件循环间隔，不关闭P1或B4/B7。

### Git决定声明的原字节来源依赖

[`git_decision_link_sources`](../../src/harnessix/product_config/git_decision_link_sources.py)将同次`ApprovalHistoryEvidence`的原正文定位转换为闭合声明。
先核对完整定位，再复用原全历史/Route语义解释和既有投影比对，保留原完整prepared编码及两域决定。
三变体构造沿原模型context消费父控制；原异常载体保持宿主ValueError/TypeError等原对象，不新增批准状态机。
[详细设计](../changes/m09-r4-git-decision-original-body-sources.md)与[验证交付](../validation/release-followup-2026-10-08-v4/README.md)绑定源位置及测试。
一次实际本地SDK在原父读窗口消费approved证据并通过末端复核，Git行、源和业务状态不变；
它发生于UUID比较前置整改前，最终纯负控覆盖收紧，未重复整链，不作为最终同候选SDK验收。
这是测试内消费，产品Reader输出/`decision_not_linked`及默认装配不变。映射普通构造数据不认证MAC，Writer/恢复/B4/B7仍未完成。

### 已存 Git 决定的来源核验

[`read_linked_decision`](../../src/harnessix/product_config/git_prepared_approval_history.py#L217)
借原全 Prefix/MAC/尾锚回读 prepared→决定，每个关联复用同一 `_read_evidence` 核对完整原审批及 U。
缺失决定拒绝而不根据批准补造；坏的非目标决定拒绝全集，末端严格重建和新快照交付。
原请求/Route/waiting/决定的跨域时间不可逆序，事件类型校验不改变原字节摘要。
没有新 Store、签发权、SQL 写入、提交、Git 效果或默认装配。完整字段、失败与兼容边界见
[决定设计第 7.5 节](../changes/m09-r4-git-approved-link.md#75-已存决定的实际只读回读)。

### 原资源已决定事实读取入口

[`ProductGitPreparedApprovalHistoryReader.read_decided`](../../src/harnessix/product_config/git_prepared_approval_history.py#L184)
只接收原 Route UUID、CancelToken 和检查点。先复用全部原 Git MAC/尾锚、Session/Route/Execution/Core/CAS/Review/完整 U，
再从同次私有读集合选目标、映射三种闭合声明，并在原同步终端成功后返回。
目标缺失、pending 或任一坏关联均拒绝；不收调用方 Evidence/hash/批准对象作认证。
返回仍是普通数据，不是发布 Token；没有新 Store、SQL 写入、事务提交、Key、缓存或默认装配。
原 read_all、linkage_state、pending Reader 和120秒Turn/60秒consumer保持；内部 Writer/恢复复用该读集合，默认接线仍 planned。
详设与反例见[来源设计](../changes/m09-r4-git-decision-original-body-sources.md)及[本次交付](../validation/release-followup-2026-10-08-v5/README.md)。

新入口使用私有_DecidedReadSet，原read_all仍使用_ApprovalReadSet。最后外callback后原terminal成功，
才以内部check重建原来源并严格深快照完整返回对象；合法摘要变化也拒绝，未知类型不进入foreign equality。
原上下文完整退出后只交付实际核验的新快照，不交付末次回调之前构造的旧别名。
最终同源码主仓SDK1项通过（完整夹具123.154秒）与12项末端绑定另记，不把新guard控制成本认定为P1通过或B4/B7关闭。

## Git连接的任务准入与来源观察

[`open_prepared_git_connection`](../../src/harnessix/product_config/git_prepared_link_connection.py)
在原线程私有登记中增加准确Task身份；其他Task或loop callback不能借用原连接。
原Task准入后签发固定无参数来源观察闭包，供合法U验证子Task检查原登记、路径pin和存活，
不授予SQL消费、事务发布或工具执行能力。原Owner、Key、MAC、取消及绝对期限检查保持。

[`git_prefix_sql_window`](../../src/harnessix/product_config/git_prefix_sql.py)建立和消费时绑定同一原产品连接登记；
异步窗口还核对准确Task。消费checkpoint前后检查原控制实例及来源，回调正常返回但撤销原context仍拒绝。
原首失败及checkpoint原异常实例优先；不增加上游回调。未登记同步通用窗口保持原线程兼容，产品连接不能降为通用模式。

完整架构、时序、字段和失败恢复见[详设](../changes/m09-r4-git-connection-ownership.md)，
候选绑定及实际SDK正控见[交付报告](../validation/r3-r4-connection-boundaries-2026-10-08-v1/README.md)。
Task身份不是持锁证明，路径pin不是FD证明；本切片不关闭B4/B7/P1，不装配默认Git写工具。

四库监视连接已统一从该工厂创建，各自保留来源闭包；显式原生启动时才检查各自实际主库身份，
未启动则保持历史模式。Writer引用、路径、data_version和total_changes检查仍在；退出先撤销观察能力。
Owner鲜读在显式原生模式下按原pin核验每条新连接；原Audit由ActionRuntime资源作用域持有同一令牌，
完整边界复核不重复attach，退出先撤销、释放再关闭Store。不更改原Owner顺序，不将观察能力当作SQL授权。
错误、清理及安装件反例见[原Audit生命周期接线](../research/git-sqlite-native-source.md#原-audit-接线宿主生命周期持有观察不重新签发)。
这些接线不等于默认启用原生模式，WAL/SHM、历史ABA、内存与完整Writer门禁仍独立开放。

## Git 原 Runtime Thread 临界区绑定

[`bind_prepared_git_runtime_thread`](../../src/harnessix/product_config/git_prepared_runtime_thread.py)
要求原 Task 已持实际 Runtime 的原 Thread 锁，并使用原连接工厂的活动登记连接。
该 context 冻结原 Runtime／Owner、Session、TrustedActionSessionState 的原 bound lock factory、
原 Gateway／Router、Artifact 及持锁代际。调用方窗口覆盖事务的 BEGIN、业务认证和 COMMIT／ROLLBACK，
不由绑定组件自动获取锁、提交、回滚或重开资源。

Ref／配置的[原生来源复核](../changes/m09-r4-git-terminal-source-files.md)在末轮 Git 查询前捕获，
同次私有 `GitUserSourceScope` 只持有一个固定根集合，全部原 U 认证完成后逐条登记；
消费者末次外部回调后同步重验，取消或失败关闭所有原生资源，不按关联数量累计句柄。
该内部接线不替代原 U／历史认证，不提供外部 Git 写锁、连续 ABA 或 COMMIT 原子性。

Ledger `_control`、HistoryReader `read_all/read_decided`强制消费上述登记。
原 Task 签发的观察闭包允许受管 U 子 Task 检查原父 Task 的同次持锁，
但新窗口、SQL 消费及发布仍只准入原 Task。释放后重新 acquire、替换原锁或装配引用均拒绝。
prepare 发布前核对目标 Core Thread；read_all 保持全部原关联认证，不能借当前 Thread 筛掉其他行。

架构、字段、时序、失败与恢复及核心伪代码见[总体与详细设计](../changes/m09-r4-git-runtime-thread-scope.md)。
不改通用 Runtime prepare/execute/cancel，不对任意裸 `sqlite3.execute` 安装权限拦截，
不关闭 SQLite FD、B4、P1、全部 dispatch 或完整 B7，不装配默认 Git Writer。

## Git 纯计算与受信只读端口分层控制

[`GitAuthenticationControl`](../../src/harnessix/delivery/git_authentication_control.py)
将原取消、期限、锁／连接登记及资源代际的局部频检与完整来源认证分开。
唯一控制实现位于 Delivery 层，产品层不持有第二份类型。
纯段局部频检覆盖明确适配的同步快照、声明图、决定／Review 构建、规范 JSON 和 CAS 读取后的解析；
普通调用、显式段首末、CAS、发布和原终端边界仍完整核验；原生根捕获只读进度的例外见[准备分段](../changes/m09-r4-git-checkpoint-preparation.md#15-引用纯规划与原生只读端口进度)，不缓存 Owner 或扩展操作期限。
保存检查点、嵌套、跨 Task／线程及完整重入不能继承局部段；异常保持原首失败。
正式边界与测试见[控制契约 v2](../changes/m09-r4-git-approved-link.md#135-p1-分层控制契约-v2)，
不宣称逐叶认证等价或完整 P1／R4 通过。

准备器在原父 Task 冻结资源，在实际受管 child 构造控制；局部检查先比较 planner 内存快照，
再读取冻结的原对象，不解引用替换代理。Core 持久化仅将严格快照／编码及回读后解码设为纯段，
CAS 和完整边界保持原认证。材料只在同创建 Task／线程借原局部闭包，Scope 分层入参声明及引用资格／完整并集规划，
`_build` 保持 mixed；`_build_control` 只在原创建 Task／线程传递确切控制与一层异常标记，使声明／树算法可识别局部频检，CAS 不进入纯段。控制原 Task／线程／闭包与实际段 token 已固定在私有 slot，
借用前及频检比较原绑定，声明键先验后重建，防止稀疏复制执行键比较；不接受当前字段作为新的创建证明。
创建绑定机械缺陷已闭环，但深路径期限和完整 P1 仍开放。范围、错误身份与负控见[准备分层设计](../changes/m09-r4-git-checkpoint-preparation.md#14-原准备-task-与-core-持久化的分层控制)。

## Git prepared 同步提交门

[`prepared_git_commit_scope`](../../src/harnessix/product_config/git_prepared_runtime_thread.py)
保留成功 prepare 的原来源和四库只读资源，交付调用方 COMMIT 前同步复核原期限、Owner、
完整 SQL 前缀／尾锚及全集终端。调用方仍拥有 BEGIN／COMMIT／ROLLBACK，不提交、不自动重试。
长事务 trace 覆盖方法间隙，回滚后新 BEGIN 或 SAVEPOINT／RELEASE 不能复用旧提交候选；
短 SQL 窗口和发布能力仍各自撤销。失败、一次消费或 Runtime 退出均回收原资源。
详见[资源交接与事务代际](../changes/m09-r4-git-runtime-thread-scope.md#86-原资源交接与跨方法事务代际)。
该内部入口未接默认 Git Writer，不能拦截裸 COMMIT，不证明原生 SQLite FD、外部 ABA 或跨资源原子性。

## Git 原决定 Ledger 与同锁恢复

[`ProductGitDecisionLinkLedger`](../../src/harnessix/product_config/git_decision_link_ledger.py)
借原 prepared Ledger 的全部资源，在原受控事务内认证、追加或精确复用决定，返回仍未提交。
[`recover_decision_link`](../../src/harnessix/product_config/git_decision_recovery.py)
要求原 Task、原 Runtime 锁 acquire、原 factory/bind，且无调用方已有事务；先私有只读认证 prepared 目标，
再在 Git 写事务外同锁同步原 Session，最后开启本次原事务、消费唯一 Ledger、原提交门和 COMMIT。
失败不代管已有/替换事务，清理不遮盖首异常，确认丢失回读复用而非重新 decide；仅一个60秒绝对预算。
只读登记/事务观察允许受管子 Task 检查原父窗口，不能授予 SQL；完整认证仍在 I/O、发布及提交边界执行。
这两个正式内部组件没有默认注册、不执行 Git 效果、不关闭完整 B4/B7 或原生门禁。
三态正式追加、批准后取消拒绝及决定提交间隙已建立实际 SDK 回归；这不放行默认写入口。
详设、失败顺序红例及同包验收统一见[内部恢复集成](../changes/m09-r4-git-approved-link.md#138-正式内部代码集成与回归)。

来源／Review 原生控制按[分层读取设计](../changes/m09-r4-git-checkpoint-preparation.md#16-来源读取子-task-与-review-的原生控制)实现：原子 Task 创建自身控制，只读观察不转移父 SQL 权限；局部字段观察不调用动态宿主方法，首末仍完整认证。Source 的[Snapshot 计算端口](../changes/m09-r4-git-checkpoint-preparation.md#17-已验真父历史与-snapshot-重编码的纯计算端口)及[归属 Reader 传递](../changes/m09-r4-git-checkpoint-preparation.md#18-原-patch-归属-reader-的显式计算进度与异常归属)保留实际读取、原 Store 观察、两次完整复核和旧 foreign 轨迹；组合观察可能 I/O，不将整个 Reader 降级为纯段。U／原 prepared Source 边界只解本次自建异常标记，原嵌套对象不递归解包。User 实现摘要纳入共享控制；默认完整 Writer 仍未启用。

审批历史 `_read_evidence` 同样转发原 Ledger 的合格只读观察与同次 Source scope，详见[完整 U 消费链](../changes/m09-r4-git-prepared-approval-history.md#52-完整-u-的真实消费者接口与调用链)。不另建权限或预算；原 Proof、U、完整检查成功后才登记读集合，默认 Writer 仍不因此启用。

[Blob 来源与审批纯投影](../changes/m09-r4-git-checkpoint-preparation.md#19-blob-控制来源端口与审批内存投影)由产品组合根显式装配：端口保持原 Store／方法绑定并拒绝重绑；仅审批已读事实进入内存纯段，原 Session／Route／CAS 和追加后二次完整复核不减少。

原 User **采集**现显式接入准备器的冻结只读观察，实际托管子 Task 创建其控制，不继承父 SQL／Owner 权限；
默认及 unknown／foreign Full 路径、真实 CAS、全部末段来源复核与原 60／120 秒期限保持。
原取消对象的首失败归属、回调冻结及纯模型同字节设计见
[采集接线详设](../changes/m09-r4-git-checkpoint-preparation.md#112-原-user-采集子-task-的只读进度接线)。

来源文件仅在原创建 Task／线程的 exact 控制下进入同步只读段，首末完整认证，
原路径／FD／分块检查和关闭不减；未知及 foreign 旧轨迹保持，详见
[来源文件读取合同](../changes/m09-r4-git-checkpoint-preparation.md#113-来源文件的同步只读段)。
材料恢复另补齐[父历史读后纯计算接线](../changes/m09-r4-git-checkpoint-preparation.md#114-材料父历史的读后纯计算接线)，
物理CAS／规范验证仍Full，exact同Task展开及完整摘要段内Local、首末Full，unknown／foreign原轨迹保持。
当前同包834个唯一关联节点通过、7项平台跳过，564成员与源码／Wheel／安装字节一致；
不将早先来源文件候选901项重复累加。
当前原深目录v28仍只完成审批事实COMMIT和六项原断言；只读重开时原Turn过期，
重开成功及全部外部副作用断言仍未证明。它不是Git业务提交，也不关闭默认Writer、P1、B4/B7或商业门禁。

### 当前增量：v9通用顺序与确定准备拒绝

共享编码指令v9先确认路径并观察适用Profile的修改前基线，再直接定位给定路径；保留原Context、累计预算、审批、安全和最终验证约束。内置Patch Review仅给原Planner证明的no-op绑定Plan，并复核replace／SHA／正文摘要／mode；它不是任意同码回调降级，也不绕过完整差异审批。设计、实际旧失败及安装证据见[第14节](../changes/m09-r3-coding-workflow-instructions.md#14-固定审批拒绝不得扩大成suite宿主崩溃)。R4文件探针只纠正无I/O checkpoint的测量归类，[真实I/O负控](../changes/m09-r4-git-checkpoint-preparation.md)不改变生产权限。

### v22已知文件唯一锚点读取

共享post-patch-only指令建议用唯一字面锚点取得源码页和完整摘要；歧义仍回退到更具体的
锚点或窄范围grep，不增加调查次数限制、不强迫提前Patch、不跳过Profile或Review。
[契约与失败边界](tools.md#唯一锚点源码页输入v3)，[冻结验证](../../benchmarks/swebench/verified-25-v27/preflight.json)。

### 调查阶段的诚实结束：不以强制调用代替解题进展

[`CodingWorkflowToolView._pre_patch_selection`](../../src/harnessix/product_config/coding_tool_view.py)
在**有验证Profile且为post-patch-only**的只读调查阶段使用`auto`：模型可以继续观察、提出Patch，
也可以诚实说明尚未解决。之前的持续`required`会把纯文本结束拒绝为`invalid_provider_output`。
没有Patch的正常Turn结束仍被SWE-bench证据门判为未解决，不能获得分数。

修改后必须运行适用Profile，再读取源码及Review的原阶段机不变；修改后仅文本声明通过仍拒绝。
没有Profile的旧四次调查上限行为本次未改，不能宣称所有编码入口都已取消强制Patch。
[运行时回归](../../tests/product_config/test_coding_tool_view_runtime.py)覆盖0/4/12次只读后结束、
修改后纯文本拒绝，以及原Patch→验证→修复→Review链；纯脚本回复不是自主质量证明。
[真实三项复验](../../benchmarks/swebench/verified-25-prefix3-v29/result-summary.json)仍0/3，
两个修复同时启用且无单因素归因；尚未实现跨模型轮次的调查进展策略。


## v37 调查收尾偏好（默认关闭）

[`coding_closure_budget`](../../src/harnessix/product_config/coding_closure_budget.py)从完整持久请求事实派生四次收尾偏好；
[`CodingWorkflowToolView`](../../src/harnessix/product_config/coding_tool_view.py)只在首次修改前、最新User之后有完整SHA时
缩到Patch AUTO。摘要计费立即入账，调度偏好在下一主请求结算才刷新，避免目录漂移。
不扩张权限、不保证剩余费用、不强迫编辑，失败重读、Profile、Review和诚实结束不变。
详见[设计与真实对照](../changes/swebench-adapter-verified-25-pilot.md#v37完整-wire-预付与调查收尾对照默认关闭)，
测试[`test_closing_phase_budget`](../../tests/product_config/test_closing_phase_budget.py)。

## v38 定点读取收尾

完整SHA不等于编辑上下文；收尾保留read_file+Patch AUTO，原失败重读/测试/Review/UNKNOWN门禁不变，fragment v2。
详见[实现与验证](../changes/swebench-adapter-verified-25-pilot.md#v38保留定点读取及当前目录边界)。

### Process Profile可选tmpfs容量

`ProductProcessProfile.tmpfs_bytes`（64MiB～8GiB，须小于`memory_bytes`）显式设定容器`/tmp`的tmpfs容量；仍为
`noexec,nosuid,nodev`并计入内存上限。未配置时字段不序列化、沿用64MiB，旧Profile摘要不变。

### Process Profile可选容器工作区路径

`ProductProcessProfile.workspace_path`把工作区只读挂载到镜像约定的源码路径（如SWE-bench实例镜像以可编辑安装
指向的`/testbed`），并作为命令起始目录；工具描述向模型公开该路径。路径须为规范绝对路径，不能是`/`或位于
`/tmp`、`/harnessix`、`/proc`、`/sys`、`/dev`之下。未配置时不序列化、仍挂载到`/workspace`，旧Profile与容器
Sandbox Profile摘要不变；配置后路径进入两级摘要，变化需新计划与审批。

### 显式在线端点探测

[`endpoint_probe.py`](../../src/harnessix/product_config/endpoint_probe.py)的`probe_chat_endpoint`只在
`harnessix code doctor --probe-model`时运行，启动预检仍离线：先请求`/models`确认活动Profile的模型存在，
再发一次带单个数组参数工具的补全（按思考协议关闭思考），检查是否发起工具调用、参数是否为合法JSON且数组未被
编码成字符串（后者报告warning，提示开启`normalize_tool_arguments`）。探测与模型请求走同一路由：只经Provider配置的
`proxy_url`或`HTTPS_PROXY`等环境变量（`models/proxy.py`），不读取系统代理设置，避免探测通过而任务连不上；只有SOCKS代理时给出警告；API Key只放请求头，
结果不含密钥；任一项failed时doctor退出码为2。响应不是预期形状（模型列表不是对象、`data`为null、
`id`不可哈希、补全回复的`message`为null或整个回复不是对象）时，该步记为failed、详情为异常类型名，
不再以异常退出（0.10.0b64起；此前`AttributeError`/`TypeError`没有被捕获）。验证见
[`test_endpoint_probe.py`](../../tests/product_config/test_endpoint_probe.py)。

### Process Profile快照工作区与环境预设

`ProductProcessProfile.workspace_mode="snapshot"`让每次命令在工作区的一次性可写副本中运行：执行身份确定后、
启动前，宿主在`<state_root>/workspace-snapshots/<process_id>`以写时复制（XFS/Btrfs reflink、APFS clonefile，
否则普通复制）复制已校验的工作区，交给沙箱用户后可写挂载；容器清理时删除副本，同身份残留在下次启动前清除。
真实工作区只被读取，执行计划仍申请`read`权限，源码修改仍只经受管补丁。构建产物、测试二进制与工具缓存可以写在
副本里，命令结束即丢弃；副本本身可执行，因此快照模式的`/tmp`不再加`noexec`。宿主以root运行时副本`chown`给沙箱用户，否则只能放宽副本自身权限（父目录`0711`不可列举）。

`ProductProcessProfile.environment`是按名称排序的非Secret环境预设（最多32项、单行、不超过1KB），以`--env 名=值`
进入容器；不能覆盖受管网络代理、`HARNESSIX_*`、执行计划环境与Secret变量。两者默认值都不序列化，旧摘要不变；
工具描述向模型公开快照语义与预设变量名。

### 复现草稿目录

[`coding_scratch`](../../src/harnessix/product_config/coding_scratch.py)只保留草稿命名约定（`test_harnessix_scratch*.py`文件或
任意深度的`harnessix_scratch/`目录），目前仅供[候选交叉检查](candidates.md)叠加另一候选的草稿文件。编码工作流视图的草稿开关
（`scratch_reproduction`）和SWE-bench补丁收集对草稿的排除已随旧本地SWE-bench路径于2026-11-10删除。


## 当前增量：工作流门禁说明（`explain_tool_gates`，默认关闭）

[`CodingWorkflowToolView(explain_tool_gates=True)`](../../src/harnessix/product_config/coding_tool_view.py)在三种受限阶段给出原因：
测试失败后Patch因改动文件未重读而隐藏（列出待重读路径）、失败Patch后强制重读、目录为空（应以文本给出最终答复）。
关闭时说明被清空，选择结果与此前逐字一致；开启只附加说明，可执行集合不变。

## 当前增量：测试超时判定（`test_timeouts_are_failures`，默认关闭）

[`coding_test_outcomes`](../../src/harnessix/product_config/coding_test_outcomes.py)提供工作流视图与SWE-bench证据共用的判定投影：
公开测试Profile的`process_timeout`（被测代码或测试挂起）按确定的代码级测试失败处理，进入诊断与修复；模型可见结果不变。
启动失败、宿主丢失、取消等其他非零状态仍属基础设施故障。

## 当前增量：失败Patch后保留读取（`keep_reads_after_failed_patch`，默认关闭）

最近一次Patch失败、且当前选择只强制Patch时，视图改为`{Patch, read_file}`（仍为`required`、不再强制Patch）并给出原因说明：
参数错误、SHA不符或锚点缺失常需重读目标文件。首次修改前的截止强制与其他阶段不变；读取为只读，不放宽任何执行门禁。

## 当前增量：收尾前自我校验（`self_verification`，默认关闭）

首次以可交付改动收尾（恰一次成功的`git_review`、显示改动）时，视图重新开放一轮：调查、修改与测试工具（auto，可直接总结收尾），
说明要求对照问题与diff列出应满足的行为（含边界与输出/错误格式），扩充复现草稿并连同改动模块的既有测试文件一起运行，失败则修复。
新改动照常经过测试与Review门禁；第二次Review后关闭，不形成循环。依赖工具门禁说明（`explain_tool_gates`）传达要求。

## 当前增量：修复循环上限（`bounded_repair_cycles`，默认关闭）

原流程中公开测试代码级失败后只开放调查、测试与修改，永远无法进入Review：剩余失败若早已存在或断言了问题要求改变的旧行为，
模型只能反复“修改→测试失败”直至Token预算耗尽。开启后，最近连续4次验证均为代码级失败（且最近一次晚于最近成功Patch）时，
诊断选择额外开放`git_review`并说明：先对照问题判断剩余失败是否与本改动无关，若diff已实现问题则Review收尾，否则继续修复。
该Review之后目录关闭（自我校验开启时仍照常开放一轮校验）；一次成功验证即清零计数。修改后强制测试的请求附带说明，
指出此时只能调用该Profile。依赖工具门禁说明（`explain_tool_gates`）；关闭时选择结果逐字不变。

## 当前增量：空改动重新开放说明（`explain_clean_review`，默认关闭）

`reopen_after_clean_review`在Review显示无可交付改动时重新开放调查与修改，但原先不附说明：后续Patch恢复了原代码时，
模型不知修复已被撤销，会反复调用已关闭的Review工具并宣称完成，最终交付空补丁。开启后，重新开放的选择附带说明：
工作区已等于原始代码、提交将为空，需重读目标文件、重新应用修复并测试；Review工具在新Patch之前保持关闭。
依赖`reopen_after_clean_review`与`explain_tool_gates`；关闭时选择结果逐字不变。

## 当前增量：Profile参数错误可恢复与修复循环硬上限（默认关闭）

- `profile_argument_errors_recoverable`：参数校验拒绝的Profile调用（如把`--tb=short`当作选择器）从未运行，
  [`without_rejected_profile_arguments`](../../src/harnessix/product_config/coding_test_outcomes.py)把它连同结果移出工作流
  与证据投影：视图按“尚未测试”继续（不再因非代码失败关闭目录），SWE-bench证据不记为公开测试不可用；模型可见结果不变。
- `force_review_after_repairs`（需`bounded_repair_cycles`）：连续8次验证失败后只开放并强制`git_review`收尾；
  第4～7次仍为开放Review＋可继续修复。

## 当前增量：自我校验检查同类实现（`sibling_scope_check`，默认关闭）

依赖`self_verification`：校验轮说明另要求搜索同一行为的其他实现（同类/子类、其他后端或打印器、重复辅助函数）并一致修复。
依据为新鲜集未解决项中“公开测试通过但修复范围不全”（参考修复同时改动模型未改的同类实现）的通用类别。

## 已删除：复现提示与复现门禁

复现门禁（`require_failing_reproduction`）、复现草稿开关（`scratch_reproduction`）和
`build_product_agent_context(reproduction_guidance=...)`的复现提示只由已删除的本地SWE-bench配置开启，产品从未默认启用，
已于2026-11-10随该路径删除；`CodingWorkflowToolView`不再实现`admit_call`，Runtime按普通视图处理。
历史设计见[SWE-bench历史变更设计](../changes/swebench-adapter-verified-25-pilot.md)，删除范围见[删除记录](../changes/remove-legacy-swebench-path.md)。

## 当前增量：Provider思考协议与Profile思考模式（已求证端点默认开启）

产品默认采用SWE-bench v40验证的思考方式：Provider声明`thinking_protocol`后，Profile默认`tool_steps`——只在提供工具的请求开启思考，
压缩摘要与收尾回复（无工具、输出预算小）不思考，避免推理耗尽输出而无正文。[运行时装配](../../src/harnessix/product_config/runtime.py)
据此为OpenAI-compatible Provider显式发送开关（百炼DeepSeek默认开启思考，关闭也须显式`false`）、选择`thinking_type`格式并传递
`omit_tool_choice`。[配置向导](../../src/harnessix/product_config/wizard.py)的`thinking_preset`只对已求证端点与模型族预设，其余端点
保持不发送思考参数；预设Profile带v40实测的传输上限。验证见[思考配置测试](../../tests/product_config/test_thinking_config.py)。

回环地址端点（同机vLLM自托管）预设`vllm_chat_template`，并开启`stable_prompt_prefix`与`pricing=free`；
`normalize_tool_arguments`对所有端点预设开启（Beta实测云端同族模型在两轮25次参数拒绝里有9次是把`files`写成JSON字符串）。`stable_prompt_prefix`映射为Model层`prompt_cache=stable_tail`：未开启时逐请求说明作为system消息插在开头，
Qwen系模板以“System message must be at the beginning”拒绝，且开头每步变化使自动前缀缓存无法命中。其余端点行为不变。
