---
doc_type: change-design
status: reviewing
version: 1
code_revision: ade635f5815029878e75e614c2d6a457515de47e
owners:
  - core
modules:
  - agent
  - skills
  - trusted_actions
  - product_ui
related_adrs:
  - docs/adr/0212-startup-recovery-ends-a-turn-with-an-unknown-result.md
  - docs/adr/0213-an-oversized-read-result-fails-only-that-call.md
  - docs/adr/0210-skill-tools-run-in-the-direct-tier.md
  - docs/adr/0174-a-protection-check-that-cannot-finish-fails-only-that-call.md
related_tests:
  - tests/agent/test_trusted_action_runtime.py
  - tests/agent/test_oversized_read_result.py
  - tests/product_runtime/test_product_skill_tools.py
  - tests/product_runtime/test_product_rollback_sdk.py
  - tests/skills/test_agent_tools.py
  - tests/product_ui/test_tool_summary.py
supersedes: []
---

# Skill直接层的三项后续：未知结果的启动恢复、过大的只读结果、Skill通用失败说明

## 1. 文档摘要

- **启动恢复（ADR 0212）。** 重开时遇到结果为`unknown`的调用（续跑记下的，或进程在记下之后、终结之前退出留下的），
  按运行中的同一规则以`interrupted`（`uncertain_effect`）结束那一轮，启动照常完成；有未知结果的Turn不再续跑。
  此前这次启动失败，界面显示成“连接中断”，再次打开后模型还会拿着未知结果被调用一次。
- **过大的只读结果（ADR 0213）。** 不带效果的只读调用结果超过单个工具结果上限时，只让这一次调用失败，告诉模型
  缩小请求或不用它继续；此前整轮失败。起因是正文大于上限的Skill。
- **Skill通用失败说明（ADR 0210第2版）。** 没有专门说明的Skill读取失败不再给模型“请查询审计记录”这句，对话区
  显示“读取 Skill 没有成功”。

## 2. 需求背景

- ADR 0210合入后留下三个待定事项（ADR 0210“后果”第3、6点与“验证”第5点），2026-12-08用户决定都按推荐处理。
- 第1项先在真实TUI里复现确认用户看到的情况（见第12节），再决定改法。

## 3. 设计目标与非目标

目标：

- 重开不因一次说不清的操作而失败，用户第一次打开就能看到会话与“结果无法确认、请核对”的说明。
- 恢复与运行中对未知结果的处理一致：不续跑剩下的调用，不续跑模型。
- 只读结果过大只影响那一次调用；规则与ADR 0174相同，放在内核，不在各工具里各写一份。

非目标：

- 不改对账规则、未知结果的记录方式与界面已有的“结果无法确认”说明。
- 不做Skill正文分页读取；不改Skill正文与资源的大小上限。
- 不改受管层自己的通用失败说明文字。

## 4. 总体架构

```mermaid
flowchart TD
    Open[RuntimeLifetime.open] --> Recover[TurnRecovery._recover_open_turn]
    Recover -->|规则1至4| Keep[保留或按预算终结]
    Recover -->|规则5：已有unknown结果| Finish[TurnFinisher.finish → interrupted/uncertain_effect]
    Recover -->|规则6：续跑Trusted Action| Resume[resume_trusted_action]
    Resume -->|抛出uncertain_effect| Finish
    Exec[ToolCallExecutor._execute_and_validate] --> Fit[fit_tool_result]
    Fit -->|只读且不带效果、超过上限| Failed[failed / tool_output_too_large]
    Fit -->|其余| Validate[validate_tool_result]
```

## 5. 接口设计

| 接口 | 位置 | 说明 |
|---|---|---|
| `has_unknown_result(turn)` | `agent.runtime_recovery` | Turn里有没有`unknown`结果；`result_resume_safe`与`turn_finish`共用 |
| `result_resume_safe(turn)` | 同上 | 有未知结果时为False（此前带Trusted Action效果的`unknown`也算安全） |
| `TurnRecovery._finish_uncertain(thread, turn)` | `agent.turn_recovery` | 以运行中停止模型循环时的同一失败交给终结器 |
| `fit_tool_result(result, call, max_chars)` | `agent.tool_result_protection` | 不带效果的只读结果超限时换成失败结果，其余同`validate_tool_result` |
| `OVERSIZED_RESULT_FEEDBACK` | 同上 | 写给模型的英文说明，`{limit}`为本Turn上限 |
| `_GENERIC_FAILURE_MESSAGE` | `skills.agent_tools` | Skill直接层的通用失败说明（私有） |
| `_GENERIC_FAILURE_MESSAGE` | `trusted_actions.agent_gateway_output` | 原公开的`GENERIC_FAILURE_MESSAGE`改回私有，文字不变 |
| `_SKILL_FALLBACK` | `product_ui.tool_summary` | 没有专门原因的Skill失败在对话区的中文原因 |

## 6. 数据结构与领域契约

- 不新增持久格式，不改已有格式。
- 新的失败结果沿用`ToolResultContent`：`outcome`为`failed`，错误码`tool_output_too_large`（已有的码），说明为
  `OVERSIZED_RESULT_FEEDBACK`。
- 恢复时终结的Turn与运行中遇到未知结果时相同：`interrupted`，失败`uncertain_effect`（“存在未知效果，禁止自动重放”）。

## 7. 流程与数据流

启动恢复（`_recover_open_turn`）：

1. 规则1至4不变（压缩窗口、`accepted`、`waiting_input`、安全的续跑边界）。`result_resume_safe`遇到未知结果返回False。
2. 规则5：Turn在`executing_tools`且`has_unknown_result(turn)`为真时`_finish_uncertain`，返回已终结的Turn。
3. 规则6：交给`resume_trusted_action`；捕获`KernelError`，错误码是`uncertain_effect`时`_finish_uncertain`，其他错误
   照旧抛出。
4. 规则7、8不变（等待审批、其余中断）。

工具结果（`_execute_and_validate`）：普通结果经`fit_tool_result`；带Artifact正文的结果的预览仍经
`validate_tool_result`。之后的记录、公开保护与并行规则不变。

## 8. 失败、恢复、取消与超时

- 终结本身失败时启动仍失败（与此前相同），Turn停在失败前已提交的状态，下次打开再试。
- 记下未知结果之后、终结之前进程再次退出：下次打开命中规则5，结果相同。
- 替代结果放不下（上限小于说明长度）时提交前的核对以`tool_output_too_large`失败关闭，整轮失败，与此前相同。

## 9. 持久化与事务

- 恢复路径的终结经`TurnFinisher.finish`，与其他终结在同一事务里补齐缺失结果并提交终态。
- 过大结果的替代结果作为普通Tool Result提交，正文不进Session、不进Artifact。

## 10. 安全与信任边界

- 不执行、不重放任何调用；同一步剩下的写调用只经专用核对补记。
- 只读结果的正文超限时不交给模型、不持久化；带效果的结果照旧失败关闭，不会因为替换而丢掉效果事实。

## 11. 可观测与错误分类

- 恢复终结的Turn在`recovery`遥测区间里以`interrupted`与`uncertain_effect`结束。
- 过大结果那次调用的`tool`区间以`failed`、`tool_output_too_large`结束。
- 错误码集合不变。

## 12. 测试与验证

自动测试：

- `tests/agent/test_trusted_action_runtime.py`：三个重开测试（不需审批的受管读取中断、审批后的写调用中断且对账为
  `unknown`、记下未知结果后中断），都在`main`上失败。
- `tests/product_runtime/test_product_rollback_sdk.py::test_default_product_hard_exit_reconciles_without_replaying_members[member_recorded:0]`：
  断言改为重开照常完成、该轮中断、没有模型请求、文件不变（此前断言启动失败）。
- `tests/agent/test_oversized_read_result.py`：同一步大小两个读取、带效果的结果照旧抛错、说明放不下时失败关闭。
- `tests/product_runtime/test_product_skill_tools.py::test_a_skill_larger_than_one_tool_result_fails_only_that_load`：真实
  产品启动，约10万字符的Skill只让那次加载失败；在`main`上整轮以`tool_output_too_large`失败。
- `tests/skills/test_agent_tools.py`、`tests/product_ui/test_tool_summary.py`：新的通用说明与界面原因。

真实TUI复现（macOS，qwen3.8-flash，tmux，`kill -9`产品进程，脚本在`build/f1`，不入库）：

- 修改前：批准`sleep 45 && echo done`，执行中强杀；第一次打开对话区为空，状态栏“连接中断……工具结果未知，禁止继续
  模型循环（uncertain_effect）（server_closed）”，F1为“Agent连接不可用”；按`Ctrl+R`后会话出现，模型被再调用一次
  （本轮Token从6,378增到13,558）后才显示“已中断”。
- 修改后（同一步骤）：第一次打开即显示会话，该轮“已中断”，那次命令“失败：结果无法确认……请自己核对它的效果”，
  F1为“操作结果无法确认”条目；本轮Token停在6,538，没有多出的模型调用；`Ctrl+Q`退出码0，再次打开相同。
- 过大的Skill（工作区`.harnessix/skills/house-style/SKILL.md`，正文100,300个字符）：要求先加载它再只读检查`a.py`。
  对话区“读取 Skill house-style → 失败：结果超过单次结果的上限，没有交给 Agent”，同一步读取`a.py`完成；模型告诉
  用户这个Skill太大读不到，按通用规则给出结论，本轮“已完成”，退出码0。
- 另见：强杀产品进程后，那条沙箱外命令的子进程（`sleep 45`）仍在运行。宿主被硬杀时收不回它，这正是结果记为
  “无法确认”的原因；属于已有的设计边界（`tests/processes/test_crash_boundary.py`），本轮不改。

## 13. 源码与测试映射

| 源码 | 变化 | 测试 |
|---|---|---|
| `agent/turn_recovery.py` | 规则5、规则6捕获`uncertain_effect`、`_finish_uncertain` | `tests/agent/test_trusted_action_runtime.py` |
| `agent/runtime_recovery.py` | `has_unknown_result`，`result_resume_safe`排除未知结果 | 同上 |
| `agent/turn_finish.py` | 修正规则2改用`has_unknown_result` | `tests/agent` |
| `agent/tool_result_protection.py` | `fit_tool_result`、`OVERSIZED_RESULT_FEEDBACK` | `tests/agent/test_oversized_read_result.py` |
| `agent/tool_execution.py` | 普通结果经`fit_tool_result` | 同上、`tests/product_runtime/test_product_skill_tools.py` |
| `skills/agent_tools.py` | 私有`_GENERIC_FAILURE_MESSAGE` | `tests/skills/test_agent_tools.py` |
| `trusted_actions/agent_gateway_output.py` | 通用说明改回私有 | `tests/trusted_actions` |
| `product_ui/tool_summary.py` | `tool_output_too_large`原因、`_SKILL_FALLBACK` | `tests/product_ui/test_tool_summary.py` |

## 14. 部署、兼容与回退

- 不需要迁移。b65上“启动失败一次”后留下的状态（`executing_tools`、带`unknown`结果）在新版本打开时按规则5结束。
- 回退到b65：新版本写下的状态里，这类Turn已经是终态，b65照常打开；过大结果的失败结果是普通失败结果，b65照常
  读取。

## 15. 风险与取舍

- 显式续跑带未知结果的Turn改为`turn_not_resumable`。产品里这种Turn在恢复时已经结束；其他宿主若依赖此前的续跑，
  需要改为发起新的一轮。
- 过大结果的规则对所有不带效果的只读工具生效，而不只是Skill。产品编码工具按默认上限控制了输出，一般碰不到；宿主
  把上限设小时，此前整轮失败，现在只那次调用失败。
