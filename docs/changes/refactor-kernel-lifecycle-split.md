---
doc_type: change-design
status: reviewing
version: 1
code_revision: 354327944082bff612ce36542fc4f466ae98c517
owners:
  - core
modules:
  - agent
  - product_config
  - governance
related_adrs:
  - docs/adr/0202-kernel-facade-delegates-to-lifecycle-collaborators.md
  - docs/adr/0197-the-kernel-loses-the-managed-patch-ports-and-six-switches.md
related_tests:
  - tests/agent/test_runtime.py
  - tests/agent/test_interactions.py
  - tests/agent/test_crash_recovery.py
  - tests/agent/test_approval_crash_recovery.py
  - tests/agent/test_runtime_thread_lock.py
  - tests/agent/test_planning_tool.py
  - tests/product_config/test_server_and_cli.py
  - tests/governance/test_readability_policy.py
supersedes: []
---

# 内核按生命周期拆成协作者，行为开关收进`RuntimeOptions`

## 1. 文档摘要

`AgentRuntime`从一个承担全部生命周期的类变成只做委托的门面：Thread操作、Turn的接纳、执行、续跑、恢复、取消、
审批与提问的答复、Runtime的打开与关闭各归一个协作者；调度状态归`RuntimeState`；十个行为开关收进一个冻结的
`RuntimeOptions`。运行时行为不变，公共方法的签名除构造函数的开关关键字外不变。决策见ADR 0202。

## 2. 需求背景

- `runtime.py`有2348行（代码行1228），`AgentRuntime`有47个方法、1074代码行，分别是可读性策略里批准值最大的文件与类。
  改一条路径（例如取消）要先在整个类里找出与它有关的方法和它们共用的私有属性。
- 构造函数31个参数里有10个行为开关，与21个端口混在一起；宿主读一次构造调用分不清接了哪些依赖、选了哪些行为。
- 调度状态是门面的私有属性。方法若搬出去而状态留在门面，协作者只能回头读门面的私有成员。

## 3. 设计目标与非目标

目标：

- 一段生命周期或一类公共入口只在一个协作者里；读者从门面的公共方法一步走到实现；
- 可变调度状态只有一个持有者，协作者之间不读对方或门面的私有成员；
- 行为开关与端口分开：开关是一个冻结对象，端口仍是构造参数；
- 可读性策略只收紧：不新增超限批准，已有的三项批准删除或下降。

非目标：

- 不改变任何行为：事件、锁范围、任务与取消结构、遥测、故障注入点、错误码与说明；
- 不改变公共方法的签名（构造函数的开关关键字除外）、SDK、协议与接口描述；
- 不把端口也收进一个对象；不调整已有的步骤协作者（请求组装、采样、工具执行、终结等）的内部。

## 4. 总体架构

```mermaid
flowchart TD
    Host["宿主：产品Server、SDK、测试"] -->|端口与RuntimeOptions| Facade["AgentRuntime（门面）"]
    Facade -->|构造时| Assembly["assemble_runtime"]
    Assembly --> State["RuntimeState：调度状态"]
    Assembly --> Services["KernelServices：端口、选项、提交方法"]
    Assembly --> Steps["StepCollaborators：步骤协作者"]
    Facade -->|进入与退出| Lifetime["RuntimeLifetime"]
    Lifetime --> Recovery["TurnRecovery"]
    Facade -->|Thread操作| Threads["ThreadLifecycle、ThreadForker"]
    Facade -->|只接纳| Admission["TurnAdmission"]
    Facade -->|执行、重试、续跑| Running["TurnRunner、TurnRetrier、TurnResumer"]
    Running --> Admission
    Running --> Bounded["BoundedTurnRun"]
    Bounded --> Driver["TurnDriver、ModelStepOpener"]
    Driver --> Steps
    Running --> Auto["AutomaticApprovals"]
    Auto --> Replies["ApprovalReplies"]
    Facade -->|取消| Canceller["TurnCanceller"]
    Facade -->|Steering与提问回答| Inputs["TurnInputs"]
    Facade -->|审批答复| Replies
    Facade -->|公共边界检查| Boundary["PublicBoundary"]
```

协作者的构造参数只有`KernelServices`、`RuntimeState`（需要调度状态时）和它直接调用的其他协作者，`AutomaticApprovals`
另有宿主应答器；没有协作者持有`AgentRuntime`。`KernelServices`的`thread_lock`、`active_token`、`emit_delta`三个回调绑定到`RuntimeState`的
方法，因此只需要这三项的步骤协作者不必认识`RuntimeState`。

## 5. 接口设计

构造函数：

```python
# 之前：端口与开关都是关键字
AgentRuntime(store, provider, scoped_tools=tools, enable_planning=True, completion_guard="full")

# 之后：端口照旧，开关收进 options
AgentRuntime(
    store,
    provider,
    scoped_tools=tools,
    options=RuntimeOptions(planning_enabled=True, completion_guard="full"),
)
```

| 旧关键字 | `RuntimeOptions`字段 | 默认值 |
|---|---|---|
| `enable_questions` | `questions_enabled` | `False` |
| `enable_planning` | `planning_enabled` | `False` |
| `max_parallel_tools` | `max_parallel_tools` | `4` |
| `normalize_stringified_arguments` | `normalize_stringified_arguments` | `False` |
| `completion_guard` | `completion_guard` | `"off"` |
| `unknown_usage` | `unknown_usage` | `STOP_ON_UNKNOWN_USAGE` |
| `recover_truncated_replies` | `recover_truncated_replies` | `False` |
| `history_notes` | `history_notes` | `False` |
| `limits_notice` | `limits_notice` | `False` |
| `compaction_window` | `compaction_window` | `None` |

- `options=None`等同于`RuntimeOptions()`。旧关键字不再接受，传入时以未知参数失败。
- 校验仍在构造`AgentRuntime`时进行，顺序、错误码与说明不变：`validate_runtime_switches`（并行上限、提问开关、
  互斥与成对的端口）先于`validated_runtime_options`（计划、参数还原、完成守卫、截断恢复）。`completion_guard`
  仍接受布尔值并归一为模式名。
- 其余公共方法的签名、返回值与错误不变。`runtime.py`继续重新导出`SUMMARY_INSTRUCTIONS`、`RETRY_INSTRUCTIONS`
  与`ApprovalResponder`；`ApprovalResponder`的定义移到`agent/ports.py`。
- 产品Server：`server._runtime_options(startup, context)`组出选项，`_agent_runtime`以`options=`传入。

## 6. 数据结构与领域契约

| 类型 | 模块 | 内容 | 可变性 |
|---|---|---|---|
| `RuntimeOptions` | `agent/runtime_options.py` | 十个行为选项 | 冻结 |
| `RuntimeState` | `agent/runtime_state.py` | `open`、`locks`、`active`与增量订阅者 | 可变；只在创建Runtime的事件循环里读写 |
| `RuntimePorts` | `agent/runtime_assembly.py` | 构造函数收到的21个端口与回调 | 冻结；只在装配期间使用 |
| `RuntimeCollaborators` | `agent/runtime_assembly.py` | 一个Runtime实例的全部协作者 | 冻结 |
| `StepCollaborators` | `agent/step_collaborators.py` | 执行Turn各步骤的七个协作者 | 冻结 |
| `TurnExecutionCollaborators` | `agent/turn_running.py` | 三个执行入口共用的执行外壳、系统审批与取消 | 冻结 |

这些都是进程内对象，不进入事件、投影、协议或接口描述。Thread、Turn、Item与事件的合同不变。

## 7. 流程与数据流

装配（`assemble_runtime`，顺序与原构造函数一致）：校验端口组合与行为选项 → 建立`RuntimeState` → 登记宿主工具、
Trusted Action工具与内置工具并建立`KernelServices` → 建立协作者并互相接好。任何一步失败都抛出`KernelError`，
不留下半成品；装配不读写Session，也不启动Task。

执行一个新Turn：

```mermaid
sequenceDiagram
    participant C as 调用方
    participant F as AgentRuntime
    participant R as TurnRunner
    participant A as TurnAdmission
    participant B as BoundedTurnRun
    participant D as TurnDriver
    participant P as AutomaticApprovals
    C->>F: run_turn(thread_id, prompt, request_id)
    F->>R: run_turn(...)
    R->>R: 入站保护；登记取消令牌与当前Task（RuntimeState.active）
    R->>A: accept(...)
    A-->>R: Turn（新接纳，或已有的同请求Turn）
    R->>B: run(thread_id, turn_id, token)
    B->>D: drive(...)（在时间预算内）
    D-->>B: 终态或等待边界
    B-->>R: Turn
    R->>P: settle(...)（停在宿主可当场决定的审批时批准并续跑）
    P-->>R: Turn
    R->>R: 移除登记
    R-->>F: Turn
    F-->>C: Turn
```

`retry_turn`（`TurnRetrier`）与`resume_turn`（`TurnResumer`）走同一个执行外壳`BoundedTurnRun`。打开Runtime时
`RuntimeLifetime.open`取得宿主身份、初始化Session，再由`TurnRecovery`逐个恢复活跃Turn；关闭时
`RuntimeLifetime.close`先拒绝新调用，再在独立Task里取消并回收执行中的Turn。

## 8. 失败、恢复、取消与超时

规则都没有变化，只是位置变了：

- 时间预算与超时落账在`BoundedTurnRun.run`与`TurnFinisher.fail_for_time_budget`；
- 用户取消在`TurnCanceller.cancel`与`record_cancel`；调用方Task被收回时的落账在`TurnCanceller.cancel_task`，
  仍在独立Task中执行并以`asyncio.shield`等待；
- 重启恢复在`TurnRecovery`；关闭时的回收在`RuntimeLifetime._close_runtime`；
- `run_turn`与`retry_turn`在“同一请求已被接纳”时的处理原样保留，两者分别在`TurnRunner`与`TurnRetrier`里。

方法体原样搬移，只改接收者（例如`self._lock(...)`改为`self._state.lock(...)`，`self._fail_for_time_budget(...)`
改为`self._finisher.fail_for_time_budget(...)`）；会抛错的表达式的求值顺序、锁的取放位置、`await`点都不变。

## 9. 持久化与事务

不涉及。事件的内容与顺序、每次提交包含哪些事件、期望序号的取法都不变；没有新增或修改存储。

## 10. 安全与信任边界

没有新增入口或权限。入站、出站与协议帧的保护检查仍在每个公共入口执行（`PublicBoundary`）；审批决定仍只经
`ApprovalReplies`落账，宿主应答器的系统决定仍经同一入口。`AgentRuntime._collaborators`是进程内的私有属性，
只供测试定位协作者，不是公共API，也不出现在SDK或协议里。

## 11. 可观测与错误分类

遥测区间名、属性与调用位置不变；故障注入点的名称不变（仍以`runtime.`开头）；错误码、错误说明与
`failure_category`的归类不变。构造时传入旧开关关键字会得到Python的未知参数错误，而不是`KernelError`。

## 12. 测试与验证

| 检查 | 结果 |
|---|---|
| `make quality`（`ruff`、`mypy`、可读性策略、注释检查、结构测试、以拆分前提交为基线的质量棘轮） | 通过 |
| `make documentation`、`make contracts` | 通过；接口描述不变 |
| `tests/governance` | 通过 |
| 全量功能测试 | 失败集合与拆分前逐条一致 |
| 调用点改写脚本第二次运行 | 改动文件数为0 |

测试的改动全部是机械的，断言不变：

- 构造调用：一次性脚本按语法树定位`AgentRuntime(...)`调用及两个原样转交关键字的测试辅助函数，把开关关键字
  移入`options=RuntimeOptions(...)`，共改写27个文件里的72处调用。另有3处不是直接调用、由人工按同一规则改写：
  一段作为字符串执行的脚本、一处以字典展开传参的调用、一处读取被截获的构造参数的断言辅助函数。
- 私有成员：12个测试文件里对门面私有成员的读写改到新位置，例如`runtime._lock(...)`改为
  `runtime._collaborators.state.lock(...)`，`runtime._active`改为`runtime._collaborators.state.active`；替换
  `asyncio`与`remaining_seconds`的测试改为替换`turn_bounded_run`模块里的同名对象。

## 13. 源码与测试映射

| 原`AgentRuntime`成员 | 现在的位置 | 主要测试 |
|---|---|---|
| `__aenter__`、`__aexit__`、`_close_runtime` | `RuntimeLifetime`（`agent/runtime_lifetime.py`） | `tests/agent/test_runtime.py` |
| `_recover`、`_recover_open_turn`、`_recover_waiting_approval` | `TurnRecovery`（`agent/turn_recovery.py`） | `tests/agent/test_crash_recovery.py`、`tests/agent/test_approval_crash_recovery.py` |
| `validate_public_input`、`validate_public_output`、`validate_public_frame` | `PublicBoundary`（`agent/public_boundary.py`） | `tests/agent/test_input_publication_runtime.py` |
| `create_thread`、`resume_thread`、`archive_thread`、`fork_thread`、`_load_existing_fork` | `ThreadLifecycle`、`ThreadForker`（`agent/thread_lifecycle.py`） | `tests/context/test_thread_lifecycle.py` |
| `_accept`、`accept_turn`、`accept_retry_turn` | `TurnAdmission`（`agent/turn_admission.py`） | `tests/agent/test_runtime.py`、`tests/agent/test_interactions.py` |
| `run_turn`、`retry_turn`、`resume_turn`、`_resume_turn` | `TurnRunner`、`TurnRetrier`、`TurnResumer`（`agent/turn_running.py`） | `tests/agent/test_runtime.py`、`tests/agent/test_interactions.py` |
| `_continue` | `BoundedTurnRun.run`（`agent/turn_bounded_run.py`） | `tests/agent/test_runtime.py`、`tests/agent/test_runtime_sampled_token_budget.py` |
| `_drive`、`_begin_model_step`、`_prepare_model_history`、`_reenter_after_overflow`、`_close_tool_less_step` | `TurnDriver`、`ModelStepOpener`（`agent/turn_drive.py`） | `tests/agent/test_runtime.py`、`tests/agent/test_tool_scheduling.py` |
| `cancel`、`_cancel`、`_record_cancel`、`_cancel_task`、`_settle_cancel_task` | `TurnCanceller`（`agent/turn_cancellation.py`） | `tests/agent/test_runtime.py`、`tests/agent/test_approvals.py` |
| `steer_turn`、`reply_question` | `TurnInputs`（`agent/turn_inputs.py`） | `tests/agent/test_interactions.py` |
| `reply_approval`、`_reply_approval` | `ApprovalReplies`（`agent/approval_replies.py`） | `tests/agent/test_approvals.py`、`tests/agent/test_approval_crash_recovery.py` |
| `_settle_automatic_approvals`、`_auto_approve` | `AutomaticApprovals`（`agent/automatic_approvals.py`） | `tests/product_config/test_native_sandbox_profile.py` |
| `_lock`、`_locks`、`_active`、`_open`、`_ensure_open`、`_active_token`、`_require_thread_lock`、`subscribe_deltas`、`_emit_delta` | `RuntimeState`（`agent/runtime_state.py`） | `tests/agent/test_runtime_thread_lock.py` |
| 构造函数里的校验与装配 | `assemble_runtime`（`agent/runtime_assembly.py`）、`validated_runtime_options`（`agent/runtime_options.py`） | `tests/agent/test_tool_scheduling.py`、`tests/agent/test_completion_guard.py`、`tests/agent/test_planning_tool.py` |
| 产品Server的开关取值 | `server._runtime_options`（`product_config/server.py`） | `tests/product_config/test_server_and_cli.py` |

可读性策略（`governance/readability-policy-v1.json`）：删除`runtime.py`的文件超限批准与`AgentRuntime.__init__`的
函数超限批准，`AgentRuntime`的类超限批准由1074降到194；`scripts/readability_report.py`的高风险入口清单登记了
四个入口的新位置。

## 14. 部署、兼容与回退

- 安装包内多出15个内核模块；命令行、协议、SDK与持久数据不受影响，升级不需要任何迁移。
- 直接构造`AgentRuntime`并传入旧开关关键字的外部代码需要改用`options=RuntimeOptions(...)`；直接读写
  `AgentRuntime`私有成员的外部代码会失效。
- 回退：撤销本次提交即可，没有数据层面的影响。

## 15. 风险与取舍

- **搬移时改了行为。** 方法体由脚本从拆分前的源码生成、只替换接收者，再由全量功能测试的失败集合逐条对比
  兜底；`run_turn`与`retry_turn`宁可保留为两个相似的方法，也不合并成一个带分支的方法。
- **模块变多。** 一个2348行的文件换成了16个文件。换来的是每个文件只讲一段生命周期，门面是这些文件的目录；
  装配模块`runtime_assembly.py`列出了全部协作者与它们的接线。
- **门面仍超过类的行数上限。** `AgentRuntime`有194代码行（21个方法的签名加22个参数的构造函数），批准值降到
  194而没有删除。继续缩小要把端口也收进一个对象，那是公共API变化，留给以后单独决策。
- **测试经私有属性定位协作者。** `runtime._collaborators`让原先直接读门面私有属性的测试继续工作；它们依赖的
  仍是内部结构，协作者再调整时这些测试要跟着改。
