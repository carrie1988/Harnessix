---
doc_type: module-design
status: current
version: 4
code_revision: 595d730e0158fb2ed85dc4f87545aeae292cec39
owners:
  - core
modules:
  - thread
related_adrs:
  - docs/adr/0198-thread-model-and-reducers-become-their-own-package.md
  - docs/adr/0200-beta-drops-old-data-compatibility.md
  - docs/adr/0193-shared-vocabulary-lives-in-the-domain-package.md
related_tests:
  - tests/agent/test_schemas.py
  - tests/agent/test_approvals.py
  - tests/agent/test_reducer_structural_sharing.py
  - tests/agent/test_model_attempts.py
  - tests/session/test_authenticated_history.py
  - tests/governance/test_vocabulary_layer.py
  - tests/governance/test_readability_policy.py
supersedes: []
---

# Thread模块设计

## 当前增量：删除旧数据兼容（ADR 0200）

- 事件只有当前格式v22：删除`event_compatibility.py`（按版本拒绝新语义、按版本导出删字段）与Reducer里
  12处按事件版本的守卫；`schema_version`收窄为`Literal[22]`，其他版本的事件解析失败。
- 删除已删除功能的内容：单文件Patch审批与效果、0.5时期Process状态观察与`WAITING_ACTION`、早期Compaction
  摘要Item、`patch_batch_effects.py`，以及第一版Fork快照。随后`artifacts`的历史读取分支删除，整组Patch审批
  （`PatchBatchApprovalRequestContent`）、Process审批（`ProcessApprovalRequestContent`）、`PatchBatchEffect`、
  `ProcessActionEffect`与Tool Result的`patch_batch`、`process`字段一并删除；本包不再依赖patches与processes。
- 当前格式不变：Item与Thread的JSON形状、`ToolCallContent`全部字段、Fork快照v2都逐字不变。分批计划见
  [变更设计](../changes/beta-drops-old-data-compatibility.md)第14节。

## 1. 模块摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/thread`](../../src/harnessix/thread/) |
| 职责 | Thread的持久模型（事件、Item、Turn、审批与效果内容）；把有序事件确定性归约为Thread状态；审批指纹与执行作用域；Thread生命周期与Fork快照校验 |
| 非职责 | 不驱动Turn、不调用模型或工具（见[Agent模块](agent.md)）；不持久化事件（见[Session模块](session.md)）；不做I/O，不持有连接、锁或后台任务 |
| 使用者 | session、artifacts、tools、models、context、protocol、trusted_actions、delivery等存储与基础设施包，以及内核`harnessix.agent` |
| 依赖 | `domain`，以及artifacts、context、tools各包的合同模块 |
| 持久格式 | 事件与Thread的JSON Schema由`scripts/generate_specs.py`生成到`spec/`并冻结 |

## 2. 需求背景

Thread模型和归约规则原先放在内核包`harnessix.agent`里。存储、工具和协议投影都要读写Thread，于是这些下层包
全部依赖“内核包”，而它们需要的只是数据合同和纯函数；包依赖图上看不出分层，内核的运行时模块和数据模型也
混在同一个目录里。

## 3. 设计目标

1. 给定同一串事件，归约结果完全相同：本包只有合同和纯函数，回放不需要任何运行时组件。
2. 下层包只依赖本包和`domain`，不再依赖内核包。
3. 只读写当前格式（ADR 0200）：事件v22与投影v22。较早版本写下的事件版本与已删除功能的内容类型不再读取，
   当前格式的JSON形状（Fork历史摘要、`thread_sha256`与执行指纹依赖它）保持不变。

## 4. 模块上下文与架构

```mermaid
flowchart TB
    Agent[harnessix.agent 内核运行时] --> Thread[harnessix.thread 模型与归约]
    Session[session / artifacts 存储] --> Thread
    Infra[tools / models / context / protocol / trusted_actions / delivery] --> Thread
    Thread --> Domain[harnessix.domain 公共词汇]
    Thread --> Contracts[各包的合同模块]
```

| 模块 | 职责 |
|---|---|
| [`models.py`](../../src/harnessix/thread/models.py) | 事件、Thread、Turn、Item及各类Item内容的持久合同（当前格式事件v22） |
| [`reducer.py`](../../src/harnessix/thread/reducer.py) | 入口：`apply_event`、`replay`、`get_turn`、`pending_calls`、`require` |
| [`turn_reducer.py`](../../src/harnessix/thread/turn_reducer.py)、[`item_reducer.py`](../../src/harnessix/thread/item_reducer.py)、[`compaction_reducer.py`](../../src/harnessix/thread/compaction_reducer.py)、[`trusted_action_reducer.py`](../../src/harnessix/thread/trusted_action_reducer.py) | 分别校验并投影Turn状态与模型尝试、Item开始与完成、Compaction账本、Trusted Action结果 |
| [`reducer_support.py`](../../src/harnessix/thread/reducer_support.py)、[`attempt_accounting.py`](../../src/harnessix/thread/attempt_accounting.py) | 归约器共用的查询与守卫；模型尝试用量结算 |
| [`approvals.py`](../../src/harnessix/thread/approvals.py) | 审批请求指纹、有效期与决定绑定 |
| [`execution_scope.py`](../../src/harnessix/thread/execution_scope.py) | 工具调用的执行作用域与只读核对作用域 |
| [`lifecycle.py`](../../src/harnessix/thread/lifecycle.py) | Thread生命周期与Fork快照校验 |
| [`tool_rejections.py`](../../src/harnessix/thread/tool_rejections.py) | 目录拒绝的固定结果与配对校验 |
| [`trusted_action_contracts.py`](../../src/harnessix/thread/trusted_action_contracts.py) | Session里持久化的Trusted Action审批与效果投影 |

## 5. 数据流：事件到Thread

```mermaid
sequenceDiagram
    participant S as Session Store
    participant R as reducer.replay / apply_event
    participant T as Turn/Item/Compaction归约器
    S->>R: 有序事件（序号连续）
    loop 每个事件
        R->>R: 校验序号与Thread级规则
        R->>T: 按事件类型分派
        T-->>R: 新的不可变投影（未变部分结构共享）
    end
    R-->>S: Thread
```

归约器只读入参、返回新对象；任何不变量不成立都以`KernelError("invalid_event", ...)`拒绝，不修补、不跳过。

## 6. 接口与合同

公共入口：`thread.reducer`的`apply_event`、`replay`、`get_turn`、`pending_calls`、`require`；
`thread.approvals`的`request_fingerprint`、`execution_fingerprint`、`tool_fingerprint`、`approval_for`、
`approval_matches`；`thread.execution_scope`的`ToolExecutionScope`与`inspection_scope`。持久合同集中在
`thread.models`，事件与Thread的JSON Schema是`spec/agent-event-v22.schema.json`与`spec/agent-thread-v22.schema.json`，由生成器从合同生成；`schema_version`只有当前版本22，其他版本的事件解析失败（ADR 0200）。

## 7. 失败、恢复与兼容

- 归约失败即事件流损坏：上层（Session读取、内核恢复）原样传出，不尝试重建。
- 已删除功能的内容不再接受（ADR 0200）：早期Compaction摘要Item、0.5时期的Process状态观察与`waiting_action`、
  单文件与整组Patch的审批与效果、0.5时期的Process审批、Tool Result的`patch`、`patch_batch`、`process`字段都已
  不是合同的一部分，含它们的事件或投影解析失败（未知的`kind`或额外字段）。Tool Result序列化时本来就不输出这些
  字段，当前事件与投影的字节、`thread_sha256`与Fork历史摘要因此不变。
- 工作集模型视图及其v3检查记录（`ModelHistoryInspectionV3`）已删除（ADR 0197第2版，产品负责人2026-11-30决定：
  beta阶段不考虑旧数据兼容）：模型历史检查记录只有v1、v2；含v3记录的会话在结构校验时以
  `projection_corrupt`/`event_corrupt`失败。产品从未写出过v3记录。

## 8. 安全与信任边界

本包不信任事件内容：每个事件都按合同严格解析，审批与效果必须绑定到当前Thread、Turn和调用的指纹，计划与效果
错绑一律拒绝。本包不接触文件、凭据或网络。

## 9. 测试与验证

| 范围 | 测试 |
|---|---|
| 合同冻结 | [`tests/agent/test_schemas.py`](../../tests/agent/test_schemas.py) |
| 审批指纹与绑定 | [`tests/agent/test_approvals.py`](../../tests/agent/test_approvals.py) |
| 归约结构共享 | [`tests/agent/test_reducer_structural_sharing.py`](../../tests/agent/test_reducer_structural_sharing.py) |
| 模型尝试结算 | [`tests/agent/test_model_attempts.py`](../../tests/agent/test_model_attempts.py) |
| 认证历史回放 | [`tests/session/test_authenticated_history.py`](../../tests/session/test_authenticated_history.py) |
| 模块只在新位置 | [`tests/governance/test_vocabulary_layer.py`](../../tests/governance/test_vocabulary_layer.py) |

## 10. 源码阅读顺序

`models.py` → `reducer.py` → `turn_reducer.py` → `item_reducer.py` → `approvals.py` → `compaction_reducer.py`
→ `lifecycle.py`。

## 11. 限制与风险

- `models.py`聚合了artifacts、context、tools各包的内容合同，本包因此依赖这些包的合同
  模块；它们的存储模块又依赖本包，包级的依赖环仍然存在（成员见可读性策略的`approved_dependency_cycles`）。
  要彻底消除，需要把这些内容合同也移成叶子模块，留待后续。

## 12. 变更记录

| 版本 | 日期 | 变更 |
|---|---|---|
| 4 | 2026-11-30 | 删除为`artifacts`历史读取分支保留的类型（ADR 0200）：`PatchBatchApprovalRequestContent`、`ProcessApprovalRequestContent`、`PatchBatchEffect`、`ProcessActionEffect`、`PROCESS_WAITING_STATUSES`、`PROCESS_RESOLVED_STATUSES`与`ToolResultContent.patch_batch`、`process`；本包不再依赖patches、processes |
| 3 | 2026-11-30 | 删除旧数据兼容（ADR 0200）：`event_compatibility.py`与事件v1～v21、Reducer里的版本守卫；`patch_batch_effects.py`、单文件Patch与Process的历史合同与校验、`WAITING_ACTION`、早期Compaction摘要Item；第一版Fork快照（`ThreadForkSnapshot`与`ThreadForkSnapshotRecord`合并为唯一的`ThreadForkSnapshotV2`） |
| 2 | 2026-11-30 | 删除工作集模型视图与v3检查记录（ADR 0197第2版）；`turn_reducer`直接调用`compaction_window.prepare_active_model_history`，事件兼容表去掉对应规则 |
| 1 | 2026-11-29 | 由`harnessix.agent`移出15个模块建立本包（ADR 0198）；`agent.batch_patching`改名`patch_batch_effects`，`agent.execution`改名`execution_scope` |
