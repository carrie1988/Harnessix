---
doc_type: module-design
status: current
version: 45
code_revision: bd8eee59f37a527c51637563ce0bf5ed0f50ce56
owners:
  - core
modules:
  - models
  - agent
  - context
  - product_config
related_adrs:
  - docs/adr/0008-provider-event-model.md
  - docs/adr/0015-anthropic-provider.md
  - docs/adr/0016-model-attempt-ledger.md
  - docs/adr/0017-provider-attempt-usage.md
  - docs/adr/0018-versioned-token-cost.md
  - docs/adr/0020-observed-billing-context.md
  - docs/adr/0059-compaction-attempt-ledger-and-purpose-costs.md
  - docs/adr/0061-terminal-turn-retry-and-provider-neutral-history.md
  - docs/adr/0075-provider-profile-secret-and-safe-fallback.md
  - docs/adr/0136-readable-tool-aliases-and-model-facing-feedback.md
  - docs/adr/0166-silence-after-a-tool-call-starts-is-bounded-by-the-request-deadline.md
  - docs/adr/0201-provider-kinds-are-registered-only-in-the-models-package.md
related_tests:
  - tests/models/test_provider_registry.py
  - tests/governance/test_provider_kind_registry.py
  - tests/product_runtime/test_provider_kind_extension.py
  - tests/models/test_current_tool_catalog.py
  - tests/contracts/provider.py
  - tests/models/test_openai_chat.py
  - tests/models/test_chat_terminal_diagnostics.py
  - tests/models/test_chat_stream_diagnostics.py
  - tests/models/test_stream_silence.py
  - tests/models/test_chat_transport_diagnostics.py
  - tests/models/test_chat_text_tool_boundary.py
  - tests/models/test_chat_empty_name.py
  - tests/models/test_anthropic.py
  - tests/models/test_chat_mapping.py
  - tests/models/test_anthropic_mapping.py
  - tests/models/test_tool_alias_identity.py
  - tests/models/test_rejection_feedback.py
  - tests/models/test_attempt_usage.py
  - tests/agent/test_retry_after_thinking_break.py
  - tests/models/test_attempt_crash_recovery.py
  - tests/models/test_billing_metadata.py
  - tests/models/test_pricing.py
  - tests/models/test_costs.py
  - tests/models/test_compaction_costs.py
  - tests/models/test_cost_integration.py
  - tests/app_server/test_server_sdk.py
  - tests/product_ui/test_controller_interactions.py
supersedes: []
---

# Model Runtime模块设计

## 当前增量：模型协议种类的单一注册表（ADR 0201）

- **登记处只有本包。** [`config.py`](../../src/harnessix/models/config.py)定义协议种类的字面量类型`ProviderKind`
  （仓库内只有这一份）与只读特征表`PROVIDER_KIND_TRAITS`：每种协议一条`ProviderKindTraits`，字段为
  `display_name`（错误消息里的称呼）、`config_model`（连接配置类）、`sdk_module`（SDK模块名）、
  `custom_headers_env`（SDK的自定义Header环境变量名）、`chat_completions`（是否为Chat Completions协议）。
  [`provider_registry.py`](../../src/harnessix/models/provider_registry.py)的`PROVIDER_CONSTRUCTORS`为每种协议登记
  一个构造函数，`create_provider(kind, config, api_key=…, proxy=…)`是构造Provider的唯一入口，返回
  `ManagedModelProvider`（实现`ModelProvider`并支持`async with`）。
- **包外不按协议种类分支。** 产品配置、配置向导、命令行与冒烟验收查特征、经`create_provider`构造；原先散在
  8个文件的21处协议种类字面量与24处具体配置类或适配器引用全部移除，只剩`product_config.vendors`里登记过的
  数据常量`VENDOR_PROVIDER_KIND`。
- **SDK仍按需加载。** 适配器模块与代理传输在构造函数内部导入；[`proxy.py`](../../src/harnessix/models/proxy.py)
  的`httpx2`改为第一次构造Anthropic代理传输时才导入。导入注册表模块不加载任何SDK。
- **行为不变。** 配置格式、`spec/`下的Schema、错误码与文案逐字节不变；不做插件发现与运行时注册。
- 门禁与回归：`tests/governance/test_provider_kind_registry.py`（三处登记一致、包外无字面量、包外无具体类）、
  `tests/models/test_provider_registry.py`、`tests/product_runtime/test_provider_kind_extension.py`（临时登记第三种
  协议，包外代码不经修改即按登记工作）。设计见[变更设计](../changes/refactor-provider-kind-registry.md)。

### 新增一种模型协议的步骤

改动全部在`src/harnessix/models`，按下面的顺序做；`harnessix.models`之外的代码不需要改。

1. **协议种类。** 在[`config.py`](../../src/harnessix/models/config.py)的`ProviderKind`里加一个取值。
2. **连接配置类。** 在`config.py`新增`ModelHTTPConfig`的子类：给出默认`base_url`与`api_key_env`，声明
   `proxy_url: LoopbackProxyUrl = None`（产品装配把显式配置的本机代理写进这个字段），再加这种协议自己的请求
   选项。
3. **静态特征。** 在`PROVIDER_KIND_TRAITS`加一条`ProviderKindTraits`。`chat_completions`只有在这种协议就是
   OpenAI Chat Completions线协议时才为真：它为真时，产品会接受并发送Chat专属选项，`configure`会套用服务商与
   思考预设，`doctor`会按Chat Completions请求探测端点。
4. **适配器模块。** 新增`models/<协议>.py`：实现`ModelProvider.stream`，构造函数接收连接配置、`api_key`与
   可注入的传输，支持`async with`并在退出时关闭自己的HTTP客户端。请求映射、流状态机与错误分类按第8～11节
   的边界各自实现，必须通过Provider合同测试[`tests/contracts/provider.py`](../../tests/contracts/provider.py)。
5. **构造函数。** 在[`provider_registry.py`](../../src/harnessix/models/provider_registry.py)新增一个构造函数
   （在函数内部导入适配器模块与代理传输的构造函数），在`PROVIDER_CONSTRUCTORS`加一条。代理传输的构造函数
   放在[`proxy.py`](../../src/harnessix/models/proxy.py)，HTTP库在函数内部导入。
6. **依赖。** 这种协议的SDK在`pyproject.toml`的运行时依赖里声明（现有两个SDK都随产品一起安装）。配置诊断
   按`sdk_module`检查SDK是否已安装，冒烟验收把构造时的`ImportError`报为`dependency_missing`，都不需要逐协议
   编写。
7. **测试。** 适配器自己的映射、流状态机与合同测试；`tests/models/test_provider_registry.py`的参数表加一行。
   `tests/governance/test_provider_kind_registry.py`会核对第1、3、5步的登记完全一致、顺序相同。

不在上述步骤内、仍需单独设计的两件事：这种协议若需要产品配置里的专有选项，要按配置合同的版本规则扩展
`ProviderDefinition`与配置向导（见[Product Config](product-config.md)第45.1节）；`ProviderKind`取值的增加会改变
`spec/`下五份Schema里的枚举（产品配置、配置快照、配置草案、冒烟配置与冒烟报告），用`scripts/generate_specs.py`
重新生成并提交，`make contracts`核对。

## 当前增量：删除未被引用的`TOOL_RESULT_TEXT_VERSION`

- [`tool_result_text.py`](../../src/harnessix/models/tool_result_text.py)里的`TOOL_RESULT_TEXT_VERSION`没有任何代码引用（常量注释自述），
  2026-11-30随Beta兼容清理删除；渲染规则与发给模型的文本不变。

## 当前增量：工具调用开始之后，静默只受本次请求的总期限约束（ADR 0166）

- [`_provider_io.StreamSilence`](../../src/harnessix/models/_provider_io.py)替代流式请求里的HTTP读取期限：从请求交给传输层发送起计时，工具调用开始之前连续`io_timeout_seconds`没有任何字节（含SSE注释、心跳）按读取超时处理，异常类型、错误分类与诊断原因`httpx_read_timeout`都不变；收到任何工具调用分片之后只受`timeout_seconds`约束。`chunks`逐个取分片，每次等待都受这两条约束。
- 字节到达由[`_bounded_http.TRANSFER_ACTIVITY`](../../src/harnessix/models/_bounded_http.py)回调：上下文变量只在执行这次IO的子Task里设置，`BoundedTransport`/`AnthropicTransport`发送时调用一次，`BoundedStream`每收到一批字节调用一次，不接触内容；工具调用是否开始由`ChatStream.tool_call_started`、`AnthropicStream.tool_call_started`判断。两个适配器的SDK与HTTPX客户端改为`Timeout(io_timeout_seconds, read=None)`，连接、写入与连接池期限不变，模型目录预检仍由`wait_for_io`限制在`io_timeout_seconds`内。
- 原因：本机vLLM的Qwen工具解析器只边生成边发送字符串参数，`apply_patch_batch`的数组参数写完才整段发出；2026-11-15/16 NL2RepoBench回归中35次请求在第302秒被判读取超时、整段作废。2026-11-17在真实副本上对照（阈值5秒）：0.10.0b48两次尝试都失败，本版一次完成（20～25秒）。
- 工具调用开始、参数还没有字节时，[`_progress.ArgumentProgress`](../../src/harnessix/models/_progress.py)先报一次`ToolArgumentsProgress(utf8_bytes=0, tool=…)`（契约下限由1改为0）：OpenAI兼容端点在名称与空参数的第一个分片时报，Anthropic在工具块开始时报，界面据此立即说明在生成哪类内容。
- 回归：`tests/models/test_stream_silence.py`（两个适配器：参数晚到不重试、工具调用前静默仍重试、心跳算活动、总期限仍然有效）；`tests/models/test_chat_transport_diagnostics.py`、`tests/models/test_attempt_usage.py`的期限用例不变。

## 当前增量：标出被输出上限截断的工具调用（ADR 0171）

- [`_chat_stream.ChatStream.finish`](../../src/harnessix/models/_chat_stream.py)：以`length`结束、已形成调用组且组内有被拒绝的调用时（ADR 0109第5版改记`tool_calls`的情况），`ResponseCompleted.tool_call_truncated`为真，其余情况恒为假；Provider事件Schema `provider-event-v4`只新增这个带默认值的字段。Anthropic的`max_tokens`半截调用仍按原规则失败。
- 回归：`tests/models/test_tool_rejection.py::test_unsuccessful_terminal_never_releases_unknown_or_known_calls`。

## 当前增量：正文写到一半断开的请求同样重试（ADR 0144第5版）

- [`_provider_io.persistent_output`](../../src/harnessix/models/_provider_io.py)的可作废事件加上`TextStarted`与`TextDelta`：两个适配器都只在完整回复后交出`TextCompleted`、工具调用与终态，流式中途断开时只出现过正文开始与增量，照常有界重试；运行时作废半截正文（见Agent模块）。出现过完整正文、工具调用或终态之后仍不重试。
- 重试次数、退避、总Deadline与按尝试记账不变：报回用量后断开的请求按已知计入，没有报回的按未知预留。2026-11-15 NL2RepoBench冒烟中本机vLLM写正文时卡住300秒、整轮失败，促成本版（负责人选B）。
- 回归：`tests/agent/test_retry_after_thinking_break.py`、`tests/models/test_chat_transport_diagnostics.py`、`tests/models/test_cost_integration.py`、提供方契约`test_midstream_failure_after_text_is_retried_within_the_attempt_limit`。

## 当前增量：只出过思考与进度就断开的请求照常重试（ADR 0144第3版）

- “语义暴露”改由[`_provider_io.persistent_output`](../../src/harnessix/models/_provider_io.py)判断，OpenAI Chat与Anthropic两个适配器共用：`ResponseStarted`、`ReasoningDelta`、`ToolArgumentsProgress`和`ModelUsageObserved`不建Item、不进模型历史，只出现过这些事件时连接断开仍按原规则有界重试；出现过正文、工具调用或终态之后断开照旧不重试。此前任何非用量事件都关闭重试，而思考与参数进度之前必然先有`ResponseStarted`，思考到一半断开的请求从不重试。
- 重试次数、退避、总Deadline与“用量未知”记账不变；产品层Fallback仍按任何非账本事件关闭切换窗口。
- 回归见`tests/agent/test_retry_after_thinking_break.py`（两个适配器的正例与“正文已开始”反例）；`tests/models/test_tool_rejection.py`的传输守卫用例限定单次尝试。详见[ADR 0144](../adr/0144-automatic-retry-after-service-failures-in-interactive-mode.md)第3版。

## 当前增量：名称缺失或超长的调用只拒绝该次调用（ADR 0157）

- 模型给出的工具调用没有可用名称——名称始终没有到达、是空字符串，或超过256个字符——时，[`_chat_stream._complete_calls`](../../src/harnessix/models/_chat_stream.py)与[`AnthropicStream`](../../src/harnessix/models/_anthropic_stream.py)不再使整个请求失败，而是与目录外名称一样只产生这一次调用的`ToolCallRejected(reason="unregistered_tool")`；同一响应里其他完整的调用照常放行。
- 超长名称不保留原文：[`_tool_names.usable_tool_name`](../../src/harnessix/models/_tool_names.py)把它换成不可能被登记的占位。名称在分片之间变化（包括超长名称之后又出现另一个名称）仍按`tool_name_changed`失败。
- 缺ID、ID重复、index缺口、类型错误、缺终态或用量等结构性错误不变。`tool_name_unknown`不再产生，枚举值为历史记录保留。
- 回归见`tests/models/test_tool_rejection.py`、`tests/models/test_chat_empty_name.py`、`tests/models/test_chat_terminal_diagnostics.py`。详见[ADR 0157](../adr/0157-nameless-tool-calls-are-rejected-individually.md)。

## 当前增量：工具参数的生成进度（ADR 0156）

- [`ToolArgumentsProgress`](../../src/harnessix/models/contracts.py)是新的Provider事件：只有累计UTF-8字节数`utf8_bytes`与工具名`tool`（未知时为空），
  没有参数内容，不进入Item、模型历史或输出计量。模型整段生成写文件的参数时，流里此前没有任何可见的增量。
- [`_progress.ArgumentProgress`](../../src/harnessix/models/_progress.py)负责节流：第一批参数片段立即上报，之后每满256字节再报；空片段不报。
  [`ChatStream`](../../src/harnessix/models/_chat_stream.py)在`_append_arguments`里、[`AnthropicStream`](../../src/harnessix/models/_anthropic_stream.py)在`input_json_delta`处接入。
  工具调用本身仍在整段到齐并通过校验后才给出，行为不变。
- 多候选回退（`product_runtime/provider_bundle.py`）把未登记的新事件视为“已有输出”，进度事件出现后不再切换候选，与正文增量一致。
- 回归见`tests/agent/test_generation_progress.py`。详见[ADR 0156](../adr/0156-generation-progress-and-live-usage-estimate.md)。

## 当前增量：可读工具别名与目录拒绝的英文反馈（ADR 0136）

- **别名。** [`tool_alias`](../../src/harnessix/models/_history.py)只把`[A-Za-z0-9_-]`以外的字符换成下划线并截到64字符
  （`exec_command.testbed`→`exec_command_testbed`）；[`tool_aliases`](../../src/harnessix/models/_history.py)对一份目录给出
  一一映射，多个原名替换后相同时，合法原名保留自己的名字，其余加`_`与SHA-256(原名UTF-8)前8位。原先带32位摘要的56字符别名
  在一次评测的58个试次里被抄错45次，并让1,358个Shell步骤每步多输出约35个Token。
- **共用一份映射。** 工具定义与反向目录（`wire_directory`，两个映射共用，冲突或重名整体拒绝）、强制工具选择与目录说明里的
  强制别名（`wire_aliases`）、历史重放（目录外的旧工具若与本次别名相同则加后缀）都取自同一份目录映射。响应仍只匹配本次
  反向目录：注册原名、大小写变体、旧摘要别名与拒绝哨兵都成为目录拒绝。会话只保存注册原名，旧会话直接以新别名重放。
- **目录拒绝的反馈。** 持久结果仍是每个原因一份的固定文本；`messages_for`在模型线协议上把已配对拒绝结果的`error.message`
  换成[`rejection_feedback`](../../src/harnessix/thread/tool_rejections.py)的英文说明（调用未执行、原名称与参数不保留、
  用本次提供的工具的准确名字重发）。说明只由拒绝原因决定，不含目录内容，历史正文不随目录变化。
- 回归见[别名测试](../../tests/models/test_tool_alias_identity.py)与[拒绝反馈测试](../../tests/models/test_rejection_feedback.py)。

## 当前增量：思考内容转发（0.10.0b9）

- 用户反馈模型思考时界面长时间没有反馈（百炼qwen3.8实测流中静默13～27秒）。思考内容（`reasoning_content`）此前在适配器里被丢弃。[`_chat_stream._reasoning`](../../src/harnessix/models/_chat_stream.py)把兼容服务扩展字段`reasoning_content`转成新的Provider事件[`ReasoningDelta`](../../src/harnessix/models/contracts.py)（`provider-event-v4`增补）。它只供界面实时预览：不进入Item、模型历史、正文计数或输出上限，适配器重试与计费判断不变。Anthropic的thinking增量暂未转发。

## 当前增量：兼容端点模型预检与显式思考开关

`OpenAIChatConfig.enable_thinking`仅在明确配置时通过SDK `extra_body`进入最终请求顶层；省略时不改变
Provider默认行为。`OpenAIChatProvider.probe_model_availability`使用同一有界Client读取`GET /models`，
支持取消和I/O期限，但不发起推理，也不自动切换模型。付费宿主可在费用预留前据此失败关闭。

## 当前增量：类型化工具拒绝与配套协议升级

Provider Event v4新增 `ToolCallRejected`。两个Adapter先验证全组结构，再按本次精确广告目录分类；合法未知名称不透传，坏结构零提案。统一历史固定标记不进入广告，参数为空；原用量与Attempt路径保持。

完整契约、流程/时序/数据流、异常、迁移与回退见[专项详细设计](../changes/m09-r3-unknown-tool-recovery.md)。
对应回归见[验证用例](../../tests/models/test_tool_rejection.py)。此增量不构成R3真实编码质量或R4完整Git交付通过。
以下历史版本小节用于解释演进；新写版本与新连接行为以此节及现行摘要为准。

## 当前增量：可选的纯出站输入预算

`ModelInputTokenEstimator.input_token_identity`与`estimate_input_tokens(request, prefix_items=0)`
是可选能力，`ModelProvider.stream`合同不变。Chat Provider复用出站mapper计算UTF-8上界与512余量，
不执行I/O；非零前缀必须是闭合历史，无额外证明时仍全额计入当前工具目录及指令。
Runtime只在同Provider、同请求/实际模型、完整Usage及持久前缀摘要一致时使用实际输入锚点；
否则采用完整出站上界。非法能力值失败关闭，未声明能力的Provider保持旧预算路径。
[`CompletedChatInput`](../../src/harnessix/models/_chat_input_anchor.py)只在同一Provider实例内保存
上一成功请求的Thread、Turn、Step、历史条数，以及实际映射消息、工具、指令、配置的摘要，
不持久化请求正文。Runtime先核验完整Usage与历史前缀；Provider再核验连续Step和映射摘要，
只扣除相同工具/指令的重复预留，变化部分继续全额计入。失败、关闭、重启、跨Turn、历史改写或
配置变化不复用此证明；恢复时保守回退，不修改旧事件、用量、预算或成本记录。
真实SDK的离线对照验证：同一小预算下，有证明可继续下一请求；禁用证明则预算拒绝。
这不等于编码质量验收通过，真实25 Case的失败仍需单独计入。
原取消、请求/用量账本、费用预留与实际用量停止条件不变，不改变模型收到的Schema。
对应[实现](../../src/harnessix/agent/model_input_budget.py)、
[SDK映射正负控](../../tests/models/test_provider_input_budget.py)及
[Runtime预算正负控](../../tests/agent/test_provider_input_budget.py)。

### 可负担请求提示（默认关闭）

`ModelRequest.affordable_requests`由Runtime在显式开启时按上一完整成功请求的实际输入＋输出推算（见
[`turn_budget_hint`](../../src/harnessix/agent/turn_budget_hint.py)），只进入预算说明文本；准入候选按最大值预付
最长说明，不作为准入、预付或费用证明。回归见[提示测试](../../tests/agent/test_affordable_request_hint.py)。

### 显式前缀缓存（默认关闭）

`OpenAIChatConfig.prompt_cache="explicit_tail"`时，[请求映射](../../src/harnessix/models/_chat_mapping.py)把指令与历史作为
跨请求不变的前缀放在前面，并在指令及最后一条文本历史消息上加`cache_control: {"type": "ephemeral"}`；逐请求变化的
目录与预算说明移到标记之后。只改变内容块形态与顺序，不改变文本；未配置时字段不序列化，旧配置指纹不变。
DashScope兼容端点以`prompt_tokens_details.cache_creation_input_tokens`报告显式缓存创建，[流解析](../../src/harnessix/models/_chat_stream.py)
仅在OpenAI字段缺失时接受该非负整数，使分区价格可计。回归见[前缀缓存测试](../../tests/models/test_prompt_cache.py)。

### 守卫判为不是答复的回复不原样回放

[`messages_for`](../../src/harnessix/models/_history.py)先经完成守卫的`without_non_answers`处理历史：紧跟“不是答复”类宿主提示的结构化乱码（JSON对象、截断片段、写成文本的工具调用）换成固定短占位，防止模型照抄
（[Agent模块§13.4](agent.md#134-完成守卫显式开启)，ADR 0124第2版）。Chat与Anthropic两个mapper共用这一视图；
消息条数、工具调用配对与`ModelRequest.history`不变，占位不长于原文，输入估算保持保守。
回归见[守卫测试](../../tests/agent/test_completion_guard.py)。

### 累计预算反馈

`ModelRequest.input_tokens_upper_bound`是当前请求的保守输入准入上界，不是已消费量或资金预留。
Runtime先用总预算数值预付说明的最长合法数字，估算后才填写实际准入上界；正式数字及输出上限更短，
不会形成未计费提示或循环估算。该提示建议为测试、修复、审阅留量，但不强迫缺少证据时修改。

`ModelRequest.consumed_usage`为可选的宿主累计事实。普通Runtime仅在Provider实现现有wire输入估算端口时
填入当前Turn的`usage`；未声明能力的Provider得到`None`，旧输入与旧估算行为不变。
[`budget_instruction`](../../src/harnessix/models/_history.py)计算
`max_tokens - consumed_usage.total_tokens`；配置Compaction时，`remaining_calls`来自原
`require_request_slots`账本，只计主请求及其重试，摘要不占槽位（每主步骤之前至多一次摘要，见ADR 0058 §2.7）；其他路径保持原主步骤计数。明确包含当前请求及重复历史。
Chat作为独立system消息发送；Anthropic mapper可映射显式提供的事实，但当前默认Runtime不对其启用反馈。
这是规划提示，不是输出Token上限，更不是新的预算权威；准入、取消和实际Usage硬门仍由Runtime执行。

动态提示全部计入Chat实际wire上界。`CompletedChatInput`的历史摘要排除临时提示，避免把新余额误认作
旧前缀；当前提示不参与不变封装扣减，因此不能通过余额变化逃避输入预留。它不写入业务Item、
Context指令指纹或新的Session Schema，重启后从已验证Turn投影重新生成。
对应[实际mapper及字节负控](../../tests/models/test_budget_feedback.py)和
[Runtime累计账本与重放测试](../../tests/agent/test_provider_input_budget.py)。

## 1. 文档摘要

| 项目 | 内容 |
|---|---|
| 当前Provider | OpenAI-compatible Chat Completions、Anthropic Messages、确定性Scripted/Fake Provider |
| 核心端口 | `ModelProvider.stream(ModelRequest, CancelToken) -> AsyncGenerator[ProviderEvent]` |
| 当前事件合同 | Provider Event v4；文本、Tool Call、无执行能力的目录拒绝、结构化终态、尝试、累计用量和响应计费元数据 |
| 计价合同 | Price Snapshot v1；Cost Report v1/v2/v3；显式绑定后的可重算事后估算；实现位于产品wheel之外的`harnessix_evals`，见第14节 |
| 本文状态 | 当前实现；`models`包现行实现的事实源 |
| 代码版本 | 设计基线`850c7ba90bab5b1821015f3182c6ba6ac253e8aa`；增量源码身份见专项验证包 |
| 默认产品装配 | `product_config`按Profile与Secret构造Provider Bundle；安全Fallback位于产品配置层而非单Adapter |
| 核心保证 | 请求意图先持久化再发HTTP；严格流状态机；语义暴露后不自动重试；未知用量和价格不伪装为零 |

Model Runtime不是Agent Loop，也不是Prompt/Context规划器。它把已准备的Provider中立请求转换为具体SDK
线协议，再将不可信网络流归一化为严格事件；Agent Runtime负责持久化、Tool执行、Turn状态和恢复。

## 2. 需求背景

模型平台对消息、系统指令、Tool Call、SSE、Stop Reason、错误、缓存用量和计费字段采用不同协议。
如果Agent直接依赖SDK Chunk，历史、Session、Retry、Tool权限和客户端协议都会被单一供应商绑定。网络流
还可能出现截断JSON、身份漂移、重复终态、超大Frame、压缩炸弹、错误正文泄漏和“请求可能计费但没有
持久记录”等生产故障。

本模块采用Provider中立合同和供应商专用状态机：先把Agent历史映射为有界请求，再在SDK类型转换之前
验证原始SSE，只有完整终态通过后才释放Tool Call。每次HTTP尝试使用独立账本身份；用量、计费上下文
和价格保持三层事实，避免把Token数、价格估算和供应商账单混为一谈。

## 3. 设计目标与非目标

### 3.1 目标

1. Agent Runtime只依赖`ModelProvider`和Provider Event，不导入具体模型SDK；
2. 同一历史在OpenAI-compatible和Anthropic协议中保持文本、Tool配对和错误语义等价；
3. API Key、Header、原始错误正文和SDK对象不进入Session或公共事件；
4. 请求、响应、SSE Frame、Chunk、文本和Tool参数均有硬上限；
5. 原始SSE先严格校验，再交给可能执行类型转换的SDK；
6. Tool Call只在完整参数、唯一身份、合法名称、正确Stop Reason、完整Usage和流终态后释放；
7. Adapter先交付`ModelAttemptStarted`，Runtime持久化后才拉取下一事件并触发HTTP；
8. 仅在没有语义输出暴露时执行有界重试，已出现完整正文、Tool或终态后不重发（响应开始、思考、参数进度、正文开始与增量不算，ADR 0144第3、5版）；
9. 用量按Attempt累计快照记录，未知保持`null`，失败请求有完整用量时仍可计价；
10. 价格必须显式绑定实际模型、平台、地域、等级、模式、时间、输入阶梯和缓存TTL；
11. 成本报告可从Attempt与嵌入价格重算，未知、部分和完整三种结论不可混淆；
12. 取消、消费者提前退出和总超时都关闭Owned Stream，不在生成器清理阶段伪造持久收据。

### 3.2 非目标

1. 当前不支持OpenAI Responses API、Realtime、Batch API或SDK内置Agent/Tool Runner；
2. 当前不解析或发布Thinking/Reasoning正文；仅支持显式转发兼容端点思考开关；仍不支持Citations、图片、音频、结构化输出或服务器工具；
3. 不自动抓取实时价格，不把估算金额声明为供应商账单；
4. 不从Adapter类型、Base URL、请求模型别名或响应文案猜测计费平台；
5. 不提供全局并发限流、账户配额、Circuit Breaker或跨进程请求调度；
6. 不在Adapter内执行跨Profile Fallback；该能力由`product_config.SafeFallbackProvider`审计编排；
7. 不保证部分/未知Usage下的实际Token或费用硬上限；
8. 不保存原始HTTP请求、响应、SSE、错误Body或Debug Capture。

## 4. 术语、边界与固定上限

| 术语/边界 | 当前定义 | 影响 |
|---|---|---|
| Model Step | Agent Loop的一次Provider调用阶段 | 同一Step可有多个HTTP Attempt |
| Attempt | 一次可能发出HTTP的独立请求意图 | ID唯一，Step内Index连续；领域上限32，单Adapter配置上限5 |
| Semantic Exposure | 完整正文、Tool或完成事件已经交付Runtime（`persistent_output`） | 一旦发生，当前Adapter不再自动重试；正文开始与增量不算（ADR 0144第5版） |
| Usage Observation | 同一Attempt的累计用量快照 | 重复值不累加，后继不可回退 |
| Billing Metadata | 响应中观测到的等级、地域和缓存TTL分项 | 不是平台身份、价格或账单证明 |
| Price Snapshot | 宿主提供的不可变费率事实 | 需与Attempt摘要和计费上下文显式绑定 |
| Cost Report | 由Attempt和Price Binding纯计算的事后报告 | JSON重载时重新验证，不信任写入金额 |
| Request Intent | 已提交的`ModelAttemptStarted` | 证明准备发请求，不证明服务端收到或计费 |

| 资源 | 默认 | 配置范围/硬限制 |
|---|---:|---|
| 单次最大输出Token | 1024 | 1～1000000，且受Turn剩余Token约束 |
| 总请求超时 | 60秒 | 大于0且不超过3600秒，跨重试共用Deadline |
| 单次I/O等待 | 30秒 | 大于0且不超过300秒 |
| 单Adapter尝试数 | 2 | 1～5 |
| 退避基数 | 0.5秒 | 0～10秒，指数增长且受总Deadline限制 |
| 请求/响应字节 | 各2 MiB | 1 KiB～16 MiB |
| SSE Frame | 256 KiB | 128 B～1 MiB |
| 网络Chunk/SSE Frame数量 | 10000 | 1～100000，共用上限防止无语义Ping消耗 |
| Provider Event数量 | 10000 | Agent Runtime每Model Step硬限制 |
| 文本块 | 不超过128 | Agent Runtime和Anthropic Block均有界 |
| API Key | 无默认明文 | 非空可打印ASCII，最大8 KiB |

## 5. 模块上下文与数据流

```mermaid
flowchart LR
    Session[Session History] --> View[Context and Model History View]
    View --> Request[ModelRequest]
    Request --> Provider[ModelProvider Port]
    Provider --> OpenAI[OpenAI Chat Adapter]
    Provider --> Anthropic[Anthropic Messages Adapter]
    Provider --> Scripted[Scripted Provider]
    OpenAI --> HTTP1[Bounded HTTPX Transport]
    Anthropic --> HTTP2[Bounded HTTPX2 Transport]
    HTTP1 --> Wire1[OpenAI-compatible SSE]
    HTTP2 --> Wire2[Anthropic SSE]
    OpenAI --> Events[ProviderEvent v3]
    Anthropic --> Events
    Scripted --> Events
    Events --> Agent[Agent Runtime]
    Agent --> Session
    Session --> Cost[Pricing and Cost Report]
```

Context准备后的同一历史同时用于预算和Provider请求。具体Adapter只做协议映射、传输控制、状态机和
错误归一化；Agent Runtime将完成内容、Tool Call、Attempt、Usage和终态写入Session。Pricing/Cost不在
请求路径上自动扣费，而是读取已持久Attempt并与显式价格快照结合；它们不属于产品包，产品运行时不调用。

## 6. 组件职责与禁止边界

| 组件 | 主要职责 | 禁止承担 |
|---|---|---|
| `ModelProvider` | 提供统一异步事件流 | 操作Session、执行Tool、决定Turn恢复 |
| `OpenAIChatProvider` | Chat Completions请求、流解析和错误映射 | 假装支持Responses、SDK重试或工具执行 |
| `AnthropicProvider` | Messages请求、Block状态机和累计Usage | 接收Thinking签名、服务器工具或Assistant Prefill |
| `PROVIDER_KIND_TRAITS`（`config.py`） | 每种协议的静态特征：称呼、连接配置类、SDK模块名、自定义Header变量名、是否Chat Completions | 导入适配器或SDK；在运行期增删条目 |
| `provider_registry.create_provider` | 按协议种类调用登记的构造函数，适配器与代理传输在调用时才导入 | 把产品配置换算成连接配置、选择代理地址、插件发现 |
| `BoundedTransport/Stream` | 字节、Chunk、Frame、编码和资源关闭边界 | 解释业务Stop Reason或记录原始Body |
| `_history/messages_for` | Provider中立历史配对与规范化 | 修复未完成Item、缺失Tool Result或权限状态 |
| Chat/Anthropic Mapping | 工具别名、系统指令、消息和请求大小映射 | 改写Agent持久历史 |
| Chat/Anthropic Stream | 供应商专用流状态机 | 在不完整终态前释放Tool Call |
| Agent Attempt Reducer | 持久化Attempt/Usage并维护累计预算 | 推断未知计数或价格 |
| Pricing/Costs（位于`harnessix_evals`） | 严格价格、绑定和可重算估算 | 联网取价、汇率换算、账单认证 |
| `SafeFallbackProvider` | 产品层候选编排、全局Attempt Index和审计 | 在语义暴露后切换Provider |

## 7. 核心合同与重点字段

### 7.1 `ModelRequest`

| 字段 | 类型/约束 | 来源 | 语义与安全 |
|---|---|---|---|
| `thread_id`/`turn_id` | UUID | Agent Runtime | 审计与事件归属，不发送为Provider业务字段 |
| `step` | `int >= 1` | Turn投影 | 绑定Attempt、Usage和Tool Loop轮次 |
| `history` | 完成`Item`元组 | Model History View | 不允许未完成Item、未配对Tool或不支持内容 |
| `tools` | `ToolDescriptor`元组 | Runtime注册表 | 使用稳定别名发送，返回时映射回内部工具名 |
| `instructions` | 可空字符串，1～1000000字符 | Context Engine | OpenAI放首个System消息；Anthropic放`system`字段 |
| `budget` | `Budget` | Turn创建事实 | 约束总Token、输出字符和每步Tool Call |
| `consumed_usage` | 可空`Usage` | 当前Turn累计投影 | 仅宿主预算反馈；`None`兼容旧Provider，不代替Usage账本或输出配额 |
| `remaining_tokens` | 可空正整数 | Runtime预算 | 输出Token取其与Provider配置上限的较小值 |

### 7.2 Provider语义事件

| 事件 | 关键字段 | 约束/消费行为 |
|---|---|---|
| `ResponseStarted` | `response_id` | 每响应一次；身份必须与Usage观测一致 |
| `TextStarted` | `content_id` | 同Step唯一，最多128块 |
| `TextDelta` | `content_id/delta` | 仅直播并累计输出字符；不直接持久化Delta |
| `TextCompleted` | `content_id/text` | 必须等于累计Delta或作为无Delta完整终值 |
| `ToolCallCompleted` | Provider Call ID、内部Tool名、JSON Object参数 | ID唯一，数量和参数大小受Turn预算约束 |
| `ResponseCompleted` | 标准Finish Reason、总Usage | 必须与文本/Tool存在性及成功Attempt用量一致 |
| `ResponseFailed` | 固定Code、`retryable` | Runtime转为`provider_<code>`，不携带原始错误 |
| `ModelAttemptStarted` | ID、Step、Index、Provider、请求模型 | 必须先持久化，下一次拉流才允许发HTTP |
| `ModelUsageObserved` | Attempt、响应/实际模型、Usage、Billing | 累计后继，不得覆盖或回退已知事实 |
| `ModelAttemptFinished` | Attempt、Outcome、公开错误 | 完成流中位于Response终值前；异常关闭由Runtime补结算 |

`ResponseCompleted.finish_reason`支持`completed/tool_calls/max_output_tokens/content_filter/cancelled/unknown`。
只有前两种是当前普通Agent Loop正常完成；其余由Runtime转换为结构化失败，不自动伪装成功。

`delta.content`中的函数/参数标记、JSON或代码示例始终属于文字，不转为执行来源。
只有原生字段通过既有身份、参数和结束条件校验后才释放`ToolCallCompleted`；原生调用与同形正文并存
也不产生第二次调用。正文以wire `stop`结束映射为内部`completed`，不表示业务验收通过；
wire `tool_calls`却无原生调用按原`finish_tool_mismatch`拒绝且不重试。
重开与Replay不能将历史文字升级为工具效果，见[总体与详细设计](../changes/m09-r3-native-tool-text-boundary.md)。
[真实合成原生探针](../validation/native-tool-protocol-2026-10-08-v1/README.md)在固定北京Coder配置下两次native和
续页revision通过，未执行工具或使用客户代码；不构成旧失败归因、完整SDK或线上普遍可靠性认证。
后继[五工具、单system包配对](../validation/native-context-pair-2026-10-08-v1/README.md)两臂原生续页通过，
只能排除该合成样本的确定性失效说法。新增相同字节预消费/异步流正反例，要求原包装器实际观测DONE；
该原生文本边界切片的Models全量646项曾通过，不与历史644项叠加；后继类型化拒绝改造及独立验证见本模块当前增量。

### 7.3 错误分类

Provider失败Code固定为：`invalid_request`、`authentication`、`rate_limit`、`quota`、
`content_policy`、`provider_internal`、`transport`、`invalid_provider_output`、`context_overflow`、
`cancelled`和`unknown`。Adapter只基于SDK异常类型、状态码和受控错误类型字段映射，不持久化错误Body或
从任意服务端文案推断业务语义。

Chat已知帧、流状态及终态校验使用内部封闭原因，源码为[`_chat_errors.py`](../../src/harnessix/models/_chat_errors.py)。
原`ResponseFailed`与Turn通用消息保持不变，只有确认类型的`ModelAttemptFinished.error.message`附
`chat_protocol/v1:<reason>`；code/category/retryable、Usage、自动重试和Schema不变。
严格工具调用组全部通过后才释放；Usage明细通过原领域校验后才保存，不把非法计数变成完整用量。
未知异常、未覆盖的JSON/Framer失败、Anthropic和旧持久事件保持通用诊断。
不保存响应正文、身份或参数值；详见[总体与详细设计](../changes/m09-r3-chat-terminal-diagnostics.md)。

Chat传输失败复用原Attempt消息，附`chat_transport/v1:<reason>`固定低敏原因：HTTPX各类timeout、
connect/read/write/proxy/protocol failure及核验状态码408/409；SDK连接异常只检查一层受控cause。
直接原生`TimeoutError`只记`timeout_origin_unknown`，不证明async deadline；未知仍为通用消息。
原code/retryable、身份、Usage、重试、Schema和费用Guard不变，不保存异常字符串、URL、Header或Body。
旧事件不能追认HTTP429或限流；429仍沿用原分类，不从`provider_transport`推断。

## 8. 历史与请求映射

```mermaid
flowchart TD
    H[Completed Agent Items] --> Pair[Validate tool call and result pairing]
    Pair --> Canon[Provider neutral messages]
    Canon --> Alias[Readable tool aliases]
    Alias --> OAI[OpenAI messages and tools]
    Alias --> ANT[Anthropic messages blocks and tools]
    I[Prepared instructions] --> OAI
    I --> ANT
    OAI --> Size1[Canonical JSON byte limit]
    ANT --> Size2[Canonical JSON byte limit]
```

### 8.1 中立历史规则

1. 所有Item必须Completed；只接受User/Assistant文本、Tool Call和Tool Result；
2. Tool Call ID在历史中唯一，Result必须唯一配对，连续Result组不能被其他消息打断；
3. Assistant文本与同轮Tool Call聚合为一条中立Assistant消息；
4. Tool Result正文只包含`outcome/output/error/diff_artifact`的规范JSON；
5. 工具名只把ASCII字母、数字、下划线和连字符以外的字符替换为下划线并截到64字符；合法原名不变（ADR 0136）；
6. Tool Schema顶层必须为Object；目录内别名一一对应；请求JSON UTF-8字节不得超过配置上限。

同一目录内多个原名替换后相同时，合法原名保留自己的名字，其余改为“可读片段前55字符 + `_` + SHA-256(原名UTF-8)前8位”；
摘要不做Unicode规范化，映射只由目录内的名字集合决定。加后缀后仍相同或原名重复的目录在发送前整体拒绝。
持久`ToolCallContent.tool`仍是原内部名称，历史和当前目录使用同一份目录映射投影，不重写旧事件。
响应只能匹配当前反向目录，不回退注册原名、旧别名、大小写或正文工具标记。
别名不是隐私屏障或授权凭据，Descriptor描述本来就包含原工具名。
完整流程、字段、伪代码及失败边界见[原生工具身份与执行详设](../changes/m09-r3-native-tool-invocation.md)。

### 8.2 OpenAI-compatible映射

指令作为首个System消息；中立Tool消息映射为`role=tool`并绑定稳定Call ID；请求启用Streaming Usage。
输出Token参数可配置为`max_completion_tokens`或兼容端点需要的`max_tokens`。只有存在工具定义时才发送
`tools`与`parallel_tool_calls`。

### 8.3 Anthropic映射

Tool Result转换为User消息中的`tool_result` Block，连续同Role消息合并；Tool Call转换为Assistant
`tool_use` Block。历史必须以User开始并以User结束，不支持Assistant Prefill。指令使用独立`system`字段，
Thinking显式禁用；工具选择为Auto，并按能力设置是否禁用并行Tool。

## 9. Adapter与依赖倒置设计

```mermaid
classDiagram
    class ModelProvider {
      +stream(request, cancel) AsyncGenerator
    }
    class OpenAIChatProvider {
      +config
      +stream(request, cancel)
      +aclose()
    }
    class AnthropicProvider {
      +config
      +stream(request, cancel)
      +aclose()
    }
    class ScriptedProvider {
      +steps
      +requests
      +stream(request, cancel)
    }
    class ChatStream {
      +feed(chunk)
      +finish(seen_done)
    }
    class AnthropicStream {
      +feed(event)
      +finish()
    }
    ModelProvider <|.. OpenAIChatProvider
    ModelProvider <|.. AnthropicProvider
    ModelProvider <|.. ScriptedProvider
    OpenAIChatProvider --> ChatStream
    AnthropicProvider --> AnthropicStream
```

两个生产Adapter共享合同、历史工具别名、严格JSON、截止时间等待和有界传输概念，但保留独立SDK与流
状态机。Anthropic当前依赖HTTPX2类型，不能与OpenAI Adapter的HTTPX Client不安全混用。

包外代码不直接导入这两个Adapter：产品装配与冒烟验收调用`provider_registry.create_provider(kind, config, …)`，
由`PROVIDER_CONSTRUCTORS`里登记的构造函数在调用时导入对应的Adapter模块（ADR 0201）。包外需要按协议区别
对待的地方只查`config.PROVIDER_KIND_TRAITS`里的特征。新增协议的步骤见文首“新增一种模型协议的步骤”。

## 10. HTTP、端点与Secret边界

| 控制 | 当前实现 |
|---|---|
| Endpoint | 仅无User Info、Query、Fragment或空白的HTTPS URL；去除尾部斜线 |
| DNS/目标 | Adapter未做域名Allowlist或私网IP封锁；应由受管网络/产品配置约束 |
| Proxy | `trust_env=False`，不继承系统代理 |
| Redirect | `follow_redirects=False` |
| 压缩 | 请求`Accept-Encoding: identity`；响应Content-Encoding非Identity即拒绝 |
| 自定义Header | 检出`OPENAI_CUSTOM_HEADERS`/`ANTHROPIC_CUSTOM_HEADERS`即拒绝构造 |
| SDK重试 | 显式`max_retries=0`；只使用Harnessix可审计重试 |
| API Key | 环境变量引用或显式短生命周期注入；非空可打印ASCII，最大8 KiB |
| 错误Body | 通过有界流读取并关闭；只向上返回固定分类 |
| Client生命周期 | Provider拥有Client；`aclose`幂等关闭连接池，关闭后请求固定失败 |

产品配置层只持久`SecretReference(name, version)`，解析后构造Provider；可变Secret副本随后清零。SDK内部
不可变字符串副本持续到Provider Client关闭，因此Provider生命周期也是凭据驻留边界。

## 11. 供应商流状态机

```mermaid
stateDiagram-v2
    [*] --> Intent: ModelAttemptStarted delivered
    Intent --> Connecting: next generator pull
    Connecting --> RetriableFailure: retryable failure before exposure
    RetriableFailure --> Intent: attempts and deadline remain
    Connecting --> Response: valid response start
    Response --> Content: text or tool fragments
    Content --> Usage: cumulative usage observations
    Usage --> AttemptClosed: ModelAttemptFinished
    AttemptClosed --> Completed: valid response terminal
    Connecting --> Failed: nonretryable or exhausted
    Response --> Failed: any protocol or transport failure after exposure
    Content --> Failed: invalid identity order budget or JSON
    Completed --> [*]
    Failed --> [*]
```

### 11.1 OpenAI Chat状态机

原始SSE Frame先严格解析为`ChatCompletionChunk`，防止SDK把布尔或字符串宽松转换为计数。响应ID和实际
模型首次确定后不可漂移；只接受Choice Index 0，Usage只能在Finish Reason后以无Choice Chunk到达，
并要求输入加输出等于总量。Tool分片按连续Index聚合，非空ID/名称不可漂移，参数终值不是JSON Object的调用只被拒绝、不执行（见文末“当前增量：畸形工具参数只拒绝该次调用”）。
Chat名称的空字符串分片与缺省一样不更新已有名称；迟到的完整名称可补齐，最终仍缺名的调用只拒绝该次调用（[ADR 0157](../adr/0157-nameless-tool-calls-are-rejected-individually.md)）。
不猜名称或拼接不同非空名称；相关兼容边界及失败时点见[详细说明](../changes/m09-r3-chat-terminal-diagnostics.md#81-空名称增量兼容修正2026-10-10)。
成功结束还要求`[DONE]`、Finish Reason和完整Usage同时存在。

### 11.2 Anthropic状态机

严格顺序为Message Start → 有序Content Block Start/Delta/Stop → Message Delta → Message Stop。最多128个
Block；拒绝Citations、Thinking/未知Block、服务器工具容器、重复或未关闭Block。Usage是累计值，输入
总量由未缓存、缓存读和缓存写相加；Message Stop前必须能确定全部四类核心计数。Tool Call只在全部Block
关闭、终态Reason和Usage验证后一次性释放。

## 12. 尝试、重试与Fallback时序

```mermaid
sequenceDiagram
    participant A as Adapter
    participant R as AgentRuntime
    participant S as Session
    participant H as HTTP Provider
    A-->>R: ModelAttemptStarted
    R->>S: commit request intent
    R->>A: request next event
    A->>H: create streaming request
    alt retryable failure before exposure
      A-->>R: ModelAttemptFinished failed
      R->>S: commit attempt terminal
      A->>A: bounded backoff
      A-->>R: next ModelAttemptStarted
    else response exposed
      H-->>A: SSE response and content
      A-->>R: response text usage events
      R->>S: commit semantic and accounting facts
      A-->>R: ModelAttemptFinished
      A-->>R: ResponseCompleted or ResponseFailed
    end
```

单Adapter仅对被标记为Retryable且尚未暴露语义的错误重试，并与所有尝试共享总Deadline。当前OpenAI对
连接、超时、408/409/429和5xx等受控类别重试；Anthropic对连接、超时、限流、Overload/API错误等映射
重试。Adapter不解析`Retry-After`，使用配置的指数退避。

产品层Fallback进一步要求错误属于`transport/rate_limit/provider_internal`、尚未语义暴露、存在下一
候选且Fallback审计先持久化。`SafeFallbackProvider`重写各候选局部Attempt Index为Step内全局连续值，
并使用配置中的Provider ID；审计失败时返回原失败，不切换候选。

## 13. Attempt、Usage与Billing持久事实

```mermaid
flowchart LR
    Start[Attempt Started] --> Persist1[Session Event]
    Wire[Validated Provider Frames] --> Observe[Usage Observation]
    Observe --> Persist2[Session Event and Turn lower bound]
    Meta[Native billing metadata] --> Observe
    Persist2 --> Finish[Attempt Finished]
    Finish --> Persist3[Terminal Attempt]
    Persist3 --> Price[Explicit Price Binding]
    Price --> Cost[Recomputable Cost Report]
```

### 13.1 `ModelAttempt`

| 字段 | 约束 | 语义 |
|---|---|---|
| `attempt_id` | Thread内唯一UUID | 一次请求意图与所有Usage/终态的主键 |
| `step` | `>= 1` | 所属普通生成步骤；Compaction另绑定独立身份 |
| `index` | 1～32且Step内连续 | HTTP重试和跨Profile候选的全局顺序 |
| `provider` | 小写稳定标识 | Adapter类型或产品Provider ID，不等同计费商户 |
| `requested_model` | 严格模型标识 | 请求配置；不能用于替代实际模型计价 |
| `actual_model` | 可空严格标识 | 从合法响应观测；成功Attempt必须存在 |
| `response_id` | 可空严格标识 | 一旦观测不可改变；成功Attempt必须存在 |
| `usage` | `UsageObservation` | 同一Attempt的最后累计快照 |
| `billing` | `ResponseBillingMetadata` | 响应原生事实，不含平台身份和价格 |
| `status` | running/completed/failed/cancelled/interrupted | 只有Running没有`finished_at`；成功没有Error |
| `started_at/finished_at` | 带时区时间 | 价格窗口保守要求完整覆盖开始与结束 |

### 13.2 `UsageObservation`

`input_tokens`包含未缓存、缓存读取和缓存创建；`output_tokens`包含推理输出。三个输入分项互斥，全已知时
之和必须等于输入总量；推理输出不得超过输出总量。计数是严格非负整数，布尔、字符串或浮点不能转换。

`unknown`要求所有计数均为空；`partial`表示已有观测但不具备可信最终总量；`complete`必须具备输入和
输出总量。后继快照不能降低完整性、删除已知字段或回退计数；Complete之后只可补此前未知明细，不能
修改已知终值。

`Turn.usage`只按同一Attempt新旧总量差额累加，表示已观测消费下界。重复累计收据不重复计数，缺总量
时不从分项猜测预算。`UsageRecorded`仍是响应完整结束门禁；已有Attempt模式只校验成功Attempt总量并
推进步骤，不再次累加。

### 13.3 响应计费元数据

当前记录`service_tier`、`inference_geo`、5分钟与1小时缓存创建Token分项。标签只能从未知补齐且不可
漂移，计数累计不回退且不能超过已知缓存创建总量。OpenAI的`auto`不视为实际等级；Anthropic只有两个
TTL分项都完整覆盖缓存创建且仅一种为正时，才可解析为单一TTL。

## 14. 价格绑定与成本报告

本节描述的三个模块[`pricing.py`](../../packages/harnessix-evals/src/harnessix_evals/pricing.py)、
[`billing.py`](../../packages/harnessix-evals/src/harnessix_evals/billing.py)和
[`costs.py`](../../packages/harnessix-evals/src/harnessix_evals/costs.py)位于评测包`harnessix_evals`，不进入产品wheel；
产品包里没有调用方，使用者是[Evals模块](evals.md)的Campaign与Suite成本重算。它们读取的`ModelAttempt`、
`UsageObservation`和响应计费元数据仍由产品包定义和持久化（第13节）。

```mermaid
flowchart TD
    Attempt[Durable Model Attempt] --> Snapshot[CostAttempt Snapshot]
    Price[PriceSnapshot v1] --> Binding[PriceBinding]
    Host[Verified BillingContext] --> Resolve[Resolve observed context]
    Attempt --> Resolve
    Resolve --> Binding
    Snapshot --> Binding
    Binding --> Calc[Fixed point calculation]
    Calc --> Entry[AttemptCost]
    Entry --> Report[Cost Report v1 v2 or v3]
    Compaction[Compaction ledger] --> Report
```

### 14.1 `PriceSnapshot v1`

| 维度 | 约束/含义 |
|---|---|
| 来源 | HTTPS URL、版本名和内容SHA-256；未做数字签名或自动抓取 |
| Scope | 计费平台、实际模型、地域、服务等级、推理模式必须全部匹配 |
| 时间 | Attempt开始和结束都位于`[valid_from, valid_until)` |
| 输入阶梯 | 完整输入Token落在单一闭区间；一个快照代表一个阶梯 |
| 输入价格 | 全部输入统一费率，或未缓存/缓存读/缓存写三分项 |
| 缓存TTL | 分项价格可要求5m或1h；显式`null`表示费率确实与TTL无关 |
| 输出价格 | 按包含Reasoning的总输出计价，不再重复增加Reasoning子集 |
| 币种 | 仅USD或CNY；报告不做隐式汇率换算 |

费率是每百万Token的严格十进制字符串，内部转换为12位定点单价；乘Token后以10^-18货币单位求和，
不依赖全局Decimal Context，不在单Attempt内随意四舍五入。

### 14.2 绑定和未知原因

`PriceBinding`冻结Attempt摘要、价格摘要、完整Price Snapshot和可信`BillingContext`。实际模型、上下文、
时间、输入阶梯、分项或TTL缺失时返回`unknown`及固定原因；ID或摘要错绑属于非法输入而非Unknown。
失败、取消或中断Attempt只要Usage Complete，仍可以估算，不能将失败解释为免费。

### 14.3 Cost Report版本

| 版本 | 用途 |
|---|---|
| v1 | 普通生成Attempt和终态Turn |
| v2 | 加入Compaction Attempt、用途和压缩状态 |
| v3 | 支持`WAITING_INPUT`等0.8.3交互状态，并统一普通生成与Compaction |

报告对每个Attempt只计一次，按币种分别汇总。Turn未终结、存在未覆盖Step、Running/Unknown费用、开放
Compaction或`unaccounted_request_possible`时不能宣称Complete。报告反序列化会重算每个金额和汇总，
篡改已存Amount、Attempt、Binding或成员关系会被拒绝。

## 15. 正常、失败与崩溃恢复

```mermaid
sequenceDiagram
    participant R as AgentRuntime
    participant S as Session
    participant P as ModelProvider
    participant H as HTTP Service
    R->>P: stream request
    P-->>R: Attempt Started
    R->>S: commit intent
    R->>P: anext
    P->>H: send request
    H-->>P: response and usage
    P-->>R: normalized events
    R->>S: commit content usage and attempt terminal
    alt crash after intent or partial facts
      R-xS: process exits
      S->>S: reopen and mark open attempt interrupted
      Note over S,H: request is never automatically reissued
    else clean completion
      P-->>R: Response Completed
      R->>S: commit response usage gate
    end
```

### 15.1 正常完成

Provider完成原始流校验后先发`ModelAttemptFinished(completed)`，再发Text Completed、Tool Calls和
`ResponseCompleted`。Agent逐事件提交Attempt和语义Item，最终校验Finish Reason、文本块闭合、Tool Call
存在性及Usage一致。只有完整终态通过后，Tool Loop才执行已经持久化的调用。

### 15.2 Provider失败

本地历史、能力或请求大小失败发生在HTTP前，不创建虚假Attempt。HTTP请求阶段失败会先结算Attempt，
若符合零暴露重试条件再开始下一Attempt；最终`ResponseFailed`由Agent转换为固定`provider_*`错误。原始
异常、URL查询、Header和Body不进入Session。

### 15.3 取消、超时和消费者退出

`wait_for_io`把建连、每次`anext`和退避同时绑定总Deadline与Cancel Token。取消直接传播，不允许Adapter
在异步生成器`finally`中继续yield收据；Agent根据最后持久事实将Running Attempt结算为Cancelled或
Interrupted。Owned Stream在有界时间内关闭，清理故障不覆盖原取消或业务失败。

### 15.4 崩溃恢复

Attempt Intent已经提交但进程退出时，重开只把开放Attempt标记Interrupted，不自动重发模型HTTP。Usage
和Billing保留最后合法快照；没有观测继续是Unknown。该保守策略避免重复计费和重复Tool Call，代价是
需要显式终态Turn Retry创建新Turn。

## 16. 失败语义矩阵

| 场景 | Provider事件/Kernel错误 | Retryable | 请求/工具后果 |
|---|---|---:|---|
| History未完成、Tool未配对、Schema非法 | `invalid_request`/`provider_invalid_request` | 否 | 不发HTTP |
| Provider不支持Tool但请求含Tool语义 | `invalid_request` | 否 | 不发HTTP |
| 请求JSON超过配置上限 | `invalid_request` | 否 | 不发HTTP |
| API Key缺失/非法或自定义Header污染 | 构造时`ValueError`或产品诊断错误 | 否 | 不构造Client |
| 401/403或认证错误类型 | `authentication` | 否 | Attempt失败，不重试 |
| 配额/计费错误 | `quota` | 否 | Attempt失败，不重试 |
| 429 | `rate_limit` | 是 | 仅零暴露且有预算时重试 |
| 连接、408/409/504或超时 | `transport` | 是 | 仅零暴露且有预算时重试 |
| 5xx、Overload或API错误 | `provider_internal` | 是 | 仅零暴露且有预算时重试 |
| 响应压缩、字节/Frame/Chunk超限 | `invalid_provider_output` | 否 | 关闭流，不释放Tool |
| SSE JSON、顺序、身份、计数或终态非法 | `invalid_provider_output` | 否 | 保留先前合法Usage，不释放Tool |
| Context Window明确超限 | `context_overflow` | 否 | 交由Context/Compaction或显式Retry |
| Refusal/Content Filter | `content_policy`或`provider_content_filter` | 否 | 不执行Tool |
| 达到输出上限 | `provider_max_output_tokens` | 否 | 没有工具调用时由Runtime补发提示继续（开启恢复时，连续最多两次），否则Turn失败；不自动续写 |
| 正常结束但没有正文和工具调用 | 适配器照常完成；Runtime为`invalid_provider_output` | 否 | 同上：开启恢复时补发提示继续（ADR 0109第6版） |
| Provider Event超过10000 | `provider_event_limit` | 否 | 关闭流 |
| Agent输出字符/Tool Call超预算 | `model_output_too_large`/`tool_call_limit` | 否 | 已有事实保留，Turn失败 |
| 流缺少开始或完整终态 | `provider_stream_incomplete` | 否 | Runtime结算开放Attempt |
| 用户取消 | Cancelled Turn | 不适用 | 关闭流并结算Attempt |
| 宿主崩溃 | Attempt Interrupted | 否 | 不自动重发HTTP |

Retryable描述错误类别，不等于调用方可以无条件重发。Adapter、产品Fallback和终态Turn Retry各有独立
语义暴露、审计和身份边界。

## 17. 并发、生命周期与资源管理

1. 每个Provider Client可并发处理请求，每个Stream拥有独立解析状态；
2. Config在构造时JSON Round Trip冻结，活动请求不读取热变更配置；
3. 总Deadline在一次Adapter `stream`调用内跨建连、全部重试、读流和退避，不因新Task重置；
4. 每次I/O通过`CancelToken.run`托管，即使不同Task逐次调用`anext`也保持取消语义；
5. `BoundedStream`在SDK成功流和错误Body两条路径都关闭底层源；
6. Provider关闭后不能重开；Bundle关闭按逆序关闭所有候选，并保留首个关闭错误；
7. Agent Runtime每Thread串行化Turn状态，但不同Thread可共享Provider并发；
8. 当前没有Provider级Semaphore、账户QPS、全局Token Bucket或自适应背压。

## 18. 安全与隐私

| 资产/风险 | 当前控制 | 剩余风险 |
|---|---|---|
| API Key | 环境引用/版本化Secret、格式上限、自定义Header拒绝、Client关闭 | SDK内存字符串无法主动清零；环境变量仍可被同进程读取 |
| Endpoint污染 | HTTPS、无User Info/Query/Fragment、禁代理/重定向 | Adapter本身未限制域名、DNS解析结果或私网地址 |
| 错误泄漏 | 固定错误Code和消息、有界Body、无Raw持久化 | 调试器或同进程异常检查仍可能看到SDK对象 |
| Prompt与Tool结果 | 请求不持久Raw Wire；Session使用正式Item | HTTPS目标仍可看到完整请求；目标身份必须由产品安全配置保证 |
| 恶意SSE | 严格原始JSON、字节/Frame/Chunk/事件上限、状态机 | 供应商SDK升级可能改变类型和错误语义，需合同回归 |
| Tool Call注入 | 别名白名单、JSON Object、数量/字符预算、完整终态门禁 | 参数业务安全仍由Tool Schema、Policy、Approval和Sandbox负责 |
| 计价误归因 | 实际模型和显式平台上下文绑定，未知不填零 | Price来源未签名，也未与供应商账单自动核对 |
| Prompt Injection | 模型输入由Context分层，Tool执行另有权限边界 | Provider输出和历史内容仍可能包含恶意建议 |

Model ID、Response ID、Usage和计费标签属于可审计元数据，但仍不应作为高基数Metric标签。Secret、Prompt、
历史、Tool参数、原始响应和价格来源中的查询信息不得写入通用日志。

## 19. 可观测性与运维

Agent Runtime围绕Model操作发Span，并在Usage事件提交后按输入/输出差额记录Token Metric；持久Attempt
Event才是审计权威，Metric在“提交后、发送前”崩溃时可能少报，不具备Exactly Once。错误指标只使用
固定Provider分类，不能带URL、模型响应正文、API Key、请求ID或Tool参数。

Cost Report适合作为可重放的任务级证据，但不是在线账单。生产运维仍需补充低基数的Provider/Profile、
结果分类、Attempt数、首Token延迟、总延迟、输入/输出Token桶和Fallback次数；模型名若可由用户配置，
不应直接成为无限基数标签。当前没有账户级限流、实际账单对账、价格更新服务和Provider SLO。

## 20. 核心业务逻辑伪代码

```text
adapter_stream(request, cancel):
    validate and map completed provider-neutral history
    require capabilities and canonical request bytes within config
    deadline = monotonic_now + total_timeout
    for local_index in configured_attempts:
        yield attempt_started before any HTTP side effect
        wait until consumer requests next event
        try:
            create SDK stream with bounded transport and no SDK retries
            require SSE content type
            for each bounded and strictly validated vendor event:
                update vendor-specific state machine
                yield normalized response, usage, text deltas as allowed
            validate complete stop reason, usage, identities and transport terminator
            yield attempt_finished completed
            yield final text, tool calls and response_completed
            return
        except cancellation:
            close stream and rethrow for runtime settlement
        except sanitized error:
            close stream
            yield attempt_finished failed
            if semantic exposure or not retryable or exhausted or deadline: yield response_failed
            else await bounded exponential backoff

consume_provider_events(request):
    persist every attempt event before requesting the next generator value
    require response and content state ordering
    persist completed text and tool calls; live deltas are not durable
    reject tool calls until complete provider terminal validation
    update turn usage only by cumulative attempt deltas
    on exception, cancel or crash recovery: close any running attempt without reissuing HTTP

estimate_cost(attempt, price, verified_context):
    bind exact attempt digest and immutable price digest
    merge only verified direct-provider response facts without guessing proxy identity
    if usage, model, scope, time, band, details or TTL unknown: return fixed unknown reason
    calculate integer fixed-point lines without double-counting cache or reasoning subsets
    recompute report membership, per-currency totals and completeness on load
```

## 21. 源码与测试双向映射

| 设计元素 | 源码 | 关键符号 | 测试 | 关键测试函数 | 证明内容 |
|---|---|---|---|---|---|
| Provider端口与事件 | [`contracts.py`](../../src/harnessix/models/contracts.py) | `ModelRequest`、`ProviderEvent`、`ModelProvider` | [`provider.py`](../../tests/contracts/provider.py) | `ProviderContract.test_text_and_usage`、`test_tool_fragments` | 双Adapter统一语义 |
| History配对 | [`_history.py`](../../src/harnessix/models/_history.py) | `messages_for`、`tool_alias` | [`test_chat_mapping.py`](../../tests/models/test_chat_mapping.py) | `test_parallel_history_and_stable_aliases`、`test_invalid_history_fails_explicitly` | 配对、并行组和稳定别名 |
| 目录别名映射 | [`_history.py`](../../src/harnessix/models/_history.py) | `tool_aliases`、`wire_directory`、`wire_aliases` | [`test_tool_alias_identity.py`](../../tests/models/test_tool_alias_identity.py) | `test_names_that_collide_after_replacement_get_a_short_exact_suffix`、`test_catalog_without_a_one_to_one_alias_mapping_is_rejected` | 可读别名、冲突后缀和一一对应 |
| OpenAI请求映射 | [`_chat_mapping.py`](../../src/harnessix/models/_chat_mapping.py) | `build_request` | [`test_chat_mapping.py`](../../tests/models/test_chat_mapping.py) | `test_instructions_are_a_separate_leading_system_message`、`test_explicit_thinking_mode_is_forwarded_as_provider_extra_body`、`test_invalid_request_is_rejected_before_network` | System、Tool、显式思考开关和请求预算 |
| Anthropic请求映射 | [`_anthropic_mapping.py`](../../src/harnessix/models/_anthropic_mapping.py) | `build_request` | [`test_anthropic_mapping.py`](../../tests/models/test_anthropic_mapping.py) | `test_parallel_results_form_one_user_message`、`test_instructions_use_anthropic_system_field` | Block结构和消息角色 |
| HTTP配置 | [`config.py`](../../src/harnessix/models/config.py) | `ModelHTTPConfig`、`ChatCapabilities` | [`test_openai_chat.py`](../../tests/models/test_openai_chat.py)、[`test_anthropic_mapping.py`](../../tests/models/test_anthropic_mapping.py) | `test_endpoint_constraints`、`test_https_endpoint_constraints` | HTTPS、能力和数值边界 |
| 协议种类注册表 | [`config.py`](../../src/harnessix/models/config.py)、[`provider_registry.py`](../../src/harnessix/models/provider_registry.py) | `ProviderKind`、`PROVIDER_KIND_TRAITS`、`PROVIDER_CONSTRUCTORS`、`create_provider` | [`test_provider_registry.py`](../../tests/models/test_provider_registry.py)、[`test_provider_kind_registry.py`](../../tests/governance/test_provider_kind_registry.py)、[`test_provider_kind_extension.py`](../../tests/product_runtime/test_provider_kind_extension.py) | `test_each_kind_builds_its_own_adapter_with_the_given_config`、`test_importing_the_registry_loads_no_adapter_and_no_sdk`、`test_no_kind_literal_outside_the_models_package`、`test_product_runtime_builds_the_new_kind_from_the_shared_connection_fields` | 登记一致、SDK按需加载、包外无协议分支、第三种协议只需登记（ADR 0201） |
| Secret读取 | [`_provider_io.py`](../../src/harnessix/models/_provider_io.py) | `read_key`、`validate_key` | [`test_openai_chat.py`](../../tests/models/test_openai_chat.py) | `test_configuration_fails_without_exposing_credentials` | Key格式和Header污染隔离 |
| 有界传输 | [`_bounded_http.py`](../../src/harnessix/models/_bounded_http.py) | `BoundedStream`、`BoundedTransport` | [`test_openai_chat.py`](../../tests/models/test_openai_chat.py) | `test_wire_budgets`、`test_compressed_response_rejected`、`test_error_response_body_is_bounded_and_closed` | 字节/Frame/Chunk和关闭 |
| OpenAI流状态 | [`_chat_stream.py`](../../src/harnessix/models/_chat_stream.py) | `ChatStream.feed`、`finish` | [`test_openai_chat.py`](../../tests/models/test_openai_chat.py) | `test_invalid_arguments_reject_only_that_call`、`test_malformed_wire`、`test_kernel_tool_loop_pairing_usage_and_replay` | 工具、终态和Replay |
| Anthropic流状态 | [`_anthropic_stream.py`](../../src/harnessix/models/_anthropic_stream.py) | `AnthropicStream.feed`、`finish` | [`test_anthropic.py`](../../tests/models/test_anthropic.py) | `test_bad_tool_json_never_releases_call`、`test_invalid_protocol`、`test_cumulative_usage_includes_caches_without_double_counting` | Block、Usage和工具门禁 |
| Adapter重试与模型预检 | [`openai_chat.py`](../../src/harnessix/models/openai_chat.py)、[`anthropic.py`](../../src/harnessix/models/anthropic.py) | `probe_model_availability`、`stream`、`_failure` | [`test_openai_chat.py`](../../tests/models/test_openai_chat.py)、[`provider.py`](../../tests/contracts/provider.py) | `test_model_availability_probe_is_read_only_and_exact`、`test_model_availability_probe_honors_pre_cancel`、`test_model_availability_probe_obeys_io_timeout`、`test_error_codes_and_bounded_retry` | 无推理目录检查、取消/期限、零暴露重试和错误分类 |
| 流式静默期限 | [`_provider_io.py`](../../src/harnessix/models/_provider_io.py)、[`_bounded_http.py`](../../src/harnessix/models/_bounded_http.py)、[`_anthropic_http.py`](../../src/harnessix/models/_anthropic_http.py) | `StreamSilence`、`TRANSFER_ACTIVITY`、`tool_call_started` | [`test_stream_silence.py`](../../tests/models/test_stream_silence.py) | `test_silence_after_a_tool_call_starts_waits_for_the_arguments`、`test_silence_before_any_tool_call_is_still_a_read_timeout`、`test_any_bytes_count_as_activity_before_a_tool_call`、`test_the_request_deadline_still_bounds_a_started_tool_call` | 工具调用开始前后的静默规则与总期限（ADR 0166） |
| 取消和资源关闭 | [`_provider_io.py`](../../src/harnessix/models/_provider_io.py) | `wait_for_io` | [`provider.py`](../../tests/contracts/provider.py) | `test_cancel_closes_blocked_stream`、`test_consumer_exit_closes_stream` | 全等待点取消和Owned Stream |
| Attempt/Usage合同 | [`usage.py`](../../src/harnessix/domain/usage.py) | `UsageObservation`、`ModelAttempt`及三类Event | [`test_attempt_usage.py`](../../tests/models/test_attempt_usage.py) | `test_native_usage_details_and_alias_identity`、`test_duplicate_cumulative_report_is_not_added_twice` | 累计、身份和不双记 |
| Attempt崩溃恢复 | [`runtime.py`](../../src/harnessix/agent/runtime.py) | `_sample_events`、`_finish` | [`test_attempt_crash_recovery.py`](../../tests/models/test_attempt_crash_recovery.py) | `test_sdk_crash_preserves_attempt_and_never_reissues_request` | 意图先提交和不重发 |
| Billing元数据 | [`_billing.py`](../../src/harnessix/models/_billing.py)、[`billing.py`](../../packages/harnessix-evals/src/harnessix_evals/billing.py) | `merge_billing`、`resolve_billing_context` | [`test_billing_metadata.py`](../../tests/models/test_billing_metadata.py) | `test_usage_and_metadata_commit_atomically_and_omission_keeps_fact`、`test_anthropic_drift_preserves_previous_metadata_and_usage` | 同事件、后继和冲突 |
| 价格合同 | [`pricing.py`](../../packages/harnessix-evals/src/harnessix_evals/pricing.py) | `PriceSnapshot`、`BillingContext`、`content_digest` | [`test_pricing.py`](../../tests/models/test_pricing.py) | `test_price_roundtrip_and_digest_are_content_bound`、`test_fixed_point_cost_is_exact_independent_of_decimal_context` | 快照绑定和定点精度 |
| Attempt计价 | [`costs.py`](../../packages/harnessix-evals/src/harnessix_evals/costs.py) | `bind_price`、`estimate_attempt` | [`test_pricing.py`](../../tests/models/test_pricing.py) | `test_complete_usage_is_priced_even_when_attempt_failed`、`test_unknown_attempts_never_become_zero` | 失败计价和未知非零 |
| Turn成本报告 | [`costs.py`](../../packages/harnessix-evals/src/harnessix_evals/costs.py) | `build_cost_report`、`CostReportV3` | [`test_costs.py`](../../tests/models/test_costs.py)、[`test_compaction_costs.py`](../../tests/models/test_compaction_costs.py) | `test_retries_count_attempts_not_usage_observations`、`test_possible_unaccounted_request_prevents_complete_cost_claim` | 重试、Compaction和完整性 |
| 端到端成本 | [`costs.py`](../../packages/harnessix-evals/src/harnessix_evals/costs.py) | `COST_REPORT_ADAPTER` | [`test_cost_integration.py`](../../tests/models/test_cost_integration.py) | `test_real_sdk_to_durable_cost_report_replay` | SDK到Session再到重算报告 |
| 安全Fallback | [`runtime.py`](../../src/harnessix/product_runtime/provider_bundle.py) | `SafeFallbackProvider.stream` | [`test_runtime.py`](../../tests/product_runtime/test_runtime.py) | `test_zero_exposure_failure_falls_back_with_global_attempts_and_audit`、`test_never_falls_back_after_response_or_tool_exposure` | 审计先行和暴露边界 |
| Scripted测试端口 | [`scripted.py`](../../src/harnessix/models/scripted.py) | `ScriptedProvider`、`FakeProvider` | [`test_runtime.py`](../../tests/agent/test_runtime.py)、[`test_server_sdk.py`](../../tests/app_server/test_server_sdk.py)、[`test_controller_interactions.py`](../../tests/product_ui/test_controller_interactions.py) | Agent Runtime与产品交互测试套件 | 无网络确定性事件脚本；人为延时由`CancelToken.run`托管，取消立即回收Sleep而非等待延时结束 |

### 21.1 推荐源码阅读路线

1. 从[`contracts.py`](../../src/harnessix/models/contracts.py)和
   [`tests/contracts/provider.py`](../../tests/contracts/provider.py)理解Provider中立边界；
2. 读`_history.py`及两个Mapping，掌握同一Agent历史如何映射为两种协议；
3. 读`_bounded_http.py`、`_provider_io.py`，建立HTTP、Secret、Deadline和取消边界；
4. 分别阅读`_chat_stream.py`和`_anthropic_stream.py`，对照非法流测试画出状态机；
5. 读两个Provider的`stream`，重点跟踪Started → HTTP → Exposure → Retry → Finished顺序；
6. 转到`agent/usage.py`、Reducer和`AgentRuntime._sample_events`理解持久账本；
7. 最后读评测包`harnessix_evals`里的`pricing.py`、`billing.py`和`costs.py`，区分响应事实、可信上下文、费率和估算结果。

## 22. 测试设计与验收标准

| 层级 | 必测内容 | 证据 |
|---|---|---|
| 统一合同 | 文本、Tool分片、坏流、错误、重试、取消、消费者退出 | `tests/contracts/provider.py`由两个Adapter复用 |
| Wire/SDK | 任意UTF-8分片、SSE换行、状态码、错误Body、压缩、传输预算 | `test_openai_chat.py`、`test_anthropic.py` |
| 映射 | 历史角色、Tool配对/别名、系统指令、能力和请求大小 | 两个Mapping测试 |
| 尝试账本 | HTTP前意图、累计Usage、响应身份、失败/取消/超时和重试 | `test_attempt_usage.py` |
| 崩溃 | Started/Usage/Finished每个进程退出切点、不重发 | `test_attempt_crash_recovery.py` |
| Billing | 等级、地域、TTL分项、后继、冲突和同事件持久化 | `test_billing_metadata.py`、`test_billing_context.py` |
| Pricing | 严格十进制、时间/阶梯/TTL、固定点、摘要、防错绑 | `test_pricing.py` |
| Cost | 重试、未知、跨币种、报告重算、Compaction和交互状态 | `test_costs.py`、`test_compaction_costs.py` |
| 集成 | 两个真实SDK路径到Session、成本报告和Replay | `test_cost_integration.py` |
| 产品 | Profile/Secret/Fallback图、审计、关闭和配置切换 | `tests/product_runtime`、`tests/product_config` |

当前`tests/models`包含483项测试。Models变更还必须运行Provider合同、Agent Attempt/Session、Context模型
历史、Product Config Fallback及全量`make check`。Wire测试使用真实SDK和受控HTTP Transport，不以直接
构造归一化成功事件替代协议验证；发布兼容结论还需0.9.6真实平台Smoke证据。

## 23. 已知限制、风险与后续工作

| 项目 | 当前影响 | 后续归属 |
|---|---|---|
| 仅Chat Completions与Messages | 缺OpenAI Responses、原生推理、多模态和结构化输出 | 1.x按真实任务与官方合同独立设计 |
| Provider真实Smoke证据有限 | 离线SDK通过不能证明所有线上兼容端点 | R3有限配置认证；更多模型/地域矩阵延期1.1+ |
| Base URL只做HTTPS语法校验 | 恶意配置仍可指向私网或错误目标 | 0.9.4目标身份、DNS和受管出口 |
| 无全局限流/Circuit Breaker | 大量C端并发可能触发平台限流和雪崩 | 0.9.3容量基准后设计调度层 |
| 部分/未知Usage无法硬限费用 | 已知Token预算只是消费下界 | 0.9.2/0.9.6预算与账单证据 |
| 不读取`Retry-After` | 限流退避可能过短或过长 | 需版本化、安全解析并经故障测试 |
| Price Snapshot由宿主提供且未签名 | 来源URL和摘要不能证明费率真实性 | 0.9.6价格来源与账单核对流程 |
| 无实时价格目录、税/折扣/汇率 | Cost Report只能做显式快照估算 | 商业计费系统独立边界 |
| SDK Client持有不可变Key字符串 | 关闭前无法可靠清零内存副本 | 0.9.4Secret生命周期审计 |
| 无Raw Wire诊断 | Chat已知帧、流状态与终态条件有低敏原因；未覆盖失败仍为通用消息 | 不采集正文，旧请求原因不得补推 |
| 默认Provider配置不支持热重载 | 活动Turn使用旧Bundle直到重启 | 当前有意保持可复现；后续需独立迁移语义 |

Provider协议、Usage和Cost事实属于本文；Agent Loop消费规则见[Agent Runtime模块设计](agent.md)，Context
输入构造见[Context模块设计](context.md)，Profile/Secret/Fallback的选择与状态机由
[Product Runtime模块设计](product-runtime.md)维护，持久审计的合同与存储由[Product Config模块设计](product-config.md)维护。里程碑文档只索引当前结论，不复制维护这些状态机。

## 24. 变更记录

| 文档版本 | 代码版本 | 日期 | 变更摘要 |
|---|---|---|---|
| 45 | `bd8eee59` 增量 | 2026-12-05 | 协议种类的类型、静态特征表（`config.PROVIDER_KIND_TRAITS`）与构造函数注册表（`provider_registry.create_provider`）集中在本包；包外不再按协议种类分支，结构门禁`test_provider_kind_registry.py`保证；`proxy.py`的`httpx2`改为按需导入；行为、Schema与文案不变（ADR 0201） |
| 44 | Beta删除兼容代码（第一批）增量 | 2026-11-30 | 删除没有任何代码引用的`tool_result_text.TOOL_RESULT_TEXT_VERSION`；渲染规则与发给模型的文本不变 |
| 42 | ADR 0179增量 | 2026-11-28 | 补丁成功结果的文本渲染认得v3：`notes`逐条以`note: `开头，排在文件摘要之后、Diff之前；形状不符时照旧退回JSON |
| 41 | `d82e71cc` 增量 | 2026-11-18 | 文本渲染按`artifact_omitted`的原因说明完整正文未保存，新增`protection_limit`（ADR 0174） |
| 40 | ADR 0171增量 | 2026-11-18 | `ResponseCompleted.tool_call_truncated`标出输出上限截断的工具调用（`_chat_stream.finish`） |
| 39 | `39e1e1bf` 增量 | 2026-11-15 | 正文开始与正文增量也算可作废事件，正文写到一半断开的请求照常有界重试（ADR 0144第5版） |
| 38 | `2d72f2c0` 增量 | 2026-11-15 | 文本渲染对带`artifact_omitted`的截断结果说明完整正文未保存（ADR 0163） |
| 37 | 第二轮合入 | 2026-11-14 | 文档版本27～29随第二轮分支合入主线，与第30～36版并存：可读工具别名、目录拒绝在模型线协议上的英文反馈、说明随历史持久化（ADR 0136、0132）；序号空缺按到达的调用成组（第29版）保留，没有正文的响应沿用第31版，第二轮不另作处理 |
| 36 | `8b07c214` 增量 | 2026-11-13 | 断开前只交付过响应开始、思考增量、工具参数进度与用量的请求照常有界重试，两个适配器共用`_provider_io.persistent_output`（ADR 0144第3版） |
| 35 | `f24afce5` 增量 | 2026-11-13 | 名称缺失、为空或超长的工具调用只拒绝该次调用，不再使整个请求以`tool_name_unknown`失败；两个流式适配器一致，超长名称不保留原文（`_tool_names.py`，ADR 0157） |
| 34 | `a22e64ee` 增量 | 2026-11-13 | 新增Provider事件`ToolArgumentsProgress`（累计UTF-8字节数与工具名，没有内容）；OpenAI Chat与Anthropic两个流式适配器在收到工具参数片段时经`_progress.ArgumentProgress`上报，第一批立即、之后每满256字节（ADR 0156） |
| 33 | `74b08375` 增量 | 2026-11-12 | `OpenAIChatConfig.reasoning_effort`：随开启思考的请求在顶层思考格式下发送强度档位，与`thinking_budget`二选一；`thinking_budget`不再要求`max_completion_tokens`（百炼`max_tokens`只限制正文）（ADR 0146） |
| 32 | `151ab594` 增量 | 2026-11-12 | `ModelHTTPConfig.max_attempts`上界由5放宽到6，配合向导的“首次请求加至多5次重试”（ADR 0144）；重试逻辑不变 |
| 31 | `e5141ec7` 增量 | 2026-11-12 | 正常结束的空响应不再由适配器判为协议错误，改由Runtime一处判定并可补发提示继续；删除`semantic_output_missing`（ADR 0109第6版） |
| 30 | `cf52cadc` 增量 | 2026-11-12 | 畸形或截断的工具参数对所有端点都只拒绝该次调用，不再使整个Turn失败（ADR 0109第5版）；文档版本27～29由round-2分支使用 |
| 29 | `2d8f5c92` 增量 | 2026-11-12 | 开启`repair_tool_arguments`时工具调用序号空缺按到达的调用成组（ADR 0109第4版） |
| 28 | `57dd7d7f` 增量 | 2026-11-11 | `notes_in_history`：说明随历史持久化时各映射不再逐请求附加；持久目录说明正文`tool_catalog_update`（ADR 0132） |
| 27 | `feat/r2-guard` | 2026-11-11 | 出站历史映射把完成守卫判为不是答复的结构化乱码换成短占位（ADR 0124第2版） |
| 26 | `1d857b39` 增量 | 2026-11-10 | 兼容端点的`reasoning_content`转为`ReasoningDelta`事件，只供界面预览 |
| 25 | `bd5224e8a5c3cb1e63ee0de61df86d2205cb9f77` | 2026-11-10 | 同步主线：工具结果文本支持命令输出预览v4，去除了终端转义序列时注明“terminal escape sequences removed”，内容为空且未截断的流不再显示；纯文本回复在输出上限处截断改由运行时的截断恢复处理（ADR 0109第3版） |
| 22 | `feat/p0-beta-readiness` | 2026-11-09 | HTTP错误响应或连接未建立的尝试报告完整零用量；重试遵循`Retry-After`，上限60秒 |
| 21 | `6dca857c7d1e9c4352e37a5043f225007289692b` | 2026-11-09 | 新增显式`private_network_endpoint`：声明后允许内网地址明文HTTP，公网地址仍须HTTPS；默认值不进入序列化 |
| 12 | 设计基线`36a6b554` | 2026-10-09 | 为原Chat流阶段拒绝补齐封闭诊断；不改变协议接收、Usage、工具释放、重试和预算停止规则 |
| 6 | 设计基线`850c7ba` | 2026-09-30 | 内部封闭Chat终态原因、原Attempt持久诊断及严格工具组原子释放 |
| 4 | `684a17ecc013549e3472978f1c0e8c1eca4db92e` | 2026-09-13 | 记录Scripted Provider协作取消实现及[CI 34727612571](https://github.com/carrie1988/Harnessix/actions/runs/34727612571)全矩阵验收 |
| 3 | `35e9e889f78534fd8866f76cfe24d936b08d345d` | 2026-09-13 | 明确Scripted Provider延时遵循协作取消合同，为App Server关闭和Product UI Cancel提供确定性测试端口 |
| 2 | `ac803fca1dcfc8edf76c41c8c0e474b9533282f1` | 2026-09-12 | 链接DOC-1.4 Product Config现行设计 |
| 1 | `00e2b816078f52c10849a65efddb36e84a538eef` | 2026-09-12 | DOC-1.3 Wave A Model Runtime模块设计初版 |

## 25. 有界思考配置：输出上限包含推理，不发布推理正文

官方[Chat参数与用量定义](https://help.aliyun.com/zh/model-studio/qwen-api-via-openai-chat-completions/)
说明：Qwen的`max_tokens`只限制回答，`max_completion_tokens`限制推理加回答；
`completion_tokens`已包含`reasoning_tokens`，后者只是子集。不能只开启思考而保留回答专用上限。

| 字段／端口 | 正式约束与源码 |
|---|---|
| `thinking_budget` | [`OpenAIChatConfig`](../../src/harnessix/models/config.py)新增可选上限1～262144；要求显式开启思考、整体输出参数，且低于配置输出上限 |
| 未设置思考预算 | 不发送、不序列化新字段；原配置、指纹与默认模式保持。三个关联Schema只新增可选字段 |
| 出站预算 | [`build_request`](../../src/harnessix/models/_chat_mapping.py)复用原整体输出收缩；思考上限取配置与本请求输出减1的较小值；不足2 Token在I/O前拒绝，不扩大任务预算 |
| 用量账目 | 原[`ChatStream`](../../src/harnessix/models/_chat_stream.py)保留完整`completion_tokens`及推理子项，原Attempt与累计预算不重复相加 |
| 推理正文 | 不转为Text Item，不进入Session或回传历史；不是新增公共Reasoning Item或原生推理接口 |
| 截断与超额 | `length`仍失败，完整usage仍入账；累计Token达到上限后不调度工具，不按预算截断真实费用 |

```text
严格配置 → 原出站映射与字节估算 → SDK合并扩展字段 → 原SSE解析
→ 完整usage与推理子项入账 → 原累计预算检查 → 才能执行工具
推理正文不发布；失败／取消仍走原资源关闭、Attempt及Replay链
```

[正式SDK回归](../../tests/models/test_openai_chat.py)覆盖1024思考／4096整体输出、隐藏推理正文、
正常与length终态、SQLite及Replay；完整工具提案在49999／50000／50010累计Token分别执行1／0／0次，
4106输出全额计入、不增加50K硬上限。[映射负控](../../tests/models/test_chat_mapping.py)覆盖错型、
不兼容参数、回答余量及逐请求收缩；[输入估算](../../tests/models/test_provider_input_budget.py)覆盖SDK实际出站字节。
扩大回归1738通过／4失败／0跳过；四项旧重试预期在修改前独立源码快照同样失败，原FAIL保留，
未放宽未知费用停止规则。Mypy 554源文件、Schema及Ruff通过；这不是全量发布门禁通过。

独立SWE配置v5显式启用有界思考，旧v2/v3/v4仍非思考。API最多10 Token容差仅进入费用尾差
和未决请求预留；不放宽50K/16次，也不重新分类原失败。完整配置与实验边界见
[SWE-bench诊断设计](../changes/swebench-adapter-verified-25-pilot.md#独立有界思考配置配对诊断非正式成绩)。


## v37 摘要投影声明

[`CompactionSummaryProjection`](../../src/harnessix/models/contracts.py)是可选内部纯能力合同，
Chat/Anthropic声明Native JSON string投影；不会改变公共ModelRequest/Event或旧SDK协议。
完整wire估算复用现有Provider mapper，未声明者保留旧路径；ASCII预留证明wire覆盖，不是实际Token节省。
对应[详细设计](../changes/swebench-adapter-verified-25-pilot.md#v37完整-wire-预付与调查收尾对照默认关闭)及
`test_compaction_wire_prepay`。

## v38 当前目录反馈

有工具历史时广告当前wire alias及choice，历史与拒绝哨兵不恢复权限；纯历史前缀不生成虚构空目录说明，真实反馈完整收费。
详见[实现与验证](../changes/swebench-adapter-verified-25-pilot.md#v38保留定点读取及当前目录边界)。

## 当前增量：DeepSeek兼容端点

- `OpenAIChatConfig.thinking_format="thinking_type"`时思考开关以`extra_body={"thinking": {"type": "enabled"|"disabled"}}`发送
  （默认仍为DashScope的`enable_thinking`）；该格式要求显式开关且不支持思考预算。DeepSeek思考模式带工具时须完整回传
  `reasoning_content`，当前历史不保存该字段，故评测固定关闭思考。
- 用量帧同时含`prompt_cache_hit_tokens`与`prompt_cache_miss_tokens`、二者为非负整数、合计等于`prompt_tokens`且命中等于
  `cached_tokens`时，视为自动前缀缓存的完整拆分：缓存创建记0、未缓存为未命中数；任一条件不成立仍为未知并失败关闭。
- 部分兼容端点（如DeepSeek）把`usage`放在携带`finish_reason`的末个分片中，而非独立的空`choices`分片。流解析先处理该分片的
  choice、确认其已结束，再接受用量；用量出现在未结束分片、或结束之后的分片仍为`usage_shape_or_order_invalid`。
- `OpenAIChatConfig.connect_retries`（0～5，默认0且不序列化）传给`httpx.AsyncHTTPTransport(retries=…)`：只在TCP连接或TLS握手失败时
  重连，HTTP请求尚未发出，不产生新的模型尝试、计费或重采样；请求发出后的任何失败仍按原无重试策略处理。
- `OpenAIChatConfig.proxy_url`（默认None且不序列化）：显式本机HTTP代理（仅`http://127.0.0.1|localhost|[::1]:端口`，无凭据），
  传给`httpx.AsyncHTTPTransport(proxy=…)`；客户端仍`trust_env=False`，不读取环境代理变量。`AnthropicConfig.proxy_url`规则相同，
  传给`httpx2.AsyncHTTPTransport(proxy=…)`。产品配置经`ProviderDefinition.proxy_url`（向导`--proxy-url`）设置。
- 产品代理选择（[`proxy.py`](../../src/harnessix/models/proxy.py)，ADR 0014修订）：显式`proxy_url`优先，否则读取`HTTPS_PROXY`/`HTTP_PROXY`
  并遵守`NO_PROXY`（`*`或域名后缀）；本机与自托管端点直连；SOCKS不支持，由`doctor`提示。选定的代理只在内存中，经注入的Transport生效。
- `OpenAIChatConfig.repair_tool_arguments`（默认关闭、不序列化）：工具参数严格解析失败时只尝试两类唯一、保意图的修复——
  字符串内原始控制字符（`json.loads(strict=False)`）与非法反斜杠转义（按字面量转义）；截断、括号不配、重复键、非有限数值不修复，
  该调用成为`invalid_arguments_json`拒绝（见文末“当前增量：畸形工具参数只拒绝该次调用”）。
- `OpenAIChatConfig.tool_result_format`（默认`json`、不序列化）：`text`时工具结果的线上正文由
  [`tool_result_text.py`](../../src/harnessix/models/tool_result_text.py)渲染——Grep为`行号:内容`/`行号-上下文`（同文件
  命中合并去重、不连续处`--`，每文件一次`content_sha256`与`revision`）、Glob为路径列表、read_file为一行范围与摘要加原始源码
  （不加行号前缀，避免被抄进补丁原文）、命令为退出状态加stdout/stderr预览；截断与存档以`read_artifact artifact_id=…`说明，存储已满没有存档时说明
  “not saved (artifact storage full)”（ADR 0163），太大、保护检查做不完时说明“not saved (too large to check for protected
  values); narrow the request to see the rest”（ADR 0174）。
  失败、拒绝、带diff或形状不符的结果仍发规范JSON；持久历史、Artifact、审计与回放不变，渲染只由结果内容决定。
  Anthropic映射要求JSON结果正文，不提供该选项。holdout的4题实测线上字符约为原来的58%（Grep约26%，命令约35%）。
- `prompt_cache="stable_tail"`：指令与历史在前且逐字节不变，逐请求的目录/预算说明移到末尾，不打缓存标记，供服务端自动前缀缓存
  （DeepSeek）；`explicit_tail`另在前缀末端打标记。
- 参数不是JSON对象的调用（开启`repair_tool_arguments`时指修复后仍不是）不使整个响应以协议失败结束，而是产生
  `ToolCallRejected(reason="invalid_arguments_json")`：与未注册工具相同的无名称、无参数、无执行能力拒绝，配对固定结果
  `tool_arguments_invalid_json`（“工具参数不是合法JSON对象，调用未执行；请重发完整、正确转义的JSON参数”；模型线协议上显示为
  ADR 0136的英文反馈），模型在原预算内重发。
- 以`length`结束时若已有流式工具调用，同样按上述规则形成调用组（截断的调用成为
  `invalid_arguments_json`拒绝，完整调用照常提交），终态记为`tool_calls`，由目录拒绝重入；无工具调用的纯文本截断仍以
  `max_output_tokens`失败。本地vLLM在输出用满上限时常把半截调用以`tool_calls`/`stop`结束，两条路径结果一致（ADR-0109）。
- 开启`repair_tool_arguments`时，流式工具调用的`index`出现空缺不再使响应失败：到达的调用按序号先后成组，每个调用
  仍逐项校验（本地vLLM实测偶有空缺）。未开启时仍以`tool_index_gap`失败（ADR-0109 v4修订）。
- `thinking_format="thinking_type"`且开启思考时，每条历史助手消息带`reasoning_content`（未存储推理内容时为空串）：DeepSeek思考模式
  要求带工具历史中的助手消息携带该字段，否则400；空串即满足协议。
- 同一思考模式只支持`tool_choice: auto`：映射不发送`tool_choice`，强制/required由可执行集收窄与目录说明约束。
- `stable_tail`布局下逐请求说明以末尾`user`消息（`[Harness note] `前缀）呈现：DeepSeek会把所有system消息并入开头，末尾system说明使
  前缀在指令后即分叉（实测命中0%～22%，改为user后接近100%）；指定函数的`tool_choice`会改写其提示渲染（Pro命中归零），
  该布局下改发`required`，由可执行集收窄与目录说明约束。
- `ModelRequest.notes_in_history`（默认`false`，ADR 0132）：Runtime已把预算与目录说明写进历史时为真，`budget_instruction`与
  `current_tool_catalog_instruction`返回空，OpenAI Chat的三种布局与Anthropic都不再逐请求附加说明，相邻请求的消息逐条是前缀关系；
  `explicit_tail`的第二个缓存标记落在历史最后一条文本消息上。持久目录说明的正文由`tool_catalog_update`生成，与逐请求说明共用
  拒绝哨兵、受限原因与选择约束的措辞，只把“本请求”换成“自本条起，直到更新的宿主说明替换它”。逐请求的末尾说明每次不同、
  下一请求又被去掉，使服务端缓存只能复用到上一条说明之前（产品路径上只有目录说明，约150个Token；预算说明只在Provider实现
  输入估算端口时生成，产品的`SafeFallbackProvider`不实现）。
- 历史里的工具调用参数以紧凑JSON重发：键顺序、取值与非ASCII字符同模型的输出，原文里的空白不保留（保留原文需要变更
  `ToolCallCompleted`与`ToolCallContent`合同）。回归见[`test_notes_in_history.py`](../../tests/models/test_notes_in_history.py)。

## 当前增量：百炼部署的DeepSeek（隐式缓存用量口径）

- `OpenAIChatConfig.implicit_cache_usage`（默认关闭、不序列化，只允许与`prompt_cache="stable_tail"`同用）：DashScope隐式缓存的用量只报告
  `prompt_tokens_details.cached_tokens`，既无`cache_creation_input_tokens`也无命中/未命中拆分。开启后，[流解析](../../src/harnessix/models/_chat_stream.py)
  在命中数为非负整数时把缓存创建记0、未缓存记为`prompt_tokens - cached_tokens`（官方：隐式缓存创建按输入单价100%计、命中按20%计）；
  关闭时同一用量仍为未知并失败关闭，显式缓存与DeepSeek直连的口径不变。
- 百炼DeepSeek的思考开关沿用DashScope格式`enable_thinking`（该端点默认开启思考，非思考须显式发送`false`）。2026-10-27实测
  `deepseek-v4-pro-0813`：思考时仍接受`tool_choice="required"`与指定函数，历史助手消息无需`reasoning_content`；`max_tokens`包含推理
  （推理可用满上限并以`length`结束），`thinking_budget`不约束推理长度（预算200时推理1122 Token），故思考配置以`max_tokens`为唯一上限；
  思考与非思考的前缀缓存互不共享（切换后整段未命中，切回后原缓存仍在）。
- `OpenAIChatConfig.omit_tool_choice`（默认关闭、不序列化）：端点的强制工具选择不可靠时不发送`tool_choice`，`required`与指定工具仍由
  可执行集收窄、目录说明与Runtime“必须返回工具调用”校验约束（与`thinking_type`思考模式相同的路径）。百炼`deepseek-v4-pro-0813`的
  `required`经约束解码语法编译，长历史下间歇返回`400 InternalError.Algo: grammar validation or compilation failed: sandbox grammar compile
  timed out`（约30秒后；d39第12步，同一状态重放约1/3）；同一状态不发送`tool_choice`时6次采样（思考与非思考各3次）全部返回工具调用。
- `OpenAIChatConfig.thinking_tool_steps_only`（默认关闭、不序列化，须显式开启思考）：只在提供工具的请求开启思考，无工具请求
  （压缩摘要、收尾回复）关闭——DashScope发送`enable_thinking=false`，`thinking_type`格式发送`disabled`且不附`reasoning_content`。摘要请求的输出上限仅2048 Token，开启思考时推理会用满而无正文
  （d39b两项因此失败）；`thinking_budget`同样只随开启思考的请求发送。

## 当前增量：畸形工具参数只拒绝该次调用（ADR 0109第5版）

- **规则。** 模型给出的工具参数不是合法JSON对象时（语法错误、重复键、非有限数值、截断，或合法JSON但不是对象），
  只有这一次调用被拒绝：产生`ToolCallRejected(reason="invalid_arguments_json")`，不执行、不带名称和参数，
  配对固定结果`tool_arguments_invalid_json`；同一响应里的其他调用照常提交，模型在原有步数与Token预算内重发。
  OpenAI兼容端点与Anthropic端点相同，云端与自托管相同。
- **此前。** 只有开启`repair_tool_arguments`的端点（回环自托管预设）这样处理；其余端点整个响应以
  `chat_protocol/v1:tool_arguments_invalid`（Anthropic为“工具参数必须是 JSON object”）失败，Turn随之结束且不可重试。
  三次正式发布测试中两次遇到DeepSeek偶发的非法参数，任务因此整轮失败。
- **`repair_tool_arguments`只剩一个含义：** 严格解析失败时是否先尝试两类保意图的修复；修复不了的结果与未开启时相同。
- **输出上限。** OpenAI兼容端点以`length`结束且已有流式工具调用时，对所有端点都按上述规则形成调用组、终态记为
  `tool_calls`；截断处连调用结构都不完整（缺ID或名称等）时没有可逐个拒绝的调用，仍以`max_output_tokens`终态结束，
  不报协议错误。Anthropic端点以`max_tokens`结束时的处理未变。
- **仍然使整个响应失败的情况（结构性错误，无法归到单个调用）：** 调用ID缺失或重复、名称为空、类型不是`function`、
  分片序号不连续、终态与调用不匹配。`ChatProtocolReason`相应删除`tool_arguments_invalid`与`tool_arguments_not_object`。
- **实现。** 判定集中在[`_json.py`](../../src/harnessix/models/_json.py)的`json_object_or_none`，
  [`_chat_stream.py`](../../src/harnessix/models/_chat_stream.py)与
  [`_anthropic_stream.py`](../../src/harnessix/models/_anthropic_stream.py)共用。测试见
  [`test_tool_rejection.py`](../../tests/models/test_tool_rejection.py)、
  [`test_openai_chat.py`](../../tests/models/test_openai_chat.py)、
  [`test_anthropic.py`](../../tests/models/test_anthropic.py)与Provider合同
  [`provider.py`](../../tests/contracts/provider.py)的`test_malformed_tool_arguments_reject_only_that_call`。

## 当前增量：空响应不是线上协议错误（ADR 0109第6版）

- 正常结束（OpenAI兼容的`stop`、Anthropic的`end_turn`/`stop_sequence`）却没有正文和工具调用的响应，两个适配器都照常产生
  `ResponseCompleted`，尝试记为完成、用量完整。思考模型偶尔只推理、不作答，这是合法的线上响应。
- 此前两个适配器各自把它判为失败（`chat_protocol/v1:semantic_output_missing`、“响应没有语义内容”），Runtime里还有第三处同样的检查。
  现在只保留Runtime那一处（[`truncation_recovery.settle_reply`](../../src/harnessix/agent/truncation_recovery.py)）：
  开启恢复时补发提示继续，否则以`invalid_provider_output`失败。`ChatProtocolReason`相应删除`semantic_output_missing`。
- 终态与工具调用不匹配、调用结构错误等仍由适配器判为协议错误，不变。测试见
  [`test_openai_chat.py`](../../tests/models/test_openai_chat.py)与[`test_anthropic.py`](../../tests/models/test_anthropic.py)的
  `test_empty_reply_is_a_completed_response_for_the_runtime_to_judge`。

## 当前增量：删除没有调用方的`max_input_rate`

- [`pricing.py`](../../packages/harnessix-evals/src/harnessix_evals/pricing.py)中的`max_input_rate`在源码、测试和脚本里都没有调用方，已删除。
  价格合同、计价与估算的行为不变。

## 当前增量：价格与成本核算随评测代码移出产品包（ADR 0196）

- `pricing.py`、`costs.py`和`billing.py`从`src/harnessix/models`移到
  [`packages/harnessix-evals/src/harnessix_evals`](../../packages/harnessix-evals/src/harnessix_evals/)，导入名改为
  `harnessix_evals.pricing`、`harnessix_evals.costs`和`harnessix_evals.billing`，不再进入产品wheel。产品包里没有
  导入它们的代码；移动前的调用方只有评测代码、两个脚本（接口描述生成、Compaction账本升级探针）、一个离线示例和测试。
- 留在产品包的是响应计费元数据：[`_billing.py`](../../src/harnessix/models/_billing.py)的`merge_billing`和
  [`domain/billing.py`](../../src/harnessix/domain/billing.py)的`ResponseBillingMetadata`，由两个流式适配器写入Attempt。
- 价格合同、计价与成本报告的行为不变；`spec/price-snapshot-v1.schema.json`与`spec/cost-report-v1`～`v3`逐字节不变。
  测试文件仍在`tests/models`。包的位置与导入方式见[Evals模块设计](evals.md)。
