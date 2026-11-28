---
doc_type: change-design
status: current
version: 1
code_revision: 065be21b319a9349d833b175570354bc95ce2ea9
owners:
  - core
modules:
  - agent
  - product_config
related_adrs:
  - docs/adr/0180-unattended-runs-tell-the-model-their-limits-at-the-start.md
  - docs/adr/0132-append-only-requests-and-token-calibrated-compaction.md
  - docs/adr/0173-public-user-messages-say-whether-harnessix-sent-them.md
related_tests:
  - tests/agent/test_request_notes.py
  - tests/agent/test_host_notice_identity.py
  - tests/product_config/test_server_and_cli.py
supersedes: []
---

# 无人值守运行在开头告诉模型它的上限

## 1. 文档摘要

`harnessix exec`的每个Turn在首个模型请求之前多一条宿主说明：时限、模型调用上限，以及到上限会立即中止、按失败结束、
没有最终答复。预算关口说明（一半、四分之一、最后）在无人值守运行里对所有Provider落为历史；最后一个关口写明后果。
只提醒，不替模型收尾。决策见[ADR 0180](../adr/0180-unattended-runs-tell-the-model-their-limits-at-the-start.md)。

## 2. 需求背景

- 2026-11-28 NL2RepoBench逐题分析：跑满2小时的19题都收到了最后一条关口说明，17题仍继续做到被中止；模型在预算过半
  之前不知道有时限。
- 没有稳定前缀的Provider（云端）上，产品路径的模型收不到任何预算或时间信息（ADR 0132第1.1节记录的既有缺陷）。
- 负责人2026-11-28批准“无人值守模式增加时间提醒”；自动收尾未批准。

## 3. 设计目标与非目标

- 目标：无人值守运行的模型从第一步起知道上限与后果；每种Provider都能收到关口说明；请求仍只在末尾追加。
- 非目标：自动收尾、收走工具或任何强制停止；改变预算准入、关口阈值或交互（终端界面）行为；改变`ModelRequest`合同。

## 4. 总体架构

| 层 | 变化 |
|---|---|
| Agent（`agent/request_notes.py`） | `limits_note`、`limits_note_item_id`；`request_note_events(..., limits=...)`在Turn开头写上限说明；`append_request_notes`按两个开关判断到期的说明；最后一个关口的措辞 |
| Agent（`agent/runtime.py`） | 构造参数`limits_notice`（两行） |
| Agent（`agent/host_notice_identity.py`） | 登记上限说明的身份 |
| 产品（`product_config/server.py`） | `--unattended`启动时`AgentRuntime(limits_notice=True)` |

## 5. 接口设计与数据结构

- `AgentRuntime(limits_notice: bool = False)`。
- 上限说明是已完成的`user_message` Item，身份`uuid5(turn_id, "harnessix.request-notes/v1:limits")`，正文见ADR 0180。
- 不新增事件类型、公开字段或配置项；`ModelRequest`与Provider映射不变。

## 6. 流程与数据流

1. `exec`以`--unattended`启动Server，Server构造Runtime时传入`limits_notice=True`。
2. 每步准备模型历史之前，`append_request_notes`判断到期的说明：
   - Turn还没有发起过模型请求且没有上限说明：写上限说明；
   - 预算跨过关口：写关口说明（没有开启`history_notes`时也写）；
   - 目录说明只在开启`history_notes`时落为历史，否则仍由Provider映射逐请求附加。
3. 说明写在本步`ModelHistoryPrepared`之前，属于本步消费的历史；之后一直留在历史里。

## 7. 失败、恢复、取消与超时

- 判定先用调用方手里的Turn快照，有到期的说明时在线程CAS内重读重判后追加；Turn已离开准备阶段（如正在取消）时不写。
- 上限说明已写入、首个请求还没发出时崩溃：恢复重入按身份发现已存在，不重复。
- 中途才开启（升级后续跑的Turn，`model_steps > 0`）不补发上限说明；关口说明照常。
- 到时限的处理不变：Turn以`time_budget_exceeded`结束。

## 8. 持久化与数据流程

说明是普通的`ItemStarted`/`ItemFinished`事件（Event v19起允许准备阶段的用户消息），历史哈希、Reducer重放与增量校验按
既有规则覆盖。压缩固定保留当前Turn的全部用户消息，说明不会被摘要掉。

## 9. 安全与信任边界

正文只含本Turn预算里的数字与固定措辞，不含工作区、配置或环境信息。说明不授予任何权限，不改变可执行集合与审批。

## 10. 可观测与错误分类

公开事件与导出里上限说明的`origin`为`harnessix`（ADR 0173）；终端界面按身份隐藏；`exec`的过程文本不显示用户消息，
JSON摘要不变。不新增错误码。

## 11. 部署、兼容与回退

- 旧会话不受影响：身份规则只增加一条，旧Turn里没有这条说明。
- 回退：产品Server不传`limits_notice`即回到此前的行为；已写入的说明留在历史里，不影响重放。
- 三个平台行为相同。

## 12. 限制与风险

- 从第一步起改变模型的做法，可能更早收手；没有对照实验，效果由正式评测度量。
- 只提醒的收效可能有限（17/19的数据）；强制收尾等待负责人决定。
- 云端无人值守运行每个Turn至多多出四条说明，每条不到100个Token。

## 13. 验证

见ADR 0180“验证”。新增用例在`065be21b`上因没有`limits_notice`而失败，本分支通过；`tests/agent`、`tests/models`、
`tests/protocol`、`tests/app_server`、`tests/product_config`、`tests/product_ui`、`tests/context`与`tests/test_exec_cli.py`回归通过。

## 14. 源码与测试映射

| 源码 | 测试 |
|---|---|
| [`agent/request_notes.py`](../../src/harnessix/agent/request_notes.py) | `tests/agent/test_request_notes.py` |
| [`agent/host_notice_identity.py`](../../src/harnessix/agent/host_notice_identity.py) | `tests/agent/test_host_notice_identity.py` |
| [`agent/runtime.py`](../../src/harnessix/agent/runtime.py) | `tests/agent/test_request_notes.py` |
| [`product_config/server.py`](../../src/harnessix/product_config/server.py) | `tests/product_config/test_server_and_cli.py` |
