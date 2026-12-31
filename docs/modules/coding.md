---
doc_type: module-design
status: current
version: 1
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - coding
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/coding/test_continuing.py
  - tests/coding/test_chat.py
  - tests/host/test_turns.py
supersedes: []
---

# 编程 Agent（coding）模块设计

## 模块摘要

[`src/harnessix/coding`](../../src/harnessix/coding/) 用 dcode 完成一轮对话。提示词、工具、上下文压缩、Skill、MCP
与模型循环都来自 dcode；本包只补充它没有的行为：审批、对外记录、限额、撤销、中途插话、没做完就停下时继续，以及告诉模型它看不出来的现状。

- 上游：[`host`](host.md) 启动任务，`product_ui` 与 `app_server` 经 `Desk` 回答审批、追加说明。
- 下游：dcode、AgentWeft 的公开接口、[`sandbox`](sandbox.md)。
- 不负责：存储、会话列表、进程启动与停止、界面呈现。

## 需求背景

Harnessix 的用户要求每一步受控：改文件前看到差异，命令在沙箱中执行，中断后不重复有副作用的操作。dcode 提供 Agent
能力，但不包含这些约束，也不产生 Harnessix 的公开事件。

## 设计目标

1. dcode 已有的能力直接使用，不复制它的代码，不关闭它的功能。
2. 每个工具的影响与审批要求只在一处定义（`actions.Rules`）。
3. 中断后从检查点继续，有副作用的调用不会自动重做。
4. 模型没有做完就停下时，界面不会显示“已完成”。

## 架构

```mermaid
flowchart LR
    Host[host 启动一轮] --> Agent[agent.CodingAgent]
    Agent --> Dcode[dcode 模型循环与工具]
    Dcode --> MS[ModelSupervision<br/>次数与用量]
    Dcode --> TS[ToolSupervision<br/>审批、只执行一次、记录]
    Dcode --> ST[Steering<br/>插话与收尾]
    Dcode --> CO[Continuing<br/>没做完时继续]
    Dcode --> NO[Notices<br/>告诉模型现状]
    TS --> Machine[Machine<br/>文件与沙箱命令]
    TS <--> Desk[Desk<br/>等待用户的决定]
    MS & TS --> Transcript[Transcript<br/>公开事件]
```

五个中间件各管一件事，同时装在主 Agent 与子 Agent 上；只属于主 Agent 的行为用 `supervision.in_main_agent` 判断。

## 一次修改文件的时序

```mermaid
sequenceDiagram
    participant M as 模型
    participant S as ToolSupervision
    participant D as Desk
    participant U as 用户
    M->>S: edit_file
    S->>S: 算出改动，不写入
    S->>D: 登记审批，再公布请求
    D->>U: 显示差异
    U-->>D: 批准
    S->>S: 再算一次，确认文件没有变化
    S->>S: 登记调用，写入文件，保存供撤销
    S-->>M: 结果
```

- 审批按顺序逐个进行；等待用户的时间不计入执行时限（`Deadline.paused`）。
- 审批期间文件被别人改过时，不写入，返回 `stale_edit`，模型重新读取。

## 接口与数据结构

| 名称 | 说明 |
|---|---|
| `contracts.Task`、`Limits`、`Report` | 一轮对话的输入、限额与结果 |
| `agent.Workbench` | 宿主创建、全部任务共用的对象：模型、数据库记录、本机环境、能力 |
| `agent.coding_application` | 交给 AgentWeft 的应用声明 |
| `records.Records` | 需要保存的内容，由 `host.records.SavedRecords` 实现 |
| `desk.Desk` | 等待中的审批、正在执行的对话与实时预览，只在进程内有效 |

工具的性质（`actions.Rules`）：

| 工具 | 影响 | 审批 |
|---|---|---|
| 读取、搜索、计划 | 只读 | 不需要 |
| `write_file`、`edit_file`、`undo_edit` | 幂等写入 | 显示差异 |
| `delete` | 破坏性 | 显示差异 |
| `execute` | 可能改变环境 | 在沙箱中自动执行 |
| `run_on_host`、`run_in_container` | 可能改变环境 | 每次批准 |
| `fetch_url`、`web_search` | 只读 | 每次批准 |
| MCP 工具 | 按服务的声明显示 | 每次批准，与声明无关 |

## 失败、取消与恢复

| 情况 | 处理 |
|---|---|
| 执行中断后重新执行 | 有副作用的调用先登记再执行；已经登记过的不再执行，告诉模型先检查现状 |
| 达到模型调用次数、令牌或时长上限 | 本轮失败，错误码 `budget_exceeded` 或 `time_budget_exceeded` |
| 模型回复被截断、为空、把工具调用写成正文、只宣布下一步 | `Continuing` 提示模型继续；有用户时最多 2 次，无人值守时最多 6 次，连续 2 次不可用就结束 |
| 主模型还没有输出就失败 | 依次改用备用模型 |
| 读取或搜索超时 | 只让这一次调用失败，建议缩小范围 |
| 多个实例同时第一次启动 | 都可以创建用户 Skill 目录的链接，使用先创建的那一个 |
| 模型调用了没有提供的工具 | 告诉模型没有这个工具；即使同名的工具需要审批，也不请用户批准一次无法执行的调用 |
| 用户要求收尾 | 不再执行修改与命令，请模型直接总结 |

## 主动告诉模型的事

`Notices` 在模型调用之前与准备结束时把提示写入对话，每条在一轮中只给一次，只给主 Agent。提示记录在公开事件中，
来源标为 `harnessix`；界面不显示，因为它们不需要用户处理。

| 时机 | 内容 | 为什么需要 |
|---|---|---|
| 会话的第一次模型调用之前 | 工作区已有的未提交改动，最多列出 64 个文件 | 模型分不清是谁改的，收尾清理时可能还原用户的改动 |
| 模型准备结束，或只剩最后 10 次调用时，上面列出的改动已被还原或删除 | 列出文件与副本的位置，要求恢复；不能恢复时在总结中说明 | 开始时的提示不一定被遵守，用户的文件必须能找回来 |
| 上一轮被用户取消，这一轮不是重试 | 不要接着做上一轮的事 | 对话中看不出上一轮是被取消的 |
| 模型调用次数或令牌剩一半、四分之一、只够收尾（10 次或十分之一） | 剩余的数量与建议 | 到达上限时立即停止，模型需要提前收尾 |

时间限额在无人值守时由 dcode 提醒。

只靠提示不够：评测中模型看过提示，仍然有 9 分之 2 的运行在收尾时删掉了用户的文件，而没有提交的内容在 Git 中找不回来。
因此会话开始时把列出的文件各复制一份，放在工作区之外的私有目录（见 [`sandbox`](sandbox.md)）的 `existing` 下：

- 一次会话最多复制 256 MB，放不下的不复制；`.env` 等不能提供给模型的文件也不复制。这些文件丢失时只能告诉用户。
- 一个工作区只保留最近 5 次有改动的会话的副本。用户也可以自己从那里取回文件。
- 由模型把副本复制回去，宿主不自动恢复：删除可能正是用户要求的，只有模型知道。
- 一轮因为超时或被取消而突然结束时来不及提示，同一个会话的下一轮结束前会补上。

有了新的提交或换了分支时不检查，因为不能根据 `git status` 判断改动去了哪里；改成别的内容也不算丢失。每个文件在整个
会话中只提示一次。

## 安全与权限

- 文件工具与沙箱命令使用同一个读写范围，见 [`sandbox`](sandbox.md)。
- 工具结果中的密钥在交给模型与写入记录之前遮盖（`results.hide_secrets`）。
- 联网工具不能访问内网地址，每次都需要用户批准。
- 容器中的命令没有网络，镜像、程序与资源上限由用户的配置固定，模型不能更改。

## Windows 上的差别

| 内容 | 处理 |
|---|---|
| 命令 | 用 PowerShell 执行，没有沙箱，由用户批准。命令先写入私有目录中的文件，避开 `cmd.exe` 对特殊字符的解释与长度限制；超时或取消时结束它启动的全部进程（`powershell.Script`） |
| 路径 | dcode 的文件工具不接受以盘符开头的路径。交给 dcode 之前把 `C:\a` 写成 `/C:/a`，读写文件时换回（`tool_paths`） |
| Skill | 普通用户不能创建符号链接，用目录联接让 dcode 读到用户的 Skill |
| 提示词 | 说明命令使用 PowerShell 语法，代替 bash 的说明 |

## 测试与验证

| 行为 | 测试 |
|---|---|
| 没做完就停下 | [`tests/coding/test_continuing.py`](../../tests/coding/test_continuing.py) |
| 主动告诉模型的事 | [`tests/host/test_notices.py`](../../tests/host/test_notices.py) |
| 模型接口、重试、工具参数修复 | [`tests/coding/test_chat.py`](../../tests/coding/test_chat.py)、[`tests/coding/test_arguments.py`](../../tests/coding/test_arguments.py) |
| 沙箱攻击用例 | [`tests/coding/test_confinement.py`](../../tests/coding/test_confinement.py) |
| 容器命令，包括在真实容器中尝试越界 | [`tests/coding/test_containers.py`](../../tests/coding/test_containers.py) |
| 联网工具拒绝内网地址 | [`tests/coding/test_web.py`](../../tests/coding/test_web.py) |
| Windows 的命令与路径 | [`tests/coding/test_powershell.py`](../../tests/coding/test_powershell.py)、[`tests/coding/test_tool_paths.py`](../../tests/coding/test_tool_paths.py) |
| 审批、撤销、插话、恢复的完整流程 | [`tests/host/test_turns.py`](../../tests/host/test_turns.py) |
| 真实模型 | `benchmarks/engineering`、`benchmarks/multilingual` |

## 源码阅读顺序

1. [`contracts.py`](../../src/harnessix/coding/contracts.py)：一轮对话是什么。
2. [`agent.py`](../../src/harnessix/coding/agent.py)：怎样组装 dcode 与五个中间件。
3. [`supervision.py`](../../src/harnessix/coding/supervision.py)：审批与只执行一次。
4. [`continuing.py`](../../src/harnessix/coding/continuing.py)、[`notices.py`](../../src/harnessix/coding/notices.py)、
   [`existing_changes.py`](../../src/harnessix/coding/existing_changes.py)、
   [`steering.py`](../../src/harnessix/coding/steering.py)。
5. [`transcript.py`](../../src/harnessix/coding/transcript.py)：公开事件如何产生。

## 限制

- 没有跨多个文件的原子修改；每个文件单独审批、单独撤销。
- 工具的说明与部分错误原文来自 dcode，是英文。
- 只有主模型在输出任何内容之前失败时才会改用备用模型。
