---
doc_type: change-design
status: current
version: 1
code_revision: 829fb0dcbd03f87f0349fd76227b4f5e0912c442
owners:
  - product
modules:
  - mcp
  - trusted_actions
  - protocol
  - app_server
  - product_actions
  - product_config
  - product_runtime
  - product_ui
related_adrs:
  - docs/adr/0127-host-stdio-mcp-with-per-server-trust.md
  - docs/adr/0073-mcp-catalog-binding-and-sandbox.md
  - docs/adr/0093-kernel-owned-public-failure-contract.md
related_tests:
  - tests/mcp/test_runtime_actions.py
  - tests/trusted_actions/test_failure_policy_sources.py
  - tests/trusted_actions/test_mcp_error_result_runtime.py
  - tests/app_server/test_handshake_protocol_v2.py
  - tests/product_actions/test_mcp_product.py
  - tests/product_runtime/test_mcp_startup_handshake.py
  - tests/product_ui/test_controller_interactions.py
  - tests/product_ui/test_mcp_notice.py
  - tests/product_ui/test_tool_summary.py
supersedes: []
---

# MCP 端到端测试第二批修复

## 1. 文档摘要

第二批实现用户 2026-12-07 定下的拍板 1 和拍板 3（都选 A），对应 2026-12-06 端到端测试的问题 P2 和 P1 的后一半：

1. MCP Server 在结果里明确报告的错误（`isError`）交给模型，本轮继续；超时、断开、取消仍是结果未知、本轮停下。
   报错后原样重试同一调用要用户再批准一次（用户追加的决定“重新审批”）。
2. 读取工具目录时只跳过定义不合规的工具，同一 Server 的其他工具照常可用；输出 Schema 不合规的工具照常可用，
   Harnessix 不按它检查结果。跳过的工具只在会话里说明：状态栏提示，F1 列出原因（用户追加的决定“只在会话里说明”）。

决策见 [ADR 0127 第 3 版](../adr/0127-host-stdio-mcp-with-per-server-trust.md)；ADR 0073、ADR 0093 加了修订说明。

## 2. 需求背景

测试报告的问题，三个平台相同：

- **P2（用例 CAL-10）**：产品把所有 MCP 工具登记为 `IDEMPOTENT_WRITE`。Server 返回 `isError` 时，有副作用的工具
  走 `UncertainEffectError`，结论是 `unknown`，本轮以“结果无法确认”停下。Server 说的只是“参数不对”“文件不存在”，
  模型却没有机会改参数重试。
- **P1 后一半**：一个工具的定义没有通过检查，`_tool_snapshot` 抛出 `mcp_tool_schema_invalid`，整个目录失败，
  Server 记为没有启动。GitHub 官方 Server 有工具把输出 Schema 的根写成 `["object", "null"]`，而输出 Schema 按参数
  Schema 的规则检查（根必须是 object），46 个工具一个都用不了。

## 3. 设计目标与非目标

**目标：**

- Server 的普通报错不再中断本轮；与超时、断开的区分以 Server 是否给出错误结果为准。
- 错误结果和成功结果走同一套检查，不合规的正文不进模型、不进界面。
- 一个工具的问题只影响它自己，用户能看到是哪个工具、为什么。
- 新增的协议字段不影响旧客户端，持久数据格式不变。

**非目标：**

- 超时、断开、取消、结果太大仍是结果未知（拍板 1 的决定）；公开错误码不区分超时与断开。
- 大结果存成附件是拍板 2，在批次 3；按工具的会话审批（拍板 7）也在批次 3。
- `mcp list`、`doctor` 不启动 Server，不列出跳过的工具；`harnessix exec` 不报告跳过的工具（与没连上的 Server 一样）。
- 不改信任指纹、效果分类和审计记录格式。

## 4. 总体架构

| 层 | 变化 |
|---|---|
| MCP（`mcp/actions.py`） | `isError` 对任何效果类别都是 `failed`、`mcp_tool_error`，输出是 Server 的错误结果 |
| MCP（`mcp/runtime.py`、`startup.py`） | `_tool_snapshots` 逐个检查，不合规的记进 `McpSkippedTool`；`_checked_output_schema` 不合规时为 None；`_CatalogCapture` 带出跳过的工具与未采用输出 Schema 的工具；SDK 的输出检查报错归为 `mcp_result_schema_invalid`；关闭连接复用启动失败时的 `_close_client_and_target` |
| Trusted Actions（`public_outcomes.py`、`builtin_success.py`、`agent_gateway_output.py`） | 公开失败策略 v3：MCP 错误结果可公开正文；Gateway 让没有 Artifact 的失败也经过内联检查（`_skips_provider`、`_inline_output`）；英文公开消息 |
| 协议（`protocol/contracts.py`） | 新增 `SkippedMcpTool`；`InitializeResult.skipped_mcp_tools` |
| App Server（`handshake.py`、`server.py`） | `AgentProtocolServer(skipped_mcp_tools=…)` 原样写进握手结果 |
| 产品 Action（`mcp_composition.py`） | `ProductMcp.skipped`；跳过工具时记个数警告 |
| 产品配置（`mcp_status.py`） | 两个跳过原因的说明；`MCP_SESSION_NOTICE_HINT` |
| 产品运行时（`product_runtime/server.py`） | `_mcp_startup_notices` 取代 `_unavailable_mcp_servers`，同时给出跳过的工具 |
| 产品界面（`product_ui/*`） | 错误文字显示；`forget_failed_calls` 撤掉报错调用的“本会话允许”；状态栏与 F1 的跳过提示；`mcp list` 提示 |

## 5. 接口设计与数据结构

### MCP

- `McpSkippedTool(server_id, name, reason)`：`name` 是清理后的工具名（与模型看到的同一种写法，最长 128 字符）；
  `reason` 是 `mcp_tool_schema_invalid`（参数 Schema 没有通过安全检查）或 `mcp_tool_definition_invalid`（定义超过
  字节上限、Annotation 不合规或快照不满足合同）。没有加进 `harnessix.mcp.__all__`，产品经 `harnessix.mcp.runtime` 导入。
- `McpClientConnection.skipped_tools`：这次连接跳过的工具，按原名排序。
- 重名、分页、数量、模型名无法唯一仍是 `mcp_catalog_invalid`，整个目录拒绝。

### Trusted Actions

- `PUBLIC_FAILURE_POLICY_VERSION = "harnessix.public-action-failure/v3"`；`MCP_ERROR_RESULT_CODE = "mcp_tool_error"`。
- 可公开正文的 MCP 失败必须同时满足：来源 `mcp`、执行阶段、结论 `failed`、错误码 `mcp_tool_error`、没有 Artifact、
  正文是 `is_error` 为真的 `McpToolCallOutput`（`validate_mcp_error_output`）。其他组合按原规则只给码，不给正文。

### 协议

- `SkippedMcpTool`：`server_id`（1～64 字符）、`tool`（`^[A-Za-z][A-Za-z0-9_.-]{0,127}$`）、`reason`（1～128 字符）。
- `InitializeResult.skipped_mcp_tools`：线上字段名 `skippedMcpTools`，最多 256 项，默认空列表。
- `initialize-result-v2` 的 Schema 已重新生成，只有这一份变化。输入合同不变。

### 产品界面

- `approval_arguments_json(arguments)`：审批展示和“本会话允许”规则比对共用的参数文本。
- `ApprovalAutomation.forget_failed_calls(view)`：每条 `mcp_tool_error` 结果撤掉对应调用的放行规则，每条只撤一次。
- `ProductControllerState.skipped_mcp_tools`、`OpenedConnection.skipped_mcp_tools`。
- F1 帮助条目码 `mcp_tools_skipped` 只在界面上用，不是协议错误码。

## 6. 流程与数据流

1. **Server 报错**：
   - `McpClientConnection.call` 拿到 `isError` 的结果，限界、抹去秘密值后交给 `mcp/actions.py`。
   - 执行器返回 `failed`、`mcp_tool_error`，输出是错误结果，没有 Artifact，不进 Reconcile。
   - `normalize_failure_outcome` 核对来源与正文后保留正文。
   - Gateway 的 `terminal_result` 看到没有 Artifact 的失败，不经 Provider，走 `_project_inline_outcome`：限界投影、
     审计摘要核对、合同与秘密检查。不合规时改为 `action_failure_output_invalid`，去掉正文。
   - 工具结果进入会话，Turn 继续，模型看到错误内容。
   - 界面显示“失败：MCP 工具返回了错误：<第一段文字>”。
2. **报错后的重试**：
   - 下一次审批到来时，`auto_approve_pending` 先调用 `forget_failed_calls`，撤掉报错调用的“本会话允许”。
   - 模型原样重试，审批窗口照常弹出；用户再选“本会话允许”后，规则照常生效。
3. **跳过工具**：
   - 启动时 `_capture_catalog` 读完全部分页，先做整个目录的检查，再由 `_tool_snapshots` 逐个检查。
   - 不合规的工具进 `skipped`，其余进目录快照；输出 Schema 不合规的工具不采用输出 Schema，名字记进 `unchecked_outputs`。
   - `open_product_mcp` 汇总 `ProductMcp.skipped`；`_mcp_startup_notices` 转成协议对象交给 `AgentProtocolServer`。
   - 客户端握手后，状态栏写“MCP github 跳过 N 个工具（F1）”，F1 列出工具与原因。
4. **结果不合 Server 声明的格式**：
   - MCP SDK 按 Server 在 `tools/list` 里声明的输出 Schema 检查结构化结果，不合格时抛 `RuntimeError`，没有开关可关。
   - 工具声明了输出 Schema（不论 Harnessix 是否采用）时，这个报错归为 `mcp_result_schema_invalid`（结果未知）。
   - 只有没有声明输出 Schema 时，`RuntimeError` 才按连接断开处理。

## 7. 失败、恢复、取消与超时

- 只读与有副作用的工具一样：`isError` 都是 `failed`。超时、断开、取消、结果太大、结果不合格式仍是结果未知，不自动重放。
- 错误结果正文不合规（结构不对、太大、有秘密值）：只给 `action_failure_output_invalid`，本轮继续。
- 跳过的工具之后变得合规：目录摘要改变，下一次调用前的目录比较按 `mcp_tool_schema_changed` 拒绝，这个 Server 本次会话
  停用，重新打开 Harnessix 即可再用（ADR 0073 第 8 条，原有行为）。
- 重新连接：握手结果随新连接更新。

## 8. 持久化与数据流程

- 目录快照 `mcp-catalog-snapshot/v1` 格式不变，只含采用的工具，不记跳过的工具。
- 不改事件、会话库、审计库和客户端状态库的格式。错误结果和成功结果一样写进审计的 `output_sha256`。
- 跳过的工具只存在于服务进程的内存和握手结果里。
- “本会话允许”规则和撤销记录只在客户端内存里，会话结束即失效（原有行为）。

## 9. 安全与信任边界

- **部分副作用**：Server 可能做了一部分才报错，`failed` 少报这部分效果。缓解：错误内容交给模型与用户；原样重试
  要用户再批准；不自动重放。威胁模型已写明。
- **错误正文不可信**：与成功结果走同一条内联检查；进入模型 Context 的是不可信工具结果。界面只显示第一段文字，
  不可打印字符（换行、终端转义）换成空格并截短。
- **跳过的工具**：不进目录、不注册，模型看不到也调用不了。握手结果只带清理后的名字和固定错误码，不带 Server 的说明
  文字；后台日志只记个数。
- **输出 Schema**：Harnessix 不再按不合规的输出 Schema 校验；结构化结果仍受字节、深度、节点和秘密值限制。
- 信任模型、效果分类和审批语义不变。

## 10. 可观测与错误分类

- 公开错误码 `mcp_tool_error` 的含义从“只读工具返回错误”变为“Server 明确报告了错误，错误内容已交给模型”。
- `uncertain_external_effect` 不再包括 Server 返回错误。
- 跳过原因：`mcp_tool_schema_invalid`（语义从“整个 Server 没有启用”改为“这个工具被跳过”）、新增 `mcp_tool_definition_invalid`。
- 后台日志新增一条警告 `mcp tools skipped: server=<名称> count=<个数>`。

## 11. 部署、兼容与回退

- **协议**：新增的是可选输出字段，符合协议 §22.4 第 1 条；旧客户端忽略，新客户端连旧服务端时取空元组。
- **公开失败策略**：版本从 v2 升到 v3。治理证据测试读取的是冻结的 09-27 证据包，不受影响。
- **回退**：拍板 1 与拍板 3 互不依赖，可以分别回退。回退拍板 1：`isError` 恢复为结果未知；回退拍板 3：一个工具不合规
  时整个 Server 不启用。
- **平台**：三个平台行为相同。

## 12. 风险与取舍

- **报错前的部分效果**：见第 9 节。这是拍板 1 的取舍，换来普通报错不中断本轮。
- **重新审批的打扰**：只在报错后原样重试时多问一次；参数不同的调用本来就要审批。
- **对模型隐藏的工具**：跳过的工具模型看不到，可能绕路完成任务；用户在会话开头能看到提示。
- **不再按输出 Schema 校验**：只影响 Schema 本身不合规的工具；SDK 仍按 Server 的声明检查。

## 13. 验证

- 单元与集成测试：
  - 写工具 `isError` 为 `failed`、正文与审计摘要一致；
  - 公开失败策略 9 种组合只保留合规的 MCP 错误结果；
  - 经真实 Gateway 与 Agent 运行时，只读与写工具报错后 Turn 都完成，不合规正文只给码；
  - 报错后原样重试要再批准（变异检查：去掉撤销时测试失败）；
  - 坏工具被跳过、其余可调用；SDK 的输出检查报错归为结果不合格式（变异检查：去掉 `unchecked_outputs` 时测试失败）；
  - 跳过的工具变得合规会改变目录；
  - 握手、状态栏、F1、`mcp list`、`doctor` 的提示。
- 门禁：lint、mypy、可读性、注释、只紧不松检查、Spec。
- 三平台真实终端复测（CAL-10、重试审批、GitHub Server 等）结果写进测试报告。

## 14. 源码与测试映射

| 源码 | 测试 |
|---|---|
| [`mcp/actions.py`](../../src/harnessix/mcp/actions.py)、[`mcp/runtime.py`](../../src/harnessix/mcp/runtime.py)、[`mcp/startup.py`](../../src/harnessix/mcp/startup.py) | `tests/mcp/test_runtime_actions.py` |
| [`trusted_actions/public_outcomes.py`](../../src/harnessix/trusted_actions/public_outcomes.py)、[`trusted_actions/builtin_success.py`](../../src/harnessix/trusted_actions/builtin_success.py) | `tests/trusted_actions/test_failure_policy_sources.py` |
| [`trusted_actions/agent_gateway_output.py`](../../src/harnessix/trusted_actions/agent_gateway_output.py) | `tests/trusted_actions/test_mcp_error_result_runtime.py` |
| [`protocol/contracts.py`](../../src/harnessix/protocol/contracts.py)、[`app_server/handshake.py`](../../src/harnessix/app_server/handshake.py)、[`app_server/server.py`](../../src/harnessix/app_server/server.py) | `tests/app_server/test_handshake_protocol_v2.py` |
| [`product_actions/mcp_composition.py`](../../src/harnessix/product_actions/mcp_composition.py)、[`product_config/mcp_status.py`](../../src/harnessix/product_config/mcp_status.py)、[`product_ui/mcp_cli.py`](../../src/harnessix/product_ui/mcp_cli.py) | `tests/product_actions/test_mcp_product.py` |
| [`product_runtime/server.py`](../../src/harnessix/product_runtime/server.py) | `tests/product_runtime/test_mcp_startup_handshake.py` |
| [`product_ui/approval_automation.py`](../../src/harnessix/product_ui/approval_automation.py)、[`product_ui/interactions.py`](../../src/harnessix/product_ui/interactions.py) | `tests/product_ui/test_controller_interactions.py` |
| [`product_ui/tool_summary.py`](../../src/harnessix/product_ui/tool_summary.py) | `tests/product_ui/test_tool_summary.py` |
| [`product_ui/mcp_notice.py`](../../src/harnessix/product_ui/mcp_notice.py)、[`product_ui/thread_selection.py`](../../src/harnessix/product_ui/thread_selection.py)、[`product_ui/controller.py`](../../src/harnessix/product_ui/controller.py) | `tests/product_ui/test_mcp_notice.py` |
