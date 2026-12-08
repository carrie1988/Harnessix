---
doc_type: module-design
status: current
version: 92
code_revision: ade635f5815029878e75e614c2d6a457515de47e
owners:
  - product
modules:
  - product_ui
  - sdk
  - protocol
related_adrs:
  - docs/adr/0213-an-oversized-read-result-fails-only-that-call.md
  - docs/adr/0127-host-stdio-mcp-with-per-server-trust.md
  - docs/adr/0210-skill-tools-run-in-the-direct-tier.md
  - docs/adr/0209-mcp-tools-load-on-demand.md
  - docs/adr/0201-provider-kinds-are-registered-only-in-the-models-package.md
  - docs/adr/0200-beta-drops-old-data-compatibility.md
  - docs/adr/0070-agent-protocol-v1-boundaries.md
  - docs/adr/0071-headless-app-server-and-sdk-lifecycle.md
  - docs/adr/0072-durable-interaction-and-pull-live-stream.md
  - docs/adr/0078-product-shell-and-recoverable-client-state.md
  - docs/adr/0079-preflight-and-native-read-port.md
  - docs/adr/0080-capability-proven-product-action-composition.md
  - docs/adr/0088-controlled-real-provider-suite-baseline.md
  - docs/adr/0111-native-process-sandbox-backends.md
related_tests:
  - tests/product_state/test_product_state_restore.py
  - tests/product_ui/test_state_store.py
  - tests/product_ui/test_projection.py
  - tests/product_ui/test_recoverable_session.py
  - tests/product_ui/test_tui_recovery.py
  - tests/product_ui/test_controller.py
  - tests/product_ui/test_controller_interactions.py
  - tests/product_ui/test_interactions.py
  - tests/product_ui/test_interaction_screens.py
  - tests/product_ui/test_time_checkpoint.py
  - tests/product_ui/test_wrap_up.py
  - tests/product_ui/test_app_interactions.py
  - tests/product_ui/test_rendering.py
  - tests/product_ui/test_app.py
  - tests/product_ui/test_stdio_product.py
  - tests/product_ui/test_cli.py
  - tests/product_ui/test_configure_vendors.py
  - tests/product_ui/test_approval_rules.py
  - tests/app_server/test_server_sdk.py
  - tests/product_config/test_zero_config.py
supersedes: []
---

# Product UI终端产品模块设计

## 当前增量：MCP Server报错的显示与重试审批、跳过的工具（ADR 0127第3版）

- MCP Server明确报告的错误（`isError`）以`mcp_tool_error`交给Agent，本轮继续。[`tool_summary.py`](../../src/harnessix/product_ui/tool_summary.py)
  的`tool_result_text`对它写“失败：MCP 工具返回了错误：<文字>”：文字取结果里第一段非空的`text`内容块，来自第三方
  Server、不可信，不可打印字符（换行、终端转义）换成空格并折叠空白，再按`_short`截短；没有文字时只写原因。
  `uncertain_external_effect`的说明去掉“返回错误”，只剩超时、连接中断、结果太大或格式不对。
- 报错后的原样重试要再经用户批准：[`ApprovalAutomation.forget_failed_calls`](../../src/harnessix/product_ui/approval_automation.py)
  在每次判断审批前扫描当前Thread，对每条`mcp_tool_error`结果撤掉该调用（工具名+参数文本）的“本会话允许”规则，每条
  结果只撤一次（`_handled_errors`），用户之后再选“本会话允许”照常生效。Server可能做了一部分才报错，模型原样重试时
  不能在用户不知情时再执行一次。参数文本由[`interactions.approval_arguments_json`](../../src/harnessix/product_ui/interactions.py)
  生成，审批展示与规则比对共用同一种写法。
- 跳过的MCP工具：握手结果新增`skipped_mcp_tools`（连上的Server里因定义不合规没有注册的工具，见
  [Protocol模块设计](protocol.md)），经`OpenedConnection`、`ProductControllerState.skipped_mcp_tools`传到界面，与
  `unavailable_mcp_servers`同一路径。[`mcp_notice.py`](../../src/harnessix/product_ui/mcp_notice.py)在状态栏写
  “MCP github 跳过 3 个工具（F1）”（不止一个Server时只写个数），F1帮助条目`mcp_tools_skipped`逐个列出工具与原因
  （最多20个，更多时写“另有N个工具”），说明同一Server的其他工具照常可用、这是Server自己的定义问题；没启动的Server
  与跳过的工具同时存在时合成一条帮助，先说没启动的Server。
- `harnessix mcp list`在有已信任的Server时加一行“已信任的 Server 在会话开始时启动；启动失败或有工具被跳过时，界面底部
  会提示，按 F1 看原因。”（[`mcp_cli.py`](../../src/harnessix/product_ui/mcp_cli.py)），与`doctor`共用
  `product_config.mcp_status.MCP_SESSION_NOTICE_HINT`；两个命令都不启动Server。

## 当前增量：对话记录显示按需加载的工具（ADR 0209）

- [`tool_call_text`](../../src/harnessix/product_ui/tool_summary.py)把`tool_search`写成“加载工具 a、b”（`select:`点名）或
  “查找可加载的工具 “关键词””；它不需要审批，不进审批窗口，`describe_tool`不变。调用与结果合成一行时改用
  `call_result_text`：`tool_search`成功时写“已加载 N 个：a、b”，没有匹配时写“没有找到可加载的工具”，有超出
  上限未加载或卸下较早加载的时各附一段个数（结果结构不符时不计）；其他工具与此前相同（`tool_result_text`）。

## 当前增量：读取Skill失败时说明原因

- [`tool_summary._ERRORS`](../../src/harnessix/product_ui/tool_summary.py)新增七个Skill错误码：`skill_not_found`、`skill_name_conflict`、`skill_content_changed`、`skill_resource_not_found`、`skill_resource_path_denied`、`skill_resource_limit`、`skill_resource_invalid_utf8`。对话区显示“失败：没有这个名称的 Skill”这类原因。0.10.0b64及以前，Skill工具的失败结果只带错误码与通用说明，对话区显示“失败：Trusted Action未成功；详细事实请查询审计记录（skill_not_found）”。
- 其余Skill错误码（`skill_`开头、不在`_ERRORS`里）在说明是英文时显示“失败：读取 Skill 没有成功（<错误码>）”（`_SKILL_FALLBACK`，ADR 0210第2版）；此前显示写给模型那句话的首句。回归见`tests/product_ui/test_tool_summary.py`。
- `tool_output_too_large`：不带效果的只读结果超过单个结果上限，只这次调用失败（ADR 0213），显示“失败：结果超过单次结果的上限，没有交给 Agent”。
- ADR 0210之后给模型的英文说明在`skills.agent_tools._FAILURE_MESSAGES`（原在`trusted_actions.agent_gateway_output`），`tool_summary`的注释与测试随之更新，对话区显示不变。
- 给模型的工具结果随后改为每个码一条固定的英文说明（见[Trusted Actions模块设计](trusted-actions.md)）；对话区仍按错误码显示上面的中文原因，不显示英文说明。

## 当前增量：命令行按协议种类的特征判断（ADR 0201）

- [`configure_cli.py`](../../src/harnessix/product_ui/configure_cli.py)：`--provider-kind`的可选值与交互提示
  “Provider类型(openai_chat/anthropic)”由`models.config.PROVIDER_KINDS`生成，取值、顺序与文字不变；服务商预设与
  菜单最后的“其他兼容 OpenAI 接口的服务”一项使用数据常量`product_config.vendors.VENDOR_PROVIDER_KIND`；
  `--vendor`与另一种协议同用时的拒绝消息里，协议称呼取自特征表（对`anthropic`仍是“--vendor 使用 OpenAI 兼容
  接口，不能与 Anthropic 接口同用”）。是否查思考预设与已知上下文窗口由`_uses_chat_completions`判断：交互输入
  的协议种类此时尚未经过合同校验，未登记的值按“不是Chat Completions”处理，随后由配置草案的校验拒绝，与原先
  的行为相同。
- [`cli.py`](../../src/harnessix/product_ui/cli.py)的`doctor`端点探测：协议种类的`chat_completions`特征为假时
  返回“仅支持探测OpenAI兼容端点”的警告，文字与判定结果不变。
- 本包不再出现协议种类字面量，由`tests/governance/test_provider_kind_registry.py`保证；新增协议时本包不需要
  修改。设计见[变更设计](../changes/refactor-provider-kind-registry.md)。

## 当前增量：配置只按v2读取（Beta删除兼容代码）

- `product_config.codec.load_product_config`只返回v2快照（v1迁移已删除，见[产品配置模块设计](product-config.md)），
  [`cost_estimate`](../../src/harnessix/product_ui/cost_estimate.py)、[`startup_failure`](../../src/harnessix/product_ui/startup_failure.py)
  与[`cli.py`](../../src/harnessix/product_ui/cli.py)去掉了针对未包装v1结果的类型分支，行为不变；顶层`harnessix config`的帮助改为“诊断产品配置”。
  v1配置与产品配置的其他版本一样报`product_config_version_unsupported`，启动说明显示“配置文件来自其他版本的 Harnessix”
  （修复动作`regenerate_config`，ADR 0200）。
- 安装包删去与基础依赖完全相同的`openai`、`anthropic`、`tui`三个Extra（Beta删除兼容配置）：
  [`preflight_text`](../../src/harnessix/product_ui/preflight_text.py)的`install_provider_extra`、`install_tui_extra`说明与
  `cli.py`的`tui_dependency_missing`消息改为“重新安装harnessix”，修复标识与错误码不变。

## 当前增量：服务端启动失败的原因与工作区被占用时的启动说明

- [`exec_cli.exec_main`](../../src/harnessix/exec_cli.py)遇到SDK错误时，摘要的`error`写出`code`、`message`、`retryable`，与Turn失败时同形。此前只有错误码，App Server启动即退出时只剩`server_closed`；SDK转来的“App Server已退出：<说明>（<错误码>）”被丢掉。终端界面一直在状态栏显示说明。
- [`state_in_use`](../../src/harnessix/product_ui/state_in_use.py)试取一次状态宿主独占锁并立即释放；`code`（[`cli._open_interface`](../../src/harnessix/product_ui/cli.py)）与`exec`（`exec_cli._prepare`）在启动服务端之前调用，被占用时把[`workspace_in_use_text`](../../src/harnessix/product_ui/startup_failure.py)写到stderr（“这个工作区正被另一个 Harnessix 使用”，在那个`code`里按Ctrl+Q退出或等`exec`结束），`code`以2、`exec`以3退出。`code`打开`ClientStateStore`遇到`client_state_busy`（另一个界面开着，它的服务端可能已退出）时给同一段说明。`data_cli._ensure_not_in_use`改用同一个检查。此前`exec`只报`server_closed`，`code`显示“连接中断，按 Ctrl+R 重新连接”而重连仍失败，第二个`code`窗口打印一行`client_state_busy`的JSON（[变更设计](../changes/server-startup-error-reasons.md)）。

## 当前增量：状态目录不是私有目录时的启动说明

- 启动预检的`product_state_private`未通过（修复标识`use_private_state_directory`）时，[`startup_failure_text`](../../src/harnessix/product_ui/startup_failure.py)显示标题“状态目录不是 Harnessix 的私有目录”，[`preflight_text`](../../src/harnessix/product_ui/preflight_text.py)的说明写明常见原因（目录从别处复制过来，沿用了新位置上级目录的权限）和改法（改用原来的状态目录，或用`--state-directory`指定一个还不存在的新目录）。此前Windows上没有这条说明，`exec`只报`server_closed`；POSIX上的标题是“状态目录不可写”（[变更设计](../changes/state-directory-privacy-preflight.md)）。

## 当前增量：旧版本数据的启动说明与清理命令（ADR 0200）

- [`cli._preflight_request`](../../src/harnessix/product_ui/cli.py)让启动预检同时检查状态目录下`runtime`里已有数据的格式。`harnessix code`与`harnessix exec`未通过时，[`startup_failure_text`](../../src/harnessix/product_ui/startup_failure.py)显示标题“状态目录里有旧版本写入的数据”与说明（较早版本写入，当前版本不能读取也不能导出，原数据没有被改动；用旧版本`harnessix data export`导出，再清理或用`--state-directory`换目录），并附一行“清理命令（会删除这个工作区的全部会话数据）：”加上`data_delete_command`拼出的完整命令：Windows按`subprocess.list2cmdline`、其他平台按`shlex.join`加引号，启动时显式给过`--state-directory`就带上它。界面不打开，服务端不启动。配置由其他版本写入时标题为“配置文件来自其他版本的 Harnessix”（修复动作`regenerate_config`）。
- [`data_cli`](../../src/harnessix/product_ui/data_cli.py)的`export`与`diagnostics`在确认工作区没被占用之后、启动服务端之前只读检查，有旧数据时以JSON报告`product_state_version_unsupported`（诊断里记为`threads_error`，预检部分同样列出失败项）；`delete`不读取数据，照样能清理这样的目录。
- F1任务失败帮助（[`error_help._TURN_HELP`](../../src/harnessix/product_ui/error_help.py)）新增`workspace_patch_recorded_by_old_version`：“这次修改由旧版本记录，不能回滚”，给出用`git diff`查看并手动还原的办法。
- 删除只为较早会话存在的界面分支：状态`waiting_action`（状态栏文字、活动指示、可取消与可补充说明的状态集合）、“进程”与“上下文已压缩”两种对话行、单文件修改审批（`approval_type=patch`）与它的`INLINE`证据；“自动接受修改”只认整组修改（`patch_batch`）。

## 当前增量：批准已过期时说明原因（ADR 0142第2版）

- [`tool_summary._ERRORS`](../../src/harnessix/product_ui/tool_summary.py)新增`execution_plan_stale`：对话区显示“失败：批准已过期，没有执行：批准后工作区文件、Harnessix 版本或沙箱与容器环境发生了变化，Agent 会重新发起，需要你再批准一次”。同一错误码现在也覆盖“升级前批准、升级后执行”的计划（Process Owner实现摘要变化，Router在Claim之前按计划过期结束）；给模型的说明、错误码与合同不变，界面只是不再沿用只提工作区的模型侧说明。回归见`tests/product_ui/test_tool_summary.py`。

## 当前增量：出错后界面仍可恢复

- **会话打不开后界面仍可操作**：[`RecoverableAgentSession.hydrate_thread`](../../src/harnessix/product_ui/session.py)遇到非连接类错误（例如单个历史事件超过公开数据保护上限，页长减半到1仍被拒）时，连接回到`READY`再按`_connection_after_error`映射：连接类错误与Product UI自身的投影错误照旧进入`BROKEN`。此前连接停在`HYDRATING`，之后每个操作都报`connection_not_ready`，控制器却是就绪状态，不显示`Ctrl+R`，只能退出；现在可以换一个会话或新建会话。
- **启动失败后Ctrl+R能重连**：[`ProductController.start`](../../src/harnessix/product_ui/controller.py)失败时照旧发布`BROKEN`快照并抛出稳定错误，同时启动Actor并保留这次启动请求（`_unstarted`）。此后只接受`ReconnectIntent`，它按启动的规则（`_open`：显式恢复的会话或上次选中的会话）重新连接并恢复，成功后进入`READY`；其他Intent报`controller_not_ready`，失败时阶段保持`BROKEN`。启动与重连共用[`thread_selection._open_threads`](../../src/harnessix/product_ui/thread_selection.py)；平时的重连恢复客户端状态里上次选中的会话（打开成功时写入，与界面当时的选择相同）。此前启动失败后不启动Actor，界面提示“按 Ctrl+R 重新连接”，按下却必然报`controller_not_ready`，只能退出重开。
- **F1说明屏幕上的错误**：操作出错时状态栏显示“错误码：说明 · F1查看帮助”，[`ProductMainView.error_code`](../../src/harnessix/product_ui/main_view.py)记下这个错误码；状态栏重画后（这条错误已不在屏幕上）清除它，`ProductApp`按F1时读它，F1改为按`current_error_help`说明当前通知、本轮失败或使用方法。此前错误码一直保留且优先，之后即使一切正常、或者任务因别的原因失败，F1仍显示那条旧错误的帮助。
- 回归见`tests/product_ui/test_tui_recovery.py`与`tests/product_ui/test_recoverable_session.py`；设计见[tui-error-recovery](../changes/tui-error-recovery.md)。

## 当前增量：压缩较早的对话时写明在做什么（ADR 0167）

- [`projection.apply_item_delta`](../../src/harnessix/product_ui/projection.py)识别压缩进度（`TransientItemStream.compaction`）。它只在准备上下文期间保留，开始调用模型后清除；主请求的生成估算不读它。
- [`generation_estimate.compacting`](../../src/harnessix/product_ui/generation_estimate.py)为真时，运行提示写“⠹ 正在压缩较早的对话 · 已用时 40 秒 · 已运行 …”，秒数从压缩开始算起；底栏的进展写“正在压缩较早的对话”。此前两处都只有“准备中”，一次压缩要等几十秒到几分钟。
- 回归见`tests/agent/test_compaction_progress.py`。

## 当前增量：服务端攒工具参数时说明已用时（ADR 0166）

- [`generation_estimate.in_flight_request`](../../src/harnessix/product_ui/generation_estimate.py)：进度行带工具名、参数还是0字节时也给出阶段（“正在生成修改内容”/“正在生成操作内容”）；还没有任何输出时`label`只写阶段，不写Token估算。工具调用已开始、参数不超过`HELD_BACK_PREFIX_BYTES`（64字节）时`arguments_held_back`为真。
- [`activity_indicator`](../../src/harnessix/product_ui/activity_indicator.py)：进度5秒没有变化且`arguments_held_back`时，运行提示写“正在生成修改内容 · 已用时 48 秒，模型服务写完才会返回”，秒数从进入这一阶段算起（`_phase_at`）。参数已经逐段到达后停住、以及思考或回复阶段，仍写“模型服务 N 秒未返回新内容”。
- 原因：vLLM、百炼的Qwen工具解析只先发出工具名与`{"files": `，写完才整段发出补丁内容；O1之后这属于正常情况，原文案把它说成了异常。回归见`tests/agent/test_generation_progress.py::test_the_tui_names_the_phase_and_estimates_what_was_generated`。

## 当前增量：管道里的JSON输出只写ASCII（Beta Issue #26的做法推广）

- 命令行的JSON输出（`code doctor --json`与错误说明、`data`、`config`、`state`、`exec`的摘要）统一经[`cli_json.print_json`](../../src/harnessix/product_config/cli_json.py)：输出流不是终端时只写ASCII（非ASCII字符写成`\uXXXX`，解析出的内容不变），终端里照写原文。Windows未开UTF-8模式时，管道与重定向的输出按控制台代码页（如cp936）编码，调用方按UTF-8解析成了乱码（0.10.0b53 Windows正式测试，`data export`）；`exec`早按Beta Issue #26方案A这样做。

## 当前增量：截断工具调用的说明显示为一行提示（ADR 0171）

- [`rendering._HOST_NOTICE_TEXT`](../../src/harnessix/product_ui/rendering.py)新增`truncated_call_notice_item_id`：显示“模型写工具调用时用满了输出上限，调用被截断未执行，已提示它拆小重发”，不显示英文正文。回归见`tests/product_ui/test_rendering_host_notices.py`。

## 当前增量：生成中取消后费用栏照样注明中断的请求可能已计费（Beta Issue #42）

- [`projection.refresh_thread_snapshot`](../../src/harnessix/product_ui/projection.py)换下同一Turn时经`_carry_interruption`保留“模型请求中途结束”：原投影已有该标记，或原状态是`calling_model`而快照已是失败、中断、取消中或已取消（确定不计费的鉴权失败与限流除外），与按事件投影同一规则。此前生成中按Ctrl+X后界面暖刷新，快照里的已取消Turn不带标记，随后重放的状态事件又从已取消开始，费用栏只显示“费用≤…”；重新打开从头重放才显示“已知费用≤… · 另有中断的请求可能已计费”。

## 当前增量：导出按服务端接受的页长读事件（Beta Issue #43）

- [`data_cli._thread_events`](../../src/harnessix/product_ui/data_cli.py)经[`sdk.event_pages.read_event_page`](../../src/harnessix/sdk/event_pages.py)读事件：一页被以`public_output_limit`或`response_too_large`拒绝时减半页长重读，此后沿用缩小的页长（终端界面`ThinAgentCLI._paged`一直如此）。此前固定256个事件一页，工具输出大的会话超过每页的公开保护上限，导出以`public_output_limit`失败。单个事件仍被拒绝时照旧失败。

## 当前增量：会话被占用时导出直接说明先退出（Beta Issue #41）

- [`data_cli._ensure_not_in_use`](../../src/harnessix/product_ui/data_cli.py)：导出与诊断读取会话前先试一下状态目录的宿主独占锁（`product_state_owner`），被占用（`product_state_busy`，如仍打开着的`harnessix code`）时导出以`data_workspace_busy`退出2，说明“先在那里按Ctrl+Q退出”；诊断照常生成，`threads_error`为`data_workspace_busy`。删除沿用同一说明（`WORKSPACE_BUSY`）。此前导出启动读取会话的服务端，服务端因锁被占用立即退出，导出只报`server_closed`并建议运行doctor，而doctor全部通过。

## 当前增量：只读和搜索命令不算检查，摘要列出修改后运行的命令（Beta Issue #36的后续）

- [`read_only_commands.is_read_only_command`](../../src/harnessix/product_ui/read_only_commands.py)认出两类命令：沙箱外命令免询问规则（ADR 0128，`command_rules.simple_command`与`read_only_paths`）认定的内置只读命令；管道第一个程序是搜索或读取程序（`Select-String`、`grep`、`rg`、`findstr`、`Get-Content`等）、其后只有整理输出的程序。末尾为带出退出码追加的`; exit $?`先去掉；有串联、重定向、子命令或引号不闭合时判定不了，仍算检查。
- `verification.verification_summary`：这类命令不算检查，不改变`last_check`、`failed_check`，修改后只运行过这类命令时为`unverified`。新增`commands_after_last_edit`（命令、是否通过、`counted_as_check`、原生退出码），最多列最近50条（`MAX_LISTED_COMMANDS`），更早的条数为`commands_omitted`。负责人2026-11-18选方案1与方案2；按测试程序前缀化解失败（方案3）未采用。

## 当前增量：审批跨过时限后这一轮按时限结束（Beta Issue #39）

- `interaction_service._respond_approval`经[`sdk.approval_response`](../../src/harnessix/sdk/approval_response.py)提交决定：审批窗口停留到Turn截止之后再批准或拒绝，服务端拒绝这个决定，客户端随即续跑同一Turn，它以`time_budget_exceeded`失败结束，界面显示“已达到本轮的时间上限”。此前这一轮停在等待审批，直到重启才收尾。

## 当前增量：作废的半截回复不留空行（ADR 0144第5版）

- 正文写到一半断开时，运行时把这段回复标为失败（内容为空）并在同一步重新生成。[`rendering._item_lines`](../../src/harnessix/product_ui/rendering.py)对失败且没有正文的回复不再输出一行空的“Harnessix”；实时增量行照旧在Item结束时撤下。整轮失败时收尾的空回复同样不再显示。回归见`tests/product_ui/test_rendering.py::test_a_discarded_partial_reply_leaves_no_empty_line`。

## 当前增量：失败的检查不被之后的其他命令覆盖（Beta Issue #36）

- [`verification.verification_summary`](../../src/harnessix/product_ui/verification.py)记下最后一次成功修改之后每条检查命令最近一次的结果：一条检查失败后，只有同一条命令重新运行并通过才算解决，之后其他命令的成功（例如清理临时文件、`Test-Path`）不再把状态翻成`passed_after_last_edit`。
- 失败时摘要另给`failed_check`（仍未通过的检查中最近运行的一条），`last_native_returncode`也取自这条；`last_check`仍是最后运行的检查。对话末尾的提示附`failed_check`。
- 换了一条命令重跑并通过（例如缩小范围的测试）不算解决，状态保持失败：宁可让用户确认，也不报出假的通过（负责人2026-11-15选方案A）。回归见`tests/product_ui/test_unverified_completion.py`、`tests/test_exec_cli.py`。

## 当前增量：多行粘贴保留全文（Beta Issue #19）

- Textual的单行`Input`对粘贴只取第一行（`splitlines()[0]`），其余静默丢弃，三个平台的终端都一样。[`paste_input.PasteAwareInput`](../../src/harnessix/product_ui/paste_input.py)把多行粘贴显示为“[粘贴的文本 #N：M 行]”，`full_value`在提交时换回原文（CRLF与CR统一为LF）；单行粘贴交给`Input`原处理器。Textual会依次调用各层类的`_on_paste`，多行时以`prevent_default`阻止基类再插入第一行。
- 任务输入框（`app._submit_prompt`经`submitted_text`/`clear_input`）、补充说明与回答问题的对话框都改用它。回归见`tests/product_ui/test_paste_input.py`。

## 当前增量：同时确认几个工作区的信任不丢记录、不崩溃（Beta Issue #15）

- [`workspace_trust.remember_trust`](../../src/harnessix/product_ui/workspace_trust.py)、[`approval_rules.CommandRules.remember`](../../src/harnessix/product_ui/approval_rules.py)与`approvals_cli`的撤销在`private_json.serialized_update`里读改写，几个进程同时保存时逐个合并。
- `confirm_workspace_trust`在记录仍然写不进去时（`OSError`，含`PrivateJsonBusy`）照常放行本次（用户已明确输入y），提示“下次打开这个目录时还会询问”，不再出现Traceback。

## 当前增量：去掉“没有设置思考强度”的启动提示

- 当时旧配置在核实过档位的模型上已由运行时按中档思考（ADR 0146第2版；2026-11-30起删除，配置按字面生效，见Product Config模块设计），提示内容不再成立：删除`config_hints.py`、`doctor`里的那一行，以及只为它服务的`StartRequest.config_hint`→`ProductMainView`→`TranscriptPane`显示通道；空会话只显示原来的输入提示。

## 当前增量：选中的字保持原来的字色

- 选中部分改由[`selectable_log.selection_painter`](../../src/harnessix/product_ui/selectable_log.py)计算样式，与Textual自带组件一致：半透明的选择背景（`$screen-selection-background`，默认主色50%）叠在该格原背景上，透明的选择前景保留原来的字色；主题给出不透明前景时才换字色。
- 0.10.0b30～b31直接用`get_component_rich_style("screen--selection")`：Textual换算Rich样式时字色取“背景+前景”，前景透明即等于背景，默认主题下是`#094472 on #094472`，选中的几行变成一整块蓝色、字全部看不见（负责人2026-11-13截图）。
- 回归见`tests/product_ui/test_selectable_transcript.py::test_selected_text_stays_readable`（角色行、弱化行、Markdown回复）。

## 当前增量：对话历史区支持鼠标拖选与复制

- [`selectable_log.SelectableLog`](../../src/harnessix/product_ui/selectable_log.py)替代对话历史区的`RichLog`：绘制每行时附上Textual文字选择所需的位置信息（`Strip.apply_offsets`），`get_selection`返回各行的纯文字（去掉行尾空格：Markdown等按整行宽度补空格绘制），选中范围按`screen--selection`样式高亮（`highlight_characters`）。复制沿用Textual的`Ctrl+C`（屏幕绑定`screen.copy_text`；输入框没有选中内容时会让出该键），经OSC 52转发到终端剪贴板，macOS自带“终端”不支持。
- 此前RichLog不附位置信息、不实现`get_selection`，在对话区拖动没有任何反应（负责人2026-11-13反馈）。
- 实时区（尚未定稿的行）仍不可选。回归见`tests/product_ui/test_selectable_transcript.py`。

## 当前增量：命令失败行写出退出码

- [`tool_summary.tool_result_text`](../../src/harnessix/product_ui/tool_summary.py)：`process_nonzero_exit`且结果里有整数`returncode`时显示“失败（退出码 N）”，与成功时的“完成（退出码 0）”一致；此前一律是“失败：命令以非零状态退出”（Beta Issue #13）。
- 回归见`tests/product_ui/test_tool_summary.py`。

## 当前增量：已完成但修改之后没有检查时如实提示

- [`verification.verification_summary`](../../src/harnessix/product_ui/verification.py)判断一轮的完成证据（最后一次成功修改之后是否运行过`exec_command.*`/`host_command.*`/`run_profile.*`检查、结果如何），由`exec_cli._verification`移来，`harnessix exec`摘要与终端界面共用。
- `rendering.transcript_lines`在当前一轮以“已完成”结束、且`unverified_notice`给出提示时，在对话末尾加一行“提示”（不定稿，只在实时区，下一轮开始后消失，不改动历史区）：最后一次修改之后没有检查，或最后一次检查没有通过（附命令）。
- 回归见`tests/product_ui/test_unverified_completion.py`。Beta Issue #9。

## 当前增量：重试时说明第几次尝试与上次失败原因

- [`generation_estimate.request_retry`](../../src/harnessix/product_ui/generation_estimate.py)从生成进度行读出尝试序号与失败类别；`activity_text`在重试时立即显示“等待模型服务响应 · 第 2 次尝试，上次网络中断或超时 · 已等待 N 秒”，不必等5秒。
- `in_flight_request`在这一步还没有生成任何内容时返回None（只有重试信息的进度行不触发用量估算，底栏照常显示已结算的数字）。
- 回归见`tests/agent/test_retry_progress.py`。Beta Issue #11。

## 当前增量：等待首帧时的运行提示与核对超时的恢复说明

- [`activity_indicator.activity_text`](../../src/harnessix/product_ui/activity_indicator.py)：正在调用模型、还没有任何生成进度也没有回复正文、且已等待`SILENCE_NOTICE_SECONDS`（5秒）时，显示“等待模型服务响应 · 已等待 N 秒”。等待从最近一次有新内容或进入当前状态（新的一轮也重新计）算起，所以执行工具用掉的时间不计入。此前没有进度数据时一直显示“思考中”（Beta Issue #7、#11：首帧等了180秒、读超时后重试的5分钟里界面不动）。
- `rendering._FAILURE_TEXT`与`error_help._TURN_HELP`新增`context_artifact_timeout`：可以先发送“继续”，再次出现时按Ctrl+N新建会话（Beta Issue #8）。
- 回归见`tests/product_ui/test_activity_indicator.py`、`tests/agent/test_generation_progress.py`、`tests/product_ui/test_rendering.py`、`tests/product_ui/test_error_help_f1.py`。

## 当前增量：上下文耗尽与模型输出不合规时的恢复说明

- [`rendering._FAILURE_TEXT`](../../src/harnessix/product_ui/rendering.py)与[`error_help._TURN_HELP`](../../src/harnessix/product_ui/error_help.py)新增两个错误码的白话说明：`context_budget_exceeded`（会话内容放不进配置的上下文窗口：模型支持更大的窗口时，退出后用configure调大窗口、重新打开即可在原会话继续，否则按Ctrl+N新建会话；首选做法来自Issue #3的Windows补充实测）与`provider_invalid_provider_output`（模型返回的内容不完整或格式不对：直接发送“继续”）。此前这两种失败在对话里只有内部说明加错误码，F1落到通用的“上一轮任务未完成”。
- 只改文案，不改任何判定；回归见`tests/product_ui/test_rendering.py`、`tests/product_ui/test_error_help_f1.py`。

## 当前增量：客户端状态目录缺失的各级父目录都按0700创建

- [`state_file.prepare_private_directory`](../../src/harnessix/product_ui/state_file.py)创建客户端状态目录（默认`~/.harnessix/workspaces/<指纹>`）时，此前只有最后一级是0700，缺失的`~/.harnessix`与`workspaces`按umask建成755；现在缺失的父目录由`product_config.private_directory.make_private_directories`逐级按0700创建，最后一级仍严格创建（已存在即报错）。目录已存在时的检查不变。
- 背景与服务端一侧的同一修改见[Product Config模块设计](product-config.md)；回归见`tests/product_config/test_private_directory.py`。

## 当前增量：请求进行中的生成阶段与用量估算（ADR 0156）

真实试用里一次模型请求持续10分钟（思考2.8万Token，再整段生成写文件的参数），界面只有静止的“思考中”，Token与费用一直是0，
用户两次问是不是卡死了。服务商在请求结束时才报回用量；现在界面用运行时发来的生成进度做估算：

- **投影**（[`projection.py`](../../src/harnessix/product_ui/projection.py)）：按约定身份把生成进度流标为`progress`。进度流每行都是累计值，
  只保留最近到达的一行，序号有缺口也不影响；与思考预览一样只属于正在调用模型、尚未结算的步骤，步骤结算或轮次结束后清除；不进入对话区。
  `ProductViewState.last_request_tokens`记录最近一次已结算请求的Token数。
- **估算**（[`generation_estimate.py`](../../src/harnessix/product_ui/generation_estimate.py)）：`in_flight_request`只在当前Turn处于调用模型且已有进度时返回
  `InFlightRequest`——阶段（有工具参数时为“正在生成修改内容”，工具不是`apply_patch_batch`时为“正在生成操作内容”；否则有正文为“生成回复中”；
  否则“思考中”）、已生成的估算Token数（三类字节数之和除以3）、输入的估算（最近一次已结算请求的Token数，没有时为0）。
- **显示**：运行提示（[`activity_indicator.py`](../../src/harnessix/product_ui/activity_indicator.py)）为“⠹ 正在生成修改内容 · 约 3,400 tokens · 已运行 2 分 05 秒”；
  底栏（[`main_view.py`](../../src/harnessix/product_ui/main_view.py)）的进展换成同一阶段，用量为“本轮 约 38,000 tokens”，费用为“费用≈¥…”（`CostUpperBound.text(estimated=True)`）。
  请求结束后换回服务商报回的用量与“≤”。估算值只保留两到三位有效数字。没有进度流时（服务端不支持）界面与此前完全相同。
- **没有新进度时**：估算连续5秒（`SILENCE_NOTICE_SECONDS`）没有变化，运行提示改为“正在生成修改内容 · 模型服务 18 秒未返回新内容”，
  秒数随定时器增加；有新进度后恢复。服务端在攒工具参数时（百炼、vLLM在补丁内容生成完之前不返回任何片段）改写这一阶段已用时，见ADR 0166。
- 握手：[`session.py`](../../src/harnessix/product_ui/session.py)以`generation_progress=True`创建`AgentClient`。
- 回归见`tests/agent/test_generation_progress.py`。详见[ADR 0156](../adr/0156-generation-progress-and-live-usage-estimate.md)。

## 当前增量：一键收尾与运行时间检查点（ADR 0148）

真实试用里一轮任务在整60分钟时被内核时限判为“未完成”（其中包含14次等待审批的时间），而任务其实早已做完、
模型还在自己追加验证。界面为此增加两项操作，都在[`turn_pacing.py`](../../src/harnessix/product_ui/turn_pacing.py)，
以Mixin `TurnPacing`并入`ProductApp`（自己的定时器和动作，主应用类不增长）：

- **一键收尾（`Ctrl+F`）**：`wrap_up`向当前Turn发送固定的补充说明`WRAP_UP_MESSAGE`（与`Ctrl+S`同一条Steer通道）。
  Turn不可补充说明时报`turn_control_stale`。审批窗口自动弹出后主界面操作停用，窗口自己接住`Ctrl+F`：关闭窗口、返回
  `WrapUpFromApproval`，`InteractionPresenter.approval`直接调用同一个`wrap_up`，这条审批随后按收尾规则拒绝（ADR 0148第5版）。
  主界面的`Ctrl+F`不经交互门闩（`TurnPacing._send_wrap_up`）：自动弹窗正在读取审批证据时门闩已被占用，经门闩发送会把按键
  悄悄丢掉。两条入口都经`InteractionPresenter.wrap_up`：先记下本轮已要求收尾（同一轮只发一次），收尾说明回到界面之前也
  不再为这一轮弹审批窗口；发送失败时撤销记录（ADR 0148第6版）。
- **运行时间检查点**：[`turn_checkpoint.py`](../../src/harnessix/product_ui/turn_checkpoint.py)的`ActiveTimeMeter`
  按Turn累计实际运行时间——每秒观察一次当前Turn的状态，只有已接受、准备上下文、调用模型、执行工具、收尾这些状态计时，
  等待审批、等待操作、等待回答不计；Turn变了就从零开始。满60分钟且没有其他窗口打开时，`run_checkpoint`弹出
  [`CheckpointScreen`](../../src/harnessix/product_ui/interaction_screens.py)：继续（重新计时）、收尾（发送收尾说明）、
  停止（取消Turn），`Esc`等同继续。5分钟无人回应时窗口调用暂停回调取消Turn并改为“已暂停”的说明；此后选继续或收尾，
  等Turn结束后提交新的一轮（`CONTINUE_PROMPT`、`WRAP_UP_PROMPT`），选停止就停在这里。询问期间任务自己结束，
  定时器关闭窗口。暂停失败时关闭窗口并显示错误。
- **内核时限**：[`interactive_turn_budget`](../../src/harnessix/product_ui/turn_budget.py)把终端界面的墙钟预算放到
  协议上限86,400秒作为兜底；`exec`的预算不变。计时只在界面进程内，不写入会话记录，重新打开界面后从零开始。
- **关闭时的定时器**：应用关闭时Textual先移除全部界面、再停止定时器，其间`_tick_checkpoint`还可能触发一次；
  `screen_stack`为空时它直接返回（0.10.0b23、b24在这里抛出`IndexError`，退出时显示报错）。

判断“Turn还在运行”用`ACTIVE_TURN_STATES`：`active_turn_control`对已结束的Turn也返回控制对象，不能用它是否为空来判断。
回归见`test_time_checkpoint.py`（计时规则、及时继续、选择收尾、无人回应后暂停再继续或收尾、暂停后停止、任务先结束）
与`test_wrap_up.py`。

## 当前增量：审批清单列出将新建的目录（ADR 0137）

补丁在不存在的目录里新建文件时，差异正文以`new directory <路径>`行开头。[`diff_view.py`](../../src/harnessix/product_ui/diff_view.py)
把这些行并入文件清单，显示为“新建目录  路径”，“共 N 个文件”仍只计文件。对话记录里的失败原因沿用
[`tool_summary.py`](../../src/harnessix/product_ui/tool_summary.py)的既有规则（说明的首句加错误码），本模块没有新增文案表：
`workspace_wrong_file_type`显示“路径中已有的父级不是目录，无法在其下创建文件”，`workspace_parent_missing`显示
“缺失资源的父目录不存在”，首句之后写给模型的下一步不显示。回归见`test_diff_view.py`、`test_tool_summary.py`。

## 当前增量：百炼qwen3.8的思考设置随默认预设生效（0.10.0b19）

- [`configure_cli`](../../src/harnessix/product_ui/configure_cli.py)的`_thinking_options`不再查显式开关：百炼`qwen3.8-max*`、`qwen3.8-flash*`已由默认预设提供思考协议（见[产品配置模块设计](product-config.md)），不写`--thinking`时就是“只在工具步骤思考”，写了则按所写的档位。
- 没有任何协议可用的端点写`--thinking`仍被拒绝并给出三条出路，文案不变。
- 用户手册新增“思考模式怎么选”：默认值、小窗口默认不思考的原因，以及关闭思考的代价。

## 当前增量：读过大文件的会话可以重新打开（0.10.0b17）

- **缺陷**：重新打开会话时界面显示“连接中断，按 Ctrl+R 重新连接 · 公开结果未通过保护校验（public_output_limit）”，会话打不开。[`RecoverableAgentSession.hydrate_thread`](../../src/harnessix/product_ui/session.py)按协商上限一次读256个历史事件；服务端对单页有公开数据保护扫描的资源上限（如JSON节点数），带着较多搜索、读取结果的一页会被整页拒绝。无人值守客户端遇到这种拒绝会减半页长重读，界面没有。
- **修复**：历史回放（`_replay_page`）与实时轮询（`poll_thread`）都经[`read_event_page`](../../src/harnessix/sdk/event_pages.py)读取，被拒时减半重读；缩小后的页长记在Session上，后续各页与重连后沿用，不再从协商值重新试探。单个事件仍被拒绝时照旧报错。
- **验证**：[`test_recoverable_session.py`](../../tests/product_ui/test_recoverable_session.py)；三个真实会话（410～1,602个事件）修复前打不开、修复后恢复出对话记录与上一轮的结束状态。

## 当前增量：审批窗口、计时与几处提示（0.10.0b16）

两轮Beta反馈里不涉及设计取舍的界面问题，逐条以测试复现后修复：

- **审批窗口从开头显示（RT-01）。** [`ApprovalScreen`](../../src/harnessix/product_ui/interaction_screens.py)的证据区是`RichLog`，默认随写入滚到末尾：三个文件的修改，用户看到的是最后一个文件的最后几行，文件清单和前两个文件都在视口之外；焦点在按钮上，`PgUp`也到不了证据区。现在`auto_scroll=False`，并在Screen上绑定`pageup`/`pagedown`（`action_page_evidence`）直接翻看证据，焦点留在按钮上；提示行写明`PgUp/PgDn 翻看`。
- **“已运行”不再归零（HX-08）。** [`ActivityIndicator.follow`](../../src/harnessix/product_ui/activity_indicator.py)在Turn离开运行状态时丢掉了起点。沙箱命令的自动批准也会经过约40毫秒的`waiting_approval`，所以实际显示的是“距上一条命令的时间”。现在等待用户时只隐藏、保留同一轮的起点，等待审批的时间计入，与本轮时间上限的口径一致；换了Turn才重新计时。
- **配置目录不合规时说清楚（HX-12）。** [`configure_cli`](../../src/harnessix/product_ui/configure_cli.py)遇到`product_config_permissions`时由`_config_directory_problem`指出是哪个目录、当前权限、需要的权限和修正命令；错误码与`--json`输出不变，判断不出原因时沿用原提示。
- **诊断与导出可以指定状态目录（HX-07）。** [`data_cli`](../../src/harnessix/product_ui/data_cli.py)的`export`、`diagnostics`增加`--state-directory`，规则与`harnessix code`相同；一个会话也没读到时，回执增加`threads: 0`、所查的`state_directory`和一句提示，避免把空结果当成没有问题。
- **列出与删除也认状态目录（0.10.0b64）。** `list`、`delete`增加`--state-directory`，`given_state_directory`按`harnessix code`的规则取它或`HARNESSIX_PRODUCT_STATE_DIRECTORY`。`list`在默认目录的各项之外追加这一项（带`state_directory`）；`delete --workspace`按同一规则找目录，`--fingerprint`仍只指默认目录。默认目录以外的目标必须通过`is_state_directory`（有`runtime`子目录和`state_owner_anchor`锁目录）才列出或删除，否则`data_workspace_missing`，防止把填错的项目目录整个删除；确认口令是目录名。没有给出状态目录时与此前完全相同。此前`list`看不到、`delete`删不掉用自定义状态目录跑过的会话。
- **被取消的命令显示“已取消”（HX-10）。** [`tool_result_text`](../../src/harnessix/product_ui/tool_summary.py)对`process_cancelled`只显示“已取消”：这是用户要的结果，不再套用“失败：说明（错误码）”的格式把写给审计的说明原样展示出来。
- **连接失败后怎样继续（HX-05）。** [`rendering`](../../src/harnessix/product_ui/rendering.py)的`provider_transport`一行补上“已完成的修改都保留着，直接发送‘继续’就能接着做”。

## 当前增量：`--thinking`不再静默失效（0.10.0b16）

- Beta反馈HX-03：[`configure_cli`](../../src/harnessix/product_ui/configure_cli.py)的`_thinking_options`在`--thinking-protocol auto`且端点没有默认预设时，把协议留空，`--thinking off`被原样写入却到不了模型。
- 现在用户显式写了`--thinking`而预设没有协议时，先查[`explicit_thinking_switch`](../../src/harnessix/product_config/wizard.py)（见[产品配置模块设计](product-config.md)）；查到就启用该协议，设置随请求发出。
- 仍然没有协议时拒绝配置（`product_configure_invalid`，退出码2，不写文件），提示三条出路：去掉`--thinking`、用`--thinking-protocol`指定开关格式、或在确认模型本身不思考时用`--thinking-protocol none`。此前`tool_steps`/`every_step`在这种情况下只得到“配置向导参数不符合契约”，`off`则被静默接受。
- 显式的`--thinking-protocol none`加`--thinking off`照常接受：不发送任何思考参数。未写`--thinking`时行为不变。

## 当前增量：沙箱外命令减少询问（ADR 0128，0.10.0b14）

- 用户决定（2026-11-11）：Windows不做操作系统级沙箱，参考Claude Code减少询问。服务端策略不变，自动批准发生在交互客户端并写明原因；无人值守的`exec`不使用这些规则。
- [`approval_rules.py`](../../src/harnessix/product_ui/approval_rules.py)：`CommandRules`绑定工作区与规则文件（工作区状态目录下的`approval-rules.json`，私有JSON，按Shell种类保存），`reason(cmd)`依次判断内置只读命令（文本判断见[产品配置模块设计](product-config.md)的`command_rules`，再把路径解析符号链接复核）和用户保存的前缀，`offer(cmd)`给出可以保存的前缀。只对`host_command.*`的进程审批生效。`save_rules`只替换当前Shell的条目，
  同一文件里其他Shell保存的条目原样保留（0.10.0b64起；此前保存或`approvals --remove`会把它们丢掉）。
- [`ApprovalAutomation`](../../src/harnessix/product_ui/approval_automation.py)增加`command_rules`：`reason(pending)`返回自动批准的原因（本会话规则、只读命令、匹配保存的规则），`remember(pending)`在有可保存前缀时长期保存，否则沿用本会话的完全相同匹配。
- 审批窗口第二个按钮的文案由模块函数`_remember_label`决定：修改类“批准并自动接受本会话的修改”，命令可保存规则时“批准并以后不再询问：<前缀> *”，否则“批准并在本会话允许相同操作”。`ProductController`接收`automation`并暴露`rule_offer`；F1帮助的条目选择合并为一次`current_error_help`调用，`InteractionPresenter`不增长。
- [`approvals_cli.py`](../../src/harnessix/product_ui/approvals_cli.py)：`harnessix code approvals [工作区] [--remove 序号]`列出、撤销规则。

## 当前增量：Windows上删除工作区数据（0.10.0b13）

- [`data_cli.delete_workspace_state`](../../src/harnessix/product_ui/data_cli.py)此前在持有状态宿主锁期间整树删除工作区目录；锁文件与被固定的目录就在这棵树里，POSIX可删除仍打开的文件，Windows不能，`harnessix data delete`对用过的工作区一律失败（2026-11-11 Windows实机测试）。现在持锁期间删除锁目录以外的全部数据（确认没有运行中的宿主），释放锁后再删除锁目录与工作区目录本身。

## 当前增量：宿主补发的说明显示为“提示”（ADR 0147、0109、0135）

- 完成守卫、回复恢复（截断或空回复）与工具步骤说明（命令账本）是宿主在Turn中途写给模型的英文`user_message` Item。此前它们按用户消息显示，
  界面上成了“你：[Harnessix host notice] …”，像是用户自己说的话。
- [`rendering.transcript_lines`](../../src/harnessix/product_ui/rendering.py)现在按Item身份识别这三类说明
  （`completion_notice_item_id`、`recovery_notice_item_id`、`step_notice_item_id`，由Turn与步骤派生），各显示为一行弱化的“提示”
  加一句中文（“模型停下时任务还没有做完，已提示它继续”“模型的回复被截断、没有内容或把工具调用写成了文字，已提示它继续”“已把重复或前后结果不一致的命令、修改告知模型”），不显示英文正文。判定只按身份、不按正文前缀：用户自己输入同样的文字仍显示为“你”。
- 会话基线与预算、目录说明保持不显示（见下两节）。只有用户自己那一条输入的Turn不做身份派生；派生结果按Turn与步骤缓存。
  回归见[`test_rendering_host_notices.py`](../../tests/product_ui/test_rendering_host_notices.py)。

## 当前增量：不显示会话基线的宿主说明（ADR 0131）

- Agent在会话开始时记录工作区已有的未提交改动，并在这些改动被还原或删除时提示模型一次（见[Agent模块设计](agent.md)“会话基线”）。两条说明都是给模型看的英文`user_message`。[`rendering.transcript_lines`](../../src/harnessix/product_ui/rendering.py)按`is_session_baseline_notice(turn_id, item_id)`跳过它们，对话里不出现用户没有说过的话；界面既有文字不变。回归见`tests/agent/test_session_baseline.py`。

## 当前增量：按平台给出Shell配置文件（0.10.0b12）

- 三平台对照测试发现：缺少API Key时[`startup_failure.api_key_setup_text`](../../src/harnessix/product_ui/startup_failure.py)在Linux上也提示`~/.bash_profile`，而Linux的bash交互Shell读`~/.bashrc`。现按`sys.platform`区分：macOS终端开登录Shell，提示`~/.zshrc`或`~/.bash_profile`；Linux提示`~/.bashrc`或`~/.zshrc`；Windows仍为PowerShell的`$env:`与`setx`。配置向导成功提示复用同一函数。

## 当前增量：Windows自动找到可用的Git（0.10.0b11）

- Windows 11实机（Git for Windows 2.53默认安装）：PATH上的`cmd\git.exe`与`git-lfs.exe`、`mingw64\bin\git.exe`与`git-upload-pack.exe`等互为硬链接，产品Git绑定（`validate_windows_git_executable`）拒绝多硬链接EXE，`harnessix code`、`exec`与`doctor`都以`product_git_invalid`停止，用户装好就无法使用。[`git_detection.bindable_windows_git`](../../src/harnessix/product_ui/git_detection.py)在未显式指定时，依次尝试PATH上的git、同一安装的`bin\git.exe`和`mingw64\bin\git.exe`，取第一个能通过同一绑定校验的；绑定规则本身不变。修复提示补充“Windows 上用 Git 安装目录下的 bin\git.exe”。

## 当前增量：配置向导先选服务商和模型（0.10.0b11）

- 产品面向国内用户，此前向导依次询问“Provider类型(openai_chat/anthropic)”“Base URL”“模型标识”，用户要自己查接口地址和模型名，成功后只打印JSON收据。[`configure_cli.py`](../../src/harnessix/product_ui/configure_cli.py)承接`harnessix code configure`（从`cli.py`移出，`cli.py`只分派）：交互模式先列出DeepSeek官方、阿里云百炼、智谱和“其他兼容OpenAI接口的服务”，再列该家推荐模型与[`cost_estimate`](../../src/harnessix/product_ui/cost_estimate.py)中核对过的人民币牌价，直接回车选第一项（便宜够用的型号）。服务商目录见[产品配置模块设计](product-config.md)“服务商菜单”。
- 地址与Key变量名取自服务商预设；上下文窗口、思考协议、等待时间与`tool_choice`仍由按端点核对的各表决定，菜单不重复登记。“其他”按OpenAI兼容接口手动填写，变量名仍为`MODEL_API_KEY`；命令行给出的字段优先且不再询问；`--vendor`供脚本使用，不给`--model`时取该家默认模型。
- 交互模式下已有配置时先显示当前模型并询问是否替换，同意后以此刻的文件摘要作为CAS期望值，期间被其他进程改写仍按冲突拒绝；不同意则不修改。非交互仍要求`--replace --expected-source-sha256`。
- 成功后用中文说明下一步：Key未设置时复用[`startup_failure.api_key_setup_text`](../../src/harnessix/product_ui/startup_failure.py)给出按平台的设置命令，已设置时说明已检测到（不显示值）。`--json`保留原有的JSON收据与stderr JSON错误；不加时错误也改为中文一行。安装验收脚本改为加`--json`。

## 当前增量：费用显示的准确性（0.10.0b10）

用户要求核查状态栏Token与费用（涉及用户费用）。用2026-11-10用户会话逐轮复算：成功步骤的Token即服务商报告的计费用量（输入`prompt_tokens`、输出`completion_tokens`，思考Token含在输出内），金额与牌价复算一致；以下问题已修正：

- **中断的模型请求**：读超时、流中断或在调用模型时取消，该次请求用量未报告，却可能已计费（ADR 0123第6节“计费未知”）。此前状态栏仍显示“费用≤¥x”，并不是上限。投影的`TurnProjection.interrupted_model_call`在轮次从calling_model直接进入failed/interrupted/cancelling/cancelled时置位（鉴权失败、限流这类HTTP错误确定未计费，不计入）；重新打开时按`provider_*`终态错误推断。置位后显示“已知费用≤¥x · 另有中断的请求可能已计费”。精确的未知请求次数与每步实际模型需要协议字段，列为后续。
- **按确切型号匹配牌价**：[`cost_estimate`](../../src/harnessix/product_ui/cost_estimate.py)此前按前缀匹配，百炼`deepseek-v4-pro-0813`会套用`deepseek-v4-pro`的牌价，而其输出单价更高，“上限”可能偏低。现在只登记官方价格页核对过的确切型号，其余显示“费用未知”（不再附内部原因码）。
- **一律人民币**：产品面向中国用户；DeepSeek官方接口此前按美元牌价显示“$”，而国内账户以人民币计费。现按DeepSeek中文价格页的人民币高峰价（flash 2/8元，v4-pro 9/27元每百万）作为上限，货币类型只保留CNY，提醒档位只保留人民币。
- **标注“本轮”**：状态栏显示“本轮 N tokens · 费用≤¥x”，避免误以为是整个会话的累计。
- 已知限制：切换模型后回看旧的一轮，仍按当前模型牌价计算；需要协议提供每步实际模型后修正。

## 当前增量：思考过程实时显示（0.10.0b9）

- 投影按约定身份把思考预览流标为`reasoning`，渲染为弱化的“思考：<最近3行，最多240字>”，显示在实时区，不进入历史；轮次离开calling_model即清除。
- 修正b8指示器：投影的`model_step`在实时运行时是已结算用量的步数，“生成回复中”此前永远不会出现；现按“流步骤号大于已结算步数且非思考流”判断。

- 顶层`harnessix -V/--version`显示已安装版本（[`cli.py`](../../src/harnessix/cli.py)读取包元数据）；此前用户输入`--version`得到“缺少子命令”。

- 启动失败的说明：[`startup_failure.startup_failure_text`](../../src/harnessix/product_ui/startup_failure.py)先用一句白话说明为什么不能启动，再按编号给出可照做的步骤；缺少API Key时从配置文件读出环境变量名，给出可直接复制的`export`命令（Windows为PowerShell的`$env:`与`setx`）。`harnessix code`与`exec`启动失败都改用它；完整检查清单仍由`harnessix code doctor`输出。此前启动失败直接打印整张预检清单，原因夹在英文原因码里（2026-11-10 macOS实测）。

## 当前增量：运行中的动态指示（0.10.0b8）

- 用户反馈：模型思考或整段生成写文件内容时，界面几十秒只有静止的“思考中”，看起来像卡住（百炼qwen3.8实测流中静默13～27秒）。[`ActivityIndicator`](../../src/harnessix/product_ui/activity_indicator.py)位于对话与状态栏之间，只在Agent自己运行（accepted、preparing_context、calling_model、executing_tools、finalizing、cancelling）时显示一行“⠹ 思考中 · 已运行 23 秒”；当前步骤已收到正文时显示“生成回复中”。等待审批或回答时隐藏，因为那时在等人。定时器每0.12秒只更新这一行，不重绘对话；计时从界面第一次看到这一轮开始。
- 模型思考内容（`reasoning_content`）目前在模型适配器里被丢弃，界面看不到；实时显示思考过程需要从适配器、运行时到协议逐层增加临时事件，列为下一步。

## 当前增量：改配置后启动时的切换前提（0.10.0b8）

- `_server_command`经[`activation.activation_arguments`](../../src/harnessix/product_ui/activation.py)附加`--expected-active-*`：用户未显式给出时，只读工作区`product-config.db`的当前活动指针原样交出，使用户用`configure`改过的配置在下次打开时生效。此前Server以`product_config_conflict`退出，TUI只显示“连接中断……server_closed”，`exec`同样失败。详见[产品配置模块设计](product-config.md)。

## 当前增量：不显示预算与目录说明（ADR 0132）

- 开启请求只追加后，Agent会把预算关口与目录变化的说明写成给模型看的`user_message` Item（见[Agent模块设计](agent.md)“请求只追加与压缩点校准”）。[`rendering.transcript_lines`](../../src/harnessix/product_ui/rendering.py)按Turn收集Item身份，用`request_note_ids(turn_id, item_ids)`识别并跳过它们，与取消后的宿主说明同一处处理：这些说明不是用户输入，不显示为“你”。目录说明按序号递增识别，视图里该Turn的Item不完整时可能显示出个别说明，不影响功能。

## 当前增量：不显示取消后的宿主说明（0.10.0b8）

- Agent在上一轮被用户取消后，会在新一轮用户输入之后追加一条给模型看的宿主说明（见[Agent模块设计](agent.md)“取消后的宿主说明”）。[`rendering.transcript_lines`](../../src/harnessix/product_ui/rendering.py)按其确定身份`cancelled_turn_notice_item_id(turn_id)`跳过这一项，对话里上一轮已显示“任务已取消”。

## 当前增量：多文件修改的一行说明与任务失败的F1帮助（0.10.0b7）

- F1帮助此前只看控制器的连接通知（`last_notice`），模型服务拒绝API Key、限流、网络不通、上下文超长等任务失败时，按F1仍显示通用使用说明（0.10.0b5在macOS实测），而使用说明本身写着“遇到错误时按F1可查看原因和处理办法”。现在[`error_help.current_error_help`](../../src/harnessix/product_ui/error_help.py)先看连接通知，再看当前会话最近一轮是否以`failed`或`interrupted`结束：常见错误码有静态条目，写明原因、影响和处理办法；其他错误码显示通用的“上一轮任务未完成”，不回显错误码或服务返回的原文。都没有时才显示使用说明。
- [`tool_summary.py`](../../src/harnessix/product_ui/tool_summary.py)的`_patch_summary`：一次修改一两个文件时照旧列出路径；三个及以上时显示“修改 N 个文件：第一个路径 等”。对话记录和审批窗口开头共用这句说明。247实测一次修改8个深层文件时，原来把8条长路径拼成一行，审批标题被截断。完整文件清单仍在审批窗口的“将要做的修改”和差异中。

## 当前增量：“未知效果”的白话说明（0.10.0b6）

- [`rendering.py`](../../src/harnessix/product_ui/rendering.py)的`_FAILURE_TEXT`增加`uncertain_effect`：“操作结果无法确认，本轮已停止且不会自动重做；请先检查工作区改动（如 git status）再继续”。此前显示内部文案“存在未知效果，禁止自动重放；触发原因：…（uncertain_effect）”。同一会话仍可继续发送任务。同版本修复了最常见的误报来源，即大补丁的审批预览超时，见[delivery模块设计](delivery.md)“Review规划读取期限”。

## 当前增量：状态栏模型、差异分段与F1使用说明（0.10.0b5）

- 状态栏在进展之后显示活动Profile的首选模型（`cost_estimate.chain_model_name`，经`ProductController`构造参数传入`ProductControllerState.model`）。
- [`diff_view.py`](../../src/harnessix/product_ui/diff_view.py)把每个文件的`diff`头换成“── 路径 ──”分隔行，并跳过首个`@@`之前的`---`/`+++`/`index`等文件头行；文件内容里以`---`开头的删除行不受影响。
- `HelpScreen(None)`显示静态使用说明（中文段落内不放空格：Rich按空格折行，长中文串会整体移到下一行，247实测“审批：Agent”后断行）；`InteractionPresenter.help`只在有最近错误码时显示错误条目。此前没有错误时回落到`product_internal_failure`，新用户按“帮助”看到的是内部错误说明。

## 当前增量：终端界面易用性第二轮（0.10.0b4）

2026-11-10在247上用tmux驱动TUI完成真实开发任务时发现的问题，按用户“易用、稳定、功能可用”的要求修复：

- **审批与提问自动弹窗**：[`InteractionPresenter.prompt_later`](../../src/harnessix/product_ui/interaction_presenter.py)在新的待审批或待回答项出现约2秒后弹窗，届时仍在等待且没有其他弹窗、Intent才打开。延迟避免沙箱策略或“自动接受修改”即将决定的审批一闪而过。每项只自动弹出一次（自动或用户手动打开都记为已弹出），选“暂不处理”后不再打扰，`Ctrl+A`/`Ctrl+U`仍可打开。审批窗口在读取证据之后、显示之前再确认一次这条审批仍等用户决定；窗口打开后，它所对应的审批不再等用户决定（已被拒绝或批准、本轮结束、本轮已要求收尾）时，每次界面更新由`InteractionPresenter.close_resolved_approval`关闭窗口，不产生审批结果，结果照常显示在对话记录里（ADR 0148第6版）。
- **情境快捷键**：`ProductApp.check_action`经`action_enabled`判断，审批、回答、取消、补充说明、重连只在可用时显示和响应，底部快捷键栏随状态刷新（`refresh_bindings`）；去掉Textual命令面板；“取消Turn”“补充Turn”改为“取消任务”“补充说明”。
- **启动时先画界面再连接**：`ProductApp.on_mount`不再原地等待`controller.start`，改为由[`ControllerStartup`](../../src/harnessix/product_ui/controller_startup.py)在后台Worker里启动。Textual处理完挂载才画第一帧，此前Agent Server启动慢时（它要先逐个启动已信任的MCP Server，每个的启动握手与读取工具目录各有30秒期限）终端一直空白，实测一个25秒才就绪的Server让用户对着空白终端等了近30秒。现在界面立即画出，[`ActivityIndicator`](../../src/harnessix/product_ui/activity_indicator.py)在`STARTING`阶段显示转动符号、在等什么和已等待的时间（`connecting_text`）：没有MCP Server时是“正在连接”，有时是启动入口算好的一句话（`StartRequest.connecting_note`，由`mcp_startup_line`生成，最多列3个名字，经主视图交给运行指示），例如“⠹ 正在启动 4 个 MCP Server（git、memory、s8 等） · 已等待 9 秒”。启动完成前Controller不接收操作，新建会话与自动接受修改列入情境操作，此时不显示也不响应；`Ctrl+Q`可以直接退出：先取消启动Worker并等它收尾（`ControllerStartup.cancel`）（握手途中被取消时SDK客户端自己关闭Transport、回收Agent Server子进程），再关闭Controller。
- **启动时没连上的MCP Server**：此前Server启动失败只写进Agent Server的后台日志，会话里只是少了它的工具，界面没有任何提示（ADR 0127第5条“留待后续”）。现在握手结果带上`unavailable_mcp_servers`：[`RecoverableAgentSession.connect`](../../src/harnessix/product_ui/session.py)把握手结果存进`ProductConnection.initialized`；[`thread_selection._open_threads`](../../src/harnessix/product_ui/thread_selection.py)返回`OpenedConnection`（键名就是Controller快照字段名，`ProductController._open`整体发布），其中带上`ProductControllerState.unavailable_mcp_servers`，每次（重新）连接时更新。[`mcp_notice.py`](../../src/harnessix/product_ui/mcp_notice.py)给出状态栏的一段（一个时写名字，例如“MCP github 没有启动（F1）”，多个时写个数）与F1帮助条目（`mcp_server_unavailable`：每个Server一行原因，原因取`product_config.mcp_status.mcp_problem_text`的固定说明；处理办法是单独运行命令、预先下载、代理、doctor与撤销信任）。F1先说明错误与本轮失败，都没有时才说明MCP，再没有时显示使用说明。`harnessix code doctor`对已信任的Server改为“已信任，会话开始时启动（这里没有试运行；启动失败时界面底部会提示，按 F1 看原因）”，不再暗示它一定能启动。（ADR 0127第3版起括号里改为“启动失败或有工具被跳过时……”，并加上跳过的工具，见本文开头的增量。）
- **弹窗期间的快捷键**：弹窗打开时Textual只把按键交给弹窗，应用级快捷键里只有声明为优先（`priority=True`）的还能响应。`Ctrl+Q`是优先绑定，任何弹窗打开时都能退出，待审批的操作不会因此执行；新建会话、重连、F1帮助在弹窗期间不可用（同一时刻只允许一个交互），列入`_MAIN_SCREEN_ACTIONS`，快捷键栏此时只显示退出。此前`Ctrl+Q`不是优先绑定，弹窗打开时按下没有反应，快捷键栏却仍显示“退出”“新建会话”“帮助”。
- **结果未知与MCP调用失败的说明**：Trusted Action没有登记专门文案的失败，工具结果里的公开消息都是同一句“Trusted Action未成功；详细事实请查询审计记录”，用户没有查看审计记录的命令。[`tool_summary.py`](../../src/harnessix/product_ui/tool_summary.py)的`_ERRORS`为Router自身产生的通用码给出说明：有副作用的操作被取消、执行超时或出错（`cancelled_write_effect_unknown`、`write_effect_timeout_unknown`、`unexpected_write_error`）分别说明“这次操作可能已经执行、不会自动重做、请自己核对效果”；`uncertain_external_effect`只由MCP执行器报告（调用发出后超时、断开、有副作用的工具返回错误，或结果太大、不合格式，见[MCP模块设计](mcp.md)）（ADR 0127第3版起Server明确报告的错误不再算在这里，改为`mcp_tool_error`交给Agent），说明到对应的服务里核对；产品把MCP工具都按有副作用处理（`product_actions.mcp_composition`），这些情况在产品里都是这个码。公开码合并了这几种原因，界面无法再区分超时与报错。结论为`unknown`、错误码又不在表里时（如`host_interrupted`、`write_output_limit_unknown`）统一显示`_UNKNOWN_EFFECT`，不附错误码。MCP执行阶段可公开的失败码（`trusted_actions.public_outcomes`的MCP一组）公开消息都是这同一句，`_ERRORS`逐个给出原因：调用发出前被拒绝的说明“没有执行”，连接因此被记为不可用的还说明这个Server本次会话停用、重新打开Harnessix即可再用；只读工具已执行但结果没有交给Agent的（超时、返回错误、结果超过1 MB或不符合声明的格式等）说明原因，这几个码只在声明了只读MCP工具的其他宿主里出现。测试按公开码集合逐个检查，新增公开码时必须补上说明。一轮以`uncertain_effect`停止时，[`rendering.py`](../../src/harnessix/product_ui/rendering.py)的`_FAILURE_TEXT`与F1帮助（[`error_help.py`](../../src/harnessix/product_ui/error_help.py)）分开说明修改文件、运行命令（看工作区改动）和MCP工具（效果在工作区之外，到对应的服务里确认）两种情形。[`mcp_cli.py`](../../src/harnessix/product_ui/mcp_cli.py)的`_trust_target`在名字不在配置里时列出现有名字，此前显示内部代码`mcp_server_not_configured`。
- **白话状态栏**：去掉`ready · 连接代际N`与`Turn <内部状态>`，改为“就绪/思考中/执行中/等待你审批（Ctrl+A）/已完成”等（`rendering.turn_status_label`）；连接异常时显示“连接中断，按 Ctrl+R 重新连接”。Token显示千分位，费用文案缩短为“费用≤¥x”。
- **累计用量**：[`projection.py`](../../src/harnessix/product_ui/projection.py)此前用逐步用量事件覆盖Turn用量，快照刷新时又恢复累计值，状态栏数字忽大忽小、结束时偏低。现在逐步累加，`TurnProjection.usage_cursor`记录用量已计入到哪个事件游标，快照已含的步骤重放时不再计入。
- **对话记录**：操作与结果合成一行（“读取 a.py → 完成”），并行调用不再错位；计划状态用✓/▸/○；Agent回复按Markdown排版，角色着色，操作过程弱化显示。会话列表显示创建时间、状态和轮数，选中会话用当前Turn的实时状态。
- **只追加的对话渲染**：此前每次刷新清空并重写全部对话，3000行约需340ms（本机实测），长会话流式输出时会卡顿。[`TranscriptPane`](../../src/harnessix/product_ui/transcript_pane.py)把开头连续的定稿行追加进历史区（`RichLog`），尚未定稿的行（进行中的操作、待决审批、流式文本）在下方实时区显示；切换会话、历史不一致或终端尺寸变化时才整体重绘。终端窄于90列时收起会话列表。
- **Ctrl+Q退出卡死**：`ProductApp`曾用`self._closing`记录退出，与Textual消息泵的同名内部属性冲突；置为True后`post_message`丢弃全部消息（包括Textual自己的`ExitApp`），界面不再响应、无法退出。改名为`_quitting`。原有测试直接调用`_close_and_exit`且替换了`exit`，没有覆盖真实按键路径；新回归`test_ctrl_q_really_exits`真实按下Ctrl+Q，回归时5秒内失败而不是挂起CI。
- **取消与失败的说明**：用户取消显示为“任务已取消”（弱化），不再是“错误：cancelled”；API Key错误、限流、网络、上下文超长、预算耗尽等常见失败用白话说明处理办法，其余显示“说明（错误码）”。
- **审批窗口**：开头一句话说明Agent要做什么（与对话记录共用`tool_summary.describe_tool`），会删除或覆盖数据时加提醒；工具版本、策略和指纹缩为底部一行弱化显示。

回归见`tests/product_ui/test_tui_usability.py`、`test_usage_projection.py`与更新后的`test_rendering.py`。

## 当前增量：命令行输出统一为UTF-8（0.10.0b3）

顶层入口`harnessix.cli.main`先把标准输出和错误重配为UTF-8，保留各自原有的错误处理方式。Windows把重定向到管道或文件的输出按旧代码页（如cp1252）编码，此前`harnessix --help`等命令打印中文时抛`UnicodeEncodeError`退出；交互控制台本来就是UTF-8，不受影响。回归见`tests/test_cli_output_encoding.py`。

## 当前增量：Skill清单命令（ADR 0125）

`harnessix skills list [工作区]`由`skills_cli.py`解析参数，内容来自`product_actions/skill_diagnostics.py`，使用与Agent启动相同的来源和解析规则，不读写状态库。

## 当前增量：对话记录用人话描述工具调用（0.10.0b2）

[`tool_summary.py`](../../src/harnessix/product_ui/tool_summary.py)把工具调用、结果和审批转成一行说明，`rendering.py`改用它：命令显示“运行（沙箱内/沙箱外）：<命令首行>”，Patch显示涉及的文件，读写搜索显示目标；`update_plan`由计划行展示，不再重复。结果只显示“完成（退出码N）”或简短失败原因（常见错误码有中文说明，其余取错误信息首句并附错误码），不转述写给模型的诊断提示。读取、搜索与修改文件的失败说明自[ADR 0129](../adr/0129-file-tool-leniency-and-correctable-rejections.md)起是写给模型的英文：`_USER_REASONS`按错误码保留用户此前看到的中文原因，只在收到英文说明时使用，同一错误码其他来源的中文说明照原样截取首句。审批行显示“等待你审批（Ctrl+A）”“已批准”“已拒绝：原因”，决定者以`harnessix:`开头的系统审批（沙箱策略自动放行）不展示。回归见`test_tool_summary.py`、`test_rendering.py`与`test_rejection_rendering.py`。

## 当前增量：首次输入即开始会话与输入框焦点

- 没有选中会话时，输入框仍可输入：`ProductController._submit_prompt`先按`CreateThreadIntent`同样的方式新建Thread，再提交本次输入；`Ctrl+N`保留，用于另开会话。空会话提示改为“输入任务并按 Enter 开始；Ctrl+N 可另开新会话。”
- `ProductMainView.update_composer`在输入框由禁用变为可用时把焦点交还输入框。禁用期间（Intent进行中、Turn运行中）Textual会把焦点移到会话列表，此前用户必须按Tab或点击才能继续输入。
- 输入框自带`Ctrl+A/E/U/X`（行首、行尾、删除整行、剪切），输入框有焦点时会截获同名界面快捷键。`ProductApp`把审批、自动接受修改、回答、取消Turn四个绑定设为优先；`check_action`在弹窗打开时停用主界面操作，按键留给弹窗里的输入框。
- 审批窗口：`diff_view.readable_diff`把差异Artifact的逐行JSON记录（文件条目与按`sequence`排序的diff正文）整理成文件清单与着色统一diff；修改类审批只显示它，格式不符时回退到原文。打开时焦点在“批准”（不可批准时在“拒绝”），按钮下方显示按键提示。回归见`test_diff_view.py`与`test_interaction_screens.py::test_approval_screen_shows_a_readable_diff_and_enter_approves`。
- 回归：`tests/product_ui/test_app.py::test_composer_takes_focus_whenever_it_becomes_usable`只用键盘完成首条输入、Turn结束后续输入、`Ctrl+N`，以及输入框有焦点时的`Ctrl+E`。

## 当前增量：MCP Server命令与Doctor结论（ADR 0127）

- `harnessix mcp list|trust|untrust`由[`mcp_cli.py`](../../src/harnessix/product_ui/mcp_cli.py)解析参数，状态来自`product_config/mcp_status.py`，读取`~/.harnessix/mcp.json`，不读写状态库：
  - `list`逐个列出Server的状态（已信任、未信任、定义已变化、不可用）、解析后的命令和参数；配置文件本身无效时写到stderr并返回2。
    读不了文件（没有读权限、路径是目录）时报`mcp_config_unreadable`“mcp.json 无法读取”，只有内容解析失败才报“不是合法 JSON”
    （0.10.0b64起；此前两者都报后者）。
  - `trust <id>`先打印命令、参数和所需环境变量的名称（不打印值），说明它以用户权限在本机运行，再把定义指纹写入`~/.harnessix/mcp-trust.json`；定义或命令文件变化后需要重新信任。
  - `untrust <id>`删除该Server的信任记录。
- `code doctor`文本在检查结果之后追加MCP小节（`mcp_doctor_lines`），没有配置时不输出；JSON报告不变。
- `code doctor`文本中，结论为“可启动”时，不影响启动的失败项（如沙箱不可用）显示为“警告”；不可启动时仍显示“失败”。JSON报告中的状态值不变。
- 工作区信任文件改用与MCP信任文件相同的私有JSON写入（`product_config/private_json.py`：临时文件、仅当前用户可读写、原子替换），文件格式不变。

## 当前增量：零配置命令工具的请求（ADR 0111、0113）

- `harnessix code`、`harnessix code doctor` 和 `harnessix exec` 在没有指定 Action 配置（参数与 `HARNESSIX_PRODUCT_ACTION_CONFIG` 都没有）时：
  - `_preflight_request` 置 `zero_config_actions`；
  - `_server_command` 给 App Server 加 `--zero-config-actions`。
- 两处用同一判定 `zero_config_wanted`，不修改进程环境变量。用户设置 `HARNESSIX_ZERO_CONFIG_ACTIONS=0` 可关闭。
- 程序化与评测启动不经过这里，行为不变。
- **沙箱状态提示**（ADR 0113 第 6 节第二轮决定）：
  - [`preflight_text.py`](../../src/harnessix/product_ui/preflight_text.py) 从预检检查 `product_native_sandbox` 生成一行状态，例如“沙箱：已启用（macOS Seatbelt）”，或“沙箱：不可用，命令逐条审批（运行 harnessix code doctor 查看原因）”。没有这条检查（显式 Action 配置）时不显示。
  - `harnessix code` 把它经 `ProductController(sandbox=...)` 放进 `ProductControllerState.sandbox`，状态栏常驻显示；`harnessix exec` 开始时写到 stderr，`--quiet` 时不写。
  - Doctor 文本把修复标识翻成可照做的说明，显示为“修复动作：<标识>（<说明>）”；JSON 报告不变，只含稳定标识。

## 当前增量：类型化工具拒绝与配套协议升级

新PublicToolCallRejectionContent按原因显示正式中文拒绝信息（工具未注册 / 工具参数不是合法JSON），不生成执行、审批或重试操作。分页、重复页幂等、持久游标及瞬时Delta沿原投影规则，拒绝不落入Compaction分支。

完整契约、流程/时序/数据流、异常、迁移与回退见[专项详细设计](../changes/m09-r3-unknown-tool-recovery.md)。
对应回归见[验证用例](../../tests/product_ui/test_rejection_rendering.py)。此增量不构成R3真实编码质量或R4完整Git交付通过。
以下历史版本小节用于解释演进；新写版本与新连接行为以此节及现行摘要为准。

## 1. 模块摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/product_ui`](../../src/harnessix/product_ui/) |
| 当前职责 | 保存最小客户端恢复元数据；发送前持久分配Command ID；管理Agent SDK连接代际；串行处理类型化Intent；从Snapshot、Replay和Live Delta确定性生成单Thread产品视图；通过Textual提供会话、Plan、Tool、Approval、Question、Diff证据、Usage/Cost未知、Cancel、Steer和错误自助；由`harnessix code`装配本地stdio产品链 |
| 非职责 | 不实现配置向导与Doctor、自动业务命令重放、Agent状态机、Session数据库、Windows产品级Coding Tool、客户端价格推断或统一Trusted Action默认装配 |
| 上游调用者 | 顶层`harnessix code`入口、Textual事件循环和模块测试 |
| 下游端口 | `AgentTransportFactory → AgentClient → Agent Protocol`、`ClientStateStore → 本地私有文件` |
| 持久化 | `client-state.json`只保存身份、Command序列、选择、Cursor、关闭标志、Revision和摘要；排他锁文件为`.client-state.lock` |
| 平台 | 文件锁和原子替换按macOS/Linux/Windows分支实现；POSIX额外校验Owner与精确权限；Windows行为由CI验证，不以WSL替代 |
| 公共导出 | 包根导出状态合同、Store、投影Reducer、连接、Controller、冻结交互绑定/证据/Intent、纯交互投影和稳定错误帮助；Textual App与Screen从具体模块导入以保持可选依赖隔离 |
| 当前完成度 | 0.9.1a～f已由对应三平台CI关闭；0.9.3d退出期限分层由[CI 35847851813](https://github.com/carrie1988/Harnessix/actions/runs/35847851813)三次六Job成功验收，但不关闭0.9.3d整体 |
| 代码版本 | 已验收单一产品架构基线见[ADR 0081](../adr/0081-single-coding-agent-product-boundary.md)；退出期限修复Revision `c3cb22fc8465a7da1022c0bb9cc16ce9a5b7595b` |

本模块是终端表现层与Agent Protocol之间的**可恢复客户端应用层**。Agent Session和Protocol Request Ledger仍是
领域事实源；客户端文件不是Session副本，内存投影也不能反向修改Agent状态。

## 2. 需求背景、设计目标与非目标

### 2.1 需求背景

现有薄CLI直接持有进程内`client_instance_id`、Thread选择和Replay Cursor。进程退出或stdio断开后，如果客户端
重新生成身份或Command ID，服务端无法把重放识别为原命令；如果从已保存Cursor恢复但本地没有Transcript正文，
则界面只得到Cursor之后的增量，历史消息永久缺失。并发启动两个客户端还可能同时消费同一个Command序列。

生产客户端因此必须同时解决六个问题：

1. **稳定身份**：同一状态目录跨进程保持Client Instance ID和单调Command序列；
2. **提交顺序**：Command ID必须先原子落盘，再允许写入Transport；
3. **完整恢复**：冷启动从Cursor 0重建全文，只有同进程仍持有完整投影时才允许暖续传；
4. **临时与权威分离**：Live Delta只优化显示，持久`item_finished`始终覆盖临时文本。
5. **单写者并发**：Widget、轮询和按键不能并发操作同一个Transport或重复提交同一Intent；
6. **有界关闭**：退出先停止接收Intent，再排空或明确标记未知，不能把取消等待误当作领域命令失败；
7. **交互身份**：Approval、Question、Cancel和Steer必须逐字段绑定当前Thread/Turn及领域请求；
8. **证据完整性**：需要Diff Artifact的批准必须验证分页、引用、记录、字节数和SHA-256，失败时禁止盲批。

### 2.2 当前设计目标

- Client State采用严格版本、未知字段拒绝、规范摘要、大小和集合上限；
- 单个状态目录仅允许一个进程写入，进程内变更也串行；
- 每次变更前重读并验证磁盘文件，外部篡改不会被内存旧值覆盖；
- 临时文件与目标同目录，完成文件`fsync → replace → directory fsync`后才返回；
- Command序列分配失败时不返回ID，成功返回的ID一定已经消费且永不回退；
- Agent连接每次完整握手形成新Generation，半握手和协议损坏进入`BROKEN`；
- Projection Reducer无I/O、时钟和随机数，相同输入逐字段相等；
- Replay游标回退、近期事件身份冲突、Item事件类型/状态不一致、终态Item冲突和Delta身份漂移均失败关闭。
- Controller由单个Actor拥有全部Session I/O，Intent队列和状态更新队列均有固定上限；
- Textual Widget只派发类型化Intent并渲染不可变快照，不直接操作SDK、Store或Transport；
- `harnessix code`固定Workspace、配置、客户端状态根和子进程Runtime状态根，缺少TUI依赖时不联网安装。
- Approval/Question/Cancel/Steer仅通过冻结Intent进入Controller；Modal关闭不产生协议命令；
- Artifact只读查询不消费Command ID，副作用决定在校验成功后恰好消费一个ID；
- Token可见但协议没有价格绑定时费用明确显示未知，不能推断为零。

### 2.3 明确非目标

- 不保存Transcript、Diff、Prompt、Approval/Question答案、Provider正文或Secret；
- 不依据`clean_shutdown=false`猜测领域命令成功或失败；
- 不自动清理第1001个Thread Cursor；只有上层验证Thread已归档后才能调用显式遗忘；
- 不自动重放发生歧义的业务命令；显式Reconnect只重建连接并从持久事实恢复；
- 不把Client Instance ID当作认证身份；
- 不修改Agent Protocol 2.0、Server Session Schema或Protocol Request Ledger；
- 不保存Approval Evidence、Question Answer、Steer正文或错误原文；进程重开后从持久事实重新推导；
- 不从Provider名、模型名或内部账本推断金额；
- 不宣称0.9.1或Windows产品支持已经完成。

## 3. 模块上下文、总体架构与信任边界

```mermaid
flowchart LR
    CLI[harnessix code] --> App[Textual ProductApp]
    App --> Main[ProductMainView]
    App --> Presenter[InteractionPresenter]
    Presenter --> Screens[Approval Question Steer Help]
    Presenter -->|typed Intent| Controller[ProductController Actor]
    App -->|basic typed Intent| Controller
    Controller --> Interactions[InteractionService]
    Controller --> Session[RecoverableAgentSession]
    Interactions --> Session
    Session --> Client[AgentClient]
    Client --> Transport[AgentTransport]
    Transport --> Server[Agent Protocol Server]
    Server --> Facts[(Session + Request Ledger)]
    Session --> Reducer[Projection Reducer]
    Reducer --> View[ProductViewState]
    Store --> Local[(client-state.json)]
    Facts -->|Snapshot Replay Delta| Session
    Local -. 只含恢复元数据 .-> Session
    Controller --> Renderer[framework-neutral rendering]
    Renderer --> Main
```

**边界说明：**

- `product_ui`可依赖公共`protocol`合同和`sdk`端口，不能导入App Server、Agent Runtime或Session Store实现；
- `RecoverableAgentSession`拥有一个当前`AgentClient`和多个同进程Thread投影，但不拥有服务端领域事实；
- `ClientStateStore`只接受产品边界已经规范化的Workspace身份并保存其版本化SHA-256，不自行解释平台路径；
- `ProjectionReducer`只接收已由SDK校验的`ThreadView`、`EventsReplayResult`和`PublicItemDelta`；
- Textual Widget只能发送类型化Intent，不能直接分配Command ID、推进Cursor或调用Transport；
- `ProductController`是Session I/O和Workspace级产品状态的唯一异步所有者；View退出不等于Turn取消；
- `InteractionService`校验当前不可变投影、完整交互身份和Approval Evidence后才准备命令；Artifact读取使用
  `execute_query`，不占用Command序列；
- `InteractionPresenter`和四类Screen只能返回本地值或派发Intent，禁止持有SDK、Transport、Store或Agent私有模型；
- `ProductMainView`只渲染快照和调整Composer；拆卸后拒绝迟到状态，防止Textual生命周期竞态；
- CLI只负责参数、安全默认目录和组合根；实际stdio子进程继续由`agent-server`执行正式配置和Runtime装配。

## 4. 包结构与源码阅读顺序

| 顺序 | 文件 | 关键符号 | 阅读目的 |
|---:|---|---|---|
| 1 | [`errors.py`](../../src/harnessix/product_ui/errors.py) | `ProductUIError` | 理解产品层稳定错误码及不可信正文隔离 |
| 2 | [`contracts.py`](../../src/harnessix/product_ui/contracts.py) | `ClientStateV1`、`ClientThreadCursor`、`ClientCommandAllocation` | 理解持久字段、摘要、上限和Command命名 |
| 3 | [`state_file.py`](../../src/harnessix/product_ui/state_file.py) | `open_state_lock`、`read_state_file`、`write_state_file` | 理解目录/文件安全、排他锁和原子替换 |
| 4 | [`state_store.py`](../../src/harnessix/product_ui/state_store.py) | `ClientStateStore` | 理解变更前重读、Command分配、选择和单调Cursor |
| 5 | [`projection.py`](../../src/harnessix/product_ui/projection.py) | `ProductViewState`、`apply_replay_page`、`apply_item_delta` | 理解冷暖视图、Replay幂等和Delta覆盖 |
| 6 | [`session.py`](../../src/harnessix/product_ui/session.py) | `ConnectionPhase`、`PreparedClientCommand`、`RecoverableAgentSession` | 理解连接代际、Hydration和同ID显式重放 |
| 7 | [`interactions.py`](../../src/harnessix/product_ui/interactions.py) | `ApprovalBinding`、`PendingQuestion`、`ApprovalEvidence`、`interaction_snapshot` | 理解领域身份、交互派生、状态白名单和费用未知语义 |
| 8 | [`interaction_service.py`](../../src/harnessix/product_ui/interaction_service.py) | `InteractionService`、`_read_artifact` | 理解Artifact完整性、发送前复核和Prepared Command边界 |
| 9 | [`controller.py`](../../src/harnessix/product_ui/controller.py) | `ProductController`、十类Intent、`CloseReport` | 理解单Actor、队列背压、交互分派、轮询和关闭结算 |
| 10 | [`rendering.py`](../../src/harnessix/product_ui/rendering.py) | `TranscriptLine`、`transcript_lines`、`thread_label` | 理解Plan、Tool、持久正文、临时流和终端标记隔离 |
| 11 | [`error_help.py`](../../src/harnessix/product_ui/error_help.py) | `ProductErrorHelp`、`product_error_help` | 理解稳定错误目录和未知码脱敏回退 |
| 12 | [`main_view.py`](../../src/harnessix/product_ui/main_view.py) | `ProductMainView` | 理解基础Widget、Usage/Cost状态及Composer门禁 |
| 13 | [`interaction_screens.py`](../../src/harnessix/product_ui/interaction_screens.py) | 五类Screen | 理解审批、问题、Steer、运行时间询问和帮助Modal的本地返回合同 |
| 14 | [`interaction_presenter.py`](../../src/harnessix/product_ui/interaction_presenter.py) | `InteractionPresenter` | 理解Modal与Controller Intent之间的唯一适配 |
| 15 | [`app.py`](../../src/harnessix/product_ui/app.py) | `ProductApp`、`ControllerUpdated` | 理解Textual焦点、快捷键、Worker和View生命周期 |
| 16 | [`cli.py`](../../src/harnessix/product_ui/cli.py) | `code_main`、`_server_command` | 理解状态目录布局、可选依赖和stdio组合根 |
| 17 | [`agent_client.py`](../../src/harnessix/sdk/agent_client.py) | `AgentClient._send`、`initialize`、`read_artifact` | 对照SDK握手、交互方法和协商Limit门禁 |
| 18 | [`test_controller_interactions.py`](../../tests/product_ui/test_controller_interactions.py) | 真实协议领域纵向场景 | 验证身份复核、Command分配和Turn终态 |
| 19 | [`test_app_interactions.py`](../../tests/product_ui/test_app_interactions.py) | `App.run_test()`交互场景 | 验证Modal、Escape、陈旧交互、Cancel/Steer/Quit分离 |
| 20 | [`test_stdio_product.py`](../../tests/product_ui/test_stdio_product.py) | 真实JSONL子进程恢复 | 验证跨进程冷Replay、Transcript恢复和Command单调性 |

## 5. 核心生命周期与状态机

### 5.1 Client State Store生命周期

```mermaid
stateDiagram-v2
    [*] --> Preparing: construct
    Preparing --> Locked: private directory and exclusive lock
    Preparing --> Failed: unsafe path or busy
    Locked --> Ready: validate existing or atomically create v1
    Ready --> Ready: read or committed mutation
    Ready --> Failed: corruption or write failure
    Ready --> Closed: close
    Failed --> Closed: descriptor cleanup
    Closed --> [*]
```

Store构造成功后一直持有`.client-state.lock`描述符，直到`close`。锁只解决协作进程并发；每次操作还使用
`threading.RLock`保护同一对象的线程并发。`close`幂等，关闭后的全部读取和变更返回`client_state_closed`。

### 5.2 Agent连接代际

```mermaid
stateDiagram-v2
    [*] --> DISCONNECTED
    DISCONNECTED --> CONNECTING: connect
    CONNECTING --> HANDSHAKING: transport created
    HANDSHAKING --> READY: initialize response and notification complete
    HANDSHAKING --> BROKEN: any handshake failure
    READY --> HYDRATING: hydrate thread
    HYDRATING --> READY: replay complete and cursor committed
    HYDRATING --> READY: non-connection SDK error (thread unreadable)
    HYDRATING --> BROKEN: protocol projection or state failure
    READY --> BROKEN: connection-class SDK error
    BROKEN --> CONNECTING: connect new generation
    READY --> CLOSING: close
    BROKEN --> CLOSING: close
    CLOSING --> CLOSED: client close and clean flag committed
```

每次`connect`先关闭旧Client，再递增Generation并完整握手。`invalid_response`、`server_closed`、
`server_start_failed`和`handshake_failed`会使当前代际进入`BROKEN`。旧Client不再由Session引用，因此其结果不能
结算新代际操作。

### 5.3 Command身份生命周期

```mermaid
stateDiagram-v2
    [*] --> Unallocated
    Unallocated --> Committed: allocate_command_id atomic write
    Committed --> Sending: execute_prepared
    Sending --> Resolved: deterministic response
    Sending --> Ambiguous: connection failure
    Ambiguous --> Sending: reconnect and execute same PreparedClientCommand
    Resolved --> [*]
```

`PreparedClientCommand`不保存Prompt或业务参数，只绑定客户端身份、序列、Request ID和分配时Revision。
结果不明确时调用方保留同一对象；Session不会在重放路径重新调用`allocate_command_id`。业务Payload是否漂移最终仍由
服务端Protocol Request Ledger的同ID同Payload规则校验。

### 5.4 Product Controller生命周期

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> STARTING: start once
    STARTING --> READY: connect list hydrate
    STARTING --> BROKEN: startup failure
    READY --> READY: serialized intent or poll
    READY --> BROKEN: connection-class failure
    BROKEN --> READY: explicit ReconnectIntent
    READY --> CLOSING: close
    BROKEN --> CLOSING: close
    CLOSING --> CLOSED: drained or bounded forced close
    CLOSED --> [*]
```

`ProductController`在`start`完成前不接收Intent；成功后创建唯一Actor Task。Intent队列最多64项，队列满返回
`controller_busy`且不会分配Command ID。更新队列最多保留一份最新不可变快照，慢View不会使Actor无界积压。
活动Turn每100毫秒拉取一次，空闲态每1秒拉取一次；轮询仍在Actor中执行，因此不会与用户Intent并发访问Session。
Thread列表逐页读取，每页最多200项，总量上限1000项，并检测重复分页Cursor。

关闭先将`_accepting`置为假，再把Stop标记排到已经接纳的Intent之后。正常路径排空队列并关闭Session；
调用方指定大于0且不超过30秒的绝对时限。到期后取消Actor，把当前及剩余Intent完成为`controller_operation_unknown`，并返回非Clean的
`CloseReport`。已经分配的Command序列保持消费，重复`close`返回同一报告。Product App的Ctrl+Q与卸载路径
共用20秒外层期限，高于SDK子进程默认10秒优雅退出加5秒终止收尾上限；若仍超过期限，继续报告非Clean，
不将慢关闭伪装成成功。预算分层与Windows诊断见[退出期限专项设计](../changes/m09-3d-product-quit-close-budget.md)。

### 5.5 Approval Evidence生命周期

```mermaid
stateDiagram-v2
    [*] --> not_required: 非变更审批
    [*] --> required: Diff Artifact待读取
    required --> ready: 分页与摘要全部通过
    required --> unavailable: 超时或完整性失败
    unavailable --> required: 用户显式重开并重试
    ready --> [*]: 提交决定或身份变化
    not_required --> [*]: 提交决定或身份变化
```

`ApprovalEvidence`只存在于Controller不可变快照。Thread、Turn、Call、Approval ID或Fingerprint任一变化都会通过
`retained_approval_evidence`清除证据。`unavailable`不会自动拒绝领域请求，但批准按钮关闭，拒绝和重新读取仍可用。

## 6. 正常流程、失败恢复时序与数据流

### 6.1 首次初始化与原子Command分配

```mermaid
sequenceDiagram
    participant C as Controller
    participant S as ClientStateStore
    participant F as File System
    participant P as Agent Protocol
    C->>S: open(workspace identity)
    S->>F: validate private directory and lock
    S->>F: create or validate client-state.json
    C->>S: allocate_command_id
    S->>F: reread and verify digest
    S->>F: write temp + fsync + replace + dir fsync
    F-->>S: committed
    S-->>C: Prepared identity
    C->>P: command(request_id)
```

文件替换失败时临时文件被清理，旧目标仍保存原`next_command_sequence`，调用方不会收到尚未提交的ID。替换已经成功
但目录同步失败时返回`client_state_write_failed`；此时磁盘可能为新版本，后续必须重读，而不能回退内存序列。
专项故障注入覆盖该不确定窗口：重新读取后若序列已经前进，下一次分配必须从新序列继续，不得复用未返回的ID。

### 6.2 冷启动与暖重连Hydration

```mermaid
sequenceDiagram
    participant R as RecoverableAgentSession
    participant C as AgentClient
    participant D as ProjectionReducer
    participant S as ClientStateStore
    R->>C: thread/get
    C-->>R: ThreadView snapshot
    alt 当前进程没有完整投影
        R->>D: cold_product_view(snapshot), cursor=0
    else 当前进程保留完整投影
        R->>D: refresh snapshot, keep durable cursor
    end
    loop while replay.has_more
        R->>C: events/replay(after durable cursor)
        C-->>R: ordered events + scanned_through
        R->>D: apply_replay_page
        D-->>R: candidate immutable view
        R->>S: advance_cursor(candidate cursor)
        S-->>R: committed or idempotent
    end
    R->>S: select_thread
    R-->>R: publish view only after full hydration
```

冷启动无论Client State记录了多大Cursor都从0开始，因为状态文件不含历史Item。保存Cursor的作用是记录最后确认位置、
检测回退并支持同一进程暖重连，不是Transcript快照。Replay声明`has_more`却不推进扫描位置时返回
`projection_replay_stalled`；最终位置未覆盖`ThreadView.cursor`时返回`projection_replay_incomplete`。

### 6.3 Replay与Live Delta合并

```mermaid
flowchart LR
    Page[EventsNextResult] --> Replay[apply_replay_page]
    Replay --> Durable[durable items and cursor]
    Page --> Delta[apply_item_delta]
    Delta --> Stream[transient streams]
    Durable --> View[ProductViewState]
    Stream --> View
    Finished[item_finished] -->|remove same item stream| View
    Gap[sequence gap] -->|freeze transient text| Stream
```

持久Event Cursor可以因服务端过滤私有事件而不连续，`scanned_through`才是下一页起点。最近256个
`cursor → event_id`检查点用于发现重叠页中同Cursor不同Event的服务端冲突；更旧重复事件只跳过，不保留无界集合。
Delta要求从1开始且逐一递增；缺口后不再拼接后续片段，等待持久Item提供完整正文。
Item事件必须携带Turn ID；`item_started`只接受`status=started`，`item_finished`只接受终态状态。缺少身份或
事件类型与Item状态不一致时以`projection_event_invalid`失败关闭。`turn_started`对应领域Reducer创建Turn时的
持久`accepted`状态，不能伪造尚未发生的`running`状态。

### 6.4 TUI启动、提交与跨进程恢复

```mermaid
sequenceDiagram
    participant U as User
    participant V as ProductApp
    participant C as ProductController
    participant R as RecoverableAgentSession
    participant P as agent-server subprocess
    participant D as Session Store
    U->>V: harnessix code WORKSPACE
    V->>C: start(StartRequest)
    C->>R: connect + list_threads
    R->>P: initialize / thread APIs
    C-->>V: READY snapshot
    U->>V: Ctrl+N then Enter prompt
    V->>C: CreateThreadIntent / SubmitPromptIntent
    C->>R: prepare_command before send
    R->>P: thread/create / turn/start
    P->>D: request ledger + durable events
    loop active turn
        C->>R: poll_thread(wait_ms=0)
        R->>P: events/next
        C-->>V: coalesced immutable snapshot
    end
    U->>V: exit
    V->>C: bounded close
    C->>R: clean shutdown
    Note over U,D: reopen same state root and runtime store
    V->>C: start with persisted selected thread
    C->>R: hydrate from cursor 0 on cold process
    R->>P: full replay from durable Session facts
    C-->>V: exact persisted transcript
```

`ProductApp`清空Composer后只启动一个`local-intent-waiter`组Worker；`_intent_in_flight`期间Composer禁用，连续Enter不会
形成重复Intent。View收到Revision不大于已渲染Revision的快照时完全忽略，避免迟到STARTING/BROKEN快照回退Composer或
会话视图。由于`_intent_in_flight`是View本地门闩而不是Controller Revision的一部分，Worker结算后即使快照已由Watcher
渲染，`_dispatch`也必须再次调用`_update_composer`；否则相同Revision的短路会让Composer永久保持禁用。关闭阶段的
`_closing`同样进入禁用条件，避免退出过程中重新开放输入。会话列表仅展示Thread ID短前缀、Turn状态和轮数，不展示
Workspace路径。所有不可信文本均关闭Textual markup解析。

### 6.5 Approval与Diff证据

```mermaid
sequenceDiagram
    participant U as User
    participant P as InteractionPresenter
    participant C as Controller Actor
    participant I as InteractionService
    participant S as RecoverableAgentSession
    participant A as Agent Protocol
    U->>P: Ctrl+A
    P->>C: LoadApprovalEvidenceIntent(binding)
    C->>I: 以当前投影复核完整身份
    I->>S: execute_query(read pages)
    S->>A: artifact/read(offset, limit=200)
    A-->>S: page and immutable reference
    I->>I: records bytes SHA-256 and cursor checks
    C-->>P: ApprovalReview
    U->>P: Approve or Reject
    P->>C: RespondApprovalIntent(original binding)
    C->>I: 再次复核身份和证据
    I->>S: prepare_command then execute_prepared
    S->>A: approval/respond
    S-->>C: hydrated durable view
```

Artifact完整读取最多50页、每页200条并受5秒绝对时限约束。任何引用变化、游标停滞、换行、记录数、字节数或摘要
不一致都会形成稳定`UNAVAILABLE`证据，且在`prepare_command`之前返回。Batch Patch没有Artifact时失败关闭。Escape只关闭Modal，不分配Command ID。

### 6.6 Question、Steer、Cancel与Quit

```mermaid
flowchart LR
    Q[QuestionScreen] -->|answer plus exact binding| QI[RespondQuestionIntent]
    S[SteerScreen] -->|text plus exact turn| SI[SteerTurnIntent]
    C[Ctrl+X] --> CI[CancelTurnIntent]
    X[Ctrl+Q] --> Close[Controller.close]
    QI --> Actor[Controller Actor]
    SI --> Actor
    CI --> Actor
    Actor --> Prepared[Prepared Command]
    Close -. no turn/cancel request .-> SessionClose[Session close]
```

Question数字输入只在Screen内映射为对应选项正文，自由文本仍按1～4000字符校验。Steer使用协议文本上限，Cancel与
Steer按Runtime显式状态白名单启用。Modal打开后如果当前Turn或交互身份变化，原绑定以`question_stale`或
`turn_control_stale`失败且不消费Command ID。退出只关闭客户端连接，不发送`turn/cancel`。

## 7. 接口设计

### 7.1 `ClientStateStore`

| 方法 | 输入/输出 | 顺序与幂等 | 失败语义 |
|---|---|---|---|
| `state()` | 返回完整`ClientStateV1` | 每次重读磁盘；无写入 | 关闭、缺失、损坏、权限或Workspace错配 |
| `allocate_command_id()` | 返回`ClientCommandAllocation` | 先递增并提交`next_command_sequence`；每次成功唯一 | 写失败不返回；序列耗尽失败 |
| `select_thread(id)` | 返回更新后状态 | 相同选择幂等且不增Revision | 非UUID失败 |
| `advance_cursor(id,cursor)` | 返回更新后状态 | 只允许单调增加；相等或更小幂等 | 新Thread超过1000条时失败，不自动驱逐 |
| `forget_thread_cursor(id)` | 返回更新后状态 | 不存在时幂等 | 调用方必须先验证Thread已归档 |
| `set_clean_shutdown(bool)` | 返回更新后状态 | 相同值幂等 | 非严格布尔失败 |
| `close()` | 无返回 | 幂等释放进程锁 | 关闭后操作拒绝 |

### 7.2 Projection纯函数

| 函数 | 输入 | 输出 | 不变量 |
|---|---|---|---|
| `cold_product_view` | `ThreadView` | 空Transcript、Cursor 0的视图 | 不使用Snapshot cursor跳过历史 |
| `refresh_thread_snapshot` | 现有视图、新Snapshot | 保留Item/Stream/Cursor的视图 | Thread相同且Snapshot cursor不回退 |
| `apply_replay_page` | 视图、Replay页 | 原子新视图 | 跨Thread、Cursor回退、近期Event冲突失败 |
| `apply_item_delta` | 视图、一个Delta | 临时流更新 | 序列逐一追加；终态Item后忽略Delta |
| `apply_events_next` | 视图、Next结果 | Replay后Delta的新视图 | 只有Replay推进持久Cursor |

### 7.3 `RecoverableAgentSession`

| 方法 | 前置条件 | 结果 | 取消/超时 |
|---|---|---|---|
| `connect()` | Store开放、Session未关闭 | 新Generation完成握手并进入READY | 复用SDK/Transport超时；失败代际BROKEN |
| `prepare_command()` | 当前连接READY | 已持久化`PreparedClientCommand` | 同步原子事务，无Transport I/O |
| `execute_prepared()` | READY且Command属于当前客户端 | 调用类型化SDK操作 | 不自动生成新ID；连接错误标记BROKEN |
| `execute_query()` | READY | 在同一Operation Lock内执行不消费Command ID的只读查询 | 连接类错误标记BROKEN；业务查询错误保留READY |
| `hydrate_thread()` | READY、Thread存在 | 完整冷/暖投影并选择Thread | 当前实现由SDK调用者提供外层超时 |
| `poll_thread()` | READY且已经Hydrate | 一页Replay/Delta结果 | `events/next`最多使用协议允许的30秒 |
| `close()` | 任意非CLOSED状态 | 关闭Client、提交安全关闭标志 | 失败保留BROKEN且不伪造安全关闭 |

Session另有两个只读/幂等边界：`list_threads_page(cursor, limit)`在当前代际读取一页未归档Thread；
`resume_thread(thread_id)`恢复服务端Runtime驱动。二者都受同一`_operation_lock`保护，连接类错误会把Session标为
`BROKEN`。`client_state()`返回重新校验的快照，`clear_selected_thread()`只清除已被Controller证明无效的选择。

### 7.4 `ProductController`

| 方法 | 输入/输出 | 所有权与顺序 | 失败/取消语义 |
|---|---|---|---|
| `start(request)` | `StartRequest → ProductControllerState` | 只允许一次；规范Workspace、连接、分页列举并恢复显式或持久选择 | 启动失败发布`BROKEN`快照并抛稳定错误；Actor照常启动，只接受`ReconnectIntent`，重连按同一请求恢复 |
| `dispatch(intent)` | 十类封闭Intent，无业务结果正文 | `put_nowait`进入64项Actor队列；Actor串行执行 | 调用者取消只停止等待，`shield`保护已接纳Intent |
| `next_update()` | 下一份`ProductControllerState` | 更新队列大小1，较旧未消费快照被最新状态覆盖 | 不保证每个中间Revision都送达，但状态事实不丢失 |
| `close(deadline_seconds)` | `CloseReport` | 停止接收、排空、关闭Session；重复调用幂等 | 超时标记未知并消费已分配身份，不误报业务失败 |

基础Intent为`CreateThreadIntent`、`SelectThreadIntent`、`SubmitPromptIntent`、`RefreshThreadsIntent`和
`ReconnectIntent`；领域交互Intent为`LoadApprovalEvidenceIntent`、`RespondApprovalIntent`、
`RespondQuestionIntent`、`CancelTurnIntent`和`SteerTurnIntent`。Controller处理交互后重新读取Thread列表并Hydrate当前
Thread；任何发送前校验错误只发布稳定Notice，不生成通用字典命令。

### 7.5 领域交互合同与服务

| 合同/函数 | 关键字段或输入 | 约束与结果 |
|---|---|---|
| `TurnBinding` | `thread_id`、`turn_id` | Cancel/Steer必须与当前Turn逐字段相等 |
| `ApprovalBinding` | Turn字段、`call_id`、`approval_id`、`fingerprint` | Approval提交前复核五项身份，不重新计算Fingerprint |
| `QuestionBinding` | Turn字段、`call_id`、`question_id` | 已回答、错Call或新Turn全部拒绝 |
| `ApprovalEvidence` | binding、status、artifact、text、sha256、records、error | 仅内存；批准准入只接受`not_required/ready` |
| `UsageCostView` | input/output/total/max token、cost status/reason | 费用固定`unknown/price_not_exposed` |
| `pending_approval` | 当前`ProductViewState` | 只接受唯一未决请求及唯一配对Tool Call，歧义失败关闭 |
| `pending_question` | 当前`ProductViewState` | 过滤已回答请求后必须唯一，歧义失败关闭 |
| `active_turn_control` | 当前Turn状态 | 按显式Cancel/Steer白名单生成能力 |
| `InteractionService` | 当前视图、Evidence、冻结Intent | 先校验、后分配；Artifact读取走只读Query |

`InteractionPresenter`每次读取Controller最新快照并保存打开Modal时的原绑定；Screen只返回值。提交时Controller不信任
Presenter缓存，而由`InteractionService`重新推导当前事实。这样，外部Replay在Modal打开期间改变状态时，旧输入不能
命中新请求。

### 7.6 框架中立渲染

`transcript_lines(ProductViewState | None)`把持久Item按首次Cursor顺序转换为`TranscriptLine`，然后附加尚未被
终态Item覆盖的临时流。Plan逐步显示状态和描述；Tool Call显示名称、版本、effect class、审批要求和Item生命周期；
Tool Result显示Outcome、稳定错误及Diff Artifact可用性。Gap使用固定提示替代不完整正文；未知内容只显示
“上下文已压缩”。`thread_label(ThreadView)`不接收Workspace，因此从类型边界上避免把绝对路径写入列表。

### 7.7 `ProductApp`与`harnessix code`

`ProductApp(App[CloseReport])`拥有Textual生命周期，`ProductMainView`包含Session Picker、`RichLog` Transcript、状态行和
单行Composer。快捷键为`Ctrl+N`新建、`Ctrl+R`重连、`Ctrl+A`审批、`Ctrl+U`回答、`Ctrl+X`取消Turn、`Ctrl+S`补充
Turn、`Ctrl+F`让Turn收尾、`F1`错误帮助和`Ctrl+Q`有界关闭。退出TUI不会发送`turn/cancel`；Textual拆卸后主视图拒绝迟到快照，避免访问
已经卸载的子Widget。产品退出的20秒外层期限属于本地连接生命周期，不是Turn取消命令或Provider请求期限。

```text
harnessix code [WORKSPACE] [--config PATH] [--profile ID]
    [--state-directory PATH] [--resume THREAD_ID] [--git-executable PATH]
```

CLI通过当前Python解释器启动`python -m harnessix agent-server`，不依赖PATH中另一个Harnessix版本。Textual在进入
`code_main`后延迟导入；基础安装缺少依赖时返回`{"code":"tui_dependency_missing",...}`并退出2，不动态下载。
参数解析前或启动前错误输出为单行、排序、有界JSON，不包含路径、argv、stderr或异常正文。

顶层[`src/harnessix/cli.py`](../../src/harnessix/cli.py)不再分派任何评测子命令：`coding-eval-campaign`、`coding-eval-suite`与更早的`coding-eval-swebench`均已删除，这些名称按未知命令以退出码2拒绝。保留的非UI入口只有`model-smoke`；评测代码的入口见[Evals模块设计](evals.md)。

## 8. 数据结构、重点字段与持久化格式

### 8.1 `ClientStateV1`

| 字段 | 类型/上限 | 来源 | 语义 | 敏感与持久化 |
|---|---|---|---|---|
| `spec_version` | 固定`harnessix.client-state/v1` | 合同 | 未知版本返回`client_state_version` | 持久、公开 |
| `client_instance_id` | UUID | 首次初始化随机生成 | Protocol Command幂等命名空间，不是认证身份 | 持久、内部 |
| `workspace_fingerprint` | 64位小写十六进制 | 版本前缀与规范Workspace身份SHA-256 | 防止状态目录误绑定；不证明Workspace内容 | 持久，不保存路径原文 |
| `next_command_sequence` | `1..2^53-1` | Store递增 | 下一个可分配序列；成功分配后立即加一 | 持久、关键 |
| `selected_thread_id` | UUID或空 | 用户选择 | 启动候选，仍须服务端校验 | 持久、用户元数据 |
| `thread_cursors` | 排序唯一Tuple，最多1000 | Replay `scanned_through` | 最近确认的持久扫描位置；不能替代冷启动正文 | 持久、用户元数据 |
| `clean_shutdown` | 严格布尔 | Session生命周期 | 诊断上次是否按序关闭，不推断领域结果 | 持久、诊断 |
| `state_revision` | `1..2^53-1` | 每次有效变更加一 | 本地状态提交版本；幂等无变化不递增 | 持久、关键 |
| `digest` | 64位小写十六进制 | 除自身外规范JSON SHA-256 | 检测损坏或非协作写入 | 持久、完整性 |

状态正文最多1 MiB。JSON字段使用Python合同的`snake_case`，未知字段、重复键、无效UTF-8、NaN/Infinity、非严格
整数和摘要不匹配均拒绝。Command ID格式为：

```text
tui-{client_instance_id.hex}-{base36(sequence)}
```

### 8.2 `ProductViewState`

| 字段 | 语义 | 权威来源 | 有界策略 |
|---|---|---|---|
| `thread` | 当前Thread元数据Snapshot | `thread/get` | 单对象 |
| `durable_cursor` | 已原子应用的Replay扫描位置 | `scanned_through` | 单调不回退 |
| `items` | 按首次Cursor稳定排序的持久Item | `item_started/item_finished` | 受Session历史大小约束；虚拟化属于0.9.1b |
| `streams` | 尚未持久完成的临时文本 | `PublicItemDelta` | Protocol单页上限；终态删除 |
| `current_turn` | 当前Turn状态、Budget、Usage和Step | Snapshot与Turn/Usage Event | 单对象 |
| `recent_events` | 近期Cursor和Event ID | Replay事件 | 最多256条 |
| `live_gap` | 服务端报告Live缓冲缺口 | `EventsNextResult.live_gap` | 粘性标志，重新Hydrate后由上层处理 |

### 8.3 文件事务与权限

| 对象 | POSIX约束 | Windows约束 | 通用约束 |
|---|---|---|---|
| 状态目录 | 当前UID、精确`0700` | 必须为真实目录，拒绝Symlink/Junction | 绝对词法路径、私有单实例根 |
| 锁文件 | 当前UID、普通文件、单硬链接、`0600` | 普通文件且至少1字节供`msvcrt.locking` | 生命周期持锁、非阻塞获取 |
| 状态文件 | 当前UID、普通文件、单硬链接、`0600` | 拒绝Symlink/Junction | 打开前后对象身份一致、最大1 MiB |
| 临时文件 | `0600`、`O_EXCL`、`fsync` | 同目录同卷、独占创建 | 随机名、失败清理、原子替换 |

### 8.4 `ProductControllerState`

| 字段 | 类型 | 语义与来源 |
|---|---|---|
| `phase` | `ControllerPhase` | CREATED、STARTING、READY、BROKEN、CLOSING或CLOSED |
| `workspace` | `str | None` | 启动时严格解析的固定目录；只在内存中存在 |
| `connection_generation` | `int` | 当前Session连接代际，用于诊断而非认证 |
| `threads` | `tuple[ThreadView, ...]` | 当前Workspace未归档Thread，按更新时间和ID稳定倒序 |
| `selected_thread_id` | `UUID | None` | 已验证属于当前列表的选择 |
| `thread_view` | `ProductViewState | None` | 当前Thread不可变投影，不复制到Controller持久文件 |
| `approval_evidence` | `ApprovalEvidence | None` | 当前审批的内存证据；完整绑定变化时自动清除 |
| `last_notice` | `ProductNotice | None` | 仅含稳定code、固定message和retryable |
| `revision` | `int` | 每次发布递增，View用其拒绝迟到重绘 |

### 8.5 交互绑定与证据字段

| 字段 | 类型/上限 | 来源 | 安全与持久化语义 |
|---|---|---|---|
| `ApprovalBinding.fingerprint` | 64位小写十六进制 | 公开Approval Item | 完整提交，UI可缩略；不持久化副本 |
| `PendingApproval.arguments_json` | 规范排序JSON | 配对公开Tool Call | 只用于显示，不写Client State |
| `ApprovalEvidence.text` | UTF-8，受Artifact 1 MiB上限 | 完整Artifact | 只在内存，不进入Notice、日志或状态文件 |
| `ApprovalEvidence.error_code` | 稳定码或空 | 查询与完整性分类 | 不含异常正文、路径或Artifact内容 |
| `PendingQuestion.options` | 有序字符串Tuple | 公开Question Item | 数字只在Screen映射为实际文本 |
| `SteerTurnIntent.text` | 1～协议文本上限 | 用户输入 | 仅通过命令发送，不写Client State |

`ApprovalEvidenceStatus`为`not_required`、`required`、`ready`、`unavailable`。`required`表示存在完整公开
Artifact引用但尚未读取；`ready`必须同时满足引用逐页相等、记录数、字节数和SHA-256；`unavailable`永远不能批准。

### 8.6 Usage与Cost

`UsageCostView`从当前Turn公开Usage读取`input_tokens`、`output_tokens`和`total_tokens`，从Budget读取`max_tokens`。
协议没有价格适用性、币种或金额字段，因此`cost_status`固定为`unknown`，`cost_reason`固定为
`price_not_exposed`。Token为零表示当前公开累计用量为零，不表示费用为零。

### 8.7 `CloseReport`

| 字段 | 语义 |
|---|---|
| `clean` | Actor与Session是否在同一关闭时限内完成 |
| `processed_intents` | Actor已确定完成的Intent数量 |
| `abandoned_intents` | 关闭时限内无法结算的排队Intent数量，不包含对领域结果的猜测 |
| `error_code` | `controller_close_timeout`、`controller_connection_close_failed`或空 |

## 9. 核心业务逻辑伪代码

### 9.1 状态变更

```text
mutate(operation):
    require store open and lifetime lock held
    current = secure_read_and_validate_file()
    updated = operation(current)
    if updated equals current:
        return current
    updated.state_revision = current.state_revision + 1
    updated.digest = digest(canonical body without digest)
    atomic_write(updated)
    return updated only after replace and directory sync
```

### 9.2 Replay页归并

```text
apply_replay_page(view, page):
    require page.thread_id equals view.thread_id
    require page.scanned_through >= view.durable_cursor
    candidate = view
    for event in page.events ordered by cursor:
        if event.cursor <= old durable cursor:
            if recent checkpoint exists and event_id differs: fail conflict
            continue
        candidate = apply persistent event(candidate, event)
        append bounded recent checkpoint
    candidate.durable_cursor = page.scanned_through
    return candidate
```

### 9.3 连接失败后的同ID重放

```text
prepared = session.prepare_command()  # disk commit happens here
try:
    execute(client, prepared.request_id, immutable business params)
except connection_class_error:
    mark current generation BROKEN
    connect()                         # new transport and full handshake
    execute(client, prepared.request_id, same business params)
```

Session不自动执行最后一步，以免在不知道上层业务参数是否仍相同的情况下盲目重放。服务端Ledger是最终幂等裁决者。

### 9.4 Actor串行与有界关闭

```text
dispatch(intent):
    require accepting and actor alive
    completion = new future
    enqueue without waiting or fail controller_busy
    await shield(completion)

actor_loop:
    wait for next intent using active/idle poll interval
    if timeout: poll selected hydrated thread
    if stop: return
    execute exactly one intent through RecoverableAgentSession
    publish immutable snapshot, then settle completion

close(deadline):
    accepting = false
    enqueue stop after already accepted intents
    await actor within remaining deadline
    if timeout: cancel actor and mark unresolved completions unknown
    close session within same absolute deadline
    publish CLOSED and memoize CloseReport
```

### 9.5 Artifact证据与交互提交

```text
load_approval_evidence(current_view, original_binding):
    pending = derive exactly one pending approval and paired public tool call
    require pending.binding == original_binding
    if no artifact: return not_required/unavailable by approval type
    within one 5-second absolute deadline and one execute_query lock:
        for at most 50 pages with limit 200:
            require page.reference == original reference
            require page.offset == requested offset
            require text is empty or newline terminated
            require next_offset == offset + page_records and progresses
            reject running records/bytes above advertised values
        require final records, UTF-8 bytes and SHA-256 equal reference
    return READY evidence in memory only

submit_interaction(current_view, evidence, original_intent):
    derive current pending interaction/control again
    require exact binding equality
    require input and evidence policy valid
    prepared = session.prepare_command()
    session.execute_prepared(prepared, typed SDK method)
    hydrate thread from durable facts
```

校验、证据准入和输入长度均发生在`prepare_command`之前。命令结果不确定时维持原Prepared Command规则；TUI不会保存
Approval reason、Question answer或Steer正文以便自动重放。

## 10. 失败、恢复、取消与超时

| 故障 | 稳定错误/状态 | 是否修改持久状态 | 恢复方式 |
|---|---|---:|---|
| 状态目录/文件链接、过宽权限、Owner错误 | `client_state_permissions` | 否 | 修复目录后重新打开 |
| 另一个进程持锁 | `client_state_busy`，可重试 | 否 | 关闭旧实例或稍后重试 |
| 未知Schema | `client_state_version` | 否 | 使用支持版本或显式迁移；不覆盖原文件 |
| JSON/字段/摘要损坏 | `client_state_corrupt` | 否 | 隔离后显式重建；服务端事实仍完整 |
| Workspace指纹不同 | `client_state_workspace_mismatch` | 否 | 使用对应状态目录 |
| 原子写失败 | `client_state_write_failed` | 旧或新完整版本 | 重开并重读；不得依据内存猜测 |
| 协商方法缺失或上限超出 | SDK `method_not_negotiated`/`negotiated_limit_exceeded` | 否 | 降级功能或修正请求，不写Transport |
| 半握手/协议帧损坏/EOF | Connection `BROKEN` | `clean_shutdown=false`可能已提交 | 新Generation完整握手 |
| Replay回退/冲突/停滞/不完整 | `projection_*`，Connection `BROKEN` | Cursor不越过成功提交页 | 停止发布视图，重新获取服务端事实 |
| Delta缺口 | Stream `gap=true` | Cursor不变 | 等待持久Replay的`item_finished`覆盖 |
| `execute_prepared`等待者取消 | 原协程取消 | 已分配ID保持消费 | 不生成新ID；按Transport/服务端事实恢复 |
| `events/next`超时 | 协议正常`timed_out=true` | Cursor不变 | 继续下一次轮询 |
| Close失败 | `connection_close_failed`、`BROKEN` | 不提交`clean_shutdown=true` | 运维诊断并重新打开 |
| Intent队列已满 | `controller_busy` | 否 | 等待当前操作完成后重新发起新Intent |
| 无Thread、已有活动Turn或Prompt非法 | `controller_thread_required`/`controller_turn_active`/`controller_prompt_invalid` | 非法Prompt不分配ID | 修正当前选择或输入；不重放 |
| Thread列表超过1000或分页不推进 | `controller_thread_limit`/`controller_pagination_stalled` | 否 | 服务端归档治理或修复分页合同 |
| 调用者取消`dispatch`等待 | 原等待者收到取消 | 已接纳Intent继续由Actor结算 | 从Controller快照和服务端事实观察结果 |
| Controller关闭超时 | `controller_operation_unknown`与`controller_close_timeout` | 已分配序列不回退 | 重启并从持久事实Hydrate，不生成替代结果 |
| Approval/Question/Turn绑定过期 | `approval_stale`/`question_stale`/`turn_control_stale` | 不分配Command ID | 从当前投影重新打开交互 |
| Artifact方法未协商或Diff缺失 | `diff_unavailable` | 不分配Command ID | 只能Reject、重试或升级Server |
| Artifact引用变化或分页停滞 | `artifact_reference_changed`/`artifact_pagination_stalled` | 不分配Command ID | 禁止Approve并重新读取 |
| Artifact记录、字节或SHA不符 | `artifact_integrity_failed` | 不分配Command ID | 禁止Approve并诊断服务端 |
| Artifact读取超过5秒 | `artifact_read_timeout` | 不分配Command ID | 显式重试或Reject |
| 批准缺少完整证据 | `approval_evidence_required` | 不分配Command ID | 先读取完整证据 |
| Question/Steer输入无效 | `question_answer_invalid`/`steering_invalid` | 不分配Command ID | 修正输入后重新提交 |
| Modal Escape | 本地关闭，无错误 | 不修改 | 保持当前领域请求待决 |
| Quit | `CloseReport` | 只提交关闭状态，不发送`turn/cancel` | 下次启动从服务端事实恢复Turn |
| 缺少Textual | `tui_dependency_missing`，CLI退出2 | 否 | 显式安装`tui` Extra |

Session不自行设置普通Request的墙钟超时；Transport关闭上限和`events/next`等待上限沿用SDK/Protocol现行合同。
Controller为整个关闭序列提供大于0且不超过30秒的绝对时限，并将轮询、Intent和Session I/O纳入单Actor所有权。自动退避、普通请求
统一Deadline和进程级强制回收基准仍属于0.9.3；发生歧义时只能显式重连并从服务端持久事实恢复。

## 11. 安全、权限与隐私

1. 持久文件不包含Prompt、模型输出、工具参数、Diff、审批答案、Secret或环境变量；
2. Workspace原文只用于即时计算版本化指纹，不写入Client State；
3. 读取通过`lstat/fstat`核对设备与inode、普通文件、硬链接数和POSIX Owner/Mode；
4. JSON先由stdlib拒绝重复键和非有限常量，再由Pydantic严格验证字段与跨字段摘要；
5. 文件大小、Thread Cursor数量、Revision和Sequence均有固定上限；
6. 错误信息使用固定中文，不拼接路径、JSON正文、stderr或不可信服务端消息；
7. 投影只消费公共Protocol对象，不访问服务端私有Event或数据库；
8. Client Instance ID仅作为本地协议幂等命名空间，远程部署仍需独立认证授权；
9. `forget_thread_cursor`不自动决定归档资格，防止低层Store误删活跃恢复位置；
10. Approval完整绑定包含Fingerprint，Diff证据不足时Approve禁用但Reject保持可用；
11. Artifact错误只保留静态稳定码，错误帮助未知输入统一映射为`product_internal_failure`；
12. Screen内容使用`markup=False`或Textual输入组件，不把Tool参数、Diff或错误码解释为富文本；
13. Question选项不会直接变为Shell、配置或权限；它只作为绑定问题的答案进入Agent Runtime；
14. 同状态目录排他锁不等于分布式锁，也不能抵御同账号恶意进程替换父目录。

## 12. 可观测性与错误分类

当前实现维护`ProductConnection(generation, phase, last_error_code)`和
`ProductControllerState(phase, revision, last_notice)`两层内存诊断面；状态行展示连接代际、Turn状态、Token/上限、
费用未知原因、待决交互快捷键和固定错误信息。`ProductErrorHelp`为已知稳定码提供原因、影响、恢复动作和重试语义；
未知输入不回显。
0.9.1b没有建立第二套日志、Metric或Trace实现，下列正式Telemetry仍必须在0.9.3统一产品组合根落地：

| 后续信号 | 低基数字段 | 禁止字段 |
|---|---|---|
| `product.client.connection` | phase、result、generation bucket | stderr、argv、Workspace路径 |
| `product.client.state_write` | operation、result | UUID、文件正文、绝对路径 |
| `product.client.replay` | result、event count bucket、gap | Event和Delta正文 |
| `product.client.command` | method、resolution、retryable | Request ID、Prompt、参数正文 |

错误分为Client State、Connection、Projection和Command四域。`ProductUIError.retryable`只表达技术上可重试，不授权
自动重放领域命令；`AgentSDKError.retryable`也必须与Prepared Command及服务端Ledger组合判断。

## 13. 源码与测试双向映射

| 设计元素 | 源码与符号 | 测试与断言 |
|---|---|---|
| 状态Schema、摘要和Command命名 | [`contracts.py`](../../src/harnessix/product_ui/contracts.py) `ClientStateV1`、`client_state_digest`、`command_request_id` | [`test_state_store.py`](../../tests/product_ui/test_state_store.py) `test_command_ids_are_committed_before_return_and_never_reused`、损坏/未知字段用例 |
| 私有目录与单写者锁 | [`state_file.py`](../../src/harnessix/product_ui/state_file.py) `prepare_private_directory`、`open_state_lock` | `test_state_store_rejects_concurrent_writer`、`test_state_store_rejects_broad_lock_permissions_without_repair`、符号链接攻击用例 |
| 安全读取与原子替换 | [`state_file.py`](../../src/harnessix/product_ui/state_file.py) `read_state_file`、`write_state_file` | `test_state_store_rejects_symlink_and_corrupt_digest`、`test_failed_atomic_replace_preserves_previous_command_sequence`、`test_directory_sync_failure_never_reuses_replaced_command_sequence` |
| 单调Cursor和选择 | [`state_store.py`](../../src/harnessix/product_ui/state_store.py) `advance_cursor`、`select_thread` | `test_state_store_persists_selection_and_monotonic_thread_cursor` |
| 冷启动和确定性 | [`projection.py`](../../src/harnessix/product_ui/projection.py) `cold_product_view`、`apply_replay_page` | [`test_projection.py`](../../tests/product_ui/test_projection.py) `test_cold_projection_starts_at_zero_and_is_deterministic` |
| Replay重叠与回退 | [`projection.py`](../../src/harnessix/product_ui/projection.py) `ReplayCheckpoint`、`apply_replay_page` | `test_duplicate_replay_is_idempotent_and_recent_conflict_fails`、`test_replay_rejects_cross_thread_and_cursor_rollback` |
| Turn初态与Item事件一致性 | [`projection.py`](../../src/harnessix/product_ui/projection.py) `_apply_event`、`_replace_item` | `test_turn_started_projects_the_durable_accepted_state`、`test_replay_rejects_item_event_status_mismatch`、`test_replay_rejects_item_event_without_turn_identity` |
| Delta Gap与终态覆盖 | [`projection.py`](../../src/harnessix/product_ui/projection.py) `TransientItemStream`、`apply_item_delta` | `test_delta_sequence_gap_and_final_event_authority`、`test_delta_rejects_cross_thread_and_identity_change` |
| 冷暖Hydration和连接代际 | [`session.py`](../../src/harnessix/product_ui/session.py) `connect`、`hydrate_thread` | [`test_recoverable_session.py`](../../tests/product_ui/test_recoverable_session.py) `test_session_cold_replays_from_zero_and_warm_reconnect_resumes_projection` |
| 同一Prepared ID跨代际重放 | [`session.py`](../../src/harnessix/product_ui/session.py) `prepare_command`、`execute_prepared` | `test_prepared_command_reuses_identity_after_ambiguous_connection_failure` |
| Poll投影故障失败关闭 | [`session.py`](../../src/harnessix/product_ui/session.py) `poll_thread` | `test_poll_projection_failure_marks_connection_broken` |
| 只读Query与连接语义 | [`session.py`](../../src/harnessix/product_ui/session.py) `execute_query` | [`test_recoverable_session.py`](../../tests/product_ui/test_recoverable_session.py) `test_read_only_query_does_not_allocate_command_and_marks_transport_failure` |
| SDK协商前置门禁 | [`agent_client.py`](../../src/harnessix/sdk/agent_client.py) `_send`与[`request.py`](../../src/harnessix/sdk/request.py) `require_replay_limit` | [`test_server_sdk.py`](../../tests/app_server/test_server_sdk.py) `test_sdk_rejects_unadvertised_method_before_transport_write`、`test_sdk_enforces_negotiated_replay_and_message_limits_before_write` |
| Actor、Intent和有界关闭 | [`controller.py`](../../src/harnessix/product_ui/controller.py) `ProductController.start`、`dispatch`、`close` | [`test_controller.py`](../../tests/product_ui/test_controller.py)四个串行、取消和超时场景 |
| 交互身份与费用未知 | [`interactions.py`](../../src/harnessix/product_ui/interactions.py) `pending_approval`、`pending_question`、`active_turn_control`、`usage_cost_view` | [`test_interactions.py`](../../tests/product_ui/test_interactions.py) `test_interaction_projection_binds_approval_question_control_and_unknown_cost`及状态白名单 |
| Artifact完整证据 | [`interaction_service.py`](../../src/harnessix/product_ui/interaction_service.py) `_read_artifact`、`load_approval_evidence` | `test_artifact_evidence_reads_all_pages_without_allocating_command`、0/50/51页、损坏、超时和能力缺失用例 |
| 交互发送前复核 | [`interaction_service.py`](../../src/harnessix/product_ui/interaction_service.py) `_respond_approval`、`_respond_question`、`_cancel_turn`、`_steer_turn` | [`test_controller_interactions.py`](../../tests/product_ui/test_controller_interactions.py)三个真实Runtime/Protocol场景 |
| Transcript与会话标签 | [`rendering.py`](../../src/harnessix/product_ui/rendering.py) `transcript_lines`、`thread_label` | [`test_rendering.py`](../../tests/product_ui/test_rendering.py)持久顺序、Gap、Plan步骤、Tool生命周期和稳定错误 |
| 专用Modal与错误帮助 | [`interaction_screens.py`](../../src/harnessix/product_ui/interaction_screens.py)四类Screen、[`error_help.py`](../../src/harnessix/product_ui/error_help.py) | [`test_interaction_screens.py`](../../tests/product_ui/test_interaction_screens.py)盲批、选项、Escape、输入及脱敏回退 |
| Textual View生命周期 | [`app.py`](../../src/harnessix/product_ui/app.py) `ProductApp`、[`main_view.py`](../../src/harnessix/product_ui/main_view.py) `ProductMainView` | [`test_app.py`](../../tests/product_ui/test_app.py)基础View；[`test_app_interactions.py`](../../tests/product_ui/test_app_interactions.py)Approval、Question、Steer、Cancel、陈旧Modal、Usage/Cost与Quit分离 |
| CLI组合根与可选依赖 | [`cli.py`](../../src/harnessix/product_ui/cli.py) `code_main`、`_server_command` | [`test_cli.py`](../../tests/product_ui/test_cli.py)顶层分派、精确argv和脱敏失败 |
| 跨进程产品恢复 | [`stdio_server.py`](../../tests/product_ui/stdio_server.py)测试Server、[`controller.py`](../../src/harnessix/product_ui/controller.py) | [`test_stdio_product.py`](../../tests/product_ui/test_stdio_product.py)关闭并重开真实JSONL子进程与Store |

## 14. 测试、验证与验收

### 14.1 当前自动化覆盖

- Store：初始化/重开、权限、链接、摘要、未知版本/字段、重复键、并发锁、原子替换和目录同步失败、关闭幂等；
- Projection：冷启动、确定性、重复Replay、近期冲突、跨Thread、Cursor回退、Turn初态、Item事件一致性、Delta重复/缺口/身份漂移、终态覆盖；
- Session：保存Cursor存在时仍冷启动从0、同进程暖重连续传、Generation递增、旧Transport关闭、Prepared ID复用、Poll投影故障失败关闭；
- Controller：创建/选择/提交/显式重连串行执行，非法Prompt不消费ID，调用者取消不取消已接纳Intent，关闭超时不复用ID；
- Rendering：持久Item稳定排序、临时流追加、Gap显式展示、终态正文覆盖和Workspace路径不进入标签；
- Textual：使用`App.run_test()`驱动真实Controller和内存Protocol，覆盖两个新Thread、选择、连续Enter防重、Turn完成、Resize和退出关闭；
- 领域交互：纯函数覆盖Approval/Question唯一性、完整绑定、Cancel/Steer状态白名单、Usage及费用未知；
- Approval Artifact：覆盖0页、1页、多页、恰好50页、超过50页、引用变化、offset停滞、换行、记录/字节/SHA、能力缺失、超时和连接断开；
- 交互纵向场景：真实Runtime/Protocol与Textual Modal覆盖Approval、Question、Steer、Cancel、Escape不发送、陈旧Modal不分配命令和Quit不发送`turn/cancel`；
- stdio：启动真实JSONL子进程和持久Session Store，首次提交后关闭，再以相同状态重开并从Cursor 0恢复精确用户/助手Transcript；
- CLI：`harnessix code`延迟导入Textual，构造当前解释器`agent-server` argv，缺失Workspace输出稳定脱敏JSON；
- SDK：非法Envelope、深度预算、Result归一、半握手、超长Frame、未协商方法和协商Limit前置拒绝；
- 本地切片门禁：Product UI 65项测试、Ruff、Mypy、Readability和真实`run_test()`均已通过；
- 全仓门禁：3434项通过、13项跳过；[CI 34727612571](https://github.com/carrie1988/Harnessix/actions/runs/34727612571)完成Linux Python 3.12/3.13、macOS、Windows、PostgreSQL、Container和文档矩阵验收。
- 平台门禁：Linux Python 3.12/3.13全量测试、macOS Coding Tools矩阵和Windows Trusted Execution矩阵均
  显式执行或覆盖`tests/product_ui`，并由
  [CI 34715925598](https://github.com/carrie1988/Harnessix/actions/runs/34715925598)完成0.9.1a验收；
  [CI 34721082419](https://github.com/carrie1988/Harnessix/actions/runs/34721082419)进一步完成0.9.1b的Linux Python 3.12/3.13、macOS、Windows、PostgreSQL、Container与文档矩阵验收。

### 14.2 当前验收标准

- [x] 成功返回的Command ID在磁盘重开后不复用；
- [x] 状态文件只能是替换前或替换后的完整版本；
- [x] 替换成功但目录同步报错时，重读后的Command序列仍单调且不复用；
- [x] 冷进程不因已保存Cursor跳过Transcript历史；
- [x] 暖重连保留完整内存投影并从已确认Cursor继续；
- [x] Live Delta不推进持久Cursor，Gap不继续拼接，终态Event清除临时流；
- [x] Turn Started保持`accepted`事实，Item事件类型与状态不一致时失败关闭；
- [x] SDK在Transport写入前拒绝未协商方法、过大消息和过量Replay；
- [x] 连接故障后可显式复用同一Prepared Command，不额外消费序列；
- [x] Linux Python 3.12/3.13、macOS和Windows矩阵验证Product UI及其协作边界；
- [x] Textual View、单Actor Controller、真实stdio冷恢复和CLI参数合同通过本地自动化；
- [x] 0.9.1b实现、并发稳定化和三平台CI完成并正式关闭；三平台安装器仍属于0.9.5。
- [x] 0.9.1c领域合同、Artifact失败关闭、专用Modal、真实协议纵向场景和本地专项门禁完成；
- [x] 0.9.1c全仓3434项通过/13项跳过及513幅Mermaid本地真实渲染完成；
- [x] Linux Python 3.12/3.13、macOS、Windows矩阵由[CI 34727612571](https://github.com/carrie1988/Harnessix/actions/runs/34727612571)完成并正式关闭0.9.1c。

## 15. 部署、兼容、回退与迁移

- `tui = ["textual>=8.2,<9"]`为可选Extra，当前锁文件解析到Textual 8.2.8；基础Wheel不导入Textual；
- `harnessix code`默认读取`HARNESSIX_PRODUCT_CONFIG`或用户级`.harnessix/config.json`，状态根读取
  `HARNESSIX_PRODUCT_STATE_DIRECTORY`或用户级`.harnessix/workspaces/<workspace-fingerprint>`；
- 客户端状态文件位于状态根，`agent-server`运行状态固定在其`runtime/`子目录，两者均不得与Workspace重叠；
- Agent Protocol仍为`1.0`，Session数据库和Protocol Request Ledger没有迁移；
- `client-state.json`是新增独立文件，不读取旧薄CLI内存状态；首次启动原子创建v1；
- 未知Client State版本失败关闭，当前不提供自动迁移器；未来迁移必须保留备份、摘要CAS和收据；
- 回退代码前可删除整个客户端状态目录并从服务端Thread列表及Cursor 0恢复，但会生成新的Client Instance命名空间；
- 0.9.1b接入时必须由产品边界提供稳定、规范的Workspace身份，并确保客户端状态目录与Workspace不重叠；
- Client State与产品CLI均使用跨平台文件合同；0.9.1d已经接入并通过CI 34735529084验证Windows原生只读Coding Tool链；完整Windows支持仍需写入、Process、Delivery和发行验收。

## 16. 已知限制、风险与后续差距

| 限制/风险 | 当前影响 | 后续归属 |
|---|---|---|
| 0.9.1b仅完成CI Runner矩阵，尚未覆盖真实用户终端长期运行 | 当前证据足以关闭基础产品链，但不能外推正式发行与长期稳定性 | 0.9.3 Soak与0.9.5 Dogfooding |
| Prepared Command不持久保存业务Payload | 崩溃后不能仅凭本地文件自动重放最后操作；必须由UI Intent/服务端事实恢复 | 0.9.1b设计后仍坚持不保存敏感正文 |
| 投影在内存保存完整Item历史，`RichLog`只保留1万展示行 | 大Transcript仍可能使投影占用较多内存 | 0.9.3性能基线与虚拟化 |
| `live_gap`是粘性诊断标志 | UI显示缺口并等待持久终态，没有自动重新Hydrate | 0.9.3 |
| Store锁只覆盖协作本地实例 | 不适用于网络共享或分布式客户端 | 1.0本地优先边界 |
| 状态文件无自动迁移/备份 | v1升级必须新增正式迁移流程 | 首次Schema变更前 |
| Session普通Request无统一外层Deadline | Actor操作可能直到整体关闭时限才转为未知 | 0.9.3 |
| 当前没有产品层Telemetry适配 | 只能通过Connection/Controller状态和错误码诊断 | 0.9.3 |
| Windows只读以外能力尚未装配 | 当前证据不覆盖Windows写入、Process、Delivery与发行物 | 0.9.1e、0.9.5 |
| 协议没有价格适用性和金额 | 远端端点只能显示Token与费用未知，不能提供精确成本；活动Profile链全为回环自托管端点（`pricing=free`）时启动时读取产品配置，状态栏显示“本地 0 元”，Turn默认累计token上限为600万（前缀缓存使累计输入多为重复读取，实际由步数与时限约束），`harnessix exec`摘要同样给出`cost`与对应默认预算 | 0.9.6发布证据 |
| Approval Evidence不持久化 | 重启后必须重新读取Artifact，不能离线沿用旧Diff | 安全设计，不计划放宽 |

`ProductController`和`ProductApp`分别超过默认类行数阈值，因此本切片对
[`readability-policy-v1.json`](../../governance/readability-policy-v1.json)进行了显式合同审查，而不是忽略门禁。
Controller保留在一个类中是为了让连接、Intent、轮询和关闭只有一个生命周期所有者；拆成多个有状态对象会扩大并发
结算面。App保留在一个类中是为了遵循Textual的单App事件生命周期。两者当前决策复杂度报告均为0，数据合同、投影和
渲染转换已经独立为无状态模块；后续只能在不提高已批准行数与复杂度预算的前提下修改，新增领域交互优先放入专用
Screen/Presenter而不是继续扩张这两个类。

## 17. 0.9.1d Configure、Doctor与启动Preflight

`code_main`保留`harnessix code [WORKSPACE]`兼容入口，仅在首个Token精确为`configure`或`doctor`时分派专用Parser。
该分派发生在Textual延迟导入之前，因此离线配置和诊断不要求构造TUI。

```mermaid
sequenceDiagram
    participant U as User
    participant CLI as product_ui.cli
    participant P as Product Preflight
    participant S as ClientStateStore
    participant T as Subprocess Transport
    U->>CLI: harnessix code WORKSPACE
    CLI->>P: startup request
    alt required check failed
        P-->>CLI: ready=false + stable checks
        CLI-->>U: human report / exit 2
    else ready
        P-->>CLI: ready=true
        CLI->>S: open client state
        CLI->>T: start agent-server
    end
```

| 入口 | 输入与输出 | 副作用边界 | 源码/测试 |
|---|---|---|---|
| `code configure` | 非敏感Provider/Profile字段；stdout为脱敏Write Receipt | 不读取API Key；已有文件只有`--replace`与精确摘要同时存在才可替换 | [`cli.py`](../../src/harnessix/product_ui/cli.py) `_configure`；[`test_cli.py`](../../tests/product_ui/test_cli.py)显式替换与Canary用例 |
| `code doctor` | 与Startup相同检查；人类文本或`--json`合同；ready为0，否则2 | 不创建Client State、Server、Session、Thread或网络请求 | `_doctor`、`_render_preflight`；`test_code_doctor_json_uses_shared_report_without_creating_state` |
| `code WORKSPACE` | 先生成Startup Preflight，再延迟加载Textual | Required失败发生在`ClientStateStore`和`SubprocessAgentTransport`之前 | `code_main`；缺失Workspace测试断言TUI加载函数未调用 |

默认人类报告只显示稳定检查ID、分类、状态、代码、修复动作和摘要。JSON报告适合自动化支持包，但同样不含绝对路径、
环境值和原始异常。Server端不信任客户端Preflight；子进程启动后执行同源检查并继续完成原有严格重校验。实现绑定
`532e59b346f50657518d11225102bc6999c301e6`，最终验证Revision `93723773676349fbfbe0ef42c26d9000cce379c8`
已由[CI 34735529084](https://github.com/carrie1988/Harnessix/actions/runs/34735529084)完成原生Windows产品验收。

## 18. 0.9.1e5 Action配置入口与CAS透传

`harnessix code`和`harnessix code doctor`新增显式`--action-config`，也可通过
`HARNESSIX_PRODUCT_ACTION_CONFIG`提供默认路径；显式参数优先。Doctor把该路径直接放入共享`ProductPreflightRequest`，因此会输出
Action配置摘要、能力报告和逐能力Advisory检查，但不创建Client State或运行State。

产品启动把Action文件绝对路径透传给内部`agent-server`。配置切换时可同时提供：

- `--expected-active-sha256`：上一活动Product Config摘要；
- `--expected-active-profile`：上一活动Profile；
- `--expected-active-action-sha256`：上一活动Action Config摘要。

CLI只传递CAS前提，不读取或覆盖活动数据库；最终原子性由Server内`SQLiteProductRuntimeConfigStore`保证。外部Action文件在Workspace
内、权限不安全、合同无效、预检后变化或CAS冲突时，TUI、Client State和stdio Transport均不会进入可运行状态。精确argv由
[`test_cli.py`](../../tests/product_ui/test_cli.py)验证，Server端不信任客户端检查并重复验证。

## 19. 变更记录

| 文档版本 | 代码版本 | 日期 | 变更摘要 |
|---|---|---|---|
| 92 | ADR 0210第2版、ADR 0213 | 2026-12-08 | `tool_summary`：没有专门原因的Skill失败显示“读取 Skill 没有成功”，新增`tool_output_too_large`的中文原因 |
| 91 | ADR 0127第3版增量 | 2026-12-07 | MCP Server报错显示错误文字、报错后原样重试要再经批准（`forget_failed_calls`）；握手的`skipped_mcp_tools`显示在状态栏与F1（`mcp_tools_skipped`）；`mcp list`加会话提示 |
| 90 | ADR 0210 | 2026-12-07 | Skill错误码的英文说明移到`skills.agent_tools`，`tool_summary`注释与测试改指新位置，显示不变 |
| 89 | ADR 0209增量 | 2026-12-07 | 对话记录把`tool_search`写成“加载工具”“查找可加载的工具”，结果写已加载的工具（补记：当时只改了版本号） |
| 88 | `48af4ac4` 增量 | 2026-12-07 | `exec`摘要在SDK错误时写出`message`与`retryable`；`code`与`exec`在工作区正被另一个Harnessix使用时启动前说明（`state_in_use`、`workspace_in_use_text`），`code`的`client_state_busy`给同一说明；`data`改用同一检查；新增状态目录不是私有目录时的启动说明 |
| 87 | `bd8eee59` 增量 | 2026-12-05 | `configure`与`doctor`按协议种类的特征判断（`chat_completions`、`display_name`），`--provider-kind`可选值与交互提示取自`PROVIDER_KINDS`，服务商预设用`VENDOR_PROVIDER_KIND`；本包不再出现协议种类字面量；命令行取值、提示与消息文字不变（ADR 0201） |
| 86 | ADR 0200删除兼容 | 2026-11-30 | 删除`waiting_action`、进程状态与上下文压缩对话行、单文件修改审批与`INLINE`证据 |
| 85 | Beta删除兼容代码（第一批）增量 | 2026-11-30 | 配置只按v2读取，去掉未包装v1结果的类型分支；v1配置提示“配置文件来自其他版本的 Harnessix”；`install_provider_extra`、`install_tui_extra`与`tui_dependency_missing`的说明改为重新安装harnessix；顶层`harnessix config`帮助改为“诊断产品配置” |
| 84 | ADR 0200增量 | 2026-11-30 | `code`与`exec`遇到旧版本数据时显示说明与完整清理命令；`data export/diagnostics`启动服务端前以JSON报告`product_state_version_unsupported`；F1新增旧版本修改不能回滚的帮助 |
| 83 | ADR 0142第2版增量 | 2026-11-30 | 批准已过期（`execution_plan_stale`，含升级前批准的计划）时对话区写明原因：工作区文件、Harnessix 版本或沙箱与容器环境变化，Agent 会重新发起 |
| 81 | ADR 0148第6版增量 | 2026-11-19 | 审批窗口所对应的审批已被处理（收尾拒绝、规则批准、本轮结束）时自动关闭；读取证据期间按`Ctrl+F`不再被交互门闩丢掉，收尾后不再为本轮弹审批窗口（`close_resolved_approval`、`InteractionPresenter.wrap_up`） |
| 80 | ADR 0167增量 | 2026-11-17 | 压缩较早的对话时运行提示与底栏写“正在压缩较早的对话”和已用时（`projection`的`TransientItemStream.compaction`、`generation_estimate.compacting`） |
| 79 | ADR 0166增量 | 2026-11-17 | 服务端攒工具参数时进度行带工具名，参数0字节也显示阶段；运行提示写“已用时N秒，模型服务写完才会返回”（`arguments_held_back`） |
| 78 | `ef3e467e` 增量 | 2026-11-18 | `data`、`code doctor --json`与错误说明经`cli_json.print_json`：输出流不是终端时只写ASCII（#26做法推广，b53 Windows正式测试发现） |
| 77 | ADR 0171增量 | 2026-11-18 | 工具调用被输出上限截断的宿主说明显示为一行“提示” |
| 76 | `3aa6c0da` 增量 | 2026-11-18 | 暖刷新保留“模型请求中途结束”，生成中取消后费用栏与重新打开一致（`projection._carry_interruption`，Beta Issue #42） |
| 75 | `20bc1983` 增量 | 2026-11-18 | 导出读事件时被拒的页减半重读并沿用（`data_cli._thread_events`经`read_event_page`，Beta Issue #43） |
| 74 | `493a8f14` 增量 | 2026-11-18 | 恢复补发提示的界面说明改为“模型的回复被截断、没有内容或把工具调用写成了文字，已提示它继续”（ADR 0109第8版，Beta Issue #40） |
| 73 | `db4760cc` 增量 | 2026-11-18 | 会话被占用时导出与诊断不再启动服务端，导出以`data_workspace_busy`说明先按Ctrl+Q退出（`data_cli._ensure_not_in_use`，Beta Issue #41） |
| 72 | `f1744c7a` 增量 | 2026-11-18 | 完成证据：只读与搜索命令不算检查（`read_only_commands`，复用ADR 0128的只读判定），摘要新增`commands_after_last_edit`与`commands_omitted`（Beta Issue #36的后续） |
| 71 | `ec4f0312` 增量 | 2026-11-18 | 审批晚于Turn截止时间时续跑同一Turn，按时限失败收尾（`sdk.approval_response`，Beta Issue #39） |
| 70 | `39e1e1bf` 增量 | 2026-11-15 | 失败且没有正文的回复（断开后作废的半截回复、整轮失败时的收尾）不显示空行（ADR 0144第5版） |
| 69 | `9d17f702` 增量 | 2026-11-15 | 审批窗口里按`Ctrl+F`同样收尾：窗口关闭，这条审批按收尾规则拒绝；此前窗口自动弹出后`Ctrl+F`落到原因输入框或按钮上而悄无声息（`ApprovalScreen.action_wrap_up`、`WrapUpFromApproval`，ADR 0148第5版，Beta Issue #4） |
| 68 | `7d2e735d` 增量 | 2026-11-15 | 完成证据：失败的检查只有同一命令重新运行并通过才算解决，其他命令的成功不再覆盖它；失败时给出`failed_check`，`last_native_returncode`取自该检查（`verification._Check`，Beta Issue #36） |
| 67 | 第二轮合入 | 2026-11-14 | 工具步骤说明（命令账本）同样显示为“提示”行，完成守卫与回复恢复两行沿用第46版的文案；不显示会话基线的两条宿主说明（ADR 0131、0135）。分支上的另外两条（原文档版本38“审批窗口列出将新建的目录”、39“宿主说明显示为提示”）与第44、46版是同一改动，不另列 |
| 66 | `57dd7d7f` 增量 | 2026-11-11 | 对话记录不显示预算与目录说明（ADR 0132）；分支上的文档版本37 |
| 65 | `e9e5b0cd` 增量 | 2026-11-14 | 启动失败说明新增`retry_config_read`（“这次没能读取配置文件”，稍后重新运行，不需要重新配置）；只有配置文件不存在才显示“还没有配置模型” |
| 64 | `40b90d3b` 增量 | 2026-11-14 | 完成证据：检查命令退出0、但stderr末尾注明最后一个原生程序非零退出时，记为`failed_after_last_edit`并给出`last_native_returncode`（`verification._native_exit_code`，Beta Issue #27） |
| 63 | `9dca9d42` 增量 | 2026-11-13 | 收尾之后还在等的审批由界面直接拒绝、不再弹窗（`approval_automation.wrap_up_requested`，ADR 0148第3版，Beta Issue #4） |
| 62 | `1d8132c3` 增量 | 2026-11-13 | 多行粘贴不再只剩第一行：任务输入框、补充说明与回答问题的输入框改用`paste_input.PasteAwareInput`（Beta Issue #19） |
| 61 | `76f7dfed` 增量 | 2026-11-13 | 一键收尾与检查点“收尾”的说明文本改为引用`product_runtime/wrap_up.py`的常量，宿主据此保证收尾（ADR 0148第2版，Beta Issue #4） |
| 50 | `49cf3d92` 增量 | 2026-11-13 | 运行时间检查点的定时器在界面已全部移除时直接返回，应用关闭时不再抛出`IndexError`（0.10.0b25） |
| 60 | `458dda3e` 增量 | 2026-11-13 | 工作区信任与命令免询问规则的保存跨进程串行；记录写不进去时本次照常进入并提示，不出现Traceback（Beta Issue #15） |
| 59 | `8b07c214` 增量 | 2026-11-13 | 选中的字保持原来的字色，选择背景按透明度叠加（`selection_painter`）；此前选中部分字色等于背景色，看不见 |
| 58 | `9409d884` 增量 | 2026-11-13 | 删除“没有设置思考强度”的启动提示及其显示通道（运行时已按中档处理） |
| 57 | `da4b117c` 增量 | 2026-11-13 | 对话历史区支持鼠标拖选与`Ctrl+C`复制（`selectable_log.py`） |
| 56 | `636f7c9f` 增量 | 2026-11-13 | 命令失败行写出退出码（Beta Issue #13） |
| 55 | `f24afce5` 增量 | 2026-11-13 | 已完成但最后一次修改之后没有检查（或检查失败）时，对话末尾如实提示；完成证据判断移到`verification.py`与`exec`共用（Beta Issue #9） |
| 54 | `f24afce5` 增量 | 2026-11-13 | `cost_estimate.list_price_for`经`product_config.vendors.endpoint_host`查牌价，百炼北京的业务空间专属域名显示牌价与费用（Beta Issue #6） |
| 53 | `f24afce5` 增量 | 2026-11-13 | 重试时运行提示说明第几次尝试与上次失败原因（`request_retry`，Beta Issue #11） |
| 52 | `f24afce5` 增量 | 2026-11-13 | 等待首帧或重试期间显示“等待模型服务响应 · 已等待 N 秒”；`context_artifact_timeout`的恢复说明（Beta Issue #7、#11、#8） |
| 51 | `f24afce5` 增量 | 2026-11-13 | 上下文耗尽的恢复说明改为首选“调大窗口后重新打开、原会话继续”；`configure --service-failure-retries`的帮助文字说明它决定一次请求最多尝试N+1次（Beta Issue #3、#2） |
| 50 | `f24afce5` 增量 | 2026-11-13 | 上下文耗尽（`context_budget_exceeded`）与模型输出不合规（`provider_invalid_provider_output`）结束任务时，对话与F1给出恢复办法（Beta Issue #3、#1） |
| 49 | `6d0c6152` 增量 | 2026-11-13 | 客户端状态目录缺失的各级父目录都按0700创建，不再留下755的`~/.harnessix` |
| 48 | `a22e64ee` 增量 | 2026-11-13 | 请求进行中显示生成阶段与用量估算：运行提示“思考中／正在生成修改内容／生成回复中 · 约 N tokens”，底栏“本轮 约 N tokens · 费用≈…”；投影识别生成进度流（只留最近一行、不进入对话），握手声明`generation_progress`（`generation_estimate.py`，ADR 0156） |
| 47 | `ce5b7386` 增量 | 2026-11-12 | 一键收尾`Ctrl+F`；终端界面的运行时间检查点：按Turn累计实际运行时间（等待审批不计），每满60分钟询问继续、收尾或停止，5分钟无人回应先暂停本轮；内核墙钟预算在交互模式下放到86,400秒（`turn_pacing.py`、`turn_checkpoint.py`、`CheckpointScreen`，ADR 0148） |
| 46 | `74b08375` 增量 | 2026-11-12 | `configure`新增`--thinking-effort`、`--thinking-budget`（到不了模型的设置直接拒绝）；旧配置没有思考强度时在空会话与`doctor`里提示重新configure（`config_hints.py`）；宿主补发的说明显示为“提示”行（ADR 0146、0147） |
| 45 | `151ab594` 增量 | 2026-11-12 | `configure`新增`--service-failure-retries`：付费交互模式下服务方故障后的自动重试次数（0～20，默认5），写入产品配置（ADR 0144） |
| 44 | `d387a5cd` 增量 | 2026-11-12 | 审批清单列出补丁将新建的目录；父路径拒绝在对话里只显示原因（0.10.0b21，ADR 0137） |
| 43 | `cf52cadc` 增量 | 2026-11-11 | `configure`对百炼qwen3.8-max/flash改用默认思考预设，不再单独查显式开关；用户手册新增思考模式的选择说明（0.10.0b19） |
| 42 | `95421ad6` 增量 | 2026-11-11 | 重新打开会话时，整页历史事件被服务端以超限拒绝后改读更小的页，不再报连接中断（0.10.0b17） |
| 41 | `d3f2f201` 增量 | 2026-11-11 | 对话记录里被用户取消的命令显示“已取消”，不再显示为带内部说明的失败（0.10.0b16，Beta反馈HX-10） |
| 40 | `7357576a` 增量 | 2026-11-11 | 审批窗口从开头显示并可翻页、计时不归零、配置目录与诊断提示、连接失败后的继续提示（0.10.0b16，Beta反馈RT-01、HX-08、HX-12、HX-07、HX-05） |
| 39 | `80fb499a` 增量 | 2026-11-11 | `configure`：显式`--thinking`按已求证开关生效，无开关可用时拒绝并给出出路（0.10.0b16，Beta反馈HX-03） |
| 38 | `b3bf0da1` 增量 | 2026-11-11 | 沙箱外命令：只读免询问、保存前缀规则、查看与撤销（ADR 0128，0.10.0b14） |
| 37 | `acd37114` 增量 | 2026-11-11 | Windows上`data delete`持锁删除锁目录外数据、释放后删除余下目录（0.10.0b13） |
| 36 | `00848577` 增量 | 2026-11-10 | 配置向导先选服务商（DeepSeek、阿里云百炼、智谱）和模型，成功后说明下一步；`--json`保留机器格式（0.10.0b11） |
| 35 | `f4a6dfb0` 增量 | 2026-11-10 | 费用显示：中断请求不当作上限、按确切型号匹配牌价、一律人民币、标注本轮（0.10.0b10） |
| 34 | `1d857b39` 增量 | 2026-11-10 | 实时区显示最近的思考内容，结束即清除（0.10.0b9） |
| 33 | `aef6a8b4` 增量 | 2026-11-10 | 运行中显示转动符号与已运行时间（0.10.0b8） |
| 32 | `384ff28d` 增量 | 2026-11-10 | 启动Agent Server时以当前活动配置指针作为切换前提（0.10.0b8） |
| 31 | `abd7b48e` 增量 | 2026-11-10 | 对话记录不显示取消后补给模型的宿主说明（0.10.0b8） |
| 30 | `59ea4870` 增量 | 2026-11-10 | 多文件修改只显示数量和第一个路径；任务失败后F1显示该错误的原因和处理办法（0.10.0b7） |
| 29 | `8b9630bc` 增量 | 2026-11-10 | 对话中“未知效果”错误改用白话说明（0.10.0b6） |
| 28 | `2aacbca4` 增量 | 2026-11-10 | 状态栏显示模型；审批差异按文件分段；无错误时F1显示使用说明（0.10.0b5） |
| 27 | `33146c91` 增量 | 2026-11-10 | 审批与提问自动弹窗、情境快捷键、白话状态栏、累计用量修正、操作与结果合并、Markdown排版、只追加的对话渲染与窄屏布局、审批窗口一句话摘要（0.10.0b4） |
| 26 | `aa686be2` 增量 | 2026-11-10 | 顶层CLI的标准输出和错误统一为UTF-8，修复Windows重定向输出时打印中文崩溃（0.10.0b3） |
| 25 | `a1b9cabd` 增量 | 2026-11-10 | 首次输入即开始会话；输入框恢复可用时自动获得焦点（247上用tmux驱动TUI时发现） |
| 24 | `09c7db1f1697dc7e59903011d1838a49ac9e8c71` | 2026-11-10 | 新增`harnessix mcp list/trust/untrust`和Doctor的MCP小节（ADR 0127）；Doctor文本在可启动时把不影响启动的失败项显示为“警告”；工作区信任文件改用共享的私有JSON写入 |
| 23 | `4992c2e7937ef7da35fad6468e0acee7940a9cbc` | 2026-11-10 | 顶层CLI删除`coding-eval-swebench`分派及帮助项；外部基准评测改由wheel之外的Harbor集成运行 |
| 22 | `6dca857c7d1e9c4352e37a5043f225007289692b` | 2026-11-09 | `code configure --self-hosted`、`--context-window-tokens`及内网地址询问；云模型默认累计Token上限由100万调为300万（过渡值）；未指定`--git-executable`时在Git仓库内自动探测git；`exec`默认开启完成守卫；首次运行需确认工作区信任（`exec`可用`--trust-workspace`）；审批窗口可选择本会话自动接受修改或允许完全相同的操作，`Ctrl+E`切换，规则只保存在内存；已核对牌价的DeepSeek、百炼模型显示费用上限（未扣缓存折扣），其余仍显示费用未知；交互模式在费用可见或本地端点时取消累计Token上限，并按金额档位提醒；`exec --max-cost`按输入单价折算Token上限；新增`harnessix data`列出、导出、删除本机数据并生成低敏诊断 |
| 17 | `7519a8e69887ad32532bd45845597fd861445193` | 2026-09-28 | 同步顶层停机`state backup/verify`分派及低敏输出；在线TUI/Protocol不变，整体恢复和正式发行仍开放。 |
| 16 | `c3cb22fc8465a7da1022c0bb9cc16ce9a5b7595b` | 2026-09-23 | 记录Product App 20秒退出期限经本地全量回归和[CI 35847851813](https://github.com/carrie1988/Harnessix/actions/runs/35847851813)三次六Job成功验收；旧Revision首次Windows失败的排他根因仍未证实。 |
| 15 | `823ceac0c7ec250bb36cd0009946949ad8f094d2`后续候选 | 2026-09-23 | 统一Product App Ctrl+Q/卸载的20秒关闭期限，覆盖Transport默认10+5秒收尾预算；记录Windows首次CI失败和独立回归边界，不将单次重跑成功等同根因证明。 |
| 14 | 基于`2983898358e6beb0dfb182dc80b5a85341c97d77`的候选实现 | 2026-09-20 | 同步顶层`coding-eval-suite`到Evals模块的默认禁网分派；明确该入口不进入Product UI状态或协议客户端 |
| 13 | `e5b7a8a4072dcb0ed4992ea94e2e0a8420f24a58` | 2026-09-19 | 记录Action Config路径、环境覆盖与双配置CAS参数透传由CI 35439332019验收关闭 |
| 12 | `27e0b5918c6497dfe9df10e3f5a9d4c0ed08d8f7` | 2026-09-19 | 接入e5候选的Action Config路径、环境覆盖与Product/Action活动CAS前提透传；等待关闭CI |
| 11 | `93723773676349fbfbe0ef42c26d9000cce379c8` | 2026-09-13 | 接入Secret-free Configure、共享Doctor/Startup Preflight和状态/Transport前阻断；Windows原生只读链通过CI 34735529084 |
| 10 | `684a17ecc013549e3472978f1c0e8c1eca4db92e` | 2026-09-13 | 记录0.9.1c实现提交`684a17e`、测试同步提交`84ffd59`及[CI 34727612571](https://github.com/carrie1988/Harnessix/actions/runs/34727612571)全矩阵验收，正式关闭完整领域交互子切片 |
| 9 | `35e9e889f78534fd8866f76cfe24d936b08d345d` | 2026-09-13 | 同步0.9.1c本地实现：冻结交互身份、Artifact完整证据、发送前复核、Plan/Tool/Usage渲染、专用Modal、错误自助及65项Product UI验证；等待实现Revision与三平台CI |
| 8 | `5e8d71f019b30cac28229f1fddcee3778fe8e8eb` | 2026-09-13 | 记录实现与四次稳定化提交通过Linux Python 3.12/3.13、macOS、Windows、PostgreSQL、Container及文档矩阵，正式关闭0.9.1b |
| 7 | `f8a1dc4c1e06c9e4d052c87144a4ff3197d9ec7a` | 2026-09-13 | 无头产品场景在ListView投影数量和本地Intent门闩都结算后再导航，并在ListView选择和Composer输入前显式等待焦点生效，去除平台相关的渲染、调度与焦点假设 |
| 6 | `e717a87e21d7d03b46a44a59ab203f3a8c80f9e9` | 2026-09-13 | 明确跨平台无头测试分别验证真实键绑定与再次Action派发，隔离Pilot控制键注入差异 |
| 5 | `e717a87e21d7d03b46a44a59ab203f3a8c80f9e9` | 2026-09-13 | 修复Controller快照Revision未变化时Composer本地门闩无法重新启用的View生命周期缺口 |
| 4 | `1c11956d3fdc95ccc5a051a96e2107becfdbe78d` | 2026-09-13 | 同步0.9.1b本地实现：单Actor Controller、框架中立渲染、Textual基础产品壳、`harnessix code`组合根和真实stdio冷恢复；等待实现提交及三平台CI |
| 3 | `ca656aa26cee7f1aefbe6b0cb85b5fc7e0336ec1` | 2026-09-13 | 记录0.9.1a在Linux Python 3.12/3.13、macOS和Windows矩阵全部通过，正式关闭客户端内核子切片 |
| 2 | `085649da9aa27192c9f67ee35ee5471fdd33ce6d` | 2026-09-13 | 将Product UI专项测试纳入Linux全量、macOS Coding Tools和Windows Trusted Execution三平台CI矩阵 |
| 1 | `608c548feb909aa5ae572bab7db35859283d3d01` | 2026-09-13 | 建立Client State、原子Store、投影Reducer、连接代际、Prepared Command及SDK协商门禁的现行设计 |
## 停机状态命令与在线产品界面的边界

顶层[`cli.py`](../../src/harnessix/cli.py)新增`state`懒加载分派，委派
[`state_backup_cli.py`](../../src/harnessix/product_state/state_backup/cli.py)的`backup`、`verify`、`restore`和`recover`命令。
该入口是停机维护命令，不启动TUI、App Server或Provider，也不引入第二个Action服务。
在线`code`和`agent-server`命令、Agent Protocol及TUI交互保持原合同，不新增在线备份按钮。

`backup/verify`仅输出`status/backup_id/files/size_bytes`摘要；
`restore/recover`返回稳定恢复ID、备份ID、终态、原目录保留标志及时间。稳定Kernel错误输出固定码和消息，内部异常转换为固定失败，
不输出原Key、会话正文、内部路径或原始异常。恢复必须使用显式UUID和确认字段；未决恢复先结算再启动产品。验真成功仍不等于恢复完成。
安装前置、状态/Workspace边界、取消、发布确认丢失和平台限制见
[完整设计](../changes/m09-r1-product-state-backup.md)及[实际验证](../validation/product-state-backup-2026-09-28-v1/README.md)。

恢复字段及稳定ID行为见[完整恢复设计](../changes/m09-r1-product-state-restore.md)。
未决状态由Server在准备Root/Key/Store前拒绝；没有在线恢复按钮或自动回退操作。


## Git Review通用消费与不变的客户端预算

[`interaction_service.py`](../../src/harnessix/product_ui/interaction_service.py)从
[`protocol.artifact_limits`](../../src/harnessix/protocol/artifact_limits.py)别名取得
原200条/50页/5秒读取预算，与后端唯一分页定义一致；没有UI到artifacts的新跨层依赖。
现有交互流程继续按完整Ref、偏移、条数、正文UTF8字节及SHA读取，正文仍显示原JSONL。
没有Git专用Diff渲染、额外Approval命令或强制读完的批准策略。

Git审阅材料沿既有patch_batch审批映射和原diff_artifact字段，失败仍走原交互错误处理。
实际SDK多页读完后拒绝的测试在
`Git Review专项`，UI原交互回归仍为
[interactions](../../tests/product_ui/test_interactions.py)。组件不证明所有设备显示SLO或
默认Git执行能力；[完整设计](../changes/m09-r4-git-review.md)列出时序、部署和后续边界。
