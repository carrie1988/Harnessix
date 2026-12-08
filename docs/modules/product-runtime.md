---
doc_type: module-design
status: current
version: 8
code_revision: 8cfb478719fdf2cd4af472aa62620796eaa12d0e
owners:
  - core
modules:
  - product_runtime
related_adrs:
  - docs/adr/0210-skill-tools-run-in-the-direct-tier.md
  - docs/adr/0209-mcp-tools-load-on-demand.md
  - docs/adr/0207-tools-enter-the-kernel-through-one-gateway.md
  - docs/adr/0203-product-config-splits-into-four-packages.md
  - docs/adr/0201-provider-kinds-are-registered-only-in-the-models-package.md
  - docs/adr/0202-kernel-facade-delegates-to-lifecycle-collaborators.md
  - docs/adr/0075-provider-profile-secret-and-safe-fallback.md
  - docs/adr/0079-preflight-and-native-read-port.md
  - docs/adr/0134-default-working-habits-and-thin-eval-template.md
  - docs/adr/0135-command-ledger-step-notices.md
  - docs/adr/0180-unattended-runs-tell-the-model-their-limits-at-the-start.md
  - docs/adr/0200-beta-drops-old-data-compatibility.md
related_tests:
  - tests/product_runtime/test_mcp_deferral.py
  - tests/product_runtime/test_server_and_cli.py
  - tests/product_runtime/test_preflight.py
  - tests/product_runtime/test_preflight_sandbox.py
  - tests/product_runtime/test_runtime.py
  - tests/product_config/test_provider_credentials.py
  - tests/product_runtime/test_provider_kind_extension.py
  - tests/product_runtime/test_provider_proxy.py
  - tests/product_runtime/test_retry_limit.py
  - tests/product_runtime/test_service_failure_retries.py
  - tests/product_runtime/test_publication_scope.py
  - tests/product_runtime/test_agent_context.py
  - tests/product_runtime/test_coding_workflow_instructions.py
  - tests/product_runtime/test_coding_tool_view.py
  - tests/product_runtime/test_generic_execution_context.py
  - tests/product_runtime/test_working_habits.py
  - tests/product_runtime/test_command_ledger.py
  - tests/product_runtime/test_model_identity.py
  - tests/product_runtime/test_wrap_up_stops_work.py
  - tests/product_runtime/test_session_baseline_wiring.py
  - tests/product_runtime/test_planning_workflow.py
  - tests/product_runtime/test_literal_thinking_config.py
  - tests/product_runtime/test_parent_closure_product_sdk.py
  - tests/product_runtime/test_patch_review_budget.py
  - tests/product_runtime/test_product_rollback_sdk.py
  - tests/product_runtime/test_profile_argument_feedback_sdk.py
  - tests/product_runtime/test_protocol_publication_cli.py
  - tests/product_runtime/test_query_publication_root.py
  - tests/governance/test_vocabulary_layer.py
  - tests/governance/test_provider_kind_registry.py
supersedes: []
---

# Product Runtime模块设计

> **来源说明**：本包由`harnessix.product_config`按职责拆出
> （[ADR 0203](../adr/0203-product-config-splits-into-four-packages.md)，
> [变更设计](../changes/refactor-product-config-split.md)）。第1～12节按拆包后的包边界编写；第13节的专题设计与
> 第14节的增量记录原样移自[Product Config模块设计](product-config.md)，只调整了标题层级，描述的行为没有变化。
> 拆包前名为`runtime`的模块在本包里改名为`provider_bundle.py`。测试仍在`tests/product_config/`目录下。

## 1. 模块摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/product_runtime`](../../src/harnessix/product_runtime/) |
| 职责 | 产品运行时的组合根：做启动前检查与`doctor`；核验Profile选择、解析Environment Secret、装配Provider与安全Fallback；装配Agent的共享指令、动态Context与压缩阈值；决定编码阶段向模型公开哪些工具、补发命令账本说明、处理收尾；按固定顺序建立并关闭Session、Provider、工具、Action与Agent Runtime，在全部就绪之后切换活动配置指针并开放stdio协议 |
| 非职责 | 不定义配置合同、不读写配置文件与配置库的表结构（见[Product Config](product-config.md)）；不实现状态目录的锁、密钥、备份与恢复（见[Product State](product-state.md)）；不装配或执行Action（见[Product Actions](product-actions.md)）；不执行Agent Loop（见[Agent](agent.md)）；不实现协议与应用服务（见[App Server](app-server.md)、[Protocol](protocol.md)）；不实现终端界面（见[Product UI](product-ui.md)） |
| 使用者 | 根命令行`harnessix config`与`harnessix agent-server`（[`cli.py`](../../src/harnessix/product_runtime/cli.py)）、`exec_cli`、`product_ui`（`doctor`与启动前预检、收尾文案、Windows Git检测；服务端由它以子进程方式启动）、评测集成 |
| 依赖 | 在四个产品包的最上层，可以导入`product_actions`、`product_state`与`product_config`，这三个包都不导入本包；其余是`agent`、`app_server`、`protocol`、`models`、`context`、`session`、`artifacts`、`tools`、`secrets`、`sandbox`、`processes`、`delivery`、`thread`、`workspace`与`domain` |
| 持久化 | 本包不定义表结构；它打开配置库、Session库、Artifact库与协议请求库，并在启动末端以比较并交换的方式切换活动配置指针 |
| 公共导出 | 包根导出`ProductPreflightRequest`与`run_product_preflight`（自ADR 0203起，原由`harnessix.product_config`导出）；其余入口从具体模块导入 |

## 2. 需求背景

配置、状态目录、Action与内核各自成立之后，还需要有一处代码决定“按什么顺序把它们接起来、哪一步失败就不开放
协议”。这段组合根代码原先与配置合同放在同一个`product_config`包里，使配置包反过来依赖内核、协议、会话与
扩展等十多个包。拆出之后，配置包回到最底层，本包成为四个产品包里唯一向上接内核与协议的一层。

本包回答的问题：

1. 启动之前怎样只读地判断“现在能不能启动”，并给出稳定的原因与修复动作；
2. 本次进程用哪个Provider、哪个模型、哪条回退链，API Key怎样不进入配置、会话与错误正文而交给SDK；
3. Provider失败之后什么时候可以换下一个候选，什么时候换了会造成重复输出或重复计费；
4. 模型每一步看到的指令、动态Context与工具目录由谁决定；
5. 启动失败时怎样保证没有发布活动配置、没有开放一个内部未就绪的stdio服务。

## 3. 设计目标与非目标

目标：

1. **预检只读**：`run_product_preflight`不修改配置、不创建状态、不发送模型请求；预期的失败转为稳定的检查项；
2. **报告不是票据**：预检通过之后，启动仍然重新加载配置、核对摘要、解析路径并构造组件；
3. **Provider全有或全无**：任一候选构造失败时，已构造的候选全部关闭后抛出原错误；
4. **安全Fallback**：只有当前候选零响应暴露、失败可重试、切换决策已写入审计链，才改用下一个候选；
5. **启动末端激活**：全部组件进入托管生命周期之后才比较并交换活动指针、开放stdio；
6. **同一份Context装配**：产品与正式评测共用`build_product_agent_context`，没有评测专用的提示词；
7. **错误脱敏**：稳定错误不含底层异常、路径、环境值与Secret；命令行的意外错误统一脱敏。

非目标：不热加载配置、不在运行中替换Provider；不为失败的Provider流做协议续传；不在响应或工具调用已经暴露之后
透明切换；不做在线的模型存在性与价格探测（`doctor --probe-model`的显式探测在`product_config.endpoint_probe`）。

## 4. 模块上下文与架构

```mermaid
flowchart TB
    CLI["cli config / agent-server"] --> Server["server run_product_stdio"]
    CLI --> Bundle["provider_bundle 选择、诊断、Provider与Fallback"]
    UI["product_ui / exec_cli"] --> Preflight["preflight run_product_preflight"]
    UI --> View
    Server --> Preflight
    Server --> Bundle
    Server --> Context["agent_context / context_budget / model_identity / working_habits"]
    Server --> View["coding_tool_view / command_ledger / wrap_up"]
    Server --> Actions["product_actions Action运行时"]
    Server --> State["product_state Owner、密钥、旧数据预检"]
    Server --> Config["product_config 合同、Codec、Store"]
    Preflight --> Actions
    Preflight --> State
    Preflight --> Config
    Bundle --> Config
    Server --> Kernel["agent / app_server / protocol / session / tools"]
    Bundle --> Models["models Provider适配器"]
```

**图示说明：** 箭头是调用或导入方向。`server.py`是组合根，其余模块各管一段装配策略，互相之间不调用。预检与服务端
都向下使用另外三个产品包；`provider_bundle`只在合法的配置快照上工作，把显式的API Key交给模型适配器，适配器
不自行选择Secret来源。

| 模块 | 职责 |
|---|---|
| [`cli.py`](../../src/harnessix/product_runtime/cli.py) | `config_main`与`agent_server_main`：解析参数、调用应用服务、统一输出与错误脱敏，不承载领域规则 |
| [`server.py`](../../src/harnessix/product_runtime/server.py) | `run_product_stdio`：预检、路径隔离、持锁、装配全部组件、切换活动指针并运行stdio |
| [`preflight/`](../../src/harnessix/product_runtime/preflight/__init__.py) | 启动前检查与`doctor`：[`runner.py`](../../src/harnessix/product_runtime/preflight/runner.py)编排，[`configuration.py`](../../src/harnessix/product_runtime/preflight/configuration.py)、[`actions.py`](../../src/harnessix/product_runtime/preflight/actions.py)、[`environment.py`](../../src/harnessix/product_runtime/preflight/environment.py)、[`state_format.py`](../../src/harnessix/product_runtime/preflight/state_format.py)、[`state_privacy.py`](../../src/harnessix/product_runtime/preflight/state_privacy.py)各查一类事实，[`support.py`](../../src/harnessix/product_runtime/preflight/support.py)提供耗时记录与路径脱敏 |
| [`provider_bundle.py`](../../src/harnessix/product_runtime/provider_bundle.py) | `select_profile`、`diagnose_configuration`、`environment_secret_provider`、`build_provider_bundle`与`SafeFallbackProvider` |
| [`agent_context.py`](../../src/harnessix/product_runtime/agent_context.py)、[`context_budget.py`](../../src/harnessix/product_runtime/context_budget.py) | 共享指令、动态Context来源与持久压缩策略；Context输入上限与压缩阈值换算 |
| [`model_identity.py`](../../src/harnessix/product_runtime/model_identity.py)、[`working_habits.py`](../../src/harnessix/product_runtime/working_habits.py) | 按配置告诉模型它是谁；默认工作习惯片段 |
| [`coding_tool_view.py`](../../src/harnessix/product_runtime/coding_tool_view.py)、[`command_ledger.py`](../../src/harnessix/product_runtime/command_ledger.py)、[`wrap_up.py`](../../src/harnessix/product_runtime/wrap_up.py) | 编码阶段的工具视图；从持久工具事实推导的命令账本说明；用户要求收尾之后不再提供工具 |

## 5. 核心流程与时序

### 5.1 启动

```mermaid
sequenceDiagram
    participant C as cli agent-server
    participant S as server
    participant P as preflight
    participant St as product_state
    participant B as provider_bundle
    participant A as product_actions
    participant IO as stdio协议
    C->>S: run_product_stdio(config_path, workspace, state_directory, ...)
    S->>P: run_product_preflight(request)
    P-->>S: 报告（未就绪时启动失败）
    S->>S: 严格重载配置并核对摘要，选择Profile，核对路径隔离
    S->>B: diagnose_configuration（离线）
    S->>St: 独占状态目录，要求没有未决恢复，检查旧数据
    S->>St: 打开Session密钥Binding并认证Session库
    S->>B: build_provider_bundle
    S->>A: open_default_product_action_runtime（结算在途Route）
    S->>S: 进入Agent Runtime，比较并交换两个活动配置指针
    S->>IO: 运行stdio，直到EOF、关闭或失败
```

`run_product_stdio`的每一层都是上下文管理器，退出时按相反顺序关闭，最后释放状态目录Owner。完整步骤与每一步的
约束见第13节“产品启动事务”。

### 5.2 启动失败与Provider回退

```mermaid
sequenceDiagram
    participant S as server
    participant B as SafeFallbackProvider
    participant D as 配置库审计链
    participant M as 候选Provider
    Note over S: 启动阶段任一步失败
    S--xS: KernelError；已创建的组件按相反顺序关闭，活动指针不变，stdio没有开放
    Note over B: 运行中一次模型请求
    B->>M: 第一个候选
    M--xB: 可重试的传输、限流或服务端错误
    alt 此前只产生过尝试与用量事件
        B->>D: 写入切换决策
        alt 写入成功
            B->>M: 下一个候选（新的完整请求）
        else 写入失败
            B--xS: 原样交出失败，不切换
        end
    else 已有响应内容到达调用方
        B--xS: 原样交出失败，不切换
    end
```

启动第1步保存的配置快照（`loaded`事件）可能已经持久化，但活动指针只在全部组件就绪之后切换；调用方给出的期望
指针与库中不符时启动失败，不覆盖别人刚激活的配置。

## 6. 接口、合同与数据结构

| 入口 | 调用者 | 合同要点 |
|---|---|---|
| `run_product_preflight(request)` | `product_ui`、`server` | 返回不可变的`ProductPreflightReport`，`report_sha256`绑定其余字段；`ready`当且仅当配置诊断就绪且全部必需检查通过 |
| `run_product_stdio(...)` | `cli.agent_server_main`、测试宿主 | 任一步失败都以`KernelError`结束，此时没有开放stdio；同一状态目录只允许一个进程 |
| `select_profile(snapshot, profile_id)` | 命令行、`server`、预检 | 返回带摘要的`ProfileSelection`；未知Profile为`product_profile_not_found` |
| `diagnose_configuration(snapshot, selection, secrets)` | `config diagnose`、`server`、预检 | 离线检查能力、依赖、Secret版本与API Key格式，不发送模型请求 |
| `build_provider_bundle(snapshot, selection, secrets, audit)` | `server`、评测集成 | 返回拥有全部候选的`SafeFallbackProvider`；`audit`为`None`时永不切换 |
| `build_product_agent_context(...)` | `server`、评测集成 | 返回`ProductAgentContext`（Context Engine与压缩策略） |
| `config_main`、`agent_server_main` | `harnessix/cli.py` | 稳定错误写stderr并以2退出；`config diagnose`的JSON在管道里只写ASCII |

预检请求`ProductPreflightRequest`定义在[`preflight/runner.py`](../../src/harnessix/product_runtime/preflight/runner.py)；
报告与检查项的合同`ProductPreflightReport`、`ProductPreflightCheck`，以及配置快照、Profile选择、诊断报告与
Fallback决策的合同都在`harnessix.product_config`，Schema由`scripts/generate_specs.py`生成到`spec/`并冻结。本包不新增
持久格式。

## 7. 失败、恢复、取消与超时

| 场景 | 错误码 | 处理 |
|---|---|---|
| 预检未就绪 | 报告里的稳定检查码与修复动作 | 不创建状态、不开放协议 |
| 配置在预检之后变化 | `product_config_changed` | 启动失败，重新启动即可 |
| Profile选择不出自当前快照 | `product_config_selection_mismatch` | 拒绝；选择必须从快照重新展开 |
| Secret读不到或版本不符 | `secret_unavailable`、`secret_version_changed` | Provider不构造，已构造的候选全部关闭 |
| 状态目录被另一进程持有或有未决恢复 | `product_state_busy`、`product_state_restore_pending` | 启动失败，不等待 |
| 状态目录里有旧版本写下的数据 | `product_state_version_unsupported` | 原数据不动；按提示导出并清理 |
| 活动指针与调用方的期望不符 | `product_config_conflict` | 启动失败，不覆盖别人刚激活的配置 |
| Provider可重试失败且零暴露 | 写审计后切换候选 | 新的完整请求；尝试序号连续 |
| Provider失败但已有内容暴露 | 原错误 | 不切换，由Agent Runtime按自己的重试规则处理 |

取消与超时沿用Agent Runtime与各Store的合同；本包只保证关闭顺序与“失败时不留下已开放的协议与已切换的指针”。

## 8. 安全与信任边界

- 配置文件与Action配置文件不能位于Workspace内；状态目录与Workspace不得互相包含；这些在预检与启动时各核对一次。
- Secret只以名称、声明版本与受信环境变量名出现在配置里；解析出的值只进入SDK客户端，可变副本用后清零，不进入
  配置库、Session、审计与错误正文。
- 预检报告只含稳定代码、修复动作ID、毫秒耗时、配置摘要、Profile ID与不可逆的工作区指纹，不含绝对路径、环境值
  与原始异常。
- 模型看到的指令、动态Context与工具目录全部由宿主装配；模型身份片段只写配置里的模型名与服务商。
- 工具视图只收紧工具目录，不授予权限：是否执行仍由Router的审批与Profile冻结的执行计划决定。

## 9. 测试与验证

本包的测试在[`tests/product_runtime/`](../../tests/product_runtime/)，包括经SDK、stdio服务或命令行子进程跑完整
产品的场景；产品配置夹具`config`只在`tests/product_config/conftest.py`定义，本目录的`conftest.py`引入后使用。

| 范围 | 测试 |
|---|---|
| 启动、失败回滚与命令行 | [`test_server_and_cli.py`](../../tests/product_runtime/test_server_and_cli.py)、[`test_session_baseline_wiring.py`](../../tests/product_runtime/test_session_baseline_wiring.py)、[`test_publication_scope.py`](../../tests/product_runtime/test_publication_scope.py) |
| 预检 | [`test_preflight.py`](../../tests/product_runtime/test_preflight.py)、[`test_preflight_sandbox.py`](../../tests/product_runtime/test_preflight_sandbox.py) |
| Provider装配与Fallback | [`test_runtime.py`](../../tests/product_runtime/test_runtime.py)、[`test_provider_credentials.py`](../../tests/product_config/test_provider_credentials.py)、[`test_retry_limit.py`](../../tests/product_runtime/test_retry_limit.py)、[`test_service_failure_retries.py`](../../tests/product_runtime/test_service_failure_retries.py) |
| Context装配 | [`test_agent_context.py`](../../tests/product_runtime/test_agent_context.py)、[`test_coding_workflow_instructions.py`](../../tests/product_runtime/test_coding_workflow_instructions.py)、[`test_generic_execution_context.py`](../../tests/product_runtime/test_generic_execution_context.py)、[`test_working_habits.py`](../../tests/product_runtime/test_working_habits.py)、[`test_model_identity.py`](../../tests/product_runtime/test_model_identity.py) |
| 工具视图、命令账本与收尾 | [`test_coding_tool_view.py`](../../tests/product_runtime/test_coding_tool_view.py)、[`test_planning_workflow.py`](../../tests/product_runtime/test_planning_workflow.py)、[`test_command_ledger.py`](../../tests/product_runtime/test_command_ledger.py)、[`test_wrap_up_stops_work.py`](../../tests/product_runtime/test_wrap_up_stops_work.py) |
| 模块只在新位置、包间依赖单向 | [`test_vocabulary_layer.py`](../../tests/governance/test_vocabulary_layer.py)、[`test_readability_policy.py`](../../tests/governance/test_readability_policy.py) |

离线测试证明装配与失败语义，不证明模型遵循指令的程度；后者以评测与真实使用为准。

## 10. 源码阅读顺序

`cli.py` → `server.py`（`run_product_stdio`，再看`_serve_product_stdio`）→ `preflight/runner.py` →
`preflight/configuration.py` → `preflight/environment.py` → `provider_bundle.py`（`select_profile`、
`diagnose_configuration`、`build_provider_bundle`、`SafeFallbackProvider`）→ `agent_context.py` → `context_budget.py`
→ `working_habits.py` → `model_identity.py` → `coding_tool_view.py` → `command_ledger.py` → `wrap_up.py`。

## 11. 限制与风险

- `server.py`的`run_product_stdio`与`_serve_product_stdio`仍在可读性策略的超限批准清单里；拆包没有改动它们；
- 本包依赖的包最多（内核、协议、会话、模型、工具与另外三个产品包），任何一层的装配合同变化都要在这里同步；
- 配置在加载之后被替换时，当前进程继续使用内存里的快照，展示的路径可能已指向不同内容（见第13节“Workspace、状态
  与可执行文件隔离”）；
- 没有接入指标、Trace与SLO导出；稳定错误、诊断与审计可查询，但没有统一的观测端口；
- Fallback没有熔断、健康评分与跨进程路由，只按回退链顺序切换。

## 12. 变更记录

| 文档版本 | 日期 | 变更摘要 |
|---:|---|---|
| 8 | 2026-12-08 | MCP工具清单整份不超过输入上限的十分之一（至多8192字节），16K窗口里不再被整段省略（ADR 0209第2版） |
| 7 | 2026-12-07 | 握手结果的MCP启动说明由`_mcp_startup_notices`给出，新增跳过的工具（ADR 0127第3版） |
| 6 | 2026-12-07 | `_direct_tools`在有Skill时把编码工具与Skill工具合成直接层，`artifact_access`显式传编码工具，MCP按需加载的计数取直接层目录（ADR 0210） |
| 5 | 2026-12-07 | `_agent_runtime`按`_mcp_deferral`决定MCP工具是否按需加载（ADR 0209；补记：当时只改了版本号） |
| 4 | 2026-12-07 | [`server.py`](../../src/harnessix/product_runtime/server.py)的`run_product_stdio`各启动步骤补充中文注释，只改注释，语法树与此前相同，行为不变 |
| 3 | 2026-12-07 | 启动预检新增必需项`product_state_private`，状态目录与Store目录的所有者和权限从`product_state_layout`移入，Windows上也核对Store目录的私有ACL（[变更设计](../changes/state-directory-privacy-preflight.md)） |
| 2 | 2026-12-06 | 本包的测试由`tests/product_config/`移到`tests/product_runtime/`（只移动文件并改写引用，用例不变）；`related_tests`列出本目录的全部测试文件 |
| 1 | 2026-12-05 | 由`harnessix.product_config`拆出本包（ADR 0203）：`server`、`cli`、`preflight`、`agent_context`、`context_budget`、`model_identity`、`working_habits`、`coding_tool_view`、`command_ledger`、`wrap_up`原名移入，`runtime`改名`provider_bundle`；`ProductPreflightRequest`与`run_product_preflight`改由本包导出；专题设计与增量记录由Product Config模块设计移入 |

## 13. 专题设计

以下各小节原样移自Product Config模块设计，按主题排列；小节里的“本模块”“Product Config”指拆包之前的包。

### 产品启动事务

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

[`run_product_stdio`](../../src/harnessix/product_runtime/server.py)的精确顺序为：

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

### Workspace、状态与可执行文件隔离

#### Workspace

Workspace必须已存在且是目录，并解析为真实路径。Application Service被固定到该Root；客户端创建Thread时提交
不同或不存在的Root会返回`workspace_not_configured`，不能用Protocol切换到另一个项目。

#### 配置文件

配置安全读取后，Server再次`resolve(strict=True)`用于重叠判断。该第二次解析只确认路径仍可解析，未重新读取文件、
比较原始字节或核对前次文件身份；即使文件在加载后被替换，当前进程继续使用内存Snapshot。运维展示的路径此时可能
已经指向与运行Snapshot不同的文件内容。

#### 状态目录

创建前后都拒绝：

- State位于Workspace；
- Workspace位于State。

已有State必须是非链接目录；POSIX要求当前UID且无组/其他权限。创建路径使用0700并在最终Root检查。配置文件可以位于
State目录内，当前代码只禁止其位于Workspace。

启动预检用同一规则提前只读核对（[`preflight/state_privacy.py`](../../src/harnessix/product_runtime/preflight/state_privacy.py)，
必需项`product_state_private`）：已存在的状态目录（POSIX上0700）与其下的Store目录（POSIX上无组/其他权限，Windows上
由`verify_private_state_directory`核对受保护、向下继承的私有ACL）不符合时记为`product_state_not_private`，修复标识
`use_private_state_directory`。此前Windows上复制过来的状态目录预检通过，到这里才被拒绝，`exec`只报`server_closed`
（[变更设计](../changes/state-directory-privacy-preflight.md)）。`product_state_layout`只管位置、重叠与链接。

#### Git可执行文件

可选路径必须可严格解析且`is_file()`。当前未验证POSIX执行位、所有者、内容摘要、签名或是否通过符号链接解析到目标，
也未把Git身份写入Product Config Snapshot。真正执行时的Process层仍可能失败。

### CLI接口与进程合同

#### 离线诊断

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
- `spec_version`是产品配置的其他版本（包括旧版本写下的v1）时报`product_config_version_unsupported`，其他不合法的配置报`product_config_invalid`；stdio Agent Server在预检之后重载配置时相同。

#### 显式迁移（已删除）

`harnessix config migrate`已删除，`config`只有`diagnose`一个子命令；输入`migrate`时argparse报无效选择并以退出码2结束。

#### stdio Agent Server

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

#### 错误输出

稳定Kernel错误格式为：

```json
{"code":"product_config_invalid","message":"产品配置无效","retryable":false}
```

未知`Exception`不会输出`repr`或底层消息，而统一为`product_internal_failure`。`SystemExit`、`KeyboardInterrupt`
等`BaseException`不由通用分支吞掉。

#### TUI产品调用方

[`product_ui/cli.py`](../../src/harnessix/product_ui/cli.py)不复制Product Config加载、诊断或Runtime装配逻辑，而是使用
当前Python解释器启动同一Wheel中的`agent-server`：

```text
python -m harnessix agent-server --config CONFIG --workspace WORKSPACE
    --state-directory CLIENT_STATE_ROOT/runtime [--profile ID] [--git-executable PATH]
```

TUI的客户端状态文件保存在`CLIENT_STATE_ROOT`，本模块的配置审计、Session、Request Ledger和运行时账本保存在其
`runtime/`子目录。Workspace、配置和状态的安全重叠检查仍由本模块执行；TUI仅提前拒绝不存在的Workspace。缺少配置、
Secret、Provider SDK或平台能力时，子进程保持现行失败关闭语义，不由View静默降级。

### Profile展开与选择核验

选择流程分两层：

1. [`select_profile`](../../src/harnessix/product_runtime/provider_bundle.py)从显式`profile_id`或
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

### 离线诊断流程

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

#### 当前检查项

| Scope | Code | 条件 |
|---|---|---|
| config | `config_contract_valid` | 已经成功建立合法Snapshot，固定通过 |
| profile | `config_capabilities_satisfied` | 候选能力覆盖首选要求 |
| dependency | `config_dependency_available` | 对应`openai`或`anthropic`模块可发现 |
| secret | `config_secret_version_available` | 名称、声明版本和非空值匹配 |
| provider | `config_provider_auth_usable` | Key为1～8192字节可打印ASCII、无空格控制字符，且无自定义Header环境污染 |

依赖检查只说明Python模块可导入；Secret检查只读取本地Source。诊断不会解析DNS、建立TLS、验证认证、查询模型、
检查配额或验证声明能力。因此`ready=true`表示“可以进入构造阶段”，不表示真实Provider调用必然成功。

#### 诊断失败语义

单个候选的依赖或Secret失败不会抛出底层错误，而是形成`failed` Check。Selection与Snapshot不一致属于调用方
合同破坏，直接抛出稳定Kernel错误。Server要求`ready=true`；CLI仍输出完整有界报告并以退出码2结束。

### Secret生命周期与数据流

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

[`environment_secret_provider`](../../src/harnessix/product_runtime/provider_bundle.py)只把配置声明的Source转换为
白名单，不枚举环境。当未显式传入Mapping时，Provider保存对实时`os.environ`对象的引用，而不是启动时副本。
诊断和后续构造会分别解析，因此同一环境变量若在两阶段间改变，构造使用后值；声明版本不会自动变化。

`SecretMaterial.value`是可变`bytearray`，诊断与构造均在`finally`清零。API Key通过ASCII解码形成Python
不可变字符串，并由Provider SDK Client持有到关闭；Python运行时无法保证立即清除该字符串内存。测试保证值不进入
Provider Event、诊断、SQLite和CLI错误，不声称完成进程内存取证防护。

`OPENAI_CUSTOM_HEADERS`或`ANTHROPIC_CUSTOM_HEADERS`存在非空值时，Key验证失败，避免环境中的认证Header
被SDK发送到配置指定的另一个端点。

### Provider Factory映射

[`default_provider_factory`](../../src/harnessix/product_runtime/provider_bundle.py)把产品合同转换为Model合同：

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

Factory本身不按协议种类分支（ADR 0201）：上表两列共同的行由`_connection_fields`给出，对每种协议都一样；
只属于Chat Completions协议的行由`_chat_completions_fields`给出，仅当协议种类的`chat_completions`特征为真时
加入。连接配置用特征里的`config_model`校验，Provider由`models.provider_registry.create_provider`构造。新增
协议时这张表多一列，Factory的代码不变。

### Provider Bundle构造事务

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

### Safe Fallback状态机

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

#### 安全元数据白名单

只有以下冻结类型不关闭Fallback窗口：

- `ModelAttemptStarted`；
- `ModelUsageObserved`；
- `ModelAttemptFinished`。

`ResponseStarted`、Text事件、`ToolCallCompleted`、`ResponseCompleted`以及未来新增的任何未知事件都会关闭窗口。
这是默认拒绝策略：新Provider Event不会因未更新Fallback代码而被误判为不可见。

#### 允许切换的失败

必须同时满足：

1. 尚未暴露响应；
2. `ResponseFailed.retryable=true`；
3. Code为`transport|rate_limit|provider_internal`；
4. 当前链中存在下一候选；
5. 注入了Audit Store；
6. Fallback决策成功提交。

审计失败时返回原始`ResponseFailed`，不把审计异常泄漏为模型错误。无Audit的库级Bundle即使有候选链也不会切换。

#### 核心伪代码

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

### 尝试序号、用量与取消

各Adapter可以从局部尝试序号1重新开始。Bundle对每个`ModelAttemptStarted`递增步骤内全局序号，并把
`provider`改写为配置中的稳定Provider ID；Attempt ID、模型名、Usage和Finish事实保持不变。

配置加载时已限制候选链`max_attempts`总和不超过32，运行时仍执行第二道`global_index > 32`保护。
若Provider违反自身配置多发Attempt，Bundle返回`invalid_request`并停止。

每个事件消费前调用`cancel.checkpoint()`，取消异常直接向上传播，不参与Fallback。`aclosing`保证退出候选流时调用
异步生成器`aclose`。若Provider生成器直接抛异常而不是发出结构化`ResponseFailed`，当前Bundle不会自动Fallback。

### 模型原凭据与产品公开作用域

`provider_secret_references`核验Snapshot/Selection后只返回所选Profile链name/version引用；组合根在任何模型工厂前捕获原值，同一Scope用于Provider构造、Runtime和Artifact Store。Process原作用域保持独立，模型引用不授予Process注入权限。正常退出与启动故障均关闭Scope；环境旋转不会替换运行中快照。

完整架构、接口、数据与失败语义见[产品公开边界详细设计](../changes/m09-4a-product-publication-boundary.md)，对应[ADR-0096](../adr/0096-product-credential-and-artifact-publication-boundary.md)。

### 0.9.4a 模型直接文本公开保护

模型流式文本使用纯可选保护器，所有content_id共享输入字节和模式工作预算，独立尾窗保留跨增量模式，
对齐UTF8后发布原文安全前缀。完整原事件批次在CAS前检查，主模型/摘要模型完整请求在消费Provider前检查。
保留原尝试意图、用量结算、批准身份、原Hash与公开Schema，失败或取消均关闭流和窗口。

[完整详细设计](../changes/m09-4a-model-text-publication.md)包含架构、流程、时序、数据流、类/接口/字段、
伪代码、错误、取消、预算及源码导航；[ADR-0098](../adr/0098-model-stream-publication-boundary.md)说明取舍。
当前值旧历史出站拒绝不授权旧正文；直接store.append入口、历史Replay、跨重启证明和全部公开出口仍独立开放。

### 正式Coding Context装配

默认产品在认证Session、Provider、Tools和Action Owner均就绪后，通过
[`agent_context.py`](../../src/harnessix/product_runtime/agent_context.py)统一安装编码指令和三类动态Source，
输入上限与压缩阈值由[`context_budget.py`](../../src/harnessix/product_runtime/context_budget.py)换算。输出预留取当前Fallback链的最大`max_output_tokens`，不从未选用Profile扩大预留。输入估算按UTF-8字节计（一个字节至多一个Token）：链上Profile都声明`context_window_tokens`时取最小窗口，按每Token 3字节换算输入上限（窗口扣除输出预留与1536开销），压缩点由顶层`compaction`选择：默认`half_window`在历史达到窗口一半时压缩、压到四分之一；`third_window`在三分之一时压缩、压到六分之一（单次请求与累计输入更小，但有损压缩更频繁、每次都要等摘要，只用于有累计Token预算的无人值守任务；Harbor评测组别自ADR 0132起不再选择它，沿用产品默认）。摘要预留至多为压缩目标的四分之一（上限20480字节，`half_window`下即窗口的十六分之一），摘要输出至多4096 Token；出站请求整体须通过公开输出保护扫描（规范JSON至多`MAX_SCAN_BYTES`即1 MiB），换算后的窗口与输入上限因此不超过扫描容量的四分之三（786432字节，其余留给稳定线上目录与信封字段），262144 Token窗口恰在此上限（`half_window`触发393216字节、目标196608字节；`third_window`触发262144字节、目标131072字节），声明更大窗口不再提高阈值；任一Profile未声明窗口时沿用固定上限262144、触发131072、目标65536及2048 Token摘要，`compaction`不生效。实测代码与英文约3.5～4字节/Token，偶发超窗由Provider超限后的被动压缩兜底。

固定的每Token 3字节只在还没有真实用量时使用（ADR 0132）。工具结果以紧凑文本发送时，估算字节与真实输入Token之比实测为4.3～6.7（Multilingual正式评测，中位5.35），按3换算的“窗口一半”实际在真实窗口的30%左右触发。声明窗口时`product_context_budget`另给出真实Token口径的窗口（`ProductAgentContext.compaction_window`），产品Server把它交给`AgentRuntime(compaction_window=...)`：Runtime用上一请求的Context检查与Provider报告的输入Token校准触发点、目标与输入上限，使触发时整个请求的真实输入约为窗口的一半。校准只放宽上述数值；输入上限仍不超过786432字节，触发点另在其下留出一次退避的余量（约为输入上限扣除工具定义与指令后的五分之四），观测比例按每Token 8字节封顶。262144 Token窗口按固定比例换算已等于该容量，所以比例高于约4.8时触发点落在窗口一半之前（中位比例下约11.8万Token，45%）。未声明窗口时不校准。

产品Server在当前Profile链含`stable_prompt_prefix`的Provider时另开启`RuntimeOptions(history_notes=True)`：预算与目录说明落为历史Item，请求只在末尾追加，服务端前缀缓存可以复用到上一请求末尾（见Agent模块“请求只追加与压缩点校准”）。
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

### v24搜索语义Context（候选默认关闭）

正式合同、接线、失败边界与测试统一见[有界正则搜索设计](../changes/swebench-adapter-verified-25-pilot.md#v36有界正则搜索候选默认关闭)。
未将源码或离线接线通过视为真实质量改善；旧默认合同和指令不变。

### 已删除：可选修改前测试与搜索快照候选

`allow_optional_pre_edit_profile`（可选修改前测试）与`grep` 3.x搜索快照绑定（`enable_grep_snapshots`）从未被产品入口
开启，已于2026-11-29删除。产品的正则`grep`（4.x）沿用同一搜索快照输出合同`harnessix.grep-snapshot/v1`：
同次原始文件观察的完整SHA可作Patch前置条件，回归见
[搜索快照SHA接入产品Patch](../../tests/product_actions/test_grep_snapshot_patch.py)。
历史设计见[SWE-bench历史变更设计](../changes/swebench-adapter-verified-25-pilot.md)。

### 可选规划装配（不改变默认产品入口）

[`agent_context.py`](../../src/harnessix/product_runtime/agent_context.py)通过显式布尔开关新增独立
规划片段；[`coding_tool_view.py`](../../src/harnessix/product_runtime/coding_tool_view.py)对规划工具不作专门处理
（视图自己的`enable_planning`开关从未被产品开启，已删除），baseline及强制测试／Review顺序不变。
契约、恢复与真实质量边界见[统一设计](../changes/swebench-adapter-verified-25-pilot.md#原生规划控制候选默认关闭真实质量未验收)，
默认字节兼容和阶段负控见[测试](../../tests/product_runtime/test_planning_workflow.py)。

### 当前编码工作流：非零测试退出后的诊断

[`CodingWorkflowToolView.select`](../../src/harnessix/product_runtime/coding_tool_view.py)在修改后的
受控Profile以`process_nonzero_exit`结束时，开放原目录中的`read_file/grep/glob`及同一个Profile。
测试失败可能需要调查未改动的调用者，也可能需要纠正已观察的公开测试目标；不再限定为反复读取已改文件。
这不是自动重试：是否重测仍由Agent提案，并经过原Profile参数校验、审批、隔离和Turn资源门。

修复Patch仍需在最后一次验证后成功重读已修改的非删除文件；`grep/glob`不能代替该事实。
重新Patch后立即强制同一Profile验证，成功后才开放Git复核；非零失败不会授予Git复核或完成证据。
Artifact只在诊断被截断时广告。超时、启动失败、取消、未知效果、输出不可得和未识别错误仍关闭工具视图，
不开放Shell、网络、安装、Rollback或第二个Profile。
该选择完全从原持久调用/结果重建，没有新增状态、迁移或隐式恢复执行。
正负控见[选择规则](../../tests/product_runtime/test_coding_tool_view.py)。测试通过不等于SWE-bench质量验收。

原准备／审批证明的 Route 回读共用[父闭包进度接线](../changes/m09-r4-git-checkpoint-preparation.md#110-业务证明的原-route-父闭包进度接线)。只补显式计算工厂，真实 CAS、原 Store 观察、终端内部 Full、原首末复核及未知／foreign 调用身份保持；不启用默认 Writer 或据此关闭 R4。

Source 末轮 Snapshot 捕获显式接入[原生读取与纯编码进度](../changes/m09-r4-git-checkpoint-preparation.md#111-原-snapshot-捕获的分层控制)。仅准确 Git 控制的原 Task 可进入局部段；所有 CAS 写入、独立回读与最终成员读取仍执行完整检查。未知回调、子类和 foreign Task/线程保持原轨迹，不延长期限，不据此宣布深目录、默认 Writer 或 R4 验收完成。

### 紧凑模型表面候选（默认关闭）

紧凑编码指令（`compact_instructions`，`harnessix.coding-instructions/v26`）从未被产品入口开启，已于2026-11-29删除。
`patch_contract="compact"`经[`workspace_patch_compact`](../../src/harnessix/delivery/workspace_patch_compact.py)
以独立版本`harnessix.workspace-patch-compact/v1`公布较短英文描述与Schema；Router显式Schema与解码器机制保证
Binding、指纹、目录、审批与恢复一致派生，参数仍由同一`WorkspacePatchInput`严格解码，非法组合照旧以
`tool_invalid_arguments`失败且无审批或效果。离线测量首请求固定输入由3466降至2524 Token（含工作集指引）。
原只由本地SWE-bench显式v14与工作集组合启用，该评测路径已于2026-11-10删除，产品默认不开启；回归见
[紧凑Patch](../../tests/product_actions/test_compact_workspace_patch.py)。离线通过不代表质量改善。

### Windows Git默认产品装配候选

[`server.py`](../../src/harnessix/product_runtime/server.py)从原产品私有Root注入Git状态及公开输出保护，
在Root Owner持有下、开放Agent协议前核对旧只读Git查询的原签名终态。
[`preflight_environment.py`](../../src/harnessix/product_runtime/preflight/environment.py)只读检查实际EXE及Owner能力，
不启动Git或新建Process数据库；模拟平台不能充当原生证明。
完整设计和SDK/备份验收入口见[Windows Git读取设计](../changes/m09-r4-windows-native-git-read.md)。

### 已删除：编码工作流视图与Context的候选开关

产品只以默认值构造[`CodingWorkflowToolView`](../../src/harnessix/product_runtime/coding_tool_view.py)。
以下开关从未被产品入口开启，已于2026-11-29连同只为它们服务的代码与测试删除，默认行为逐字不变：

- 视图：`require_pre_edit_profile=False`（post-patch-only）、`enable_planning`、`allow_optional_pre_edit_profile`、
  `reserve_closing_phase`（调查收尾偏好，含`coding_closure_budget`模块）、`patch_deadline_requests`、
  `reopen_after_clean_review`、`explain_tool_gates`、`test_timeouts_are_failures`与
  `profile_argument_errors_recoverable`（含`coding_test_outcomes`模块）、`keep_reads_after_failed_patch`、
  `self_verification`、`sibling_scope_check`、`bounded_repair_cycles`、`force_review_after_repairs`、
  `explain_clean_review`。视图不再有构造参数，也不再产生工具门禁说明（`notice`）。
- `build_product_agent_context`：`require_pre_edit_profile`、`allow_optional_pre_edit_profile`、
  `reserve_closing_phase`、`enable_grep_snapshots`、`enable_definition_views`、`working_set_result_groups`、
  `compact_instructions`、`convergence_guidance`、`tool_call_cap`及其专用指令片段（编码指令v23、v25、v26等）。
  保留`enable_planning`与`enable_regex_search`：产品入口两者都开启。

默认的修改前基线流程见上文“当前编码工作流”，选择规则回归见
[`test_coding_tool_view.py`](../../tests/product_runtime/test_coding_tool_view.py)。
历史设计见[SWE-bench历史变更设计](../changes/swebench-adapter-verified-25-pilot.md)。

### 已删除：复现提示与复现门禁

复现门禁（`require_failing_reproduction`）、复现草稿开关（`scratch_reproduction`）和
`build_product_agent_context(reproduction_guidance=...)`的复现提示只由已删除的本地SWE-bench配置开启，产品从未默认启用，
已于2026-11-10随该路径删除；`CodingWorkflowToolView`不再实现`admit_call`，Runtime按普通视图处理。
历史设计见[SWE-bench历史变更设计](../changes/swebench-adapter-verified-25-pilot.md)，删除范围见[删除记录](../changes/remove-legacy-swebench-path.md)。

## 14. 增量记录

以下各小节原样移自Product Config模块设计开头的增量小节，按原文顺序排列。

### 当前增量：按协议种类的特征装配，不再按种类分支（ADR 0201）

- 协议种类的类型`ProviderKind`改为引用[`models.config`](../../src/harnessix/models/config.py)里唯一的一份定义
  （原先`contracts.py`自己定义一份）；本包不再出现`openai_chat`、`anthropic`字面量，也不导入具体配置类与
  适配器。字段取值、`spec/`下的Schema、错误码与文案不变。
- [`provider_bundle.default_provider_factory`](../../src/harnessix/product_runtime/provider_bundle.py)：`_connection_fields`给出各协议
  共用的15个连接字段，协议种类的`chat_completions`特征为真时`_chat_completions_fields`再给出10个Chat专属
  字段；用特征里的`config_model`校验后交给`models.provider_registry.create_provider`。原`_openai_chat_provider`
  与Anthropic分支删除。代理地址仍由`models.proxy.model_request_proxy`按原规则选出。
- 其余按种类的判断都改查特征：`ProviderDefinition.provider_options`与`ConfigurationDraft.valid_provider_options`
  的Chat专属选项校验（消息里的协议称呼取自`display_name`）、`_provider_api_key`检查的自定义Header变量
  （`custom_headers_env`）、配置诊断查找的SDK模块（`sdk_module`）、向导的`compact_tool_results`默认值。
- [`vendors.VENDOR_PROVIDER_KIND`](../../src/harnessix/product_config/vendors.py)是“服务商预设一律使用哪种协议”的
  数据常量，也是`harnessix.models`之外唯一登记过的协议种类字面量。
- 回归：`tests/product_runtime/test_provider_kind_extension.py`（临时登记第三种协议，装配、校验消息与冒烟配置
  按登记工作）；`tests/product_runtime/test_provider_proxy.py`等改为在`harnessix.models.proxy`上替换传输构造函数。
  设计见[变更设计](../changes/refactor-provider-kind-registry.md)。

### 当前增量：产品Server用具名函数组出内核的行为选项（ADR 0202）

- 内核的十个行为开关收进冻结的[`RuntimeOptions`](../../src/harnessix/agent/runtime_options.py)（ADR 0202）。产品Server在
  [`server._runtime_options`](../../src/harnessix/product_runtime/server.py)一处从启动选项与Agent Context组出它，
  `_agent_runtime`以`AgentRuntime(options=...)`传入；工具经一个`ToolGateway`传入（直接层是`CodingToolRuntime`，有Skill时
  与Skill工具合成，ADR 0210；
  受管层是Trusted Action网关，ADR 0207），其余端口（Artifact、Context、压缩、宿主应答器、步骤说明、会话基线等）
  仍是`_agent_runtime`里各自的构造参数。
- 取值与此前逐项相同：计划能力开启；任一活动Provider声明`normalize_tool_arguments`时开启参数还原；完成守卫在
  无人值守时为`full`、否则为`interactive`；用量未知策略取`continue_after_unknown_usage`与
  `service_failure_retries`；回复截断恢复开启；`history_notes`随`stable_prompt_prefix`；`limits_notice`随无人值守；
  `compaction_window`取自Agent Context。产品行为不变。
- 回归：[`test_server_and_cli.py`](../../tests/product_runtime/test_server_and_cli.py)核对交给内核的
  `RuntimeOptions`字段（`limits_notice`、`history_notes`、`compaction_window`）。

### 当前增量：无人值守的Server让Runtime在Turn开头告知上限（ADR 0180）

- [`server.run_product_stdio`](../../src/harnessix/product_runtime/server.py)的`unattended`（`harnessix exec`以`--unattended`启动）除完成守卫与用量未知后继续之外，另经`_ProductRuntimeStartup.limits_notice`传给`RuntimeOptions(limits_notice=True)`（`server._runtime_options`）：每个Turn的首个模型请求之前写一条上限说明，预算关口说明对所有Provider落为历史（见Agent模块“无人值守运行在开头告知上限”）。
- 交互启动的Server（终端界面）不开启；是否有稳定前缀（`history_notes`）不影响这一项。配置与Schema不变。
- 回归：`tests/product_runtime/test_server_and_cli.py`（只有无人值守的Server开启；真实Server上客户端传入的预算出现在首个模型请求里，公开事件标为`harnessix`）。

### 当前增量：收尾由宿主保证（ADR 0148第2版，Beta Issue #4）

- [`wrap_up.WrapUpToolView`](../../src/harnessix/product_runtime/wrap_up.py)：本轮记入固定收尾说明之后，`select`返回空的工具集，`admit_call`以`tool_wrap_up_requested`拒绝尚未开始、经审批边界的调用；之前照原视图（通用执行时为全部工具）。
- `server._model_tool_view`始终安装它；`WRAP_UP_STEER`、`WRAP_UP_PROMPT`由界面直接引用。回归见`tests/product_runtime/test_wrap_up_stops_work.py`。
- 没有内层视图（通用执行）时`select`只读本轮用户消息的正文，`reads_turn_in_place`为`True`：Runtime把Session中的Turn直接交给它，
  不先深拷贝（ADR 0168）；有内层编码阶段视图时为`False`，内层视图照旧拿到独立的深拷贝。回归见`tests/agent/test_tool_view_turn.py`。
- 第4版：收尾之后的空目录带上`WRAP_UP_NOTICE`（`ModelToolSelection.notice`），进入请求末尾的目录说明；百炼qwen3.8-flash此前约五分之一的情况下在收尾后仍连续4～6次调用工具。

### 当前增量：按配置告诉模型它是谁（Beta Issue #17）

- [`model_identity.model_identity_fragment`](../../src/harnessix/product_runtime/model_identity.py)按当前Profile链生成一段运行时指令（`harnessix.model-identity/v1`）：主模型名与服务商（已知厂商写名称加主机名，百炼北京专属域名按`vendors.endpoint_host`归到百炼，自托管与未知端点只写主机名），回退模型依次列出；说明运行在Harnessix Code中，被问到身份时按配置回答，不自称配置以外的模型或厂商。
- `server.py`经`build_product_agent_context(extra_fragments=...)`放在Skill片段之前，主指令正文与版本不变。终端界面与`exec`都走这条装配，三个平台相同。
- 此前运行时指令没有任何身份说明：0.10.0b32上百炼qwen3.8-flash被问到时自称Claude（Issue截图）或Kimi（本机真实请求）；补上后真实请求2/2答“qwen3.8-flash，由阿里云百炼提供”。回归见`tests/product_runtime/test_model_identity.py`与`test_server_and_cli.py::test_product_server_model_catalog_reflects_verified_workspace_patch`。

### 当前增量：配置的重试次数决定一次请求的尝试次数（ADR 0144第2版）

- **现象（Beta Issue #2）。** `configure --service-failure-retries 2`之后，端点连续返回HTTP 503时仍发出6次请求。
- **原因。** 两层机制：适配器在一次请求内按Profile的`max_attempts`重试（向导写6）；`service_failure_retries`只限制“用量未知”的失败连续多少次后停止。503、429这类明确拒绝和没建立的连接确定没有计费，记为完整的零用量，不属于“用量未知”，所以这个设置对它们不起作用。
- **修改。** [`runtime_options.request_attempts`](../../src/harnessix/product_config/runtime_options.py)：配置了`service_failure_retries`时，一次请求最多尝试N+1次（上限`MAX_REQUEST_ATTEMPTS = 6`）；没有配置时沿用Profile的`max_attempts`。[`build_provider_bundle`](../../src/harnessix/product_runtime/provider_bundle.py)把这个次数交给每个候选（含回退Profile）的适配器；候选记录的Profile仍是配置里的原样。
- **边界。** 交互与无人值守模式相同；评测与冒烟直接使用模型配置的`max_attempts=1`，不经过这里。配置的回退模型是另一个Profile，主模型用完次数后仍会按同样的次数尝试回退模型。
- 回归见`tests/product_runtime/test_retry_limit.py`（含真实OpenAI Chat适配器面对一直503的服务）。

### 当前增量：默认工作习惯指令（ADR 0134）

- **内容**：[`agent_context.py`](../../src/harnessix/product_runtime/agent_context.py)的`_WORKING_HABITS`是运行时指令片段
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
  评测任务模板`swebench-task-v4.j2`只含题目与评测自身的事实，不再是评测与产品的差异来源；评测对产品配置的覆盖见[Product Config模块设计](product-config.md)第10节。
- **回归**：[片段装配与文字](../../tests/product_runtime/test_working_habits.py)、
  [外部边界指令](../../tests/product_runtime/test_generic_execution_context.py)、
  [评测模板](../../tests/integrations/test_swebench_task_template.py)。离线测试只证明指令按设计送达，不证明模型遵循；
  效果由评测对照确认。

### 当前增量：命令账本（ADR 0135）

- **问题**：模型改坏了原本通过的检查后把失败归咎于环境，或把同一份补丁应用又回滚、原地重复同一条验证命令直到步数用尽；每条命令的结果和每次补丁事务宿主都已落账，却从不说明。
- **行为**：[`command_ledger.CommandLedgerNotices`](../../src/harnessix/product_runtime/command_ledger.py)实现Agent内核的`ToolStepNoticeSource`，每步工具结果落账后从本Thread各Turn的原始Item推导，只为刚结束的这一步给出事实：

  | 事实 | 判定 | 说明内容 |
  |---|---|---|
  | 回归 | 同一工具、同一规范化命令文本的上一次有退出码的运行以0退出，其后至少一次补丁或回滚成功，本次非零退出 | 通过发生在第几步（或更早的Turn）、其间最近3次补丁的`transaction_id`与路径；回滚工具通过验证时提示最近一次可回滚或收窄 |
  | 补丁反复 | 成功回滚所指向的补丁，其`diff_sha256`已被回滚过一次 | 同一份补丁已应用并回滚2次及其路径 |
  | 原地重复 | 同一条命令第3次得到相同退出码与相同stdout/stderr观察摘要，其间没有补丁或回滚成功 | 该命令已得到3次逐字节相同的结果 |

- **只说明一次**：回归只看紧邻的上一次运行，命令重新通过之前不重复，从未通过的命令永远不说明，失败早于补丁的不归到补丁上；另两类只在次数恰好到阈值的那一步给出。
- **范围**：只含`exec_command.*`与`host_command.*`；`command_ledger_notices(verified)`在没有通过验证的命令工具时返回`None`，固定Profile流程不启用。超时或被终止的运行不算退出；失败或结果未知的补丁不算工作区变化；Fork继承的历史不进账本。
- **边界**：不读取输出正文。检查的退出码被`| tail`、`; echo exit=$?`掩盖时没有“通过变失败”的事实可说；Shell命令自己对工作区的修改不被观察。
- **装配**：[`server.py`](../../src/harnessix/product_runtime/server.py)以`step_notices=command_ledger_notices(verified)`注入，没有新增配置字段。

### 当前增量：握手结果同时带上跳过的MCP工具（ADR 0127第3版）

- [`_serve_product_stdio`](../../src/harnessix/product_runtime/server.py)构造协议Server时改为
  `AgentProtocolServer(service, **_mcp_startup_notices(action_owner))`。`_mcp_startup_notices`取代
  `_unavailable_mcp_servers`，返回`_McpStartupNotices`（`TypedDict`，键名就是协议Server的参数名）：没连上的Server
  （`ProductMcp.failures`，最多64项）与连上的Server跳过的工具（`ProductMcp.skipped`转成`SkippedMcpTool`，最多256项）；
  没有配置MCP时两项都为空。上限与协议模型的`max_length`一致，超出部分不进握手结果，Agent Server的日志里仍有每个
  Server跳过的个数。

### 当前增量：MCP工具多时按需加载（ADR 0209）

- [`_agent_runtime`](../../src/harnessix/product_runtime/server.py)先调用`_mcp_deferral`决定是否按需加载MCP工具，启动时算
  一次，会话期间不变。只在已验证通用执行（工具对模型可见）且有连上的MCP工具时考虑；策略在
  [`mcp_deferral.plan_mcp_deferral`](../../src/harnessix/product_runtime/mcp_deferral.py)：MCP工具定义合计达到输入上限
  （`product_context_budget(...).input_limit_utf8_bytes`）的十分之一，或不按需加载时每步的工具数（直接层 + 受管层 +
  `update_plan`）超过128个时，全部MCP工具按需加载，已加载定义的上限也取输入上限的十分之一。
- 按需加载时，`ToolGateway(deferred=...)`带上声明，`_product_agent_context`把MCP工具清单片段（项目指令优先级，
  `source`为`harnessix.mcp-tool-catalog/v1`）排在Skill清单之后：一句导言，然后每个工具一行“名称: 说明”（说明折叠
  空白后截到100个字符），整份不超过输入上限的十分之一、至多8192字节（第2版，2026-12-08；此前固定8192字节，
  16K窗口的第一步放不进，清单被整段省略），放不下的只给出个数。
- 效果（MCP端到端测试UX-04，150个工具的测试Server）：16K窗口下此前会话开不起来，现在模型先加载再调用并完成；
  常规窗口下每步的固定开销从全部定义降到清单。没有达到门限时请求与此前逐字节相同。

### 当前增量：直接层合成编码工具与Skill工具（ADR 0210）

- [`server._direct_tools`](../../src/harnessix/product_runtime/server.py)给出直接层的来源：没有Skill时是`CodingToolRuntime`本身；有Skill时是`CompositeDirectToolSource(编码工具, Skill工具)`，每步发给模型的工具里两项Skill工具排在`read_artifact`之后、受管层工具之前。
- 合成之后直接层不再是编码工具本身，`_agent_runtime`显式传`artifact_access=resources.tools`，`read_artifact`与Artifact访问不变。
- `_mcp_deferral`按`_direct_tools`的目录计数：Skill工具从受管层计数移到直接层计数，每步工具总数与按需加载的门限不变。
- 回归：`tests/product_runtime/test_product_skill_tools.py`（真实产品启动，工具顺序、结果、审计库里没有Skill计划）。

### 当前增量：MCP启动结果交给握手，启动途中的SIGTERM先收尾（ADR 0127第2版）

- [`_serve_product_stdio`](../../src/harnessix/product_runtime/server.py)构造协议Server时传入`unavailable_mcp_servers=_unavailable_mcp_servers(action_owner)`（第3版起改为`_mcp_startup_notices`，见上一条增量）：产品Action运行时持有的MCP连接结果里没连上的Server（`ProductMcp.failures`，名称与错误码，最多64项）写进握手结果，终端界面据此提示（ADR 0127第2版）。Windows上收敛遗留Git只读读取Lease的一步提成`_reconcile_windows_git_reads`，其他平台什么也不做，行为不变。
- 启动途中收到SIGTERM时先收尾再退出（[`startup_termination.py`](../../src/harnessix/product_runtime/startup_termination.py)）：MCP SDK在POSIX上把每个Server放进独立的进程会话启动，只有SDK正常收尾时才结束它。客户端在启动途中退出时关闭stdin，等10秒再发SIGTERM；此前SIGTERM按默认处理直接结束Agent Server，不读输入的Server（例如卡在启动里的）一直留着（MCP端到端测试LIF-09H）。现在[`agent_server_main`](../../src/harnessix/product_runtime/cli.py)在主任务里登记`cancel_startup_on_terminate`：启动期间收到SIGTERM时取消主任务，各组件按相反顺序收尾，SDK结束已启动的Server；`asyncio.run`抛出取消后`exit_as_terminated`恢复默认处理并向自身再发SIGTERM，退出状态与以前相同。`_serve_product_stdio`在开始运行stdio之前调用`restore_default_terminate`，服务期间SIGTERM仍直接结束进程，运行中Turn的中断与恢复语义不变；同一进程里运行服务的测试没有登记，撤销时什么也不做。Windows上SDK把Server放进Job Object，Agent Server结束时它们随之结束，三个函数什么也不做。测试见[`test_startup_termination.py`](../../tests/product_runtime/test_startup_termination.py)。

### 当前增量：产品运行时启用会话基线（ADR 0131）

- [`_serve_product_stdio`](../../src/harnessix/product_runtime/server.py)构造`AgentRuntime`时传入`session_baseline=tools`：会话基线的观察端口就是本进程的`CodingToolRuntime`，与模型所用`git_status`、`git_review`共用同一个Git只读运行时。会话开始前工作区已有的未提交改动由此被记录、告知模型并在完成前复核（见[Agent模块设计](agent.md)“会话基线”）。
- 产品配置与Action配置的Schema不变，没有新增开关。入口没有git可执行文件（`--git-executable`未给出，或`harnessix code`、`harnessix exec`探测不到）时端口返回`None`，行为与此前相同。
- 测试：[`tests/product_runtime/test_session_baseline_wiring.py`](../../tests/product_runtime/test_session_baseline_wiring.py)以真实Git仓库核对接线，以及没有git时不生效。

### 当前增量：v9通用顺序与确定准备拒绝

共享编码指令v9先确认路径并观察适用Profile的修改前基线，再直接定位给定路径；保留原Context、累计预算、审批、安全和最终验证约束。内置Patch Review仅给原Planner证明的no-op绑定Plan，并复核replace／SHA／正文摘要／mode；它不是任意同码回调降级，也不绕过完整差异审批。设计、实际旧失败及安装证据见[第14节](../changes/m09-r3-coding-workflow-instructions.md#14-固定审批拒绝不得扩大成suite宿主崩溃)。R4文件探针只纠正无I/O checkpoint的测量归类，[真实I/O负控](../changes/m09-r4-git-checkpoint-preparation.md)不改变生产权限。
