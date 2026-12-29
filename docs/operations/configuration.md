---
doc_type: deployment-design
status: current
version: 16
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - deployment
  - product_config
  - product_runtime
  - product_ui
  - host
related_adrs:
  - docs/adr/0075-provider-profile-secret-and-safe-fallback.md
  - docs/adr/0081-single-coding-agent-product-boundary.md
  - docs/adr/0111-native-process-sandbox-backends.md
  - docs/adr/0113-sandboxed-command-approval-and-host-escalation.md
  - docs/adr/0127-host-stdio-mcp-with-per-server-trust.md
  - docs/adr/0128-host-command-approval-rules.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/product_config/test_contracts_and_codec.py
  - tests/product_config/test_action_config_runtime.py
  - tests/product_config/test_action_contracts.py
  - tests/product_config/test_wizard.py
  - tests/product_config/test_zero_config.py
  - tests/product_runtime/test_config_cli.py
  - tests/product_runtime/test_preflight.py
  - tests/product_runtime/test_server.py
  - tests/host/test_models.py
  - tests/host/test_workplace.py
  - tests/product_ui/test_cli.py
  - tests/product_ui/test_approval_rules.py
  - tests/product_ui/test_state_store.py
  - tests/product_ui/test_workspace_trust.py
supersedes: []
---

# Harnessix Code配置参考

## 1. 两份配置

| 配置 | 决定什么 | 没有时 |
|---|---|---|
| 产品配置（`ProductConfigV2`） | 模型服务、模型参数、密钥来自哪个环境变量 | 不能启动，先运行 `harnessix code configure` |
| 执行配置（`ProductActionConfigV1`） | Agent 能否修改文件，命令在哪里执行、有什么上限 | 用户入口按本机沙箱情况自动决定 |

```mermaid
flowchart LR
    File[产品配置] --> Preflight[启动前检查与 doctor]
    ActionFile[执行配置] --> Preflight
    Env[密钥环境变量] --> Preflight
    CLI[命令行：工作区、状态目录、模型配置] --> Preflight
    Preflight --> Server[agent-server]
    Server --> Models[模型]
    Server --> Workplace[读写范围、沙箱、容器]
```

配置只在启动时读取，修改后需要重新启动。

## 2. 已经取消的配置

`harnessix serve` 与 `harnessix worker` 已经删除，`HARNESSIX_DATABASE_PATH`、`HARNESSIX_EXECUTION_MODE`、
`HARNESSIX_HOST`、`HARNESSIX_PORT` 等环境变量不再有作用。旧数据的处理见[归档手册](legacy-action-archive.md)。

## 3. 用户配置与状态文件总览

### 3.1 文件一览

下表中的 `~` 是用户主目录：macOS 与 Linux 上是 `$HOME`。
`<状态根>` 是客户端状态根：命令行 `--state-directory` 优先，其次环境变量 `HARNESSIX_PRODUCT_STATE_DIRECTORY`，两者都没有时是
`~/.harnessix/workspaces/<Workspace指纹>`（指纹的算法见第17节）。

| 文件 | 位置 | 写入方 | 用户能否手工编辑 | 读取时机 | `spec_version` | 字段说明 |
|---|---|---|---|---|---|---|
| Product Config | `~/.harnessix/config.json`；`--config` 或 `HARNESSIX_PRODUCT_CONFIG` 可指定其他路径 | `harnessix code configure`（向导）或用户 | 可以；改后先运行 `harnessix code doctor` | `harnessix code`、`harnessix exec`、`doctor`、`agent-server` 每次启动 | `harnessix.product-config/v2` | 第4.2～4.7节 |
| Product Action Config | 没有默认文件；只有 `--action-config` 或 `HARNESSIX_PRODUCT_ACTION_CONFIG` 给出路径时才读取 | 用户 | 可以；但改动任一字段后必须重新计算其中的摘要字段 | 每次启动 | `harnessix.product-action-config/v1` | 第4.8节 |
| MCP 配置 | `~/.harnessix/mcp.json` | 用户 | 可以 | `harnessix mcp list`、`harnessix mcp trust`、`doctor`、每次会话启动 | 无 | 第13节 |
| MCP 信任记录 | `~/.harnessix/mcp-trust.json` | `harnessix mcp trust`、`harnessix mcp untrust` | 不应手工编辑：指纹由产品计算 | `harnessix mcp list`、`doctor`、每次会话启动 | `harnessix.mcp-trust/v1` | 第14节 |
| Workspace 信任记录 | `~/.harnessix/trusted-workspaces.json` | 用户在首次运行的信任询问中回答 `y` 后由产品写入 | 可以删除条目以撤销信任 | `harnessix code`、`harnessix exec` 启动前 | `harnessix.trusted-workspaces/v1` | 第15节 |
| 命令免询问规则 | `<状态根>/approval-rules.json` | 终端界面审批沙箱外命令时选择“以后不再询问”；`harnessix code approvals --remove <序号>` | 可以删除条目；新增规则应通过终端界面 | 终端界面每次审批沙箱外命令时 | `harnessix.approval-rules/v1` | 第16节 |
| 客户端恢复状态 | `<状态根>/client-state.json` | 终端界面 | 不可以：文件带完整性摘要，改动后终端界面拒绝打开 | `harnessix code` 启动与运行期间 | `harnessix.client-state/v1` | 第17节 |

产品写出的 `mcp-trust.json`、`trusted-workspaces.json`、`approval-rules.json` 与 `client-state.json` 都以“先写同目录临时文件、再原子替换”的方式写入，
文件权限 0600，父目录不存在时按 0700 创建；`trusted-workspaces.json`、`mcp-trust.json`、`approval-rules.json` 的“读出、修改、写回”
持有同目录下 `<文件名>.lock` 的排他锁，最多等待 10 秒，超时时本次写入失败（`PrivateJsonBusy`），原文件不变。
`<状态根>/runtime` 是服务端的状态目录，其中的 `postgres/` 是内嵌数据库，保存会话、审批与检查点，不属于用户配置。

### 3.2 环境变量

| 环境变量 | 作用 | 取值与缺省 |
|---|---|---|
| `HARNESSIX_PRODUCT_CONFIG` | Product Config 文件路径 | 命令行 `--config` 优先；未设置或为空字符串时使用 `~/.harnessix/config.json`；相对路径按当前目录转为绝对路径 |
| `HARNESSIX_PRODUCT_ACTION_CONFIG` | Product Action Config 文件路径 | 命令行 `--action-config` 优先；未设置或为空字符串时使用内建配置（第12.1节）；相对路径按当前目录转为绝对路径 |
| `HARNESSIX_PRODUCT_STATE_DIRECTORY` | 客户端状态根 | 命令行 `--state-directory` 优先；未设置或为空字符串时使用 `~/.harnessix/workspaces/<Workspace指纹>`；设置后所有 Workspace 共用这一个目录 |
| `HARNESSIX_TRUST_WORKSPACE` | 本次运行把 Workspace 视为已信任 | 只有值为 `1` 时生效：不询问，也不写入 `trusted-workspaces.json`；`harnessix exec --trust-workspace` 效果相同 |
| `HARNESSIX_ZERO_CONFIG_ACTIONS` | 是否自动提供命令工具 | 只有值为 `0` 时关闭：没有执行配置时 Agent 不能执行命令，仍然可以修改文件 |
| `secret_sources[].environment_variable` 指定的变量（向导默认 `MODEL_API_KEY`） | 模型服务的 API Key | 只含 ASCII 可见字符（码位 33～126，即不含空格与换行），长度 4 个字符到 16 KiB；声明 `pricing: "free"` 的自托管端点至少 16 个字符，否则报 `self_hosted_key_too_short`。同时设置了 `OPENAI_CUSTOM_HEADERS`（`openai_chat`）或 `ANTHROPIC_CUSTOM_HEADERS`（`anthropic`）时拒绝。不满足时 `product_provider_secrets` 检查失败，错误码 `secret_unavailable` |
| `HARNESSIX_EXTERNAL_BOUNDARY` | 启动方声明整个进程已经在隔离的容器中 | 只有值为 `1` 时生效；执行配置使用 `external_boundary` 时必须设置，否则报 `external_boundary_unasserted` |
| `TAVILY_API_KEY` | 网页搜索 | 设置后 Agent 多一个 `web_search` 工具，每次使用都需要批准 |
| `OTEL_EXPORTER_OTLP_ENDPOINT`、`OTEL_EXPORTER_OTLP_HEADERS` | 把链路与指标发送到你的 Collector | 不设置时不发送；见[观测](../modules/observability.md) |

产品不读取 `.env` 文件；[`.env.example`](../../.env.example) 只列出变量名。

## 4. Product Config v2

### 4.1 最小结构示例

以下示例不包含Secret值。Provider、Profile和Secret Source数组必须按各自ID或名称排序：

```json
{
  "active_profile": "primary",
  "profiles": [
    {
      "capabilities": {
        "parallel_tool_calls": true,
        "streaming_usage": true,
        "tool_calls": true
      },
      "fallback_profiles": [],
      "io_timeout_seconds": 30.0,
      "max_attempts": 2,
      "max_chunks": 10000,
      "max_frame_bytes": 262144,
      "max_output_tokens": 4096,
      "max_request_bytes": 2097152,
      "max_response_bytes": 2097152,
      "model": "example-model",
      "profile_id": "primary",
      "provider_id": "primary-provider",
      "required_capabilities": {
        "parallel_tool_calls": false,
        "streaming_usage": true,
        "tool_calls": true
      },
      "retry_delay_seconds": 0.5,
      "timeout_seconds": 120.0
    }
  ],
  "providers": [
    {
      "base_url": "https://api.example.com/v1",
      "credential": {
        "name": "primary-api-key",
        "version": "env-v1"
      },
      "kind": "openai_chat",
      "output_token_parameter": "max_completion_tokens",
      "provider_id": "primary-provider"
    }
  ],
  "secret_sources": [
    {
      "environment_variable": "MODEL_API_KEY",
      "secret": {
        "name": "primary-api-key",
        "version": "env-v1"
      }
    }
  ],
  "spec_version": "harnessix.product-config/v2"
}
```

POSIX上应执行：

```bash
chmod 600 ./private/product-config.json
export MODEL_API_KEY='<由Secret系统注入>'
```

配置只保存密钥的名称、版本与环境变量名。密钥的值只在进程内存中，不写入配置、数据库与日志。

### 4.2 位置、写入方与读取规则

- **位置**：`harnessix code`、`harnessix code doctor` 与 `harnessix exec` 按“命令行 `--config` > 环境变量
  `HARNESSIX_PRODUCT_CONFIG` > `~/.harnessix/config.json`”确定路径；
  `agent-server` 只接受显式 `--config`。
- **写入方**：`harnessix code configure` 按第11节的参数生成单 Provider、单 Profile 的文件，并写成规范 JSON（键按字母排序、
  两格缩进、UTF-8、以换行结尾，取默认值的可选字段不写出）。用户也可以手工编写，手工文件不要求规范格式，但必须满足本节全部约束。
- **读取**：每次启动都重新读取并完整校验，运行中的进程不会感知文件变化。读取规则如下，任一项不满足即启动失败：

| 检查 | 不满足时的错误码 | 说明 |
|---|---|---|
| 文件存在 | `product_config_missing` | 预检建议运行 `harnessix code configure`（`run_configure`） |
| 父目录可解析、路径不是 `.` 或 `..` | `product_config_unavailable` | |
| POSIX：普通文件、属于当前用户、硬链接数为 1、Group 与 Other 没有任何权限（0600 或更严） | `product_config_permissions` | Windows 不做这项检查 |
| 不超过 256 KiB、非空、不含 NUL 字节 | `product_config_size` | |
| 读取前后文件的身份与元数据没有变化 | `product_config_changed` | `product_config_unavailable` 与 `product_config_changed` 在 2 秒内自动重试 |
| 严格 UTF-8；合法 JSON；根是对象；没有重复键；没有 `NaN`/`Infinity`；嵌套深度不超过 32；节点总数不超过 20,000 | `product_config_invalid` | |
| `spec_version` 等于 `harnessix.product-config/v2`，且满足第4.3～4.7节的全部字段与跨字段约束 | `product_config_invalid` | 错误消息固定为“产品配置JSON或领域契约无效”，不指出具体字段 |
| `spec_version` 以 `harnessix.product-config/` 开头时，必须是 v2 | `product_config_version_unsupported` | 配置由其他版本的 Harnessix 写入（包括旧版本的 v1，ADR 0200）；只看版本标记，不解析其余字段。预检修复动作 `regenerate_config`：运行 `harnessix code configure` 重新生成 v2 配置。缺少 `spec_version` 或是其他前缀时仍报 `product_config_invalid` |

字段的通用规则：未知字段一律拒绝；类型严格匹配（例如整数字段不接受 `4096.0` 或 `"4096"`，布尔字段只接受 `true`/`false`）；
标有“默认”的字段可以省略，省略即取默认值；标有“必填”的字段省略时整份配置无效。

### 4.3 顶层字段

| 键 | 类型 | 必填/默认 | 允许值 | 含义 |
|---|---|---|---|---|
| `spec_version` | 字符串 | 必填 | `harnessix.product-config/v2` | 格式版本；其他值（包括省略）一律按无效处理 |
| `active_profile` | 字符串 | 必填 | `^[a-z][a-z0-9_-]{0,63}$`，且必须是 `profiles` 中某项的 `profile_id` | 默认使用的 Profile；命令行 `--profile` 只覆盖本次运行，不修改文件 |
| `secret_sources` | 数组 | 必填 | 1～32 项，按 `secret.name` 升序且名称不重复；同一个环境变量只能出现一次 | 凭据从哪个环境变量读取，见第4.4节 |
| `providers` | 数组 | 必填 | 1～16 项，按 `provider_id` 升序且不重复 | 模型服务端点，见第4.5节 |
| `profiles` | 数组 | 必填 | 1～32 项，按 `profile_id` 升序且不重复 | 模型使用方式，见第4.6节 |
| `workspace_read_timeout_seconds` | 整数，单位秒 | 默认不设置 | 1～60 | 一次读取或搜索（`ls`、`read_file`、`glob`、`grep`）最多多久，超过时只有这一次调用失败（`tool_timeout`）。不设置时不另外限制；向导对自托管端点写入 20 |
| `completion_guard` | 布尔 | 默认 `false` | | 模型没有调用工具就停下时，总会检查它是否被截断、为空、把工具调用写成正文或只宣布了下一步，并提示它继续。为 `true` 时交互会话也从严检查：还没有修改过文件、结尾句仍有打算时也确认一次，提示次数由 2 次增加到 6 次。`harnessix exec` 总是从严 |
| `compaction` | 字符串 | 默认 `half_window` | `half_window`、`third_window` | 上下文用到窗口的一半或三分之一时压缩。只有主模型与全部备用模型都声明了 `context_window_tokens` 时才生效，按其中最短的窗口计算；否则由 dcode 按模型名称决定 |
| `service_failure_retries` | 整数，单位次 | 默认不设置 | 0～20 | 模型请求因网络中断、限流或服务端错误失败后最多自动重试的次数。设置后一次请求最多尝试 N+1 次，取代 Profile 的 `max_attempts`；`0` 表示不自动重试 |

### 4.4 `secret_sources[]`

每项声明一份凭据从哪个环境变量读取。文件中只有变量名，不保存凭据的值。

| 键 | 类型 | 必填/默认 | 允许值 | 含义 |
|---|---|---|---|---|
| `secret` | 对象 | 必填 | 见下两行 | 凭据引用；`providers[].credential` 必须与它的 `name`、`version` 完全相同 |
| `secret.name` | 字符串 | 必填 | `^[A-Za-z][A-Za-z0-9_.-]{0,127}$` | 凭据名称（向导默认 `model-api-key`） |
| `secret.version` | 字符串 | 必填 | 1～128 个字符的非空单行文本 | 凭据版本（向导默认 `environment-v1`）；轮换凭据时提高版本，旧进程不会自动换用新值 |
| `environment_variable` | 字符串 | 必填 | `^[A-Z_][A-Z0-9_]{0,127}$` | 保存 API Key 的环境变量名（向导默认 `MODEL_API_KEY`），值的要求见第3.2节 |

### 4.5 `providers[]`

| 键 | 类型 | 必填/默认 | 允许值 | 含义 |
|---|---|---|---|---|
| `provider_id` | 字符串 | 必填 | `^[a-z][a-z0-9_-]{0,63}$` | 配置内的稳定标识（向导默认 `primary`） |
| `kind` | 字符串 | 必填 | `openai_chat`、`anthropic` | 协议：OpenAI Chat Completions 及兼容端点，或 Anthropic Messages |
| `base_url` | 字符串 | 必填 | 不超过 2048 个字符；`https://`，或本机回环（`127.0.0.1`、`localhost`、`::1`）的 `http://`；`self_hosted` 为 `true` 时内网主机也可以用 `http://`；不得包含用户名密码、查询串、`#` 片段或空白字符 | 端点地址；末尾的 `/` 被去掉。内网主机指私网 IP（`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`100.64.0.0/10`、`fc00::/7`）、不带点的单段主机名，或以 `.local`、`.lan`、`.internal`、`.intranet`、`.home.arpa` 结尾的主机名 |
| `credential` | 对象 `{name, version}` | 必填 | 与某条 `secret_sources[].secret` 完全相同 | 本端点使用的凭据 |
| `output_token_parameter` | 字符串 | 默认不设置 | `max_completion_tokens`、`max_tokens` | 输出上限在请求中使用的参数名。`openai_chat` 不设置时发送 `max_completion_tokens`；声明了 `thinking_protocol` 时必须是 `max_tokens`；`anthropic` 不得设置 |
| `thinking_protocol` | 字符串 | 默认不设置 | `dashscope_enable_thinking`、`deepseek_thinking_type`、`vllm_chat_template` | 端点的思考开关格式：DashScope 的 `enable_thinking`、DeepSeek 的 `thinking.type`、vLLM 的 `chat_template_kwargs.enable_thinking`。不设置时不发送任何思考参数；只用于 `openai_chat` |
| `omit_tool_choice` | 布尔 | 默认 `false` | | 为 `true` 时请求不发送 `tool_choice`，用于强制工具选择不可靠的端点；只用于 `openai_chat` |
| `normalize_tool_arguments` | 布尔 | 默认 `false` | | 为 `true` 时，模型把数组或对象参数写成 JSON 字符串的情况按工具 Schema 还原后再校验（向导总是写入 `true`） |
| `repair_tool_arguments` | 布尔 | 默认 `false` | | 为 `true` 时，工具参数 JSON 畸形先修复转义与控制字符；仍不合法时只拒绝这一次调用，Turn 继续（向导对自托管端点写入 `true`） |
| `stable_prompt_prefix` | 布尔 | 默认 `false` | | 不再生效，只为读取已有配置保留：现在请求的开头总是固定不变 |
| `compact_tool_results` | 布尔 | 默认 `false` | | 不再生效，只为读取已有配置保留：工具结果现在就是文本 |
| `pricing` | 字符串 | 默认 `unknown` | `unknown`、`free` | 费用声明：`free` 按 0 元计。只有本机回环端点或 `self_hosted` 为 `true` 的内网端点可以声明 `free` |
| `self_hosted` | 布尔 | 默认 `false` | | 声明这是用户自己的内网自托管端点（局域网推理服务器）；只有内网或本机回环主机可以声明。本机回环端点不需要声明 |
| `proxy_url` | 字符串 | 默认不设置 | `^http://(127\.0\.0\.1\|localhost\|\[::1\]):端口$`（只允许本机 HTTP 代理，不带账号） | 模型请求使用的代理。不设置时依次使用 `HTTPS_PROXY`/`HTTP_PROXY`（遵守 `NO_PROXY`），都没有则直连；本机回环与已声明的内网端点总是直连 |

### 4.6 `profiles[]`

| 键 | 类型 | 必填/默认 | 允许值 | 含义 |
|---|---|---|---|---|
| `profile_id` | 字符串 | 必填 | `^[a-z][a-z0-9_-]{0,63}$` | 配置内的稳定标识（向导默认 `primary`） |
| `provider_id` | 字符串 | 必填 | 必须是 `providers` 中某项的 `provider_id` | 使用哪个端点 |
| `model` | 字符串 | 必填 | 1～256 个字符，只允许字母、数字及 `_.:/-` | 发给端点的模型名 |
| `capabilities` | 对象 | 默认三项均为 `true` | 见本节下方 `capabilities` 表 | 模型具备的能力 |
| `required_capabilities` | 对象 | 默认 `tool_calls=false`、`parallel_tool_calls=false`、`streaming_usage=true` | 同上 | 本 Profile 要求的能力；本 Profile 及其回退链上的每个候选的 `capabilities` 都必须满足它 |
| `fallback_profiles` | 字符串数组 | 默认 `[]` | 最多 5 项，不重复，不包含自身，每项必须是已有的 `profile_id` | 本 Profile 失败时依次改用的 Profile；切换条件见本节末尾 |
| `max_output_tokens` | 整数，单位 Provider 报告的 Token | 默认 4096 | 1～1,000,000 | 单次响应的输出上限，按 `output_token_parameter` 发送 |
| `context_window_tokens` | 整数，单位 Provider 报告的 Token | 默认不设置 | 8192～2,097,152，且大于 `2 × (max_output_tokens + 1536)` | 模型的上下文窗口，决定何时压缩（见第4.3节 `compaction`） |
| `timeout_seconds` | 数，单位秒 | 默认 120 | 大于 0，不超过 3600 | 一次模型请求的总时限 |
| `io_timeout_seconds` | 数，单位秒 | 默认 30 | 大于 0，不超过 300 | 连接与写入的时限，以及流式响应的静默上限：工具调用开始之前连续这么久没有收到任何字节按读取超时处理；工具调用开始之后只受 `timeout_seconds` 约束（ADR 0166） |
| `max_attempts` | 整数，单位次 | 默认 2 | 1～6 | 没有设置顶层 `service_failure_retries` 时使用，但至少尝试 6 次。回退链上各 Profile 的 `max_attempts` 合计不超过 32 |
| `retry_delay_seconds` | 数，单位秒 | 默认 0.5 | 0～10 | 首次重试前的等待，之后逐次加倍，最长 60 秒；服务给出 `Retry-After` 时遵守它 |
| `max_request_bytes` | 整数，单位字节 | 默认 2,097,152（2 MiB） | 1024～16,777,216（16 MiB） | 不再生效，只为读取已有配置保留 |
| `max_response_bytes` | 整数，单位字节 | 默认 2,097,152（2 MiB） | 1024～16,777,216（16 MiB） | 不再生效，只为读取已有配置保留 |
| `max_frame_bytes` | 整数，单位字节 | 默认 262,144（256 KiB） | 128～1,048,576（1 MiB） | 不再生效，只为读取已有配置保留 |
| `max_chunks` | 整数，单位个 | 默认 10,000 | 1～100,000 | 不再生效，只为读取已有配置保留 |
| `thinking` | 字符串 | 默认不设置 | `tool_steps`、`every_step`、`off` | 思考模式：`tool_steps` 只在提供工具的请求思考（摘要与收尾回复不思考），`every_step` 每个请求都思考，`off` 不思考。不设置时：所用 Provider 声明了 `thinking_protocol` 则为 `tool_steps`，否则为 `off`。Provider 没有 `thinking_protocol` 时只能不设置或设为 `off` |
| `thinking_effort` | 字符串 | 默认不设置 | `low`、`medium`、`high` | 思考强度档位；只有 Provider 的 `thinking_protocol` 是 `dashscope_enable_thinking` 且 `thinking` 不是 `off` 时才允许；与 `thinking_budget_tokens` 只能设置一个。DashScope 上 `high` 不发送参数（即服务端默认的最强档） |
| `thinking_budget_tokens` | 整数，单位 Provider 报告的 Token | 默认不设置 | 256～262,144，且小于 `max_output_tokens` | 思考 Token 上限；协议条件与 `thinking_effort` 相同 |

`capabilities` 与 `required_capabilities` 的字段：

| 键 | 类型 | 默认 | 含义 |
|---|---|---|---|
| `tool_calls` | 布尔 | `true`（`required_capabilities` 中为 `false`） | 支持工具调用 |
| `parallel_tool_calls` | 布尔 | `true`（`required_capabilities` 中为 `false`） | 支持一次回复多个工具调用；为 `true` 时 `tool_calls` 也必须为 `true` |
| `streaming_usage` | 布尔 | `true` | 流式响应报告用量；只允许 `true` |

实际会思考（按上面的规则 `thinking` 不是 `off`）的 Profile 另有三项下限：`max_output_tokens` 不小于 16384，`max_chunks` 不小于
`max_output_tokens`，`max_response_bytes` 不小于 `128 × max_output_tokens`。

三项下限仍会检查，即使其中的帧数与字节上限已经不再限制传输。

选择 `third_window` 时每次请求更小，但压缩更频繁，每次都要等待一次摘要，只建议用于有累计 Token 预算的无人值守任务。

**备用模型**：主模型重试之后仍然失败，并且还没有输出任何内容时，依次改用 `fallback_profiles`。适用的失败是请求被拒绝、
限流、服务不可用与超时。已经输出过内容时不切换，否则你会看到两份不同的回复。

### 4.7 跨字段约束

字段各自合法之后，产品按以下顺序检查整份配置，第7～13项按 `profiles` 的顺序对每个 Profile 依次检查；同时违反多条时只报告最先失败的一条。所有违反都以 `product_config_invalid`
拒绝，下表的“内部原因”只出现在合同校验异常中，用于对照排查，不会显示在 `doctor` 报告里。

| 顺序 | 约束 | 内部原因 |
|---|---|---|
| 1 | `secret_sources` 按 `secret.name` 升序且不重复 | Secret Source必须按名称排序且唯一 |
| 2 | 同一个 `environment_variable` 只出现在一条 `secret_sources` 中 | 环境变量只能定位一个Secret引用 |
| 3 | `providers` 按 `provider_id` 升序且不重复 | Provider必须按ID排序且唯一 |
| 4 | `profiles` 按 `profile_id` 升序且不重复 | Profile必须按ID排序且唯一 |
| 5 | `active_profile` 是已有的 Profile | 活动Profile不存在 |
| 6 | 每个 Provider 的 `credential` 与某条 `secret_sources[].secret` 的名称和版本都相同 | Provider Secret引用不存在或版本不一致 |
| 7 | `provider_id` 指向已有的 Provider | Profile Provider引用不存在 |
| 8 | 思考设置与 Provider 的 `thinking_protocol` 相容（见第4.6节 `thinking`、`thinking_effort`、`thinking_budget_tokens`） | Profile思考模式要求Provider声明已求证的思考协议；思考强度与思考Token上限要求思考协议支持，且没有关闭思考；思考强度与思考Token上限只能设置一个；思考Token上限必须低于单次输出上限 |
| 9 | 实际会思考的 Profile 满足三项下限 | 思考模式的推理计入输出上限，Profile输出上限至少16384；思考模式的SSE帧数与响应字节上限不足以容纳输出上限 |
| 10 | `fallback_profiles` 中的每项都是已有的 Profile | Fallback Profile引用不存在 |
| 11 | 按深度优先展开回退关系，没有环，同一 Profile 不出现两次 | Fallback Profile存在环；Fallback Profile展开后重复 |
| 12 | 展开后的链不超过 6 个 Profile，链上 `max_attempts` 合计不超过 32 | Fallback链超过Profile或尝试账本上限 |
| 13 | 链上每个候选（含自身）的 `capabilities` 满足本 Profile 的 `required_capabilities` | Fallback候选不能满足首选Profile要求能力 |

单个对象内的约束在上述检查之前进行，例如 `anthropic` 设置了 `output_token_parameter`、`thinking_protocol`、`omit_tool_choice`
或 `compact_tool_results`；声明 `thinking_protocol` 但 `output_token_parameter` 不是 `max_tokens`；公网端点声明 `self_hosted` 或
`pricing: "free"`；`context_window_tokens` 不大于 `2 × (max_output_tokens + 1536)`；`parallel_tool_calls` 为 `true` 而
`tool_calls` 为 `false`。

### 4.8 Product Action Config v1

执行配置决定 Agent 能否修改文件，以及命令在哪里执行。它没有默认文件：只有命令行 `--action-config`
或环境变量 `HARNESSIX_PRODUCT_ACTION_CONFIG` 给出路径时才读取（命令行优先）；两者都没有时按第12.1节自动决定。
文件与它的上级目录不能位于工作区内。

下面的文件不允许修改文件，也不提供命令：

```json
{
  "config_sha256": "5a0a445b65380e1f6e532e218096ae3bbb149a15e9e86b5ed0cece707d4048ac",
  "process_profiles": [],
  "spec_version": "harnessix.product-action-config/v1",
  "workspace_patch_enabled": false
}
```

该摘要与示例正文精确绑定；修改任一字段后必须重新计算。文件中的摘要字段（顶层 `config_sha256` 与每个 Profile 的
`profile_sha256`）都是“除该摘要字段外的全部内容”按规范 JSON（键排序、无空白、保留非 ASCII 字符）计算的 SHA-256，与内容不符时整份配置无效。
当前没有 Action 配置向导，用合同构造函数生成文件最可靠，例如一个 Linux 沙箱内的 Shell Profile：

```python
from pathlib import Path

from harnessix.product_config.action_codec import canonical_product_action_config_bytes
from harnessix.product_config.action_contracts import (
    build_product_action_config,
    build_product_native_process_profile,
)

shell = build_product_native_process_profile(
    profile_id="shell",
    version="example/1",
    description="在本机沙箱中运行 Shell 命令",
    backend="bubblewrap",
    program="/bin/bash",
    arguments=("-c",),
    timeout_seconds=600,
)
config = build_product_action_config(native_process_profiles=(shell,))
Path("actions.json").write_bytes(canonical_product_action_config_bytes(config))
```

生成的文件如下（POSIX 上写出后还要 `chmod 600 actions.json`，见读取规则）：

```json
{
  "config_sha256": "d04ceadde91443bc005176621e751257a35c358a603bab253a13251a4dbd0638",
  "native_process_profiles": [
    {
      "arguments": [
        "-c"
      ],
      "backend": "bubblewrap",
      "description": "在本机沙箱中运行 Shell 命令",
      "max_output_bytes": 1048576,
      "profile_id": "shell",
      "profile_sha256": "d58528c8257e300e0e8115a376e9b3cbb3af50a2aaf12e54f2f6d504a6b7a6ec",
      "program": "/bin/bash",
      "spec_version": "harnessix.product-native-process-profile/v1",
      "timeout_seconds": 600,
      "version": "example/1",
      "workspace_mode": "read_write"
    }
  ],
  "process_profiles": [],
  "spec_version": "harnessix.product-action-config/v1",
  "workspace_patch_enabled": true
}
```

**读取规则**与 Product Config 相同（第4.2节：256 KiB、严格 UTF-8、深度 32、节点 20,000、拒绝重复键、POSIX 私有文件、读取前后无变化），
错误码换成 Action 前缀：`product_action_config_unavailable`（含文件不存在）、`product_action_config_permissions`、
`product_action_config_size`、`product_action_config_changed`、`product_action_config_invalid`（JSON、版本或合同无效，消息固定为
“Product Action配置JSON或领域契约无效”）。指定的文件不能读取时启动失败，不会改用自动决定的配置。

**顶层字段**

| 键 | 类型 | 必填/默认 | 允许值 | 含义 |
|---|---|---|---|---|
| `spec_version` | 字符串 | 必填 | `harnessix.product-action-config/v1` | 格式版本；其他值一律无效 |
| `workspace_patch_enabled` | 布尔 | 默认 `true` | | 是否允许修改文件（`write_file`、`edit_file`、`delete`、`undo_edit`），每次显示差异后由你批准 |
| `process_profiles` | 数组 | 默认 `[]` | 最多 32 项，按 `profile_id` 升序且不重复 | 容器命令 Profile |
| `native_process_profiles` | 数组 | 默认 `[]` | 最多 32 项，按 `profile_id` 升序且不重复；`profile_id` 不得与 `process_profiles` 中的重复 | 不经容器、直接在本机执行的命令 Profile |
| `config_sha256` | 字符串 | 必填 | 64 位小写十六进制 | 除本字段外全部内容的摘要 |

**`process_profiles[]`（容器 Profile）**：全部容器共用一个工具 `run_in_container`，模型用 `profile` 参数选择其中一项，并按
`selector_policy` 给出有限输入，不能改写下列执行边界。每次执行都需要批准，使用新的容器，结束后删除；不会自动下载镜像。

| 键 | 类型 | 必填/默认 | 允许值 | 含义 |
|---|---|---|---|---|
| `spec_version` | 字符串 | 默认 `harnessix.product-process-profile/v1` | 只有该值 | 格式版本 |
| `profile_id` | 字符串 | 必填 | `^[a-z][a-z0-9_-]{0,63}$` | Profile 标识 |
| `version` | 字符串 | 必填 | 1～128 个字符的非空单行文本 | Profile 版本 |
| `description` | 字符串 | 必填 | 1～500 个字符的非空单行文本 | 给用户与模型看的说明 |
| `container_engine` | 字符串 | 必填 | 宿主绝对路径，不超过 4096 个字符 | Docker 或 Podman 可执行文件；不经 `PATH` 查找 |
| `image` | 字符串 | 必填 | `sha256:<64位十六进制>`（本机镜像 ID）或 `名称@sha256:<64位十六进制>`（仓库摘要） | 不可变的镜像引用；按标签引用一律拒绝；启动时须能在本机证明 |
| `program` | 字符串 | 必填 | 容器内绝对路径 | 容器内执行的程序 |
| `arguments` | 字符串数组 | 默认 `[]` | 最多 128 项；每项非空单行、不含 NUL、UTF-8 不超过 4096 字节 | 固定参数 |
| `selector_policy` | 字符串 | 默认 `none` | `none`、`bounded_test_selector`、`shell_command` | 模型能给固定命令追加什么：`none` 不能追加；`bounded_test_selector` 只能追加用空格分隔的测试目标（不能以 `-`、`/`、`\` 或盘符开头，不能含 Shell 元字符或 `..`）；`shell_command` 由模型给出整条 Shell 命令，此时 `program` 必须是 `sh`/`bash`/`dash`/`zsh` 且 `arguments` 恰为 `["-c"]` 或 `["-lc"]` |
| `persistent_dependencies` | 布尔 | 默认 `false` | 只能用于 `shell_command`，且不能与 `secret_refs` 同时使用 | 为 `true` 时提供一个跨命令保留的目录（容器内 `/harnessix/deps`，环境变量 `HARNESSIX_DEPENDENCIES`），用来安装依赖；每个工作区的每项 Profile 各有一份 |
| `timeout_seconds` | 整数，单位秒 | 默认 300 | 1～3600 | 单次运行的总时限 |
| `max_output_bytes` | 整数，单位字节 | 默认 1,048,576（1 MiB） | 1024～8,388,608（8 MiB） | 输出预算 |
| `network_mode` | 字符串 | 默认 `none` | v1 只允许 `none` | 容器网络 |
| `cpu_limit` | 数，单位 CPU 核 | 默认 1.0 | 大于 0，不超过 32 | CPU 上限 |
| `memory_bytes` | 整数，单位字节 | 默认 536,870,912（512 MiB） | 16 MiB～64 GiB | 内存上限 |
| `process_limit` | 整数，单位个 | 默认 128 | 1～4096 | 容器内进程数上限 |
| `secret_refs` | 对象数组 `{name, version}` | 默认 `[]` | 最多 16 项，按（名称，版本）升序且不重复 | 注入容器的凭据：必须是 Product Config `secret_sources` 中名称与版本都相同的凭据，以同名环境变量注入，因此名称必须能作为环境变量名 |
| `tmpfs_bytes` | 整数，单位字节 | 默认不设置（容器 `/tmp` 为 64 MiB） | 64 MiB～8 GiB，且小于 `memory_bytes` | 更大的 `/tmp` 临时文件系统，计入内存上限；`workspace_mode` 为 `read_only` 时其中的程序不可执行 |
| `workspace_path` | 字符串 | 默认不设置（Workspace 挂载到 `/workspace`） | 规范的容器内绝对路径，不超过 256 个字符，不能位于 `/tmp`、`/harnessix`、`/proc`、`/sys`、`/dev` 之下 | Workspace 在容器内的挂载路径 |
| `workspace_mode` | 字符串 | 默认 `read_only` | `read_only`、`snapshot` | `snapshot` 时每次命令在 Workspace 的一次性可写副本中运行，结束即丢弃；要修改源码仍须使用文件工具 |
| `environment` | `[名称, 值]` 二元数组的数组 | 默认 `[]` | 最多 32 项，按名称升序且不重复；名称符合 `^[A-Za-z_][A-Za-z0-9_]{0,127}$`，不能是代理变量（`HTTP_PROXY` 等）或以 `HARNESSIX_` 开头；值是不超过 1024 字节的单行文本 | 宿主固定的非 Secret 环境变量 |
| `profile_sha256` | 字符串 | 必填 | 64 位小写十六进制 | 除本字段外全部内容的摘要 |

**`native_process_profiles[]`（原生 Profile）**：产品使用其中两项——第一项非 `host` 后端决定 `execute` 工具，第一项 `host`
后端决定是否提供 `run_on_host` 工具。只有 `host` 时，`execute` 的每条命令都在沙箱外执行，并逐条由你批准。

| 键 | 类型 | 必填/默认 | 允许值 | 含义 |
|---|---|---|---|---|
| `spec_version` | 字符串 | 默认 `harnessix.product-native-process-profile/v1` | 只有该值 | 格式版本 |
| `profile_id`、`version`、`description` | 字符串 | 必填 | 同容器 Profile | 标识、版本与说明 |
| `backend` | 字符串 | 必填 | `seatbelt`、`bubblewrap`、`host`、`external_boundary` | 隔离方式：`seatbelt` 是 macOS 本机沙箱，`bubblewrap` 是 Linux 本机沙箱（ADR 0111）；`host` 在沙箱外运行、每条命令逐条批准（ADR 0113），Windows 只支持这一种；`external_boundary` 由外部边界（例如评测容器）提供隔离（ADR 0121） |
| `program` | 字符串 | 必填 | POSIX 绝对路径，或 Windows 的 `盘符:\…\*.exe` 绝对路径 | 必须是固定 Shell：POSIX 上为 `sh`/`bash`/`dash`/`zsh` 且 `arguments` 恰为 `["-c"]` 或 `["-lc"]`；`powershell.exe`/`pwsh.exe` 只允许用于 `host`，参数必须是产品固定的 PowerShell 参数 |
| `arguments` | 字符串数组 | 默认 `[]` | 同容器 Profile，并受上一行限制 | 固定参数 |
| `workspace_mode` | 字符串 | 默认 `read_write` | `read_write`、`read_only` | `read_write` 时命令直接读写 Workspace 并保留改动；`read_only` 只有沙箱后端能强制，只能用于沙箱后端（ADR 0112） |
| `write_roots` | 字符串数组 | 默认 `[]` | 最多 8 项，规范绝对路径，升序且不重复，不能是 `/`；只能用于沙箱后端 | 额外可写目录；不能是 HOME，不能与凭据拒读路径重叠（ADR 0111） |
| `allow_workspace_env_files` | 布尔 | 默认 `false` | 只能用于沙箱后端 | 为 `true` 时沙箱放行读取 Workspace 中的 `.env`、`.env.*` 文件 |
| `timeout_seconds` | 整数，单位秒 | 默认 300 | 1～3600 | 模型没有另外指定时，单条命令最多执行多久 |
| `max_output_bytes` | 整数，单位字节 | 默认 1,048,576 | 1024～8,388,608 | 输出预算 |
| `environment` | `[名称, 值]` 二元数组的数组 | 默认 `[]` | 规则同容器 Profile；非 `external_boundary` 后端另外不能覆盖 `HOME`、`TMPDIR`/`TMP`/`TEMP`、`XDG_*` 与包管理器缓存变量（`PIP_CACHE_DIR`、`UV_CACHE_DIR`、`npm_config_cache`、`YARN_CACHE_FOLDER`、`GOCACHE`） | 额外交给命令的变量。除此之外命令只得到允许列表中的变量，例如 `PATH`、`HOME`、`LANG`，不含模型密钥 |
| `profile_sha256` | 字符串 | 必填 | 64 位小写十六进制 | 除本字段外全部内容的摘要 |

启动前检查这些 Profile：沙箱不能使用时拒绝启动；容器引擎或镜像不能使用时仍然启动，由 `doctor` 提示，执行时把错误告诉模型。
任何情况下都不会改为在沙箱外直接执行。

## 5. 离线诊断

```bash
harnessix config diagnose --config ./private/product-config.json --profile primary
```

检查配置合同、模型能力、SDK 依赖与密钥格式，不发起网络请求。输出一份 JSON 报告；可以使用时退出码为 0，否则为 2。
加上 `--state-database <文件>` 时，把这份配置追加保存到指定的 SQLite 文件，供日后核对，其中没有密钥的值。

## 6. 命令行参数

### 6.1 `harnessix agent-server`

由界面、`harnessix exec` 与 SDK 启动，也可以直接使用，见[SDK 说明](../modules/sdk.md)。

| 参数 | 必填 | 含义 |
|---|---|---|
| `--config` | 是 | 产品配置 |
| `--workspace` | 是 | 已存在的目录；不能包含配置与状态目录 |
| `--state-directory` | 是 | 状态目录；与工作区不能互相包含 |
| `--action-config` | 否 | 执行配置 |
| `--zero-config-actions` | 否 | 没有执行配置时，按本机沙箱情况自动提供命令工具；不写时没有命令工具 |
| `--profile` | 否 | 使用哪个模型配置，默认 `active_profile` |
| `--git-executable` | 否 | 命令使用的 Git，默认按 `PATH` 查找 |
| `--unattended` | 否 | 没有用户可以审批：不提供 `run_on_host` 与联网工具，从严检查任务是否做完 |
| `--expected-active-sha256`、`--expected-active-profile`、`--expected-active-action-sha256` | 否 | 你认为上次启动使用的配置；与记录不同时拒绝启动 |

### 6.2 `harnessix code`

| 配置项 | 命令行 | 环境变量 | 默认值 |
|---|---|---|---|
| 工作区 | 位置参数 | 无 | 当前目录 |
| 产品配置 | `--config` | `HARNESSIX_PRODUCT_CONFIG` | `~/.harnessix/config.json` |
| 执行配置 | `--action-config` | `HARNESSIX_PRODUCT_ACTION_CONFIG` | 自动决定，见第12.1节 |
| 状态目录 | `--state-directory` | `HARNESSIX_PRODUCT_STATE_DIRECTORY` | `~/.harnessix/workspaces/<工作区指纹>` |
| 模型配置 | `--profile` | 无 | `active_profile` |
| 恢复会话 | `--resume <会话编号>` | 无 | 上次选择的会话 |
| Git | `--git-executable` | 无 | 按 `PATH` 查找 |

优先级是命令行、环境变量、默认值。`--expected-active-*` 三个参数与 `agent-server` 相同。界面自己的状态保存在状态目录，
服务端的数据保存在其中的 `runtime/`。

## 7. 密钥

1. 一个环境变量只能对应一个密钥；`providers[].credential` 必须与来源的名称、版本完全一致。
2. 密钥只从环境变量读取，不接受命令行参数，也不从 `.env` 读取。
3. 命令、文件工具与 MCP 服务都得不到模型密钥，除非你在容器的 `secret_refs` 或 MCP 的 `env` 中明确引用。
4. 工具结果中出现的密钥，在交给模型与写入记录之前遮盖。
5. 轮换密钥后重新启动；正在运行的服务不会读取新值。

## 8. 修改配置

1. 用 `harnessix code configure --replace` 修改，或直接编辑文件。
2. 运行 `harnessix code doctor`，确认全部必需项通过。
3. 重新启动。启动时会再次检查；检查之后文件又有变化时，以 `product_config_changed` 拒绝启动。

每次启动使用的配置摘要都记录在数据库的 `activations` 表中。

## 9. 源码与测试

| 内容 | 源码 | 测试 |
|---|---|---|
| 产品配置的合同与读取 | [`contracts.py`](../../src/harnessix/product_config/contracts.py)、[`codec.py`](../../src/harnessix/product_config/codec.py) | [`test_contracts_and_codec.py`](../../tests/product_config/test_contracts_and_codec.py) |
| 执行配置的合同与读取 | [`action_contracts.py`](../../src/harnessix/product_config/action_contracts.py)、[`action_codec.py`](../../src/harnessix/product_config/action_codec.py) | [`test_action_contracts.py`](../../tests/product_config/test_action_contracts.py)、[`test_action_config_runtime.py`](../../tests/product_config/test_action_config_runtime.py) |
| 向导 | [`wizard.py`](../../src/harnessix/product_config/wizard.py) | [`test_wizard.py`](../../tests/product_config/test_wizard.py) |
| 自动决定命令工具 | [`zero_config.py`](../../src/harnessix/product_config/zero_config.py) | [`test_zero_config.py`](../../tests/product_config/test_zero_config.py) |
| 配置怎样变成模型 | [`host/models.py`](../../src/harnessix/host/models.py) | [`test_models.py`](../../tests/host/test_models.py) |
| 配置怎样变成读写范围与沙箱 | [`host/workplace.py`](../../src/harnessix/host/workplace.py) | [`test_workplace.py`](../../tests/host/test_workplace.py) |
| 诊断与启动前检查 | [`diagnosis.py`](../../src/harnessix/product_runtime/diagnosis.py)、[`preflight.py`](../../src/harnessix/product_runtime/preflight.py) | [`test_config_cli.py`](../../tests/product_runtime/test_config_cli.py)、[`test_preflight.py`](../../tests/product_runtime/test_preflight.py) |
| 启动 | [`server.py`](../../src/harnessix/product_runtime/server.py) | [`test_server.py`](../../tests/product_runtime/test_server.py) |
| `harnessix code` 的参数 | [`product_ui/cli.py`](../../src/harnessix/product_ui/cli.py) | [`test_cli.py`](../../tests/product_ui/test_cli.py) |
| MCP 配置与信任记录 | [`mcp_config.py`](../../src/harnessix/product_config/mcp_config.py)、[`mcp_trust.py`](../../src/harnessix/product_config/mcp_trust.py)、[`mcp_status.py`](../../src/harnessix/product_config/mcp_status.py) | [`test_mcp.py`](../../tests/coding/test_mcp.py) |
| 工作区信任 | [`workspace_trust.py`](../../src/harnessix/product_ui/workspace_trust.py) | [`test_workspace_trust.py`](../../tests/product_ui/test_workspace_trust.py) |
| 命令免询问规则 | [`approval_rules.py`](../../src/harnessix/product_ui/approval_rules.py) | [`test_approval_rules.py`](../../tests/product_ui/test_approval_rules.py) |
| 界面状态 | [`product_ui/contracts.py`](../../src/harnessix/product_ui/contracts.py)、[`state_store.py`](../../src/harnessix/product_ui/state_store.py) | [`test_state_store.py`](../../tests/product_ui/test_state_store.py) |
| 私有 JSON 写入 | [`private_json.py`](../../src/harnessix/product_config/private_json.py) | [`test_private_json_concurrency.py`](../../tests/product_config/test_private_json_concurrency.py) |

## 10. 已知限制

- 产品配置只有一个 JSON 文件，没有分层合并与热加载。
- 密钥只能来自环境变量，不支持钥匙串或密钥管理服务。
- 执行配置没有向导，需要自己生成（第4.8节）。
- 原生 Profile 只使用第一项沙箱后端与第一项 `host`，写多项不会得到多个命令工具。

## 11. `harnessix code configure`

最小非交互示例：

```bash
harnessix code configure \
  --config "$HOME/.harnessix/config.json" \
  --provider-kind openai_chat \
  --base-url https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --model qwen-plus \
  --api-key-env DASHSCOPE_API_KEY \
  --non-interactive
```

思考设置：`--thinking-protocol`默认`auto`，只对已求证的端点与模型族预设并默认只在工具步骤思考——百炼`dashscope.aliyuncs.com`上的`deepseek-v4*`（DashScope `enable_thinking`，并不发送`tool_choice`）、`qwen3.8-max*`与`qwen3.8-flash*`（DashScope `enable_thinking`，0.10.0b19起），以及`api.deepseek.com`上的`deepseek-v4*`/`deepseek-flash*`（`thinking.type`）；其余端点不发送思考参数。预设Profile的输出上限为32768、请求超时900秒、静默时限180秒。`--thinking off|every_step|tool_steps`覆盖思考模式，`--thinking-protocol none`不发送思考参数。没有已核对开关的端点写`--thinking`会被拒绝，并提示改用`--thinking-protocol`显式指定或去掉该参数。声明了`--context-window-tokens`时，默认输出上限不超过窗口的四分之一；思考需要至少16384的输出上限，四分之一窗口放不下时（窗口小于65536）默认关闭思考，显式要求思考时输出上限放到窗口允许的最大值。`--tool-choice send|omit`覆盖工具选择预设。

命令只接收环境变量的**名称**，不会询问或读取密钥的值。完成后显示保存位置与下一步；加上 `--json` 时改为输出 JSON 回执，
供脚本使用。目标已经存在时不会覆盖；要替换它，需要说明你看到的是哪一份：

```bash
harnessix code configure [同一组配置参数] \
  --replace --expected-source-sha256 <提示中给出的摘要> --non-interactive
```

不带摘要时报 `product_config_expected_digest_required`，说明中有当前的摘要；摘要已经变化时报 `product_config_conflict`。
`product_config_commit_unknown` 表示文件可能已经替换，先运行 `doctor` 确认，不要直接重试。目录只能由你本人访问（0700），
文件权限为 0600。

## 12. `harnessix code doctor` 与启动前检查

```bash
export DASHSCOPE_API_KEY='由外部Secret机制注入'
harnessix code doctor /absolute/workspace \
  --config "$HOME/.harnessix/config.json" \
  --action-config "$HOME/.harnessix/actions.json" \
  --state-directory "$HOME/.harnessix/workspaces/<fingerprint>" \
  --json
```

`doctor` 逐项检查并给出处理建议，不修改文件，也不访问网络：

| 类别 | 检查 |
|---|---|
| 配置 | 两份配置能否读取，模型配置是否存在 |
| 模型 | SDK 是否安装，密钥是否设置、格式是否正确、自托管密钥是否够长 |
| 执行 | 本机沙箱、执行配置要求的沙箱、容器引擎与镜像 |
| 位置 | 工作区能否读取且不含配置；状态目录与工作区互不包含、只有本人能访问、由当前版本写入 |
| 程序 | 终端界面的依赖（`--no-tui` 时只作提示）、`--git-executable` 指定的 Git |

必需的检查全部通过时退出码为 0，否则为 2。`--probe-model` 另外联网确认模型存在、工具参数能够解析。报告中没有绝对路径与密钥。

启动时执行同样的检查，任何一项必需的没有通过就不启动，错误码就是这项检查的原因。状态目录由其他版本写入时报
`product_state_version_unsupported`，处理办法见[升级说明](upgrade-and-rollback.md)。

### 12.1 没有执行配置时

| 本机情况 | Agent 可以使用的命令 |
|---|---|
| 沙箱可用 | `execute` 在沙箱中自动执行；`run_on_host` 在沙箱外执行，每次由你批准 |
| 沙箱不可用 | `execute` 在沙箱外执行，每次由你批准；`doctor` 说明沙箱为什么不能使用 |
| `HARNESSIX_ZERO_CONFIG_ACTIONS=0` | 没有命令工具 |

使用你的登录 Shell（zsh 或 bash），其他 Shell 改用 `/bin/sh`。以上情况都可以修改文件，每次显示差异后由你批准。

### 12.2 指定执行配置时

只提供配置中写明的工具。镜像、程序、参数、资源上限与网络都由配置固定，模型不能更改。沙箱后端与当前系统不符、或沙箱不能
使用时拒绝启动，不会改为直接执行。

## 13. MCP 配置 `mcp.json`

用户级 MCP Server 声明（ADR 0127），使用方式与信任流程见[使用 MCP](mcp.md)。

- **位置**：`~/.harnessix/mcp.json`，没有命令行或环境变量可以改位置；不读取仓库内的 MCP 配置。
- **写入方**：用户。产品只读取，不创建、不改写这个文件。
- **读取时机**：`harnessix mcp list`、`harnessix mcp trust`、`harnessix code doctor` 的 MCP 小节，以及每次会话启动。

```json
{
  "mcpServers": {
    "my-server": {
      "command": "npx",
      "args": ["-y", "<包名>@<固定版本>"],
      "env": { "API_TOKEN": "${MY_TOKEN}" }
    }
  }
}
```

| 键 | 类型 | 必填/默认 | 允许值 | 含义 |
|---|---|---|---|---|
| `mcpServers` | 对象 | 必填 | 键是 Server 名称，值是 Server 定义 | 全部 Server；其他顶层键被忽略 |
| Server 名称（`mcpServers` 的键） | 字符串 | | `^[A-Za-z][A-Za-z0-9_.-]{0,63}$` | Server 标识，也是 `harnessix mcp trust <名称>` 的参数 |
| `command` | 字符串 | 必填 | 非空白；命令名（在启动时的 `PATH` 中查找）或绝对路径（以 `~` 开头时先展开为用户主目录）；不支持相对路径 | 启动 Server 的程序；可以使用 `${NAME}` |
| `args` | 字符串数组 | 默认 `[]` | | 命令参数；可以使用 `${NAME}` |
| `env` | 对象 | 默认 `{}` | 键符合 `^[A-Za-z_][A-Za-z0-9_]{0,127}$`，值是字符串 | 传给 Server 进程的环境变量；可以使用 `${NAME}` |
| `type` | 字符串 | 默认 `stdio` | 只有 `stdio` | 传输方式；其他值或出现 `url` 键表示远端 MCP，不支持 |

`command`、`args` 与 `env` 的值中的 `${NAME}` 在会话启动（以及 `mcp list`、`mcp trust`）时从启动 Harnessix 的进程环境读取并替换，
替换结果不写入任何文件；`env` 中引用到的值还会从工具结果中抹去。Server 以 Workspace 根目录为工作目录、经标准输入输出启动。
Server 进程的环境只有：MCP SDK 默认继承的 `HOME`、`LOGNAME`、`PATH`、`SHELL`、`TERM`、`USER`（Windows 上是 `APPDATA`、`HOMEDRIVE`、`HOMEPATH`、`LOCALAPPDATA`、`PATH`、`PATHEXT`、`PROCESSOR_ARCHITECTURE`、`SYSTEMDRIVE`、`SYSTEMROOT`、`TEMP`、`USERNAME`、`USERPROFILE`），
启动进程环境里存在的 `LANG`、`LANGUAGE`、`LC_ALL`、`LC_CTYPE`、`TMPDIR` 与代理变量 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY`（大小写两种写法），以及 `env` 声明的变量；同名时以 `env` 为准。继承的变量不计入信任指纹；带用户名或密码（含 `@`）的代理地址也从工具结果中抹去。全部 Server 同时启动，每个最多等待 120 秒。

**缺失或无效时**：文件不存在时没有 MCP Server，产品行为不变。整个文件不可用时所有 Server 都不启动，单个 Server 的问题只影响它自己。
`harnessix mcp list` 与 `doctor` 用下列问题码对应的说明报告原因：

| 范围 | 问题码 | 条件 |
|---|---|---|
| 整个文件 | `mcp_config_too_large` | 超过 64 KiB |
| 整个文件 | `mcp_config_unreadable` | 无法读取（无读权限、路径是目录等） |
| 整个文件 | `mcp_config_invalid_json` | 不是合法 JSON，或同一对象中有重复键 |
| 整个文件 | `mcp_config_servers_missing` | 根不是对象，或没有对象类型的 `mcpServers` |
| 单个 Server | `mcp_server_id_invalid` | 名称不符合格式 |
| 单个 Server | `mcp_server_entry_invalid` | 定义不是对象 |
| 单个 Server | `mcp_remote_unsupported` | 有 `url` 键，或 `type` 不是 `stdio` |
| 单个 Server | `mcp_server_field_unsupported` | 出现 `command`、`args`、`env`、`type` 以外的键 |
| 单个 Server | `mcp_command_missing`、`mcp_args_invalid`、`mcp_env_invalid` | 对应字段缺失或类型不符 |
| 单个 Server | `mcp_env_missing:<变量名>` | `${NAME}` 引用的环境变量未设置 |
| 单个 Server | `mcp_command_not_found` | 命令是相对路径，或在 `PATH` 中找不到，或绝对路径不是可执行文件 |
| 单个 Server | `mcp_command_unreadable` | 命令文件无法读取或超过 512 MiB，无法计算信任指纹 |

## 14. MCP 信任记录 `mcp-trust.json`

- **位置**：`~/.harnessix/mcp-trust.json`。
- **写入方**：`harnessix mcp trust <名称>` 写入或覆盖该 Server 的记录，`harnessix mcp untrust <名称>` 删除；两者都在
  `mcp-trust.json.lock` 的排他锁内完成。用户不应手工编辑：指纹由产品计算，手写的值只会让 Server 显示为“定义已变化”。
- **读取时机**：`harnessix mcp list`、`doctor` 与每次会话启动；只有指纹与当前定义一致（状态 `trusted`）的 Server 才会启动。

```json
{
  "servers": {
    "my-server": "<64位小写十六进制指纹>"
  },
  "spec_version": "harnessix.mcp-trust/v1"
}
```

| 键 | 类型 | 含义 |
|---|---|---|
| `spec_version` | 字符串，必须是 `harnessix.mcp-trust/v1` | 格式版本 |
| `servers` | 对象：Server 名称 → 64 位小写十六进制字符串 | 确认信任时的定义指纹。指纹覆盖 Server 名称、原样的 `command`、解析后的命令绝对路径、命令文件内容的 SHA-256、原样的 `args`，以及 `env` 每个值的 SHA-256；其中任一项变化后状态为 `changed`，需要重新信任 |

**缺失或无效时**：文件不存在、不是合法 JSON、版本不符或 `servers` 不是对象时按“没有任何信任记录”处理，所有 Server 都不启动；
指纹不是 64 位小写十六进制的单条记录被忽略。

## 15. Workspace 信任记录 `trusted-workspaces.json`

首次在一个目录运行 `harnessix code` 或 `harnessix exec` 之前，产品要求用户确认信任该目录，因为目录中的 `AGENTS.md` 等指令文件会被
读取并发给模型，沙箱内命令会自动执行。

- **位置**：`~/.harnessix/trusted-workspaces.json`。
- **写入方**：终端中运行时，用户对“信任此目录并继续吗？”回答 `y` 或 `yes` 后，产品把该目录（解析符号链接后的绝对路径）合并进记录，
  在 `trusted-workspaces.json.lock` 的排他锁内完成，多个进程同时确认不会丢失记录。写入失败只影响记录，本次运行继续。
- **用户编辑**：可以删除条目以撤销信任；下次在该目录运行时重新询问。
- **不询问也不记录的情况**：环境变量 `HARNESSIX_TRUST_WORKSPACE=1`，或 `harnessix exec --trust-workspace`。非交互运行且目录未被信任时，
  `harnessix exec` 提示先在终端运行 `harnessix code` 确认或加 `--trust-workspace`，然后退出。

```json
{
  "spec_version": "harnessix.trusted-workspaces/v1",
  "workspaces": [
    "/absolute/projects"
  ]
}
```

| 键 | 类型 | 含义 |
|---|---|---|
| `spec_version` | 字符串，必须是 `harnessix.trusted-workspaces/v1` | 格式版本 |
| `workspaces` | 字符串数组，产品写入时按字母升序 | 已信任的目录绝对路径；信任一个目录即信任它的全部子目录（Workspace 解析符号链接后位于其中即可） |

**缺失或无效时**：文件不存在、不是合法 JSON、版本不符或 `workspaces` 不是数组时按“没有信任记录”处理，重新询问；不是字符串或不是
绝对路径的条目被忽略。

## 16. 命令免询问规则 `approval-rules.json`

在终端界面审批沙箱外命令（`run_on_host`）时，用户可以选择“以后不再询问”，产品把命令前缀保存为本 Workspace 的规则
（ADR 0128）。规则只对沙箱外命令生效，`harnessix exec` 不使用这些规则。

- **位置**：`<状态根>/approval-rules.json`，每个 Workspace 一份，不进入代码仓库。
- **写入方**：终端界面在 `approval-rules.json.lock` 的排他锁内追加规则；`harnessix code approvals [WORKSPACE] [--state-directory 路径]`
  列出规则，加 `--remove <序号>` 删除一条。
- **用户编辑**：可以删除条目；手工新增的条目若不符合下表会被跳过。

```json
{
  "rules": [
    {
      "prefix": ["uv", "run", "pytest"],
      "shell": "posix"
    }
  ],
  "spec_version": "harnessix.approval-rules/v1"
}
```

| 键 | 类型 | 含义 |
|---|---|---|
| `spec_version` | 字符串，必须是 `harnessix.approval-rules/v1` | 格式版本 |
| `rules` | 对象数组；只读取前 200 条，产品写回时也只保留 200 条 | 全部规则 |
| `rules[].prefix` | 1～3 个非空字符串的数组 | 命令前缀：一条简单命令（不含管道、串联、重定向、变量展开等）的前几个词与它完全相同时自动批准；PowerShell 规则比较时不区分大小写 |
| `rules[].shell` | 字符串：`posix` 或 `powershell` | 规则所属的 Shell 语法族；Windows 上只使用 `powershell` 规则，其他平台只使用 `posix` 规则 |

删除、提权与内联代码类命令不提供“以后不再询问”。另有内置的只读命令规则（例如 `ls`、`pwd`），它们不写入这个文件。

**缺失或无效时**：文件不存在、不是合法 JSON、版本不符或没有 `rules` 数组时按“没有规则”处理，每条沙箱外命令都询问；单条不合规的规则被跳过，
同一前缀重复出现时只保留第一条。

## 17. 客户端恢复状态 `client-state.json`

终端界面用它在重启后恢复选中的 Thread 和事件读取位置。文件只有身份、序号与游标，没有会话正文。

- **位置**：`<状态根>/client-state.json`；同目录的 `.client-state.lock` 是排他锁，同一状态根同时只能有一个终端界面
  （第二个以 `client_state_busy` 失败）。
- **写入方**：只有终端界面。每次变更都“读出、校验、修改、原子写回”，写盘成功后才使用新值。
- **用户编辑**：不可以。文件带完整性摘要，任何改动都会让终端界面以 `client_state_corrupt` 拒绝打开该状态根。
  `harnessix data delete` 删除一个 Workspace 的整个状态根，其中包括 `runtime/` 下的会话数据。

| 键 | 类型 | 含义 |
|---|---|---|
| `spec_version` | 字符串，`harnessix.client-state/v1` | 格式版本 |
| `client_instance_id` | UUID 字符串 | 本客户端的随机身份，用于生成命令的 `request_id` |
| `workspace_fingerprint` | 64 位小写十六进制 | Workspace 身份指纹：`SHA-256("harnessix-workspace-identity/v1\0" + Workspace 绝对路径的 UTF-8 字节)`，路径是启动时严格解析后的 Workspace 目录；与当前 Workspace 不符时以 `client_state_workspace_mismatch` 拒绝。默认状态根的目录名也是这个指纹 |
| `next_command_sequence` | 整数，1～2^53−1 | 下一条命令使用的序号；先写盘再使用 |
| `selected_thread_id` | UUID 字符串或 `null` | 当前选中的 Thread |
| `thread_cursors` | 对象数组，最多 1000 项，按 `thread_id` 升序且不重复 | 每个 Thread 已确认的服务端持久事件游标 |
| `thread_cursors[].thread_id` | UUID 字符串 | Thread 标识 |
| `thread_cursors[].cursor` | 整数，0～2^53−1 | 已确认的事件位置 |
| `clean_shutdown` | 布尔 | 建立连接时写 `false`，正常关闭时写 `true` |
| `state_revision` | 整数，1～2^53−1 | 每次变更加一 |
| `digest` | 64 位小写十六进制 | 除本字段外全部字段的规范 JSON（键排序、紧凑分隔）的 SHA-256 |

**错误**：`client_state_permissions`（状态目录、锁或文件的权限与身份不安全）、`client_state_corrupt`（文件损坏或摘要不符）、
`client_state_version`（版本不受支持）、`client_state_workspace_mismatch`、`client_state_limit`（超过 1 MiB）、
`client_state_write_failed`、`client_state_busy`。

## 18. 内部 JSON 文件（不得手工编辑）

以下文件由产品写入，读取时核对。

| 文件 | 位置 | 用途 |
|---|---|---|
| `manifest.json` | 备份目录 | 备份清单（`harnessix.product-state-backup/v2`）：每个文件的路径、大小与摘要 |
| `backup-<备份编号>.json` | 状态目录旁的 `.harnessix-state-owner-<摘要>/` | 清单的摘要。恢复时据此确认备份由本机创建，因此备份不能在其他电脑上恢复 |
| `restore-active.json` | 同上 | 没有完成的恢复；存在时产品拒绝启动，须先运行 `harnessix state recover` |
| `restore-<恢复编号>.json` | 同上 | 恢复的结果；同一编号重复执行时直接返回它 |

这个目录与状态目录同级，因此替换或删除状态目录不会影响锁与记录。目录名中的摘要由状态目录的名称（NFC 规范化并忽略大小写）得出。
