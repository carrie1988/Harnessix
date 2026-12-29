---
doc_type: module-design
status: current
version: 2
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - host
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/host/test_turns.py
  - tests/host/test_retention.py
  - tests/host/test_embedded_postgres.py
supersedes: []
---

# 本机宿主（host）模块设计

## 模块摘要

[`src/harnessix/host`](../../src/harnessix/host/) 在用户的电脑上运行 AgentWeft：启动随产品安装的 PostgreSQL，保存
会话，把每一轮对话作为一个 AgentWeft 任务执行，并把任务事件转换成公开协议。

- 上游：`product_runtime` 启动它，`app_server` 调用 `Engine` 与 `Store`。
- 下游：AgentWeft、[`coding`](coding.md)、[`sandbox`](sandbox.md)、产品配置。
- 不负责：协议的收发、界面、Agent 的行为。

## 需求背景

任务执行、检查点、领取与租约由 AgentWeft 提供，但它面向服务器：需要外部数据库，没有会话、分叉、撤销的概念。本包
补上单机产品需要的这一层。

## 设计目标

1. 用户不需要安装或管理数据库。
2. 服务被强行结束后，下次启动从检查点继续。
3. 框架已经保存的内容不再保存第二份；会话表只存框架没有的内容。
4. 占用的磁盘空间不会一直增长。

## 架构

```mermaid
flowchart TB
    AS[app_server] --> E[Engine<br/>提交、取消、读取事件]
    AS --> S[Store<br/>会话与各轮]
    E --> AW[AgentWeft<br/>任务、检查点、事件]
    AW --> CA[coding.CodingAgent]
    CA --> R[SavedRecords<br/>说明、调用、修改、差异]
    S & R & AW --> PG[(内嵌 PostgreSQL<br/>每个工作区一个)]
    S --> T[timeline<br/>转换成公开协议]
```

## 启动与执行流程

```mermaid
sequenceDiagram
    participant P as product_runtime
    participant H as host
    participant DB as PostgreSQL
    participant W as 执行者
    P->>H: running_engine
    H->>DB: 启动，创建表
    H->>DB: 清理过期内容
    H->>W: 开始领取任务
    H->>W: 重新提交登记了但还没有受理的各轮
    Note over W: 上次没有结束的任务从检查点继续
    P->>H: 退出：取消正在执行的各轮
    H->>DB: 停止
```

正在等待用户决定的各轮在退出时保留，下次启动后继续等待。

## 数据结构

表的定义在 [`schema.sql`](../../src/harnessix/host/schema.sql)，可以重复执行。

| 表 | 内容 |
|---|---|
| `threads`、`turns` | 会话与各轮。分叉的会话复制来源会话的行，因此同一轮可以属于多个会话 |
| `notes` | 执行过程中追加的说明 |
| `calls` | 已经开始的、有副作用的调用，用来避免重做 |
| `edits` | 修改前后的内容，供撤销 |
| `artifacts` | 审批时显示的差异 |
| `activations` | 每次启动使用的配置 |
| `turn_views` | 视图：各轮的状态、用量与更新时间，来自任务事件 |

对话过程只保存在 AgentWeft 的任务事件中。第 n 个事件的游标是 `first_cursor + n`。

## 保留期限

启动时执行 `retention.clean_up`：

| 内容 | 期限 |
|---|---|
| 对话记录 | 一直保留 |
| 审批时显示的差异 | 到各自的过期时间 |
| 供撤销的修改 | 7 天 |
| 上下文（检查点） | 结束 7 天后删除；每个会话最近一轮始终保留 |

上下文已经清理的一轮不能再分叉，返回 `turn_context_expired`。

新的一轮接着最近一次保存了上下文的一轮继续（`Store.resumable`）。那一轮被用户取消、而新的一轮不是重试它时，`Engine.submit` 在任务中
标明（`Task.after_cancellation`），由 `coding` 告诉模型不要接着做。

## 失败与恢复

| 情况 | 处理 |
|---|---|
| 服务被强行结束 | 守护进程发现标准输入关闭后停止数据库；下次启动立即接管没有结束的任务 |
| 受理之前退出 | 该轮的 `run_id` 为空，启动时重新提交；以轮的编号去重 |
| 数据库程序失败 | 错误信息带上程序输出的原因与日志位置 |
| 当前用户不在系统用户表中、用户目录路径过长 | 启动前检查，说明原因 |
| 清理中途退出 | 先登记再删除，下次启动继续 |

## 安全

- macOS 与 Linux：数据库只监听本机套接字，不监听网络端口；目录权限为仅本人可读写。
- Windows：数据库只监听 `127.0.0.1` 上的随机端口，用随机密码登录。密码与数据所在的目录只允许当前用户与系统账号访问，
  每次启动都重新设置，因为从备份恢复的目录会沿用上级目录的权限。
- 以 root 运行时，数据库由 `nobody` 启动，数据放在 `/var/lib/harnessix`。
- 模型密钥不写入数据库，任务执行时才从内存读取。

## 测试与验证

| 行为 | 测试 |
|---|---|
| 执行、审批、取消、分叉、恢复 | [`tests/host/test_turns.py`](../../tests/host/test_turns.py) |
| 保留期限 | [`tests/host/test_retention.py`](../../tests/host/test_retention.py) |
| 数据库的启动、停止与守护 | [`tests/host/test_embedded_postgres.py`](../../tests/host/test_embedded_postgres.py)、[`tests/host/test_windows_postgres.py`](../../tests/host/test_windows_postgres.py) |
| 执行配置到工作环境的转换 | [`tests/host/test_workplace.py`](../../tests/host/test_workplace.py) |
| 观测与密钥遮盖 | [`tests/host/test_telemetry.py`](../../tests/host/test_telemetry.py) |
| 启动、多步、多轮、多会话与强行结束 | `python -m scripts.host_benchmark` |

## 源码阅读顺序

1. [`engine.py`](../../src/harnessix/host/engine.py)：组装 AgentWeft。
2. [`store.py`](../../src/harnessix/host/store.py) 与 [`schema.sql`](../../src/harnessix/host/schema.sql)。
3. [`timeline.py`](../../src/harnessix/host/timeline.py)：任务事件怎样变成公开协议。
4. [`workplace.py`](../../src/harnessix/host/workplace.py)：执行配置怎样决定 Agent 能做什么。
5. [`postgres.py`](../../src/harnessix/host/postgres.py)：选择当前系统的实现，即 [`posix_postgres.py`](../../src/harnessix/host/posix_postgres.py)
   或 [`windows_postgres.py`](../../src/harnessix/host/windows_postgres.py)。
6. [`retention.py`](../../src/harnessix/host/retention.py)。

## 限制

- 全部会话在一个进程中执行，多个会话同时执行时受单个处理器核心限制。
- 旧版的 SQLite 会话不会导入。
