---
doc_type: change-design
status: current
version: 1
code_revision: 8a3a6d1947bce6901efc63afaa12ac607f94b5f2
owners:
  - core
modules:
  - product_runtime
  - product_ui
  - workspace
related_adrs:
  - docs/adr/0104-managed-session-key-and-default-root.md
related_tests:
  - tests/product_runtime/test_preflight.py
  - tests/product_config/test_startup_failure.py
  - tests/workspace/test_windows_private_directory_verify.py
  - tests/product_state/test_old_state_format.py
supersedes: []
---

# 启动预检检查状态目录是否私有，复制过来的目录在启动前说明原因和改法

## 1. 文档摘要

启动预检新增必需项`product_state_private`：已存在的状态目录与其下的Store目录（`runtime`）必须是
Harnessix设定的私有目录，规则与真正打开它们时相同。不符合时`harnessix code`、`exec`在启动前说明
“状态目录不是 Harnessix 的私有目录”，写明常见原因（目录是复制过来的）和改法（改用原目录，或用
`--state-directory`指定一个新目录）；`doctor`显示这一项失败。权限检查本身不放宽。

## 2. 需求背景

2026-12-07 Windows真机（0.10.0b65候选，main 8a3a6d19）：用`Copy-Item -Recurse`复制一份产品创建的
状态目录，再指向副本运行。

- `harnessix code doctor`：每一项都是“通过”。
- `harnessix exec`：只输出`{"status":"error","error":{"code":"server_closed"}}`，没有原因。

原因：Windows上预检不检查目录权限。复制得到的目录沿用新位置上级目录的ACL，要到Agent Server的
`_private_root`才以`product_state_invalid`拒绝，而子进程的错误没有传回用户。POSIX上预检只查状态目录
本身（0700），不查`runtime`；不符合时的标题是“状态目录不可写”，与实际原因不符。

用户决定（2026-12-07）：权限检查仍放在前面，提示写明原因和改法。

## 3. 设计目标与非目标

- **目标：**
  - 三个入口（`code`、`exec`、`doctor`）在启动前给出同一条说明。
  - 规则与打开目录时完全相同，不会出现预检通过、服务端拒绝，或反过来的情况。
- **非目标：**
  - 不修复或改写已有目录的ACL（ADR 0104：既有宽权限目录只拒绝、不修复）。
  - 不改Agent Server的拒绝（`product_state_invalid`）与它的消息。
  - 不处理`exec`对任何服务端启动失败都只报`server_closed`的问题（另列待决事项）。

## 4. 总体架构

```mermaid
flowchart LR
    Runner[preflight.runner] --> Layout[environment._check_state 位置、重叠、链接]
    Runner --> Privacy[state_privacy.check_state_privacy]
    Privacy -->|POSIX| Mode[属主与权限位]
    Privacy -->|Windows| Verify[windows_private_directory.verify_private_state_directory]
    Privacy -->|失败| Text[product_ui 标题与改法]
```

`product_state_layout`只管位置、与Workspace不重叠、不是链接；所有者与权限全部移到`product_state_private`，
同一个目录不会在两项里各报一次。

## 5. 接口设计与数据结构

- **新增检查：** `product_state_private`（类别`state`，必需）。通过：`product_state_private_ready`；
  不符合：`product_state_not_private`，修复标识`use_private_state_directory`；检查自身异常：
  `product_internal_failure`。
- **规则：**
  - 状态目录：POSIX上属于当前用户且权限恰为0700；Windows上不要求（客户端状态目录不设私有ACL）。
  - Store目录：POSIX上属于当前用户、组与其他用户没有任何权限；Windows上Owner是当前用户，ACL是受保护、
    向下继承的私有形态。
  - 不存在的目录视为符合；链接或不是目录的路径留给`product_state_layout`。
- **新增函数：** `workspace.windows_private_directory.verify_private_state_directory(path)`，与
  `private_state_directory`创建后的核对共用同一段代码（`_verify_directory`），不创建、不修改。
- **变化：** POSIX上状态目录权限不符原先记在`product_state_layout`（`product_state_invalid`），现在记在
  `product_state_private`（`product_state_not_private`）。

## 6. 流程与数据流

预检顺序：配置 → Action → 运行环境（含`product_state_layout`）→ `product_state_private` →
`product_state_format`。报告按检查标识排序。启动失败说明只列必需项失败，标题与步骤来自修复标识。

## 7. 失败、恢复、取消与超时

检查只读，没有部分效果。Windows核对打开两个句柄（句柄链与`READ_CONTROL`），用完即关；检查异常记为
`product_internal_failure`，不让预检本身失败。

## 8. 持久化与数据流程

不写新状态，不改任何文件或ACL。

## 9. 安全与信任边界

- 规则不放宽：与`_private_root`、`prepare_private_directory`相同。
- Windows核对沿用句柄链与对象身份比对，防止检查与使用之间被替换。
- 说明里不出现SID、ACL或路径（预检报告本身不含路径）。

## 10. 可观测与错误分类

- `doctor --json`多出`product_state_private`一项。
- POSIX上状态目录权限不符的原因码由`product_state_invalid`改为`product_state_not_private`，检查标识由
  `product_state_layout`改为`product_state_private`；依赖旧原因码的脚本需要同步。

## 11. 部署、兼容与回退

三个平台都生效。用产品正常创建的状态目录不受影响。回退即恢复“预检通过、服务端失败”的行为。

## 12. 限制与风险

- `agent-server`不传Store目录，只查状态目录本身（与此前相同），由服务端打开时核对。
- 检查与真正打开之间目录被改权限，仍由服务端拒绝（与此前相同）。

## 13. 验证

- **单元测试：**
  - POSIX：状态目录0755、Store目录0750时失败且给出新的修复标识，改回0700后通过。
  - 启动说明：标题与“复制”“原来的状态目录”“--state-directory”。
  - Windows原生：产品创建的目录通过，`shutil.copytree`得到的副本被拒绝，缺失目录不被创建。
- **Windows真机：** 复制状态目录后`doctor`显示`product_state_private`失败，`exec`与`code`启动前给出同一段说明。

## 14. 源码与测试映射

| 源码 | 测试 |
|---|---|
| `src/harnessix/product_runtime/preflight/state_privacy.py` | `tests/product_runtime/test_preflight.py` |
| `src/harnessix/product_runtime/preflight/environment.py` | `tests/product_runtime/test_preflight.py` |
| `src/harnessix/workspace/windows_private_directory.py` | `tests/workspace/test_windows_private_directory_verify.py` |
| `src/harnessix/product_ui/preflight_text.py`、`startup_failure.py` | `tests/product_config/test_startup_failure.py` |
