---
doc_type: module-design
status: current
version: 22
code_revision: 829fb0dcbd03f87f0349fd76227b4f5e0912c442
owners:
  - core
modules:
  - app_server
related_adrs:
  - docs/adr/0009-app-server-protocol.md
  - docs/adr/0070-agent-protocol-v1-boundaries.md
  - docs/adr/0071-headless-app-server-and-sdk-lifecycle.md
  - docs/adr/0072-durable-interaction-and-pull-live-stream.md
  - docs/adr/0080-capability-proven-product-action-composition.md
  - docs/adr/0089-bounded-local-transport-lifecycle.md
  - docs/adr/0168-host-overhead-per-model-step.md
related_tests:
  - tests/app_server/test_events_wake.py
  - tests/app_server/test_budget_mapping.py
  - tests/app_server/test_server_sdk.py
  - tests/app_server/test_agent_cli.py
  - tests/app_server/test_agent_cli_thinking.py
  - tests/product_runtime/test_server_and_cli.py
  - tests/protocol/test_requests.py
supersedes: []
---

# App Server模块设计

## 当前增量：握手结果带上连上的MCP Server跳过的工具（ADR 0127第3版）

- `AgentProtocolServer`新增仅限关键字的构造参数`skipped_mcp_tools`（默认空元组），与`unavailable_mcp_servers`
  一样经[`prepare_initialization`](../../src/harnessix/app_server/handshake.py)原样写入
  `InitializeResult.skipped_mcp_tools`。App Server不解释其中的错误码，也不因此改变方法表或能力。

## 当前增量：握手结果带上启动时没连上的MCP Server（ADR 0127第2版）

- `AgentProtocolServer`新增仅限关键字的构造参数`unavailable_mcp_servers`（默认空元组），握手时经
  [`prepare_initialization`](../../src/harnessix/app_server/handshake.py)原样写入`InitializeResult.unavailable_mcp_servers`。
  App Server不解释其中的错误码，也不因此改变方法表或能力。
- 方法表的计算提成模块函数`_connection_methods(service)`：协议固定方法，装配了Artifact读取端口时加上`artifact/read`，
  按字典序排列；行为不变。

## 当前增量：压缩进度同样按能力过滤（ADR 0167）

- [`preview_streams.PreviewStreams`](../../src/harnessix/app_server/preview_streams.py)把压缩进度（`compaction_progress_item_id`）与生成进度归为同一能力`progress`：声明`generation_progress`的客户端（终端界面）才收到，`harnessix exec`与默认SDK客户端收不到，否则会把进度行当成助手正文显示。回归见`tests/agent/test_compaction_progress.py`。

## 当前增量：Turn等待客户端或结束时立即唤醒长轮询（ADR 0168）

- `events/next`原先只在文本增量到达时被唤醒，审批请求要等下一次50毫秒定时重读才交给客户端；自动审批的
  客户端每次审批平均多等约25毫秒。现在[`ThreadSignals`](../../src/harnessix/app_server/query_runtime.py)
  订阅Session的追加通知（[`AppendSignal`](../../src/harnessix/session/append_signal.py)）：追加提交后，活动Turn
  处于`waiting_approval`、`waiting_input`或Thread已没有活动Turn时，置位该Thread的信号，长轮询立即重读并返回。
- 其余追加（状态变化、Tool结果等）不唤醒，仍由50毫秒重读成批取走：每次提交都唤醒会让客户端为每个事件
  多发一轮请求，与Turn争用事件循环。
- 通知只催促重读。返回的内容仍取自存储并过公开输出检查；定时重读保留，通知丢失只晚一个周期。
- `_delta_events`更名为`_signals`，仍是“Thread → `asyncio.Event`”的映射，只有等待过的Thread才有条目。

回归见[长轮询唤醒](../../tests/app_server/test_events_wake.py)。

## 当前增量：薄CLI给思考预览加标注

- 薄CLI（[`agent_cli.py`](../../src/harnessix/agent_cli.py)，`harnessix exec`的过程文本由它输出）此前把思考预览增量与正文增量一样直接写出：没有标注；思考预览没有对应的Item，也就没有Item结束事件来换行，下一条输出（如“工具开始：read_file”）接在同一行。
- 现在由`LabelledThinkingConsole`包装实际的Console：思考预览的每一行以“思考：”开头，空行不输出；其后的任何输出（正文增量、事件行、向人提问）之前先结束未写完的思考行。正文增量与其他输出不变。
- 思考预览用[`protocol.delta_streams.is_reasoning_delta`](../../src/harnessix/protocol/delta_streams.py)识别，薄CLI仍只依赖SDK与公共协议。
- 回归见`tests/app_server/test_agent_cli_thinking.py`。

## 当前增量：预览流按能力过滤（ADR 0156）

- [`preview_streams.PreviewStreams`](../../src/harnessix/app_server/preview_streams.py)记录一个连接声明了哪些预览流：`reasoning`（思考预览）与
  `progress`（生成进度）。两者都复用正文Delta通道，都只在客户端同时声明`item_deltas`时生效。握手结果`PreparedInitialization.previews`、
  `AgentProtocolServer.previews`与`AgentApplicationService.next_events(previews=...)`传递的是同一个对象，取代原来的`reasoning_deltas_enabled`与`include_reasoning`。
- `PreviewStreams.visible(page)`按约定的条目身份滤掉没有声明的预览增量；未声明的客户端若收到进度行，会把它当成助手正文显示。
- 进度增量会结束一次长轮询；对未声明的连接，过滤后是空页，客户端随即重新轮询（每秒至多一次，只在模型生成期间）。
- 回归见`tests/agent/test_generation_progress.py`（过滤的四种组合，以及经协议的端到端用例）。详见[ADR 0156](../adr/0156-generation-progress-and-live-usage-estimate.md)。

## 当前增量：思考预览按能力过滤（0.10.0b9）

- 握手记录`reasoning_deltas`；`events/next`对未声明该能力的连接按约定身份滤掉思考预览增量（现由`PreviewStreams.visible`完成，见上一节），正文增量与原有长轮询行为不变。

## 当前增量：类型化工具拒绝与配套协议升级

握手输入协议版本为严格有界字符串1～32，合法字符串再精确比较2.0。旧1.0返回 unsupported_protocol_version且连接保持NEW；坏类型/空/过长返回 invalid_params。原身份、能力、帧预算和无await发布复核不变。

完整契约、流程/时序/数据流、异常、迁移与回退见[专项详细设计](../changes/m09-r3-unknown-tool-recovery.md)。
对应回归见[验证用例](../../tests/app_server/test_handshake_protocol_v2.py)。此增量不构成R3真实编码质量或R4完整Git交付通过。
以下历史版本小节用于解释演进；新写版本与新连接行为以此节及现行摘要为准。

## 1. 模块摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/app_server`](../../src/harnessix/app_server/) |
| 当前职责 | 把Agent Protocol连接转换为既有Agent Runtime调用；管理单连接握手、方法分派、错误清洗、写命令账本顺序、后台Turn驱动、持久Replay、Live Delta缓冲、Artifact授权分页和本地stdio JSONL生命周期 |
| 非职责 | 不定义公共协议Schema，不实现Agent Loop或Reducer，不直接执行Tool，不构造Provider/配置/Session Migration，不管理SDK子进程，不提供远程网络监听、身份认证、多租户授权或完整TUI |
| 上游调用者 | Product Config组合根、进程内SDK Transport、stdio子进程客户端和测试宿主 |
| 下游依赖 | Protocol合同/Codec/投影/请求账本、`AgentRuntime`、`SessionStore`、可选`ArtifactPageStore`与`ArtifactAccessScope` |
| 持久化 | 模块自身不拥有独立数据库；命令终态写`ProtocolRequestStore`，Agent事实写`SessionStore`，Artifact由外部Store拥有 |
| 连接模型 | 一个`AgentProtocolServer`对应一个逻辑客户端连接；当前正式传输为单客户端stdio JSONL |
| 默认产品能力 | `run_product_stdio`装配固定Workspace、Provider Bundle、认证Session、共享Artifact Store、Coding Tool Runtime、受管Patch、Agent Runtime和Scoped Artifact Reader；Process/MCP/Skill/Hook按正式配置显式装配 |
| 平台 | App Server逻辑平台中立；macOS/Linux使用POSIX端口，Windows使用原生Handle读取及NTFS文件事务；平台实现与专项通过不代表完整商用平台认证 |
| 代码版本 | `184fb125f6159de4202a64a525f6b5cc99f0ab97` |
| 当前完成度 | Headless本地闭环、断线恢复、并发长轮询、协商Pending/Outbox背压、Writer故障唤醒、有界关闭和Thread列表有界页读取已实现；Server侧Replay二次收紧、全局Delta内存上限、远程安全、可观测性和Replay大规模索引尚未完成 |

原封套准入、完整响应UTF8协商限额和纯握手候选提交已实现，有限当前材料检查不构成历史授权。

本文是[`frame_publication.py`](../../src/harnessix/app_server/frame_publication.py)、
[`handshake.py`](../../src/harnessix/app_server/handshake.py)、
[`command_runtime.py`](../../src/harnessix/app_server/command_runtime.py)和[`server.py`](../../src/harnessix/app_server/server.py)、
[`service.py`](../../src/harnessix/app_server/service.py)、
[`stdio.py`](../../src/harnessix/app_server/stdio.py)、
[`artifacts.py`](../../src/harnessix/app_server/artifacts.py)和
[`__init__.py`](../../src/harnessix/app_server/__init__.py)的当前事实源。线上字段、严格帧、公共投影、
Replay游标和命令账本详见[Protocol模块设计](protocol.md)；Agent状态与恢复详见
[Agent Runtime模块设计](agent.md)；客户端传输、响应归并与重连责任详见[SDK模块设计](sdk.md)。

## 2. 需求背景

Coding Agent的Headless入口不能只是把JSON字段直接转发给`AgentRuntime.run_turn`。连接、请求、领域事实、
后台执行和进程退出分属不同生命周期，任意一步崩溃都可能导致响应丢失、Turn未驱动或副作用重复。
App Server存在的核心原因是建立一层薄而正式的应用边界，解决以下问题：

1. 未初始化客户端不得执行领域命令，版本和能力必须在副作用前协商；
2. 一条连接上的长轮询不能阻塞审批、提问、Steering、取消和查询；
3. 多个并发Request可以乱序完成，但stdout帧不能交错；
4. 写命令必须先Claim幂等键，再提交领域事实，再保存公开结果，最后启动后台执行；
5. 响应丢失或进程重启后，同一命令应重放原结果并恢复尚未调度的Turn；
6. 客户端断开不应丢失Session事实，也不应把Live Delta误当作恢复事实；
7. 慢客户端、输出损坏、EOF和关闭必须有界收敛，不能长期阻塞Agent状态持久化；
8. Artifact读取必须重新绑定Thread和当前Workspace能力，不能让客户端直接提交Scope或打开SQLite；
9. 产品固定Workspace与可复用库模式需要明确区分，不能把测试中的宽松装配当作默认产品权限；
10. 协议错误、领域稳定错误和未预期异常必须分层映射，避免原始异常直接进入客户端。

## 3. 设计目标、非目标与关键术语

### 3.1 当前设计目标

1. `AgentProtocolServer`只管理连接状态、协议方法和错误映射，不复制Agent状态机；
2. `AgentApplicationService`只编排协议账本、Runtime、Session投影和后台Task；
3. 写命令固定执行`claim → operation → complete → after_result`；
4. 同一服务中每个Turn最多保留一个活动后台Task；
5. `events/replay`始终读取持久Session，`events/next`优先持久事实再返回Live Delta；
6. Live Delta按Thread最多缓存1000条，溢出显式返回`liveGap`；
7. stdio在READY前串行，在READY后以Semaphore限制并发Request；
8. 所有出站协议帧经单Writer Task写入和Flush；
9. 正常解码路径中Notification不产生Response，Request产生恰好一个Response；Closing/Closed的前置分支是当前已登记例外；
10. EOF触发服务关闭，后台Turn宽限期后取消并由Runtime形成确定终态；
11. 默认产品只在配置、Provider、Session、Tool和Runtime全部成功后激活配置并开放stdio；
12. Artifact能力只在安全Reader真实装配时广告。

### 3.2 明确非目标

- 不在App Server中维护Thread/Turn/Item/Event的第二份状态；
- 不允许应用服务直接构造或追加Agent Event；
- 不让SDK或CLI直接读取Session、Protocol Request或Artifact数据库；
- 不实现Provider重试、Tool Policy、Sandbox、Secret解析或外部效果对账；
- 不在当前stdio进程中支持多个独立客户端；
- 不提供TCP、HTTP、WebSocket、SSE、TLS、OAuth或公网认证；
- 不保证Live Delta Exactly-once、持久或多订阅者广播；
- Thread列表已改为Session索引分页，但不保证Replay对大规模历史具有索引级性能；
- 不提供统一业务日志、Trace、Metric、Dashboard或诊断包；
- 不把连接关闭自动等同于用户取消Turn。

### 3.3 关键术语

| 术语 | 含义 |
|---|---|
| Connection | 一个`AgentProtocolServer`实例拥有的JSON-RPC状态与客户端实例绑定 |
| Application Service | Protocol与Agent Runtime之间的薄业务编排层，不拥有领域状态机 |
| deferred Turn | 先持久接受并返回，再由后台`resume_turn`驱动的Turn |
| background drive | `_spawn`创建的按Turn去重异步Task |
| pending request | 已由stdio读取、占用Semaphore并正在执行的JSON-RPC Request |
| outbox | 单Writer消费的有界Response队列 |
| durable replay | 从Session Store读取并投影的权威事件流 |
| live delta | Runtime同步回调写入服务内存的临时文本片段 |
| fixed Workspace | Product宿主在服务构造时指定、`thread/create`必须精确匹配的真实路径 |
| scoped Artifact read | 先验证Thread归属与Workspace能力，再分页读取Artifact |

## 4. 当前能力与装配边界

| 能力 | 可复用库模式 | 默认`agent-server`产品模式 | 规划但未实现 |
|---|---|---|---|
| JSON-RPC Server | 可直接构造 | 已装配 | 多版本、多客户端、远程Gateway |
| Workspace | `workspace=None`时允许任意合同合法绝对路径 | 固定到启动参数并要求路径存在 | 状态目录与Workspace长期身份绑定 |
| Agent Runtime | 调用方注入任意合法装配 | Product Config注入Provider与只读Coding Tools | 默认写工具、Process、Delivery完整产品链 |
| Question/Approval方法 | 方法始终注册，真实结果取决于Runtime能力/状态 | 方法仍广告；默认Runtime未启用Question | 按Runtime能力细分方法广告 |
| Replay | 已实现 | 已启用 | 数据库侧Limit分页与性能索引 |
| Live Delta | 服务统一订阅；连接按`itemDeltas`决定是否下发 | SDK通常协商启用 | 全局内存预算、多订阅者或持久流 |
| Artifact Read | 注入Scoped Reader后动态开放 | 已装配，共享Session绑定Store并广告 | 读取消/Timeout和长期容量治理 |
| stdio | 任意BinaryIO便于测试 | stdin/stdout JSONL | Socket/WebSocket/HTTP |
| 关闭 | 服务宽限、Task取消、Writer收敛 | EOF触发 | 信号编排、强制Kill完整分层 |
| 观测 | 依赖上层错误和持久事实 | 无App Server专用Telemetry装配 | 连接/队列/延迟/SLO |

## 5. 模块上下文、依赖方向与信任边界

```mermaid
flowchart LR
    CLI["CLI / SDK / IDE"] -->|"stdin JSONL"| Stdio["run_stdio"]
    Stdio -->|"bytes frame"| Server["AgentProtocolServer"]
    Server -->|"strict params"| Service["AgentApplicationService"]
    Service --> Ledger["ProtocolRequestStore"]
    Service --> Runtime["AgentRuntime"]
    Service --> Session["SessionStore"]
    Runtime -->|"ItemDelta callback"| Service
    Service --> Reader["ScopedProtocolArtifactReader"]
    Reader --> Artifact["ArtifactPageStore"]
    Reader --> Access["ArtifactAccessScope"]
    Server -->|"response bytes"| Stdio
    Stdio -->|"stdout JSONL"| CLI
    Product["product_config.run_product_stdio"] --> Stdio
    Product --> Service
    Product --> Runtime
```

**图示说明：** stdio只负责字节和并发调度；Server只负责连接与方法；Service只负责应用编排。Runtime
仍是Turn状态和执行权所有者，Session仍是恢复事实所有者。Artifact Reader使用同一Session验证Thread，
并通过Workspace能力端口读取；客户端不提供Scope。

**源码映射：** Transport见[`run_stdio`](../../src/harnessix/app_server/stdio.py)，连接见
[`AgentProtocolServer`](../../src/harnessix/app_server/server.py)，编排见
[`AgentApplicationService`](../../src/harnessix/app_server/service.py)，Artifact边界见
[`ScopedProtocolArtifactReader`](../../src/harnessix/app_server/artifacts.py)，默认组合根见
[`run_product_stdio`](../../src/harnessix/product_runtime/server.py)。

### 5.1 允许依赖

| 方向 | 规则 |
|---|---|
| Product Config → App Server | 允许；在所有依赖就绪后构造Service/Server并开放stdio |
| SDK InProcess Transport → Server | 允许；用于嵌入与测试，但仍走完整Frame处理 |
| Server → Protocol + Service | 允许；不得直接调用Session或Tool |
| Service → Runtime + Session + Request Store | 允许；只调用公开端口和投影函数 |
| Service → optional Artifact Reader | 允许；只有装配后才开放方法 |
| Artifact Reader → Session + Artifact + Access Scope | 允许；重新授权每次读取 |

### 5.2 禁止旁路

- Server不得依据客户端参数直接追加Session Event；
- Service不得绕过`ProtocolRequestStore`执行带`requestId`的写命令；
- 后台Task不得在Protocol终态保存前启动；
- stdio Writer之外的协程不得直接写stdout；
- Client不得提交Artifact Workspace Scope；
- 连接能力不得仅因Schema存在而广告未装配方法；
- App Server不得拥有Provider、Tool、Sandbox或Delivery的具体实现构造逻辑；
- 远程客户端不得复用当前“本地父进程可信”的授权假设。

## 6. 包结构与推荐阅读顺序

| 顺序 | 文件 | 关键符号 | 阅读目的 |
|---:|---|---|---|
| 1 | [`server.py`](../../src/harnessix/app_server/server.py) | `SERVER_METHODS`、`ConnectionState`、`AgentProtocolServer` | 理解连接、方法与错误边界 |
| 2 | [`service.py`](../../src/harnessix/app_server/service.py) | `AgentApplicationService`、`_command`、`_spawn`、`next_events` | 理解命令顺序、后台驱动和事件读取 |
| 3 | [`stdio.py`](../../src/harnessix/app_server/stdio.py) | `_StdioReader`、`_StdioWriter`、`run_stdio` | 理解守护I/O泵、协商背压、故障唤醒和关闭 |
| 4 | [`artifacts.py`](../../src/harnessix/app_server/artifacts.py) | `ArtifactPageStore`、`ScopedProtocolArtifactReader` | 理解Artifact重新授权 |
| 5 | [`__init__.py`](../../src/harnessix/app_server/__init__.py) | `__all__` | 查看包级公开构造面 |
| 6 | [`protocol`](../../src/harnessix/protocol/) | Codec、Contracts、Projection、Request Store | 理解Service调用的外部合同 |
| 7 | [`product_runtime/server.py`](../../src/harnessix/product_runtime/server.py) | `run_product_stdio` | 理解默认产品实际装配和所有权 |
| 8 | [`tests/app_server/test_server_sdk.py`](../../tests/app_server/test_server_sdk.py) | 35个纵向用例 | 反向验证握手、崩溃、并发和交互 |
| 9 | [`tests/app_server/test_agent_cli.py`](../../tests/app_server/test_agent_cli.py) | 5个薄CLI用例 | 验证最终客户端只依赖SDK和公共协议 |

## 7. 内部组件架构

```mermaid
flowchart TB
    subgraph Transport["stdio.py"]
        Reader["守护输入Reader泵"]
        Slots["pending Semaphore"]
        Tasks["Request Tasks"]
        Outbox["有界Outbox"]
        Writer["守护输出Writer泵"]
    end
    subgraph Connection["server.py"]
        State["ConnectionState"]
        Decode["Frame decode"]
        Dispatch["Method dispatch"]
        Errors["Error mapping"]
    end
    subgraph Application["service.py"]
        Commands["Command ledger orchestration"]
        Background["Turn Task registry"]
        Replay["Durable replay"]
        Deltas["Per-thread delta buffers"]
    end
    subgraph ArtifactBoundary["artifacts.py"]
        Scope["Thread + Workspace scope"]
        Pages["Bounded page projection"]
    end
    Reader --> State --> Decode --> Dispatch --> Commands
    Reader --> Slots --> Tasks --> Dispatch
    Commands --> Background
    Dispatch --> QueryInput["原查询Params准入"]
    QueryInput --> Replay
    QueryInput --> Scope --> Pages
    Dispatch --> Errors --> FrameGate["完整原响应帧保护与限额"]
    Commands --> FrameGate
    Replay --> QueryDTO["原查询DTO与错误保护"]
    Pages --> QueryDTO
    Deltas --> QueryDTO
    QueryDTO --> FrameGate
    FrameGate --> Outbox --> Writer
```

模块拆分以“字节生命周期—连接生命周期—应用生命周期—Artifact能力边界”为轴。`server.py`不创建Task
或打开数据库；`service.py`不读取stdin或编码Response；`stdio.py`不理解Thread/Turn；`artifacts.py`不
信任客户端Workspace。

## 8. 连接状态机与握手

```mermaid
stateDiagram-v2
    [*] --> NEW
    NEW --> INITIALIZED_PENDING_ACK: initialize合同成功
    NEW --> NEW: 非initialize请求 / 无效initialize
    INITIALIZED_PENDING_ACK --> READY: notifications/initialized
    INITIALIZED_PENDING_ACK --> INITIALIZED_PENDING_ACK: 业务请求返回not_initialized
    READY --> READY: 并发业务请求
    READY --> READY: 重复initialize返回already_initialized
    NEW --> CLOSING: close
    INITIALIZED_PENDING_ACK --> CLOSING: close
    READY --> CLOSING: EOF / Transport停止
    CLOSING --> CLOSED: service.close返回
    CLOSED --> [*]
```

### 8.1 状态所有权

每个`AgentProtocolServer`持有：

- `state`：五态连接状态；
- `client_instance_id`：initialize成功后固定；
- `item_deltas_enabled`：只从Client Capability读取；
- `limits`：构造上限与Client声明逐字段取最小值；
- `methods`：固定方法加条件Artifact方法后稳定排序。

这些值只存于进程内，不写Session。重连创建新Server并重新握手，但客户端复用稳定
`clientInstanceId`以访问原Protocol Request幂等域。

### 8.2 握手顺序

1. `NEW`状态只允许`initialize`产生成功；其他Request返回`not_initialized`；
2. initialize严格解析Client Info、实例ID、能力和Limit；
3. 构造原响应与纯候选，经协商字节限额和保护检查后，复核NEW并无await提交Client、能力、Limit和状态；
4. 客户端必须发送无Response的`notifications/initialized`；
5. 该Notification只在`INITIALIZED_PENDING_ACK`生效，参数非法则静默忽略；
6. READY后Request进入并发调度，正常解码路径中的Notification不返回任何帧。

### 8.3 当前版本错误差异

`InitializeParams.protocol_version`本身是`Literal["1.0"]`。因此非1.0值会在
`validate_protocol_input`阶段先返回`invalid_params`，`prepare_initialization`中计划返回
`unsupported_protocol_version`的显式分支当前实际上不可达。ADR描述的稳定版本错误码尚未由测试覆盖，
客户端当前只能可靠依赖`-32602`，不能依赖该细分`data.code`。

## 9. 方法注册、参数校验与错误映射

### 9.1 方法表

Server固定注册16个方法：初始化、6个Thread、5个Turn、2个交互和2个事件方法。只有
`service.artifact_reader is not None`时追加`artifact/read`。方法表在Server构造时冻结；运行中更换Reader
不会改变已协商能力。

问题和审批方法按协议表注册，不根据当前Runtime是否启用Question或是否存在需要审批的Tool动态移除。
因此“方法已广告”表示路由存在，不表示当前领域状态一定允许调用。

### 9.2 两级参数校验

```mermaid
flowchart TD
    Frame["bytes"] --> Codec["Protocol decode"]
    Codec -- 失败 --> ParseError["parse_error / invalid_request"]
    Codec --> Envelope["Request / Notification"]
    Envelope --> Admission["原id与完整封套保护"]
    Admission -- 拒绝 --> InputError["固定输入错误或通知无响应"]
    Admission --> State{"连接状态与方法存在?"}
    State -- 否 --> StateError["not_initialized / method_not_found"]
    State -- 是 --> Params["_params + exact ProtocolModel"]
    Params -- ValidationError --> Invalid["invalid_params + first path"]
    Params --> Service["应用服务"]
    Service -- Stable error --> DomainError["-32010 / -32011"]
    Service -- Unexpected --> Internal["-32603 fixed message"]
    Service --> Output["完整原响应字节 限额与保护"]
    Invalid --> Output
    Internal --> Output
    DomainError --> Output
    StateError --> Output
    Output --> Wire["原安全帧或固定保护错误"]
```

`_params`只把方法Params的`ValidationError`包装为`InvalidProtocolParams`。如果Service内部因为实现缺陷产生
`ValidationError`，它会落入通用异常分支并返回`internal_error`，不会误导客户端为输入错误。错误路径只
取第一个校验错误的位置，移除Pydantic URL和Context，并截断到64段。

### 9.3 错误映射

| 来源 | JSON-RPC码 | `data.code` | 消息策略 |
|---|---:|---|---|
| Codec | `-32700/-32600` | `parse_error/invalid_request` | 固定中文安全消息 |
| 重复initialize | `-32600` | `already_initialized` | 固定消息 |
| Params/版本合同 | `-32602` | `invalid_params`；计划分支为`unsupported_protocol_version` | 固定消息和首字段Path |
| 未初始化 | `-32012` | `not_initialized` | 固定消息 |
| 未注册方法 | `-32601` | `method_not_found` | 固定消息 |
| 幂等冲突 | `-32011` | `idempotency_conflict` | Service错误消息 |
| 其他Service/Kernel稳定错误 | `-32010` | 原稳定错误码 | `AgentServiceError.message`或`str(KernelError)` |
| 未预期异常 | `-32603` | `internal_error` | 固定“原始异常未公开”消息 |
| Closing/Closed入口 | `-32015` | `server_closing` | 固定消息，Response ID为空 |

稳定`KernelError`原正文经完整帧保护后才进入协议，不使用替换型Redactor；有限检查不能识别未登记
Secret、完整环境、Provider Header或不应公开的路径。未预期异常才由Server统一隐藏原文。

## 10. 方法分派与应用边界

`AgentProtocolServer._dispatch`是显式`if`分派表，不通过反射或动态插件调用方法。每个分支先把Params严格
转为具体模型，再调用`AgentApplicationService`对应方法。未命中分支抛`AgentServiceError`，但正常情况下
外层已先用`self.methods`拒绝未知方法。

| 方法族 | Server职责 | Service职责 | Runtime/Store职责 |
|---|---|---|---|
| Thread命令 | Params类型选择、Client ID传递 | 账本编排、Workspace固定、投影 | 创建/Fork/归档/恢复真实Thread |
| Thread查询 | Params校验 | 查询、过滤、分页、投影 | Session返回权威聚合 |
| Turn命令 | Params类型选择、Client ID传递 | 账本编排、预算转换、后台驱动 | 接受、Retry、Resume、Cancel、Steer |
| Approval/Question | Params校验 | 公共决定转领域类型、账本、恢复驱动 | 身份/指纹/状态验证与原子事件 |
| Replay/Next | 能力决定是否包含Delta | Session扫描、投影、等待与Buffer消费 | Session持久事件、Runtime产生Delta |
| Artifact | 仅在能力存在时路由 | 委托Scoped Reader | Thread归属、Workspace能力和Artifact读取 |

Server返回Result时重新以Protocol模型的线上别名序列化，`publish_frame`比较完整UTF8含换行字节与
协商`maxMessageBytes`，超限返回`response_too_large`，合规后继续检查原帧。

## 11. 写命令事务编排

### 11.1 固定顺序

```mermaid
sequenceDiagram
    participant S as AgentProtocolServer
    participant A as AgentApplicationService
    participant L as ProtocolRequestStore
    participant R as AgentRuntime
    participant DB as SessionStore
    S->>A: command(clientId, Params)
    A->>L: claim(method, requestId, public Params)
    alt completed
        L-->>A: persisted Result
        A->>A: validate Result + after_result
    else failed
        L-->>A: persisted safe error
        A--xS: AgentServiceError
    else accepted/new
        A->>R: operation
        R->>DB: 领域验证与事实提交
        DB-->>R: Thread/Turn
        R-->>A: domain result
        A->>L: complete(public Result)
        A->>A: after_result
    end
    A-->>S: ProtocolModel
```

`_command`先把Params按线上别名序列化，因此指纹与客户端Wire语义一致。只有账本为accepted才执行业务
Operation。完成结果从账本重放时再次经过`validate_protocol_input(result_model, outcome)`，防止损坏或旧
错误形状绕过Result合同。

### 11.2 失败终态

`KernelError`和`ProtocolRequestError`被转换为`AgentServiceError`。除`idempotency_conflict`外，Service
会尽力把`code/message/retryable`写为failed终态；写失败被抑制，原服务错误继续返回。以下异常当前不由
`_command`写failed：

- Operation主动抛出的`AgentServiceError`；
- `aiosqlite`等不属于`ProtocolRequestError`的存储异常；
- 投影、序列化或其他未预期异常。

这些情况可能保留accepted。重试会重新进入Operation，依赖Runtime领域幂等和Session事实恢复，不能把
accepted自动解释为“业务未发生”。

### 11.3 后台驱动必须晚于账本完成

`after_result`只在Protocol `complete`成功后执行；已completed结果重放时也会执行。这样覆盖：

1. 完成前崩溃：账本accepted，重试由领域幂等重建同一结果；
2. 完成后、Task创建前崩溃：重放completed结果时再次尝试驱动；
3. Task已存在：`_spawn`按Turn ID去重；
4. Runtime已完成或不可运行：`resume_turn`根据领域状态返回或失败，不创建第二个Turn。

## 12. 后台Turn任务生命周期

### 12.1 Task Registry

`AgentApplicationService._tasks`以`turn_id`为键。`_spawn`在Service已closed时不创建Task；发现同Turn已有未完成Task时直接返回，否则创建
名为`harnessix-turn-<turn-id>`的Task并调用`runtime.resume_turn(thread_id, turn_id)`。完成回调：

- 仅当Registry仍指向该Task时删除键；
- 非取消Task调用`exception()`消费异常，避免“Task exception was never retrieved”；
- 不记录日志、不向协议主动推送Task异常，客户端通过Session终态或后续查询观察。

Runtime的Delta listener会捕获Listener异常，因此Service的Delta回调失败不会破坏Provider流；但Task
Registry本身只假设在同一事件循环访问，不提供跨线程同步。

### 12.2 哪些结果触发后台驱动

| Service方法 | 驱动条件 |
|---|---|
| `start_turn` | Result状态为`accepted` |
| `retry_turn` | Result状态为`accepted` |
| `respond_approval` | Result状态为`executing_tools`或仍为`waiting_approval` |
| `respond_question` | Result状态为`executing_tools` |
| `resume_thread` | 活动Turn为`accepted`、`executing_tools`或`waiting_approval` |
| `turn/resume` | 不使用后台Task；Request内直接等待`runtime.resume_turn`返回 |
| `cancel/steer/archive` | 当前无`after_result`后台驱动 |

`waiting_input`不会由`resume_thread`自动驱动，因为必须等待用户回答；错误地恢复Provider会重复问题或破坏
Tool Call配对。`waiting_approval`可以驱动Runtime重新检查持久决定和多审批序列。

### 12.3 关闭

```mermaid
sequenceDiagram
    participant T as Transport/Server
    participant A as AgentApplicationService
    participant R as AgentRuntime Task
    participant DB as SessionStore
    T->>A: close(grace=5s)
    A->>A: closed=true + unsubscribe deltas
    A->>A: set all delta Events
    A->>R: wait all background Tasks
    alt 宽限内完成
        R->>DB: 提交自然终态
    else 超时
        A--xR: task.cancel()
        R->>DB: Runtime取消路径提交CANCELLED
        A->>R: gather exceptions
    end
    A-->>T: close完成
```

`close`幂等，关闭标志会唤醒`events/next`。它只管理Service订阅和后台Turn Task，不关闭Runtime、Session、
Provider、Tool或Artifact Store；这些组件由更外层组合根按逆序关闭。

## 13. Thread、Turn与交互方法

### 13.1 Thread Create与固定Workspace

`thread/create`在协议层已要求绝对、无NUL路径。Service按两种模式处理：

| 模式 | 行为 |
|---|---|
| `workspace=None` | 原样把协议中的绝对路径交给Runtime；不要求目录当前存在，适用于可复用测试/嵌入模式 |
| 固定Workspace | 构造Service时先`resolve(strict=True)`；每次Create再解析客户端路径并要求与固定路径相等 |

固定模式解析失败或不相等返回`workspace_not_configured`。Thread ID使用：

```text
uuid5(client_instance_id, "harnessix.protocol-thread/v1:" + request_id)
```

因此同一客户端实例和Create Request ID在崩溃重试后仍指向相同Thread。Workspace字段绑定Thread，但不单独
授予Tool或Artifact权限。

### 13.2 Thread查询与分页

`thread/get`直接从Session读取并投影。`thread/list`当前算法为：

1. 读取全部`thread_ids()`并按UUID字符串排序；
2. 若有Cursor，解析为UUID并保留字符串排序更大的ID；
3. 逐个加载剩余Thread；
4. 按归档状态过滤；
5. 取前`limit`项，并在仍有结果时用最后一项UUID作为`nextCursor`。

过滤发生在分页截取前，避免归档过滤造成空页或错误Next Cursor；但实现会加载Cursor之后的全部Thread，
大规模Session性能尚未优化。Cursor不是数据库Snapshot Token，并发创建/归档时只提供稳定UUID遍历语义。

### 13.3 Resume、Fork与Archive

- `thread/resume`不进入Protocol Request账本，调用Runtime恢复聚合，并按活动Turn状态决定后台驱动；
- `thread/fork`与`thread/archive`是带账本写命令，真实一致性由Runtime负责；
- 当前固定Workspace只限制`thread/create`，`get/list/resume/fork/archive`没有在Service层重新验证既有Thread
  Workspace是否等于本次产品固定根。

默认产品应为每个Workspace使用独立状态目录；当前数据库没有由App Server维护的长期Workspace绑定记录。
复用同一状态目录启动不同Workspace时，旧Thread仍可能被列出或查询，虽然后续Scoped Tool/Artifact能力
可能再拒绝。该边界在多Workspace产品化前必须加固。

### 13.4 Turn与交互

| 方法 | Runtime调用 | 响应含义 |
|---|---|---|
| `turn/start` | `accept_turn` | 返回已接受Turn并异步驱动，不等待完整Agent Loop |
| `turn/retry` | `accept_retry_turn` | 创建显式Retry并异步驱动 |
| `turn/resume` | `resume_turn` | 当前Request内等待恢复执行，可能长期占用一个pending slot |
| `turn/cancel` | `cancel` | 返回Runtime提交后的Turn状态 |
| `turn/steer` | `steer_turn` | 持久化用户输入；不抢占当前Provider调用 |
| `approval/respond` | `reply_approval` | 公共决定转`ApprovalDecision`；Runtime验证ID、指纹和状态；审批人以系统保留前缀`harnessix:`开头时返回`invalid_params`，不记录决定（ADR 0113） |
| `question/respond` | `reply_question` | Runtime原子提交Answer、Tool Result和状态变化 |

App Server不解析Tool参数、不判断Policy，也不自行验证Approval指纹内容；它只保证公共身份完整传递，最终
授权判断属于Agent Runtime。

## 14. 持久Replay与Pull-Live事件

### 14.1 Replay

`replay_events`调用`store.events(thread_id, after=cursor)`读取全部尾部，再在内存截取`limit`个内部事件，
以最后一个内部事件Sequence作为`scannedThrough`并投影。内部事件即使被过滤，也推进扫描位置。当前
Session端口没有在该调用中接收Limit，因此长历史且Cursor落后时会产生额外数据库读取与内存开销。

### 14.2 Delta缓冲

```mermaid
flowchart LR
    Runtime["AgentRuntime TextDelta"] --> Callback["_receive_delta deep copy"]
    Callback --> Buffer{"Thread deque已满1000?"}
    Buffer -- 否 --> Append["append"]
    Buffer -- 是 --> Drop["popleft + mark gap"]
    Drop --> Append
    Append --> Signal["thread Event.set"]
    Client["events/next"] --> Durable["先查询Durable Replay"]
    Durable -- 有进展 --> ReturnReplay["仅返回Replay"]
    Durable -- 无进展且协商Delta --> Take["最多limit条出队"]
    Take --> ReturnLive["deltas + liveHasMore + liveGap"]
```

每个Thread的Deque上限为1000，写入时深拷贝Delta。溢出删除最旧项并在`_delta_gaps`登记；下一次消费返回
一次`liveGap=true`后清除标记。Buffer清空后从`_deltas`删除，但`_signals`中的每Thread Event不会在
运行期删除。

Service在构造时总是订阅Runtime Delta，是否协商Delta是每个Server连接的状态。因此未协商Delta的连接
不会收到Delta，但Service仍会为活动Thread缓存，最多每Thread 1000条；Thread数量没有全局上限。单Client
stdio假设下，Delta出队消费是安全的；若多个Server共享同一Service，一个连接消费会影响另一个连接，
当前不提供广播语义。

### 14.3 `events/next`等待算法

```mermaid
sequenceDiagram
    participant C as Client
    participant A as AgentApplicationService
    participant DB as SessionStore
    participant E as Thread Delta Event
    C->>A: events/next(afterCursor, waitMs, limit)
    loop 到deadline或关闭
        A->>DB: replay snapshot
        alt 持久进展/hasMore
            A-->>C: Replay立即返回
        else 可用Delta或Gap
            A-->>C: Live结果立即返回
        else 无进展
            A->>E: clear
            A->>DB: 再读一次避免clear/wait竞态
            A->>E: wait min(50ms, remaining)，Delta或追加通知可提前唤醒
        end
    end
    A->>DB: deadline边界最终读取
    alt 最后时刻有进展
        A-->>C: Replay/Live结果
    else 无进展
        A-->>C: timedOut=true
    end
```

双重Snapshot避免Delta或追加通知恰在`clear`与`wait`之间到达而沉睡。审批、Question和Turn结束由Session
追加通知立即唤醒（ADR 0168）；50毫秒轮询用于发现其余不产生文本Delta的事件（Tool结果、状态变化），并为
不经通知的写入兜底。Deadline后再读一次避免边界进展被误报为Timeout。Service关闭会Set所有Event并使循环退出。

## 15. stdio JSONL传输

### 15.1 组件与正常流程

```mermaid
sequenceDiagram
    participant I as stdin BinaryIO
    participant R as _StdioReader daemon thread
    participant M as capacity-1 inbox
    participant P as pending Request Task
    participant S as AgentProtocolServer
    participant Q as bounded outbox
    participant W as _StdioWriter daemon thread
    participant O as stdout BinaryIO
    R->>I: readline(maxMessageBytes + 1)
    R->>M: run_coroutine_threadsafe put
    M-->>P: complete frame
    alt 握手前
        P->>S: process_frame inline
    else READY
        P->>P: acquire negotiated pending slot
        P->>S: process_frame in request task
    end
    S-->>P: 0 or 1 Response
    P->>Q: enqueue under negotiated limit and deadline
    Q-->>W: one complete frame
    W->>O: write and flush in order
```

`_StdioReader`和`_StdioWriter`各拥有一个守护线程，分别是stdin和stdout的唯一同步I/O所有者。事件循环只处理
容量为1的输入Mailbox、有界Outbox、Request Task和关闭信号，不再把不可取消的`readline/write/flush`交给默认线程池。
守护线程意味着永久阻塞的第三方`BinaryIO`不会阻止主协程或解释器退出；它不表示底层系统调用已经被强制中断。

握手前仍串行调用Server，确保`initialize → notifications/initialized`不被后续Request越过。连接首次进入READY后，
`run_stdio`才按协商后的`maxPendingRequests`创建Semaphore。Writer的物理Queue使用服务端上限，逐次入队再按当前
协商`maxOutboundMessages`执行逻辑门禁，因此客户端声明的更小上限会成为真实运行约束。Response完成顺序可以与输入
顺序不同，客户端继续按JSON-RPC ID归并。

### 15.2 背压

| 资源 | 当前边界 | 饱和行为 |
|---|---|---|
| 单帧输入 | `readline(maxMessageBytes + 1)`，Codec再校验 | 超长帧成为`invalid_request`；输入Mailbox最多保留1帧 |
| pending Request | READY后创建`Semaphore(negotiated maxPendingRequests)` | Reader停止从Mailbox消费，背压传播到守护Reader和OS Pipe |
| 出站消息 | 物理Queue为Server上限；逻辑容量为协商`maxOutboundMessages` | Dispatch等待Writer释放空间，超过期限进入停止流程 |
| 单次入队等待 | 默认5秒，可由宿主配置为正数 | `run_stdio`最终抛`TimeoutError`；已持久领域事实不回滚 |
| Writer关闭等待 | 与出站Timeout相同 | 超时停止Writer泵并抛`TimeoutError`，不伪装正常EOF |

输入Mailbox、Outbox和Pending三类容量分别控制同步读取超前量、未写Response和活动Request，不能相互替代。
出站逻辑Limit在每次入队时读取`server.limits`；Pending Limit在READY后冻结，符合单连接握手结果不再变化的协议事实。

### 15.3 Writer实现边界

`_StdioWriter`从唯一Outbox顺序取帧并执行同步`write + flush`。主协程同时等待输入、Writer终结和Stopping：
Writer异常或出站Timeout即使发生在stdin长期保持打开时，也能唤醒主循环并进入统一收敛。清理完成后，底层Writer异常
原样向宿主重新抛出；排队或关闭超过期限则抛稳定`TimeoutError`。

仍需明确以下边界：

- Python不能通用地强制中断任意第三方`BinaryIO.write`；阻塞调用可能留在守护线程直到OS或流对象返回；
- `BinaryIO.write`返回的短写长度仍未校验；标准Pipe通常全写，但自定义流可能截断；
- `_space`表示Writer已经从Queue取走一项，不表示该帧已经刷新到对端；
- 出站Timeout保证主协程有界收敛，不是“底层写已经终止”或“客户端一定收到Response”的证明；
- Writer异常当前作为宿主异常传播，尚未形成结构化App Server观测事件。

## 16. EOF、Writer故障与传输关闭

```mermaid
flowchart TD
    Run["run_stdio"] --> Race{"input / writer done / stopping"}
    Race -- input --> Dispatch["inline handshake or bounded request task"]
    Dispatch --> Run
    Race -- EOF or failure or stop --> Finally["enter finally"]
    Finally --> ReaderStop["stop reader pump"]
    ReaderStop --> Close["server.close then service.close"]
    Close --> Pending["gather accepted request tasks"]
    Pending --> WriterClose["bounded enqueue sentinel and wait done"]
    WriterClose -- timeout --> WriterStop["stop writer pump"]
    WriterClose -- complete --> WriterFailure{"writer failure exists"}
    WriterStop --> Timeout["raise TimeoutError"]
    WriterFailure -- yes --> Raise["rethrow writer failure"]
    WriterFailure -- no --> Done["return"]
```

`_read_until_stopping`为每轮输入创建三个等待：Reader Mailbox、Writer Done和Stopping。任一非输入信号先完成时，
其余等待被取消，主循环不再依赖阻塞stdin返回。关闭顺序保持“停止接收 → 关闭Server/Service并唤醒长轮询 → 等待已受理
Request → 排空Writer”，所以连接失败不会撤销已经提交的Session事实，也不会在Response不确定时盲目重放领域操作。

Reader/Writer线程均为守护线程且`stop()`会取消尚未交付的跨线程Future；这解决生命周期所有权，不解决底层I/O强制取消。
Server在CLOSING/CLOSED状态使用有界Codec区分合法Notification并保持无响应；请求只发固定null关闭错误。
完整封套检查后复核关闭，握手原响应保护后再复核关闭与NEW，避免复活连接。已进入领域操作的普通请求不据此撤销已有事实。

## 17. Scoped Artifact读取

### 17.1 构造不变量

`ScopedProtocolArtifactReader(session, artifacts, access)`要求`artifacts.session is session`，使用对象身份
确保Artifact Store与App Server查询的是同一个Session端口。若不一致，构造立即失败。Service本身没有对
`runtime.store is store`或Request Store路径做同等级别校验。

### 17.2 每次读取时序

```mermaid
sequenceDiagram
    participant C as Client
    participant S as AgentApplicationService
    participant R as ScopedProtocolArtifactReader
    participant DB as SessionStore
    participant A as ArtifactAccessScope
    participant P as ArtifactPageStore
    C->>S: artifact/read(threadId, artifactId, offset, limit)
    S->>R: read
    R->>DB: get_thread(threadId)
    DB-->>R: Thread.workspace
    R->>A: artifact_workspace_scope(workspace, new CancelToken)
    A-->>R: trusted workspace scope
    R->>P: read(threadId, scope, artifactId, page)
    P-->>R: ArtifactPage
    R-->>C: PublicArtifactRef + bounded text page
```

客户端不能提交Workspace Scope。Reader每次从Session加载Thread并向Access端口获取当前能力，再由Artifact
Store验证Thread、Scope和Artifact。每次读取创建新的`CancelToken`，但该Token当前未暴露给连接取消，也
没有App Server级读Timeout；底层读取慢时会占用一个pending slot。

### 17.3 能力广告

Server构造时只有Reader非空才：

- 把`artifact/read`加入`methods`；
- 返回`artifactPages=true`。

默认Product Config组合根已创建Reader，因此产品模式广告该能力；自定义宿主若未注入Reader仍不会广告。
能力广告继续由实际装配决定，不能只根据Artifact包存在推断。

## 18. 默认产品装配与所有权

```mermaid
flowchart TD
    Config["安全加载Product Config"] --> Diagnose["Profile / Secret离线诊断"]
    Diagnose --> Paths["固定Workspace、状态根、Git"]
    Paths --> ConfigStore["保存配置Snapshot"]
    ConfigStore --> Provider["构造并进入Provider Bundle"]
    Provider --> Session["初始化SQLiteSessionStore"]
    Session --> RequestStore["同库Protocol Request Store"]
    RequestStore --> Tools["进入CodingToolRuntime"]
    Tools --> Runtime["进入AgentRuntime并取得Session Owner"]
    Runtime --> Activate["CAS激活配置"]
    Activate --> Service["构造固定Workspace Service"]
    Service --> Server["构造AgentProtocolServer"]
    Server --> Stdio["开放run_stdio"]
    Stdio --> Close["EOF后Service关闭；外层逆序关闭Runtime/Tools/Provider"]
```

`run_product_stdio`在Windows当前于创建状态根和Provider之前通过平台门禁失败。POSIX正常路径只有全部组件
进入生命周期且配置CAS激活后才开放stdio。App Server不拥有外层对象关闭权：

| 组件 | 创建者 | 关闭者 |
|---|---|---|
| Config Store | Product Config组合根 | 同步Context Manager |
| Provider Bundle | Product Config | `async with bundle` |
| Session Store | Product Config | Agent Runtime Owner生命周期 |
| Protocol Request Store | Product Config | 无长连接，无显式Close |
| Coding Tool Runtime | Product Config | 外层`async with` |
| Agent Runtime | Product Config | 外层`async with` |
| AgentApplicationService | Product Config | `AgentProtocolServer.close` |
| AgentProtocolServer | Product Config | `run_stdio` finally |
| stdio Writer/Request Tasks | `run_stdio` | `run_stdio` finally |

默认装配把同一`SQLiteSessionStore`传给Runtime与Service，并以其路径构造Request Store；这是组合根保证，
`AgentApplicationService.__init__`当前不主动验证三者一致。

## 19. 持久事实、内存状态与恢复权威性

| 数据/状态 | 所有者 | 持久化 | 恢复角色 |
|---|---|---:|---|
| Thread/Turn/Item/Event | Session Store + Agent Runtime | 是 | 业务状态、终态和Replay的唯一权威 |
| Protocol命令Claim与Result | Protocol Request Store | 是 | 重放Command Response和发现参数冲突 |
| Artifact正文/元数据 | Artifact Store | 是 | 大结果与Diff分页恢复 |
| ConnectionState/Client绑定 | AgentProtocolServer | 否 | 仅当前连接握手 |
| 有效Limit和方法表 | AgentProtocolServer | 否 | 当前连接能力 |
| 后台Turn Task Registry | AgentApplicationService | 否 | 当前进程避免重复调度；重启靠Session恢复 |
| Delta Deque/Gap/Event | AgentApplicationService | 否 | 低延迟UI；重启或溢出后依赖持久Item |
| pending Request/Outbox | run_stdio | 否 | 传输内背压；断线后客户端重试/Replay |

App Server不会把内存Task或Delta恢复到新进程。重启时客户端重新initialize，读取Thread Snapshot，以最后
确认的`scannedThrough`继续Replay，并对响应未知的写命令使用原客户端实例、Request ID和参数重试。后台
Turn是否继续由持久Turn状态决定，不由旧连接是否存在决定。

## 20. 并发、顺序与线性化点

### 20.1 并发层次

```mermaid
flowchart TB
    Input["单stdin Reader"] --> PreReady["握手前串行"]
    Input --> Ready["READY后Semaphore"]
    Ready --> R1["Request Task 1\nevents/next"]
    Ready --> R2["Request Task 2\nturn/cancel"]
    Ready --> R3["Request Task N\nthread/get"]
    R1 --> Service["共享Application Service"]
    R2 --> Service
    R3 --> Service
    Service --> RuntimeLock["AgentRuntime per-thread lock"]
    Service --> SQLite["SQLite transaction/CAS"]
    R1 --> Outbox["单Outbox"]
    R2 --> Outbox
    R3 --> Outbox
    Outbox --> Writer["单Writer"]
```

Transport并发不等于同Thread并发提交。Service可以同时处理多个Request，最终Thread一致性由
`AgentRuntime`每Thread Lock和Session CAS保证，Protocol命令冲突由Request Store事务保证。不同Thread可
并发；相同Connection Response可乱序；stdout物理帧由单Writer串行。

### 20.2 关键线性化点

| 行为 | 线性化/权威点 |
|---|---|
| 连接初始化 | 原响应保护通过后`process_frame`无await提交候选并设为`INITIALIZED_PENDING_ACK` |
| 连接Ready | `_notification`把State设为`READY` |
| 命令键占用 | `ProtocolRequestStore.claim`事务提交 |
| Thread/Turn业务接受 | Runtime对应Session Event事务提交 |
| 命令公开完成 | `ProtocolRequestStore.complete`事务提交 |
| 后台调度去重 | `_tasks[turn_id]`设置；仅为进程内优化 |
| Replay进度 | 返回的`scannedThrough` |
| Delta缺口 | `_receive_delta`首次因满Buffer丢弃并登记Gap |
| Response物理顺序 | 成功放入Outbox；不等于请求输入顺序 |
| 连接关闭 | Server状态最终成为`CLOSED`；业务事实仍看Session |

### 20.3 竞态处理

- Delta Event在`clear`后立即重读Snapshot，避免丢唤醒；
- Deadline后最终读取，避免边界事件被误报Timeout；
- Task完成回调只删除仍由自己占用的Registry键，避免旧Task删除新Task；
- Command完成后才Spawn，重放已完成结果仍Spawn，覆盖提交/调度崩溃窗口；
- stdout只由Writer写，避免Response字节交错；
- EOF后先关闭Service唤醒长轮询，再Gather pending，避免30秒等待拖延退出。

## 21. 失败与恢复矩阵

| 场景 | 当前结果 | 持久事实 | 恢复 |
|---|---|---|---|
| initialize前业务Request | `not_initialized` | 无 | 完成握手后重发 |
| initialize Params非法 | `invalid_params`，State保持NEW | 无 | 修正后重新initialize |
| 非1.0版本 | 当前也是`invalid_params` | 无 | 使用1.0；专用版本错误码待修复 |
| initialized Notification非法/时机错误 | 静默忽略 | 无 | 在正确时机发送合法Notification |
| 方法不存在 | `method_not_found` | 无 | 依据协商方法表 |
| 写命令参数冲突 | `idempotency_conflict` | 原账本不变 | 新意图使用新Request ID |
| 领域稳定失败 | `-32010`稳定错误 | 取决于Runtime；账本尽力failed | 按`retryable`与Snapshot处理 |
| Service稳定错误 | `-32010` | 可能保留accepted | 原键重试并联合Session判断 |
| 内部异常 | `internal_error`且不公开原文 | 可能部分提交 | 重连、Snapshot、Replay、原键重试 |
| 背景Task异常 | 无主动推送；回调消费异常 | Runtime应提交失败事实 | Replay/Thread Get观察；若仍活动则Resume |
| Delta Listener异常 | Runtime捕获并忽略 | Session执行不受影响 | 等待持久Item |
| Delta Buffer溢出 | `liveGap=true`一次 | Session事实不丢 | 放弃Delta完整性，Replay |
| 长轮询超时 | `timedOut=true` | 无变更 | 继续轮询或退避 |
| stdout Queue饱和 | 入队等待到Timeout后Stopping | 已提交领域事实不回滚 | 重连并Replay |
| Writer异常 | 停止并在清理后重抛 | Session保持 | 修复管道，重连恢复 |
| stdin EOF | 有界关闭Service、pending和Writer | Session保持 | 新进程重连 |
| Closing/Closed时收到Notification | 有界解码后合法Notification无响应 | 无 | 关闭语义保持单向，不访问已关闭Scope |
| 关闭时Provider慢 | 宽限后取消后台Task | Runtime提交CANCELLED | 读取终态；新意图显式Retry |
| Artifact无Reader | 方法不广告；直接Service调用为`artifact_not_enabled` | 无 | 正确装配Scoped Reader |
| Artifact Scope/Store失败 | 稳定或内部错误 | Artifact/Session不由App Server改写 | 修复授权或存储后重读 |

## 22. 取消、超时与关闭语义

### 22.1 不同Timeout不能混用

| Timeout/取消 | 默认/来源 | 作用对象 | 不做什么 |
|---|---|---|---|
| `events/next.waitMs` | 最多30秒，客户端参数 | 当前长轮询Request | 不取消Turn |
| stdio `outbound_timeout_seconds` | 默认5秒，宿主正数参数 | 出站容量等待和Writer关闭；超时使主协程失败 | 不强制中断仍在守护线程中的底层同步Write |
| Service `grace_seconds` | 默认5秒 | 后台Turn Task关闭宽限 | 不关闭Runtime组件 |
| `turn/cancel` | 显式协议Command | 指定Thread/Turn | 不等同连接断开 |
| Artifact `CancelToken` | Reader内部新建 | 下游Scope/Read合同 | 当前客户端无法触发，且无独立Timeout |
| Agent Budget Timeout | Turn合同 | Provider/Tool/Agent执行 | 不由App Server重新定义 |

### 22.2 关闭边界

`run_stdio`在EOF、Writer故障、出站Timeout或Stopping时调用`server.close`。Server先进入CLOSING，再等待
`service.close`，最后进入CLOSED。Service关闭后：

- 取消Delta订阅；
- 唤醒所有长轮询；
- 宽限等待后台Turn；
- 取消剩余Task并Gather；
- 不主动拒绝直接Service查询方法，也不清空所有Delta结构；正常调用应由Server状态阻断。

I/O泵只由`run_stdio`拥有，关闭后不复用。Writer故障会在Server和Pending完成清理后重新抛出；Writer排空或关闭超时
会抛`TimeoutError`。若`service.close`本身抛异常，后续Pending/Writer清理仍可能被中断；复合关闭故障优先级尚无完整测试。

## 23. 资源边界与性能

### 23.1 已有边界

| 资源 | 边界 |
|---|---|
| 输入帧 | Protocol `maxMessageBytes` |
| 输入预读 | `_StdioReader` Mailbox容量1 |
| READY并发Request | 协商后的`maxPendingRequests` Semaphore |
| Outbox消息数 | 物理Server上限，逐次入队执行协商后的`maxOutboundMessages` |
| Replay请求Limit | Protocol 1～1000；AgentClient和薄CLI执行协商值前置门禁，Server Service当前未再次收紧 |
| 单Thread Delta | 1000条Deque |
| 单次Delta返回 | Request `limit`，最多1000 |
| 长轮询等待 | 0～30秒，50毫秒持久事件探测；等待客户端或Turn结束时立即唤醒 |
| Thread列表页 | 1～200，但实现会加载过滤前尾部Thread |
| Artifact页 | 1～200记录、24 Ki字符公共合同 |
| Service关闭宽限 | 默认5秒 |
| Outbox等待/Writer关闭 | 默认5秒，宿主可配置正数 |
| 同步I/O线程 | 每连接一个Reader与一个Writer，均为daemon |

### 23.2 未有全局边界

- Service跟踪过的Thread数量及`_delta_events`字典大小；
- 未消费Delta的Thread总内存；
- 后台Turn Task总数，除领域/调用量自然约束外没有Service级上限；
- Session `events`全尾部读取量；
- Thread List全量ID和聚合加载量；
- 出站Response实际UTF-8字节已在`publish_frame`受协商限额约束，不属于此处无界项；
- 永久阻塞的第三方同步I/O守护线程寿命；
- accepted Protocol Request历史数量和年龄。

0.9.3a证明单连接协商Pending/Outbox和I/O主协程生命周期有界，不证明持久数据、全服务Delta、后台Task或
RSS长期稳定。Session/Protocol/Artifact容量、Trusted Action效果恢复和确定性Soak分别由0.9.3b～d关闭。

## 24. 安全与隐私边界

### 24.1 已实现控制

1. 所有入站字节经过Protocol严格Codec和具体Params模型；
2. 客户端不能提交Agent Event、Tool Result或Runtime状态；
3. Method Dispatch显式，不进行任意方法反射；
4. 默认产品固定Workspace并要求Create路径真实解析后相等；
5. Artifact每次读取重新从Session获取Workspace并取得受信Scope；
6. Artifact方法仅在安全Reader装配时广告；
7. 未预期异常以固定消息清洗；
8. stdout只用于JSONL Response，产品诊断应走stderr；
9. 配置、状态目录与Workspace重叠在Product Config组合根提前拒绝；
10. Runtime、Tool、Workspace和Artifact继续执行各自授权，不把Thread路径当权限。

### 24.2 当前暴露面

App Server会向本地客户端返回Protocol允许的Workspace、用户内容、Tool参数/输出、Approval信息、错误消息
和Artifact页。稳定`KernelError`或`AgentServiceError`的原code、正文及path也经过完整帧保护；
有限当前材料检查不构成任意DLP或旧历史授权。内存中Service还持有：

- Delta正文；
- Thread/Turn ID；
- 后台Task与异常对象直到回调消费；
- 固定Workspace路径；
- 当前连接Client Instance ID。

模块不主动记录这些值，但上层日志和SDK若打印完整Request/Response仍可能泄漏。App Server没有DLP、加密
或日志Redactor端口。

### 24.3 授权假设

当前stdio进程信任启动它的本地父进程。同一Session数据库中的所有Thread可被知道ID或调用List的连接查询，
`clientInstanceId`只用于幂等命名空间，不是安全身份。构造同一Session对象校验不等于Tenant或物理DB授权。固定Workspace也只在Create时检查。任何多租户或
远程部署必须新增：认证、Thread所有权、Tenant分区、速率限制、Origin/TLS、消息审计和状态目录隔离。

## 25. 重点类、函数与接口

### 25.1 重点符号

| 符号 | 职责 | 拥有状态 | 输入/输出 | 错误/取消 |
|---|---|---|---|---|
| `ConnectionState` | 单连接五态枚举 | 无 | 状态值 | 非法时机由Server返回错误或忽略Notification |
| `AgentProtocolServer` | Frame、状态、能力、路由和错误映射 | State、Client ID、Limits、Methods、Delta能力 | bytes → 0/1 Response frames | 清洗Codec/Params/Service/Kernel/Unexpected错误 |
| `AgentProtocolServer.process_frame` | 单帧总入口 | 读取/更新连接状态 | bytes → tuple[bytes] | Closing、Decode、Method和业务分支 |
| `AgentProtocolServer.close` | 关闭连接服务 | State | 无 → 无 | Service失败会向上传播 |
| `AgentServiceError` | 稳定应用错误 | code/message/retryable | Exception | Server映射为`-32010/-32011` |
| `AgentApplicationService` | 协议到领域的应用编排 | Tasks、Delta Buffers、Events、fixed Workspace、closed | Params → Protocol Result | 原Params、DTO与稳定错误保护；底层稳定错误转换为AgentServiceError |
| `_command` | 写命令幂等模板 | 无独立状态 | Operation + Result模型 → Result | 尽力持久failed |
| `_spawn` | 进程内Turn驱动去重 | `_tasks` | Thread/Turn ID | Task异常消费，不主动通知 |
| `replay_events` | 持久Event页面 | 无 | Cursor/Limit → Replay | Session和投影错误 |
| `next_events` | Pull-Live长轮询 | Delta Event/Buffer | Wait/Limit → Next Result | Deadline返回Timeout，Close唤醒 |
| `ArtifactPageStore` | Artifact读取最小端口 | 实现者拥有 | Thread/Scope/Artifact/Page → `ArtifactPage` | 下游定义稳定错误 |
| `ScopedProtocolArtifactReader` | 重新授权并投影Artifact页 | Session、Store、Access | 公共读取参数 → Page Result | 无客户端取消/独立Timeout |
| `_StdioReader` | 唯一同步stdin读取泵 | 容量1 Mailbox、守护线程、停止标志 | BinaryIO → 完整行或异常 | 底层读取不可强制中断；停止取消待交付Future |
| `_StdioWriter` | 唯一同步stdout写泵 | 有界Outbox、空间/完成事件、守护线程、Failure | frame/sentinel → 顺序write+flush | 队列/关闭超时；异常延迟到统一清理后传播；不校验短写 |
| `run_stdio` | 协商背压与连接生命周期 | Reader/Writer、Semaphore、Tasks、Stopping | BinaryIO + Server → 无 | EOF、入队/关闭Timeout、Writer异常和Server关闭 |

### 25.2 构造不变量

| 构造 | 当前验证 | 未验证 |
|---|---|---|
| `AgentProtocolServer(service, limits, unavailable_mcp_servers, skipped_mcp_tools)` | ProtocolLimits模型保证范围；按Reader决定方法表；没连上的MCP Server与跳过的MCP工具由协议模型限定长度、格式与条数 | Service是否已关闭；构造后宿主动态改写引用不属支持配置 |
| `AgentApplicationService(runtime, store, requests, reader, workspace)` | Runtime.store与store、Reader.session与store必须为同一对象；拒绝先于fixed Workspace规范化与Delta订阅 | 自定义Request Store物理身份、Runtime Tool根与fixed Workspace一致、Tenant身份 |
| `ScopedProtocolArtifactReader(session, artifacts, access)` | `artifacts.session is session` | Access是否与Runtime相同能力源 |
| `run_stdio(server, streams, timeout)` | Timeout必须大于零；Server Limit已由Protocol模型校验 | BinaryIO短写行为、Streams是否真正独占或可被系统调用中断 |

### 25.3 包级导出

[`app_server.__init__`](../../src/harnessix/app_server/__init__.py)公开`AgentApplicationService`、
`AgentProtocolServer`、`AgentServiceError`、`ConnectionState`和`ScopedProtocolArtifactReader`。
`run_stdio`和`ArtifactPageStore`当前不在包级`__all__`，内部组合根从具体模块导入。

## 26. 重点字段与状态

### 26.1 Server字段

| 字段 | 来源 | 生命周期 | 不变量/敏感性 |
|---|---|---|---|
| `service` | 构造注入 | 整个连接 | 连接关闭时调用其Close |
| `methods` | 固定表+Reader | 构造时冻结 | 排序、唯一；公开能力 |
| `limits` | 服务端默认/注入，initialize后取Min | 当前连接 | Pending和Outbox在READY后使用协商值；Replay仍主要由客户端前置门禁 |
| `state` | Server转换 | NEW到CLOSED | 进程内，不持久 |
| `client_instance_id` | initialize Params | 初始化后固定 | 幂等命名空间，不是授权身份 |
| `item_deltas_enabled` | Client Capability | 初始化后固定 | 控制`events/next`是否消费Delta |

### 26.2 Service字段

| 字段 | 类型 | 语义 | 边界 |
|---|---|---|---|
| `runtime` | `AgentRuntime` | 领域命令和执行所有者 | Service不关闭其生命周期 |
| `store` | `SessionStore` | 查询与Replay权威 | 构造未验证与Runtime Store一致 |
| `requests` | `ProtocolRequestStore` | 写命令幂等和结果 | 与Session非单事务 |
| `artifact_reader` | 可选Reader | Artifact能力门禁 | None时不广告方法 |
| `workspace` | `Path?` | 可选固定Create根 | 只在Thread Create重新验证 |
| `_tasks` | `dict[UUID, Task[Turn]]` | 每Turn最多一个后台Task | 无Service级总数上限 |
| `_delta_limit` | `1000` | 单Thread Deque容量 | 硬编码，不来自协商Limit |
| `_deltas` | Thread→Deque | 未消费Live Delta | 空时删除，Thread总数无上限 |
| `_delta_gaps` | Thread Set | 曾丢最旧Delta | 消费一次后清除 |
| `_delta_events` | Thread→Event | 唤醒长轮询 | 当前运行期不删除 |
| `_unsubscribe_deltas` | Callable | 解除Runtime Listener | Close时调用一次 |
| `_closed` | bool | 关闭长轮询与Close幂等 | 不被所有公开Service方法检查 |

## 27. 核心业务逻辑伪代码

### 27.1 单帧处理

```text
process_frame(frame):
    if state is CLOSING or CLOSED:
        return server_closing error

    decode strict Protocol frame
    if decode fails:
        return mapped parse/request error with id null

    if Notification:
        try handle initialized acknowledgement
        ignore invalid or unknown notification
        return no response

    if method == initialize:
        return initialize response
    require state == READY
    require method in advertised methods

    try:
        params := strict method-specific model
        result := application_service.dispatch(params)
        return success response(result)
    catch method-param validation:
        return invalid_params(first_path)
    catch stable service/kernel error:
        return bounded stable error
    catch unexpected:
        return fixed internal_error without original exception
```

### 27.2 后台接受与驱动

```text
start_turn(client, params):
    operation:
        turn := runtime.accept_turn(thread, prompt, request_id, budget)
        return public TurnResult(turn)

    after_result(result):
        if result.status == ACCEPTED:
            spawn_once(result.turn_id, runtime.resume_turn)

    return command_template(
        claim before operation,
        complete before after_result,
        replay completed result and repeat after_result
    )
```

### 27.3 stdio运行

```text
run_stdio(server, input, output):
    validate positive outbound timeout
    start one daemon reader pump with capacity-1 inbox
    start one daemon writer pump with server-bounded outbox

    while input, writer and stopping race remains active:
        line := await reader inbox
        if EOF, writer done or stopping: break

        if server not READY:
            process line inline and enqueue under current negotiated outbox limit
        else:
            lazily create pending semaphore from negotiated limit
            acquire one slot and spawn request task

    finally:
        stop reader pump
        close server and wake/cancel background turn tasks
        await all accepted request tasks
        enqueue writer sentinel and await within timeout
        stop writer pump

    rethrow writer failure after cleanup
    if queue or close deadline expired: raise TimeoutError
```

### 27.4 Artifact读取

```text
read_artifact(thread_id, artifact_id, page):
    thread := session.get_thread(thread_id)
    scope := access.artifact_workspace_scope(thread.workspace, new cancel token)
    artifact_page := artifact_store.read(thread_id, scope, artifact_id, page)
    return strict public page projection
```

## 28. 可观测性与运维诊断

App Server当前没有注入[`Observability`](observability.md)端口，也没有模块级Logger调用。运行时可见信号主要是：

- JSON-RPC错误码、`retryable`和首字段Path；
- Protocol Request记录的Method/State/时间/摘要；
- Thread Snapshot、Session Event Replay和Turn Public Failure；
- SDK Transport的EOF、Malformed Response和子进程退出错误；
- Product Config启动阶段的稳定Kernel Error。

### 28.1 建议但尚未实现的低基数信号

| 类型 | 信号 | 推荐低基数属性 |
|---|---|---|
| Counter | `app_server.requests` | method、result class |
| Histogram | `app_server.request.duration` | method，不放Thread/Request ID |
| Gauge | `app_server.pending` | service instance role |
| Gauge | `app_server.outbox.depth` | service role |
| Counter | `app_server.connection.closed` | eof/slow_writer/writer_error/shutdown |
| Counter | `app_server.delta.dropped` | reason=buffer_full |
| Histogram | `app_server.replay.lag` | 不含Thread ID的桶化值 |
| Gauge | `app_server.background_turns` | 无用户标识 |

任何信号都不得记录Prompt、Answer、Tool参数/结果、Workspace、Approval Reason、Artifact正文或完整异常。业务
恢复继续依赖Session/Protocol账本，而不是Trace或日志。

## 29. 源码、测试与决策映射

### 29.1 核心源码映射

| 设计元素 | 源码 | 关键符号 | 测试 | 测试符号 |
|---|---|---|---|---|
| 连接状态与方法 | [`server.py`](../../src/harnessix/app_server/server.py) | `SERVER_METHODS`、`ConnectionState` | [`test_server_sdk.py`](../../tests/app_server/test_server_sdk.py) | `test_handshake_enforces_state_version_and_params` |
| 帧总入口与错误清洗 | [`server.py`](../../src/harnessix/app_server/server.py) | `AgentProtocolServer.process_frame` | 同上 | `test_internal_validation_failure_is_not_reported_as_invalid_params` |
| Params分派 | [`server.py`](../../src/harnessix/app_server/server.py) | `_params`、`_dispatch` | Protocol/App Server测试 | 握手、Workspace和方法纵向测试 |
| 命令模板 | [`service.py`](../../src/harnessix/app_server/service.py) | `_command` | [`test_server_sdk.py`](../../tests/app_server/test_server_sdk.py) | `test_agent_sdk_drives_turn_replay_and_duplicate_command`、`test_same_command_key_with_different_prompt_returns_conflict` |
| 崩溃后后台驱动 | [`service.py`](../../src/harnessix/app_server/service.py) | `_spawn`、`start_turn` | 同上 | `test_completed_ledger_recovers_accepted_turn_after_restart` |
| Service关闭 | [`service.py`](../../src/harnessix/app_server/service.py) | `close` | 同上 | `test_service_shutdown_is_bounded_and_persists_cancel` |
| Thread过滤分页 | [`service.py`](../../src/harnessix/app_server/service.py) | `list_threads` | 同上 | `test_thread_list_filters_before_pagination` |
| Question恢复驱动 | [`service.py`](../../src/harnessix/app_server/service.py) | `respond_question` | 同上 | `test_sdk_question_response_resumes_background_turn`、`test_completed_question_command_recovers_before_background_spawn` |
| Approval恢复驱动 | [`service.py`](../../src/harnessix/app_server/service.py) | `respond_approval` | 同上 | `test_sdk_approval_response_drives_decided_turn` |
| Replay与长轮询 | [`service.py`](../../src/harnessix/app_server/service.py) | `replay_events`、`_next_snapshot`、`next_events` | 同上 | `test_events_next_delivers_live_delta_then_durable_replay`、`test_events_next_returns_progress_arriving_at_timeout_boundary` |
| Delta边界 | [`service.py`](../../src/harnessix/app_server/service.py) | `_receive_delta`、`_take_deltas` | 同上 | `test_events_next_marks_bounded_delta_buffer_gap`、`test_events_next_omits_deltas_when_client_did_not_negotiate_them` |
| stdio生命周期 | [`stdio.py`](../../src/harnessix/app_server/stdio.py) | `_StdioReader`、`_StdioWriter`、`run_stdio` | 同上 | `test_stdio_uses_jsonl_and_closes_on_eof`、`test_stdio_writer_failure_wakes_open_input_and_closes_server` |
| READY并发 | [`stdio.py`](../../src/harnessix/app_server/stdio.py) | `slots`、`dispatch` | 同上 | `test_stdio_long_poll_does_not_block_concurrent_request`、`test_stdio_honors_negotiated_pending_request_limit` |
| 慢输出收敛 | [`stdio.py`](../../src/harnessix/app_server/stdio.py) | `_StdioWriter.enqueue/close`、`run_stdio` | 同上 | `test_stdio_closes_slow_client_without_session_damage`、`test_stdio_writer_failure_wakes_open_input_and_closes_server` |
| Artifact重新授权 | [`artifacts.py`](../../src/harnessix/app_server/artifacts.py) | `ScopedProtocolArtifactReader.read` | 同上 | `test_artifact_read_is_advertised_only_with_scoped_reader` |
| 默认产品装配 | [`product_runtime/server.py`](../../src/harnessix/product_runtime/server.py) | `run_product_stdio` | [`test_server_and_cli.py`](../../tests/product_runtime/test_server_and_cli.py) | `test_product_server_starts_and_closes_on_eof_without_model_request`、`test_fixed_workspace_rejects_other_thread_roots` |

### 29.2 客户端纵向映射

| 行为 | 测试 |
|---|---|
| Notification不等待Response | `test_subprocess_notification_does_not_wait_for_response` |
| Response乱序按ID归并 | `test_subprocess_transport_routes_out_of_order_responses` |
| Malformed Response结算全部Pending | `test_subprocess_transport_fails_all_pending_on_malformed_response` |
| 薄CLI全页列表与停滞Cursor拒绝 | [`test_agent_cli.py`](../../tests/app_server/test_agent_cli.py) `test_thin_cli_lists_all_pages_and_rejects_stalled_cursor` |
| 薄CLI使用协商事件页上限 | 同文件`test_thin_cli_uses_negotiated_event_page_limit` |
| 薄CLI遇超限事件页减半重读 | 同文件`test_thin_cli_halves_event_pages_rejected_as_oversized` |
| Question驱动保持模型Transcript | 同文件`test_thin_cli_drives_question_and_preserves_model_transcript` |
| 快速终态仍回放最终文本 | 同文件`test_thin_cli_replays_final_text_when_turn_completed_before_follow` |
| 批次审批前先读取Diff | 同文件`test_thin_cli_reads_diff_before_batch_approval` |

### 29.3 ADR与研究

| 资料 | 决策范围 |
|---|---|
| [ADR 0009](../adr/0009-app-server-protocol.md) | 标准JSON-RPC与stdio JSONL初始选择 |
| [ADR 0070](../adr/0070-agent-protocol-v1-boundaries.md) | 公共投影、游标、命令身份和兼容 |
| [ADR 0071](../adr/0071-headless-app-server-and-sdk-lifecycle.md) | 命令顺序、后台驱动、单Reader/Writer和关闭 |
| [ADR 0072](../adr/0072-durable-interaction-and-pull-live-stream.md) | 持久Question/Steer与Pull-Live Delta |
| [ADR 0089](../adr/0089-bounded-local-transport-lifecycle.md) | 守护I/O泵、协商背压、Writer故障唤醒与有界关闭 |
| [可靠性与性能研究](../research/reliability-and-performance.md) | Codex/OpenCode/Claude Code固定版本的背压、关闭与长期容量证据 |
| [Agent Protocol与产品运行时研究](../research/agent-protocol-product-runtime.md) | Codex、OpenCode、Claude Code固定版本证据与独立结论 |
| [0.8产品运行时设计](../m08-product-runtime-and-extensions.md) | 跨Protocol/App Server/SDK/配置/扩展的里程碑视图 |

## 30. 测试设计与证据边界

### 30.1 已证明范围

- 两步握手、未知初始化字段、READY状态和默认Delta能力；
- Service内部Validation Error不会伪装成客户端Params错误；
- Command重放、参数冲突、Protocol完成后未Spawn的重启恢复；
- Thread归档过滤先于分页；
- Service关闭宽限后Runtime提交Cancelled；
- 子进程Notification单向、Response乱序和Malformed Response错误结算；
- JSONL EOF关闭、长轮询与查询并发、有限输入下慢Writer有界收敛；
- 协商`maxPendingRequests=1`时第二个READY Request不会越过首个长轮询；
- stdout失败能在stdin仍打开时唤醒主循环、关闭Server并传播原Writer异常；
- stdout永久慢写会在期限内返回`TimeoutError`且不损坏Session持久事实；
- Question和Approval响应后后台执行、已完成Question命令重放恢复；
- Delta低延迟、持久终态、Deadline边界、1000条溢出Gap和能力门禁；
- Artifact只在Scoped Reader装配时广告并按页读取；
- 薄CLI只依赖SDK完成协商上限内分页、提问、快速终态回放和Diff后审批；
- 薄CLI把思考预览逐行标注为“思考：”，其后的正文、事件行与提问另起一行；
- 薄CLI遇到自身审批策略不处理的待审批项时，先等`SYSTEM_DECISION_GRACE_SECONDS`（3秒）并以1秒等待继续读事件，宿主系统策略（本机沙箱内命令自动批准）在此期间决定的不再提示人工；仍未决定才提示或在非交互时判为需要人工；
- 薄CLI的事件页被服务端以`response_too_large`（超过协商消息字节）或`public_output_limit`（超过公开数据保护扫描上限）拒绝时，减半页长重读，页长随后保持缩小；
- Product启动失败不会提前激活配置或开放协议，固定Workspace拒绝其他Create根。

### 30.2 尚未证明范围

- 非1.0版本返回专用`unsupported_protocol_version`；
- Server端Replay Limit二次收紧；所有原出站Response的协商UTF-8字节门禁已实现；
- `BinaryIO.write`短写、Service Close异常和Writer/Reader同时失败的优先级；
- 任意第三方永久阻塞I/O线程本身可被强制回收；当前只证明主协程有界退出；
- CLOSING/CLOSED状态仍保持合法Notification不产生Response；
- Runtime/Session/Request Store错误装配在构造时失败关闭；
- 状态目录复用于不同固定Workspace时旧Thread不可见；
- 大量Thread、长Replay、数日Delta和后台Task的内存/延迟Soak；
- 多客户端、远程认证、多租户和Thread授权；
- App Server专用Trace、Metric、结构化日志和敏感字段回归。

## 31. 已知限制、风险与后续工作

| 优先级 | 限制/风险 | 影响 | 后续归属 |
|---|---|---|---|
| P0 | 非1.0版本被Literal校验提前归为`invalid_params`，显式版本错误分支不可达 | 错误合同与ADR不一致 | Protocol兼容修复 |
| 已关闭 | 原出站Response协商UTF8门禁 | `publish_frame`超限返回`response_too_large`，无原字节进入Writer | [帧详设](../changes/m09-4a-protocol-frame-publication.md) |
| P1 | Reader/Writer底层同步系统调用不能被Python通用强制中断 | 主协程已可有界退出，但第三方流可能留下daemon I/O线程 | 0.9.3d真实Pipe Soak、0.9.5平台发行 |
| P1 | Delta只有单Thread上限，无Thread总数/总字节上限，未协商客户端仍缓存 | 长会话多Thread内存增长 | 0.9.3b容量治理 |
| P1 | Replay读取全部事件尾部后截页，Thread List加载全部尾部聚合 | 大历史性能退化 | 0.9.3b索引与基准 |
| P1 | fixed Workspace只限制Create，状态目录未持久绑定Workspace | 误复用状态根可暴露旧Thread元数据 | 0.9.4安全、0.9.5安装隔离 |
| P1 | Service不验证Runtime/Session/Request Store/Tool Workspace装配一致 | 自定义宿主误装配可能读写不同事实源 | Product Config构造不变量 |
| 部分关闭 | 稳定Kernel/Service错误完整原帧受当前材料保护 | 未登记历史仍开放；当前材料的Service错误保护见后续查询详设，不以替换改变身份 | 原帧详设及后续历史授权 |
| P1 | Background Task异常只消费、不产生模块级信号 | 若Runtime未形成终态，故障难诊断 | 0.9.3c可观测性与恢复扫描 |
| P2 | `_delta_events`按Thread增长且不删除 | 超长进程积累对象 | 0.9.3b清理策略 |
| P2 | Artifact内部Cancel Token无法由客户端取消且无读Timeout | 慢Store占用pending slot | Artifact/SDK取消合同 |
| P2 | `turn/resume`在Request内等待完整Runtime恢复 | 长Turn占用一个slot且响应延迟高 | 明确异步接受/查询语义 |
| P2 | Method能力不按Runtime Question/Approval能力细分 | 客户端可能调用路由存在但领域不可用的方法 | 能力模型演进 |
| P2 | `run_stdio`不校验短写 | 非标准BinaryIO行为可能截断帧 | Transport合同加固 |
| 已关闭 | Closing/Closed合法Notification | 有界Codec区分后无响应，请求固定null关闭错误 | `test_frame_publication.py`关闭回归 |
| P2 | Service Close错误可中断后续Pending/Writer清理 | 复合故障收敛不完整 | 0.9.3c关闭故障测试 |

## 32. 验收标准

- [x] 需求、目标、非目标、默认与显式装配边界完整；
- [x] stdio、Server、Service、Artifact四层职责和禁止依赖完整；
- [x] 连接状态、握手、方法、参数与错误映射对应实际源码；
- [x] 写命令、后台驱动、崩溃窗口和领域幂等关系完整；
- [x] Thread/Turn/Approval/Question方法及固定Workspace差异完整；
- [x] Durable Replay、Live Delta、Gap、长轮询竞态和恢复完整；
- [x] 单Reader/Writer、Semaphore、Outbox、EOF、慢客户端和关闭顺序完整；
- [x] Artifact重新授权、默认产品实际装配和取消缺口明确；
- [x] 持久事实、内存状态、并发、线性化点和资源上限完整；
- [x] 安全、隐私、可观测性和大规模运行限制未被夸大；
- [x] 重点类、字段、伪代码、源码、测试、ADR和研究双向映射；
- [x] 链接、Mermaid、专项测试、全仓检查和文档索引同步均已通过。

## 33. 维护规则

以下变化必须在同一提交更新本文及对应Protocol/SDK/产品文档：

1. `SERVER_METHODS`、Connection State、initialize或能力广告变化；
2. Params分派、JSON-RPC错误码、稳定错误正文或异常清洗变化；
3. `_command`的Claim/Operation/Complete/Spawn顺序或失败持久化变化；
4. 后台Task触发状态、去重、异常、关闭或恢复策略变化；
5. Thread分页、Workspace固定、状态目录绑定或已有Thread授权变化；
6. Replay查询、Cursor、Delta Buffer、Gap、Deadline或轮询频率变化；
7. pending、Outbox、Writer、Reader、EOF、Timeout或关闭顺序变化；
8. Artifact Reader构造、Scope、Cancel、分页或方法广告变化；
9. Product Config组合根中的App Server装配、所有权或平台边界变化；
10. 远程传输、认证、多客户端、多租户、观测或资源预算变化。

重大语义变化先使用[重大变更设计模板](../governance/templates/change-design-template.md)评审。当前风险表中的
实现缺口不得通过只修改ADR或宣传材料关闭；必须有生产实现、失败/恢复测试、真实场景验证和文档同步。

## 34. 0.9.1e1默认Artifact协议闭环

Product Config组合根把同一Session绑定`SQLiteArtifactStore`注入Tool、Agent和
[`ScopedProtocolArtifactReader`](../../src/harnessix/app_server/artifacts.py)，再把Reader传给
`AgentApplicationService`。Server由真实Reader决定`artifact/read`方法和`artifactPages`能力，不引入静态谎报。

```mermaid
sequenceDiagram
    participant C as SDK/CLI
    participant S as AgentProtocolServer
    participant R as ScopedProtocolArtifactReader
    participant D as SessionStore
    participant A as ArtifactStore
    C->>S: initialize
    S-->>C: methods includes artifact/read, artifactPages=true
    C->>S: artifact/read(threadId, artifactId, offset, limit)
    S->>R: bounded params
    R->>D: load thread and workspace
    R->>R: obtain current workspace scope
    R->>A: read(thread, scope, artifact, page)
    A-->>C: public ref + bounded text page
```

默认装配不改变Protocol v1请求/响应形状。未知Artifact、其他Thread/Scope、过期、损坏或缺少Session反向引用继续统一失败；
客户端不能提交Workspace Scope。Reader仍使用内部`CancelToken`且没有连接级读Timeout，这是0.9.3a后仍保留的可靠性缺口。
产品级测试[`test_product_server_advertises_default_scoped_artifact_reader`](../../tests/product_runtime/test_server_and_cli.py)在不发送
模型请求的真实stdio生命周期内验证握手与读取路由。

## 35. 默认Patch协议组合（0.9.1e3）

App Server仍只负责协议连接、请求幂等、事件读取和生命周期，不拥有Patch权限。产品组合根把Agent Gateway注入`AgentRuntime`后，模型可在受支持的POSIX或Windows原生NTFS Workspace看到`apply_patch_batch`；App Server把Session中的已有`patch_batch`审批、`artifact/read`和最终Tool Result原样投影给客户端。

Review Artifact与只读Tool Artifact共用Scoped Reader，但用途、反向引用和摘要分别校验。客户端断开或重复`approval/respond`不会创建新Action；协议请求账本重放原结果，Router审批Checkpoint仍是执行授权。Windows文件事务与审批编码专项见[原生NTFS设计](../changes/m09-r4-windows-native-file-transactions.md)，不据此声明Windows 11完整编码已认证。

默认纵向链由[`test_server_and_cli.py`](../../tests/product_runtime/test_server_and_cli.py)覆盖，App Server通用重放与关闭仍由[`test_server_sdk.py`](../../tests/app_server/test_server_sdk.py)覆盖。

### 35.1 Thread列表的有界页读取（0.9.3d）

[`AgentApplicationService.list_threads`](../../src/harnessix/app_server/service.py)只解析Protocol的UUID游标，
再向[`SessionStore.list_thread_page`](../../src/harnessix/session/ports.py)传入`after/archived/limit`。
Store先按归档状态和游标过滤，再取`limit+1`个ID，并在同一SQLite只读事务中校验不超过`limit`个
Thread快照；Service仅负责投影`ThreadView`和从返回页的末项形成`next_cursor`。旧实现每页重读所有剩余
Thread再截断，会在500 Thread/50每页完整遍历时触发约2,750次单Thread读取；新的读取量按页上限
约束。Archive表达式索引、完整性失败语义和部署迁移见[Session模块设计](session.md)及
[专项详设](../changes/m09-3d-thread-list-and-recovery-read-path.md)。协议字段不变；跨请求插入/归档
仍不提供全局快照语义，且未新增Workspace级多租户授权。

### 35.2 公开预算的无损领域转换

`start_turn`和`retry_turn`在原命令Operation中调用
[`service._budget`](../../src/harnessix/app_server/service.py)。输入`PublicBudget`已经通过严格协议校验；
转换必须显式`model_dump(by_alias=False)`，再交给原`Budget.model_validate`。
公共模型默认导出驼峰JSON，领域模型没有这些别名；直接使用默认导出会产生内部校验失败。

| 公共JSON | 内部领域字段 | 责任边界 |
|---|---|---|
| `maxSteps` | `max_steps` | 不改步骤上限 |
| `maxTokens` | `max_tokens` | 不改Token上限或计价 |
| `timeoutSeconds` | `timeout_seconds` | 保留有限正数及原期限语义 |
| `maxOutputChars` | `max_output_chars` | 不扩大输出预算 |
| `maxToolCallsPerStep` | `max_tool_calls_per_step` | 不改变工具并行或审批权限 |

`None`仍交由Runtime选择默认预算；合法显式预算不能静默降级为默认值。
原公共请求指纹、Claim/Complete顺序、公开响应和Session事件均不变，不需要数据迁移。
同幂等键改变预算仍冲突；非法预算在Claim和Turn之前拒绝。
[专项设计](../changes/m09-r3-public-budget-domain-mapping.md)及
[回归](../../tests/app_server/test_budget_mapping.py)覆盖五字段、启动、Retry、Session重开及原拒绝边界。

## 36. 变更记录

| 文档版本 | 代码版本 | 日期 | 变更摘要 |
|---:|---|---|---|
| 22 | ADR 0127第3版增量 | 2026-12-07 | `AgentProtocolServer`与`prepare_initialization`新增`skipped_mcp_tools`，原样写进握手结果；补记第2版的`unavailable_mcp_servers`增量当时没有改版本号 |
| 21 | `9fbf16d3` 增量 | 2026-11-20 | `harnessix exec`摘要的`commands`同时列沙箱外命令（`host_command.*`）：沙箱不可用时每条命令都是沙箱外命令，此前`commands`为空，而`verification`早已把它们算作检查；`run_profile`没有命令文本，仍不列 |
| 20 | ADR 0167增量 | 2026-11-17 | 压缩进度项（`compaction_progress_item_id`）同正文流一样按客户端声明的`PreviewStreams`能力过滤 |
| 19 | ADR 0168增量 | 2026-11-16 | Turn停下来等客户端（审批、提问）或已经结束时，Session追加通知立即唤醒`events/next`的长轮询（`query_runtime.ThreadSignals`）；其余事件仍由50毫秒重读取走（自`feat/r2-cmdpath`移植） |
| 18 | `3e2f83d8` 增量 | 2026-11-15 | `harnessix exec`的JSON摘要写到标准输出、而标准输出不是终端（重定向或管道）时只写ASCII（`exec_cli._write_summary`）：Windows PowerShell 5.1的`>`与管道按系统代码页转码，中文吞掉引号后JSON无法解析；解析出的内容不变，终端里照常显示中文，`--summary-file`照常按UTF-8写原文（Issue #26的Windows复测发现，负责人2026-11-15选A） |
| 17 | `98e58f5d` 增量 | 2026-11-14 | 瘦CLI的审批提示写明工具、完整命令、理由与要修改的文件（`agent_cli.approval_prompt`，控制字符转成可见转义）；`harnessix exec`的提示写到标准错误、不受`--quiet`影响，标准输出只留给JSON摘要（Beta Issue #26） |
| 16 | `a47ce892` 增量 | 2026-11-13 | 瘦CLI配了审批策略时，提示处由人输入的决定记`<主体>:interactive`，与策略决定区分（`agent_cli._actors`，Beta Issue #23） |
| 15 | `f24afce5` 增量 | 2026-11-13 | `harnessix exec`摘要的`verification`改由`product_ui.verification.verification_summary`计算（逻辑不变，与终端界面共用，Beta Issue #9） |
| 14 | `6d0c6152` 增量 | 2026-11-13 | 薄CLI的过程文本给思考预览逐行加“思考：”标注，其后的输出另起一行（`LabelledThinkingConsole`）；此前思考内容没有标注并与下一条输出接在同一行 |
| 13 | `a22e64ee` 增量 | 2026-11-13 | 预览流（思考预览、生成进度）的开关合并为`preview_streams.PreviewStreams`，握手时按客户端能力确定，`events/next`据此滤掉未声明的预览增量；新增`generation_progress`能力（ADR 0156） |
| 12 | `1d857b39` 增量 | 2026-11-10 | 未声明`reasoning_deltas`的连接不收思考预览增量（0.10.0b9） |
| 11 | `6376b10c` 增量 | 2026-11-10 | 薄CLI对自身不处理的待审批项先等3秒系统决定，修复`exec`在沙箱命令自动批准前误判需要人工（0.10.0b2） |
| 10 | `44d044fe12a04cb33482143bd5a03b1183685394` | 2026-11-10 | 同步合入主线的薄CLI行为：事件页因`response_too_large`被拒时与`public_output_limit`一样减半页长重读 |
| 8 | `184fb125f6159de4202a64a525f6b5cc99f0ab97` | 2026-09-29 | 显式公共预算转换使用内部字段名；同步现行Windows受管Patch边界，保持公开JSON、幂等与持久事实合同 |
| 7 | `aa3372c0eb0c3b4ab674b19d26754a80dd035b46` | 2026-09-24 | Thread列表委托Session有界索引页读取，保持游标与公开投影合同不变；跨平台候选与CI验收见专项详设 |
| 6 | `f11359447f3bc68ffb97a100bb8b4bbcc1a891e5` | 2026-09-20 | 0.9.3a改为守护Reader/Writer泵，贯穿协商Pending/Outbox限制，并让Writer故障与出站Timeout有界唤醒主循环 |
| 5 | `71a479439edcdd29b863ec3a9bad7a52586dd1bf` | 2026-09-13 | 同步默认POSIX Patch的协议组合、Review分页、审批重放和Windows省略边界 |
| 4 | `82e247a8d083f3f8a7d68ee091a43d59096f298d` | 2026-09-13 | 同步0.9.1e1默认Artifact Reader、动态能力广告、Scope重新授权和剩余取消边界；[CI 34739842959](https://github.com/carrie1988/Harnessix/actions/runs/34739842959)全矩阵通过 |
| 3 | `608c548feb909aa5ae572bab7db35859283d3d01` | 2026-09-13 | 薄CLI按握手协商值限制Replay和Next事件页，避免SDK前置门禁暴露后继续发送超量请求 |
| 2 | `658e04d216d7d7efb01cd2e6a9db9788917552b9` | 2026-09-12 | 接入SDK现行模块设计，明确客户端传输、响应归并与恢复责任的后续阅读入口 |
| 1 | `8cd3358bdf0e8f550d7584ee3d81b5e5f7ae4e3e` | 2026-09-12 | 建立App Server现行模块设计，覆盖连接、应用服务、stdio、Artifact、并发背压、关闭恢复、默认装配及真实实现差距 |


## 37. 命令持久前与回执公开保护

`command_runtime.execute_command`承载原Claim、缓存重放和Complete/Fail生命周期；`service._command`仅装配。
完整原clientId、method和参数在Store任何访问前检查；已有completed/failed原结果与本次原投影检查后才能返回。
入站拒绝不生成请求回执；Claim后拒绝不能覆盖旧completed事实。`AgentServiceError`仍从原service路径导入。

[输入与回执详设](../changes/m09-4a-input-persistence-boundary.md)给出调用链、字段、错误和恢复边界。
原始JSON-RPC id、非法参数key校验path及查询原响应在后续[帧详设](../changes/m09-4a-protocol-frame-publication.md)中统一保护；
命令保护本身不覆盖这些边界，有限当前材料检查也不授权旧历史或全部Protocol安全。


## 0.9.4a 原封套与完整原帧公开边界

原协议id先单独检查，再检查完整原封套含method、未知字段和键；准入先于类型化Params、ACK、握手与Store。
`validate_public_frame`复用纯`protect_jsonl`，`publish_frame`对完整原UTF8含换行响应检查协商限额和当前材料。
initialize由`prepare_initialization`返回未提交候选，检查通过后Server复核NEW/关闭状态再原子提交；通知拒绝无响应。
动态错误路径亦受原字节检查；固定紧急控制错误是有限例外，不回显未检查字段、不递归使用失效保护器。

完整架构、五图、接口/字段、取消/超时/并发、部署与源码导航见[原帧详细设计](../changes/m09-4a-protocol-frame-publication.md)。
[ADR-0100](../adr/0100-protocol-frame-and-handshake-publication.md)与[固定证据](../validation/protocol-frame-publication-2026-09-28-v1/README.md)
该固定版本证据保留直接Service查询等开放边界；后续[查询边界详设](../changes/m09-4a-query-publication-boundary.md)补齐当前材料的Service原DTO保护。
旧历史授权、全部Provider和跨重启Seal仍开放，不授予整个0.9发布。


## 导出查询原DTO保护与Session宿主绑定

六查询在Store/Reader/恢复与Live信号注册之前检查完整原Params，原DTO及稳定错误在返回之前检查；
恢复回调晚于完整公开快照检查，取消/拒绝/关闭竞态不新增后台Turn。Runtime.store、查询Session、
Artifact Reader.session在构造时要求同一对象，拒绝早于Workspace解析及Delta订阅。
未新增Schema、数据库或服务；内部Replay候选不构成授权，50ms长轮询只在最终返回点执行完整公开检查。

完整架构、五图、字段、接口、错误/取消/恢复、部署和源码导航见[查询边界详设](../changes/m09-4a-query-publication-boundary.md)。
旧未登记历史、跨重启Seal、全部Provider、内部聚合/Store权限和自定义Request Store物理身份仍开放，不宣称0.9.4a完成。
