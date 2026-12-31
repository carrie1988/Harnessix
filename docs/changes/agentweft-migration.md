---
doc_type: change-design
status: current
version: 2
code_revision: ee8e34a34c767824d4581457b7b1c233bd9cc52f
owners: [core]
modules: [coding, host, sandbox, app_server, product_runtime, product_state, product_config, product_ui, sdk, models]
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/coding/test_confinement.py
  - tests/coding/test_containers.py
  - tests/host/test_turns.py
  - tests/host/test_embedded_postgres.py
  - tests/host/test_windows_postgres.py
  - tests/app_server/test_server.py
  - tests/product_ui/test_app.py
supersedes: []
---

# Agent 核心换成 dcode、运行底座换成 AgentWeft

本文写给评审这次改动的人和以后维护它的人：改了什么，哪些功能保持不变，哪些有差别，怎样验证，出问题时怎样退回。
选型的理由见 [ADR 0214](../adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md)，现在的实现见[架构说明](../architecture.md)。

## 1. 变更摘要

| 项目 | 内容 |
|---|---|
| 当前问题 | 约 8.2 万行源码中，大部分是通用能力：执行内核、工具、补丁、审批账本、进程监督、MCP、Skill、上下文压缩、会话存储、评测 |
| 目标结果 | 通用能力改用 dcode 与 AgentWeft，自己只维护编程产品特有的部分；功能对齐，性能与解决率不劣化 |
| 影响模块 | 新增 `coding`、`host`、`sandbox`；`app_server`、`product_runtime`、`product_state`、`models` 重写；界面、协议、SDK、配置保留 |
| 兼容级别 | 命令行、协议、SDK、配置兼容；旧会话、旧备份与内部 Python 包不兼容 |
| 发布与回滚单元 | 整体发布。旧版本在分支 `maintenance/0.10` |

## 2. 需求背景与证据

产品负责人的要求：对齐全部功能；性能与业务指标不劣化；代码复杂度下降，可读性、可维护、可扩展、观测与评测明显变好；
尽量复用 dcode 已有的能力。

| 指标（不计空行与注释） | 之前 | 之后 |
|---|---:|---:|
| 源码行数 | 82,080 | 18,081 |
| 类 | 988 | 282 |
| 函数 | 5,026 | 1,318 |
| 分支复杂度合计 | 18,679 | 4,500 |
| 单个函数的最高复杂度 | 26 | 18 |
| 参数超过 6 个的函数 | 139 | 5 |
| 跨包依赖 | 198 | 62 |
| 依赖环 | 3 | 0 |
| 超过长度上限的文件 | 2 | 0 |

模型接入由 3,091 行降到 169 行；MCP 与 Skill 的 3,572 行改由 dcode 提供；评测由 1,881 行降到 723 行。
旧的 Harbor 流水线、`evalkit` 与它们的验收夹具另有 3,754 行，不在上表中，也已删除，由 AgentWeft 的评测工具代替。

## 3. 设计目标、非目标与验收标准

| 目标 | 验收标准 | 结果 |
|---|---|---|
| 功能对齐 | 第 7 节逐项核对；保留的测试全部通过 | 对外接口全部一致，差别见 7.3 |
| 产品自身的开销不增加 | `python -m scripts.host_benchmark` 不超过上限；每步耗时不高于旧版 | 达到，见第 9 节 |
| 解决率不劣化 | 新旧版本在同一批任务上配对运行，解决率最多低 10 个百分点 | 待验证，见第 14 节 |
| 耗时不劣化 | 同一次评测，单题耗时的中位数最多慢 2 分钟 | 待验证，见第 14 节 |
| 复杂度下降 | 上一节的指标全部下降 | 达到 |

不在范围内：导入旧会话；改变界面、协议与审批规则；为 Windows 增加沙箱。

## 4. 之前的实现与根因

```mermaid
flowchart LR
    UI[界面、SDK] --> AS[app_server]
    AS --> K[自研执行内核]
    K --> T[工具、补丁、审批账本]
    K --> C[压缩、Skill、MCP]
    K --> P[进程监督]
    K & T & P --> DB[(多个 SQLite)]
```

- 通用能力全部自研，每增加一种情况（新的模型接口、新的平台）都要改内核、存储与恢复三处。
- 审批、补丁与进程各有自己的账本，恢复时要互相核对，代码量大部分花在这里。
- 每一步都要重写历史，步骤越多越慢。

## 5. 方案与变更后的总体架构

```mermaid
flowchart LR
    UI[界面、命令行、SDK<br/>保留] --> AS[app_server<br/>同一套协议]
    AS --> H[host<br/>会话、数据库]
    H --> AW[AgentWeft<br/>任务、检查点、审批、事件]
    AW --> CO[coding<br/>审批、限额、撤销、插话]
    CO --> D[dcode<br/>模型循环、工具、压缩、Skill、MCP]
    CO --> SB[sandbox<br/>读写范围]
    H & AW --> PG[(内嵌 PostgreSQL)]
```

保留的部分与新核心只在 `app_server.service.AgentApplicationService` 相接：一轮对话是 AgentWeft 的一个任务。

候选方案与取舍见 [ADR 0214](../adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md#候选方案)。

## 6. 正常与恢复的时序

```mermaid
sequenceDiagram
    participant U as 界面
    participant S as app_server
    participant H as host
    participant A as coding 与 dcode
    U->>S: turn/start
    S->>H: 登记这一轮，提交任务
    H->>A: 领取并执行
    A->>S: 需要审批
    S-->>U: 显示差异或命令
    U->>S: 批准
    A->>A: 登记调用，再执行
    A-->>U: 事件与结果
```

```mermaid
sequenceDiagram
    participant A as coding 与 dcode
    participant DB as 数据库
    participant N as 重新启动的服务
    A->>DB: 登记：开始执行命令
    Note over A: 服务被强行结束
    N->>DB: 读取没有结束的任务与检查点
    N->>N: 发现命令已经登记，不再执行
    N->>N: 告诉模型先检查现状，再继续
```

## 7. 接口设计与数据变更

### 7.1 对外接口

从新旧两份源码中取出接口的定义逐项比较，旧版为提交 `e1ea8af7`：

| 接口 | 旧版 | 新版 | 结果 |
|---|---:|---:|---|
| 命令与子命令 | 29 | 29 | 相同 |
| 用户可用的命令行参数 | 72 | 72 | 相同 |
| 界面按键 | 14 | 14 | 相同 |
| 协议方法 | 18 | 18 | 相同，仍为 Agent Protocol v2 |
| SDK `AgentClient` 的方法 | 19 | 19 | 相同 |
| 产品配置字段 | 49 | 49 | 相同，其中 6 项不再生效，只为读取旧配置保留 |
| 执行配置字段 | 43 | 43 | 相同 |
| 环境变量 `HARNESSIX_*` | 8 | 8 | 相同 |

旧版另有 4 个参数与 1 个环境变量只供它自己的辅助进程使用，随这些进程一起删除。

### 7.2 功能

| 功能 | 现在由谁提供 | 与之前相比 |
|---|---|---|
| 终端界面、`exec`、`thread` 命令、SDK | 保留 | 相同 |
| 会话：新建、恢复、分叉、归档、导出 | `host` | 相同；7 天前的一轮不能再分叉 |
| 审批、已保存的规则、自动接受修改、无人值守 | 保留规则，`coding` 执行 | 相同 |
| 读取、搜索、修改、删除文件 | dcode | 工具名改变；每个文件单独审批 |
| 撤销 | `coding` | 每次撤销一个文件的一次修改，保留 7 天 |
| 命令沙箱 | `sandbox` | macOS 与 Linux 相同；Linux 要求 `bubblewrap` |
| 沙箱外命令、容器命令 | `coding` | 相同，工具名改变 |
| Git | 命令中直接使用 | 不再有专用的 Git 工具；`.git` 在沙箱中只读，提交要经批准 |
| Skill、`AGENTS.md` | dcode | 增加 `.agents/skills` 与 `.claude/skills`；同名时只用一份 |
| MCP | dcode | 信任规则相同；同时启动，先查找再调用 |
| 上下文压缩 | dcode | 时机相同，摘要的写法不同 |
| 计划、提问、中途插话、收尾 | dcode 与 `coding` | 相同 |
| 主动告诉模型限额、已有改动、上一轮已取消；结束前检查已有的改动是否还在 | `coding` | 相同；另有一类没有迁移，见 7.3 |
| 模型切换、备用模型、重试、思考模式 | `coding.chat` 与官方 SDK | 相同 |
| 子代理、读取网页、搜索网页 | dcode | 新增 |
| 数据备份、恢复、清理、诊断 | `product_state` | 相同；备份格式升为 v2 |
| 观测 | AgentWeft | 改为标准的 OpenTelemetry，默认不发送 |
| 评测 | `agentweft_eval` | 先冻结计划，再执行、判分、给出结论 |

### 7.3 用户能感到的差别

| 差别 | 原因与处理 |
|---|---|
| 旧会话不导入，旧备份不能恢复 | 两种核心的历史格式不同；升级前用旧版导出，步骤见[升级说明](../operations/upgrade-and-rollback.md) |
| 需要 Python 3.14；Linux 需要 glibc 2.34 | AgentWeft 与内嵌数据库的要求；`uv` 会准备 Python |
| 安装体积由 77 MB 增到约 350 MB，每个工作区多约 130 MB 内存 | 内嵌数据库与 dcode 的依赖 |
| 没有跨多个文件的原子修改 | dcode 逐个文件修改；差异与审批也逐个文件 |
| 工具名称与部分错误原文改变，后者是英文 | 来自 dcode；对照表见[更新记录](../../CHANGELOG.md) |
| 分叉与撤销有 7 天期限 | 检查点占用空间大，结束 7 天后清理；对话记录一直保留 |
| 多个会话同时执行时受一个处理器核心限制 | 全部会话在一个进程中；日常一到两个会话不受影响 |
| 不再提醒模型“命令通过后又失败”“同一条命令反复得到相同结果”“同一处修改反复撤销” | 旧版在 440 次开发集运行中一次也没有触发；按同样的规则核对新版 47 次运行的记录，只有 1 次会触发，那次正常完成 |
| 命令被沙箱拦截时，结果中不再附带原因说明 | 改为在系统指令中说明沙箱的限制，以及何时请用户批准在沙箱外执行 |
| `/etc/passwd` 中没有当前用户时不能启动 | PostgreSQL 的要求；启动时说明处理办法 |

### 7.4 数据结构

| 数据 | 之前 | 之后 |
|---|---|---|
| 会话、各轮、审批、修改 | 多个 SQLite 文件 | 每个工作区一个 PostgreSQL，表见 [`host/schema.sql`](../../src/harnessix/host/schema.sql) |
| 对话过程 | 自研的事件表 | AgentWeft 的任务事件，不保存第二份 |
| 上下文 | 每一步重写 | LangGraph 检查点，结束 7 天后清理，每个会话最近一轮保留 |
| 界面设置、审批规则、MCP 信任、产品配置 | 用户目录中的 JSON 文件 | 不变 |
| 备份 | v1，含本机密钥 | v2，不含密钥 |

## 8. 状态、事务、并发与幂等

- 任务的状态、领取、租约与检查点由 AgentWeft 管理，本项目不再有自己的状态机。
- 有副作用的调用先登记再执行；登记过而没有结果的，恢复后不再执行。
- 说明的追加与一轮的结束用同一行锁排队：要么模型一定会读到，要么追加时就被拒绝。
- 会改变状态的请求带有编号，重复提交只生效一次。
- 一个状态目录同一时间只有一个进程使用。

## 9. 安全、可观测性与性能

安全边界不变：读写范围、审批与密钥处理见[威胁模型](../threat-model.md)。新增的内容是内嵌数据库：macOS 与 Linux 用目录权限
保护本机套接字，Windows 用随机端口与随机密码。

观测改为标准的 OpenTelemetry：设置接收地址后发送模型调用与工具调用的耗时、令牌数与是否成功，不含对话、代码与密钥；默认
不发送。错误码基本沿用旧版，变化列在[更新记录](../../CHANGELOG.md)中。

| 性能（模型立即回复，同一台机器） | 旧版 | 新版 |
|---|---|---|
| 一轮中每一步的耗时 | 202 ms，随步骤增加升到 349 ms | 114 ms，不随步骤增加 |
| 强行结束后重新可用 | 没有同口径数据 | 2.6 秒，命令重做 0 次 |
| 启动到可用 | 没有同口径数据 | Mac 1.2 秒；Linux 服务器 2.6 秒；Windows 的 CI 机器 3.5 秒 |

## 10. 核心流程

```text
提交一轮:
    在同一个事务中登记这一轮
    提交任务，以这一轮的编号去重
执行工具调用:
    查出工具的性质
    需要审批时等待用户决定
    有副作用时先登记；已经登记过则告诉模型先检查
    执行，遮盖密钥，保存结果
模型准备结束:
    还有没读到的说明时继续
    看起来没有做完时提示继续，次数有上限
```

## 11. 实施切片

| 顺序 | 内容 | 验证 |
|---|---|---|
| 1 | 新核心、运行底座与服务，界面不变 | 旧测试逐项对照后迁移 |
| 2 | 删除旧核心、旧测试与自建评测 | 质量棘轮与依赖检查 |
| 3 | 文档改为描述新实现 | 文档门禁 |
| 4 | Windows 使用同一套核心 | Windows 上运行同一批测试 |
| 5 | AgentWeft 带许可证合入主干，Harnessix 按提交依赖它；只在 GitHub 上发布 | 许可证与 SBOM 检查 |
| 6 | 正式评测，切换主干 | 第 3 节的标准 |

## 12. 源码与测试映射

| 变更点 | 源码 | 测试 |
|---|---|---|
| 组装 dcode | [`coding/agent.py`](../../src/harnessix/coding/agent.py) | [`test_turns.py`](../../tests/host/test_turns.py) |
| 审批、只执行一次 | [`coding/supervision.py`](../../src/harnessix/coding/supervision.py) | [`test_turns.py`](../../tests/host/test_turns.py) |
| 会话与任务 | [`host/engine.py`](../../src/harnessix/host/engine.py)、[`host/store.py`](../../src/harnessix/host/store.py) | [`test_turns.py`](../../tests/host/test_turns.py)、[`test_retention.py`](../../tests/host/test_retention.py) |
| 内嵌数据库 | [`host/postgres.py`](../../src/harnessix/host/postgres.py) | [`test_embedded_postgres.py`](../../tests/host/test_embedded_postgres.py)、[`test_windows_postgres.py`](../../tests/host/test_windows_postgres.py) |
| 沙箱 | [`sandbox/confinement.py`](../../src/harnessix/sandbox/confinement.py) | [`test_confinement.py`](../../tests/coding/test_confinement.py) |
| 协议 | [`app_server/service.py`](../../src/harnessix/app_server/service.py) | [`test_server.py`](../../tests/app_server/test_server.py) |

## 13. 风险、部署与回退

- 切换主干的前提：CI 全部任务通过。发布的前提：正式评测达到第 3 节的标准。原计划两项都满足才切换主干，2026-12-30 产品负责人
  决定先切换、不打发布标签；正式评测没有通过时，主干恢复为旧版本。旧版本的代码在 `maintenance/0.10` 分支。
- 主干已于 2026-12-30 切换（`6e43107c`）。主干的版本号为 `0.11.0.dev0`，与使用旧核心的 `0.10.0b65` 区分。
- 回滚：安装上一个 0.10 版本。新旧版本的数据目录互不识别，旧数据没有被改动，可以直接继续使用；新版本中的会话在旧版本中
  看不到，需要时先导出。
- dcode 与 AgentWeft 的版本在 `uv.lock` 中固定。升级它们时要重新运行全部测试与工程题评测。

## 14. 实现偏差与最终结论

- 原计划把任务与审批的更多能力加进 AgentWeft，实际上它已有的能力足够，没有为本项目修改它的行为。
- 旧版的测试分片不再需要：已经没有耗时特别长的测试文件，一个任务并行执行即可，分片脚本与权重文件已删除。
- 正式评测得出结论后，把本文状态改为 `historical`。

### 14.1 第一次正式评测

2026-12-30 完成，30 题，每题在每个版本上各做 3 次，共 180 次。结论是**待验证**：没有变差的迹象，但题数太少，不能排除变差。

| 判据 | 新版本 | 旧版本 | 变差的 95% 上界 | 允许 | 结论 |
|---|---:|---:|---:|---:|---|
| 解决率（29 题） | 49/87，56.3% | 48/87，55.2% | 10.3 个百分点 | 10 个百分点 | 待验证 |
| 耗时中位数 | 24.6 分钟 | 29.4 分钟 | 2.3 分钟 | 2 分钟 | 待验证 |
| 正常结束，仅供参考 | 72/90 | 64/90 | 不作判据 | | |

- **题数不够**：30 题时，两个版本水平相同也只有约三成机会通过。题集已扩充到 60 题，每题做 5 次，重新评测。
- **6 次没有补丁**：micropython-13569 在两个版本上都没有导出补丁，原因是评测工具把 git 的警告当成了快照编号，已修复。
  上表的解决率不含这道题。正常结束一栏中，新版本的 3 次包括在内。
- **1 次卡死**：jq-2750 的一个新版本补丁使官方测试超时，按没有解决计。官方脚本当时没有给出判定，表中已经改正。
- **删除用户文件**：新版本有 3 次在收尾时删除了任务开始前就有的 `gin.test`，旧版本没有。处理见 14.2。

### 14.2 补跑：缺少补丁与误删用户文件

2026-12-30 完成，只用来查找问题，题数太少，不作为版本结论，也不与 14.1 或后续的正式评测合并。

第一次补跑是开始前工作区就有改动的 6 道题，每题在每个版本上各做 3 次，共 36 次：

- 36 次都正常读取了补丁，micropython-13569 不再缺失。解决次数新版本 9/18，旧版本 10/18。
- 新版本在 9 次 Go 任务中仍有 2 次删除 `gin.test`，其中 1 次收到提示后重新编译了一份代替。提示不能避免误删，事后也恢复不了
  原来的内容，因此改为在会话开始时保存副本（[`coding/existing_changes.py`](../../src/harnessix/coding/existing_changes.py)）。
- 新版本有 1 次只做了 6 步就中止：模型调用了没有提供的 `web_search`，产品却为它请求审批。已改为直接告诉模型没有这个工具
  （[`coding/supervision.py`](../../src/harnessix/coding/supervision.py)）。

第二次补跑验证副本，3 道 Go 题全部使用新版本，共 30 次：

- 9 次删除了 `gin.test`，其中 8 次在结束前用副本恢复，内容与原来完全相同。
- 另外 1 次在第 95 步删除，第 100 步用完调用次数后中止，没有经过结束前的检查。现在最后 10 次模型调用之前也会检查，
  已有自动测试，真实模型下的效果由后续的正式评测确认。

### 14.3 冻结正式评测之后的改动

第二次正式评测测的是提交 `187aa840`。之后产品代码只有一处改动，不影响单个实例的行为，因此评测结论仍然适用：

- **多个实例第一次同时启动时，有的会退出**，错误码是 `product_internal_failure`。原因是它们同时创建用户 Skill 目录的链接，
  后创建的一方因为“文件已存在”而失败。由 CI 偶然发现；在全新的用户目录中同时启动 6 个实例，36 次有 7 次失败。已改为接受
  另一个实例创建的链接（[`coding/skills.py`](../../src/harnessix/coding/skills.py)），测试见 [`test_skills.py`](../../tests/coding/test_skills.py)。

同时删除了旧的评测流水线与 `evalkit`。代价是与 mini-swe-agent 比较时只有得分与耗时，没有逐步记录；需要读取以前的运行时，
使用 `maintenance/0.10` 分支。

## 15. 给 AgentWeft 与 dcode 的反馈

迁移中遇到、已经在本项目中绕开的问题，都不阻塞使用。上游解决之后，应删除“现在的处理”中的代码。依据的版本是 AgentWeft 提交
`d8cd48b1`、`deepagents-code` 0.2.30。

### 15.1 影响结果正确性

| 问题 | 影响 | 现在的处理 |
|---|---|---|
| 流式回复达到输出上限时，不完整的工具参数会被补全，然后照常执行 | 可能写入半个文件，或执行半条命令 | `coding/chat.py` 识别被截断的回复，不执行其中的调用 |
| 空回复、被截断的回复、写成正文的工具调用都当作正常结束 | 没有做完却显示完成 | `coding/continuing.py` 提示模型继续 |
| 流到一半出现的错误没有状态码，归为“回复无效”；`LangChainModel.translated()` 只看外面两层原因 | 限流与服务故障不会重试 | `coding/chat.py` 自己判断并重试 |
| 继续一个没有检查点的任务时，之前的上下文丢失，也不报错 | 模型忘记之前的对话 | 清理检查点时登记，要求继续时明确拒绝 |

### 15.2 本机与嵌入式使用

| 问题 | 影响 | 现在的处理 |
|---|---|---|
| 内嵌数据库只有供测试使用的封装：不处理 root，程序被强行结束后数据库不停止，丢弃数据库的错误输出 | 每个单机产品都要重写 | `host/cluster.py`、`host/posix_postgres.py` |
| 内嵌数据库不支持 Windows；数据库迁移使用默认的事件循环 | Windows 上不能启动 | `host/windows_postgres.py`、`host.postgres.run_host` |
| 不能向执行中的任务追加说明 | 没有中途插话 | `coding/steering.py` 与 `notes` 表 |
| 预算只能按应用设定，不能按任务设定 | 用户不能为一轮设定限额 | `coding.contracts.Limits` |
| 没有任务列表接口；已经回答的等待项没有公开的读取方式 | 自己查询框架的表 | `host/store.py`、`schema.sql` 中的视图 |
| 事件一定保存，没有“只显示、不保存”的选项 | 逐字输出会撑大数据库 | `coding/previews.py` 只在内存中传递 |
| 清理检查点只按天数，会把会话最近一轮一起删除 | 会话不能继续 | `host/retention.py` |
| 导入 `testing.postgres` 会带入 HTTP 服务的依赖；空闲的执行者每 1 秒才检查一次停止 | 启动与退出变慢 | 接受 |

### 15.3 与 dcode 配合

| 问题 | 影响 | 现在的处理 |
|---|---|---|
| 每一轮使用新的线程编号，并写进提示词 | 模型服务不能复用之前的缓存，费用与延迟上升 | `coding/supervision.py` 从提示词中去掉编号 |
| MCP 调用在中间件看来是转发工具 `call_tool` | 审批与记录中的工具名是错的 | `coding/supervision.py` 还原真实的工具 |
| 把相对路径当作根目录下的路径；Windows 上拒绝带盘符的路径 | 模型多走几步，或不能读写文件 | `coding/machine.py`、`coding/tool_paths.py` |
| 交互模式每一轮都把系统指令写入用户目录中的 `sessions.db` | 文件不断变大 | 启动时改为内存数据库 |

### 15.4 发布与评测

| 问题 | 影响 | 现在的处理 |
|---|---|---|
| 没有许可证；依赖锁定到单个版本 | 不能作为依赖发布 | 框架已采用 Apache-2.0 并放宽依赖范围；没有发布到 PyPI，由 Harnessix 按提交依赖 |
| 评测少于 20 个用例时只能得出“待验证”；判分器不能写说明 | 小规模的回归只能自己下结论 | 按原始结果判断 |
| 观测退出时固定最多等 5 秒；不调用 `configure_export` 就不会关闭 LangSmith | 退出变慢；用户的环境可能把对话发出去 | 总是调用它 |
