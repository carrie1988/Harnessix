---
doc_type: change-design
status: current
version: 1
code_revision: 16e33e60f03f48d19be841b90d5e4495fce5919f
owners:
  - product
modules:
  - mcp
  - protocol
  - app_server
  - product_actions
  - product_config
  - product_runtime
  - product_ui
related_adrs:
  - docs/adr/0127-host-stdio-mcp-with-per-server-trust.md
related_tests:
  - tests/mcp/test_schema.py
  - tests/app_server/test_handshake_protocol_v2.py
  - tests/product_actions/test_mcp_product.py
  - tests/product_runtime/test_mcp_startup_handshake.py
  - tests/product_runtime/test_startup_termination.py
  - tests/product_ui/test_app_interactions.py
  - tests/product_ui/test_activity_indicator.py
  - tests/product_ui/test_tool_summary.py
  - tests/product_ui/test_rendering.py
  - tests/product_ui/test_mcp_notice.py
supersedes: []
---

# MCP 端到端测试第一批修复

## 1. 文档摘要

2026-12-06 在 macOS、Linux、Windows 三个平台上，用真实的第三方 MCP Server 做了一轮只记录不修的端到端测试
（官方 filesystem、git、memory、everything 等）。这份设计覆盖第一批修复：测试发现的直接缺陷，加上用户拍板的
第 4 项（Server 继承代理变量）和第 5 项（启动期限 120 秒）。

改动分六组，三个平台的表现相同：

1. Schema 检查不再误杀名叫 `pattern` 的参数，并补上三处检查遗漏。
2. 启动时先画出界面再连接，弹窗打开时 `Ctrl+Q` 也能退出。
3. 启动时没连上的 MCP Server 经握手结果告诉终端界面，状态栏提示，按 F1 看原因。
4. 工具失败、结果未知时，界面说清楚原因和该做什么，不再统一写“详细事实请查询审计记录”。
5. Server 进程按 ADR 0127 继承语言、临时目录和代理变量；启动期限从 30 秒放宽到 120 秒。
6. 锁定的 MCP SDK 升到 2.3.0，和用户实际装到的版本一致。

决策见 [ADR 0127 第 2 版](../adr/0127-host-stdio-mcp-with-per-server-trust.md)。

## 2. 需求背景

测试报告的问题编号（P、SEC），三个平台相同：

- **P1**：官方 filesystem Server 的 `search_files` 有个参数叫 `pattern`。Schema 检查把键名 `pattern` 一律当作
  关键字拒绝，结果整个 Server 的 16 个工具都不出现，界面上也没有任何提示。
- **P4**：Agent Server 要先逐个启动已信任的 MCP Server，这段时间终端一片空白。一个 25 秒才就绪的 Server 让终端
  空白了近 30 秒，看起来像卡死。
- **P6**：弹窗（审批、提问）打开时按 `Ctrl+Q` 没反应，快捷键栏却仍显示“^q 退出”。
- **P7、P12**：Trusted Action 失败时，凡是没有登记说明的公开错误码，界面都只显示“Trusted Action未成功；详细事实请
  查询审计记录”，而用户手里没有可查的审计记录。所有 MCP 工具都登记为 `IDEMPOTENT_WRITE`，所以超时、断线、
  isError、结果太大、结果格式不对都会落到 `uncertain_external_effect`，用户看到的仍是这句话。
- **P14**：用户按 `uv tool install` 装到的是 mcp 2.3.0，而 `uv.lock` 和 CI 用的是 2.2.0。
- **SEC-01**：ADR 0127 第 3 条写明 Server 继承语言与临时目录变量，但 SDK 在 macOS 和 Linux 上只传 HOME、LOGNAME、
  PATH、SHELL、TERM、USER。
- **启动失败没有提示**：ADR 0127 第 5 条把它“留待后续”。失败只写进后台日志，`doctor` 却对已信任的 Server 说
  “会话启动时运行”，像是在说它一定能启动。
- **拍板 4、5**（用户 2026-12-06 均选 A）：
  - 第 4 项：需要代理才能下载包或访问外网的 Server 拿不到代理变量。
  - 第 5 项：首次运行要下载包的 Server 启动用了 33.5 秒（Windows）和 44.5 秒（Linux），超过 30 秒期限，第一次
    启动必然失败。

## 3. 设计目标与非目标

**目标：**

- 合规的第三方 Server 能完整接入。
- 启动、失败和结果未知时，用户都能看到发生了什么、该做什么。
- Schema 检查不因修 P1 而变松。
- 新增的协议字段不影响旧客户端。

**非目标：**

- 拍板 1、2、3、6、7（isError 交给模型、大结果归档、按工具隔离、配置兼容、按工具的会话审批）在后续批次实现。
- 拍板 9 的远端 MCP（Streamable HTTP 和 OAuth）另开分支，ADR 0208。
- 拍板 8 决定 `exec` 维持现状。
- 公开错误码是否区分“超时”和“断线”，用户没有答复，本批不改。
- 不改审批语义、信任指纹的算法、效果分类和审计记录。

## 4. 总体架构

| 层 | 变化 |
|---|---|
| MCP（`mcp/schema.py`） | 名字表（`properties`、`$defs` 等）的键不按关键字检查；外部 `$dynamicRef` 与 `$ref` 一样拒绝；`$schema` 在每一层都只接受 2020-12；校验时用空资源表，不读取外部地址 |
| 协议（`protocol/contracts.py`） | 新增 `UnavailableMcpServer`；`InitializeResult` 新增可选字段 `unavailable_mcp_servers` |
| App Server（`handshake.py`、`server.py`） | `AgentProtocolServer(unavailable_mcp_servers=…)` 原样写进握手结果；计算方法表提成 `_connection_methods` |
| 产品 Action（`mcp_composition.py`） | 启动期限 `_STARTUP_TIMEOUT_SECONDS = 120.0` |
| 产品配置（`mcp_config.py`、`mcp_status.py`） | 继承变量白名单加上代理变量；代理变量里含 `@` 的值当作秘密；新增启动阶段错误码的说明；新增启动提示语 `mcp_startup_line`；doctor 措辞修改 |
| 产品运行时（`product_runtime/server.py`、`cli.py`、`startup_termination.py`） | `_unavailable_mcp_servers` 把 `ProductMcp.failures` 交给协议 Server；启动期间收到 SIGTERM 时先取消启动、结束已启动的 MCP Server 再退出，开始服务前恢复默认处理 |
| 产品界面（`product_ui/*`） | 后台启动 Controller（`controller_startup.py`）；启动期间显示在等什么、等了多久；`Ctrl+Q` 设为优先绑定；新增 `mcp_notice.py`（状态栏一段和 F1 条目）；`tool_summary.py` 为每个公开失败码给出说明，结果未知时有兜底说明；`mcp trust` 找不到名字时列出现有的 Server |

## 5. 接口设计与数据结构

### 协议

- `UnavailableMcpServer`：`server_id`（1～64 字符）、`reason`（稳定错误码，1～128 字符）。
- `InitializeResult.unavailable_mcp_servers`：线上字段名 `unavailableMcpServers`，最多 64 项，默认空列表。
- `initialize-result-v2` 的 Schema 已重新生成。输入合同不变。

### App Server

- `AgentProtocolServer(service, *, limits=None, unavailable_mcp_servers=())`。
- `prepare_initialization(..., unavailable_mcp_servers=())`。

### 产品配置

- 继承变量：
  - `LANG`、`LANGUAGE`、`LC_ALL`、`LC_CTYPE`、`TMPDIR`。
  - `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY` 及其小写形式。
  - 配置 `env` 里的同名变量优先。
- 继承的变量不进信任指纹。
- 带 `user:pass@` 的代理值加入该 Server 的秘密集合，日志和界面里会被遮盖。

### 产品界面

- `ProductConnection.initialized` 保存这一代连接的握手结果。
- `_open_threads` 返回 `OpenedConnection`（`TypedDict`），键名就是 Controller 快照字段名。
- `ProductControllerState.unavailable_mcp_servers` 每次（重新）连接时更新。
- 新增的 F1 帮助条目码 `mcp_server_unavailable` 只在界面上用，不是协议错误码。

## 6. 流程与数据流

1. 用户启动 `harnessix code`：
   - 启动入口按已信任的 Server 算出启动提示语，随 `StartRequest` 交给界面。
   - 界面先画出来，再在后台 Worker 里启动 Controller。
   - 运行指示显示“正在启动 N 个 MCP Server（…） · 已等待 X 秒”。
2. Agent Server 启动：
   - `open_product_mcp` 逐个启动 Server，每个最多 120 秒。
   - 失败的 Server 记进 `ProductMcp.failures`，内容是名称和错误码。
   - 会话照常启动，只是没有失败 Server 的工具。
3. 协议 Server 构造时拿到失败列表，最多 64 项；客户端握手时，列表写进 `InitializeResult`。
4. 客户端读到握手结果：
   - 存进 `ProductConnection.initialized`。
   - `_open_threads` 取出列表，Controller 整体发布。
   - 状态栏一个 Server 时写名字，多个时写个数。
   - 按 F1 时，先说明当前错误或失败的 Turn；都没有时说明没连上的 MCP Server；再没有时显示使用说明。
5. 工具调用失败或结果未知：`tool_result_text` 按公开错误码给出固定说明；没有登记的码，只要结果未知（`unknown`），
   就提示“可能已经执行，Harnessix 不会自动重做，请自己核对”。

## 7. 失败、恢复、取消与超时

- **启动超时**：
  - 单个 Server 120 秒没完成启动，记为 `mcp_startup_timeout`，不影响其他 Server 和会话。
  - 客户端没有启动期限，所以放宽到 120 秒不会让客户端先超时。
- **启动期间退出**：
  - `Ctrl+Q` 先取消后台启动并等它收尾，再关闭 Controller。
  - Agent Server 在启动途中不读输入，客户端等 10 秒后终止它。
  - 实测退出码 0，用时约 11 秒（LIF-09Q）。
  - 卡在启动里、不读输入的 Server：MCP SDK 在 POSIX 上把它放在独立的进程会话里，此前 SIGTERM 直接结束
    Agent Server，这个 Server 会一直留着（LIF-09H）。现在 Agent Server 在启动期间收到 SIGTERM 时先取消启动，
    SDK 结束已启动的 Server，再按 SIGTERM 退出，退出状态不变；开始服务后恢复默认处理。
    Windows 上 SDK 用 Job Object，Agent Server 结束时 Server 随之结束。
- **弹窗期间退出**：`Ctrl+Q` 直接退出，待审批的操作不会执行（原有行为，已补测试）。
- **结果未知**：
  - 原有语义不变：不自动重试，不把未知当作失败。
  - 界面提示用户到对应服务核对效果。
- **重新连接**：握手结果随新连接更新，修好 Server 重启后提示消失。

## 8. 持久化与数据流程

- 不新增持久化数据。
- 不改事件、会话库和客户端状态库的格式。
- 失败列表只存在于服务进程的内存和握手结果里，每次连接重新取。
- 信任文件和指纹算法不变；继承的变量不进指纹，所以升级后已信任的 Server 不需要重新信任。

## 9. 安全与信任边界

- **Schema 检查**：只放宽了名字表的键这一处，名字表的值仍按 Schema 检查。同时堵上三处可以绕过关键字检查的写法：
  - 外部 `$dynamicRef`；
  - 子 Schema 声明旧方言；
  - 校验时读取外部资源。
- 对抗复查给出的绕过样例全部被拒绝。差分模糊测试跑了约 59 万份 Schema、140 万次校验，没有发现正则被执行或外部
  资源被读取。
- **环境变量**：只多传白名单里的变量，模型 Key 等其他变量仍不传。代理里的凭据当作秘密遮盖。
  [SECURITY.md](../../SECURITY.md) 写明 Server 能看到代理设置。
- **握手和界面**：只给出 Server 名称和固定错误码，不转发 Server 的输出。
- 审批、效果分类、信任模型都不变。

## 10. 可观测与错误分类

- 每个公开 MCP 失败码都有中文说明，由测试 `test_every_public_mcp_failure_is_explained` 保证。
- 新增启动阶段错误码的说明：
  - `mcp_startup_timeout`
  - `mcp_connection_failed`
  - `mcp_catalog_invalid`
  - `mcp_tool_schema_invalid`
  - `mcp_startup_cancelled`
  - `mcp_process_cleanup_failed`
- 不认识的码原样显示，不隐藏。
- 本批不新增公开错误码，后台日志不变。

## 11. 部署、兼容与回退

- **协议**：新增的是可选输出字段，符合协议 §22.4 第 1 条。
  - 旧客户端经 `validate_server_output` 忽略它。
  - 新客户端连旧服务端时读不到这个字段，取空元组。
- **依赖**：版本范围 `mcp>=2.2,<3` 不变，只更新锁文件、SBOM 和许可证据。
- **回退**：每组改动是独立提交，可以单独回退。
  - 回退启动失败提示：握手不再带这个字段，界面不再提示。
  - 回退 120 秒：恢复 30 秒。
- **平台**：三个平台行为相同。Windows 上的 Git 只读 Lease 收敛提成 `_reconcile_windows_git_reads`，行为不变。

## 12. 风险与取舍

- **继承代理变量**：Server 能看到代理地址（含凭据时也能看到凭据）。这是用户拍板 4 的取舍，换来需要代理的 Server
  能用；凭据在 Harnessix 自己的日志和界面里遮盖。
- **120 秒期限**：Server 真的卡死时，会话最多多等 90 秒才开始。启动期间界面显示等待时间，可以按 `Ctrl+Q` 退出。
- **状态栏变长**：只在有 Server 没启动时出现；多个 Server 时只写个数。
- **Schema 检查改动最敏感**：已经过独立复查和模糊测试，见第 9 节。
- **启动期间的 SIGTERM**：只在启动阶段改为先收尾。客户端发 SIGTERM 后再等 5 秒才强制结束，SDK 清理一个卡住的
  Server 最多约 4 秒；同时有多个卡住的 Server 时可能来不及，被强制结束后仍会留下来。

## 13. 验证

- 每组改动都有对应测试。在 `16e33e60` 上，新增用例因功能缺失而失败。
- macOS 上全量测试通过，只有三项在没改动的 main 上同样失败的环境相关用例：
  - `test_endpoint_probe`（2 项）
  - `test_provider_proxy`
- 门禁全部通过：lint、mypy、可读性、注释、文档、只紧不松检查、许可证、SBOM。
- 真实终端复测：macOS 上 UX-02、LIF-03、LIF-09Q 通过；LIF-09H（卡在启动里的 Server）修复前残留，修复后见三平台复测。三个平台用 main 构建的 wheel 全量复测，结果写进测试报告后
  再合入。

## 14. 源码与测试映射

| 源码 | 测试 |
|---|---|
| [`mcp/schema.py`](../../src/harnessix/mcp/schema.py) | `tests/mcp/test_schema.py` |
| [`protocol/contracts.py`](../../src/harnessix/protocol/contracts.py)、[`app_server/handshake.py`](../../src/harnessix/app_server/handshake.py)、[`app_server/server.py`](../../src/harnessix/app_server/server.py) | `tests/app_server/test_handshake_protocol_v2.py` |
| [`product_actions/mcp_composition.py`](../../src/harnessix/product_actions/mcp_composition.py)、[`product_config/mcp_config.py`](../../src/harnessix/product_config/mcp_config.py)、[`product_config/mcp_status.py`](../../src/harnessix/product_config/mcp_status.py) | `tests/product_actions/test_mcp_product.py` |
| [`product_runtime/server.py`](../../src/harnessix/product_runtime/server.py) | `tests/product_runtime/test_mcp_startup_handshake.py` |
| [`product_runtime/startup_termination.py`](../../src/harnessix/product_runtime/startup_termination.py)、[`product_runtime/cli.py`](../../src/harnessix/product_runtime/cli.py) | `tests/product_runtime/test_startup_termination.py` |
| [`product_ui/app.py`](../../src/harnessix/product_ui/app.py)、[`product_ui/controller_startup.py`](../../src/harnessix/product_ui/controller_startup.py)、[`product_ui/activity_indicator.py`](../../src/harnessix/product_ui/activity_indicator.py) | `tests/product_ui/test_app_interactions.py`、`tests/product_ui/test_activity_indicator.py` |
| [`product_ui/tool_summary.py`](../../src/harnessix/product_ui/tool_summary.py)、[`product_ui/rendering.py`](../../src/harnessix/product_ui/rendering.py)、[`product_ui/error_help.py`](../../src/harnessix/product_ui/error_help.py) | `tests/product_ui/test_tool_summary.py`、`tests/product_ui/test_rendering.py` |
| [`product_ui/mcp_notice.py`](../../src/harnessix/product_ui/mcp_notice.py)、[`product_ui/session.py`](../../src/harnessix/product_ui/session.py)、[`product_ui/thread_selection.py`](../../src/harnessix/product_ui/thread_selection.py)、[`product_ui/controller.py`](../../src/harnessix/product_ui/controller.py) | `tests/product_ui/test_mcp_notice.py` |
| [`product_ui/mcp_cli.py`](../../src/harnessix/product_ui/mcp_cli.py) | `tests/product_actions/test_mcp_product.py` |
