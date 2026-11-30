---
doc_type: change-design
status: current
version: 1
code_revision: b54f2975e21157f95702d9f97c5b9e9d4ed5a158
owners:
  - product
modules:
  - product_ui
related_adrs:
  - docs/adr/0078-product-shell-and-recoverable-client-state.md
related_tests:
  - tests/product_ui/test_tui_recovery.py
  - tests/product_ui/test_recoverable_session.py
supersedes: []
---

# 终端界面出错后仍可恢复

## 1. 文档摘要

终端界面里有几种出错之后无法继续的状态，用户只能退出重开。本次修复的是打开会话失败之后的卡住：连接停在
`HYDRATING`，之后每个操作都被拒绝。现在遇到非连接类错误时，连接回到就绪状态，可以换一个会话或新建会话。

## 2. 需求背景

重构会话补全文档时读代码发现，发版会话在0.10.0b63的代码上用控制器加进程内服务端复现：

| 步骤 | 0.10.0b63 | 修复后 |
|---|---|---|
| 选中一个历史被服务端拒绝的会话（`public_output_limit`，单个事件仍超限） | 报错 | 报错（不变） |
| 之后选中另一个会话、按Ctrl+N新建 | 都报`connection_not_ready`；控制器显示就绪，没有Ctrl+R | 正常完成 |

## 3. 设计目标与非目标

- 目标：会话打不开不再让整个界面不可用。
- 非目标：
  - 不改变哪些错误算连接类错误（`_CONNECTION_FAILURES`），也不改错误码、事件与Schema；
  - 不让打不开的会话变得能打开：单个事件仍超限时如实报错（0.10.0b12的边界）。

## 4. 总体架构

改动只在`product_ui/session.py`的`RecoverableAgentSession.hydrate_thread`。控制器与界面不变：控制器原本就按
Session的连接阶段决定显示“就绪”还是“连接中断”。

## 5. 接口设计与数据结构

`hydrate_thread`失败时，先把连接视为本代际的`READY`，再交给`_connection_after_error`：连接类SDK错误与Product UI
自身的投影错误（`projection_replay_stalled`等）进入`BROKEN`，其他SDK错误保持`READY`。公开接口不变。

## 6. 流程与数据流

`READY → HYDRATING`后：成功时回到`READY`（不变）；连接类错误或投影错误进入`BROKEN`（不变）；其他SDK错误回到
`READY`（此前停在`HYDRATING`）。已有的会话投影与持久游标不被改动。

## 7. 失败、恢复、取消与超时

- 非SDK异常（产品代码缺陷）在Hydrate中抛出时仍停在`HYDRATING`，与此前相同，本次不处理。
- 取消发生在Hydrate中途时同上。

## 8. 持久化与数据流程

不涉及：客户端状态文件的格式与写入时机不变。

## 9. 安全与信任边界

不涉及。

## 10. 可观测与错误分类

错误码不变。控制器照旧把这次错误作为通知显示在状态栏。

## 11. 部署、兼容与回退

不需要迁移。回退：`hydrate_thread`的错误分支恢复为直接映射当前连接。

## 12. 限制与风险

三个平台相同：改动是平台无关的异步状态机，Windows没有单独的代码路径。

## 13. 验证

- `tests/product_ui/test_tui_recovery.py::test_a_session_that_cannot_be_opened_leaves_the_ui_usable`：控制器、Session与
  进程内服务端，注入`public_output_limit`；修复前在第一个断言（连接阶段为`HYDRATING`）失败，修复后通过。
- `tests/product_ui/test_recoverable_session.py::test_a_single_event_that_is_still_rejected_is_reported_as_before`：
  此前断言“不是READY”（记录的是卡住的状态），改为断言回到`READY`。

## 14. 源码与测试映射

| 内容 | 源码 | 测试 |
|---|---|---|
| 会话打不开后连接回到就绪 | `src/harnessix/product_ui/session.py` | `tests/product_ui/test_tui_recovery.py`、`tests/product_ui/test_recoverable_session.py` |
