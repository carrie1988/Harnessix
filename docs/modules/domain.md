---
doc_type: module-design
status: current
version: 10
code_revision: 3e108d7eddbdff01b952ad8a9c9e403ed58e57be
owners:
  - core
modules:
  - domain
  - agent
  - trusted_actions
related_adrs:
  - docs/adr/0001-python-first-runtime.md
  - docs/adr/0002-unknown-first-class.md
  - docs/adr/0004-durable-trace-context.md
  - docs/adr/0069-unified-coding-action-risk-route.md
  - docs/adr/0081-single-coding-agent-product-boundary.md
  - docs/adr/0084-recoverable-sequential-eval-suite-runner.md
related_tests:
  - tests/agent/test_session_contract.py
  - tests/agent/test_legacy_process_compatibility.py
  - tests/trusted_actions/test_router.py
  - tests/governance/test_product_runtime_convergence.py
  - tests/unit/test_file_lock.py
supersedes: []
---

# Domain模块设计

## 1. 文档摘要

`harnessix.domain`保存多个现行子系统共同依赖的公共词汇：基础合同类型、错误、取消令牌、身份生成、模型用量与计费观测、
公开结果保护端口。它不依赖`domain`之外的任何Harnessix包，因此任何包都可以导入它（[ADR 0193](../adr/0193-shared-vocabulary-lives-in-the-domain-package.md)）。
它不再承载独立Action服务的请求、快照、Journal端口、工具注册表或Executor合同。0.9.1f3删除了`ActionRequest`、`ActionSnapshot`、`EffectReceipt`、
`ActionResult`等服务专用模型；当前执行领域合同位于`trusted_actions`与`execution`模块。

| 项目 | 当前事实 |
|---|---|
| 源码 | [`src/harnessix/domain/models.py`](../../src/harnessix/domain/models.py)、[`errors.py`](../../src/harnessix/domain/errors.py)、[`file_lock.py`](../../src/harnessix/domain/file_lock.py) |
| 当前共享类型/原语 | `ContractModel`、Tool风险元数据、审批记录、Trace Context、时间函数、跨平台文件描述符独占锁 |
| 公共词汇 | 错误（`errors.py`）、取消（`cancellation.py`）、身份（`ids.py`）、用量与计费观测（`usage.py`、`billing.py`）、公开结果保护端口（`publication.py`）、宿主卡顿重试（`host_stall.py`） |
| 历史兼容类型 | `ActionStatus`和转移图，仅用于读取旧Process Session事件 |
| 已删除 | Action Service请求/结果/快照、Journal/Policy/Executor端口、Tool Registry |
| 新执行事实源 | [`trusted_actions/contracts.py`](../../src/harnessix/trusted_actions/contracts.py)、[`execution/contracts.py`](../../src/harnessix/execution/contracts.py) |

## 2. 需求背景

项目最初以framework-agnostic Action Plane起步，领域包同时定义公共HTTP合同、数据库状态机和执行端口。Coding Agent
产品形成后，这些类型造成三个问题：根包看起来仍是通用Action SDK、Agent Runtime可依赖第二套执行权威、维护者无法判断
哪些状态属于当前产品。架构收敛采用“删除执行实现、保留必要历史解码类型”的策略：新代码只使用当前合同，旧Session仍可回放，
但不能继续旧Process Action。

## 3. 设计目标与非目标

### 3.1 目标

1. 给Agent、Model、Tool、Sandbox和Trusted Action提供稳定、无基础设施依赖的值类型；
2. 所有Pydantic合同默认`extra=forbid`且冻结，拒绝未知字段和隐式修改；
3. 风险、效果、审批和Trace字段在进程内与持久事件中保持同义；
4. 保留旧Session反序列化需要的Action状态枚举和转移验证；
5. 通过导入方向阻止独立服务合同重新进入根包。

### 3.2 非目标

- 不提供HTTP请求或OpenAPI模型；
- 不拥有Session、Action Audit或Execution Plan持久化；
- 不注册工具或选择Executor；
- 不执行Policy、审批、外部调用或Reconcile；
- 不把历史`ActionStatus`作为新Trusted Action状态机使用。

## 4. 模块上下文与总体架构

```mermaid
flowchart TD
    Domain[domain/models.py<br/>共享值类型] --> Agent[Agent事件与Runtime]
    Domain --> Models[Model Provider合同]
    Domain --> Tools[Tool定义与执行范围]
    Domain --> Sandbox[Sandbox能力]
    Domain --> Trusted[Trusted Action合同]
    Errors[domain/errors.py] --> Kernel[KernelError]
    Errors --> Executors[受信Executor]
    Historical[旧Process Session事件] --> ActionStatus[ActionStatus + 转移图]
    ActionStatus -.只读兼容.-> Agent
    Trusted --> Plans[(Execution Plan / Action Audit)]
```

依赖方向只能从具体模块指向Domain。Domain不得反向导入Session、数据库、HTTP、Provider SDK或产品配置。

## 5. 核心数据结构与字段设计

### 5.1 基础合同

| 类型 | 关键字段 | 约束 | 用途 |
|---|---|---|---|
| `ContractModel` | Pydantic配置 | `extra=forbid`、`frozen=True` | 所有共享值类型基类 |
| `EffectClass` | `read_only`、`idempotent_write`、`non_idempotent_write`、`destructive` | 闭集枚举 | 决定并发、审批和恢复边界 |
| `RiskLevel` | `low`至`critical` | 闭集枚举 | 风险展示和Policy输入 |
| `PolicyDecisionKind` | `allow`、`deny`、`require_approval` | 闭集枚举 | 当前Sandbox/执行Policy结论 |
| `TraceContext` | `traceparent`、可选`tracestate` | 长度受限；不等于业务身份 | 跨进程遥测关联 |

### 5.2 Tool描述

`ToolDescriptor`是模型可见目录和Runtime执行边界之间的摘要：

| 字段 | 含义 | 安全约束 |
|---|---|---|
| `name`、`version` | 稳定工具身份 | 调用时必须与注册事实一致 |
| `description`、`input_schema` | 模型可见说明与JSON Schema | 不是执行许可 |
| `effect_class`、`risk_level` | 可信宿主声明 | 模型不能覆盖 |
| `requires_idempotency` | 是否要求稳定效果身份 | 非幂等写通常为真 |
| `requires_approval` | 是否进入审批边界 | 由定义和Router共同验证 |
| `supports_reconciliation` | 是否允许只读对账 | 不等于允许自动重试 |
| `supports_parallel_calls` | 可并行执行 | 仅`READ_ONLY`允许为真 |

模型校验器强制“并行调用只能是只读工具”，避免注册错误在调度阶段变成并发副作用。

### 5.3 审批记录

`ApprovalDecision`是客户端提交的意图，只含结论、actor和可选原因；`ApprovalRecord`是持久事实，增加
`request_fingerprint`与`decided_at`。两者分离，防止调用者自行构造已持久化时间或绑定指纹。

### 5.4 历史Action状态

`ActionStatus`和`ALLOWED_ACTION_TRANSITIONS`仍由Agent Reducer读取，用于验证旧
`ProcessApprovalRequestContent/ProcessActionStateContent`事件没有倒退、伪造终态或跨Action错绑。新运行不会创建这些事件。
类型保留不表示旧Action Service仍可启动。

## 6. 流程、状态与数据流

### 6.1 当前Tool定义流

```mermaid
sequenceDiagram
    participant C as Product Catalog
    participant D as ToolDescriptor
    participant A as Agent Runtime
    participant M as Model Provider
    C->>D: 从宿主能力构造受信元数据
    D->>D: 校验并行/效果不变量
    C->>A: 注册不可变定义
    A->>M: 发送定义副本
    M-->>A: 返回Tool Call
    A->>A: 核对名称、版本、效果和指纹
```

### 6.2 历史事件读取流

```mermaid
flowchart LR
    DB[(Session DB)] --> Codec[Agent Event Codec]
    Codec --> Legacy[Process历史内容]
    Legacy --> Reducer[Reducer一致性校验]
    Reducer --> View[只读Thread/Turn投影]
    View -.resume/approve.-> Archived[legacy_process_state_archived]
```

历史事件可以读取、投影和经Agent Protocol展示；恢复执行或作出新审批会返回稳定错误，数据库保持不变。

## 7. 接口设计与核心伪代码

```text
register_tool(descriptor):
    validate descriptor is strict and immutable
    require parallel => effect_class == READ_ONLY
    freeze a deep copy in runtime catalog

read_historical_process_event(event):
    decode Process approval/effect with ActionStatus
    validate identity, approval and monotonic transition
    project into Thread/Turn view
    if caller requests resume or decision:
        raise legacy_process_state_archived
```

根包`harnessix.__all__`为空；公共客户端只能从`harnessix.sdk`导入。该边界由治理测试固定，避免删除后的Action合同被重新包装为公共API。

## 8. 失败、恢复、取消与超时

| 场景 | 错误/行为 | 恢复 |
|---|---|---|
| 合同出现未知字段 | Pydantic验证失败 | 调用方按当前Schema重建 |
| Tool定义声明可并行写 | 定义构造失败 | 修正宿主定义，不允许运行时降级 |
| 审批指纹与调用不一致 | `approval_mismatch` | 重新读取当前审批事实 |
| 旧Process审批尝试决定 | `legacy_process_state_archived` | 只读查看；需要处置旧库时使用归档手册 |
| 旧Process等待尝试恢复 | `legacy_process_state_archived` | 不自动重放、不写失败终态 |
| Trace Context缺失 | 允许为空 | 新建本地遥测上下文，不伪造业务身份 |

Domain不拥有计时器或取消令牌。取消、Turn截止时间和Executor超时分别由Agent Runtime、Process/Sandbox和Provider层实现。

## 9. 持久化与兼容策略

Domain本身不连接数据库。值类型通过上层Event、Plan或Config合同序列化。兼容规则：

1. 当前合同字段修改必须产生新版本或迁移证据；
2. 旧Process事件字段不得删除，直到正式数据保留策略允许停止读取；
3. 旧Action Service请求Schema已从`spec/`删除，只能从删除前Git版本获取；
4. 绝不把旧Effect Journal自动转换为当前Action Audit，因为两者批准权威和身份模型不同。

## 10. 安全、权限与信任边界

- `ToolDescriptor`来自宿主，不来自模型；
- `TraceContext`只用于遥测关联，不能作为租户、用户或授权身份；
- `ApprovalDecision.actor`是审计字段，不替代上层身份认证；
- Domain类型不得包含Secret正文；产品配置只保存Secret引用；
- 历史兼容类型不能被当前Catalog注册为执行入口；
- 错误消息不得拼接参数正文、环境值或外部响应。

## 11. 测试、验证与验收

| 验收目标 | 自动化证据 |
|---|---|
| Session合同严格解析与回放 | [Session合同测试](../../tests/agent/test_session_contract.py) |
| 历史Process可读但不可变更 | [历史兼容测试](../../tests/agent/test_legacy_process_compatibility.py) |
| Trusted Action当前状态与失败语义 | [Router测试](../../tests/trusted_actions/test_router.py) |
| 根包和旧源码不回归 | [产品收敛门禁](../../tests/governance/test_product_runtime_convergence.py) |

此外，`mypy --strict`验证跨模块类型，生成Schema门禁验证仍受支持的合同，文档门禁验证源码与设计链接。

文件锁原语只把已打开文件描述符非阻塞加独占锁：Windows使用`msvcrt.locking`并把占用归一化为
`BlockingIOError`，POSIX使用`fcntl.flock`。`release_exclusive_file_lock`立即放开同一把锁：关闭描述符也会放开，但Windows说明关闭后的放开时间取决于系统回收，频繁争用的短锁（`product_config/private_json.serialized_update`）先显式放开再关闭。路径类型、权限、符号链接、锁文件生命周期和领域Error Code均由调用模块负责；
`domain.file_lock`不打开路径、不等待、不持久化Owner，也不提供跨主机Lease或Fencing。根级
[`harnessix.file_lock`](../../src/harnessix/file_lock.py)保留既有导入路径并委托该唯一实现。

## 12. 源码映射与阅读顺序

1. [`domain/models.py`](../../src/harnessix/domain/models.py)：共享枚举、Tool、审批和Trace类型；
2. [`domain/file_lock.py`](../../src/harnessix/domain/file_lock.py)：跨平台非阻塞文件描述符锁；
3. [`agent/models.py`](../../src/harnessix/thread/models.py)：当前Session合同与历史Process事件内容；
4. [`agent/reducer_support.py`](../../src/harnessix/thread/reducer_support.py)：历史Action转移一致性；
5. [`trusted_actions/contracts.py`](../../src/harnessix/trusted_actions/contracts.py)：当前Action Route合同；
6. [`execution/contracts.py`](../../src/harnessix/execution/contracts.py)：当前Execution Plan和批准检查点；
7. [`domain/errors.py`](../../src/harnessix/domain/errors.py)：错误基类、`KernelError`、失败分类`failure_category`、
   可持久化的`AgentFailure`与不确定效果信号；
8. [`domain/cancellation.py`](../../src/harnessix/domain/cancellation.py)：`CancelToken`与`TurnCancelled`，Turn内的协作式取消；
9. [`domain/ids.py`](../../src/harnessix/domain/ids.py)：`new_id`（UUIDv7）；
10. [`domain/usage.py`](../../src/harnessix/domain/usage.py)与[`billing.py`](../../src/harnessix/domain/billing.py)：
    模型尝试事件、累计用量观测及响应里的计费属性；
11. [`domain/publication.py`](../../src/harnessix/domain/publication.py)：公开结果保护的端口与期限；
12. [`domain/host_stall.py`](../../src/harnessix/domain/host_stall.py)：宿主短暂卡顿时重做内部核对。

## 13. 限制、风险与后续差距

- `ActionStatus`命名仍容易被误认为当前状态机；保留原因是历史事件兼容，后续可迁入显式legacy codec包；
- `ToolDescriptor.input_schema`仍是通用字典，Schema语义由注册方和生成测试保证；
- 根包不再重导出共享类型，内部开发者必须从明确模块导入；
- 当前只保证旧Process Session读取，不恢复已退役Worker Queue；旧数据库按独立归档流程处置。

## 14. 变更记录

| 文档版本 | 代码版本 | 日期 | 变更摘要 |
|---:|---|---|---|
| 10 | 结构整理第二阶段 | 2026-11-29 | 错误、取消、身份、用量、计费、公开保护端口、宿主卡顿重试七个模块由`harnessix.agent`移入本包；`HarnessixError`去掉从未被读取的`status_code`（[ADR 0193](../adr/0193-shared-vocabulary-lives-in-the-domain-package.md)） |
| 9 | `458dda3e` 增量 | 2026-11-13 | 新增`release_exclusive_file_lock`（Windows `LK_UNLCK`、POSIX `LOCK_UN`），供私有记录的读改写串行使用（Beta Issue #15） |
| 6 | `17e20691cf38c5dd1e2130de5f31c002dd6ac261` | 2026-09-20 | 将既有跨平台文件描述符锁下沉为Domain原语，根级导入保持兼容，供Campaign与Suite复用 |
| 5 | `3f37fe8ae0646d3327254ce9677110b94f7c5e80` | 2026-09-19 | 按单一Coding Agent边界移除退役Action Service领域合同并保留历史事件兼容 |


## 自定义成功输出的纯领域合同

[ToolDescriptor](../../src/harnessix/domain/models.py)增加可选public_output_schema。
[有限合同实现](../../src/harnessix/domain/public_output_schema.py)在任何JSON序列化前检查原生树，
返回独立副本；32KiB/16层/512节点，128属性、256数组项、4096字符和8个anyOf分支，
正文验证各分支共享32768次节点工作预算。拒绝引用、正则和未支持关键词，不转换字段或填默认值。
未声明字段序列化时省略，独立旧二进制创建的Tool/Binding/Route/Audit及审批仍按原JSON/Hash验真。
显式新Schema进入既有完整Tool指纹；领域层不导入执行器/Owner/Runtime，也不授予Secret权限。
[完整详设](../changes/m09-4a-custom-success-contract.md)和[合同测试](../../tests/domain/test_public_output_schema.py)
说明字段、流程、伪代码、预算、取消和兼容边界。


## 审阅原文保护与唯一分页定义

[`artifact_pagination.py`](../../src/harnessix/domain/artifact_pagination.py)保存原Artifact
容量常量及唯一paginate_artifact_lines算法；按完整UTF8记录同时限制24KiB与200条，
保持1MiB正文、10000记录、50页、5秒消费预算。原artifacts合同和protocol客户端门面
仅别名导出，不新增预算或业务鉴权。

[`review_text_for_protection`](../../src/harnessix/domain/review_text.py)只识别已知
Workspace/Git JSONL的summary/entry/text，校验LF、顺序、索引、UTF8长度、完整SHA后
返回整个text拼接值。未知旧格式返回None，损坏已知格式失败，检查点贯穿有界处理。
该模块没有IO、存储、Owner、Session或批准能力；不是正式Git合同解析器或认证入口。
[完整详设](../changes/m09-r4-git-review.md)给出接口、字段、伪代码和取舍，
[公开保护测试](../../tests/product_config/test_git_delivery_review_protection.py)验证跨块、
损坏和旧格式边界；声明结果不得计为真实认证或商业完成。

## 当前增量：规范摘要函数移入domain（ADR 0199）

规范JSON摘要函数`digest`由`tools.workspace`移入[`domain/digests.py`](../../src/harnessix/domain/digests.py)，实现不变（ADR 0199）。词汇模块（本包、`thread`与各包的合同模块）只能依赖词汇模块，由`tests/governance/test_module_layers.py`强制。
