---
doc_type: adr
status: reviewing
version: 1
code_revision: 354327944082bff612ce36542fc4f466ae98c517
owners: [core]
modules: [agent, product_config, governance]
related_adrs:
  - docs/adr/0197-the-kernel-loses-the-managed-patch-ports-and-six-switches.md
  - docs/adr/0190-the-readability-gate-checks-the-policy-not-a-snapshot.md
  - docs/adr/0076-code-readability-and-structural-governance.md
related_tests:
  - tests/agent/test_runtime.py
  - tests/agent/test_interactions.py
  - tests/agent/test_crash_recovery.py
  - tests/agent/test_runtime_thread_lock.py
  - tests/product_config/test_server_and_cli.py
  - tests/governance/test_readability_policy.py
supersedes: []
---

# ADR 0202 内核门面只做委托：按生命周期拆出协作者，行为开关收进一个选项对象

- 状态：评审中
- 日期：2026-12-05

## 背景

- 2026-11-29的拆分把“执行一个模型步骤”用到的工作交给了协作者（请求组装、采样、工具执行、终结等），但
  `runtime.py`仍有2348行（代码行1228），`AgentRuntime`有47个方法、1074代码行；二者分别是可读性策略里批准值
  最大的文件与最大的类。Thread操作、Turn的接纳、执行、续跑、恢复、取消、审批与提问的答复、Runtime的打开与
  关闭都在这一个类里；要改其中一条路径，读者得先在整个类里分辨哪些方法与它有关。
- 构造函数有31个参数，其中10个是行为开关，和21个端口混在一起。宿主读构造调用时分不清“接了哪些外部依赖”与
  “选了哪些行为”；产品组合处在一个29行的调用里把端口和开关混着逐个传入。
- 调度状态（打开标志、Thread锁表、正在执行的Turn表、增量订阅者）是`AgentRuntime`的私有属性。只把方法搬出去
  而把状态留在原地，协作者就得回头读门面的私有成员——这正是上一轮删除的`...Host`协议的结构。

## 候选方案

1. **保留现状，继续批准超限。** 不采纳：内核是改动最频繁、出错代价最高的部分，却是最难读的一个类；批准值
   只会成为后续改动的上限而不会自己下降。
2. **按生命周期拆成协作者，调度状态移入显式的状态对象，门面只做委托（本决策）。**
3. **拆成Mixin，或让协作者持有`AgentRuntime`的引用。** 不采纳：Mixin共用同一个`self`，私有成员仍是隐式共享，
   类的总大小不变；持有门面引用等同于`...Host`协议，依赖方向又回到“协作者依赖门面”。
4. **行为开关：新增`options`参数，同时保留旧关键字。** 不采纳：同一个开关有两种写法，校验还要处理二者冲突；
   调用点全部在本仓库内，可以一次改完。

## 决策

1. `AgentRuntime`只保留公共方法的签名与合同说明。构造函数把端口收进`RuntimePorts`交给
   `runtime_assembly.assemble_runtime`，此后每个公共方法委托给一个协作者。只读查询`inspect_context`留在门面。
2. 调度状态归`RuntimeState`，它是唯一持有者；`KernelServices`的Thread锁、取消令牌与增量三个回调绑定到它的
   方法。协作者只经`KernelServices`、`RuntimeState`和构造时显式给出的其他协作者工作，不读取`AgentRuntime`的
   成员，也不新增列出门面成员的协议。
3. 装配集中在`assemble_runtime`，顺序与原构造函数一致：校验端口组合与行为选项 → 建立调度状态 → 登记工具并
   建立`KernelServices` → 建立协作者并互相接好。装配不读写Session，也不启动任何Task。
4. 协作者按生命周期划分，一个协作者对应一段生命周期或一类公共入口：

   | 协作者 | 负责的入口 |
   |---|---|
   | `RuntimeLifetime` | `async with`的进入与退出 |
   | `TurnRecovery` | 打开阶段恢复上次进程留下的活跃Turn |
   | `PublicBoundary` | `validate_public_input`、`validate_public_output`、`validate_public_frame` |
   | `ThreadLifecycle`、`ThreadForker` | `create_thread`、`resume_thread`、`archive_thread`；`fork_thread` |
   | `TurnAdmission` | `accept_turn`、`accept_retry_turn`，以及执行入口共用的接纳步骤 |
   | `TurnRunner`、`TurnRetrier`、`TurnResumer` | `run_turn`、`retry_turn`、`resume_turn` |
   | `BoundedTurnRun` | 在时间预算内执行Turn循环并把结局落为持久状态 |
   | `TurnDriver`、`ModelStepOpener` | Turn循环 |
   | `TurnCanceller` | `cancel`，以及调用方Task被收回时的取消落账 |
   | `TurnInputs` | `steer_turn`、`reply_question` |
   | `ApprovalReplies` | `reply_approval` |
   | `AutomaticApprovals` | 宿主应答器的系统审批 |

5. 十个行为开关收进一个冻结的`RuntimeOptions`，以`AgentRuntime(options=RuntimeOptions(...))`传入；端口仍是
   构造函数各自的参数。`enable_questions`、`enable_planning`改名为`questions_enabled`、`planning_enabled`，
   其余八个名称不变。默认值、校验顺序、错误码与错误说明不变。旧关键字删除，不保留兼容路径；仓库内的全部
   调用点由一次性脚本机械改写。
6. 产品Server在具名函数`server._runtime_options`一处组出选项，各开关的取值与此前相同。
7. 本决策不改变行为。方法体原样搬到新位置，只改接收者（例如`self._lock`改为`self._state.lock`）；事件顺序与
   内容、锁范围、asyncio任务与取消结构、故障注入点与遥测调用都不变。`run_turn`与`retry_turn`现有的差异原样
   保留，因此分成`TurnRunner`与`TurnRetrier`两个类，不合并成一个带分支的方法。
8. 测试里读写门面私有成员的位置机械改为新位置（经`runtime._collaborators`），断言不变。

## 后果

- `runtime.py`由2348行（代码行1228）降到655行（代码行230）；`AgentRuntime`由1074代码行、47个方法降到194
  代码行、21个方法；构造函数由31个参数降到22个，方法体由123代码行降到53代码行。
- 可读性策略只收紧：删除`runtime.py`的文件超限批准（1228）与`AgentRuntime.__init__`的函数超限批准（123），
  `AgentRuntime`的类超限批准由1074降到194。新增的类都不超过100代码行，新增的函数都不超过60代码行、决策
  复杂度不超过12，新增的文件都不超过600代码行。
- `AgentRuntime`仍超过100代码行的类上限：21个方法的签名加22个参数的构造函数本身就有194代码行。继续缩小
  需要改公共API（例如把端口也收进一个对象），不在本决策内。
- 直接构造`AgentRuntime`并传入旧开关关键字的外部代码会因未知参数失败，需要改用`options=RuntimeOptions(...)`。
- `runtime._collaborators`只供测试定位协作者，不是公共API。
- 高风险入口清单（可读性报告）的四个入口登记了新位置：`TurnAdmission.accept`、`TurnDriver.drive`、
  `TurnRecovery.recover`、`ApprovalReplies._reply_approval`。

## 验证

- `make quality`（`ruff`、`mypy`、可读性策略、注释检查、结构测试、质量棘轮）通过；棘轮以拆分前的提交为基线，
  没有规则比基线更宽。
- `make documentation`、`make contracts`通过；生成的接口描述不变。
- `tests/governance`通过。
- 全量功能测试的失败集合与拆分前逐条一致。
- 调用点改写脚本第二次运行的改动文件数为0。
