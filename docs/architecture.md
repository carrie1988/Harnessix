---
doc_type: system-architecture
status: current
version: 91
code_revision: b3f5ccc5124c6e6f6268964bc40c4d6f59dd4ca2
owners:
  - core
modules:
  - product_config
  - product_state
  - product_actions
  - product_runtime
  - product_ui
  - app_server
  - protocol
  - sdk
  - agent
  - thread
  - session
  - models
  - smoke
  - context
  - tools
  - artifacts
  - execution
  - processes
  - workspace
  - delivery
  - patches
  - domain
  - sandbox
  - secrets
  - trusted_actions
  - mcp
  - skills
  - observability
related_adrs:
  - docs/adr/0207-tools-enter-the-kernel-through-one-gateway.md
  - docs/adr/0005-evolve-to-harnessix-code.md
  - docs/adr/0006-thread-turn-item-event-model.md
  - docs/adr/0062-local-first-v1-commercial-boundary.md
  - docs/adr/0070-agent-protocol-v1-boundaries.md
  - docs/adr/0074-skill-snapshot-and-hook-action-boundary.md
  - docs/adr/0078-product-shell-and-recoverable-client-state.md
  - docs/adr/0087-deterministic-offline-eval-suite-composition.md
  - docs/adr/0088-controlled-real-provider-suite-baseline.md
  - docs/adr/0079-preflight-and-native-read-port.md
  - docs/adr/0080-capability-proven-product-action-composition.md
  - docs/adr/0081-single-coding-agent-product-boundary.md
  - docs/adr/0082-multi-repository-eval-suite-and-transcript-evidence.md
  - docs/adr/0083-built-in-immutable-coding-eval-task-pack.md
  - docs/adr/0084-recoverable-sequential-eval-suite-runner.md
  - docs/adr/0085-versioned-third-party-eval-dataset-and-golden-boundary.md
  - docs/adr/0086-formal-eval-case-adapter-and-recorded-provider-boundary.md
  - docs/adr/0071-headless-app-server-and-sdk-lifecycle.md
  - docs/adr/0089-bounded-local-transport-lifecycle.md
  - docs/adr/0090-plan-first-store-maintenance-and-backup.md
  - docs/adr/0091-action-runtime-fencing-and-bounded-reconciliation.md
related_tests:
  - tests/product_state/test_product_state_restore.py
  - tests/product_config/test_action_contracts.py
  - tests/product_actions/test_action_catalog.py
  - tests/product_runtime/test_server_and_cli.py
  - tests/product_config/test_action_config_runtime.py
  - tests/product_actions/test_action_runtime.py
  - tests/trusted_actions/test_router.py
  - tests/trusted_actions/test_agent_gateway.py
  - tests/product_actions/test_action_recovery.py
  - tests/agent/test_trusted_action_runtime.py
  - tests/agent/test_schemas.py
  - tests/evals/test_task_pack.py
  - tests/evals/test_engineering_task_pack.py
  - tests/evals/test_suite_execution.py
  - tests/integration/test_task_pack_profiles.py
  - tests/evals/test_task_pack_execution.py
  - tests/integration/test_task_pack_execution.py
  - tests/evals/test_suite_evidence.py
  - tests/agent/test_session_upgrade.py
  - tests/protocol/test_projection.py
  - tests/app_server/test_server_sdk.py
  - tests/product_ui/test_state_store.py
  - tests/product_ui/test_projection.py
  - tests/product_ui/test_recoverable_session.py
  - tests/product_ui/test_controller.py
  - tests/product_ui/test_app.py
  - tests/product_ui/test_interactions.py
  - tests/product_ui/test_app_interactions.py
  - tests/product_ui/test_stdio_product.py
  - tests/evals/test_suite.py
  - tests/agent/test_runtime.py
  - tests/agent/test_tool_scheduling.py
  - tests/agent/test_crash_recovery.py
  - tests/delivery/test_trusted_action_patch.py
  - tests/delivery/test_filesystem.py
  - tests/governance/test_product_runtime_convergence.py
  - tests/smoke/test_runner.py
  - tests/smoke/test_cli.py
supersedes: []
---

# Harnessix Code总体架构

## 1. 文档摘要

Harnessix Code是本地优先、Provider中立的Coding Agent。唯一公共控制协议是Agent Protocol 2.0；CLI、TUI和Python
SDK均通过Headless App Server进入同一个Agent Runtime。高风险副作用统一由Trusted Action Gateway/Router持有计划、
Policy、审批、执行和对账权威，不存在面向用户的第二套Action HTTP API或独立Worker Queue。

0.9.1f3已物理删除旧HTTP API、Action HTTP SDK、LangGraph Action Adapter、Effect Journal、Worker、旧Bootstrap、
Demo Executor和服务专用领域合同。旧Process Session事件及旧Process Artifact仅保留只读解码；旧SQLite/PostgreSQL库不
自动迁移、不自动执行，按[归档手册](operations/legacy-action-archive.md)处置。实现Revision `a81868c`已经由
[CI 35453082992](https://github.com/carrie1988/Harnessix/actions/runs/35453082992)完成六实例全矩阵验收。

0.9.3a不改变单一产品拓扑，只加固`SDK → stdio → App Server`进程边界：Server使用守护Reader/Writer泵，
握手后执行协商Pending/Outbox上限；SDK让活动Request与取消后的迟到Response墓碑共享构造期容量，并由Transport
拥有唯一、取消安全的Close Task。资源快照只公开状态、计数、stderr字节数和稳定失败Code，不成为恢复权威。

0.9.3b同样不增加服务：`SQLiteStoreMaintenance`只在唯一宿主的静默维护窗口内，对Session、Protocol Request和Artifact
共库执行低敏容量扫描、不可变Plan、强制备份、有界批次和显式Restore。升级和Agent启动不自动删除；任意未决Protocol
Request保守保护全部Session/Artifact，逻辑清理也不隐式运行Vacuum。实现Revision `cb3f3ea`已由
[CI 35498012926](https://github.com/carrie1988/Harnessix/actions/runs/35498012926)完成六实例验收。

| 能力标签 | 含义 |
|---|---|
| 当前默认产品 | `harnessix agent-server`实际装配且通过Agent Protocol可达 |
| 显式装配能力 | 源码和测试存在，但需要宿主配置及能力证明，不默认广告 |
| 历史只读兼容 | 只允许解码、展示或归档，不允许审批、恢复或执行 |
| 规划中 | 路线图已定义但没有完成生产验收 |

## 2. 需求背景、目标与非目标

### 2.1 需求背景

真实软件工程任务跨越多轮模型调用、文件读取与修改、测试进程、审批暂停、Git交付和宿主重启。若把这些能力堆在单次
Prompt或一个Shell工具中，就无法回答“谁批准了什么、效果是否已经发生、崩溃后能否重放、哪些内容进入模型历史”。
系统因此将决策、执行、持久事实和产品协议分层。

### 2.2 设计目标

1. Thread/Turn/Item生命周期可持久、可回放、可取消、可恢复；
2. Provider流统一为模型中立事件，重试和用量有明确边界；
3. Context来源、预算、压缩和Tool Result视图可检查；
4. Workspace读写、Process、Git、MCP、Skill和Hook遵守最小权限；
5. 高风险调用先冻结Plan，再Policy/Approval，执行后审计，未知效果只对账不重放；
6. macOS、Linux和Windows差异通过能力探测和平台端口显式表达；
7. CLI/TUI、SDK和自动化共享Agent Protocol与同一持久Session；
8. 测试、Eval、Telemetry和文档能给出可重复发布证据。

### 2.3 当前非目标

- 1.0不建设公网多租户Agent Server、集中控制面或远程Worker池；
- 不向模型开放任意Shell、任意环境或宿主隐式凭据；
- 不把Trace/Metric/Log当作业务账本；
- 不把SQLite文件直接暴露给产品客户端；
- 不恢复已删除的通用Action HTTP/Worker产品面；
- 未通过0.9.2～0.9.6门禁前不宣称正式商用完成。

## 3. 系统上下文

```mermaid
flowchart LR
    User[终端用户或上层应用] --> Client[CLI / TUI / Agent SDK]
    Client <-->|Agent Protocol 2.0<br/>stdio JSONL| Server[Headless App Server]
    Server --> Agent[Agent Runtime]
    Agent --> Provider[Model Provider]
    Agent --> Context[Context Engine]
    Agent --> ReadTools[Workspace只读工具]
    Agent --> Gateway[Trusted Action Gateway]
    Gateway --> Router[Trusted Action Router]
    Router --> Executors[Patch / Process / Git / MCP / Skill / Hook]
    Executors --> Workspace[(Workspace)]
    Executors --> Container[Container / OS Process]
    Executors --> External[显式外部目标]
    Agent --> State[(Session / Artifact)]
    Router --> Plans[(Execution Plan / Action Audit)]
```

用户或上层应用只能通过Agent Protocol操作Thread、Turn、审批、问题、Steering、取消和Artifact。Router、数据库与Executor
均是内部端口，不是旁路API。未来Remote Executor也只能出现在Router之后，并复用同一Plan、批准和Audit身份。

## 4. 逻辑分层与组件职责

```mermaid
flowchart TB
    subgraph Experience[产品体验层]
        CLI[cli / agent_cli]
        UI[product_ui]
        SDK[sdk]
    end
    subgraph ProtocolLayer[协议与应用层]
        Protocol[protocol]
        App[app_server]
        Config[product_runtime / product_actions / product_state / product_config]
    end
    subgraph Kernel[Agent内核层]
        Agent[agent]
        Session[session]
        Models[models]
        Context[context]
    end
    subgraph Capability[能力与可信执行层]
        Tools[tools / artifacts]
        Trusted[trusted_actions / execution]
        Process[processes / sandbox / secrets]
        Delivery[workspace / patches / delivery]
        Extensions[mcp / skills]
    end
    subgraph Quality[质量与诊断层]
        Evals[smoke / 包外的harnessix_evals]
        Obs[observability]
    end
    Experience --> ProtocolLayer --> Kernel --> Capability
    Quality --> ProtocolLayer
    Quality --> Kernel
    Quality --> Capability
```

| 分层 | 主要职责 | 禁止旁路 |
|---|---|---|
| 产品体验 | 参数、交互状态、显示、客户端恢复 | 不直接打开Session或执行工具 |
| 协议与应用 | JSON-RPC合同、请求幂等、Product组合根 | 不保存Provider SDK对象，不自行执行副作用 |
| Agent内核 | Loop、状态机、调度、取消、审批和历史 | 不持有OS/Container实现细节 |
| 可信执行 | Plan、Policy、Approval、审计、效果Owner | 不接受模型伪造的身份、路径或权限 |
| 质量与诊断 | 确定性测试、真实Eval、Trace/Metric | 不替代权威业务事实 |

质量层里的评测代码不在产品包内：工程任务包回归是[`packages/harnessix-evals`](../packages/harnessix-evals/)下的独立包
`harnessix_evals`，外部基准评测由[`packages/evalkit`](../packages/evalkit/)与`integrations`驱动。两者都依赖产品包，
产品包不导入它们，产品wheel只打包`src/harnessix`。

## 5. 产品启动与配置流程

```mermaid
sequenceDiagram
    participant C as CLI/TUI
    participant P as Product Preflight
    participant S as Runtime Config Store
    participant R as Recovery Router
    participant A as Agent Runtime
    participant IO as Agent Protocol
    C->>P: Product Config + Action Config + Workspace
    P-->>C: 摘要绑定的脱敏能力报告
    C->>C: 安全重载并核对预检摘要
    C->>S: 保存不可变配置快照
    S-->>C: 上一活动配置身份
    C->>R: 精确旧Binding启动只对账恢复
    R->>R: running/reconciling → unknown → reconcile一次
    C->>A: 构造候选Catalog/Gateway/Provider/Store
    C->>S: Product + Action活动指针原子CAS
    C->>IO: 最后开放stdio协议
```

任何配置漂移、Workspace/状态目录重叠、Secret缺失、能力证据不足或旧Route无法安全对账都会在协议开放前失败关闭。
Container不可用时固定Process不广告，不回退到Host执行。

## 6. Agent Turn主流程

```mermaid
sequenceDiagram
    participant Client as Agent Client
    participant App as Application Service
    participant Store as Session Store
    participant Agent as Agent Runtime
    participant Model as Provider
    participant Tool as Tool/Gateway
    Client->>App: turn/start(requestId, prompt, budget)
    App->>Store: 持久化ACCEPTED边界
    App->>Agent: resume deferred turn
    Agent->>Store: PREPARING_CONTEXT
    Agent->>Model: versioned history + tool catalog
    Model-->>Agent: text/tool events + usage
    alt 只读工具
        Agent->>Tool: execute scoped call
        Tool-->>Agent: bounded result/artifact
    else 高风险Action
        Agent->>Tool: prepare immutable route
        Agent->>Store: WAITING_APPROVAL
        Client->>App: approval/respond
        App->>Tool: persist decision
        Agent->>Tool: execute exact approved plan
        Tool-->>Agent: result or unknown
    end
    Agent->>Store: result/final answer/terminal state
    App-->>Client: persisted events + live deltas
```

`requestId`提供持久业务幂等，JSON-RPC `id`只关联一次连接响应。Live text delta不是权威历史；断线后客户端以持久Event
Replay恢复。任何工具结果必须先提交Session，模型循环才可继续。

## 7. Trusted Action执行与恢复

```mermaid
stateDiagram-v2
    [*] --> pending_approval
    pending_approval --> ready: approve
    pending_approval --> denied: reject
    ready --> running: claim exact plan
    running --> succeeded: definite success
    running --> failed: definite failure
    running --> unknown: response lost/crash
    unknown --> succeeded: reconcile proves effect
    unknown --> failed: reconcile proves absence/failure
    unknown --> manual_intervention: insufficient evidence
```

Router持有统一路由状态和Hash链审计；Execution Plan持有冻结参数、资源、Workspace、Sandbox、Network和Secret版本；
实际效果事实由Workspace Transaction、Process Lease/Receipt、Git远端Ref或外部系统身份持有。重启发现`running`时先转
`unknown`，只调用`reconcile`，绝不重新调用`execute`。

产品组合根在创建状态Root和打开任何Store/Provider前取得Root父目录中的稳定私有锁；
Action组合根借用原`ProductStateOwner`，不重复取得OS锁。独立Action宿主取得同一根外互斥。
旧根内`product-action-runtime.lock`不再使用；完整装配及取消结算见[全状态Owner详设](changes/m09-r1-product-state-ownership.md)。
Action Audit随后递增持久Owner
Generation并保存Token摘要。每次Execute/Reconcile在调用Executor前原子写入Route执行态与带Deadline的Operation，完成时再
原子提交Operation与Route终态。写效果超时、取消或Executor返回后Audit失败均保守进入UNKNOWN；新Owner只中断旧Operation并
调用Reconcile，不重放Execute。完整流程见[ADR 0091](adr/0091-action-runtime-fencing-and-bounded-reconciliation.md)和
[0.9.3c详细设计](changes/m09-3c-action-runtime-fencing-and-recovery.md)。根外互斥不是完整备份恢复验收，R1仍开放。

## 8. 数据流与持久化架构

```mermaid
flowchart LR
    Commands[Agent Protocol命令] --> Requests[(Protocol Request Store)]
    Commands --> Session[(Session Event Log + Snapshot)]
    Session --> Artifacts[(Artifact Store)]
    ToolCall[高风险Tool Call] --> Plan[(Execution Plan Store)]
    Plan --> Audit[(Action Audit Hash Chain和Operation)]
    Audit --> Effects[(Workspace/Process/Git效果事实)]
    Config[Product + Action Config] --> ConfigStore[(Runtime Config Store)]
    ConfigStore --> Plan
    Maintenance[Internal Store Maintenance] --> Session
    Maintenance --> Requests
    Maintenance --> Artifacts
    Maintenance --> Backup[(Plan绑定SQLite备份)]
```

| 持久事实 | Owner | 关键身份 | 恢复语义 |
|---|---|---|---|
| Thread/Turn/Item/Event | Session Store | `thread_id/turn_id/sequence` | Event Replay与Snapshot一致；CAS防并发写 |
| 协议命令结果 | Protocol Request Store | client/request/method | 重连可返回原结果，不重复执行 |
| 大正文 | Artifact Store | artifact/hash/owner scope | 校验摘要、分页、TTL和归属 |
| 执行计划 | Execution Plan Store | `plan_id/fingerprint` | 批准后不可替换参数或资源 |
| Action路由审计 | Action Audit Store | `plan_id/event hash` | running恢复为unknown，只对账 |
| Action操作租约 | Action Audit Store | operation/phase/attempt/owner generation | Deadline或宿主中断不重Execute，只进入unknown/reconcile |
| Workspace写入 | Delivery Store | transaction/lease/fencing | 发布游标恢复或Rollback |
| Process | Process Lease/Receipt | process/plan/spec/capability | 不凭PID恢复控制权 |
| 产品配置 | Runtime Config Store | snapshot digest/active pointer | 双配置CAS，上一配置用于恢复 |
| 共库维护 | Session内部Maintenance Store | plan/ordinal/backup digest | Plan不可变，业务变更与游标同事务，完整备份Restore |

各Store共享“先持久事实、后执行副作用、提交结果后继续”的原则，但不被合并为一个万能数据库。跨账本通过稳定身份与摘要核对，
不使用不可靠的分布式事务假象。

Session、Protocol Request和Artifact当前物理复用一个SQLite文件，但保持独立表、状态机和模块Owner。0.9.3b的Maintenance是
该共库的内部离线编排，不改变业务依赖方向，不允许上层绕过Agent Protocol直接访问数据库，也不恢复已删除的Action服务。
0.9.3c启动扫描只修复Route内嵌Execution Plan可以确定重建的缺口；Session、Artifact和Process孤儿分别报告或失败关闭，
不把跨Store扫描伪装成全局事务。

## 9. Context、Model与Artifact边界

- Context Source按固定顺序和预算生成带来源/Revision的片段；多来源可做两轮一致性观察；
- Provider适配器只产生规范事件，不把SDK对象写入Session；任意响应后关闭Fallback窗口；
- Tool Result进入模型前按策略裁剪或外置，原始持久Item保持不变；
- Compaction保存计划、输入窗口、摘要、用量和激活边界，失败不替换原历史；
- Artifact正文受Workspace/Thread/Call归属、SHA-256、字节/记录上限和TTL控制；
- Prompt、代码、argv、Diff和Provider正文不进入普通Telemetry。

## 10. Workspace、Process与交付边界

### 10.1 Workspace

路径必须是规范相对路径；读取在POSIX使用FD/no-follow，在Windows使用原生Handle并复核文件身份。Workspace Snapshot与
Lease将Revision、Owner和Fencing绑定到Plan，防止审批后目标漂移或多个执行者并发提交。

### 10.2 Process

模型不能提交任意Shell。产品只从宿主固定Profile派生`ProcessSpec`，并绑定Execution Plan、cwd、程序、argv摘要、环境、
Sandbox、Network和Secret版本。POSIX Owner管理Session/Process Group，Windows Owner使用Job Object/ConPTY；输出先脱敏，
再有界计量、摘要和持久化。

### 10.3 Delivery与Git

Patch先生成Review Artifact和不可变计划，批准后进入Workspace Transaction。Git commit与push分离；push需独立批准、
exact lease和稳定远端Ref，响应丢失后只`ls-remote`对账。

## 11. 扩展模型

| 扩展 | 当前边界 | 默认产品状态 |
|---|---|---|
| MCP | 受管Target、固定Schema目录、Trusted Action调用 | 库实现；按配置和能力显式接入 |
| Skill | 不可执行内容包、来源优先级、渐进读取 | 库实现；内容不自动获得执行权 |
| Hook | 宿主预注册低风险Action、精确摘要授权、持久事件 | 默认未装配 |
| 自定义Executor | 只能实现Trusted Action Definition/Executor端口 | 必须经过Catalog、Policy和Audit |

任何扩展都不能接收Session Store、Secret正文、文件系统对象或裸Executor作为通用能力句柄。

## 12. 失败、取消、超时与恢复矩阵

| 场景 | 权威行为 | 禁止行为 |
|---|---|---|
| Provider零响应传输失败 | 可按显式候选Fallback | 已有任意响应后切换Provider |
| Turn预算耗尽 | 持久FAILED/time_budget_exceeded | 刷新截止时间继续运行 |
| 客户端取消 | 协作取消并持久CANCELLED/保守UNKNOWN | 仅取消Python Task就宣称进程停止 |
| 宿主在副作用后退出 | Route进入unknown并只对账 | 重放非幂等调用 |
| Session结果提交丢确认 | 读取原Plan/Audit/效果后补投影 | 创建第二个Action或Process |
| Workspace漂移 | 执行前失败关闭 | 使用已失效审批继续写入 |
| Process清理失败 | 显式cleanup_failed/unknown | 把非零退出与清理失败混为一谈 |
| 较早版本的Session（含旧Process等待） | 启动前以`product_state_version_unsupported`拒绝且不写库（ADR 0200） | 启动已删除Worker或伪造失败终态 |
| 旧Effect Journal | 不读取；需要时用删除前的Git Revision只读归档（[历史手册](operations/legacy-action-archive.md)） | 当前产品自动导入或消费READY记录 |

## 13. 安全与信任边界

1. Agent Protocol当前是本地stdio边界，不是公网认证协议；
2. Model输出全部为不可信建议，Tool定义、Policy和执行身份由宿主提供；
3. Workspace、状态目录和配置文件不得互相包含，也不得通过链接/Junction逃逸；
4. Secret只以引用持久化，明文仅在Provider/Executor最小内存窗口存在；
5. Container不可用时强隔离能力失败关闭，不回退Host；
6. 网络默认拒绝，允许目标需进入冻结Plan；
7. Approval绑定请求指纹、Plan和资源摘要，批准后变化必须重新规划；
8. 日志、Trace、Metric和诊断包只使用受控字段，不保存代码、参数、路径或Secret；
9. Action Audit是审计摘要，不替代目标系统的效果事实；
10. 历史兼容Codec不提供执行端口。

详细威胁与控制见[威胁模型](threat-model.md)。

## 14. 可观测性与评测

Agent `KernelTelemetry`为Turn、Context、Model、Tool、Approval和Recovery生成低基数信号；可选OpenTelemetry适配器传播
W3C Trace Context。Observer故障不得改变Agent结果。可恢复性、质量和成本由持久Session、Action Audit与Eval报告证明，
不依据“日志看起来成功”。

Eval采用`Task Pack → Run → Campaign → Suite`证据链：Task Pack固定来源Archive、许可证、Git身份、Task和无网检查
Profile；Run固定单任务结果，Campaign重复同一任务，Suite按预先冻结的Case、任务类别、仓库Revision和Campaign指纹聚合
跨任务指标。0.9.2a已验收从完整Campaign与持久Turn生成摘要、计数和可重算率；0.9.2b已验收Wheel内置双语言
Pack、安全Git物化和经正式审批的只读Container检查。0.9.2c Suite Runner的计划先行、单写者、连续Case证据前缀、
显式停止恢复和报告发布恢复已由[CI 35465458256](https://github.com/carrie1988/Harnessix/actions/runs/35465458256)完成六实例验收；它不创建第二套Provider/审批/工具执行链。
0.9.2d1工程数据集已由[CI 35469387988](https://github.com/carrie1988/Harnessix/actions/runs/35469387988)完成固定Container和六实例验收。d2正式Case Adapter实现Revision `a04606b`已由[CI 35479723645](https://github.com/carrie1988/Harnessix/actions/runs/35479723645)完成固定Digest Container与六实例验收：每个固定Run复用现有Agent、Session、产品Trusted Action、Artifact和Grader，Campaign按连续证据前缀恢复。d3实现Revision `505bc53`使用确定性组合器把3仓10 Case映射为20个稳定Run，并复用唯一Suite/Case/Agent/Product Action链验证首Case证据与最终报告两个崩溃窗口；[CI 35483905418](https://github.com/carrie1988/Harnessix/actions/runs/35483905418)完成固定Container验收并[冻结证据](validation/offline-engineering-2026-09-20-v2/README.md)。0.9.2e沿用同一主链，增加默认禁网CLI、私有Provider配置、Pack/Revision/宿主程序校验、Suite与Case执行摘要绑定、每Trial独立Provider和低敏证据发布；模型跳过固定Profile时保留空观测进入严格Grader，不补造测试或旁路执行，Task声明的必需检查仍作为适用失败进入Suite分母。Campaign发布使用最新Run前缀与成本，CLI失败结果只从身份一致的私有状态投影进度。最终修正Revision `fb4a0ea`先由[CI 35491527318](https://github.com/carrie1988/Harnessix/actions/runs/35491527318)完成六实例验收；新Suite随后完成20/20真实Trial，记录81次模型请求、318,478输入Token、12,148输出Token和CNY 1.46828完整已知成本。任务成功与测试通过均为0/20，原始失败已[冻结为低敏证据](validation/provider-engineering-2026-09-20-v1/README.md)，关闭Revision `6dd391a`再由[CI 35492831821](https://github.com/carrie1988/Harnessix/actions/runs/35492831821)完成六实例验收，因此0.9.2e和0.9.2关闭，但该结果不表示模型具备可用编码成功率。全部公开证据均不复制Prompt、回答、工具正文、Diff或路径。详细边界见[0.9.2e设计](changes/m09-2e-controlled-real-provider-baseline.md)和[ADR 0088](adr/0088-controlled-real-provider-suite-baseline.md)。

测试分为合同、Reducer、集成、故障注入、旧版本升级、三平台、真实Container、Provider Smoke、Coding Eval和文档/Mermaid
门禁。0.9.1f3删除PostgreSQL旧服务后，CI不再启动旧Journal服务，当前矩阵为Linux Python 3.12/3.13、macOS、Windows、
固定镜像Container和Documentation。

## 15. 部署拓扑与平台边界

```mermaid
flowchart LR
    Terminal[本地终端] --> Client[harnessix code / agent]
    Client -->|子进程stdio| Server[harnessix agent-server]
    Server --> State[(私有状态目录)]
    Server --> Workspace[(用户Workspace)]
    Server --> Provider[外部Provider HTTPS]
    Server --> Engine[可选Docker/Podman]
```

- macOS/Linux：原生只读文件端口；满足no-follow条件时可广告Workspace Patch；
- Windows：原生Handle读取；新增本地固定NTFS文件事务候选，复用同一审批、Lease、CAS和发布FSM，非支持卷省略Patch。
  接线、完整时序及失败边界见[原生NTFS文件事务详设](changes/m09-r4-windows-native-file-transactions.md)；原生Git、安装升级和R4整体不因此关闭；
  [固定源码验证报告](validation/windows-native-file-transactions-2026-09-28-v1/README.md)登记原生文件事务专项和双Python回归，不把它们扩展为完整三平台商业支持；
- Container Process：要求固定镜像Digest、Engine能力、Owner、资源/网络策略和Secret证明；
- 正式Wheel、安装器、签名、SBOM、升级/卸载和Beta证据属于0.9.5；
- 旧PostgreSQL Journal不是1.0依赖，只有外部归档流程；
- stdio Writer故障会唤醒仍在等待stdin的主协程；同步I/O守护线程允许有界退出，但不声明底层系统调用已被强制中断。

## 16. 源码包边界（28个）

| 包 | 单一职责 | 主要下游 |
|---|---|---|
| `agent` | Turn状态机、调度、审批、取消与恢复 | session/models/context/tools/trusted_actions |
| `app_server` | Agent应用服务与stdio生命周期 | protocol/agent |
| `artifacts` | 有界正文、归属、分页、TTL | session/thread/processes |
| `context` | Source、预算、视图和Compaction | agent/models |
| `delivery` | Workspace事务和Git交付 | workspace/execution |
| `domain` | 最小共享值类型与错误信号 | 无基础设施下游 |
| `execution` | 不可变Plan和批准检查点 | workspace/sandbox/secrets |
| `mcp` | 受管连接、目录和Tool Action | trusted_actions |
| `models` | Provider合同、适配器与用量 | 外部SDK |
| `observability` | Trace/Metric/日志抽象与OTel | 可选OTel SDK |
| `patches` | 精确编辑算法`apply_exact_edits`与`ExactEdit`合同（ADR 0200删除受管副本Patch的历史合同） | domain/tools |
| `processes` | 固定Host Runtime与跨平台Supervisor/Owner | execution/workspace/secrets |
| `product_actions` | 把命令、进程、补丁与扩展装配成Trusted Action并执行；Action运行时的生命周期与启动恢复 | product_state/product_config/trusted_actions/processes |
| `product_config` | 配置合同、编解码、存储与向导 | domain/models/workspace |
| `product_runtime` | 产品组合根：启动前检查、Provider装配、Agent上下文与工具视图、stdio服务 | product_actions/product_state/product_config/agent/app_server |
| `product_state` | 状态目录的独占锁、Session密钥、停机备份与恢复、旧数据预检 | product_config/session/artifacts |
| `product_ui` | TUI状态、Controller和子进程Client | sdk |
| `protocol` | Agent Protocol合同、Projection和Server | agent/app_server |
| `sandbox` | 容器、网络、资源与能力证明 | execution/processes |
| `sdk` | Agent Client与Transport | protocol/app_server |
| `secrets` | Secret引用解析、最小注入与脱敏 | models/processes |
| `session` | Event Log、Snapshot、迁移、运行时Owner，以及共库容量/Plan/Backup/Restore | SQLite |
| `skills` | 内容包目录、加载与访问账本 | trusted_actions |
| `smoke` | Provider/产品Smoke合同与CLI | models/agent/session |
| `thread` | Thread持久模型、事件归约、审批指纹与执行作用域 | domain与各包的合同模块 |
| `tools` | Workspace只读与Git读工具 | agent/workspace/processes |
| `trusted_actions` | 统一Route、Policy、Approval、Audit、Reconcile | execution/专用Executor |
| `workspace` | 路径、Snapshot、Lease和平台文件端口 | OS |

根级`cli.py`、`agent_cli.py`和`__main__.py`只负责命令分发；`file_lock.py`提供受限文件锁；`licensing.py`输出许可信息；
根包不导出旧Action合同。

产品包之外另有两个不随wheel发布的包：`packages/evalkit`（系统无关的评测证据合同与汇总，不导入`harnessix`）和
`packages/harnessix-evals`（Coding Eval任务、评分、Campaign、Suite与成本核算，见[Evals模块设计](modules/evals.md)）。

## 17. 关键接口与数据结构

| 接口/结构 | Owner | 说明 |
|---|---|---|
| `AgentRuntime` | agent | 唯一Turn执行宿主；持久状态只经Session端口提交 |
| `AgentProtocolServer` | protocol | 严格JSON-RPC方法、Frame和错误边界 |
| `AgentApplicationService` | app_server | 命令幂等、投影和长轮询协调 |
| `SQLiteStoreMaintenance` | session | 静默维护窗口内的容量、Plan、Backup、批次与Restore；非公共控制面 |
| `ModelProvider` | models | 流式Provider中立事件 |
| `ContextPlanner` | context | 构建带检查记录的有界模型输入 |
| `ToolGateway` | agent | 内核唯一的工具入口，分直接层与受管层（ADR 0207） |
| `DirectToolSource` | agent/tools | 网关直接层：宿主可信的只读工具，在Thread/Turn/Call Workspace作用域内直接执行 |
| `TrustedActionGateway` | agent/trusted_actions | 网关受管层：有副作用的Action的统一端口 |
| `TrustedActionRouter` | trusted_actions | Plan、Policy、Approval、Audit、Execute/Reconcile |
| `ExecutionPlanV2` | execution | 冻结执行参数和全部能力摘要 |
| `ProcessSpec/ProcessLease` | processes | 受监督进程意图与持久生命周期 |
| `WorkspaceTransactionPlan` | delivery | 多文件原子交付计划 |
| `ProductConfigV2` | product_config | Provider/Profile/Secret引用和产品组合 |

## 18. 核心伪代码

```text
start_product(config, workspace, state):
    preflight = inspect_without_side_effects(config, workspace, state)
    require reload(config).digest == preflight.digest
    recover_previous_routes_by_exact_binding(reconcile_only=True)
    owner = build_candidate_product(preflight.capabilities)
    atomically_activate_product_and_action_snapshots()
    open_agent_protocol_last(owner)

execute_high_risk_call(thread, turn, call):
    route = gateway.prepare(call, trusted_context)
    persist immutable plan and policy decision
    if approval_required: persist WAITING_APPROVAL and stop
    require current approval matches exact route fingerprint
    outcome = router.execute_once(route)
    if outcome uncertain: persist UNKNOWN
    persist audited result before continuing model loop

recover_route(route):
    if route.state in {running, reconciling}: persist unknown
    if route.state == unknown: reconcile once by stable external identity
    never call execute during startup recovery
```

## 19. 源码与测试阅读路径

1. [产品组合根](../src/harnessix/product_runtime/server.py)与[Product Runtime模块](modules/product-runtime.md)、[产品配置模块](modules/product-config.md)；
2. [协议合同](../src/harnessix/protocol/contracts.py)、[App Server](../src/harnessix/app_server/server.py)和
   [Agent SDK](../src/harnessix/sdk/agent_client.py)；
3. [Agent Runtime](../src/harnessix/agent/runtime.py)、[Reducer](../src/harnessix/thread/reducer.py)和
   [Session Store](../src/harnessix/session/sqlite.py)；
4. [Trusted Action Router](../src/harnessix/trusted_actions/router.py)、[Execution Plan](../src/harnessix/execution/contracts.py)；
5. [Process Supervisor](../src/harnessix/processes/supervisor.py)、[Workspace](../src/harnessix/workspace/)与
   [Delivery](../src/harnessix/delivery/)；
6. [产品收敛门禁](../tests/governance/test_product_runtime_convergence.py)；
7. [工程Eval v1数据定义](../benchmarks/taskpacks/harnessix-engineering-v1/definition.json)、
   [当前v2数据定义](../benchmarks/taskpacks/harnessix-engineering-v2/definition.json)、
   [确定性生成器](../scripts/generate_engineering_task_pack.py)和
   [Task Pack物化器](../packages/harnessix-evals/src/harnessix_evals/task_pack_materializer.py)、
   [Trial产品链](../packages/harnessix-evals/src/harnessix_evals/task_pack_trial.py)和
   [Case Adapter](../packages/harnessix-evals/src/harnessix_evals/task_pack_execution.py)。

更细文件级路径见[源码阅读地图](guides/source-reading-map.md)，测试分层见[测试与Eval规范](testing-and-evals.md)。

## 20. 当前限制、风险与后续路线

| 风险/缺口 | 当前控制 | 后续切片 |
|---|---|---|
| 三平台发行物未完成 | 源码与CI矩阵验证 | 0.9.5 |
| 长会话容量和退化尚未完成发布基线 | 0.9.3a已限制传输；0.9.3b已实现持久容量、Plan-first保留和备份恢复；0.9.3c已实现Action Owner、Deadline和只对账恢复；物理空间、扫描规模与完整Soak仍缺 | 0.9.3d |
| 多仓库Eval真实基线成功率为0% | 固定北京模型已完成20/20 Trial并冻结完整Token、成本和失败证据；不以基础设施完成掩盖0/20任务成功与0/20测试通过 | R3失败归因与有限认证质量门禁 |
| 真实攻击面覆盖不足 | 威胁模型、路径/Secret/网络门禁 | 0.9.4 |
| 默认产品扩展面仍有限 | 显式组合、能力证明、失败关闭 | 0.9.1/0.9.4 |
| 历史Process事件仍占当前模型 | 只读Codec与稳定拒绝错误 | 后续兼容清理窗口 |
| 旧数据库含敏感正文 | 离线归档、不自动迁移、0600输出 | 运维保留策略 |

0.9.1f3关闭了双产品结构，但不等于Harnessix Code已经达到1.0。正式发布仍要求固定Eval/Soak阈值、安全供应链、
签名制品、升级回滚、Beta Dogfooding和最终Go/No-Go证据。

## 21. 变更记录

| 版本 | Revision | 日期 | 变更 |
|---:|---|---|---|
| 90 | ADR 0203 | 2026-12-05 | `product_config`按职责拆成四个包（`product_config`、`product_state`、`product_actions`、`product_runtime`，依赖单向）；源码包边界表与元数据的`modules`同步为实际的28个包：加入三个新包与此前漏列的`thread`，删除已不存在的`hooks`，元数据里删除已移出产品包的`evals`、补上`patches`；分层图里的产品组合根与扩展节点同步 |
| 89 | ADR 0200增量 | 2026-11-30 | 源码包边界表：`patches`只剩精确编辑算法与`ExactEdit`，`artifacts`不再依赖`patches` |
| 77 | `33fcf02a5dc7b9a4fc6ca6afaa0956b47180b2d6` | 2026-09-22 | 修复Action恢复扫描的Session初始化顺序；0.9.3c由CI 35691402329六实例验收关闭 |
| 76 | `0bc942bce8aeb22747a06515732936d1a312cd02` | 2026-09-20 | 0.9.3c在唯一Coding Agent组合根增加双层Action Owner、持久Operation Deadline、只对账恢复与跨Store完整性扫描；独立HTTP/Worker保持删除 |
| 75 | `cb3f3ea834624d5a8f84396952eba212650065d1` | 2026-09-20 | 0.9.3b在单一Coding Agent内部增加Session共库低敏容量、不可变Plan、保守禁删、批次崩溃恢复和Plan绑定备份/Restore；不新增服务或自动Vacuum |
| 74 | `f11359447f3bc68ffb97a100bb8b4bbcc1a891e5` | 2026-09-20 | 0.9.3a在单一Coding Agent拓扑内增加协商stdio背压、迟到Response共享容量、Writer故障唤醒、取消安全Close和低敏资源快照 |
| 73 | `fb4a0ea8f7ffcd14113212fb77b2028143af9914` | 2026-09-20 | Revision与CI关闭真实Suite测试分母、最新状态和可信失败进度修正；固定北京模型完成20 Trial并冻结CNY 1.46828、任务/测试0/20的低敏证据，0.9.2关闭 |
| 72 | `pending` | 2026-09-20 | 登记第二轮真实Provider运行完成20 Trial和CNY 1.44998已知成本后暴露的空测试分母、Campaign旧State覆盖及CLI零进度问题；收敛必需测试失败、最新状态提交和可信失败进度语义，新Suite待修正CI后建立 |
| 71 | 基于`871a3d8148a1ee2293344ee10f5035906e2c9fa7`的纠正候选 | 2026-09-20 | 控制面候选由CI 35487023147完成六实例验收；首个真实Trial发现缺失Profile被误报为Runner故障，登记空Observation严格评分、完成状态兼容与不重开Provider边界；完整Suite仍待修正CI后重建 |
| 70 | 基于`2983898358e6beb0dfb182dc80b5a85341c97d77`的候选实现 | 2026-09-20 | 登记0.9.2e默认禁网、私有真实Provider配置、宿主/恢复绑定、每Trial独立Provider和低敏证据发布；真实运行与CI待验收 |
| 69 | `505bc537f74bd59e891c605ff4114856991f1783` | 2026-09-20 | 工程Pack v2完整20 Trial由CI 35483905418完成固定Container、双Suite提交恢复和脱敏证据验收；关闭0.9.2d3/d，真实Provider基线仍属e |
| 68 | 基于`d5142c8da41356a3f7b5a740b23865e9e42e4798`的候选修正 | 2026-09-20 | 记录首轮完整Suite识别出的v1 Test Case未跟踪文件缺陷；保持v1不可变并新增产品Workspace Patch与Grader兼容的v2，d3固定Container复验及证据冻结仍待完成 |
| 67 | 基于`9df1c53222709ac98b99156a7aabd936d9351b81`的候选实现 | 2026-09-20 | 登记0.9.2d3确定性20 Trial组合、唯一Agent/Product Action链复用、双Suite提交窗口恢复和脱敏证据CI；固定Container验收待完成 |
| 66 | `a04606b829e6c4a32935b81c8ccc86ee5802d918` | 2026-09-20 | 0.9.2d2正式Case Adapter由CI 35479723645完成固定Digest Container和六实例验收；d3完整20 Trial离线Suite仍未完成 |
| 65 | 基于`205ee0c3d482d6adbc6cd5642b9d8f4ed9c3c74b`的候选实现 | 2026-09-20 | 登记0.9.2d2正式Case Adapter、唯一Agent/Product Action链、受限自动审批、双报告窗口恢复与固定Container CI待验收边界 |
| 64 | `ee4d0db757d0371656934254aaaee0c1a56cfab0` | 2026-09-20 | 0.9.2d1的3仓10 Case工程数据集、确定性生成、Review源码证据和固定Container链由CI 35469387988完成六实例验收并关闭 |
| 63 | `0245d117adc7c385a4e42de4e023fd0d22bbb1cd` | 2026-09-20 | 登记0.9.2d1的3仓10 Case工程数据集、确定性生成与Review源码证据候选，保持单一Coding Agent/Trusted Action拓扑 |
| 62 | `ffd3db4e83a807ab3029c479fb4650216240b4f7` | 2026-09-20 | 记录0.9.2c由CI 35465458256完成Linux双版本、macOS、Windows、固定镜像Container与Documentation六实例验收并关闭 |
| 61 | `17e20691cf38c5dd1e2130de5f31c002dd6ac261` | 2026-09-20 | 登记0.9.2c计划先行、单写者Suite Runner、连续证据前缀、显式停止恢复和零Case重放实现候选 |
| 60 | `608c07a54543f436651aa4e55141acb7f76021fc` | 2026-09-20 | 记录0.9.2b由CI 35461708961完成Linux双版本、macOS、Windows、固定镜像Container与Documentation六实例验收并关闭 |
| 59 | `92c62d428f51e9b40745f04f3bf0b820dbed1797` | 2026-09-20 | 登记0.9.2b内置不可变Task Pack、固定Git物化、Profile投影和双语言真实容器检查候选 |
| 58 | `d42ab6c9c55f7f62da0fe8dade6455bd0b1f0373` | 2026-09-20 | 记录0.9.2a Suite与Transcript证据由CI 35456635653完成六实例验收，Task Pack、Runner和真实基线仍未完成 |
| 57 | `459bc4de3e60bf92ed570fa99bdc39b948689591` | 2026-09-20 | 登记0.9.2a多仓库Suite与脱敏Transcript证据候选边界 |
| 56 | `a81868cae5b8092d565a6f465e8a9441b0e1c67b` | 2026-09-20 | 记录单一Coding Agent架构由CI 35453082992完成Linux双版本、macOS、Windows、Container与文档全矩阵验收 |
| 55 | `296650216e5ec0f6819d4fb607e297b988a956a7` | 2026-09-19 | 物理删除独立Action HTTP/Worker体系，重写26包单一Coding Agent架构、历史只读兼容和归档边界 |
| 54 | `89485f321b1a0f73a2e552818298c24b30e3cb3e` | 2026-09-19 | 历史Eval迁入Trusted Action并通过全矩阵验收 |

## 当前运行模型凭据与Artifact公开边界

单一Coding Agent组合根捕获所选模型Profile链原材料，Agent通过纯端口检查结果；Artifact全文经原Scope保护并与Session引用同事务写入，所有正文消费入口复验。没有恢复独立Action Plane HTTP/Worker。无Key独立库沿用运行Epoch；有Key产品由Migration 0030认证新正文并允许同Key合法重启，旧NULL仍拒绝。历史Session和其他公开出口仍属发布开放工作。

完整架构、接口、数据与失败语义见[产品公开边界详细设计](changes/m09-4a-product-publication-boundary.md)，对应[ADR-0096](adr/0096-product-credential-and-artifact-publication-boundary.md)。


## 原输入、持久事实与命令公开边界

Runtime在原用户字段进入接受事务、问答事务和批准审计前复用纯保护端口；App Server完整原命令参数
先于协议账本Claim检查，原缓存和新结果在公开前检查。原正文、幂等身份、Hash、Schema和CAS顺序不变。
完整边界与源码映射见[输入持久前与回执详设](changes/m09-4a-input-persistence-boundary.md)。
模型出站拒绝不能代替入站保护；当前有限材料检查也不授予旧历史或跨重启对象授权。
原始JSON-RPC id和动态校验path由[原帧边界](changes/m09-4a-protocol-frame-publication.md)统一保护；
只读查询、Replay和动态错误在完整UTF8原字节发布点检查，握手保护通过后再原子提交候选。
旧未登记历史、内部聚合/Store权限和保护器丢失后的SDK相关ID可用性仍独立开放，不宣称全部出口安全。


## 导出查询原DTO保护与Session宿主绑定

六查询在Store/Reader/恢复与Live信号注册之前检查完整原Params，原DTO及稳定错误在返回之前检查；
恢复回调晚于完整公开快照检查，取消/拒绝/关闭竞态不新增后台Turn。Runtime.store、查询Session、
Artifact Reader.session在构造时要求同一对象，拒绝早于Workspace解析及Delta订阅。
未新增Schema、数据库或服务；内部Replay候选不构成授权，50ms长轮询只在最终返回点执行完整公开检查。

完整架构、五图、字段、接口、错误/取消/恢复、部署和源码导航见[查询边界详设](changes/m09-4a-query-publication-boundary.md)。
旧未登记历史与旧Artifact无Seal、全部Provider、Key保护备份/维护、内部聚合/Store权限和自定义Request Store物理身份仍开放，不宣称0.9.4a完成。


## 认证历史与独立持久密钥

Event Seal、真实SQLite认证和默认Root独立本机Key已实现；未知未证明旧历史在默认Root失败关闭，不补签。总体方案覆盖事件链、派生投影、Artifact、独立Key Backend及备份，不能以普通SHA或扫描当前凭据补签旧行。
完整现行状态及总体/详细设计见[认证历史详设](changes/m09-4a-authenticated-history-and-seal.md)。

## 显式认证SQLite Session合同

[完整设计](changes/m09-4a-authenticated-sqlite-session.md)接入独立Binding、Migration 0029、新事件CAS同事务Seal、认证前缀与派生Checkpoint。
Snapshot、重放、恢复、Fork、重建和Artifact混合事务中的Session事实均已测试。
默认Root与独立本机Key Backend已实现；Windows原生验收尚待实际平台记录。新Artifact正文与二进制由Migration 0030同事务持久认证，旧NULL仍拒绝；备份迁移、三平台正式部署与整体0.9未完成。

## 默认产品托管Session Key与原库准入

[总体与详设](changes/m09-4a-managed-session-key-and-root.md)定义独立Key与默认Root强制认证、
闭合Codec、POSIX/Darwin ACL及Windows用户DPAPI/原生Owner-DACL、唯一线程取消结算。
默认Root先验证原Key及Session再构造Provider；旧库无Key、未证明原历史、缺Key或损坏不生成替代身份。
Key不入Workspace、DB或公共配置；自有副本退出清零。Windows实际测试、Key备份/维护CLI、
新Artifact跨重启原正文来源认证见[总体与详设](changes/m09-4a-authenticated-artifact-body.md)；旧行、完整恢复、物理DB归属、全部Provider/Owner/SDK/MCP及整体0.9仍未关闭。

### 完整停机备份与候选验真

正式`state backup/verify`复用根外Owner和原Key证明，捕获六库、可选Process事实及Blob；
全部库保留写锁、SQLite Backup、私有有界文件端口、原Schema/MAC/引用只读核验和独立本机回执
见[总体及详细设计](changes/m09-r1-product-state-backup.md)。既有领域Store的只读分支不初始化或补签。
备份不是第二个服务；共享只读SQLite端口只依赖标准库，不改变Agent Runtime和Action执行链。
整体Root恢复、根外Journal及启动前未决保护见[完整恢复详设](changes/m09-r1-product-state-restore.md)。
Windows端口不等于默认产品完整原生验收，R1/R4整体仍开放。

### 整体恢复的根外意图与明确结算

恢复是单一Coding Agent的离线状态生命周期，不增加Action Plane或后台恢复服务。
Root Owner覆盖缺失窗口；有界私有候选沿原Manifest和回执验真；
Plan/Pointer/粘性回退/Result记录位于原Root外，状态机只按实际对象身份执行必要Rename。
正常产品启动在任何Root/Key/Store初始化之前拒绝活动指针，恢复不构造Executor或操作历史PID。
详见[整体恢复架构、时序及数据流](changes/m09-r1-product-state-restore.md)。

## Windows Git读取与原状态融合

原生Git读取候选遵循同一Coding Agent目录：Read Backend → 固定Git Read Runtime →
既有Windows Process Owner/Job。完整只读Plan及原签名Lease/输出进入现有私有Root，
不新增独立Git服务或状态拓扑。所有平台查询前拒绝可执行Filter及外部Include，
默认产品启动仅观察旧Git查询，不重放。系统、时序、数据流与Host Guarded约束见
[Windows Git读取详设](changes/m09-r4-windows-native-git-read.md)。
原生焦点验收、真实模型质量、脱离源码安装升级和真实用户Beta仍须分别确认。


## 当前类型化拒绝与协议升级

合法完整模型响应中的未登记工具调用产生独立、不可执行的拒绝事实，不转换为普通工具、不创建审批。
两Provider先验证全调用组结构，Runtime在流正常关闭后以一个CAS提交调用及固定拒绝结果；
原Usage独立记账，纠正步骤继续消费原预算。认证Session、Context/Fork、公共投影和SDK/UI共享这一事实，
不增加独立Action服务或第二个执行入口。

当前合同为Provider v4、Agent Event/Thread v21、Fork v2、Agent Protocol 2.0及migration31。
六份受影响公共Schema为v2；未变化的公共Thread等结构仍保留v1，结构版本不等同连接协议版本。
原Schema、旧事件与MAC保持原字节；旧1.0客户端在握手时明确失败。升级Server、SDK、CLI/UI必须使用匹配候选，
回退使用完整匹配备份，不降写新历史。详见[完整详细设计](changes/m09-r3-unknown-tool-recovery.md)。
离线、安装态组件验证与真实编码质量是不同门禁，R3真实Trial、R4完整Git写链及三平台原生编码仍需独立验收。

## 原运行时锁归属与私有验证合同

Thread 锁继续位于单一 Agent Runtime 原集合；实际 acquire／release 绑定当前 Task，
同步私有检查不接受外来布尔证明、不新增执行权限，详见
[原锁归属详设](changes/m09-r4-runtime-thread-lock-ownership.md)。
Git Ledger 与审批历史 Reader 现强制消费原连接活动 context 中的
[Runtime Thread 绑定](changes/m09-r4-git-runtime-thread-scope.md)。
调用方先持原锁，绑定冻结实际 Runtime、Session、Gateway、Router、Artifact 和本次 acquire 代际；
U 验证子 Task 只能观察原父 Task 仍持锁，不能借用 SQL 窗口。
prepared 发布另外核对目标 Thread，全集回读仍认证全部关联而非仅筛选当前 Thread。
该内部接线不自动获取锁、不拦截任意裸 SQL，调用方窗口须覆盖 COMMIT／ROLLBACK；
默认 Git 分派、实际 DB FD 与末端 Ref／配置一致性仍独立开放。

验证宿主预算合同为封闭版本：v1 的 70／40 与 v2 的 60／38。
两者沿同一独占 Owner、旧请求前缀和原 Guard，不自动授权、不改变产品公开协议，
详见[版本化预算合同详设](changes/m09-r3-reverification-budget-v2.md)。
