---
doc_type: change-design
status: current
version: 1
code_revision: 48af4ac4b53bd36936c56fe25202a2ad3ef0754a
owners:
  - product
modules:
  - product_ui
related_adrs: []
related_tests:
  - tests/test_exec_cli.py
  - tests/product_ui/test_workspace_in_use.py
  - tests/product_ui/test_data_cli.py
supersedes: []
---

# App Server启动失败时说明原因；工作区正被使用时在启动前说明

## 1. 文档摘要

- `harnessix exec`的JSON摘要在SDK错误（例如App Server启动即退出的`server_closed`）时写出`message`与
  `retryable`，与Turn失败时的`error`同形。此前只有错误码。
- 工作区的会话正被另一个Harnessix使用（服务端的状态宿主锁被占）时，`harnessix code`与`exec`在启动服务端
  之前说明原因和改法，不再进入“连接中断”或只报`server_closed`。第二个`code`窗口（界面的状态锁被占）
  得到同一段说明，不再是一行`client_state_busy`的JSON。

## 2. 需求背景

2026-12-07 macOS复测（main 1604f107）：

- `exec`遇到服务端启动失败时摘要只有`{"status":"error","error":{"code":"server_closed"}}`。SDK已把服务端
  写在stderr最后一行的公开错误转成“App Server已退出：<说明>（<错误码>）”，`exec_cli`写摘要时只取了错误码。
  终端界面不受影响：状态栏显示“错误码：说明”。
- 同一个工作区开着`harnessix code`时：
  - 再开一个`code`：打印`{"code": "client_state_busy", "message": "客户端状态正由另一实例使用", ...}`并退出。
  - 运行`exec`：摘要是`server_closed`和“产品状态已有活跃宿主”。
  - `exec`运行中打开`code`：界面显示“连接中断，按 Ctrl+R 重新连接”，F1建议重连，重连仍然失败。
- `data export`在Beta Issue #41里已改为启动前试锁并说明“先在那里按Ctrl+Q退出”，`code`与`exec`没有跟上。

负责人决定（2026-12-07）：`server_closed`看不出原因的问题发布前查清并修。工作区被占用的说明属于易用性问题，
按既定规则直接修。

## 3. 设计目标与非目标

- **目标：**
  - `exec`摘要里能看到服务端报告的原因。
  - 最常见的启动失败（同一个工作区开了两次）在三个入口给出同一种说明，写明怎么办。
- **非目标：**
  - 不改服务端的错误码与消息，不改SDK。
  - 不把占用检查放进启动预检：`doctor`常在另一个窗口开着时运行，不应因此报失败。
  - 不处理检查之后、服务端取锁之前锁才被占的竞争：那时仍由服务端拒绝，摘要与状态栏写出原因。

## 4. 总体架构

```mermaid
flowchart LR
    Code[product_ui.cli 打开界面] --> InUse[state_in_use 试取宿主锁]
    Exec[exec_cli._prepare] --> InUse
    Data[data_cli._ensure_not_in_use] --> InUse
    InUse -->|被占| Text[startup_failure.workspace_in_use_text]
    Code -->|client_state_busy| Text
    ExecMain[exec_main] -->|AgentSDKError| Summary[摘要 error: code/message/retryable]
```

## 5. 接口设计与数据结构

- **新增模块** `product_ui/state_in_use.py`：`state_in_use(runtime) -> bool`，试取一次状态宿主独占锁并
  立即释放；`runtime`不存在时为False；取锁的其他失败原样抛出。`data_cli._ensure_not_in_use`改为调用它，
  行为不变。
- **新增函数** `startup_failure.workspace_in_use_text()`：标题与两步做法（在那个`code`里按Ctrl+Q退出或等
  `exec`结束；重新运行）。
- **`exec`摘要：** SDK错误时`error`为`{"code","message","retryable"}`，退出码仍为4。
- **退出码：** `exec`因工作区被占用不能启动时为3（未就绪），`code`为2，都与预检未通过相同。

## 6. 流程与数据流

`code`：预检 → 解析状态目录 → `state_in_use(runtime)` → 打开`ClientStateStore`（`client_state_busy`时同一
说明）→ 界面。`exec`：预检 → 解析状态目录 → `state_in_use(runtime)` → 启动服务端。

## 7. 失败、恢复、取消与超时

检查不等待：锁被占立即说明并退出。取锁失败的其他错误照旧上抛。说明写到stderr，`exec`不写摘要（与预检
未通过相同）。

## 8. 持久化与数据流程

不写新状态。试锁会在状态目录旁建锁锚点目录（与`data`相同，服务端首次运行时也会建）。

## 9. 安全与信任边界

只读试锁，立即释放。说明里不出现路径和锁文件。`exec`摘要的`message`是服务端的公开文案，SDK只接受形状
合规的stderr最后一行，其他内容不外传。

## 10. 可观测与错误分类

- `exec`摘要的`error`多出`message`、`retryable`，依赖旧形状只读`code`的脚本不受影响。
- 工作区被占用时`code`不再输出`client_state_busy`的JSON，改为说明文字。

## 11. 部署、兼容与回退

三个平台相同。回退即恢复只给错误码的摘要与服务端启动后才失败的行为。

## 12. 限制与风险

- `runtime`尚不存在时不检查（还没有运行过的工作区没有会话可占用）。
- 检查与服务端取锁之间的竞争仍可能出现，表现为服务端拒绝并写明原因。

## 13. 验证

- **单元测试：** 试锁区分被占、空闲与不存在；说明文字；`exec`与`code`在锁被占时不启动服务端、不打开界面；
  界面的状态锁被占时`code`给出同一说明；`exec`摘要写出真实App Server子进程报告的原因（锁被本进程占着）。
- **真机：** macOS上同一工作区开两个`code`、`code`开着时运行`exec`，都在启动前给出说明；第一个窗口退出后
  重新打开正常。Windows测试机同样复测。

## 14. 源码与测试映射

| 源码 | 测试 |
|---|---|
| `src/harnessix/exec_cli.py` | `tests/test_exec_cli.py`、`tests/product_ui/test_workspace_in_use.py` |
| `src/harnessix/product_ui/state_in_use.py` | `tests/product_ui/test_workspace_in_use.py`、`tests/product_ui/test_data_cli.py` |
| `src/harnessix/product_ui/cli.py` | `tests/product_ui/test_workspace_in_use.py` |
| `src/harnessix/product_ui/startup_failure.py` | `tests/product_ui/test_workspace_in_use.py` |
