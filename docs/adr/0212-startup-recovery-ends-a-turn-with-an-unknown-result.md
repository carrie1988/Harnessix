---
doc_type: adr
status: reviewing
version: 1
code_revision: ade635f5815029878e75e614c2d6a457515de47e
owners: [core]
modules: [agent, product_ui]
related_adrs:
  - docs/adr/0010-session-store-and-recovery.md
  - docs/adr/0012-durable-approval-checkpoint.md
  - docs/adr/0207-tools-enter-the-kernel-through-one-gateway.md
  - docs/adr/0210-skill-tools-run-in-the-direct-tier.md
related_tests:
  - tests/agent/test_trusted_action_runtime.py
  - tests/product_runtime/test_product_rollback_sdk.py
supersedes: []
---

# ADR 0212 启动恢复遇到未知结果时结束那一轮，不让启动失败

- 状态：评审中
- 日期：2026-12-08

## 背景

- 内核的规则是“工具结果未知，禁止继续模型循环”：运行中记下一条`unknown`结果后，执行器以`uncertain_effect`
  停止调度（`tool_execution._require_continuable_result`），`BoundedTurnRun`把这轮交给终结器，以`interrupted`
  （`uncertain_effect`）结束。模型不会接着一个说不清的效果往下做，用户按界面说明自己核对。
- 启动恢复走的是另一条路。Turn停在归Trusted Action网关所有的执行边界时，`TurnRecovery`交给协调器续跑
  （`resume_trusted_action`）；续跑对账得不出结论、记下`unknown`后抛出同一个`uncertain_effect`，而启动恢复
  的异常按设计使启动失败。ADR 0210“验证”第5点把这称为“恢复结果未定时启动失败一次”，留作待定事项。
- 2026-12-08在真实TUI里复现（批准一条`sleep 45`命令，执行中强杀进程，再打开）：
  - 第一次打开：对话区是空的，状态栏是“连接中断，按 Ctrl+R 重新连接 · App Server已退出：工具结果未知，禁止
    继续模型循环（uncertain_effect）（server_closed）”，F1说明是“Agent连接不可用：stdio服务关闭、握手失败或
    响应不符合公共协议”。原因说错了，显示的还是内核原文；恢复逐个Thread进行，这次启动里工作区的其他会话也
    都打不开。
  - 按Ctrl+R：结果已记入会话，Turn停在`executing_tools`、没有待执行调用。`result_resume_safe`把带`trusted_action`
    效果的结果都算作“已有终态结果”，`unknown`也不例外；App Server于是续跑这轮，模型拿着未知结果又被调用了一次
    （多花约7千Token），回答之后终结器才按规则改为`interrupted`。这与运行中的规则不一致。
- 同样的状态还有一个来源：运行中记下`unknown`结果之后、终结之前进程退出（`runtime.after_tool_result`之后）。
  这时Turn停在`executing_tools`，可能还有同一步没执行的调用；重开后要么续跑这些调用，要么续跑模型。
- 2026-12-08用户决定：重开照常打开，在对话里标出结果不确定、提示用户核对（“都按推荐”）。

## 候选方案

1. **保持现状。** 不采纳：第一次打开看起来像连接故障，所有会话都打不开，第二次打开还会多调用一次模型。
2. **启动照旧失败，只改界面说明。** 不采纳：要改的是界面对一类内核错误的解释，同一工作区的其他会话仍打不开，
   第二次打开的模型调用也还在。
3. **恢复按运行中的同一规则结束这一轮（本决策）。**

## 决策

1. `TurnRecovery._recover_open_turn`新增规则5：Turn停在`executing_tools`、里面已有结果为`unknown`的Tool Result时，交给终结器
   （`_finish_uncertain`），失败与运行中停止模型循环时相同；终结器按修正规则2定为`interrupted`
   （`uncertain_effect`，“存在未知效果，禁止自动重放”）。不再执行其余调用，也不再调用模型。运行中只在
   `executing_tools`遇到未知结果时停止，其他状态（例如`cancelling`）照旧按最后一条规则中断，终态相同。
2. 规则6（原规则5）续跑Trusted Action时抛出`uncertain_effect`的，同样按规则5终结，启动照常继续。其他错误码
   照旧使启动失败：它们说明恢复本身没做完，不能假装这一轮已经结束。
3. `runtime_recovery.result_resume_safe`先检查Turn里有没有`unknown`结果（新的`has_unknown_result`），有就不算
   安全的续跑边界：启动恢复按上面两条终结，显式续跑以`turn_not_resumable`拒绝。`turn_finish`的修正规则2改用
   同一个`has_unknown_result`，不再各写一份。
4. 界面不改：这一轮在对话区显示为“已中断”，那次调用显示“结果无法确认……请自己核对它的效果”，F1是已有的
   “操作结果无法确认”条目（修改文件或运行命令的看工作区改动，调用MCP工具的到对应服务确认）。

## 后果

1. **第一次打开就能用。** 用户看到会话和那次说不清的操作，按已有说明核对后发下一条消息继续；同一工作区的其他
   会话照常打开。不再需要Ctrl+R或第二次启动。
2. **不再多调用一次模型。** 带未知结果的Turn在恢复时就结束，App Server没有可续跑的Turn。
3. **同一步剩下的调用不再执行。** 记下未知结果之后、终结之前进程退出时，同一步还没执行的调用由终结器按已有
   规则补记（写调用交专用核对，核对不出记为`unknown`；只读调用记为`failed`，不补执行），与运行中一致。
4. **从b65升级。** b65上已经“启动失败一次”、停在`executing_tools`且带`unknown`结果的Turn，新版本打开时按规则5
   结束，不再续跑模型。
5. **显式续跑。** 宿主对这样的Turn调用`resume_turn`时以`turn_not_resumable`拒绝；此前会续跑模型。产品里这种Turn
   在恢复时已经结束，碰不到这条路径。
6. **不变的部分。** 是否执行、是否重放、对账规则、未知结果的记录方式都不变；激活压缩窗口、同步审批、终结本身
   失败等其他恢复错误照旧使启动失败。

## 验证

1. `tests/agent/test_trusted_action_runtime.py`：
   - `test_runtime_reopens_after_crash_inside_a_governed_read_that_needs_no_approval`：不需审批的受管读取执行中
     进程退出；第一次重开即成功，该轮`interrupted`（`uncertain_effect`），结果来源`recovery`，没有模型请求，之后
     同一会话的新一轮正常完成。修改前第一次重开以`uncertain_effect`失败。
   - `test_runtime_opens_after_crash_inside_an_approved_write_whose_effect_stays_unknown`：审批后的写调用执行中
     进程退出、对账结果`unknown`，就是TUI复现的情形；重开成功、该轮中断、没有模型请求。修改前重开失败。
   - `test_runtime_does_not_continue_a_turn_that_crashed_right_after_an_unknown_result`：同一步两次受管读取，第一次
     结果`unknown`、记下之后进程退出；重开不执行第二次、不调用模型，该轮中断。修改前重开去执行第二次调用。
2. `tests/product_runtime/test_product_rollback_sdk.py::test_default_product_hard_exit_reconciles_without_replaying_members[member_recorded:0]`：
   回滚的逆向事务执行中进程硬退出、结果说不清，真实产品重开照常完成，该轮`interrupted`（`uncertain_effect`），
   没有模型请求，工作区文件不变。此前这个测试断言启动以`uncertain_effect`失败。
3. 真实TUI（macOS，qwen3.8-flash）：复现背景里的步骤，修改后第一次打开即显示会话与“已中断”，F1为“操作结果
   无法确认”，本轮Token停在强杀前的6,538（修改前按`Ctrl+R`后增到13,558），退出码0
   （见`docs/changes/startup-recovery-and-oversized-results.md`第12节）。
