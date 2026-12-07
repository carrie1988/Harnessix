---
doc_type: module-design
status: current
version: 184
code_revision: 829fb0dcbd03f87f0349fd76227b4f5e0912c442
owners:
  - core
modules:
  - product_config
related_adrs:
  - docs/adr/0203-product-config-splits-into-four-packages.md
  - docs/adr/0201-provider-kinds-are-registered-only-in-the-models-package.md
  - docs/adr/0202-kernel-facade-delegates-to-lifecycle-collaborators.md
  - docs/adr/0200-beta-drops-old-data-compatibility.md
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
  - tests/governance/test_provider_kind_registry.py
  - tests/product_config/test_git_decision_link_sources.py
  - tests/product_config/test_git_fresh_owner_reader.py
  - tests/trusted_actions/test_runtime_owner_observer.py
  - tests/product_config/test_git_delivery_core_store.py
  - tests/product_config/test_action_contracts.py
  - tests/product_config/test_action_config_runtime.py
  - tests/product_config/test_contracts_and_codec.py
  - tests/product_config/test_config_store.py
  - tests/product_config/test_product_contracts.py
  - tests/product_config/test_wizard.py
  - tests/product_config/test_provider_credentials.py
  - tests/integration/test_product_process_profile.py
  - tests/evals/test_task_pack_execution.py
  - tests/integration/test_task_pack_execution.py
  - tests/product_config/test_schemas.py
  - tests/product_ui/test_cli.py
  - tests/product_config/test_zero_config.py
  - tests/product_config/test_reasoning_transport_limits.py
  - tests/product_config/test_activation_precondition.py
  - tests/product_ui/test_configure_vendors.py
  - tests/product_config/test_private_directory.py
  - tests/product_config/test_bailian_workspace_endpoint.py
  - tests/product_config/test_endpoint_probe.py
  - tests/product_config/test_private_json_concurrency.py
  - tests/product_config/test_read_time_limit.py
  - tests/product_config/test_thinking_config.py
supersedes: []
---

# Product Config模块设计

> **范围说明**：原`harnessix.product_config`包按职责拆成四个包，依赖方向只有
> `product_runtime → product_actions → product_state → product_config`
> （[ADR 0203](../adr/0203-product-config-splits-into-four-packages.md)，
> [变更设计](../changes/refactor-product-config-split.md)）。本文只是`product_config`包的事实源：配置合同、编解码、
> 存储与向导。状态目录的锁、密钥、备份与恢复见[Product State模块设计](product-state.md)；Action的装配与执行见
> [Product Actions模块设计](product-actions.md)；预检、Provider装配、Agent上下文与stdio服务见
> [Product Runtime模块设计](product-runtime.md)。
>
> 第2～5节与第23节之后的跨包章节（失败语义、并发、安全矩阵、可观测性、性能、平台、测试、限制、部署、调试、取舍、
> 演进）是拆包之前按整个产品控制面编写的，仍保留在本文；其中涉及Profile选择、离线诊断、Provider与Fallback、
> 启动事务、命令行的条目，实现位于`product_runtime`，细节以Product Runtime模块设计为准。文中的“Product Runtime”
> “Runtime”指`product_runtime/provider_bundle.py`（拆包前是本包里名为`runtime`的模块）。

## 当前增量：跳过单个MCP工具的原因与会话提示（ADR 0127第3版）

- [`mcp_status.py`](../../src/harnessix/product_config/mcp_status.py)的`mcp_problem_text`：`mcp_tool_schema_invalid`
  改为说明单个工具“参数格式的定义没有通过安全检查”（此前是整个Server没有启用），新增
  `mcp_tool_definition_invalid`“工具定义不合规（太大，或说明、标注等字段不合规）”。这两个码现在只出现在握手结果的
  `skipped_mcp_tools`里，由终端界面的F1帮助逐个显示。
- 新增`MCP_SESSION_NOTICE_HINT`“启动失败或有工具被跳过时，界面底部会提示，按 F1 看原因”：`doctor`的已信任行与
  `harnessix mcp list`共用。两个命令仍不启动Server，能不能连上、有没有工具被跳过要到会话开始时才知道。

## 当前增量：MCP Server继承语言、临时目录与代理变量（ADR 0127第2版）

- [`mcp_config.resolve_mcp_server`](../../src/harnessix/product_config/mcp_config.py)给Server的环境取用户环境里的
  `_INHERITED_VARIABLES`（`LANG`、`LANGUAGE`、`LC_ALL`、`LC_CTYPE`、`TMPDIR`与`_PROXY_VARIABLES`里大小写两种写法的
  `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY`），再叠上配置声明的变量，同名时以声明的为准。按环境里实际的
  键名匹配：Windows的`os.environ`只给出大写的键，不会同时传大小写两份。
- 继承的变量不进信任指纹，换终端语言或代理不需要重新信任；含`@`的代理地址（带用户名或密码）并入`secret_values`，
  从工具结果里抹去。此前ADR 0127第3条写了继承语言与临时目录变量，实现里没有传；代理变量是2026-12-06用户
  决定（拍板4）新增的。

## 当前增量：配置按字面生效，运行时不再升级旧向导的默认值（Beta不兼容旧数据）

- 负责人2026-11-30决定：删除`default_thinking.with_default_thinking_effort`（ADR 0146第2版的运行时补齐）与
  `reasoning_models.effective_timeouts`（0.10.0b9的等待时间放宽）。`provider_bundle._connection_fields`与
  `provider_bundle._chat_completions_fields`（ADR 0201之前是`runtime._openai_chat_provider`）原样使用Profile的
  思考协议、思考强度、`io_timeout_seconds`与`timeout_seconds`。
- 后果：旧向导写下、没有思考强度的配置不再自动按`medium`发送；没有思考协议的配置（包括
  `harnessix code configure --thinking-protocol none`写出的配置）不发送任何思考参数，此前会被改成`dashscope_enable_thinking`
  加`medium`；默认思考模型上恰为30秒/120秒的等待时间不再被放宽到180秒/900秒。当前向导写出的配置不受影响。
  旧配置的用户重新运行`harnessix code configure`即可。
- `reasoning_models.reasons_by_default`保留，只供向导决定是否写入思考型传输限额。回归见
  `tests/product_runtime/test_literal_thinking_config.py`与`test_reasoning_transport_limits.py`。

## 当前增量：删除配置v1与`harnessix config migrate`（Beta不兼容旧数据）

- 负责人2026-11-30决定Beta阶段不兼容旧数据。v1配置从未由任何发布版本写出（v1与v2在同一提交引入，早于首个公开版本），
  所以删除`migration.py`、`ProductConfigV1`、`LegacyProviderDefinition`、`ConfigMigrationReceipt`、`build_migration_receipt`、
  `SQLiteProductConfigStore.record_migration`、`decode_product_config_bytes`/`load_product_config`的`allow_legacy`参数，
  以及`harnessix config migrate`子命令和两份Schema（`product-config-v1`、`config-migration-receipt-v1`）。
- 解码器只接受`harnessix.product-config/v2`。与ADR 0200的旧数据提示合入后，v1与产品配置的其他版本在预检、
  `config diagnose`和Server重载时都报`product_config_version_unsupported`，提示运行`harnessix code configure`重新生成
  （预检修复动作`regenerate_config`）；`_is_unsupported_config_version`不再有`allow_legacy`参数。缺少`spec_version`
  或是其他前缀时仍报`product_config_invalid`。两种情况都不改写文件。
- 配置审计事件的`migrated`取值与`migration_receipt_sha256`字段保留：它们进入每个事件的`digest`，删除会让现有
  `product-config.db`的审计链校验失败。当前版本只写`loaded`与`activated`，字段恒为None。
- 变更设计见[Beta删除兼容代码（第一批）](../changes/beta-compat-removal-batch-q.md)。

## 当前增量：`config`与`state`的JSON输出在管道里只写ASCII

- `product_runtime.cli`（`config diagnose`）与`state_backup_cli`经`cli_json.print_json`打印结果与错误：输出流不是终端时只写ASCII，与`exec`、`data`相同（见Product UI模块）。

## 当前增量：私有记录的“读出→修改→写回”跨进程串行（Beta Issue #15）

- [`private_json.serialized_update`](../../src/harnessix/product_config/private_json.py)在同目录的`<文件名>.lock`上取得跨平台独占锁（复用`domain/file_lock`，Windows `msvcrt.locking`、POSIX `flock`；最多等10秒，取不到时抛`PrivateJsonBusy`），用完显式放开再关闭（新增`release_exclusive_file_lock`：Windows说明关闭描述符后的放开时间不定）。工作区信任、命令免询问规则（保存与`approvals --remove`）、MCP信任的读改写都放进去。此前几个进程同时写，后写的覆盖先写的：0.10.0b32上4个进程同时写只剩1条，三个平台相同。
- `write_private_json`在Windows上替换被拒绝（`PermissionError`，目标正被其他进程读取）时重试至多2秒；POSIX的rename不受读者影响，那里的`PermissionError`照旧立即报出。
- 回归见`tests/product_config/test_private_json_concurrency.py`。

## 历史增量：旧配置在核实过档位的模型上运行时按中档思考（ADR 0146第2版，2026-11-30已删除）

- 曾由`default_thinking.with_default_thinking_effort`在创建OpenAI Chat适配器前给没有强度的旧配置补上预设协议与`medium`；
  2026-11-30起配置按字面生效，见本文开头“配置按字面生效”一节。启动提示（`product_ui/config_hints.py`）此前已删除，没有恢复。

## 当前增量：PowerShell命令带出原生程序的真实退出码

- PowerShell以`-Command`运行时，退出码只看最后一条语句成功与否，原生程序退出2、42都报成1（Beta Issue #12，PowerShell 7.6.9与5.1实测）。[`native_shells.shell_command_text`](../../src/harnessix/product_config/native_shells.py)在命令之后另起一行补上`POWERSHELL_EXIT_TRAILER`：`if (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE } exit 1 }`；`native_process._process_spec`拼参数时调用它（只改这一行，文件行数不变），其他Shell原样。
- 审批显示与执行计划绑定的仍是用户命令本身；补上的一段只出现在交给PowerShell的参数里。
- 边界：先有原生程序非零退出、最后一条cmdlet又出错时，报那个原生退出码而不是1；用户命令自己`exit`时这一段不执行。
- 回归见`tests/product_actions/test_windows_host_command.py`：真实PowerShell上的退出码矩阵（Windows上用系统PowerShell，其他平台有`pwsh`或设置`HARNESSIX_TEST_PWSH`时运行）。

## 当前增量：百炼北京的业务空间专属域名按共享域名核对

- [`vendors.endpoint_host`](../../src/harnessix/product_config/vendors.py)：按端点核对的各表用的主机名。`{WorkspaceId}.cn-beijing.maas.aliyuncs.com`（阿里云文档2026-11-13核对，只认一段业务空间标识）归到`dashscope.aliyuncs.com`，其余原样。
- 使用它的地方：`wizard.known_context_window`、`wizard.thinking_preset`、`wizard.effort_tiers_verified`、`reasoning_models.reasons_by_default`（等待时间）与界面的`cost_estimate.list_price_for`。此前专属域名一律按未知端点处理：没有单价、没有窗口、不预设思考（服务端默认最强档）、读取超时30秒（Beta Issue #6）。其他地域不归并。
- 回归见`tests/product_config/test_bailian_workspace_endpoint.py`。

## 当前增量：状态目录缺失的各级父目录都按0700创建

- **现象。** 还没有运行过`harnessix code configure`就先用`harnessix exec --config <别处>`，`~/.harnessix`与`~/.harnessix/workspaces`被建成755，之后`configure`以“配置目录的权限是 755，需要 700”拒绝。
- **原因。** POSIX上`Path.mkdir(mode=0o700, parents=True)`只把权限用在最后一级，缺失的父目录按umask创建。服务端启动时[`state_owner._state_address`](../../src/harnessix/product_state/state_owner/owner.py)准备状态目录的上一级，是先用`exec`的用户第一次创建`~/.harnessix`的地方。Windows分支原本就逐级创建私有目录（`prepare_state_parent`）。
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

## 当前增量：Windows命令运行前补上`ProgramFiles(x86)`（0.10.0b14）

- 用户决定（2026-11-11，方案A）：执行计划的环境变量名合同不允许括号且已冻结，`ProgramFiles(x86)`不能随环境继承（0.10.0b13起不再继承）。[`native_shells.POWERSHELL_ARGUMENTS`](../../src/harnessix/product_config/native_shells.py)的固定前缀在设置UTF-8输出之后增加一句`${env:ProgramFiles(x86)}=[Environment]::GetFolderPath('ProgramFilesX86');`，由PowerShell向系统查询该目录并在命令运行前补上，不依赖继承的环境。合同与Schema不变。0.10.0b13及更早版本写下的旧参数自2026-11-30起不再被`fixed_shell`接受（Beta不兼容旧配置）：显式Action配置报`product_action_config_invalid`，状态库里的旧零配置快照报`product_action_config_store_corrupt`。Windows实机用真实PowerShell命令验证读到的值与系统一致。

## 当前增量：服务商菜单与智谱端点（0.10.0b11）

- **服务商菜单**：[`vendors.py`](../../src/harnessix/product_config/vendors.py)登记配置向导列出的国内服务商——DeepSeek官方、阿里云百炼、智谱——的接口地址、API Key变量名（`DEEPSEEK_API_KEY`、`DASHSCOPE_API_KEY`、`ZAI_API_KEY`，与各家官方文档一致）和推荐模型，每家第一个是默认（便宜且够日常编码）。它只决定“列什么”，上下文窗口、思考方式、等待时间与牌价不在此重复，由下列按端点核对的表决定；测试保证菜单里每个型号都有核对过的价格和窗口。
- **智谱端点**（官方文档核对于2026-11-10）：OpenAI兼容地址`https://open.bigmodel.cn/api/paas/v4`；GLM-5.3系列上下文100万Token，强制思考、不能关闭，因此不声明思考协议，按[`reasoning_models.reasons_by_default`](../../src/harnessix/product_config/reasoning_models.py)使用思考型传输限额；`tool_choice`“默认且仅支持auto”，[`wizard.auto_tool_choice_only`](../../src/harnessix/product_config/wizard.py)使向导写入`omit_tool_choice`；请求只认`max_tokens`，向导对该端点写入`output_token_parameter=max_tokens`。
- `wizard.current_config_digest`读出现有配置的摘要，交互向导询问替换时与原有的替换提示共用。

## 历史增量：旧配置自动使用思考型等待时间（0.10.0b9，2026-11-30已删除）

- 曾由`reasoning_models.effective_timeouts`在构造Provider时把默认思考模型上恰为30秒/120秒的旧默认值按180秒/900秒使用；
  2026-11-30起等待时间按配置字面生效（用户显式写30秒/120秒时此前也会被改掉）。[`reasons_by_default`](../../src/harnessix/product_config/reasoning_models.py)
  仍在同一模块，只供向导使用。

## 当前增量：默认思考模型的传输限额与改配置后的切换（0.10.0b8）

- **传输限额**：百炼qwen3.8系列在服务端默认思考（2026-11-10实测flash与max都推送`reasoning_content`），产品写文件工具`apply_patch_batch`的参数又是整段生成完才一次发出；代码较长时，流中静默常超过默认30秒空闲读取，被当成`provider_transport`断线。用户在macOS上让Agent写带完整注释的拓扑排序，两次都在写文件那一步失败；同一任务探针记录到13～27秒的静默。[`wizard.reasons_by_default`](../../src/harnessix/product_config/wizard.py)对这类模型套用已有的思考型传输限额（空闲读取180秒、单请求900秒、输出32768），只改限额，不声明思考协议、不改请求参数。其他云端模型仍用原默认值。已有配置需要重新运行`configure`才会更新。
- **改配置后的切换**：Agent Server按CAS切换工作区的活动配置（ADR 0075第2.5节），产品入口此前从不提供旧指针，用户用`configure`换了模型后，用过的工作区每次启动都以`product_config_conflict`退出（界面只显示server_closed）。[`product_ui/activation.py`](../../src/harnessix/product_ui/activation.py)在启动前只读当前活动指针并作为前提交出，`harnessix code`、`exec`和`data`共用；用户显式给出前提时不变，全新工作区不加前提。读取与切换之间若有其他进程改动，Server仍按CAS拒绝。

## 显式在线端点探测

[`endpoint_probe.py`](../../src/harnessix/product_config/endpoint_probe.py)的`probe_chat_endpoint`只在
`harnessix code doctor --probe-model`时运行，启动预检仍离线：先请求`/models`确认活动Profile的模型存在，
再发一次带单个数组参数工具的补全（按思考协议关闭思考），检查是否发起工具调用、参数是否为合法JSON且数组未被
编码成字符串（后者报告warning，提示开启`normalize_tool_arguments`）。探测与模型请求走同一路由：只经Provider配置的
`proxy_url`或`HTTPS_PROXY`等环境变量（`models/proxy.py`），不读取系统代理设置，避免探测通过而任务连不上；只有SOCKS代理时给出警告；API Key只放请求头，
结果不含密钥；任一项failed时doctor退出码为2。响应不是预期形状（模型列表不是对象、`data`为null、
`id`不可哈希、补全回复的`message`为null或整个回复不是对象）时，该步记为failed、详情为异常类型名，
不再以异常退出（0.10.0b64起；此前`AttributeError`/`TypeError`没有被捕获）。验证见
[`test_endpoint_probe.py`](../../tests/product_config/test_endpoint_probe.py)。

## 当前增量：Provider思考协议与Profile思考模式（已求证端点默认开启）

产品默认采用SWE-bench v40验证的思考方式：Provider声明`thinking_protocol`后，Profile默认`tool_steps`——只在提供工具的请求开启思考，
压缩摘要与收尾回复（无工具、输出预算小）不思考，避免推理耗尽输出而无正文。[运行时装配](../../src/harnessix/product_runtime/provider_bundle.py)
据此为OpenAI-compatible Provider显式发送开关（百炼DeepSeek默认开启思考，关闭也须显式`false`）、选择`thinking_type`格式并传递
`omit_tool_choice`。[配置向导](../../src/harnessix/product_config/wizard.py)的`thinking_preset`只对已求证端点与模型族预设，其余端点
保持不发送思考参数；预设Profile带v40实测的传输上限。验证见[思考配置测试](../../tests/product_config/test_thinking_config.py)。

回环地址端点（同机vLLM自托管）预设`vllm_chat_template`，并开启`stable_prompt_prefix`与`pricing=free`；
`normalize_tool_arguments`对所有端点预设开启（Beta实测云端同族模型在两轮25次参数拒绝里有9次是把`files`写成JSON字符串）。`stable_prompt_prefix`映射为Model层`prompt_cache=stable_tail`：未开启时逐请求说明作为system消息插在开头，
Qwen系模板以“System message must be at the beginning”拒绝，且开头每步变化使自动前缀缓存无法命中。其余端点行为不变。

## 1. 模块摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/product_config`](../../src/harnessix/product_config/) |
| 当前职责 | 定义Provider、Profile、Secret引用、配置快照、Profile选择、诊断与预检事实的版本化合同；严格加载产品配置（v2）与独立Action配置（v1）；从非敏感草案原子创建或CAS替换配置文件；在`product-config.db`里持久化双配置快照、原子活动指针、配置与Fallback事件Hash链、Action恢复扫描与启动恢复报告；配置向导的服务商菜单、思考预设与显式在线端点探测；用户级MCP配置、信任记录与状态汇总；本机命令允许的Shell与零配置命令工具；私有目录、私有JSON与命令行JSON输出 |
| 非职责 | 不选择Profile、不解析Secret、不构造Provider与Fallback、不做启动预检、不启动stdio服务（见[Product Runtime](product-runtime.md)）；不装配、不执行Action（见[Product Actions](product-actions.md)）；不负责状态目录的锁、密钥、备份与恢复（见[Product State](product-state.md)）；不执行Agent Loop或替代Router审批权威；不保存Secret值；不实现配置热加载、远端配置中心、Keychain/KMS、模型目录发现、价格治理或通用依赖注入容器 |
| 上游调用者 | `product_state`、`product_actions`、`product_runtime`、`product_ui`、`exec_cli`，以及评测集成、自定义产品组合根和测试宿主 |
| 下游依赖 | `domain`、`models`（Provider端点与代理的合同字段）、`execution`、`processes`、`sandbox`、`tools`、`trusted_actions`（恢复报告合同）、`workspace`（安全文件读取）、`sqlite_database`与`file_lock`；不导入另外三个产品包 |
| 正式输入 | 最大256 KiB的严格UTF-8 Product Config v2（其他版本一律拒绝）；独立Product Action Config v1可显式加载 |
| 持久化 | `product-config.db`保存无明文Product/Action Snapshot、双活动指针原子CAS、两条配置事件Hash链、Fallback事件链、Action恢复扫描及启动恢复报告 |
| 平台 | 配置、Configure和Doctor跨平台；macOS/Linux使用POSIX安全端口，Windows使用原生Handle读取 |
| 公共导出 | 包根导出数据合同以及`build_product_config`、`write_product_config`；Codec与Store需从具体模块导入。`ProductPreflightRequest`与`run_product_preflight`自ADR 0203起由`harnessix.product_runtime`导出，`ProductPreflightReport`、`ProductPreflightCheck`两个合同仍由本包导出 |
| 代码版本 | 固定Profile契约反馈`9723b58688890672ec17ffd8d37d78507ed81ece`；其他已验收基线见各专项材料 |
| 当前完成度 | 0.9.1d、0.9.1e1～e5和f2c均已关闭；0.9.3c产品Action双层Owner、跨Store扫描、期限与只对账恢复已由CI 35691402329六实例验收关闭 |

本文是[`contracts.py`](../../src/harnessix/product_config/contracts.py)、
[`product_contracts.py`](../../src/harnessix/product_config/product_contracts.py)、
[`codec.py`](../../src/harnessix/product_config/codec.py)、
[`store.py`](../../src/harnessix/product_config/store.py)、
[`wizard.py`](../../src/harnessix/product_config/wizard.py)、
[`action_contracts.py`](../../src/harnessix/product_config/action_contracts.py)、
[`action_codec.py`](../../src/harnessix/product_config/action_codec.py)和
[`action_store.py`](../../src/harnessix/product_config/action_store.py)的当前事实源。决策理由见
[ADR 0075](../adr/0075-provider-profile-secret-and-safe-fallback.md)，历史研究证据见
[Provider、Profile、配置与安全Fallback源码研究](../research/provider-profile-config-and-safe-fallback.md)。
“正式Coding Context装配”（原第1.1节）已移到[Product Runtime模块设计](product-runtime.md)第13节。

## 2. 需求背景

Model Adapter只能解决“如何向一个已知端点发请求”，不能独立回答生产产品中的以下问题：

1. 本次进程究竟使用哪个Provider、精确模型和请求资源边界；
2. 用户选择的Profile是否属于已经加载的配置，Fallback链是否被伪造或重排；
3. API Key如何在不进入配置、Session、审计和错误正文的前提下交给SDK；
4. 配置文件被替换、软链接、硬链接或并发改写时应继续启动还是失败关闭；
5. 多个进程同时激活配置时，如何避免丢失同一配置内的Profile切换；
6. Provider失败后何时可以自动切换，何时继续切换会造成重复文本、重复Tool Call或错误计费；
7. 启动失败时如何保证不会发布活动配置或开放一个内部未就绪的stdio Server；
8. 运维如何区分源文件字节变化、配置语义变化、活动选择变化和运行时Fallback事实。

Product Config以一个独立控制面回答这些问题。它不接管Model Adapter、Agent Runtime或App Server，
而是在产品启动边界把它们装配为一个可验证、可审计、失败关闭的运行实例。

## 3. 设计目标、非目标与术语

### 3.1 当前设计目标

1. 配置合同严格、冻结、可生成JSON Schema，未知字段与类型隐式转换失败关闭；
2. 原始文件字节身份与规范领域语义身份分离，分别服务文件变化检测和运行时绑定；
3. Provider、Profile和Secret Source具有稳定标识、确定排序和完整引用校验；
4. Fallback图无环、无重复展开且受Profile数和全局尝试账本上限约束；
5. Profile选择形成带摘要的不可变证据，诊断和构造前重新与Snapshot核对；
6. 配置只保存Secret名称、声明版本和受信环境变量定位，不保存值；
7. 启动前离线检查能力、依赖、Secret版本和API Key格式，不发送模型请求；
8. Provider候选全有或全无构造，失败与关闭均尽力回收所有已创建Client；
9. 自动Fallback只发生在零响应暴露、失败可重试且审计已提交的边界；
10. 配置加载、激活和Fallback形成可重放、可校验的持久事实；
11. 默认产品启动在所有组件进入托管生命周期后才CAS激活并开放stdio；
12. 稳定Kernel错误不包含底层异常和Secret，CLI意外错误统一脱敏；
13. 配置、状态目录与模型可操作Workspace保持隔离。
14. Product与Action配置保持独立Schema，但活动指针必须在同一事务中切换；
15. Doctor只读证明Action能力，不创建State Root、Process Lease或业务命令；
16. 启动必须先按上一活动Action配置结算在途Route，再发布候选目录；
17. `running/reconciling/unknown`恢复只调用Reconcile，不自动重放效果。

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
| Source SHA256 | 配置文件原始字节SHA256；空白和键顺序变化也会改变，用于发现读取期间与预检之后的文件变化 |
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
| Schema | 全部版本化提交产物与运行时逐字比较 | CLI/外部工具可用 | Schema兼容自动评估 |
| 安全读取 | 复用`SecureWorkspaceReader`并增加POSIX私有文件检查 | 是 | 非POSIX所有者/ACL等价私有证明 |
| Profile选择 | 绑定完整候选链和摘要 | 是 | 模糊模型查找、能力自动降级 |
| 离线诊断 | 合同、能力、依赖、Secret版本、Key格式 | 启动前执行 | DNS、认证、模型存在性和价格探测 |
| Secret | Environment Source、精确声明版本、可变副本清零 | 是 | Keychain/KMS和真实版本证明 |
| Provider Factory | OpenAI-compatible与Anthropic | 是 | 动态Provider插件 |
| Fallback | 零暴露、三类失败、先审计后切换 | 是 | 熔断、健康评分、跨进程路由 |
| 配置Store | Snapshot、active CAS、双Hash链 | 是 | 容量/保留策略、签名、备份编排 |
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

**拆包后的归属（ADR 0203）：** 图中的Strict Codec、`SQLiteProductConfigStore`与私有配置文件的读写在本包；
“Product Config Runtime”（Profile选择、离线诊断、Provider与Fallback）、`run_product_stdio`与`config`/`agent-server`
命令行在`product_runtime`；图中的Migration已随`harnessix config migrate`于2026-11-30删除。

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
- 事件链损坏后不得删除异常行并继续追加。

## 6. 包结构与推荐阅读顺序

原包按职责拆成四个包（[ADR 0203](../adr/0203-product-config-splits-into-four-packages.md)），包间依赖只有一个方向：
`product_runtime → product_actions → product_state → product_config`。

| 包 | 职责 | 模块设计 |
|---|---|---|
| [`product_config`](../../src/harnessix/product_config/) | 配置合同、编解码、存储、向导 | 本文 |
| [`product_state`](../../src/harnessix/product_state/) | 状态目录的独占锁、Session密钥、备份、恢复、旧数据预检 | [Product State](product-state.md) |
| [`product_actions`](../../src/harnessix/product_actions/) | 把命令、进程、补丁与扩展装配成Trusted Action并执行 | [Product Actions](product-actions.md) |
| [`product_runtime`](../../src/harnessix/product_runtime/) | 组合根：预检、Provider装配、Agent上下文与工具视图、stdio服务 | [Product Runtime](product-runtime.md) |

本包的模块都在包的顶层，没有子包。推荐阅读顺序：

| 顺序 | 文件 | 阅读目标 |
|---:|---|---|
| 1 | [`contracts.py`](../../src/harnessix/product_config/contracts.py) | v2、Snapshot、Selection、Diagnostic和两类Audit合同 |
| 2 | [`profile_options.py`](../../src/harnessix/product_config/profile_options.py)、[`runtime_options.py`](../../src/harnessix/product_config/runtime_options.py) | Profile的可选字段类型与思考强度的端点映射；宿主运行选项 |
| 3 | [`test_contracts_and_codec.py`](../../tests/product_config/test_contracts_and_codec.py) | 严格类型、排序、图、能力、路径与资源上限 |
| 4 | [`codec.py`](../../src/harnessix/product_config/codec.py) | JSON解码、私有文件检查、安全读取和双摘要构造 |
| 5 | [`store.py`](../../src/harnessix/product_config/store.py) | SQLite Schema、CAS、事务和Hash链校验 |
| 6 | [`test_config_store.py`](../../tests/product_config/test_config_store.py) | 活动指针CAS、Hash链篡改、权限与失败关闭 |
| 7 | [`product_contracts.py`](../../src/harnessix/product_config/product_contracts.py)、[`wizard.py`](../../src/harnessix/product_config/wizard.py) | 配置草案、写入收据与预检事实的合同；把非敏感草案构造成v2配置并以CAS原子提交 |
| 8 | [`vendors.py`](../../src/harnessix/product_config/vendors.py)、[`reasoning_models.py`](../../src/harnessix/product_config/reasoning_models.py)、[`endpoint_probe.py`](../../src/harnessix/product_config/endpoint_probe.py)、[`read_time_limit.py`](../../src/harnessix/product_config/read_time_limit.py) | 服务商菜单、服务端默认思考的模型名单、显式在线端点探测、工作区读取时限 |
| 9 | [`action_contracts.py`](../../src/harnessix/product_config/action_contracts.py)、[`action_codec.py`](../../src/harnessix/product_config/action_codec.py)、[`action_store.py`](../../src/harnessix/product_config/action_store.py) | Action配置与能力报告的合同、安全读取与快照、同一SQLite事务里的活动CAS与恢复报告 |
| 10 | [`native_shells.py`](../../src/harnessix/product_config/native_shells.py)、[`zero_config.py`](../../src/harnessix/product_config/zero_config.py) | 本机命令允许的Shell与固定参数；零配置时的默认命令工具 |
| 11 | [`mcp_config.py`](../../src/harnessix/product_config/mcp_config.py)、[`mcp_trust.py`](../../src/harnessix/product_config/mcp_trust.py)、[`mcp_status.py`](../../src/harnessix/product_config/mcp_status.py) | 用户级MCP配置与信任指纹、信任记录、每个Server能否启动的汇总 |
| 12 | [`private_directory.py`](../../src/harnessix/product_config/private_directory.py)、[`private_json.py`](../../src/harnessix/product_config/private_json.py)、[`cli_json.py`](../../src/harnessix/product_config/cli_json.py)、[`errors.py`](../../src/harnessix/product_config/errors.py) | 私有目录的逐级创建、私有JSON的串行读改写、命令行JSON输出、错误别名 |
| 13 | [`test_schemas.py`](../../tests/product_config/test_schemas.py) | 提交Schema和示例与运行时合同同步 |

## 7. 内部架构与责任分层

```mermaid
flowchart TB
    subgraph PC["product_config"]
        Contract["contracts / product_contracts 领域合同与跨字段不变量"]
        Codec["codec 有界解析与安全读取"]
        Store["store / action_store Snapshot、CAS与Hash链"]
        Wizard["wizard 草案到v2配置的原子写入"]
    end
    subgraph PR["product_runtime"]
        Runtime["provider_bundle Selection、Diagnose、Factory与Fallback"]
        Server["server 产品组合根"]
        CLI["cli 参数与进程退出合同"]
    end
    Codec --> Contract
    Store --> Contract
    Wizard --> Contract
    Wizard --> Codec
    Runtime --> Contract
    Runtime --> Store
    Server --> Codec
    Server --> Runtime
    Server --> Store
    CLI --> Codec
    CLI --> Runtime
    CLI --> Store
    CLI --> Server
```

`contracts`是稳定数据语义中心；`codec`只负责从字节建立合法对象；`store`保存不可变事实与当前指针；`wizard`把非敏感
草案写成配置文件。上半部分在本包；下半部分在`product_runtime`：`provider_bundle`（原`runtime`）只在合法Snapshot上
工作，`server`承担跨子系统生命周期事务，`cli`不复制领域规则，它们的设计见
[Product Runtime模块设计](product-runtime.md)。

### 7.1 配置的数据流：写入、加载、保存与激活

```mermaid
sequenceDiagram
    participant U as 配置向导
    participant W as wizard
    participant F as 配置文件
    participant C as codec
    participant S as store
    participant R as product_runtime
    U->>W: ConfigurationWriteRequest（只含Secret引用）
    W->>F: 规范v2字节，新建或按期望摘要替换
    W-->>U: ConfigurationWriteReceipt
    R->>C: load_product_config(path)
    C->>F: 私有文件检查与有界安全读取
    C-->>R: ProductConfigSnapshot（Source SHA与Config SHA）
    R->>S: save_snapshot（追加loaded事件）
    R->>S: activate(snapshot, profile, 期望的旧指针)
    alt 期望与库中一致
        S-->>R: ConfigAuditEvent（activated）
    else 不一致
        S--xR: product_config_conflict
    end
```

配置向导由`harnessix code configure`（`product_ui`）调用；`store`即`product-config.db`。写入见第33.5节（Writer事务），
解码见第14节，安全读取见第15节，快照保存见第18节，活动指针的比较并交换见第19节，事件Hash链见第20节。Profile选择、
离线诊断与何时调用`activate`由`product_runtime`决定，见[Product Runtime模块设计](product-runtime.md)的“产品启动事务”。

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
| `compaction` | 0～1 | `half_window`或`third_window`，默认`half_window`、不序列化；当前Profile链都声明`context_window_tokens`时选择压缩点（见[Product Runtime模块设计](product-runtime.md)的“正式Coding Context装配”），未声明窗口时不生效；向导不预设；Harbor评测组别不再覆盖它（ADR 0132），已登记的评测与产品差异只剩`completion_guard`、任务模板与每步输出上限 |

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

## 11. 其他配置版本

解码器只接受`harnessix.product-config/v2`。旧的v1合同、`allow_legacy`解码与`harnessix config migrate`已于
2026-11-30删除（Beta不兼容旧数据）：以`harnessix.product-config/`开头、但不是v2的`spec_version`（包括v1）报
`product_config_version_unsupported`，提示运行`harnessix code configure`重新生成（ADR 0200）；缺少`spec_version`或是其他
前缀时报`product_config_invalid`。两种情况都不解析其余字段、不改写文件。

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

Selection自身只验证基本结构和摘要；[`_verify_selection`](../../src/harnessix/product_runtime/provider_bundle.py)
还会从Snapshot重新构造期望Selection并逐字段比较，防止合法摘要包裹伪造链。

### 12.3 `ConfigurationDiagnosticReport`

报告绑定Config SHA、Selection SHA、首选Profile、生成时间和Report SHA。每项Check只包含：

- `scope`：`config|profile|provider|secret|dependency`；
- `subject_id`：受限标识；
- `code`：`config_...`稳定码；
- `status`：`passed|failed`。

Checks按`scope + subject_id + code`排序且唯一，`ready`必须等于所有Check均通过。报告不包含端点、环境变量值、
Secret正文、异常正文或SDK诊断字符串。

### 12.4 迁移收据（已删除）

`ConfigMigrationReceipt`随`config migrate`一起删除，只剩审计事件里的`migration_receipt_sha256`字段，见12.5。

### 12.5 `ConfigAuditEvent`

事件操作为`loaded|activated|migrated`。`activated`必须携带Profile；`migrated`必须携带迁移收据摘要；
旧活动配置摘要和旧Profile必须同时存在或同时为空。序号1必须没有前驱摘要，之后必须有前驱。
当前版本只写`loaded`与`activated`，`migration_receipt_sha256`恒为None；`migrated`与该字段只为保持事件格式和
`digest`不变而留在合同里（删除会让现有状态库的审计链校验失败）。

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
不是全部源文件字节版本的历史档案；要判断文件是否变化，必须用当前文件重新计算Source SHA。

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
    Version -- 产品配置的其他版本（含v1） --> Unsupported["product_config_version_unsupported"]
    Version -- 缺失或其他前缀 --> Invalid
```

结构计数同时遍历对象Key和值；过深、过多、非法UTF-8、JSON错误、重复键、Pydantic错误和缺失或无法识别的版本统一映射为
`product_config_invalid`，避免向外泄漏解析器细节。超过字节上限单独返回`product_config_size`；产品配置的其他版本单独返回
`product_config_version_unsupported`（只看版本标记）。

规范v2输出由[`canonical_product_config_bytes`](../../src/harnessix/product_config/codec.py)生成：
按Key排序、两空格缩进、UTF-8、不转义中文、拒绝NaN并以换行结束。配置向导按它写文件，加载时不强制要求；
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

## 16. SQLite持久模型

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

## 17. Store路径安全

构造Store前会检查：

1. 最终父目录存在时必须是非链接目录；不存在时以0700递归创建；
2. POSIX最终父目录必须由当前UID拥有且权限精确0700；不会自动收紧已有共享目录；
3. 数据库不存在时用`O_CREAT|O_EXCL`及可用的`O_NOFOLLOW`创建0600文件；
4. 数据库必须是普通文件、单硬链接；POSIX必须当前UID拥有且权限精确0600；
5. SQLite连接成功后再次将主数据库chmod为0600。

直接以包含符号链接祖先、但最终父目录本身不是链接的路径构造Store时，`_prepare_path`不会逐级拒绝祖先链接。
默认产品组合根先把状态根解析为真实路径，因此不经过该别名继续构造数据库；独立库调用仍应传入已规范化受信路径。
WAL/SHM侧文件由SQLite管理，当前实现没有逐次验证其权限、所有者和链接计数。

## 18. Snapshot保存事务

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

## 19. 活动Profile CAS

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

## 20. 配置与Fallback Hash链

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

## 21. v1到v2映射（已删除）

`migrate_v1`随`config migrate`于2026-11-30删除；见第11节。

## 22. 文件迁移事务（已删除）

配置文件迁移的锁、备份、原子替换与崩溃恢复随`migration.py`一起删除。配置文件只由配置向导写入
（`wizard.write_product_config`，见43.5.3）。

## 23. 主要失败语义与恢复动作

| 错误码/类别 | 触发点 | 自动重试 | 恢复动作 |
|---|---|---:|---|
| `product_config_size` | 原始文件超过256 KiB | 否 | 缩小配置，重新生成Source SHA |
| `product_config_invalid` | JSON、版本标记缺失或无法识别、类型或领域不变量失败 | 否 | 依据Schema修复并重新诊断 |
| `product_config_version_unsupported` | `spec_version`是产品配置的其他版本（含v1） | 否 | 运行`harnessix code configure`重新生成v2配置 |
| `product_config_permissions` | 配置文件身份或权限不安全 | 否 | 恢复私有普通单链接文件 |
| `product_config_changed` | 安全读取观察变化或启动期路径不可解析 | 否 | 停止写入者，重新加载 |
| `product_profile_not_found` | 显式Profile不存在或图无效 | 否 | 使用配置中精确Profile ID |
| `product_config_selection_mismatch` | Selection不属于Snapshot | 否 | 丢弃缓存Selection并从Snapshot重建 |
| `product_config_diagnostic_failed` | Server离线诊断未全部通过 | 否 | 运行`config diagnose`查看Check |
| `secret_unavailable` | Secret缺失、编码或Key格式失败 | 否 | 修复Source和值；不在日志粘贴Secret |
| `secret_version_changed` | 构造期返回版本与引用不同 | 否 | 更新受信Source或显式升级配置版本 |
| `product_provider_unavailable` | 候选为空或构造失败映射 | 否 | 修复依赖、Provider定义或Secret |
| `product_config_conflict` | active CAS不匹配 | 否 | 读取最新active pointer后重新决策 |
| `product_config_store_permissions` | DB路径不安全 | 否 | 建立当前用户私有0700目录和0600文件 |
| `product_config_store_version` | Store Schema版本未知 | 否 | 使用写入该Store的版本处理 |
| `product_config_store_corrupt` | Snapshot、active、事件正文/链/Head损坏 | 否 | 停机，从一致备份恢复并审计 |
| `product_config_fallback_invalid` | 决策不属于配置展开图 | 否 | 修复Bundle/Store绑定，不手工追加 |
| `product_state_overlap` | State与Workspace互相包含 | 否 | 移到Workspace外独立私有目录 |
| `product_tools_platform_unsupported` | 未知平台或原生读取端口不可用 | 否 | 使用已验证的POSIX/Windows宿主并检查系统能力 |
| Provider `ResponseFailed` | 模型流失败 | 条件式 | 仅满足Safe Fallback全部条件时切换 |

部分SQLite `OperationalError`、`DatabaseError`或关闭后`ProgrammingError`没有在Store公共方法统一映射为Kernel错误；
CLI会将其脱敏为内部错误，自定义库调用方可能直接观察SQLite异常类型。

## 24. 并发、幂等与一致性

| 场景 | 当前机制 | 一致性边界 |
|---|---|---|
| Snapshot重复保存 | Config SHA主键 + 领域Config比较 | 语义幂等；不同Source字节不另存 |
| 首次/切换激活 | `BEGIN IMMEDIATE` + 旧摘要/旧Profile CAS | 单SQLite文件内原子 |
| 相同目标重复激活 | 目标相同直接返回None | 幂等，不检查调用方旧期望 |
| 配置事件追加 | 事务内全链验证、追加、更新Head | 单Store串行；每次O(n)验证 |
| Fallback追加 | 事务内验证两条链和Snapshot图 | 切换前持久；同步阻塞调用线程 |
| 多个Server共享State | Config Store可串行，Agent Runtime Owner另行互斥 | 后启动者可能在Owner冲突前保存`loaded`，不会激活 |
| 环境Secret变化 | 每次`resolve`读取Mapping | 无值快照；声明版本由部署者负责同步 |

Store连接默认SQLite线程约束，未设计为跨线程共享。Product Server在单事件循环线程内使用；自定义宿主必须保证
连接所有权。

## 25. 安全控制矩阵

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

## 26. 可观测性与审计

### 26.1 已有事实

- Diagnostic Report：启动前一次性健康证据；
- Config Snapshot：运行配置语义与首次源字节身份；
- Config Audit Event：加载、激活顺序；
- Active Pointer：当前选择；
- Provider Fallback Decision：Thread/Turn/Step级零暴露切换事实；
- 稳定Kernel错误码：CLI和启动失败分类；
- Model Attempt/Usage事件：由Model/Session模块保存实际尝试与用量。

### 26.2 当前缺失

- 没有注入统一`Observer`或Trace Span；
- 没有配置加载、诊断、CAS、Fallback耗时指标；
- 没有Store锁等待、数据库大小、链长度、Fallback率或失败率指标；
- 没有活动配置查询API或受控审计导出接口；
- 没有链校验定时巡检和外部Head锚定；
- 没有SLO、告警阈值和诊断报告保留策略；
- 默认Product Server未把Product Config字段写入通用Runtime遥测。

运维工具不应直接导出SQLite `payload`作为日志。即使当前合同不含Secret，Provider ID、模型、端点引用、Thread ID和
时间仍是敏感运行元数据，应经过明确访问控制与最小化投影。

## 27. 性能与容量边界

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

## 28. 平台行为矩阵

| 能力 | macOS/Linux POSIX | Windows | 当前证据 |
|---|---|---|---|
| 严格JSON/合同/Schema | 支持 | 支持 | 平台CI与单元测试 |
| 配置安全读取 | 目录FD/no-follow + 私有UID/mode检查 | Windows安全Reader；无POSIXUID/mode观察 | Codec测试 |
| Config Store | 0700/0600/owner/nlink检查 | 普通文件/目录与链接检查，无ACL等价证明 | Store测试 |
| 离线诊断 | 支持 | 支持 | CLI测试 |
| Provider Factory/Fallback | 平台中立Python | 平台中立Python | Runtime测试 |
| 内置`agent-server` | 支持具有`O_NOFOLLOW`的POSIX | 启动前稳定拒绝 | Server测试 |
| 固定Workspace Service | 支持 | 进程内Service合同支持路径大小写等价 | App Server测试 |
| `harnessix code`调用 | 当前Python子进程组合根已实现；Product配置语义不复制到View | View可运行，但Windows上的`agent-server`仍在工具平台门失败关闭 | Product UI CLI与stdio测试；[CI 34721082419](https://github.com/carrie1988/Harnessix/actions/runs/34721082419) |

“配置诊断支持Windows”不能推导为“默认Coding Agent产品支持Windows”。完整Windows产品Tool Runtime、安装器、
升级和Dogfooding属于后续路线图门禁。

## 29. 测试策略与证据映射

本包的测试在[`tests/product_config/`](../../tests/product_config/)；另外三个产品包的测试按“测哪个包就放哪个目录”
分别在`tests/product_state/`、`tests/product_actions/`、`tests/product_runtime/`，测试目录之间只向下层目录借用
辅助函数。原目录里还留着8个与四个产品包无关的测试文件（`test_git_*.py`及其夹具、`test_provider_credentials.py`、
`test_startup_failure.py`），它们测的是delivery、artifacts、models、product_ui等包，尚未挪到对应的测试目录。

### 29.1 合同与Codec

| 测试 | 覆盖事实 |
|---|---|
| [`test_loads_strict_private_snapshot`](../../tests/product_config/test_contracts_and_codec.py) | 私有文件加载、双摘要、默认链 |
| [`test_rejects_malformed_or_ambiguous_json`](../../tests/product_config/test_contracts_and_codec.py) | 重复键、未知字段、NaN、非object、非法UTF-8和空输入 |
| [`test_rejects_unknown_profile_cycle_and_attempt_overflow`](../../tests/product_config/test_contracts_and_codec.py) | 环、悬空引用和账本上限 |
| [`test_rejects_insecure_file_link_and_hardlink`](../../tests/product_config/test_contracts_and_codec.py) | POSIX权限、硬链接和符号链接 |
| [`test_json_strictness_rejects_scalar_coercion_and_resource_exhaustion`](../../tests/product_config/test_contracts_and_codec.py) | 严格类型、深度、节点和字节上限 |
| [`test_fallback_capability_and_secret_version_mismatch_are_rejected`](../../tests/product_config/test_contracts_and_codec.py) | 能力覆盖与Secret精确版本 |
| [`test_rejects_multiple_secret_references_for_same_environment_variable`](../../tests/product_config/test_contracts_and_codec.py) | 环境变量唯一定位 |

### 29.2 Store

| 测试 | 覆盖事实 |
|---|---|
| [`test_store_activation_cas_hash_chains_and_corruption`](../../tests/product_config/test_config_store.py) | loaded/activated、双字段CAS、链篡改和事务回滚；审计事件不带迁移收据摘要 |
| [`test_active_profile_and_fallback_graph_corruption_fail_closed`](../../tests/product_config/test_config_store.py) | active索引和非法Fallback边失败关闭 |
| [`test_store_rejects_shared_parent_and_linked_database`](../../tests/product_config/test_config_store.py) | 私有父目录和单硬链接DB |
| [`test_fallback_audit_chain_detects_payload_and_head_corruption`](../../tests/product_config/test_config_store.py) | Fallback正文/Head篡改与拒绝后续追加 |

### 29.3 Runtime与凭据

| 测试 | 覆盖事实 |
|---|---|
| [`test_zero_exposure_failure_falls_back_with_global_attempts_and_audit`](../../tests/product_runtime/test_runtime.py) | 安全切换、全局序号、用量与持久决策 |
| [`test_never_falls_back_after_response_or_tool_exposure`](../../tests/product_runtime/test_runtime.py) | Response/Text/Tool三类暴露门禁 |
| [`test_non_retryable_or_unaudited_failure_never_falls_back`](../../tests/product_runtime/test_runtime.py) | 不可重试失败与无Audit降级 |
| [`test_audit_failure_prevents_switch`](../../tests/product_runtime/test_runtime.py) | Store失败时原失败透传 |
| [`test_selection_snapshot_mismatch_fails_before_secret_resolution`](../../tests/product_runtime/test_runtime.py) | 伪造Selection在Secret前被拒绝 |
| [`test_provider_construction_failure_closes_every_created_candidate`](../../tests/product_runtime/test_runtime.py) | 部分构造逆序回收并保留原错误 |
| [`test_bundle_close_attempts_every_provider_even_if_one_close_fails`](../../tests/product_runtime/test_runtime.py) | 关闭不短路 |
| [`test_diagnostics_are_offline_bounded_and_do_not_expose_secret`](../../tests/product_runtime/test_runtime.py) | 有界离线报告和canary不泄漏 |
| [`test_openai_adapter_uses_explicit_secret_without_environment_lookup`](../../tests/product_config/test_provider_credentials.py) | OpenAI显式Key和Event脱敏 |
| [`test_anthropic_adapter_uses_explicit_secret_without_environment_lookup`](../../tests/product_config/test_provider_credentials.py) | Anthropic显式Key和Event脱敏 |
| [`test_explicit_secret_validation_is_bounded_and_redacted`](../../tests/product_config/test_provider_credentials.py) | 自定义Header污染和异常脱敏 |

### 29.4 产品组合根与CLI

| 测试 | 覆盖事实 |
|---|---|
| [`test_product_server_starts_and_closes_on_eof_without_model_request`](../../tests/product_runtime/test_server_and_cli.py) | 启动、EOF关闭、active事实、DB canary和Windows门禁 |
| [`test_provider_construction_failure_does_not_activate_config`](../../tests/product_runtime/test_server_and_cli.py) | 构造失败仅保存loaded、不激活 |
| [`test_session_initialization_failure_closes_provider_bundle`](../../tests/product_runtime/test_server_and_cli.py) | 下游初始化失败关闭Bundle |
| [`test_runtime_owner_conflict_does_not_activate_or_open_protocol`](../../tests/product_runtime/test_server_and_cli.py) | Owner冲突不激活、不输出协议 |
| [`test_product_server_rejects_configuration_inside_workspace`](../../tests/product_runtime/test_server_and_cli.py) | 配置和State隔离 |
| [`test_fixed_workspace_rejects_other_thread_roots`](../../tests/product_runtime/test_server_and_cli.py) | Protocol不能切换Workspace |
| [`test_config_diagnose_command_emits_bounded_json`](../../tests/product_runtime/test_server_and_cli.py) | CLI成功输出和canary |
| [`test_config_cli_redacts_unexpected_exception`](../../tests/product_runtime/test_server_and_cli.py) | 未知异常统一脱敏 |
| [`test_product_command_builds_current_python_stdio_server_argv`](../../tests/product_ui/test_cli.py) | TUI使用当前解释器、固定Workspace和`runtime/`状态子目录调用`agent-server` |

### 29.5 Schema

[`test_committed_product_config_schemas_match_runtime_contracts`](../../tests/product_config/test_schemas.py)
逐项比较提交的产品配置Schema与Pydantic运行时输出；
[`test_committed_v2_example_is_a_valid_strict_product_config`](../../tests/product_config/test_schemas.py)
保证公开示例仍可严格加载并展开预期链。

## 30. Schema、示例与公共面

正式Schema：

- [`product-config-v2.schema.json`](../../spec/product-config-v2.schema.json)；
- [`product-config-snapshot-v1.schema.json`](../../spec/product-config-snapshot-v1.schema.json)；
- [`profile-selection-v1.schema.json`](../../spec/profile-selection-v1.schema.json)；
- [`configuration-diagnostic-v1.schema.json`](../../spec/configuration-diagnostic-v1.schema.json)；
- [`config-audit-event-v1.schema.json`](../../spec/config-audit-event-v1.schema.json)；
- [`provider-fallback-decision-v1.schema.json`](../../spec/provider-fallback-decision-v1.schema.json)。

公开示例为[`docs/examples/product-config-v2.json`](../examples/product-config-v2.json)。示例中的端点、模型和环境变量
定位是结构示例，不是可直接投入生产的推荐Provider清单，也不包含Secret值。

[`product_config/__init__.py`](../../src/harnessix/product_config/__init__.py)只导出合同类型；调用方需要从具体模块导入
`load_product_config`、`SQLiteProductConfigStore`、`select_profile`、
`build_provider_bundle`或`run_product_stdio`。当前没有声明稳定的跨语言Product Config管理API。

## 31. 当前已确认的限制与风险

| 优先级 | 限制/风险 | 影响 | 建议归属 |
|---|---|---|---|
| P1 | Environment Source的版本是静态声明，`os.environ`在诊断与构造间可变化 | `ready`证据不绑定最终使用的值，静默同版本轮换不可检测 | Secret产品化切片 |
| P1 | Config Store同步调用位于async Fallback路径，且busy timeout为5秒 | 锁等待或全链扫描可阻塞模型流和取消响应 | 0.9运行时可靠性 |
| P1 | 配置/Fallback事件无限增长，每次写前全链O(n)校验 | 长期Dogfooding后写延迟与内存峰值持续上升 | 0.9容量与运维 |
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

## 32. 部署与操作基线

### 32.1 配置准备

```bash
mkdir -p "$HOME/.harnessix"
chmod 700 "$HOME/.harnessix"
cp docs/examples/product-config-v2.json "$HOME/.harnessix/product-config.json"
chmod 600 "$HOME/.harnessix/product-config.json"
```

修改精确端点、模型、能力和资源上限。环境变量由进程管理器注入；不要把值写入JSON、argv、Workspace、Session、
Shell历史或工单。POSIX下配置和State使用当前用户私有目录。

### 32.2 启动前门禁

1. 安装所选Provider依赖；
2. 注入配置声明的环境变量；
3. 运行`config diagnose`并保存报告摘要；
4. 为不同Workspace分配不同State目录；
5. 首次激活省略Expected参数，切换时从可信Store读取当前pair；
6. 确认配置/State不在Workspace，且Workspace不在State；
7. 当前只在受支持POSIX宿主启动内置Server；
8. 用受控Provider Smoke另行验证DNS、TLS、认证、模型、工具和计费；
9. 对数据库、备份和失败码建立本地监控，不直接上传原始payload。

### 32.3 恢复原则

- 配置无效或Secret失败：不改active pointer，修复后重启；
- CAS冲突：读取最新事实重新决策，不覆盖；
- 链损坏：停止写入，从一致备份恢复，保留损坏副本用于审计；
- Fallback审计失败：保留原Provider失败，不手工伪造切换事件；
- 已暴露响应失败：由用户或Agent上层发起新Turn/正式Retry，不透明续流；
- Provider Bundle部分构造失败：依赖自动关闭已创建Client，不复用半成品Bundle。

## 33. 调试阅读路径

### 33.1 配置无法加载

1. 从[`load_product_config`](../../src/harnessix/product_config/codec.py)确认是读取还是解码阶段；
2. 对照[`ProductConfigV2`](../../src/harnessix/product_config/contracts.py)检查严格类型和排序；
3. 使用提交Schema验证，不跳过重复Key和资源上限；
4. POSIX检查文件owner、0600、普通文件和单硬链接；
5. 不用通用JSON重写器覆盖源后继续沿用旧Source SHA。

### 33.2 诊断未就绪

1. 读取Check的Scope、Subject和Code；
2. `dependency`失败时检查对应可选包；
3. `secret`失败时检查名称、声明版本和Source定位；
4. `provider`失败时检查ASCII格式和自定义Header环境污染；
5. 不从报告寻找底层异常或Secret，报告有意不保存这些信息；
6. `ready=true`后仍需真实受控Smoke验证远端行为。

### 33.3 Fallback没有发生

1. 确认失败最终形成结构化`ResponseFailed`而不是抛异常；
2. 确认`retryable=true`且错误码属于三项白名单；
3. 检查此前是否出现Response、Text、Tool或未知事件；
4. 确认Selection还有下一候选；
5. 确认Bundle注入有效Config Store；
6. 校验配置链和Fallback链未损坏；
7. 检查DB锁等待、空间和写权限；
8. 不在上层绕过Audit强行切换。

### 33.4 Server未开放stdio

按[`run_product_stdio`](../../src/harnessix/product_runtime/server.py)顺序定位：配置→选择→路径→诊断→平台→State→
Store→Provider→Session→Tool→Runtime Owner→CAS。stdout为空通常表示失败发生在协议开放之前，是预期失败关闭行为。

## 33.5 0.9.1d配置就绪与启动门禁

### 33.5.1 增量架构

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

### 33.5.2 合同与文件边界

| 文件 | 关键符号 | 职责 |
|---|---|---|
| [`product_contracts.py`](../../src/harnessix/product_config/product_contracts.py) | `ConfigurationDraft`、`ConfigurationWriteReceipt`、`ProductPreflightCheck/Report` | 把产品就绪合同从基础配置图拆出，保持每个合同严格、冻结、摘要自校验 |
| [`wizard.py`](../../src/harnessix/product_config/wizard.py) | `ConfigurationWriteRequest`、`build_product_config`、`write_product_config` | 只接收Secret引用；新建或显式`replace + expected_source_sha256`事务 |
| [`preflight.py`](../../src/harnessix/product_runtime/preflight/runner.py) | `ProductPreflightRequest`、`run_product_preflight` | 编排配置与环境检查并生成有序报告 |
| [`preflight_configuration.py`](../../src/harnessix/product_runtime/preflight/configuration.py) | `inspect_configuration` | 文件、v2合同、Profile、Provider依赖和Secret引用检查 |
| [`preflight_environment.py`](../../src/harnessix/product_runtime/preflight/environment.py) | `inspect_environment` | 平台、Workspace、State、TUI和Git检查 |
| [`preflight_support.py`](../../src/harnessix/product_runtime/preflight/support.py) | `PreflightRecorder` | 稳定耗时、排序和路径脱敏指纹 |
| [`errors.py`](../../src/harnessix/product_config/errors.py) | `ProductConfigError` | 为产品调用方提供稳定错误边界，避免其直接依赖Agent内部包 |

### 33.5.3 Writer事务与失败语义

Writer先严格验证操作组合并生成Canonical v2字节，再校验0700父目录、取得0600单字节非阻塞锁、创建同目录临时文件并
`fsync`。新建通过硬链接发布后删除临时名，替换在锁内前后两次核对源字节摘要后调用`os.replace`；提交后同步目录并
重开执行严格解码、Source SHA、Config SHA和领域值核对。提交前失败返回`product_config_write_failed`并保留旧字节；原子
发布后的任意不确定性返回`product_config_commit_unknown`，禁止自动重试。并发测试在第一个Writer持锁且临时文件已同步时启动
第二个Writer，证明只有一个提交，另一个得到可重试`product_config_lock_timeout`。

### 33.5.4 Preflight检查图和数据约束

Required检查包括配置文件、v2合同、Profile、Provider依赖、Secret引用、平台读取端口、Workspace、State及按入口决定的
TUI/Git。前置失败只跳过依赖项，Workspace、TUI和Git等独立检查继续运行。报告仅包含稳定代码、修复动作ID、毫秒耗时、
Config摘要、Profile ID和不可逆Workspace指纹；不包含绝对路径、环境值、API Key、原始异常或Provider响应。Doctor全程只读，
不创建State、Session、Thread或网络请求。

### 33.5.5 实现与验证证据

- [`test_product_contracts.py`](../../tests/product_config/test_product_contracts.py)：Draft/Receipt/Report不变量和摘要防篡改；
- [`test_wizard.py`](../../tests/product_config/test_wizard.py)：新建、显式替换、CAS冲突、锁竞争、双Writer、fsync/replace/重开故障与Canary脱敏；
- [`test_preflight.py`](../../tests/product_runtime/test_preflight.py)：缺失/损坏/v1、Profile/依赖/Secret、Workspace/State、TUI/Git、异常隔离和报告round-trip；
- [`test_server_and_cli.py`](../../tests/product_runtime/test_server_and_cli.py)：Server在创建持久状态前预检，进入组件生命周期后再次校验；
- [`tests/product_ui/test_cli.py`](../../tests/product_ui/test_cli.py)：Configure不读取Secret值、Doctor只读、显式替换及Start在TUI加载前失败。

主体实现绑定提交`532e59b346f50657518d11225102bc6999c301e6`，最终验证Revision为
`93723773676349fbfbe0ef42c26d9000cce379c8`。Windows真实Handle、Server/SDK及全矩阵
[CI 34735529084](https://github.com/carrie1988/Harnessix/actions/runs/34735529084)已通过，0.9.1d正式关闭。

## 34. 设计取舍

### 34.1 严格JSON而非灵活配置合并

选择严格JSON可以复用公共Schema、规范摘要和安全解码，减少来源追踪、注释保留、动态表达式和合并优先级攻击面。
代价是手写体验较弱，后续应由受控向导生成配置，而不是削弱运行时合同。

### 34.2 Secret引用而非0600明文文件

文件权限不能阻止Secret进入备份、同步和误提交。配置仅保存引用能缩小静态泄漏面，但Environment Source仍不是强Secret
服务；更高保证需要独立Keychain/KMS Adapter和真实版本证明。

### 34.3 保守Fallback而非最大可用性

从`ResponseStarted`或任意未知事件开始禁止切换，牺牲部分自动恢复率，换取不重复输出、Tool Call和副作用的可证明
边界。Audit失败同样不切换，明确选择安全和可追溯性高于瞬时可用性。

### 34.4 启动末端激活而非加载即激活

活动指针表示“完整组件已经可服务”，而不是“文件已成功解析”。因此Provider、Session、Tool和Agent Runtime均就绪后
才激活。失败前仍可能留下`loaded`事实，用于审计观察而不伪造可运行状态。

### 34.5 同步SQLite而非独立控制面服务

本地优先单实例阶段使用SQLite减少部署依赖，便于事务与恢复测试。代价是事件循环阻塞、容量和共享能力有限；它不应被
直接扩展为大量用户共享的中心数据库。

## 35. 后续演进约束

### 35.1 新Provider Kind

协议种类只在`harnessix.models`登记（ADR 0201）。代码上的步骤见[Models模块设计](models.md)文首的
“新增一种模型协议的步骤”：一个取值、一个连接配置类、一条静态特征、一个适配器模块、一条构造函数登记；
其中SDK模块名（配置诊断的Dependency Finder据此查找）与自定义Header变量名都是特征表里的字段。本包的
Factory、选项校验与诊断不需要为新协议修改，也不允许在本包增加按协议种类的`if`分支——结构门禁
`tests/governance/test_provider_kind_registry.py`会拒绝包外出现的协议种类字面量。

登记之外仍必须逐项确认：

1. 这种协议若有产品配置里的专有选项：`ProviderDefinition`的字段与不变量，以及配置合同的版本——改变v2合同
   字段时新增版本并在解码器里只接受新版本（Beta不兼容旧配置）；
2. API Key或新认证类型的Secret生命周期；
3. 暴露事件和Fallback错误码合同；
4. Schema、示例、Mock Wire与真实受控Smoke；
5. License、网络、安全和价格证据。

### 35.2 新Secret Source

必须证明：稳定版本身份、值上限、可变副本清理、取消/超时、缓存与轮换、错误脱敏、离线诊断、平台权限、审计最小化和
Provider构造前再次核验。Source配置不得嵌入可执行代码或任意Header。

### 35.3 配置热加载

热加载会改变当前“新进程绑定一个不可变Bundle”的核心假设。正式设计至少需要：Generation、旧Bundle Drain、进行中
Turn绑定、CAS、失败回滚、Secret轮换、审计顺序、双版本资源关闭和跨平台Soak，不得以文件Watch直接替换对象。

### 35.4 Store演进

Schema版本升级必须有显式迁移、备份、失败恢复和旧版本拒绝语义。事件裁剪需要外部锚点或Checkpoint合同，不能删除链首
后继续把剩余数据声明为完整Hash链。

## 36. 文档完成与验收条件

Product Config模块现行设计满足以下条件时可判定DOC-1.4中的本模块文档完成：

- [x] 主要源码文件和测试文件均纳入责任与阅读地图；
- [x] v2、Snapshot、Selection、Diagnostic和两类Audit字段已解释；
- [x] 配置图、解码、安全读取、诊断、Secret、Factory、Fallback、Store和启动主链均有图示及文字；
- [x] 失败、取消、超时、并发、幂等、恢复、安全、平台、容量和可观测性边界已说明；
- [x] 源码符号、测试用例、Schema、示例、ADR和研究资料建立链接；
- [x] 当前能力与规划能力严格分离；
- [x] 已确认限制进入优先级表，不把0.8.6纵向切片误称为1.0生产完成；
- [x] 文档相对链接、源码符号、Mermaid、专项测试、Schema和全量`make check`完成本次提交验证；
- [x] 文档中心、总体架构、追踪矩阵、治理状态和路线图同步到DOC-1.4 4/10。

### 36.1 本次验证记录

| 验证项 | 结果 |
|---|---|
| 文档相对链接 | 全仓3,353项，缺失0项 |
| Product Config测试符号 | 37项反向定位，缺失0项 |
| Product Config关键源码符号 | 31项反向定位，缺失0项 |
| Mermaid | 15/15使用本机Mermaid CLI完整渲染 |
| 专项回归 | `tests/product_config`与`tests/app_server/test_server_sdk.py`共72项通过 |
| Schema | `make spec`成功，提交产物无漂移 |
| 全量门禁 | Ruff Format、Ruff、可读性门禁、Mypy通过；Pytest 3,326 passed、13 skipped |

## 37. 变更触发清单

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

## 38. 相关文档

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
- [Product State模块设计](product-state.md)
- [Product Actions模块设计](product-actions.md)
- [Product Runtime模块设计](product-runtime.md)
- [ADR 0203：product_config按职责拆成四个包](../adr/0203-product-config-splits-into-four-packages.md)
- [变更设计：product_config按职责拆成四个包](../changes/refactor-product-config-split.md)

## 39. 变更记录

| 文档版本 | 代码版本 | 日期 | 变更摘要 |
|---:|---|---|---|
| 184 | ADR 0127第3版增量 | 2026-12-07 | `mcp_problem_text`按单个工具说明`mcp_tool_schema_invalid`，新增`mcp_tool_definition_invalid`；`MCP_SESSION_NOTICE_HINT`由`doctor`与`mcp list`共用 |
| 183 | 测试分目录 | 2026-12-06 | `tests/product_config/`按四个产品包分成四个测试目录（ADR 0203的后续，只移动文件并改写引用，用例不变）；`related_tests`只保留留在本目录的测试与目录之外的条目 |
| 182 | ADR 0203 | 2026-12-05 | 原包按职责拆成四个包：状态目录运维移到`product_state`，Action装配与执行移到`product_actions`，预检、Provider装配、Agent上下文与stdio服务移到`product_runtime`（`runtime.py`改名`provider_bundle.py`）；`ProductPreflightRequest`、`run_product_preflight`改由`harnessix.product_runtime`导出；本文只保留配置合同、编解码、存储与向导，第1、6、7节按新包边界重写，移走的章节原样进入三份新模块设计，其余章节重新连续编号；行为、配置格式与Schema不变 |
| 181 | ADR 0202增量 | 2026-12-05 | 产品Server用具名函数`server._runtime_options`组出内核的`RuntimeOptions`，`_agent_runtime`以`options=`传入；各开关的取值与此前相同，产品行为不变 |
| 180 | `bd8eee59` 增量 | 2026-12-05 | 协议种类改由`models.config`的特征表与`models.provider_registry.create_provider`统一登记（ADR 0201）：`ProviderKind`不再在本包定义；`default_provider_factory`由“共用连接字段＋Chat专属字段”组装、删除`_openai_chat_provider`与Anthropic分支；选项校验、自定义Header检查、SDK诊断与向导默认值改查特征；新增数据常量`vendors.VENDOR_PROVIDER_KIND`；第45.1节改写。字段取值、Schema、错误码与文案不变 |
| 179 | ADR 0200增量（第6批B3、第2批P5） | 2026-11-30 | 停机备份、验真与恢复按记录形状拒绝旧的Workspace事务记录（`find_old_state_format`去掉`transaction_records`参数），报`product_backup_state_version_unsupported`；删除文档里仍说备份接受30、31个迁移集合与事务库"1"的段落；`complete_state`夹具改用当前规划器并合并`current_complete_state` |
| 178 | ADR 0200会话侧增量 | 2026-11-30 | 备份与恢复在读取原认证投影核对目标不在Workspace内（`require_backup_outside_workspaces`）之前先做旧数据检查：Session删除旧版本事件与投影的读取后，旧版本的投影读不出来，先检查才能报`product_backup_state_version_unsupported` |
| 177 | Beta删除兼容代码（第一批）增量 | 2026-11-30 | 删除配置v1、`allow_legacy`解码与`harnessix config migrate`（合入后v1报`product_config_version_unsupported`）；配置按字面生效，删除旧向导默认值的运行时升级（思考强度与等待时间）；删除0.10.0b13及更早的PowerShell参数与`build_workspace_patch_composition`别名 |
| 176 | ADR 0200增量 | 2026-11-30 | 旧数据预检子包`state_format`、`agent-server`持锁后的检查、预检项`product_state_format`；备份只接受当前版本（`product_backup_state_version_unsupported`）；配置其他版本报`product_config_version_unsupported`；回滚归属核对传出旧版本edit的错误码 |
| 175 | ADR 0181增量与两处拒绝说明 | 2026-11-28 | 工作习惯升为`harnessix.working-habits/v3`（加一段“按说明从头写新代码”的做法，片段移到[`working_habits.py`](../../src/harnessix/product_runtime/working_habits.py)）；通用指令v7、外部边界指令v4与本机指令v5以同一段完成规则结尾（`_COMPLETION_AND_DELIVERY`，本机正文逐字节不变）；命令超过16384字节的拒绝改为固定措辞的`harnessix_command_too_long`（实际字节数、上限与改法），空白或含NUL为`harnessix_command_invalid`，`decode_run_command`/`decode_host_command`原样抛出校验错误交给参数反馈；`agent-server --unattended`的注释写明评测协议运行器也传入 |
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
