---
doc_type: threat-model
status: current
version: 18
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - coding
  - sandbox
  - host
  - app_server
  - protocol
  - models
  - observability
  - product_config
  - product_state
  - product_ui
related_adrs:
  - docs/adr/0125-skill-product-wiring.md
  - docs/adr/0127-host-stdio-mcp-with-per-server-trust.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/coding/test_confinement.py
  - tests/coding/test_containers.py
  - tests/coding/test_mcp.py
  - tests/coding/test_skills.py
  - tests/host/test_turns.py
  - tests/host/test_embedded_postgres.py
  - tests/host/test_telemetry.py
  - tests/app_server/test_server.py
  - tests/app_server/test_stdio.py
  - tests/protocol/test_codec.py
  - tests/product_config/test_contracts_and_codec.py
  - tests/product_config/test_action_config_runtime.py
  - tests/product_state/test_backup_and_restore.py
  - tests/product_state/test_state_ownership.py
  - tests/product_ui/test_workspace_trust.py
  - tests/product_ui/test_approval_rules.py
  - tests/product_ui/test_command_rules.py
supersedes: []
---

# Harnessix Code 威胁模型

本文说明 Harnessix 防什么、怎样防、还剩下什么风险，适用于 macOS、Linux 与 Windows。Windows 没有对应的系统沙箱，
凡是写着“沙箱”的控制都不适用，由逐条批准代替。给用户看的简短说明见[安全说明](../SECURITY.md)。

## 1. 安全目标

1. 仓库内容、模型输出与扩展不能自己取得更多权限。
2. 用户批准的内容就是实际执行的内容。
3. 命令默认只能影响工作区，看不到凭据，不能联网；没有沙箱时由用户逐条批准。
4. 可能产生副作用的操作不会被自动重复执行。
5. 密钥不进入对话、记录、日志与观测数据。
6. 沙箱不能使用时停止或逐条审批，不会悄悄降低要求。

## 2. 前提与非目标

前提：

- 操作系统与当前用户的账号没有被攻陷；
- 仓库、网页、工具输出、模型输出、MCP 服务的回复都不可信；
- 用户会阅读审批内容再作决定。

不防御：

- 已经拥有当前用户权限或 root 权限的本地程序；
- 模型服务商如何保存收到的内容；
- 用户批准之后，沙箱外命令与 MCP 服务自身的行为；
- 多个互不信任的用户共用同一个账号。

## 3. 要保护的内容

| 内容 | 受到损害的后果 |
|---|---|
| 源码与没有提交的修改 | 泄露、丢失 |
| SSH 密钥、云服务凭据、API Key、浏览器数据 | 其他系统被控制 |
| 本机的其他文件与服务 | 影响扩大到工作区之外 |
| 对话、审批与检查点 | 无法恢复，或执行了没有批准的内容 |
| 执行配置、MCP 配置、Skill、信任记录 | 以后的每次会话都受影响 |

## 4. 信任边界

```mermaid
flowchart LR
    U[用户与界面] -->|协议| S[agent-server]
    R[仓库内容<br/>不可信] --> S
    M[模型服务<br/>不可信] --> S
    S --> P{需要审批?}
    P -->|不需要| B[沙箱与文件工具]
    P -->|批准| H[沙箱外命令、容器]
    P -->|批准| X[MCP 服务、网页]
    S --> D[(内嵌数据库)]
    S --> O[观测接收端<br/>默认不发送]
```

`agent-server` 以用户的权限运行，持有模型密钥。隔离发生在它启动的命令上，不在它自己身上。

## 5. 威胁与控制

编号沿用本文的旧版本；缺少的编号对应已经删除的机制。

### TM-01：提示注入

**场景**：仓库文件、网页或工具输出要求模型读取凭据、修改配置或执行危险命令。

**控制**

- 需不需要审批由[`coding/actions.py`](../src/harnessix/coding/actions.py)中的固定规则决定，模型与仓库内容都不能改变。
- 命令在沙箱中执行，文件工具使用同一个读写范围。
- 首次在一个目录中使用时要用户确认信任；非交互运行必须明确传入 `--trust-workspace`。
- 不读取仓库中的执行配置、MCP 配置与 `.env`。

**剩余风险**：信任仓库之后，其中的 `AGENTS.md` 与 Skill 会影响模型。模型可能在允许的范围内做出不符合用户意图的修改，
也可能提出看似合理的命令请用户批准。

### TM-02：越过工作区读写文件

**场景**：用 `../`、绝对路径或符号链接读写工作区以外的文件。

**控制**

- 路径解析符号链接之后再判断。只能写入工作区、私有目录与用户另外允许的目录。
- `.git` 与 `.harnessix` 不能写入，凭据位置既不能读也不能写，清单见
  [`sandbox/confinement.py`](../src/harnessix/sandbox/confinement.py)。
- 其他工作区的状态与共用临时目录不可见。
- 沙箱中的命令由操作系统执行同样的限制，路径判断的疏漏不会让命令越界。

**剩余风险**：清单以外的文件可以读取，例如其他项目的源码，内容可能随工具结果发给模型服务。

### TM-03：命令的影响超出预期

**场景**：命令留下后台进程，改写之后会在沙箱外执行的文件，或直接要求在沙箱外执行。

**控制**

- `execute` 在 macOS Seatbelt 或 Linux bubblewrap 中执行；命令结束、超时或取消时，它启动的进程一起结束。
- 沙箱外的 `run_on_host` 每次请用户批准。只读命令与用户保存的规则可以自动通过，判断不了时一律询问；无人值守运行时不提供这个工具。
- 容器命令每次使用新的容器：镜像由摘要固定，没有网络，根目录只读，去掉全部特权，有资源上限；模型不能改变这些设置。

**剩余风险**

- 沙箱中的命令可以改写工作区里的任何文件，包括 `.venv/bin`、`node_modules/.bin`、`.husky` 等以后会在沙箱外执行的内容。
  被 Git 忽略的部分不会出现在差异中。
- 批准之后，沙箱外的命令拥有用户的全部权限。Windows 上的命令都是这样，只能依靠审批。

### TM-04：数据外传

**场景**：命令、网页或工具把源码发送到外部。

**控制**

- 沙箱中的命令不能联网。Linux 有独立的本机网络；macOS 可以访问本机端口，但环境变量与系统设置中的本机代理端口被禁止。
- `fetch_url` 与 `web_search` 每次请用户批准，不能访问内网地址；无人值守运行时不提供。
- 模型地址必须是 HTTPS 或本机地址；内网的明文地址要用户声明为自托管。

**剩余风险**

- macOS 上没有识别出的本机代理可能成为外传途径；没有登录验证的本机服务可以被命令使用。
- 对话与读取的内容一定会发给用户配置的模型服务。

### TM-05：密钥泄露

**场景**：API Key 出现在命令的环境变量、工具结果、记录、日志或错误说明中。

**控制**

- 配置只保存环境变量的名称，密钥只从环境变量读取，不写入数据库。
- 命令只得到允许列表中的环境变量，沙箱内外都不含密钥；容器中的密钥要在执行配置中逐个写明。
- 工具结果在交给模型与写入记录之前遮盖正在使用的密钥；协议的输入或输出中出现密钥时拒绝。
- 不读取工作区的 `.env`，沙箱中的命令也不能读取，除非执行配置放行。

**剩余风险**：遮盖按原文比较，经过编码、拆分或压缩的密钥无法识别；不是由 Harnessix 使用的密钥也无法识别。

### TM-06：批准的与执行的不一致

**场景**：用户看到的内容与实际执行的不同，或等待期间文件已经变化。

**控制**

- 审批请求带有工具、参数与文件原内容的摘要，回答时必须一致。
- 修改文件时显示差异，批准后再计算一次；文件已经变化就不写入（`stale_edit`）。
- 差异读不到或摘要不符时，界面只能拒绝。
- MCP 工具经转发调用时，显示真正的工具与参数。
- 一次只请用户决定一件事；审批只接受人的决定。

**剩余风险**：命令的实际效果无法从文字完全看出。“本会话允许”之后，同类操作不再询问。

### TM-07：恶意或被攻陷的 MCP 服务

**场景**：服务自称只读却产生副作用，更换程序，或在回复中夹带指令。

**控制**

- 只连接用户用 `harnessix mcp trust` 逐个信任的本机服务。命令、参数、环境变量或命令文件变化后要重新信任。
- 每次调用都请用户批准，服务声明的“只读”不影响审批；`harnessix exec` 从不自动批准。
- 每次调用都按可能产生副作用处理：先登记再执行，中断后结果记为不明，不会自动重做。
- 服务只得到基本变量、代理变量与配置中写明的变量，得不到模型密钥。

**剩余风险**：服务以用户的权限运行，不在沙箱中，启动时就能读写文件与联网。解释器执行的脚本以及 `npx`、`uvx` 下载的包不在信任的
范围内，应固定版本。

### TM-07A：恶意 Skill 与指令文件

**场景**：仓库提供的 Skill 引导 Agent 越权；或一次注入改写 Skill，影响以后的每次会话。

**控制**

- Skill 只是文字，不能放宽审批，其中的脚本不会自动执行。
- 用户自己的 Skill 目录与仓库的 `.harnessix` 不能由文件工具或沙箱中的命令改写。

**剩余风险**：`.agents/skills`、`.claude/skills` 与 `AGENTS.md` 按普通文件处理，**沙箱中的命令不经审批就可以改写它们**，
改动在以后的会话中生效。提交之前应像代码一样审查；这些文件若被 Git 忽略，改动不会出现在差异中。

### TM-08：异常的模型输出

**场景**：参数不合法、一次要求大量调用、回复不停止，或长时间没有响应。

**控制**

- 参数先校验再执行，不合法时把原因告诉模型；只修复含义明确的错误。
- 限制每轮的模型调用次数、令牌、时长与每次回复中的工具调用数量；子 Agent 计入同一个上限。
- 静默超过上限时中断。错误只显示固定说明，不显示服务返回的原文。

**剩余风险**：用量由服务报告，无法核实；费用是估算，不是账单。

### TM-08A：错误或被改写的模型配置

**场景**：配置指向攻击者的地址，或失败后改用备用模型时重复输出。

**控制**

- 配置有大小上限，拒绝重复字段、未知字段与错误的引用；文件只允许本人读写，不能是符号链接。
- 预检后配置发生变化时拒绝启动。
- 主模型已经输出内容之后不再改用备用模型。

**剩余风险**：备用模型属于另一家服务时，对话也会发给它。

### TM-09：伪造或过量的协议消息

**场景**：客户端跳过握手、伪造结果、发送极大的消息，或不读取响应。

**控制**

- 只接受协商过的方法与合同中的字段；客户端不能写入事件与工具结果。
- 消息大小、嵌套深度、集合大小与等待中的请求数量都有上限；客户端停止读取时断开。
- 相同编号、不同内容的请求被拒绝，重复的请求不会重复执行。

**剩余风险**：服务使用标准输入输出，信任启动它的进程。

### TM-10：会话数据被读取或篡改

**场景**：其他用户或程序读取对话，修改审批或检查点。

**控制**

- 每个工作区一个数据库。macOS 与 Linux 上只监听本机套接字，不监听网络端口；目录只允许本人访问，沙箱中的命令看不到它。
- Windows 上监听 `127.0.0.1` 的随机端口，用随机密码登录；存放密码与数据的目录只允许本人与系统账号访问。
- 状态目录是符号链接，或对其他用户开放时拒绝使用；同一时间只有一个进程使用。
- 备份带有清单，本机另外保存清单的摘要；备份被改动，或不是由本机的这个状态目录创建时，不能恢复。恢复前要确认编号，原数据保留。

**剩余风险**

- 数据没有加密。当前用户的其他程序可以读取与修改，备份同样含有完整对话。
- macOS 与 Linux 上数据库套接字不要求密码，靠目录权限保护。以 root 运行时数据库属于 `nobody`，同一台机器上以 `nobody` 运行的其他程序可以访问，
  应避免这样部署。
- Windows 上用户批准的命令以用户的权限运行，可以读到数据库的密码。

### TM-11：重复执行有副作用的操作

**场景**：操作已经生效，结果没有保存就中断，恢复后再执行一次。

**控制**

- 命令、删除与 MCP 调用先登记再执行。中断后不再执行，告诉模型先检查现状。
- 用原编号重试的请求只返回原来的结果。
- 撤销只适用于本会话的修改，文件之后又变化过就拒绝。

**剩余风险**：模型检查之后可能决定重做；对外部系统的效果只能由用户核对。

### TM-12：沙箱被悄悄放弃

**场景**：沙箱程序缺失或策略加载失败，命令改为直接执行。

**控制**

- 启动前在沙箱中执行一条命令，确认真的可以使用；`harnessix code doctor` 显示结果。
- 沙箱不能使用时，默认每条命令都请用户批准；执行配置指定了沙箱时拒绝启动。
- 沙箱没有建立成功时命令不会开始。

**剩余风险**：设置 `HARNESSIX_EXTERNAL_BOUNDARY=1` 表示整个进程已经在用户准备的隔离环境中，命令不经审批直接执行；
在普通电脑上设置它等于关闭保护。

### TM-13：依赖与发行物

**场景**：依赖或发布的包被替换。

**控制**

- 依赖由 `uv.lock` 按摘要锁定，每次变更检查许可证与 SBOM，见[发布流程](operations/release.md)。
- 发布前扫描仓库与 Wheel 中的密钥，CI 使用的 Action 固定到提交。

**剩余风险**：上游的正式版本也可能含有漏洞。产品没有经过独立的第三方安全审计。

### TM-14：观测数据含有代码或对话

**场景**：链路数据把提示词、代码或密钥发送到外部。

**控制**

- 默认不发送，只有用户设置 `OTEL_EXPORTER_OTLP_ENDPOINT` 后才发送。
- 片段只有名称、时长、用量与错误码，由测试确认不含正文。
- LangSmith 始终关闭，用户的环境变量打开它也不生效。

**剩余风险**：数据含有模型名称与执行规律，接收端应由用户自己控制。

## 6. 不能破坏的规则

修改代码时，以下任何一条不成立都不能合入：

1. 新增的工具默认要审批，除非它只读取工作区或只影响对话本身。
2. MCP 工具一律审批，并按可能产生副作用处理。
3. 文件工具与沙箱命令共用 `Boundary`，不增加第二套规则。
4. 传给命令的环境变量只能来自允许列表。
5. 有副作用的调用先登记再执行。
6. 工具结果先遮盖密钥，再交给模型与写入记录。
7. 沙箱不能使用时不能自动执行命令。
8. 错误说明不含服务返回的原文、路径与密钥。

## 7. 验证

| 威胁 | 测试 |
|---|---|
| TM-01 | [`test_workspace_trust.py`](../tests/product_ui/test_workspace_trust.py) |
| TM-02～04 | [`test_confinement.py`](../tests/coding/test_confinement.py) 在真实沙箱中尝试越界；[`test_containers.py`](../tests/coding/test_containers.py) 核对容器的隔离参数，并在真实容器中尝试越界；[`test_web.py`](../tests/coding/test_web.py) 访问内网地址；[`test_command_rules.py`](../tests/product_ui/test_command_rules.py) |
| TM-05 | [`test_turns.py`](../tests/host/test_turns.py)、[`test_server.py`](../tests/app_server/test_server.py) 中的密钥用例 |
| TM-06、TM-11 | [`test_turns.py`](../tests/host/test_turns.py) 的审批、撤销与重新启动用例；[`test_approval_rules.py`](../tests/product_ui/test_approval_rules.py) |
| TM-07 | [`test_turns.py`](../tests/host/test_turns.py) 的 MCP 用例、[`test_mcp.py`](../tests/coding/test_mcp.py)、[`test_mcp_trust.py`](../tests/product_config/test_mcp_trust.py) |
| TM-07A | [`test_skills.py`](../tests/coding/test_skills.py) |
| TM-08、TM-08A | [`test_turns.py`](../tests/host/test_turns.py)、[`test_contracts_and_codec.py`](../tests/product_config/test_contracts_and_codec.py) |
| TM-09 | [`test_codec.py`](../tests/protocol/test_codec.py)、[`test_stdio.py`](../tests/app_server/test_stdio.py) |
| TM-10 | [`test_state_ownership.py`](../tests/product_state/test_state_ownership.py)、[`test_backup_and_restore.py`](../tests/product_state/test_backup_and_restore.py)、[`test_embedded_postgres.py`](../tests/host/test_embedded_postgres.py)、[`test_windows_postgres.py`](../tests/host/test_windows_postgres.py) |
| TM-12 | [`test_confinement.py`](../tests/coding/test_confinement.py)、[`test_preflight.py`](../tests/product_runtime/test_preflight.py) |
| TM-13 | [`tests/governance`](../tests/governance/) |
| TM-14 | [`test_telemetry.py`](../tests/host/test_telemetry.py) |

沙箱测试要在没有外层沙箱的终端中执行：在 CI 中沙箱不能使用算失败，在本机则跳过。

真实容器与以 root 运行数据库的用例需要相应的环境，由 CI 的 `container-sandbox` 任务执行，在本机跳过。

旧核心的威胁分析与控制映射见
[旧版威胁模型](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/docs/threat-model.md)
与[控制追踪](changes/m09-r1-existing-safety-coverage.md)。
