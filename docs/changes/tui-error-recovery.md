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

终端界面里有几种出错之后无法继续的状态，用户只能退出重开。本次修复三处：

- 打开会话失败之后的卡住：连接停在`HYDRATING`，之后每个操作都被拒绝。现在遇到非连接类错误时，连接回到就绪状态，
  可以换一个会话或新建会话；
- 启动失败后界面提示按Ctrl+R重连，按下却必然失败。现在重连按启动的规则再试一次；
- F1一直显示第一次操作出错时的帮助。现在F1说明屏幕上当前的错误。

## 2. 需求背景

重构会话补全文档时读代码发现，发版会话在0.10.0b63的代码上用控制器加进程内服务端复现：

| 步骤 | 0.10.0b63 | 修复后 |
|---|---|---|
| 选中一个历史被服务端拒绝的会话（`public_output_limit`，单个事件仍超限） | 报错 | 报错（不变） |
| 之后选中另一个会话、按Ctrl+N新建 | 都报`connection_not_ready`；控制器显示就绪，没有Ctrl+R | 正常完成 |
| 启动时连接失败（`connection_start_failed`），按界面提示的Ctrl+R | 报`controller_not_ready` | 重新连接，打开上次选中的会话 |
| 操作出错后换到能打开的会话，状态栏已无错误，按F1 | 仍显示那条错误的帮助（`public_output_limit`落到“产品内部错误”） | 显示使用说明 |

## 3. 设计目标与非目标

- 目标：会话打不开、启动失败都不再让整个界面不可用；F1说明的是屏幕上的错误。
- 非目标：
  - 不改变哪些错误算连接类错误（`_CONNECTION_FAILURES`），也不改错误码、事件与Schema；
  - 不让打不开的会话变得能打开：单个事件仍超限时如实报错（0.10.0b12的边界）。

## 4. 总体架构

- `product_ui/session.py`的`RecoverableAgentSession.hydrate_thread`：控制器原本就按Session的连接阶段决定显示“就绪”还是
  “连接中断”，所以界面随之恢复。
- `product_ui/controller.py`的`ProductController`与`product_ui/thread_selection.py`：启动的连接、列举与选择抽成
  `_open_threads`，启动、启动失败后的重连与平时的重连共用。平时的重连此前按控制器状态里的选择恢复，现在按客户端状态里
  保存的选择恢复；后者在会话打开成功时写入，两者相同。
- `product_ui/main_view.py`与`product_ui/app.py`：屏幕上正显示的操作错误码改由`ProductMainView.error_code`记录，
  `ProductApp`去掉自己的`_last_error_code`，按F1时读主视图的值。

## 5. 接口设计与数据结构

`hydrate_thread`失败时，先把连接视为本代际的`READY`，再交给`_connection_after_error`：连接类SDK错误与Product UI
自身的投影错误（`projection_replay_stalled`等）进入`BROKEN`，其他SDK错误保持`READY`。公开接口不变。

`ProductController`新增私有字段`_unstarted: StartRequest | None`：启动失败时记下请求，`_open`成功时清空。
`thread_selection._open_threads(session, resume_thread_id)`返回连接代际、Thread列表、选择与投影。
`ProductMainView.error_code`的生命周期与状态栏上的错误行一致：`show_error`写入，`render_state`重画状态栏时清除。

## 6. 流程与数据流

`READY → HYDRATING`后：成功时回到`READY`（不变）；连接类错误或投影错误进入`BROKEN`（不变）；其他SDK错误回到
`READY`（此前停在`HYDRATING`）。已有的会话投影与持久游标不被改动。

启动：`start`调用`_open`；失败时发布`BROKEN`、记下请求、启动Actor，再抛出错误。Actor里`_unstarted`不为空时，
`ReconnectIntent`再调用`_open`，其他Intent报`controller_not_ready`；失败的Intent不会把阶段改成`READY`。

## 7. 失败、恢复、取消与超时

- 非SDK异常（产品代码缺陷）在Hydrate中抛出时仍停在`HYDRATING`，与此前相同，本次不处理。
- 取消发生在Hydrate中途时同上。
- 启动失败后连续按Ctrl+R：每次都按同一请求重试，直到成功；显式`--resume`指向的会话不存在时每次都报
  `controller_thread_missing`，与启动时相同。
- 操作出错后状态栏很快重画（例如任务运行中持续有新进展）时，错误行与F1里的这条错误同时消失；控制器为同一错误
  发布的通知仍在状态栏上，F1按通知说明。

## 8. 持久化与数据流程

不涉及：客户端状态文件的格式与写入时机不变。

## 9. 安全与信任边界

不涉及。

## 10. 可观测与错误分类

错误码不变。控制器照旧把这次错误作为通知显示在状态栏。

## 11. 部署、兼容与回退

不需要迁移。回退：`hydrate_thread`的错误分支恢复为直接映射当前连接；`start`失败时不启动Actor；错误码回到`ProductApp`里、不随状态栏清除。

## 12. 限制与风险

三个平台相同：改动是平台无关的异步状态机，Windows没有单独的代码路径。

## 13. 验证

- `tests/product_ui/test_tui_recovery.py::test_a_session_that_cannot_be_opened_leaves_the_ui_usable`：控制器、Session与
  进程内服务端，注入`public_output_limit`；修复前在第一个断言（连接阶段为`HYDRATING`）失败，修复后通过。
- `tests/product_ui/test_recoverable_session.py::test_a_single_event_that_is_still_rejected_is_reported_as_before`：
  此前断言“不是READY”（记录的是卡住的状态），改为断言回到`READY`。
- `test_reconnect_after_a_failed_start_opens_the_saved_session`、`test_only_reconnect_is_accepted_before_the_first_successful_start`、
  `test_ctrl_r_in_the_real_app_recovers_from_a_failed_start`（Textual真实界面按Ctrl+R）：修复前分别报`controller_not_ready`、
  等待`READY`超时，修复后通过。
- `test_f1_explains_the_error_on_screen_not_an_old_one`（Textual真实界面按F1）：修复前换到正常会话后F1仍显示
  “产品内部错误”，修复后显示使用说明；出错后立即按F1仍显示这条错误的帮助。

## 14. 源码与测试映射

| 内容 | 源码 | 测试 |
|---|---|---|
| 会话打不开后连接回到就绪 | `src/harnessix/product_ui/session.py` | `tests/product_ui/test_tui_recovery.py`、`tests/product_ui/test_recoverable_session.py` |
| 启动失败后Ctrl+R重连 | `src/harnessix/product_ui/controller.py`、`src/harnessix/product_ui/thread_selection.py` | `tests/product_ui/test_tui_recovery.py` |
| F1说明屏幕上的错误 | `src/harnessix/product_ui/main_view.py`、`src/harnessix/product_ui/app.py` | `tests/product_ui/test_tui_recovery.py` |
