---
doc_type: module-design
status: current
version: 28
code_revision: 7a9386e0d58a238d1bfbae6bcc8ff62ea7d57e1e
owners:
  - core
modules:
  - session
  - agent
related_adrs:
  - docs/adr/0200-beta-drops-old-data-compatibility.md
  - docs/adr/0010-session-store-and-recovery.md
  - docs/adr/0021-session-wal-initialization.md
  - docs/adr/0060-thread-lifecycle-and-authority-free-forks.md
  - docs/adr/0061-terminal-turn-retry-and-provider-neutral-history.md
  - docs/adr/0080-capability-proven-product-action-composition.md
  - docs/adr/0081-single-coding-agent-product-boundary.md
  - docs/adr/0090-plan-first-store-maintenance-and-backup.md
  - docs/adr/0106-v1-release-scope-and-risk-based-gates.md
  - docs/adr/0126-incremental-session-history-verification.md
  - docs/adr/0133-parsed-projection-reuse-and-reducer-sharing.md
  - docs/adr/0168-host-overhead-per-model-step.md
related_tests:
  - tests/session/test_append_signal.py
  - tests/session/test_authenticated_history.py
  - tests/session/test_read_original_bytes.py
  - tests/session/test_parsed_projection_cache.py
  - tests/session/test_authenticated_body_refs.py
  - tests/contracts/session.py
  - tests/agent/test_session_contract.py
  - tests/agent/test_store.py
  - tests/agent/test_session_upgrade.py
  - tests/agent/test_storage_failures.py
  - tests/agent/test_wal_initialization.py
  - tests/agent/test_trusted_action_runtime.py
  - tests/context/test_thread_lifecycle.py
  - tests/governance/test_product_runtime_convergence.py
  - tests/agent/test_store_maintenance_boundary.py
supersedes: []
---

# Session模块设计

## 当前增量：迁移清单单一入口与冻结的当前格式（ADR 0200）

- 新模块[`migration_catalog.py`](../../src/harnessix/session/migration_catalog.py)：`session_migrations()`按文件名顺序读出随程序发布的迁移（版本号、SQL文本、SHA-256），`current_migration_checksums()`给出当前完整集合；`CURRENT_EVENT_SCHEMA_VERSION`与`CURRENT_PROJECTION_VERSION`都是22。[`_apply_migrations`](../../src/harnessix/session/sqlite.py)改用这份清单，版本号、摘要算法与执行顺序都不变。
- beta阶段当前格式冻结（32个迁移、事件v22、投影与Seal 22），不压缩迁移、不重新编号。产品打开`sessions.db`之前由[`product_config/state_format/session_store.py`](../../src/harnessix/product_config/state_format/session_store.py)只读判断，命中下列任一条即以`product_state_version_unsupported`拒绝、库不改动：已应用的迁移不是完整的32个（真子集或摘要不同；含更高版本时仍由本模块报`schema_too_new`）；签名检查点的投影版本低于22或缺少该字段；某个Thread序号1的事件低于v22；含`process_output`、`batch_plan`、`batch_effect`用途的Artifact。
- 本模块的兼容读取已删除（[变更设计](../changes/beta-drops-old-data-compatibility.md)第14节）：只登记了前若干个迁移的库由Store以`schema_too_old`拒绝、库不改动（见12.1）；投影行版本不是22时，高于22报`projection_too_new`、低于22报`projection_too_old`；事件Seal的`event_schema_version`与检查点的`projection_version`只能是22（字段仍参与MAC，名字与取值不变），缺少字段或取其他值的Seal按`publication_history_unproven`拒绝；解析缓存不再按投影版本区分。
- Artifact的来源认证（[`ArtifactPublicationSeal`](../../src/harnessix/session/store_publication.py)）的`artifact_purpose`只剩
  `tool_result`、`action_review`、`action_output`：已删除功能的`batch_plan`、`batch_effect`、`process_output`不再接受，
  带它们的Seal解析失败、按来源无法证明拒绝。MAC输入只含字段取值，当前三种用途的Seal字节与MAC不变；迁移里
  `purpose`的CHECK约束不变。

## 当前增量：投影读取少算一次摘要、写入方预填解析结果（ADR 0168第3版D1、D2、D4）

- D2：一次认证读取只算一次投影SHA-256，同一摘要与签名检查点、行内摘要分别比对（[`projection_identity`](../../src/harnessix/session/projection_identity.py)）。
- D1：追加提交后，[`parsed_projection_cache`](../../src/harnessix/session/parsed_projection_cache.py)把Reducer刚得到的Thread记作写入字节的解析结果；第一次及其后每第16次预填真的解析并严格比对，不符时丢弃、记录警告并停止预填。每次读取的摘要、MAC与SQL核对不变。
- D4：`SessionStore.committed_sequence`返回投影行记录的序号，供追加的期望序号使用；没有投影行时走`get_thread`。追加事务内的完整核对不变。
- 回归：`tests/session/test_read_original_bytes.py`、`test_projection_prefill.py`、`test_committed_sequence.py`、`test_parsed_projection_cache.py`；根`tests/conftest.py`在整个测试集里核对每一次预填。

## 当前增量：追加提交后的进程内通知（ADR 0168）

`SQLiteSessionStore.appends`是一个[`AppendSignal`](../../src/harnessix/session/append_signal.py)：`append`与
`fork`的事务提交之后、且确有新事件时（幂等重放不算），在`session.after_commit`故障注入点之后把追加后的
Thread交给订阅者。`SessionStore`端口声明该属性。

- 通知只是“现在重读能看到这次追加”的提示，不是事实来源：订阅者必须仍从存储读取并保留自己的定时重读。
- 订阅者抛出的异常被吞掉：追加已经提交，不能让调用方把它当作写入失败。
- Artifact发布等自带事务、直接调用`_append_in_transaction`的写入不发通知。
- 三处重复的“提交、故障注入点”收拢为`SQLiteSessionStore._commit`，顺序不变。

当前唯一的订阅者是App Server的长轮询唤醒。回归见[追加通知](../../tests/session/test_append_signal.py)。

## 当前增量：类型化工具拒绝与配套协议升级

当时新写事件及派生投影显式21，migration31推进最低Reader。追加批次/Replay尾/Snapshot/Fork验证拒绝闭合；不更改MAC域、不补签历史。v20、v21的读取已随ADR 0200删除，现在只读写v22。

完整契约、流程/时序/数据流、异常、迁移与回退见[专项详细设计](../changes/m09-r3-unknown-tool-recovery.md)。
对应回归见[验证用例](../../tests/session/test_rejection_publication_versions.py)。此增量不构成R3真实编码质量或R4完整Git交付通过。
以下历史版本小节用于解释演进；新写版本与新连接行为以此节及现行摘要为准。

## 1. 文档摘要

| 项目 | 内容 |
|---|---|
| 当前能力 | Agent Event Log、Thread快照、批次原子追加、Sequence CAS、幂等Event、Fork、重放、投影修复、单Runtime Owner、SQLite迁移/WAL，以及认证共库容量；旧式库保留有限Plan-first和候选恢复 |
| 本文状态 | 当前实现；`session`包现行实现的事实源 |
| 代码版本 | 当前研究基线`554618ccc47bcf537c034672631db7a11cef655e`；R1维护及Git记录认证增量分别见对应详设与验证包 |
| 当前实现 | `SQLiteSessionStore`；`SessionStore`端口允许后续实现，但当前没有生产级远端Session Store |
| 兼容边界 | 只读写当前格式（ADR 0200）：Agent Event与投影都是22；数据库恰好是完整的32个迁移且校验和不可变；认证状态不可降级为无Key旧式维护 |
| 上游 | `AgentRuntime`、App Server恢复与Protocol事件查询 |
| 核心保证 | 同一事件批次的Event与Snapshot同事务提交；在线与重放使用同一Reducer |

Session与Trusted Action的Execution Plan、Action Audit及各能力专用效果账本是职责分离的持久事实。
Session保存Agent Thread/Turn语义事实，不承担执行计划、外部副作用终态或对账；Action Audit也不能替代Agent历史。
已删除Action Plane的Effect Journal仅允许离线归档，不参与当前产品启动、恢复或执行。

## 2. 需求背景

Coding Agent必须跨进程重启保留用户输入、模型输出、Tool Call/Result、审批、问题、用量、Compaction
和错误。只保存最后一份Thread JSON会丢失审计和恢复依据；只保存Event而不保存投影又会使每次读取成本
随会话无限增长。并发连接、批次部分写、数据库损坏和迁移中断还可能产生“事件存在但快照不存在”或
“两个Runtime同时继续一个Turn”的状态分叉。

Session模块采用“Event Log为权威事实、Thread Snapshot为可校验投影”的模型，用事务、CAS、摘要和
Runtime Owner关闭上述风险，同时保留从事件重建投影的能力。

## 3. 设计目标与非目标

### 3.1 目标

1. Event与Thread投影在同一SQLite事务中提交或回滚；
2. `expected_sequence`阻止两个调用方静默覆盖同一Thread；
3. 相同Event批次重放返回已有投影，不产生重复事实；部分重复或变体必须冲突；
4. 在线追加与离线重放共享`apply_event/replay`领域校验；
5. Snapshot损坏可被检测并从完整Event Log重建；Event损坏失败关闭；
6. Fork同时校验来源Sequence和Snapshot证明，不继承执行权限；
7. Migration连续、幂等、可校验，未来Schema和未知投影版本失败关闭；
8. SQLite驱动、文件和损坏错误映射为不泄露路径/SQL的稳定`KernelError`；
9. WAL初始化在真实锁竞争下有界，不重放非幂等Migration。
10. Session、Protocol Request和Artifact容量可低敏重算，删除前必须Plan-first、备份并可崩溃续跑。

### 3.2 非目标

1. 当前不提供PostgreSQL、云数据库或跨主机Session Store实现；
2. Runtime Owner不提供故障转移、分布式选主或高可用SLO；
3. 本模块不决定Turn状态转换、Retry资格或Fork内容，这些由Agent领域与Lifecycle生成并验证；
4. 本模块不加密Session正文；0.9.3b只提供内部离线保留，不等于最终用户数据导出、选择性删除或安全擦除；
5. 本模块不保存实时`ItemDelta`，断线恢复使用持久Event；
6. 迁移只有向前执行，没有自动Downgrade或跨版本回滚Schema。

## 4. 约束、假设与术语

| 术语/约束 | 定义 | 影响 |
|---|---|---|
| Event Log | `agent_events`中的有序`AgentEvent` | 领域权威事实，不允许原地改写 |
| Snapshot | `agent_threads.snapshot_json`中的`Thread`投影 | 可重建缓存，必须校验摘要和Sequence |
| Sequence | 每Thread从1连续递增的整数 | CAS、游标和事件顺序依据 |
| Event ID | 全数据库唯一UUID | 相同批次幂等、跨Thread冲突检测 |
| Projection Version | 当前为22 | 未知未来版本拒绝读取 |
| Migration | 文件名版本连续的SQL资源 | 已应用文件摘要变化即失败 |
| Runtime Owner | 数据库旁路文件锁 | 同一数据库最多一个Agent Runtime宿主 |
| Fork Snapshot | 来源Thread前缀、历史摘要和Artifact Owner的只读证明 | `authority="none"`，不复制执行权限 |
| Cursor | `events(after=sequence)`的排他游标 | 必须非负；返回严格连续后缀 |

SQLite数据库文件会收紧到`0600`，由Store新建的父目录使用`0700`；既有父目录权限由部署边界负责
审计。Session所有时间由Agent Event携带有时区墙钟；数据库
Sequence才是顺序权威，不能以墙钟先后替代事件顺序。

## 5. 模块上下文

```mermaid
flowchart LR
    Runtime[AgentRuntime] -->|append expected sequence| Port[SessionStore]
    App[App Server和SDK] -->|get events rebuild| Port
    Port --> SQLite[SQLiteSessionStore]
    SQLite --> Lock[Runtime Owner文件锁]
    SQLite --> Migration[32个Migration]
    SQLite --> Events[(agent_events)]
    SQLite --> Snapshot[(agent_threads)]
    SQLite --> Maintenance[Capacity和Maintenance]
    Maintenance --> Plan[(maintenance plans/items/progress)]
    Events --> Reducer[Agent Reducer]
    Reducer --> Snapshot
```

### 5.1 图示说明与源码映射

- 上游只依赖[`SessionStore`](../../src/harnessix/session/ports.py)，不拼接SQL；
- [`SQLiteSessionStore`](../../src/harnessix/session/sqlite.py)拥有物理事务、Migration和文件锁；
- [`apply_event/replay`](../../src/harnessix/thread/reducer.py)拥有领域合法性，Store不能放宽状态机；
- Runtime先获取Owner，再执行`initialize`和活动Thread恢复，避免第二宿主边迁移边驱动；
- Event表是重建输入，Snapshot表是带摘要的读取加速层。

## 6. 组件职责与禁止边界

| 组件 | 职责 | 状态所有权 | 直接依赖 | 禁止事项 | 并发/生命周期 |
|---|---|---|---|---|---|
| `SessionStore` | 定义初始化、Owner、读、追加、Fork、事件和重建端口 | 无实现状态 | Agent合同 | 暴露SQLite对象或具体锁 | Runtime生命周期内使用 |
| `SQLiteSessionStore` | 实现事务、Schema、CAS、摘要、游标、重建 | SQLite文件和Owner Token | aiosqlite、Reducer、文件锁 | 决定业务状态或调用副作用 | 每操作独立连接；写事务串行 |
| `storage_errors` | 归一化SQLite/OSError | 无 | SQLite错误码 | 包围应用回调或上抛原始路径、SQL和驱动消息 | 仅包围明确I/O边界 |
| `agent_migrations` | 保存已应用版本和校验和 | 数据库Schema历史 | 内置SQL资源 | 修改已发布Migration | 初始化事务 |
| `agent_events` | 保存不可变Agent Event | Thread事件序列 | Event v1～22 | 部分批次可见、跳号、跨Thread复用ID | PK约束和单事务 |
| `agent_threads` | 保存Thread投影、摘要、版本 | 最新可重建Snapshot | Thread模型 | 被当成唯一事实源 | 与Event批次原子更新 |
| `SQLiteStoreMaintenance` | 容量快照、不可变Plan、备份、批次执行与Restore | 三类共库维护进度 | Session内部表合同 | 执行Tool、在线GC、自动Vacuum | Runtime Owner下的静默维护窗口 |
| `store_maintenance_*` | 保存Plan、按序Item和Progress | 维护审计与恢复游标 | Migration 26 | 保存公开正文或被业务Runtime当作权威 | Plan不可变；Progress与业务变更同事务 |

Session不得导入Provider Adapter、Tool Runtime、Policy或API。Reducer可验证事件语义，但必须保持纯函数，
不能回调Store或执行外部效果。

## 7. 公共接口设计

| 方法 | 调用者 | 输入/输出 | 前置/后置 | 错误/重试 | 取消/超时 | 幂等/顺序 | 权限 |
|---|---|---|---|---|---|---|---|
| `initialize` | Runtime/测试 | 无 → 无 | 创建/识别Harnessix数据库，完成迁移、quick check和WAL | Busy仅WAL切换有界重试；Migration不重放 | 可取消；连接关闭并回滚 | 已应用同摘要Migration跳过 | 需状态目录写权限 |
| `runtime_owner` | `AgentRuntime.__aenter__` | Context Manager | 先获得跨平台旁路排他锁，退出释放 | 已占用为`runtime_busy`；锁I/O失败归一化 | 进程退出由OS释放；应用异常原样传播 | 单数据库单Owner | 不是用户权限，只是宿主所有权 |
| `get_thread` | Runtime/App Service | UUID → Thread | Snapshot存在、摘要/版本/Sequence均正确 | 不存在/损坏稳定失败；不自动修复 | SQLite busy受驱动边界 | 只读一致事务 | 可读完整高敏会话 |
| `thread_ids` | 维护/评测与兼容读取 | 无 → UUID列表 | 合并Event和Snapshot索引 | 无效ID视为Event损坏 | 同上 | 排序稳定；不丢孤立事实 | 仅宿主内部 |
| `recovery_threads` | Runtime启动 | 无 → 已校验的活跃Thread元组 | 同一读事务扫描Event与Snapshot身份全集，非活跃损坏仍失败 | 缺投影/序号缺口/摘要或版本异常失败关闭 | 连接完成/关闭后传播取消 | 不修改Event；仅对活跃Turn调用领域恢复 | 仅宿主内部 |
| `list_thread_page` | App Server | `after/archived/limit` → `Thread元组/has_more` | 先Archive过滤后UUID游标，SQL只取`limit+1`个ID并校验最多`limit`个投影 | 非法参数与选中投影损坏失败关闭 | 单一读事务；连接关闭后传播取消 | 稳定字典序；跨请求不保证全局快照 | 现有本地State读取权限 |
| `append` | Runtime | Thread、Draft批次、期望Sequence → Thread | 非空冻结批次；不能包含Fork创建 | 冲突应重新读取，不盲目复用新Event ID | 取消前后由事务判定；调用方按原Event ID查询/重试 | 整批幂等、原子、Sequence连续 | 不替代领域授权 |
| `fork` | Runtime Lifecycle | 来源/目标、Fork Draft、来源Sequence → Child Thread | 单个Fork Event、同Workspace、来源证明有效 | 来源更新为`sequence_conflict` | 单写事务 | 相同目标和Event幂等；变体冲突 | Fork权威为none |
| `events` | Protocol/重放 | Thread、after → Event后缀 | after非负 | Event结构/索引/跳号失败关闭 | 只读操作 | 严格Sequence顺序，游标排他 | 可能包含高敏正文 |
| `rebuild` | 运维/恢复 | Thread → 重建Snapshot | Event链完整，Fork祖先无环且可验证 | Event坏不可修；Snapshot坏可覆盖 | 写事务 | 同一Event链结果确定 | 不恢复外部副作用 |

## 8. 数据结构、持久化与关系模型

```mermaid
erDiagram
    AGENT_EVENTS {
        string thread_id PK
        int sequence PK
        string event_id UK
        json event_json
    }
    AGENT_THREADS {
        string thread_id PK
        int sequence
        json snapshot_json
        string snapshot_sha256
        int projection_version
    }
    AGENT_MIGRATIONS {
        int version PK
        string checksum
    }
    AGENT_THREADS ||--o{ AGENT_EVENTS : projects
```

真实DDL以[`session/migrations`](../../src/harnessix/session/migrations/)为准。`agent_events`使用
`(thread_id, sequence)`复合主键和全局唯一`event_id`；`agent_threads`保存相同Sequence、序列化
Thread、SHA-256和Projection Version；`agent_migrations`在初始化时建立。

| 字段 | 来源 | 约束/语义 | 敏感级别 | 兼容规则 |
|---|---|---|---|---|
| `agent_events.thread_id` | append参数 | 与Event JSON中的Thread一致 | 低 | UUID文本格式 |
| `sequence` | Store分配 | 从1连续；无缺口且与Snapshot一致 | 低 | 永不重排 |
| `event_id` | EventDraft | 全数据库唯一；相同ID必须同载荷同Thread | 低 | 幂等身份不可复用 |
| `event_json` | AgentEvent | 版本化完整事实，可含用户/模型/工具内容 | 高 | 只认`schema_version=22`，其他版本解析失败（ADR 0200） |
| `snapshot_json` | Reducer投影 | 可重建，不可独立修改 | 高 | Thread当前模型格式 |
| `snapshot_sha256` | Store | 检测篡改、截断和非原子修改 | 低 | 对精确JSON字节计算 |
| `projection_version` | Store常量 | 当前22，未知版本失败关闭 | 低 | 不猜测未来Schema |
| `migration.checksum` | SQL文件 | 已应用内容不可变化 | 低 | 新变更只追加新版本 |

## 9. 正常追加与读取流程

```mermaid
sequenceDiagram
    participant R as AgentRuntime
    participant S as SQLiteSessionStore
    participant D as SQLite
    participant P as Reducer
    R->>S: append(thread_id, drafts, expected_sequence)
    S->>S: JSON往返冻结Draft并检查非空/重复ID
    S->>D: BEGIN IMMEDIATE
    S->>D: 查询重复Event与当前Snapshot
    S->>S: 校验expected_sequence
    loop 按Draft顺序
        S->>P: apply_event(current, AgentEvent)
        P-->>S: 新Thread投影或KernelError
        S->>D: INSERT agent_events
    end
    S->>D: UPSERT agent_threads含摘要和版本
    S->>D: COMMIT
    S-->>R: 返回不可变Thread值
```

Draft先通过JSON往返复制，防止调用方在await期间修改嵌套Arguments。Reducer在Event INSERT之前执行；
任何一个Event非法时连接Context回滚整批。Commit成功后Fault Injection可以模拟“调用方未收到响应”，
调用方用原Event ID重试将返回已提交Snapshot，而不是追加第二份事实。

## 10. 批次幂等、CAS与冲突

| 场景 | 结果 | 理由 |
|---|---|---|
| 新批次、期望Sequence匹配 | 追加并提交 | 唯一正常写路径 |
| 全批Event ID已存在、载荷/Thread/位置相同 | 返回当前Snapshot，`changed=False` | 处理提交后响应丢失 |
| 只有部分Event已存在 | `event_conflict` | 不能猜测批次边界 |
| Event ID相同但载荷或Thread不同 | `event_conflict` | 防止身份重绑定 |
| 批次内重复Event ID或空批次 | `invalid_batch` | 不创建无意义/歧义事务 |
| 当前Sequence不等于`expected_sequence` | `sequence_conflict` | 调用方必须重读并重新决策 |
| 普通`append`包含`ThreadForked` | `thread_fork_requires_cas` | Fork必须同时验证来源 |

CAS只证明Thread没有在读取后变化，不授权状态转换；事件合法性仍由Reducer负责。遇到
`sequence_conflict`时不能简单换Event ID重试，因为上游请求可能已不再满足活动Turn等前置条件。

## 11. Fork流程与权限边界

```mermaid
sequenceDiagram
    participant L as Agent Lifecycle
    participant S as SessionStore
    participant D as SQLite
    participant R as Reducer和Fork校验
    L->>L: prepare_fork_snapshot(source, through_turn, policy)
    L->>S: fork(source, destination, draft, expected_source_sequence)
    S->>D: BEGIN IMMEDIATE并读取目标
    alt 目标已由相同Event创建
        S-->>L: 返回已有Child
    else 新目标
        S->>D: 读取来源Snapshot
        S->>S: 校验来源Sequence和Workspace
        S->>R: validate_fork_snapshot
        S->>D: 写Child首Event和Snapshot
        S->>D: COMMIT
        S-->>L: Child Thread
    end
```

Fork Snapshot固定来源Thread、来源Sequence、截止Turn、历史摘要、Tool Result View Policy、Artifact
Owner和只读Items。`authority="none"`表示子Thread只继承历史上下文，不继承待执行Tool、审批、Lease、
Process Owner或其他执行权限。重建Child时递归验证来源前缀并拒绝Fork环。

## 12. 初始化、Migration与WAL

```mermaid
sequenceDiagram
    participant R as AgentRuntime
    participant O as RuntimeOwner
    participant S as SQLiteSessionStore
    participant D as SQLite
    R->>O: 获取排他宿主锁
    R->>S: initialize
    S->>D: 创建0600文件并BEGIN IMMEDIATE
    S->>D: 校验application_id和Migration历史
    alt 新库
        loop 全部Migration
            S->>D: 逐语句执行并写version/checksum
        end
    else 已有库
        S->>D: 核对恰好是完整集合且摘要相同
    end
    S->>D: PRAGMA quick_check并COMMIT
    S->>D: 新连接切换journal_mode=WAL
    alt SQLITE_BUSY
        S->>D: 仅重试幂等WAL切换，最多5秒
    end
    S-->>R: 初始化完成
```

数据库`application_id`固定为Harnessix Session标识；空文件可初始化，其他应用的非空库和Action
数据库均拒绝。新库依次执行全部Migration；已有库必须恰好登记了全部Migration且摘要匹配当前资源，不再原地升级
较早版本只登记了一部分Migration的库（ADR 0200）。数据库含本程序不认识的版本、缺口或只有一个前缀
均失败关闭（规则与逐文件清单见12.1）。SQL按分号拆为普通DDL执行，不使用会隐式提交的`executescript`。只有迁移事务提交后才用
新连接启用WAL；锁竞争仅重试WAL模式切换，绝不重放Migration。

### 12.1 迁移文件清单

迁移文件位于[`session/migrations`](../../src/harnessix/session/migrations/)，文件名是`<四位版本号>_<说明>.sql`。规则：

- `_apply_migrations`按文件名排序：`agent_migrations`为空的新库在初始化写事务内逐条执行全部迁移并登记版本与摘要；已有库只核对每个版本的SQL文本SHA-256，不补做任何迁移；
- 库中登记了本程序没有的版本时以`schema_too_new`拒绝，已登记版本不是从1开始的连续整数时以`invalid_migration`拒绝，只登记了前若干个迁移（较早版本写入的库）时以`schema_too_old`拒绝，已登记版本的摘要与当前文件不同时以`migration_changed`拒绝；拒绝时初始化事务回滚，库不改动。产品在打开`sessions.db`之前已由旧数据预检给出`product_state_version_unsupported`与导出、清理的说明，`schema_too_old`是Store自身的兜底；
- 因此发布后的迁移文件不得修改任何字节（包括只加注释），新变更只能追加新版本；[备份核验](../../src/harnessix/product_config/state_backup/validation.py)另外固定了全部32个文件的摘要，只接受登记了完整32个迁移、全部事件与投影都是版本22的库。

很多迁移只有一条`SELECT 1;`：它们不改表，作用是登记一个新版本号，使不认识这个版本的旧程序以`schema_too_new`拒绝打开已经写入新版本Agent Event的库，而不是误读新事件或接管新状态（“推进最低Reader版本”）。这类迁移都不改写已有事件、投影或Artifact。

| 版本 | 文件 | 创建或变更的内容 | 原因 |
|---|---|---|---|
| 1 | `0001_initial.sql` | 建表`agent_events`（`thread_id`、`sequence > 0`、全库唯一`event_id`、`event_json`；主键`(thread_id, sequence)`）与`agent_threads`（`thread_id`主键、`sequence`、`snapshot_json`、`snapshot_sha256`） | Event Log作为权威事实、Thread快照作为带摘要的可重建投影（ADR 0010） |
| 2 | `0002_projection_version.sql` | `agent_threads`加列`projection_version INTEGER NOT NULL DEFAULT 1 CHECK (>= 1)` | 记录快照的投影版本，已有快照默认1；旧程序遇到迁移2拒绝启动，防止原地降级（ADR 0012） |
| 3 | `0003_semantic_contract.sql` | 只推进版本，对应Agent Event/Thread v3 | 防止旧程序对不认识的新Item做局部接管（ADR 0013） |
| 4 | `0004_model_attempts.sql` | 只推进版本，对应v4 | 模型尝试账本事件（ADR 0016） |
| 5 | `0005_response_billing.sql` | 只推进版本，对应v5 | 观测到的计费上下文（ADR 0020） |
| 6 | `0006_artifacts.sql` | 建表`agent_artifacts`（`artifact_id`主键；引用`agent_threads`的`thread_id`；`turn_id`；唯一`call_id`；64字符`workspace_scope`；`manifest_json`；`size_bytes`为0～1048576；`expires_at`；`state`为`published`或`expired`；`body`），约束“已发布时正文长度等于`size_bytes`，过期时正文为空”；索引`agent_artifacts_expiry(state, expires_at)`、`agent_artifacts_owner(thread_id, turn_id)` | 工具结果的大正文与Session同库同事务发布（ADR 0026） |
| 7 | `0007_managed_patch.sql` | 只推进版本，对应v6 | 独立写审批与私有效果事实（ADR 0030） |
| 8 | `0008_managed_patch_batch.sql` | 只推进版本，对应v7 | 整组审批与有界私有效果；旧程序不得接管新的整组等待（ADR 0035） |
| 9 | `0009_batch_diff_artifacts.sql` | 重建`agent_artifacts`：加列`purpose`（默认`tool_result`，允许`tool_result`、`batch_plan`、`batch_effect`），唯一约束由`call_id`改为`(call_id, purpose)`；旧行全部复制并标为`tool_result`，重建两个索引 | 同一调用的只读结果、整组计划与历史效果需要各自独立的Artifact（ADR 0036） |
| 10 | `0010_agent_process_projection.sql` | 只推进版本，对应v9 | Process审批与Action状态投影（ADR 0040） |
| 11 | `0011_process_output_artifacts.sql` | 重建`agent_artifacts`，`purpose`增加`process_output`；逐行复制，重建两个索引 | 已核对的Process输出正文作为独立用途发布（ADR 0041） |
| 12 | `0012_context_inspection.sql` | 只推进版本，对应v10 | 不含正文的Context检查记录（ADR 0054） |
| 13 | `0013_context_sources.sql` | 只推进版本，对应v11 | Context Source新鲜度快照（ADR 0055） |
| 14 | `0014_context_source_consistency.sql` | 只推进版本，对应v12 | 多Source乐观一致性快照（ADR 0056） |
| 15 | `0015_tool_result_model_view.sql` | 只推进版本，对应v13 | Tool Result模型视图决定与步骤检查（ADR 0057） |
| 16 | `0016_compaction_attempt_ledger.sql` | 只推进版本，对应v14 | 独立摘要尝试与累计用量账本（ADR 0058、ADR 0059） |
| 17 | `0017_compaction_window.sql` | 只推进版本，对应v15 | 可验证的活动Compaction窗口（ADR 0058） |
| 18 | `0018_thread_lifecycle.sql` | 只推进版本，对应v16 | 可恢复的Resume、Fork与Archive生命周期（ADR 0060） |
| 19 | `0019_turn_retry.sql` | 只推进版本，对应v17 | 终态Turn Retry来源（ADR 0061） |
| 20 | `0020_protocol_requests.sql` | 建表`protocol_requests`（主键`(client_instance_id, request_id)`；`method`；`params_sha256`；`state`为`accepted`、`completed`或`failed`；`outcome_json`与`outcome_sha256`同为空或同不为空，且只有`accepted`时为空；`created_at`、`updated_at`）；索引`protocol_requests_state_idx(state, updated_at)` | Agent Protocol写Command按`clientInstanceId + requestId`跨重启幂等：同方法同参数返回原结果，只保存参数摘要与有界终态（ADR 0070、[Protocol模块](protocol.md)） |
| 21 | `0021_deferred_turn_execution.sql` | 只推进版本，对应v18 | `TurnStarted`与Turn投影持久化`immediate`或`deferred`执行方式（ADR 0071） |
| 22 | `0022_interactive_turns.sql` | 只推进版本，对应v19 | 持久提问、回答、`WAITING_INPUT`与Steering原因（ADR 0072） |
| 23 | `0023_trusted_action_gateway.sql` | 只推进版本，对应v20 | Router权威的Trusted Action审批与有界效果投影（[默认Trusted Action组合](../changes/m09-1e-default-trusted-action-composition.md)） |
| 24 | `0024_trusted_action_review_artifacts.sql` | 重建`agent_artifacts`，`purpose`增加`action_review`；逐行复制，重建两个索引；事件与投影版本不变 | Trusted Action审批前先发布完整Review正文（第22节） |
| 25 | `0025_trusted_action_output_artifacts.sql` | 重建`agent_artifacts`，`purpose`增加`action_output`；逐行复制，重建两个索引 | Trusted Process Action先发布终态输出（第23节） |
| 26 | `0026_store_maintenance.sql` | `agent_artifacts`加列`created_at`并用`expires_at`回填旧行，建索引`agent_artifacts_created_at`；建`STRICT`表`store_maintenance_plans`（`plan_id`、`payload_json`、`payload_sha256`、`created_at`）、`store_maintenance_items`（`(plan_id, ordinal)`主键，`kind`为`artifact_body`、`protocol_request`或`session_thread`，`key_json`、`key_sha256`、`precondition_sha256`）、`store_maintenance_progress`（`state`为`planned`、`running`或`completed`，`next_ordinal`、`applied_items`、`skipped_items`、`backup_sha256`及时间） | Session、Protocol Request与Artifact容量清理先固定不可变Plan、备份后按序执行，崩溃后从Progress续跑（ADR 0090） |
| 27 | `0027_thread_list_lookup.sql` | 建表达式索引`agent_threads_archive_list_idx(COALESCE(json_type(snapshot_json, '$.archive') NOT IN ('null'), 0), thread_id)` | Thread列表按是否归档与Thread ID分页筛选，不增加冗余状态列（[Thread读路径专项详设](../changes/m09-3d-thread-list-and-recovery-read-path.md)，见下文） |
| 28 | `0028_artifact_publication_proof.sql` | `agent_artifacts`加两个可空列`publication_epoch`（36字符）与`publication_policy`（只能是`harnessix.public-output-protection/v1`，两列同为空或同不为空） | 记录Artifact发布时的公开输出保护证明；旧行没有证明，不回写（[产品发布边界](../changes/m09-4a-product-publication-boundary.md)、ADR 0096） |
| 29 | `0029_authenticated_session_history.sql` | 建`STRICT`表`agent_publication_store`（单行`singleton = 1`，`seal`）、`agent_event_publications`（`event_id`引用`agent_events`，`prefix_sha256`，`seal`）、`agent_projection_publications`（`thread_id`引用`agent_threads`，`seal`），`seal`为1～4096字节 | 认证Session历史：事件前缀与投影带Seal，可验证来源；只建空表，旧事件与投影不补签（ADR 0103） |
| 30 | `0030_authenticated_artifact_body.sql` | `agent_artifacts`加可空列`publication_seal`（1～4096字节） | Artifact正文与其Seal同一行、同一事务提交；旧正文不因升级获得来源认证（ADR 0105） |
| 31 | `0031_unknown_tool_rejection.sql` | 只推进版本，对应v21 | 类型化工具调用拒绝事实与Fork v2（[未知工具恢复专项](../changes/m09-r3-unknown-tool-recovery.md)） |
| 32 | `0032_tool_result_working_set.sql` | 只推进版本，对应v22 | 当初为工作集模型视图（可选功能，默认关闭）引入。该视图及其v3模型历史检查记录已于2026-11-30删除（ADR 0197第2版）：迁移仍推进到v22，含v3检查记录的Session打开时报`projection_corrupt`，重建投影时报`event_corrupt` |

所有重建`agent_artifacts`的迁移（9、11、24、25）都先建带新约束的临时表、整表复制、删除旧表、改名，再重建两个索引，整个过程在初始化写事务内完成。

Migration 27使用`COALESCE(json_type(snapshot_json, '$.archive') NOT IN ('null'), 0)`作为索引键；历史缺失或
空归档字段归入未归档，非空对象归入已归档。投影正文仍必须经SHA、模型和Event序号校验；索引不是新的业务
权威。旧Snapshot包含非法JSON时建索引失败并回滚迁移事务，不得跳过坏行或把该Thread隐藏。列表调用用
相同表达式及UUID游标先筛选，再在同一读事务中读取不超过一页的完整投影。Runtime启动改用一个批量读事务
扫描Event/Projection全集并验证每个Thread，仅把活跃Turn交给原有恢复逻辑；对非活跃损坏的失败关闭保持
不变。设计、SQL、失败窗口和跨平台验收标准见[Thread读路径专项详设](../changes/m09-3d-thread-list-and-recovery-read-path.md)。

## 13. 损坏检测、失败与恢复

```mermaid
sequenceDiagram
    participant O as Operator或Runtime
    participant S as SQLiteSessionStore
    participant D as SQLite
    participant P as Reducer
    O->>S: rebuild(thread_id)
    S->>D: BEGIN IMMEDIATE并读取完整Event序列
    S->>S: 校验索引和JSON身份、Sequence连续
    S->>P: replay(events)
    alt Event或Fork证明损坏
        P--xS: KernelError，事务回滚
        S--xO: 失败关闭，不伪造历史
    else Event完整
        P-->>S: 权威Thread
        S->>D: 覆盖Snapshot、摘要和版本并COMMIT
        S-->>O: 修复后的Thread
    end
```

| 故障 | 可观测事实 | 稳定错误 | 自动重试 | 恢复动作 | 数据安全证明 |
|---|---|---|---|---|---|
| SQLite Busy/Locked | 事务未获得锁 | `storage_busy`、retriable | 上层按原请求/Event ID决定 | 有界等待或稍后重试 | Event幂等与事务原子 |
| 磁盘满 | Commit失败/回滚 | `storage_full` | 否，先释放空间 | 运维处理后按原身份重试 | 未提交批次不可见 |
| 文件/驱动其他失败 | 操作回滚 | `storage_unavailable` | 默认否 | 诊断文件权限/设备 | 不暴露原始路径/SQL |
| 非数据库或物理损坏 | quick check/驱动错误 | `database_corrupt`或`wrong_database` | 否 | 从备份恢复；Event完整时仅修Snapshot | 不覆盖未知文件 |
| Snapshot摘要/结构损坏 | Event仍完整 | `projection_corrupt` | 不在读取中自动修 | 显式`rebuild` | 重放同一Reducer |
| Event JSON/索引/跳号损坏 | 权威历史不可信 | `event_corrupt` | 否 | 从备份恢复，不能仅重建 | 不猜测缺失事实 |
| Projection未来版本 | Reader不理解 | `projection_too_new` | 否 | 使用匹配/更新程序 | 不降级解释 |
| Projection较早版本 | 投影行由较早版本写入（ADR 0200） | `projection_too_old` | 否 | 用写入它的版本导出后清理 | 只读，不改写 |
| Migration未来/缺口/摘要变化 | Schema历史不可信 | `schema_too_new`、`invalid_migration`、`migration_changed` | 否 | 使用正确发行物/备份 | 不修改已发布历史 |
| Migration只有前缀 | 库由较早版本写入，当前版本不再原地升级（ADR 0200） | `schema_too_old` | 否 | 用写入它的版本导出后清理 | 事务回滚，库不改动 |
| Runtime Owner已占用 | 另一个宿主持锁 | `runtime_busy` | 不在内部重试 | 连接现有宿主或等待退出 | 防止双驱动活动Turn |

Session恢复只重建领域投影，不自动重放Provider、Tool、Patch或Process；副作用恢复由`AgentRuntime._recover`
根据重建后的持久事实决定。

## 14. 并发、一致性、取消与超时

- 读操作使用独立连接和`BEGIN`，写操作使用`BEGIN IMMEDIATE`；SQLite负责跨连接串行写；
- 普通连接的`busy_timeout`取[`sqlite_database.py`](../../src/harnessix/sqlite_database.py)的
  `SESSION_LOCK_WAIT_MILLISECONDS`（60000毫秒，ADR 0183）；协议命令账本的连接导入同一个常量
  （[ADR 0194](../adr/0194-one-entry-point-for-sqlite-connections.md)）；WAL切换使用显式5秒Deadline；
- Runtime Owner是进程级跨平台文件锁，进程异常退出由OS释放；对象Token只保护同实例退出清理；
- Runtime Owner中的`storage_errors`只包围锁目录、打开、获取和关闭I/O，不跨越`yield`包围Runtime应用生命周期；
  该作用域内应用产生的`OSError`或`TimeoutError`保持原类型，不伪装成Session存储故障。Session连接作用域
  另对SQLite驱动及文件系统操作执行稳定错误归一化；
- `append/fork/rebuild`在异常或`CancelledError`下由连接Context回滚；Commit已成功但响应丢失时靠Event ID幂等；
- `_session_connection`把`aiosqlite`连接建立和关闭作为受保护资源任务：调用方在打开期间取消，先等待连接任务结算并关闭；
  在回滚或关闭期间再次取消，先等待资源任务结算再传播取消。`_connection`只委托该资源作用域，不能把
  `async with aiosqlite.connect(...)`的入口取消留给驱动线程异步收尾，否则Windows临时数据库可能仍被占用。
  该保证是连接句柄生命周期，不改变已提交事务的结果，也不把取消后的写入自动重试；
- Store不实现无限内部重试，避免在调用方取消或超时后继续写入；
- `PRAGMA synchronous=FULL`强化本地提交持久性，但不替代文件系统备份或灾难恢复；
- Event顺序是强一致的Thread内序列，不声明不同Thread间的全局时间顺序。

连接资源取消回归位于[`test_store.py`](../../tests/agent/test_store.py)：分别在真实连接已打开但入口尚未
返回、以及真实关闭任务尚未结束时取消调用方，确认取消仍向上传播、连接已经关闭且状态文件可立即删除。
Artifact Soak的Turn超时回归随后通过真实Agent/Store链验证失败Attempt及Windows临时目录清理；
单平台本地通过不等于Windows发布验收，仍以对应Revision的原生CI为准。

## 15. 安全与隐私

```mermaid
flowchart LR
    User[用户和模型内容 高敏] --> Event[AgentEvent JSON]
    Event --> DB[(0600 Session DB)]
    Event --> Snapshot[Thread Snapshot]
    Snapshot --> DB
    DB --> Protocol[授权客户端事件读取]
    Driver[SQLite或文件错误] --> Normalize[storage_errors]
    Normalize --> Public[稳定公开错误 无路径SQL]
```

Session数据库可包含源码、用户Prompt、模型文本、Tool参数/结果和Artifact引用，应按高敏用户数据保护。
当前依赖本地文件权限和产品工作区边界，没有字段级加密；备份同样必须受保护。`storage_errors`丢弃
原始SQLite/OSError文本，防止路径、SQL或驱动细节进入Protocol。Event合同不应保存Secret值，但Store
不重新扫描语义Payload；Secret零暴露必须由上游合同和执行边界共同保证。

Runtime Owner锁文件使用`O_NOFOLLOW`（平台支持时）和跨平台排他锁；Windows分支复用CRT文件锁并由CI验证互斥。
这只证明Session宿主所有权边界可跨平台，不代表Windows默认完整Coding Tool产品链已经完成。

## 16. 可观测性与运维

Session模块本身不直接发OTel Span/Metric；调用方在Runtime操作中记录Thread/Turn、状态和公开错误码。
持久Event是审计事实，不应被复制成包含正文的日志。可用于诊断的低敏信号包括Migration版本、公开
错误码、重建成功/失败、Sequence和操作耗时；不得记录`event_json`、`snapshot_json`、绝对路径或SQL。

`SQLiteStoreMaintenance`已经提供低敏逻辑/物理水位、Plan-first保留、强制备份、崩溃续跑和显式Restore；它是宿主内部
离线端口，不是`SessionStore`公共业务方法。当前仍没有自动Checkpoint、Vacuum、维护调度、用户导出或安全删除，物理空间
回收与产品化运维入口仍需0.9.3d/0.9.5补齐。

## 17. 核心业务逻辑伪代码

```text
initialize_under_runtime_owner():
    create private directory and database file
    begin immediate transaction
    require application_id is empty or Harnessix Session
    require applied migration versions are continuous and not newer
    for each bundled migration in order:
        if applied: require checksum unchanged
        else: execute ordinary statements and record checksum
    require quick_check == ok
    commit migration transaction
    on a new connection, retry only WAL transition while busy and before deadline

append(thread_id, drafts, expected_sequence):
    frozen = JSON_roundtrip_copy(drafts)
    require nonempty and unique event IDs
    begin immediate transaction
    if every event ID already exists at expected positions with identical payload:
        return current snapshot without changes
    require no partial duplicate or identity mutation
    current = validate_snapshot_and_event_tail(thread_id)
    require current.sequence == expected_sequence
    for draft in frozen order:
        event = add_thread_and_next_sequence(draft)
        current = reducer.apply_event(current, event)
        insert immutable event
    save snapshot plus sha256 and projection version
    commit
    return current

fork(source, destination, event, source_sequence):
    require one authority-free Fork event and same workspace
    begin immediate transaction
    if identical destination event exists: return existing child
    require source snapshot exists and sequence still matches
    validate fork snapshot against source prefix
    create child event and projection atomically

rebuild(thread):
    begin immediate transaction
    load and validate complete event sequence
    recursively validate fork ancestors and reject cycles
    projection = reducer.replay(events)
    overwrite only the derived snapshot
    commit
```

## 18. 源码与测试双向映射

| 设计元素 | 源码文件 | 关键符号 | 测试文件 | 测试函数/合同 | 证明内容 |
|---|---|---|---|---|---|
| 存储端口 | [`ports.py`](../../src/harnessix/session/ports.py) | `SessionStore` | [`session.py`](../../tests/contracts/session.py) | `SessionStoreContract`全部方法 | 实现中立行为合同 |
| SQLite初始化 | [`sqlite.py`](../../src/harnessix/session/sqlite.py) | `initialize`、`_initialize` | [`test_store.py`](../../tests/agent/test_store.py) | `test_migration_idempotent_future_and_checksum`、`test_refuses_action_or_foreign_database` | Schema身份和迁移 |
| WAL并发 | [`sqlite.py`](../../src/harnessix/session/sqlite.py) | `_enable_wal` | [`test_wal_initialization.py`](../../tests/agent/test_wal_initialization.py) | `test_concurrent_first_initialization_converges`、`test_only_wal_transition_is_retried_not_migrations` | 有界且不重放迁移 |
| Runtime Owner | [`sqlite.py`](../../src/harnessix/session/sqlite.py) | `runtime_owner` | [`test_session_upgrade.py`](../../tests/agent/test_session_upgrade.py)、[`test_storage_failures.py`](../../tests/agent/test_storage_failures.py) | `test_second_host_cannot_migrate_before_obtaining_owner_lock`、`test_runtime_owner_does_not_remap_application_oserror` | 先Owner后迁移；应用异常不被I/O归一化器误捕获 |
| 批次原子性 | [`sqlite.py`](../../src/harnessix/session/sqlite.py) | `_freeze_batch`、`_append_in_transaction` | [`test_store.py`](../../tests/agent/test_store.py) | `test_event_projection_transaction_rolls_back`、`test_invalid_result_and_partial_batch_are_atomic` | Event/投影同事务 |
| CAS与Event幂等 | [`sqlite.py`](../../src/harnessix/session/sqlite.py) | `append` | [`session.py`](../../tests/contracts/session.py) | `test_identity_idempotency_and_cursor`、`test_cas_across_connections`、`test_batch_atomicity_and_cross_thread_event_id` | 并发与重复请求 |
| Snapshot校验 | [`sqlite.py`](../../src/harnessix/session/sqlite.py) | `_snapshot`、`_save` | [`test_store.py`](../../tests/agent/test_store.py) | `test_snapshot_tamper_detected_and_repaired` | 摘要检测和修复 |
| Event读取 | [`sqlite.py`](../../src/harnessix/session/sqlite.py) | `_parse_event`、`_events`、`events` | [`session.py`](../../tests/contracts/session.py) | `test_identity_idempotency_and_cursor` | 游标、身份和顺序 |
| 重放重建 | [`sqlite.py`](../../src/harnessix/session/sqlite.py) | `rebuild`、`_validated_replay` | [`test_store.py`](../../tests/agent/test_store.py) | `test_replay_and_projection_rebuild` | Event权威与投影确定性 |
| Fork CAS | [`sqlite.py`](../../src/harnessix/session/sqlite.py) | `fork` | [`session.py`](../../tests/contracts/session.py) | `test_fork_requires_source_cas_and_is_idempotent` | 来源更新和重复Fork |
| Fork权限 | [`lifecycle.py`](../../src/harnessix/thread/lifecycle.py) | `prepare_fork_snapshot`、`validate_fork_snapshot` | [`test_thread_lifecycle.py`](../../tests/context/test_thread_lifecycle.py) | `test_fork_inherits_history_without_replaying_completed_tool_effects`、`test_nested_fork_keeps_original_artifact_owner_and_inherited_history` | 历史继承无执行权 |
| 版本读取 | [`sqlite.py`](../../src/harnessix/session/sqlite.py) | `_parse_event`、`_validated_snapshot`、`_apply_migrations` | [`test_session_upgrade.py`](../../tests/agent/test_session_upgrade.py)、[`test_rejection_publication_versions.py`](../../tests/session/test_rejection_publication_versions.py) | `test_partial_migration_set_is_refused_without_upgrading`、`test_unknown_projection_version_fails_closed`、`test_only_current_v22_event_bodies_and_claims_are_authenticated` | 只认当前格式，较早与更新的版本都拒绝 |
| 错误归一化 | [`errors.py`](../../src/harnessix/session/errors.py) | `storage_errors` | [`test_storage_failures.py`](../../tests/agent/test_storage_failures.py) | `test_actual_sqlite_readonly_and_full_errors_are_normalized`、`test_driver_error_mapping_never_exposes_raw_message` | 错误稳定与脱敏 |
| 物理损坏 | [`sqlite.py`](../../src/harnessix/session/sqlite.py) | `_snapshot`、`_parse_event` | [`test_storage_failures.py`](../../tests/agent/test_storage_failures.py) | `test_physical_corruption_fails_closed`、`test_invalid_database_file_is_structured_error` | 不猜测损坏历史 |
| 共库容量 | [`capacity.py`](../../src/harnessix/session/capacity.py) | `capacity_report`、`load_thread_facts` | `test_store_maintenance.py` | `test_capacity_report_is_complete_and_low_sensitive` | 三类Store完整、低敏、读取损坏失败关闭 |

### 18.1 推荐源码阅读路线

1. 先读[`ports.py`](../../src/harnessix/session/ports.py)和
   [`tests/contracts/session.py`](../../tests/contracts/session.py)，理解实现必须满足的合同；
2. 读[`migrations/0001_initial.sql`](../../src/harnessix/session/migrations/0001_initial.sql)及迁移目录，建立物理模型；
3. 按`initialize` → `_enable_wal` → `runtime_owner`阅读初始化和所有权；
4. 按`append` → `_freeze_batch` → `_append_in_transaction` → `_save`阅读写链；
5. 按`_snapshot` → `_parse_event` → `events` → `rebuild`阅读损坏与恢复；
6. 最后读`fork`、`_validated_replay`和Thread Lifecycle测试，理解Fork不继承执行权。
   `test_store_maintenance.py`理解Plan-first、禁删、批次和恢复。

## 19. 测试设计与验收标准

| 层级 | 必测内容 | 证据 |
|---|---|---|
| 合同 | 身份幂等、Cursor、CAS、批次、Thread隔离和Fork | `SessionStoreContract`由SQLite实现复用 |
| 事务故障 | Event后/Projection后/Commit后Fault、非法批次 | `tests/agent/test_store.py` |
| 迁移与版本 | 只接受完整的32个迁移（前缀以`schema_too_old`拒绝）、只认v22事件与投影、未来版本和摘要变化 | `test_session_upgrade.py`、`test_store.py`、`test_rejection_publication_versions.py` |
| WAL竞争 | 首次并发、Busy Deadline、取消、真实Writer竞争 | `test_wal_initialization.py` |
| 损坏与I/O | Event/Snapshot/索引损坏、只读、磁盘满、错误脱敏 | `test_storage_failures.py` |
| 生命周期 | Resume、Archive、Fork截止点、嵌套Fork和Artifact Owner | `test_thread_lifecycle.py` |
| Runtime集成 | 接受后崩溃、审批/Process/Patch恢复 | Agent各崩溃测试 |
| Store维护 | 认证容量、旧式拒绝、低敏容量、Plan篡改、Backup故障、候选验证、WAL静默、取消结算和Restore | `test_store_maintenance.py`、`test_store_maintenance_boundary.py` |

验收命令至少包含上述合同和故障测试；新增`SessionStore`实现必须继承合同套件，并补充该数据库特有的
事务、迁移、锁和真实故障测试。仅通过内存Fake不构成生产存储验收。

## 20. 兼容性、风险与后续工作

| 项目 | 当前影响 | 后续归属 |
|---|---|---|
| 只有SQLite Session实现 | 不支持远端协作、跨主机接管或云HA | 1.x按真实云需求评估 |
| Windows默认产品未验收 | Session宿主锁可跨平台不等于Windows Coding Tool链完整可用 | 0.9.1/0.9.5 |
| 无字段级加密 | 本地文件泄漏会暴露会话和源码 | 0.9.4安全审查及OS存储策略 |
| 内部离线保留已实现，但无用户导出、安全删除和自动Vacuum | 逻辑正文/终态可回收，物理空间和用户生命周期仍不完整 | 0.9.3d/0.9.5/1.0门禁 |
| 旧式Plan/Restore没有独立认证，认证Store固定拒绝 | 不以内部单库端口冒充完整产品/Key恢复；基本一致备份仍缺 | R1/R4；通用维护CLI延期1.1+ |
| Migration无Downgrade | 版本回滚需兼容旧Schema的旧Reader或备份恢复 | 发布升级设计 |
| Snapshot读取不自动重建 | 可用性让位于明确损坏诊断 | 运维命令应显式执行并留证据 |

本文沿用DOC-1.2黄金样例结构。Session状态和字段属于本文，Agent Turn状态属于
[Agent Runtime模块设计](agent.md)；后续聚合文档只链接这两个事实源，不复制维护状态机。

## 21. Trusted Action投影升级（0.9.1e2）

migration23不新增业务表或列，只声明当时的Reader能够验证Agent Event/Thread v20并阻止更早的Reader接管新语义。该阶段SQLite写入在`_save`中把Event批次和Projection v20放入同一事务；migration31新写v21，当前migration32新写v22。v1～v21的读取已随ADR 0200删除。

```mermaid
sequenceDiagram
    participant R as AgentRuntime
    participant S as SQLiteSessionStore
    participant P as Reducer
    participant D as SQLite
    R->>S: append(EventDraft v20, expected_sequence)
    S->>D: BEGIN IMMEDIATE
    S->>P: apply_event(current projection, v20 event)
    P->>P: validate Gateway approval/effect binding
    S->>D: INSERT immutable event JSON
    S->>D: UPSERT snapshot + projection_version=20
    S->>D: COMMIT
```

升级和读取不变量：

1. migration23阶段新写v20；migration31新写v21；当前migration32新写v22，旧事件序列和摘要不重写；
2. Snapshot重建继续复用同一Reducer，因此在线追加与离线重放对统一Action具有相同校验。

当时的Reader还接受较早的Projection与Event版本；这些读取已随ADR 0200删除，现在只读写v22。

专项证据位于[`test_session_upgrade.py`](../../tests/agent/test_session_upgrade.py)、[`test_schemas.py`](../../tests/agent/test_schemas.py)和[`test_trusted_action_runtime.py`](../../tests/agent/test_trusted_action_runtime.py)。

## 22. Action Review用途与migration24（0.9.1e3）

[`0024_trusted_action_review_artifacts.sql`](../../src/harnessix/session/migrations/0024_trusted_action_review_artifacts.sql)重建Artifact用途约束以加入`action_review`，逐列复制旧数据并保持Agent Event/Thread v20。迁移不改写历史JSON，也不改变Session投影版本。

Review Artifact可先于Session审批引用提交。只有当前pending Call经CAS追加审批事件后，公共Reader和模型历史才能通过Session反向引用取得正文；提交前崩溃留下的孤儿对外不可见。Router批准已提交而Session事件未提交时，e2的双账本恢复继续用原Checkpoint时间戳补投影，不生成第二个批准事实。

Artifact用途回归位于[`tests/artifacts`](../../tests/artifacts/)，完整Patch崩溃窗口位于[`test_trusted_action_patch.py`](../../tests/delivery/test_trusted_action_patch.py)。

## 23. Trusted Action输出用途与migration25（0.9.1e4）

[`0025_trusted_action_output_artifacts.sql`](../../src/harnessix/session/migrations/0025_trusted_action_output_artifacts.sql)
重建Artifact用途约束并加入`action_output`，逐列复制既有行，不改写Agent Event、Thread投影或已有Artifact正文。
该用途保存已批准Trusted Process Action的有界终态输出：发布前核对pending Call、Process审批与Plan身份；发布后只有
Session中唯一终态Tool Result反向引用同一Artifact和Route效果摘要时，公共Reader与模型历史才可读取正文。

确认丢失时发布器只查询并精确匹配原Artifact ID、Call、Workspace Scope、正文摘要、记录数和原始TTL，不创建第二份输出。
WAL并发初始化和输出用途回归由[`test_wal_initialization.py`](../../tests/agent/test_wal_initialization.py)与
[`tests/artifacts`](../../tests/artifacts/)覆盖。

## 24. 共库容量扫描

[`capacity.py`](../../src/harnessix/session/capacity.py)只读扫描`sessions.db`里共库的三类事实——Session Event/Thread、
Protocol Request和Artifact——的行数、时间范围与字节水位。它不修改任何数据，不扩展`SessionStore`业务端口，也不在
Turn热路径上运行。带来源认证的Store先校验Store身份和投影Seal，再解析投影。

| 合同 | 用途 | 关键不变量 |
|---|---|---|
| `StoreCapacitySnapshot` | 单类事实的水位：分类行数、最早与最晚创建时间、活动/终态/未知行数、Artifact正文字节 | 行数非负；时间范围不倒置；不含业务ID、路径和正文 |
| `StoreCapacityReport` | 同一读事务内的数据库与WAL字节、三类快照 | 快照按`session`、`protocol_request`、`artifact`的固定顺序排列 |

两个合同定义在[`capacity_contracts.py`](../../src/harnessix/session/capacity_contracts.py)。

当前调用方：状态备份校验（`product_config/state_backup_validation.py`）用`load_thread_facts`和Protocol Request的容量扫描
核对备份内容；`capacity_report`给出完整报告，目前只有测试调用。

按计划清理旧数据的Store维护（Plan、Execute、Backup、Restore）不在1.0范围内，其实现已移出主干，保留在标签
`archive/parked-features-b62`（[ADR 0192](../adr/0192-parked-features-leave-main-and-stay-under-an-archive-tag.md)）。

## 25. 变更记录

| 文档版本 | 代码版本 | 日期 | 变更摘要 |
|---|---|---|---|
| 28 | ADR 0200删除兼容读取 | 2026-11-30 | Artifact Seal的`artifact_purpose`去掉已删除功能的`batch_plan`、`batch_effect`、`process_output`，当前用途的Seal字节与MAC不变 |
| 27 | ADR 0200删除兼容读取 | 2026-11-30 | 删除部分迁移集合的原地升级（`schema_too_old`）、投影1～21与事件v1～v21的读取（`projection_too_old`）、Seal版本字段的20～21范围与缺省值20；解析缓存去掉投影版本维度 |
| 26 | ADR 0200增量 | 2026-11-30 | 迁移清单收进`migration_catalog`（`_apply_migrations`行为不变）；记录当前格式冻结与产品打开`sessions.db`之前的旧数据预检规则 |
| 21 | ADR 0133增量 | 2026-11-11 | 投影解析结果按原字节摘要复用：每次读取的摘要、MAC与SQL校验不变，原字节未变时不再解析；启动恢复扫描不经过缓存；Reducer改为结构共享见Agent模块设计 |
| 24 | ADR 0183增量 | 2026-11-29 | 同库连接的等锁上限从5秒提高到60秒（`SESSION_LOCK_WAIT_MILLISECONDS`），协议命令账本的连接用相同的值；超过上限仍是`storage_busy`，不自动重试 |
| 23 | ADR 0168第3版增量 | 2026-11-18 | 认证读取只算一次投影摘要；写入方预填解析结果（抽样严格核对）；追加的期望序号取自投影行（D1、D2、D4） |
| 22 | ADR 0168增量 | 2026-11-16 | 追加提交后经`AppendSignal`在进程内通知订阅者；`append`/`fork`的提交收拢为`_commit`，持久化顺序与故障注入点不变 |
| 20 | `f3f93a54108406bb2df7cca5d5716bc62aeaaefc` | 2026-11-10 | 增量历史校验（ADR 0126）：游标读取命中进程内已验证的链前缀缓存时，只校验本次返回的事件；增量不成立时不信任缓存，回到从根全量校验；全量读取行为不变 |
| 13 | Git记录认证增量 | 2026-10-01 | 原Binding增加有限Git签发/只验真端口，复用原Key与HMAC；不改变数据库或开放Git产品写入 |
| 12 | R1维护变更 | 2026-09-28 | 认证容量先验原Seal；认证Store拒绝旧式维护；候选预检、有界IO、取消结算和恢复故障回归 |
| 9 | `aa3372c0eb0c3b4ab674b19d26754a80dd035b46` | 2026-09-24 | 增加Migration 27归档表达式索引、Thread有界分页和全库单事务恢复扫描；保留非活跃损坏启动失败语义 |
| 7 | `cb3f3ea834624d5a8f84396952eba212650065d1` | 2026-09-20 | 增加Migration 26、三类共库容量、不可变Plan、保守禁删、批次崩溃恢复及Plan绑定备份/Restore |
| 5 | `809ed2b1a10f5cb462989a12dddf44f83a9d01ab` | 2026-09-19 | 增加migration25与`action_output`用途，记录Trusted Process终态输出发布、授权与确认丢失边界 |
| 4 | `71a479439edcdd29b863ec3a9bad7a52586dd1bf` | 2026-09-13 | 增加migration24与`action_review`用途，记录Artifact先行、Session授权和双账本恢复边界 |
| 3 | `328aa2d6c8ee85a75ab2baef51b80869dc4089a8` | 2026-09-13 | 增加migration23、Projection v20、统一Action审批/效果读取与旧v19数据库向前升级证据；历史Event不重写 |
| 2 | `e717a87e21d7d03b46a44a59ab203f3a8c80f9e9` | 2026-09-13 | 收窄`storage_errors`作用域，明确Runtime Owner跨平台锁边界，并增加应用`OSError/TimeoutError`不得误归类的回归合同 |
| 1 | `8321ef383f2cbb3ab76191a1cc3db361a52e92ef` | 2026-09-12 | DOC-1.3 Wave A Session模块设计初版 |

## Artifact公开证明迁移

Migration 0028在原事务增加两个可空内部证明列，原Artifact/Manifest、Session Snapshot/事件不改写。旧行证明NULL，28版检查半份和未知policy，不能追认旧正文安全。仅新增公开证明，不升级历史事件合同；从27版原地升级的验收已随ADR 0200删除。

完整架构、接口、数据与失败语义见[产品公开边界详细设计](../changes/m09-4a-product-publication-boundary.md)，对应[ADR-0096](../adr/0096-product-credential-and-artifact-publication-boundary.md)。


## 事件认证与持久保护前置核心

Event Seal核心绑定原身份/版本/原字节与可信Scope；显式SQLite装配已接入新写、读取和派生投影，默认Root已强制托管认证Binding；三平台和迁移验收仍独立开放。普通SHA、事件数量与随机Epoch不能替代认证。
完整现行状态及总体/详细设计见[认证历史详设](../changes/m09-4a-authenticated-history-and-seal.md)。

## 显式认证SQLite Session合同

[完整设计](../changes/m09-4a-authenticated-sqlite-session.md)接入独立Binding、Migration 0029、新事件CAS同事务Seal、认证前缀与派生Checkpoint。
Snapshot、重放、恢复、Fork、重建和Artifact混合事务中的Session事实均已测试。
默认Root与独立本机Key Backend已实现；Windows原生验收尚待实际平台记录。新Artifact正文由Migration 0030同事务持久认证，原Epoch不再限制同Key合法重启，旧行不补签；备份迁移、三平台正式部署与整体0.9未完成。

## 默认产品托管Session Key与原库准入

[总体与详设](../changes/m09-4a-managed-session-key-and-root.md)定义独立Key与默认Root强制认证、
闭合Codec、POSIX/Darwin ACL及Windows用户DPAPI/原生Owner-DACL、唯一线程取消结算。
默认Root先验证原Key及Session再构造Provider；旧库无Key、未证明原历史、缺Key或损坏不生成替代身份。
Key不入Workspace、DB或公共配置；自有副本退出清零。Windows实际测试、Key备份/维护CLI、
新Artifact正文来源认证见[详设](../changes/m09-4a-authenticated-artifact-body.md)；旧正文、Key备份/维护、物理DB归属、全部Provider/Owner/SDK/MCP及整体0.9仍未关闭。

独立`events`读取与`get/list/recovery`一样使用显式读事务；原Checkpoint、Event和Seal固定于
同一SQLite版本。另一连接的完整新CAS只在后续新读中可见，防止合法并发审批被误报为历史篡改。
确定性双连接与游标测试位于[产品托管回归](../../tests/product_config/test_managed_session_root.py)。

## 同事务认证Thread与完整事件读取

[`SQLiteSessionStore.authenticated_thread_history`](../../src/harnessix/session/sqlite.py)在原单连接、
`mode=ro`及单一读事务中复用原Header、投影和全部事件MAC认证，随后用原Reducer重放并完整比较。
返回`AuthenticatedThreadHistory`含普通Thread、完整事件及同次原字节定位元组；不是Root、当前批准、恢复执行或Git交付能力。
调用者原CancelToken、绝对单调期限和可选Owner检查点贯穿SQL、事件与关闭后的最终核验。
原事件/字节/投影限额不变，不创建缺失库，不补签或修复；WAL合法并发提交不造成混合读版本。

Owner的OS/SQLite异常以私有载体保留原对象；原真实回滚/关闭失败和父取消继续按原连接优先级结算，
不能被早先Owner异常掩盖。源码、字段、四图、失败语义、真实SQLite负例及部署边界见
[总体与详细设计](../changes/m09-r4-authenticated-thread-history.md)及
[验证资料](../validation/authenticated-thread-history-2026-10-02-v1/README.md)。
原`get_thread/events`合同、数据库格式、Key与认证域不变；此接口不承诺跨库原子快照。

同次事件／投影读取只复用一次 UTF-8 编码的原 `bytes`，不缓存认证结论。
原第二次投影 SHA、MAC、SQL、控制回调及期限仍保留；后继读取重新取得原行。
投影的解析结果按原字节摘要复用，见下一小节（ADR 0133）；事件仍逐次解析。
私有三元组与投影正文返回、调用链及失败边界见[详细设计第7.1节](../changes/m09-r4-authenticated-thread-history.md#71-同次读取的原字节复用)。

### 投影解析结果按原字节摘要复用

[ADR 0133](../adr/0133-parsed-projection-reuse-and-reducer-sharing.md)。一个模型步骤约有55次投影读取
（运行时每次提交前后各一次，协议客户端每个事件轮询一次），此前每次读取把整份投影解析两遍，
耗时随历史长度增长，是宿主每步开销的最大一项。

[`ParsedProjectionCache`](../../src/harnessix/session/parsed_projection_cache.py)属于
`SQLiteSessionStore`实例，只在内存中：按Thread记住最近一份“原字节SHA-256与投影版本→已解析并通过
内容校验的Thread”，最多16个Thread。

```text
_snapshot（get_thread、append事务内、Artifact读写共用）
  读取投影行与事件统计
  verify_snapshot：Header、检查点MAC、原字节编码一次、认证侧SHA与检查点比对
      parse_projection(摘要, 版本)：命中→复用；未命中→解析、版本内容校验、拒绝闭合校验→记录
      事件数量、链尾哈希与检查点比对
  _validated_snapshot：存储侧SHA与行内摘要比对
      parse_projection(摘要, 版本)：同一次读取内必然命中
      身份与序号比对
```

| 情形 | 行为 |
|---|---|
| 原字节与上次相同 | 全部存储侧校验照常执行，只跳过解析与两项内容校验 |
| 追加之后的第一次读取 | 摘要已变，从数据库读回的字节重新解析一次；不用内存中的Thread预填 |
| 投影被改写 | 认证Store因摘要与检查点不符拒绝；无认证Store返回新字节的解析结果 |
| 解析或内容校验失败 | 按原错误码失败，不进缓存，下次读取仍失败 |
| 启动恢复扫描 | 不经过缓存，每份投影仍解析两次 |

命中时多个读取方得到同一个Thread对象。Thread及其内部模型都是冻结模型，读取方不得原地修改其中的
JSON容器（`arguments`、`output`等）；修改不会进入数据库，但同一进程内的其他读取方在该Thread
下一次提交前会看到被改过的值。回归见
[解析缓存测试](../../tests/session/test_parsed_projection_cache.py)。

### Windows测试文件与探针连接所有权

认证Reader的真实WAL夹具使用三平台合法的`uri #% 中文.db`，仍核验特殊字符编码、
单一事务、DML拒绝、业务行不变及实际连接关闭。问号编码另在原`_session_connection`入口使用
两类不落盘PurePath核验，不把纯参数测试写成实际Windows数据库读取。

[认证历史测试](../../tests/session/test_authenticated_history.py)的`business_rows`和
[认证Store测试](../../tests/agent/test_authenticated_store.py)的`ledger`及直接SQL夹具均由外层
`closing`负责连接关闭，内层原Connection上下文保留提交／回滚。连接事务退出不等于句柄关闭，
探针不得依赖GC；正常及实际SQL错误后均以保留强引用的原SQLite连接验证已关闭。
生产连接生命周期、公开接口、数据库表、原认证和取消规则均未改变。
新增夹具初始化也按相同资源顺序结算；实际SQLite authorizer拒绝INSERT的两例回归
保证初始化失败不留下强引用连接，不将探针正常路径通过外推为异常安全。
定位证据、流程/时序/数据图、接口和失败边界见[详细设计第12节](../changes/m09-r4-authenticated-thread-history.md#12-windows原生测试夹具及探针连接生命周期整改)。

### 同次原事件正文定位

[`EventBodyRef`](../../src/harnessix/session/event_body_refs.py)以冻结slots结构保存原Thread、Event ID、Sequence及实际UTF-8正文SHA。
原`authenticated_events`仅在MAC和原身份校验通过后累积；原完整前缀、Reducer、连接结算及最终控制成功才返回不可变`body_refs`。
不增加SQL、表、Seal或Key，也不由AgentEvent重编码生成摘要。旧两参历史仍可构造，默认空定位只供语义夹具，不能提供原字节来源。
普通结构不是真实来源令牌；定位参与历史equality，模型值相同但原正文不同会被视为不同读取事实。
[详细设计](../changes/m09-r4-git-decision-original-body-sources.md)明确接口、四图、内存代价、原异常和回退；
[原字节回归](../../tests/session/test_authenticated_body_refs.py)禁止模型编码器，并在窄夹具验证原8检查点/13SQL/12SELECT/BEGIN1不变。
