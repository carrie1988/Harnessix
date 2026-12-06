---
doc_type: deployment-design
status: current
version: 15
code_revision: 7a9386e0d58a238d1bfbae6bcc8ff62ea7d57e1e
owners:
  - core
modules:
  - deployment
  - settings
  - product_config
  - secrets
  - product_ui
  - mcp
related_adrs:
  - docs/adr/0075-provider-profile-secret-and-safe-fallback.md
  - docs/adr/0079-preflight-and-native-read-port.md
  - docs/adr/0080-capability-proven-product-action-composition.md
  - docs/adr/0081-single-coding-agent-product-boundary.md
  - docs/adr/0111-native-process-sandbox-backends.md
  - docs/adr/0113-sandboxed-command-approval-and-host-escalation.md
  - docs/adr/0127-host-stdio-mcp-with-per-server-trust.md
  - docs/adr/0128-host-command-approval-rules.md
related_tests:
  - tests/governance/test_product_runtime_convergence.py
  - tests/product_config/test_contracts_and_codec.py
  - tests/product_config/test_action_config_runtime.py
  - tests/product_actions/test_action_runtime.py
  - tests/product_config/test_provider_credentials.py
  - tests/product_runtime/test_preflight.py
  - tests/product_config/test_wizard.py
  - tests/product_runtime/test_server_and_cli.py
  - tests/product_ui/test_cli.py
  - tests/product_actions/test_mcp_product.py
  - tests/product_config/test_zero_config.py
  - tests/product_ui/test_approval_rules.py
  - tests/product_ui/test_state_store.py
  - tests/product_ui/test_workspace_trust.py
supersedes: []
---

# Harnessix Code配置参考

## 1. 配置域

Harnessix Code当前有两个职责分离、在激活时原子绑定的产品配置合同：

1. `ProductConfigV2`从严格JSON文件加载Provider、模型Profile、Secret引用和请求预算；
2. `ProductActionConfigV1`从独立严格JSON文件加载Workspace Patch功能门、固定Container Process Profile与原生Process Profile；省略时使用内建Patch配置；
3. `harnessix code`解析Workspace、两个配置路径、客户端状态根、Profile、活动CAS前提和Git可执行文件；
4. `agent-server`接收显式参数并在Preflight、启动恢复和双配置原子激活后建立Agent Runtime与进程内Trusted Action Runtime。

```mermaid
flowchart LR
    File[Product Config v2] --> Snapshot[Product Snapshot]
    ActionFile[Product Action Config v1] --> ActionSnapshot[Action Snapshot]
    SecretEnv[Secret环境变量] --> SecretProvider[EnvironmentSecretProvider]
    Snapshot --> Selection[ProfileSelection]
    SecretProvider --> Diagnose[离线诊断]
    Selection --> Diagnose
    Diagnose --> Preflight[共享Preflight与Doctor]
    ActionSnapshot --> Preflight
    Preflight --> Server[agent-server]
    CLI[workspace/state/profile参数] --> Server
    Server --> Runtime[Agent Runtime]
    Runtime --> Trusted[Trusted Action Runtime]
```

早期`Settings`中的HTTP、Worker、Journal和OpenTelemetry环境变量只服务已删除Action服务，不再出现在
`.env.example`或正式产品运维合同中。`HARNESSIX_DATABASE_PATH`、`HARNESSIX_EXECUTION_MODE`、
`HARNESSIX_HOST`和`HARNESSIX_PORT`不得用于配置Agent Session或当前产品入口。如需读取旧数据，
必须在隔离维护环境直接调用对应模块，并以[ADR 0081](../adr/0081-single-coding-agent-product-boundary.md)的
白名单和归档规则为准。

## 2. 已退役Action服务配置

`harnessix serve`和`harnessix worker`已从顶层CLI删除，Docker镜像也不再监听8787端口。旧Action环境变量、
queued拓扑和API/Worker双进程配置不属于1.0支持范围；新增部署不得继续使用。旧库只读检查、导出和保留要求见
[归档手册](legacy-action-archive.md)，当前版本不会自动消费或删除旧SQLite/PostgreSQL Action数据。

## 3. 用户配置与状态文件总览

### 3.1 文件一览

下表中的 `~` 是用户主目录：macOS 与 Linux 上是 `$HOME`，Windows 上是 `%USERPROFILE%`（产品用 Python 的
`Path.home()` 求得），因此 Windows 上 `~/.harnessix/config.json` 即 `%USERPROFILE%\.harnessix\config.json`。
`<状态根>` 是客户端状态根：命令行 `--state-directory` 优先，其次环境变量 `HARNESSIX_PRODUCT_STATE_DIRECTORY`，两者都没有时是
`~/.harnessix/workspaces/<Workspace指纹>`（指纹的算法见第18节）。三个平台使用相同的文件名和相对位置。

| 文件 | 位置 | 写入方 | 用户能否手工编辑 | 读取时机 | `spec_version` | 字段说明 |
|---|---|---|---|---|---|---|
| Product Config | `~/.harnessix/config.json`；`--config` 或 `HARNESSIX_PRODUCT_CONFIG` 可指定其他路径 | `harnessix code configure`（向导）或用户 | 可以；改后先运行 `harnessix code doctor` | `harnessix code`、`harnessix exec`、`doctor`、`agent-server` 每次启动 | `harnessix.product-config/v2` | 第4.2～4.7节 |
| Product Action Config | 没有默认文件；只有 `--action-config` 或 `HARNESSIX_PRODUCT_ACTION_CONFIG` 给出路径时才读取 | 用户 | 可以；但改动任一字段后必须重新计算其中的摘要字段 | 每次启动 | `harnessix.product-action-config/v1` | 第4.8节 |
| MCP 配置 | `~/.harnessix/mcp.json` | 用户 | 可以 | `harnessix mcp list`、`harnessix mcp trust`、`doctor`、每次会话启动 | 无 | 第14节 |
| MCP 信任记录 | `~/.harnessix/mcp-trust.json` | `harnessix mcp trust`、`harnessix mcp untrust` | 不应手工编辑：指纹由产品计算 | `harnessix mcp list`、`doctor`、每次会话启动 | `harnessix.mcp-trust/v1` | 第15节 |
| Workspace 信任记录 | `~/.harnessix/trusted-workspaces.json` | 用户在首次运行的信任询问中回答 `y` 后由产品写入 | 可以删除条目以撤销信任 | `harnessix code`、`harnessix exec` 启动前 | `harnessix.trusted-workspaces/v1` | 第16节 |
| 命令免询问规则 | `<状态根>/approval-rules.json` | 终端界面审批沙箱外命令时选择“以后不再询问”；`harnessix code approvals --remove <序号>` | 可以删除条目；新增规则应通过终端界面 | 终端界面每次审批沙箱外命令时 | `harnessix.approval-rules/v1` | 第17节 |
| 客户端恢复状态 | `<状态根>/client-state.json` | 终端界面 | 不可以：文件带完整性摘要，改动后终端界面拒绝打开 | `harnessix code` 启动与运行期间 | `harnessix.client-state/v1` | 第18节 |

产品写出的 `mcp-trust.json`、`trusted-workspaces.json`、`approval-rules.json` 与 `client-state.json` 都以“先写同目录临时文件、再原子替换”的方式写入，
文件权限 0600，父目录不存在时按 0700 创建；`trusted-workspaces.json`、`mcp-trust.json`、`approval-rules.json` 的“读出、修改、写回”
持有同目录下 `<文件名>.lock` 的排他锁，最多等待 10 秒，超时时本次写入失败（`PrivateJsonBusy`），原文件不变。
`<状态根>/runtime` 下是服务端运行状态（`sessions.db`、`execution-plans.db`、`process-owner/` 等），不属于用户配置，
其中的 JSON 文件见第19节。

### 3.2 环境变量

| 环境变量 | 作用 | 取值与缺省 |
|---|---|---|
| `HARNESSIX_PRODUCT_CONFIG` | Product Config 文件路径 | 命令行 `--config` 优先；未设置或为空字符串时使用 `~/.harnessix/config.json`；相对路径按当前目录转为绝对路径 |
| `HARNESSIX_PRODUCT_ACTION_CONFIG` | Product Action Config 文件路径 | 命令行 `--action-config` 优先；未设置或为空字符串时使用内建配置（第12.1节）；相对路径按当前目录转为绝对路径 |
| `HARNESSIX_PRODUCT_STATE_DIRECTORY` | 客户端状态根 | 命令行 `--state-directory` 优先；未设置或为空字符串时使用 `~/.harnessix/workspaces/<Workspace指纹>`；设置后所有 Workspace 共用这一个目录 |
| `HARNESSIX_TRUST_WORKSPACE` | 本次运行把 Workspace 视为已信任 | 只有值为 `1` 时生效：不询问，也不写入 `trusted-workspaces.json`；`harnessix exec --trust-workspace` 效果相同 |
| `HARNESSIX_ZERO_CONFIG_ACTIONS` | 关闭零配置命令工具 | 只有值为 `0` 时生效：没有 Action 配置文件时不按本机沙箱能力生成 `exec_command.shell` 与 `host_command.host-shell` |
| `secret_sources[].environment_variable` 指定的变量（向导默认 `MODEL_API_KEY`） | Provider 的 API Key | 值必须非空，只含 ASCII 可见字符（码位 33～126，即不含空格与换行），长度不超过 8192 个字符；进程环境中同时设置了 `OPENAI_CUSTOM_HEADERS`（`openai_chat`）或 `ANTHROPIC_CUSTOM_HEADERS`（`anthropic`）时也拒绝。不满足时 `doctor` 与启动预检的 `product_provider_secrets` 检查失败，错误码 `secret_unavailable` |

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

配置只保存`SecretReference.name/version`与环境变量名。诊断和Provider构造会短暂解析值并清理`bytearray`，但Python、
供应商SDK和操作系统仍可能复制内存；“未持久化”不等于内存零暴露。

### 4.2 位置、写入方与读取规则

- **位置**：`harnessix code`、`harnessix code doctor` 与 `harnessix exec` 按“命令行 `--config` > 环境变量
  `HARNESSIX_PRODUCT_CONFIG` > `~/.harnessix/config.json`”确定路径（Windows 上是 `%USERPROFILE%\.harnessix\config.json`）；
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
| `workspace_read_timeout_seconds` | 整数，单位秒 | 默认不设置 | 1～60 | 读文件、列目录、glob 与搜索工具单次调用的时限。不设置时 Windows 为 30 秒，其他平台为 5 秒；向导对自托管端点写入 20 |
| `completion_guard` | 布尔 | 默认 `false` | | 为 `true` 时交互会话也启用完成守卫：模型给出不像完成的纯文本回复时不结束 Turn，由宿主补发继续提示（次数有上限）。`harnessix exec` 无论此项如何都启用 |
| `compaction` | 字符串 | 默认 `half_window` | `half_window`、`third_window` | 声明了 `context_window_tokens` 时的压缩点，含义见第4.6节表后说明；链上任一 Profile 未声明窗口时不生效 |
| `service_failure_retries` | 整数，单位次 | 默认不设置 | 0～20 | 模型请求因网络中断、限流或服务端错误失败后最多自动重试的次数。设置后一次请求最多尝试 `min(N+1, 6)` 次，取代 Profile 的 `max_attempts`；`0` 表示不自动重试。不设置时尝试次数取 `max_attempts`（ADR 0144） |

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
| `stable_prompt_prefix` | 布尔 | 默认 `false` | | 为 `true` 时请求开头只放固定指令，逐请求变化的说明放到最后一条用户消息，使前缀缓存跨请求命中（向导对自托管端点写入 `true`） |
| `compact_tool_results` | 布尔 | 默认 `false` | | 为 `true` 时搜索、读取与命令结果以紧凑文本发给模型，其余结果与持久历史不变；只用于 `openai_chat`（向导对 `openai_chat` 写入 `true`） |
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
| `context_window_tokens` | 整数，单位 Provider 报告的 Token | 默认不设置 | 8192～2,097,152，且大于 `2 × (max_output_tokens + 1536)` | 模型的上下文窗口。声明后输入上限与压缩阈值按窗口换算，换算结果不超过出站请求扫描容量的四分之三（约 262144 Token）；不声明时沿用固定上限 |
| `timeout_seconds` | 数，单位秒 | 默认 120 | 大于 0，不超过 3600 | 一次模型请求的总时限 |
| `io_timeout_seconds` | 数，单位秒 | 默认 30 | 大于 0，不超过 300 | 连接与写入的时限，以及流式响应的静默上限：工具调用开始之前连续这么久没有收到任何字节按读取超时处理；工具调用开始之后只受 `timeout_seconds` 约束（ADR 0166） |
| `max_attempts` | 整数，单位次 | 默认 2 | 1～6 | 一次请求在本 Profile 上最多尝试几次（含首次）；设置了顶层 `service_failure_retries` 时以后者为准。回退链上各 Profile 的 `max_attempts` 合计不超过 32 |
| `retry_delay_seconds` | 数，单位秒 | 默认 0.5 | 0～10 | 两次尝试之间的等待 |
| `max_request_bytes` | 整数，单位字节 | 默认 2,097,152（2 MiB） | 1024～16,777,216（16 MiB） | 出站请求体上限 |
| `max_response_bytes` | 整数，单位字节 | 默认 2,097,152（2 MiB） | 1024～16,777,216（16 MiB） | 完整响应上限 |
| `max_frame_bytes` | 整数，单位字节 | 默认 262,144（256 KiB） | 128～1,048,576（1 MiB） | 单个 SSE 帧的上限 |
| `max_chunks` | 整数，单位个 | 默认 10,000 | 1～100,000 | SSE 帧（及网络分块）个数上限 |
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

顶层`compaction`选择声明窗口时的压缩点：默认`half_window`（一半时压缩、压到四分之一，不序列化）；
`third_window`在三分之一时压缩、压到六分之一，单次请求与累计输入更小，但有损压缩更频繁，每次都要等待摘要，
只建议用于有累计Token预算的无人值守任务。链上任一Profile未声明`context_window_tokens`时该设置不生效。
声明窗口后，压缩点在观测到真实输入用量时按上一请求的真实Token数校准（ADR 0132）：“一半”指整个请求的真实输入达到窗口的一半，
不再是按每Token 3字节估算的一半；请求大小仍受出站请求保护扫描容量限制，262144 Token窗口通常在11万～13万Token之间触发。

Safe Fallback只在首选候选没有暴露文本、Tool Call或未来未知事件，失败属于可重试的`transport`、`rate_limit`
或`provider_internal`，并且Fallback审计成功时发生。配置Fallback不等于任何错误都会自动切换。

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

Product Action Config 决定 Workspace Patch 功能门和模型可用的命令 Profile。它没有默认文件：只有命令行 `--action-config`
或环境变量 `HARNESSIX_PRODUCT_ACTION_CONFIG` 给出路径时才读取（命令行优先）；两者都没有时使用内建配置（第12.1节），
用户入口在 `HARNESSIX_ZERO_CONFIG_ACTIONS` 不为 `0` 时还按本机沙箱能力生成零配置命令工具。

最小文件可显式关闭Patch且不提供Process：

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
“Product Action配置JSON或领域契约无效”）。显式给出的文件读取失败时启动失败，不会降级为内建配置。

**顶层字段**

| 键 | 类型 | 必填/默认 | 允许值 | 含义 |
|---|---|---|---|---|
| `spec_version` | 字符串 | 必填 | `harnessix.product-action-config/v1` | 格式版本；其他值一律无效 |
| `workspace_patch_enabled` | 布尔 | 默认 `true` | | 是否提供审批后写入 Workspace 的 `apply_patch_batch` 工具；平台不满足条件时即使为 `true` 也省略（第12.1节） |
| `process_profiles` | 数组 | 默认 `[]` | 最多 32 项，按 `profile_id` 升序且不重复 | 容器命令 Profile |
| `native_process_profiles` | 数组 | 默认 `[]` | 最多 32 项，按 `profile_id` 升序且不重复；`profile_id` 不得与 `process_profiles` 中的重复 | 不经容器、直接在本机执行的命令 Profile |
| `config_sha256` | 字符串 | 必填 | 64 位小写十六进制 | 除本字段外全部内容的摘要 |

**`process_profiles[]`（容器 Profile）**：模型只能选择 Profile 并按 `selector_policy` 给出有限输入，不能改写下列执行边界。
`selector_policy` 为 `shell_command` 时工具名是 `exec_command.<profile_id>`，否则是 `run_profile.<profile_id>`。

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
| `selector_policy` | 字符串 | 默认 `none` | `none`、`bounded_test_selector`、`shell_command` | 模型能给固定命令追加什么：`none` 不能追加；`bounded_test_selector` 只能追加最多 32 个相对测试选择器（单个不超过 512 字节、合计不超过 8192 字节，不以 `-`、`/`、`\` 或盘符开头，不含 Shell 元字符，路径部分不含 `..`）；`shell_command` 由模型给出整条 Shell 命令，此时 `program` 必须是 `sh`/`bash`/`dash`/`zsh` 且 `arguments` 恰为 `["-c"]` 或 `["-lc"]` |
| `persistent_dependencies` | 布尔 | 默认 `false` | 只能用于 `shell_command`，且不能与 `secret_refs` 同时使用 | 为 `true` 时命令可使用宿主登记的持久依赖目录（容器内 `/harnessix/deps`，环境变量 `HARNESSIX_DEPENDENCIES`）；宿主没有依赖目录登记时调用以 `task_dependencies_unavailable` 失败 |
| `timeout_seconds` | 整数，单位秒 | 默认 300 | 1～3600 | 单次运行的总时限 |
| `max_output_bytes` | 整数，单位字节 | 默认 1,048,576（1 MiB） | 1024～8,388,608（8 MiB） | 输出预算 |
| `network_mode` | 字符串 | 默认 `none` | v1 只允许 `none` | 容器网络 |
| `cpu_limit` | 数，单位 CPU 核 | 默认 1.0 | 大于 0，不超过 32 | CPU 上限 |
| `memory_bytes` | 整数，单位字节 | 默认 536,870,912（512 MiB） | 16 MiB～64 GiB | 内存上限 |
| `process_limit` | 整数，单位个 | 默认 128 | 1～4096 | 容器内进程数上限 |
| `secret_refs` | 对象数组 `{name, version}` | 默认 `[]` | 最多 16 项，按（名称，版本）升序且不重复 | 注入容器的凭据：必须是 Product Config `secret_sources` 中名称与版本都相同的凭据，以同名环境变量注入，因此名称必须能作为环境变量名 |
| `tmpfs_bytes` | 整数，单位字节 | 默认不设置（容器 `/tmp` 为 64 MiB） | 64 MiB～8 GiB，且小于 `memory_bytes` | 更大的 `/tmp` 临时文件系统（仍不可执行，计入内存上限） |
| `workspace_path` | 字符串 | 默认不设置（Workspace 挂载到 `/workspace`） | 规范的容器内绝对路径，不超过 256 个字符，不能位于 `/tmp`、`/harnessix`、`/proc`、`/sys`、`/dev` 之下 | Workspace 在容器内的挂载路径 |
| `workspace_mode` | 字符串 | 默认 `read_only` | `read_only`、`snapshot` | `snapshot` 时每次命令在 Workspace 的一次性可写副本中运行，结束即丢弃；源码仍只能经 Patch 修改 |
| `environment` | `[名称, 值]` 二元数组的数组 | 默认 `[]` | 最多 32 项，按名称升序且不重复；名称符合 `^[A-Za-z_][A-Za-z0-9_]{0,127}$`，不能是代理变量（`HTTP_PROXY` 等）或以 `HARNESSIX_` 开头；值是不超过 1024 字节的单行文本 | 宿主固定的非 Secret 环境变量 |
| `profile_sha256` | 字符串 | 必填 | 64 位小写十六进制 | 除本字段外全部内容的摘要 |

**`native_process_profiles[]`（原生 Profile）**：沙箱后端（`seatbelt`、`bubblewrap`）与 `external_boundary` 的工具名是
`exec_command.<profile_id>`，`host` 的工具名是 `host_command.<profile_id>`。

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
| `timeout_seconds` | 整数，单位秒 | 默认 300 | 1～3600 | 单条命令的总时限 |
| `max_output_bytes` | 整数，单位字节 | 默认 1,048,576 | 1024～8,388,608 | 输出预算 |
| `environment` | `[名称, 值]` 二元数组的数组 | 默认 `[]` | 规则同容器 Profile；非 `external_boundary` 后端另外不能覆盖 `HOME`、`TMPDIR`/`TMP`/`TEMP`、`XDG_*` 与包管理器缓存变量（`PIP_CACHE_DIR`、`UV_CACHE_DIR`、`npm_config_cache`、`YARN_CACHE_FOLDER`、`GOCACHE`） | 命令只得到这些变量，不继承 `agent-server` 的环境 |
| `profile_sha256` | 字符串 | 必填 | 64 位小写十六进制 | 除本字段外全部内容的摘要 |

启动时产品逐个探测 Profile（容器引擎与镜像、沙箱后端、凭据版本）；探测不通过的 Profile 只省略对应工具，并在能力报告中给出原因，
不会把同一命令降级到宿主 Shell（第12.2节）。

## 5. 严格读取与诊断

Product Config限制为256 KiB、最大深度32、最大节点20,000，拒绝重复Key、非有限数、NUL、非UTF-8、
未知字段和未知版本。POSIX上还要求目标为当前用户拥有的普通文件、硬链接数为1且Group/Other无任何权限；读取前后
对象身份和元数据发生变化时拒绝。

离线诊断命令：

```bash
uv run harnessix config diagnose \
  --config ./private/product-config.json \
  --profile primary \
  --state-database ./private/config-audit.db
```

诊断检查配置合同、Profile能力、SDK依赖、Secret版本和值格式，不发起网络请求。`ready=true`时退出0，否则退出2。
指定`--state-database`会持久化配置Snapshot，但不会保存Secret值。

## 6. Agent Server参数

| 参数 | 必填 | 语义 |
|---|---|---|
| `--config` | 是 | Product Config v2路径 |
| `--action-config` | 否 | Product Action Config v1路径；省略时使用内建Patch配置 |
| `--profile` | 否 | 覆盖`active_profile`选择，不修改源文件 |
| `--workspace` | 是 | 已存在目录；不得包含配置和状态目录 |
| `--state-directory` | 是 | 私有状态根；不得包含Workspace或被其包含 |
| `--expected-active-sha256` | 否 | 活动配置CAS的预期旧配置摘要 |
| `--expected-active-profile` | 否 | 活动配置CAS的预期旧Profile |
| `--expected-active-action-sha256` | 否 | 活动Action配置CAS的预期旧摘要 |
| `--git-executable` | 否 | 显式Git普通文件路径；不从任意配置字符串执行Shell |

Product配置变化时核对Product摘要/Profile，Action配置变化时核对Action摘要；两个指针在同一SQLite事务中切换。任一CAS冲突都
回滚双方、关闭已打开组件且不开放stdio。相同组合重复启动幂等，不要求把现值作为期望值再次提交。

### 6.1 `harnessix code`参数与优先级

```text
harnessix code [WORKSPACE] [--config PATH] [--action-config PATH] [--profile ID]
    [--state-directory PATH] [--resume THREAD_ID] [--git-executable PATH]
    [--expected-active-sha256 SHA] [--expected-active-profile ID]
    [--expected-active-action-sha256 SHA]
```

| 配置项 | 显式CLI | 环境变量 | 默认值/结果 |
|---|---|---|---|
| Workspace | 位置参数 | 无 | 当前目录；必须严格解析为已存在目录 |
| Product Config | `--config` | `HARNESSIX_PRODUCT_CONFIG` | 用户级`.harnessix/config.json` |
| Product Action Config | `--action-config` | `HARNESSIX_PRODUCT_ACTION_CONFIG` | 省略后使用版本化内建配置 |
| 客户端状态根 | `--state-directory` | `HARNESSIX_PRODUCT_STATE_DIRECTORY` | 用户级`.harnessix/workspaces/<workspace-fingerprint>` |
| Profile | `--profile` | 无 | 省略后由Product Config的`active_profile`选择 |
| 恢复Thread | `--resume UUID` | 无 | 省略后使用Client State中已保存且仍属于当前Workspace的选择 |
| Git | `--git-executable` | 无 | 省略后由`agent-server`现行组合根处理 |

优先级为“显式CLI > 对应环境变量 > 固定默认值”。客户端状态根直接保存`client-state.json`和锁文件；服务端运行状态
固定传给`<state-root>/runtime`，避免两个Schema共享同一文件命名空间。子进程命令固定使用当前`sys.executable`：

```text
python -m harnessix agent-server --config CONFIG --workspace WORKSPACE
    --state-directory STATE_ROOT/runtime [--action-config ACTIONS] [--profile ID]
    [--expected-active-sha256 SHA] [--expected-active-profile ID]
    [--expected-active-action-sha256 SHA] [--git-executable PATH]
```

CLI不接受任意Server argv，不通过Shell拼接，也不会把环境变量或Secret复制到命令行。Workspace不可用、TUI依赖缺失和
启动前产品错误均输出稳定单行JSON并退出2。

## 7. Secret与环境隔离

1. 每个Secret环境变量只能映射一个`SecretReference`；
2. Provider引用必须和Source的名称、版本完全一致；
3. 不复用Action数据库密码、Git凭据和Provider API Key；
4. 禁止设置`OPENAI_CUSTOM_HEADERS`或`ANTHROPIC_CUSTOM_HEADERS`注入额外认证，Provider Key校验会拒绝相关环境；
5. 子进程、Hook、MCP和Tool环境必须使用各自Execution Plan白名单，不继承整个宿主环境；
6. Secret轮换时先更新Secret系统，再提高配置中的版本，诊断通过后用活动CAS切换；
7. 旧进程持有的Provider Bundle不会因环境变量变化自动热更新，必须受控重启。

## 8. 配置变更流程

```mermaid
sequenceDiagram
    participant O as Operator
    participant F as Product与Action配置文件
    participant D as Diagnose CLI
    participant S as agent-server
    participant A as Config Audit Store
    O->>F: code configure创建或CAS替换v2
    O->>D: code doctor(product, actions, profile, workspace)
    D->>F: 安全读取并计算两个配置摘要
    D-->>O: 脱敏检查与ready
    O->>S: 启动并携带expected active摘要
    S->>A: 保存两个Snapshot并结算旧Action Route
    S->>A: 原子CAS activate Product + Action
    A-->>S: 成功或冲突
    S-->>O: 成功开放stdio或失败关闭
```

配置变化必须产生新的源摘要和语义摘要。优先使用`code configure`执行受锁保护的创建/替换；不要直接编辑运行中进程
已加载的文件并假设自动生效。Doctor只证明一次只读观察，Server启动时会重新校验。

## 9. 源码与测试映射

| 配置职责 | 源码 | 关键符号 | 测试 |
|---|---|---|---|
| 旧服务环境变量 | [历史Settings源码](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/settings.py) | 已删除，不进入当前配置合同 | [0.9.1f收敛测试](../../tests/governance/test_product_runtime_convergence.py) |
| JSON合同 | [`contracts.py`](../../src/harnessix/product_config/contracts.py) | `ProductConfigV2`、`ModelProfile`、`SecretReference` | [`test_contracts_and_codec.py`](../../tests/product_config/test_contracts_and_codec.py) |
| 安全读取 | [`codec.py`](../../src/harnessix/product_config/codec.py) | `read_product_config_bytes`、`decode_product_config_bytes` | [`test_contracts_and_codec.py`](../../tests/product_config/test_contracts_and_codec.py) |
| Action读取与合同 | [`action_codec.py`](../../src/harnessix/product_config/action_codec.py)、[`action_contracts.py`](../../src/harnessix/product_config/action_contracts.py) | `load_product_action_config`、`ProductActionConfigSnapshot` | [`test_action_config_runtime.py`](../../tests/product_config/test_action_config_runtime.py) |
| 双配置Store与恢复 | [`action_store.py`](../../src/harnessix/product_config/action_store.py)、[`action_runtime.py`](../../src/harnessix/product_actions/action_runtime.py) | `SQLiteProductRuntimeConfigStore`、`ProductActionRuntimeOwner` | [`test_action_config_runtime.py`](../../tests/product_config/test_action_config_runtime.py)、[`test_action_runtime.py`](../../tests/product_actions/test_action_runtime.py) |
| Secret与诊断 | [`runtime.py`](../../src/harnessix/product_runtime/provider_bundle.py) | `environment_secret_provider`、`diagnose_configuration` | [`test_provider_credentials.py`](../../tests/product_config/test_provider_credentials.py) |
| 启动装配 | [`server.py`](../../src/harnessix/product_runtime/server.py) | `run_product_stdio` | [`test_server_and_cli.py`](../../tests/product_runtime/test_server_and_cli.py) |
| TUI产品组合根 | [`product_ui/cli.py`](../../src/harnessix/product_ui/cli.py) | `code_main`、`_default_config`、`_default_state_directory`、`_server_command` | [`tests/product_ui/test_cli.py`](../../tests/product_ui/test_cli.py) |
| 读取时限默认值 | [`read_time_limit.py`](../../src/harnessix/product_config/read_time_limit.py) | `workspace_read_timeout` | [`test_read_time_limit.py`](../../tests/product_config/test_read_time_limit.py) |
| MCP 配置与信任记录 | [`mcp_config.py`](../../src/harnessix/product_config/mcp_config.py)、[`mcp_trust.py`](../../src/harnessix/product_config/mcp_trust.py)、[`mcp_status.py`](../../src/harnessix/product_config/mcp_status.py) | `load_mcp_config`、`resolve_mcp_server`、`load_mcp_trust`、`trust_mcp_server` | [`test_mcp_product.py`](../../tests/product_actions/test_mcp_product.py) |
| Workspace 信任 | [`workspace_trust.py`](../../src/harnessix/product_ui/workspace_trust.py) | `confirm_workspace_trust`、`remember_trust` | [`test_workspace_trust.py`](../../tests/product_ui/test_workspace_trust.py) |
| 命令免询问规则 | [`approval_rules.py`](../../src/harnessix/product_ui/approval_rules.py) | `load_rules`、`save_rules`、`CommandRules` | [`test_approval_rules.py`](../../tests/product_ui/test_approval_rules.py) |
| 客户端恢复状态 | [`product_ui/contracts.py`](../../src/harnessix/product_ui/contracts.py)、[`state_store.py`](../../src/harnessix/product_ui/state_store.py) | `ClientStateV1`、`ClientStateStore` | [`test_state_store.py`](../../tests/product_ui/test_state_store.py) |
| 私有 JSON 写入 | [`private_json.py`](../../src/harnessix/product_config/private_json.py) | `serialized_update`、`write_private_json` | [`test_private_json_concurrency.py`](../../tests/product_config/test_private_json_concurrency.py) |

## 10. 已知限制

- Product Config只有JSON v2，没有分层Include、热加载或集中配置服务；
- Secret Source当前只有进程环境，尚无系统Keychain、Vault/KMS或云Secret Manager Provider；
- `base_url`与Credential、地域、组织和Egress策略未形成统一绑定合同；
- CLI参数、环境变量和配置没有统一优先级框架；
- `harnessix code`只为Product/Action配置路径和客户端状态根定义环境覆盖，Profile、Resume、CAS前提和Git仍要求显式参数；
- Action配置没有向导、迁移命令、热加载、集中式签名分发或保留策略；
- 当前配置没有任务级费用上限和账户账单对账字段；
- 配置审计是本地SQLite，不是远程不可抵赖审计服务。

## 11. `harnessix code configure`

最小非交互示例：

```bash
uv run harnessix code configure \
  --config "$HOME/.harnessix/config.json" \
  --provider-kind openai_chat \
  --base-url https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --model qwen-plus \
  --api-key-env DASHSCOPE_API_KEY \
  --non-interactive
```

思考设置：`--thinking-protocol`默认`auto`，只对已求证的端点与模型族预设并默认只在工具步骤思考——百炼`dashscope.aliyuncs.com`上的`deepseek-v4*`（DashScope `enable_thinking`，并不发送`tool_choice`）、`qwen3.8-max*`与`qwen3.8-flash*`（DashScope `enable_thinking`，0.10.0b19起），以及`api.deepseek.com`上的`deepseek-v4*`/`deepseek-flash*`（`thinking.type`）；其余端点不发送思考参数。预设Profile的输出上限为32768、SSE帧80000、响应12 MiB、请求超时900秒、I/O超时180秒。`--thinking off|every_step|tool_steps`覆盖思考模式，`--thinking-protocol none`不发送思考参数。没有已核对开关的端点写`--thinking`会被拒绝，并提示改用`--thinking-protocol`显式指定或去掉该参数。声明了`--context-window-tokens`时，默认输出上限不超过窗口的四分之一；思考需要至少16384的输出上限，四分之一窗口放不下时（窗口小于65536）默认关闭思考，显式要求思考时输出上限放到窗口允许的最大值。`--tool-choice send|omit`覆盖工具选择预设。

命令只接收环境变量**名称**，不会提示或读取Key值。成功输出`ConfigurationWriteReceipt` JSON，其中只有操作、旧/新Source
摘要、Config摘要、时间和Receipt摘要。默认新建；替换必须同时携带：

```bash
uv run harnessix code configure [同一组配置参数] \
  --replace \
  --expected-source-sha256 <doctor或既有收据确认的64位小写摘要> \
  --non-interactive
```

只有摘要而没有`--replace`返回`product_config_write_invalid`；只有`--replace`而没有摘要返回
`product_config_expected_digest_required`；摘要变化返回`product_config_conflict`。`product_config_commit_unknown`表示原子发布可能
已经发生，必须读取当前文件并运行Doctor，不得直接自动重试。配置父目录在POSIX必须为当前用户0700，目标与锁为0600；链接、
Junction、硬链接锁或不安全身份失败关闭。

## 12. `harnessix code doctor`与启动Preflight

```bash
export DASHSCOPE_API_KEY='由外部Secret机制注入'
uv run harnessix code doctor /absolute/workspace \
  --config "$HOME/.harnessix/config.json" \
  --action-config "$HOME/.harnessix/actions.json" \
  --state-directory "$HOME/.harnessix/workspaces/<fingerprint>" \
  --json
```

`doctor`离线检查两个配置文件、v2/v1合同、Profile、Provider SDK、Secret引用、平台只读端口、Action能力、Workspace、State、TUI及可选Git，
以及状态目录`runtime`里已有数据的格式（`product_state_format`：较早版本写入的数据报`product_state_version_unsupported`，
修复动作`export_and_delete_old_state`，见[升级说明](upgrade-and-rollback.md)第3节）。
`--no-tui`把TUI改为Advisory，适合仅启动`agent-server`的环境。所有Required通过时退出0，否则打印完整报告并退出2。报告中
没有绝对路径、环境值、API Key或原始异常；`workspace_fingerprint`是不可逆摘要。命令不创建配置、State、数据库、Session、
Thread，不启动Transport，也不进行Provider网络请求。

直接运行`harnessix code WORKSPACE`时，同一Preflight在加载Textual、打开Client State和启动子进程前执行。子进程中的
`run_product_stdio`再次执行Preflight，并继续执行两个配置重读及摘要核对、Workspace/State隔离、取得状态目录独占锁后只读拒绝旧版本数据（`product_state_version_unsupported`）、Provider/Action Owner构造、旧Route恢复和原子激活CAS；不要把Doctor旧报告
作为跳过Server校验的授权材料。Windows原生提供文件/搜索及可信快照读取，满足本地固定NTFS条件时另外装配审批Patch；
显式Git由[原生读取候选](../changes/m09-r4-windows-native-git-read.md)核对绝对EXE及实际Owner能力。

## 12.1 默认Patch配置边界

省略外部Action文件时使用内建`workspace_patch_enabled=true/process_profiles=[]`。POSIX安全端口成立，或Windows原生构建及真实Root的本地固定NTFS探测通过时，广告
`apply_patch_batch`；不支持的宿主/卷或POSIX缺少no-follow原语时生成`omitted/platform_not_supported`，产品仍可只读启动。显式Action文件可将
`workspace_patch_enabled`设为`false`，但切换已激活配置必须提交上一Action摘要。模型配置v2、Provider选择和Secret引用不会隐式
获得写权限字段。
Windows仅支持普通文件逻辑0644、默认数据流与权限一致替换；支持广告不是免审批权限，也不是完整Windows商业支持。
具体流程、错误、取消及恢复见[原生NTFS详设](../changes/m09-r4-windows-native-file-transactions.md)。

Doctor中的单项省略是Advisory，不等于Runtime一定会使用旧报告。正式启动重新探测能力并构造同源Catalog；报告最多有效600秒，
Catalog安装前再次检查过期、Schema、Binding与Executor Evidence。

## 12.2 固定Process Profile配置边界

`harnessix code --action-config`与`HARNESSIX_PRODUCT_ACTION_CONFIG`均可启用固定Profile；显式CLI优先。内部
`run_product_stdio(action_config=...)`只保留给嵌入式宿主与测试，不能与`action_config_path`同时传入。

每个Profile必须固定绝对Container Engine路径、不可变镜像Digest、容器内Program、固定argv、Selector策略、无网络模式、CPU/
内存/PID/输出/超时预算及版本化Secret引用。启动探测失败时只省略对应`run_profile.<id>`；不会把同一命令降级到宿主Shell。

切换或删除旧Profile前应先确保其Route已经终态。启动恢复用上一活动Action快照重建旧Binding；旧Process仍要求原Engine、镜像、
Owner、Sandbox和Secret版本可证明。若旧`pending_approval/ready`的Binding不能由候选精确承接，或旧UNKNOWN无法完成对账，启动
失败并保持旧活动指针，不自动迁移批准或重放命令。

## 13. 0.9.1d/e5源码与测试映射

| 职责 | 源码 | 测试 |
|---|---|---|
| 草案、写入收据、预检报告 | [`product_contracts.py`](../../src/harnessix/product_config/product_contracts.py) | [`test_product_contracts.py`](../../tests/product_config/test_product_contracts.py)、[`test_schemas.py`](../../tests/product_config/test_schemas.py) |
| 原子创建与CAS替换 | [`wizard.py`](../../src/harnessix/product_config/wizard.py) | [`test_wizard.py`](../../tests/product_config/test_wizard.py) |
| 配置与环境预检 | [`preflight.py`](../../src/harnessix/product_runtime/preflight/runner.py)、[`preflight_configuration.py`](../../src/harnessix/product_runtime/preflight/configuration.py)、[`preflight_environment.py`](../../src/harnessix/product_runtime/preflight/environment.py) | [`test_preflight.py`](../../tests/product_runtime/test_preflight.py) |
| CLI分派与无副作用边界 | [`product_ui/cli.py`](../../src/harnessix/product_ui/cli.py) | [`tests/product_ui/test_cli.py`](../../tests/product_ui/test_cli.py) |
| Server重校验 | [`server.py`](../../src/harnessix/product_runtime/server.py) | [`test_server_and_cli.py`](../../tests/product_runtime/test_server_and_cli.py) |

0.9.1d最终验证Revision `93723773676349fbfbe0ef42c26d9000cce379c8`已由
[CI 34735529084](https://github.com/carrie1988/Harnessix/actions/runs/34735529084)完成三平台及完整矩阵验收。e5配置、
Doctor、原子CAS和启动恢复绑定实现Revision `e5b7a8a4072dcb0ed4992ea94e2e0a8420f24a58`，并由
[CI 35439332019](https://github.com/carrie1988/Harnessix/actions/runs/35439332019)完成七任务全矩阵验收后关闭。

## 14. MCP 配置 `mcp.json`

用户级 MCP Server 声明（ADR 0127），使用方式与信任流程见[使用 MCP](mcp.md)。

- **位置**：`~/.harnessix/mcp.json`（Windows 上是 `%USERPROFILE%\.harnessix\mcp.json`），没有命令行或环境变量可以改位置；不读取仓库内的 MCP 配置。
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
启动进程环境里存在的 `LANG`、`LANGUAGE`、`LC_ALL`、`LC_CTYPE`、`TMPDIR` 与代理变量 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY`（大小写两种写法），以及 `env` 声明的变量；同名时以 `env` 为准。继承的变量不计入信任指纹；带用户名或密码（含 `@`）的代理地址也从工具结果中抹去。每个 Server 建立连接与首次读取工具列表各有 120 秒期限。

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

## 15. MCP 信任记录 `mcp-trust.json`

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

## 16. Workspace 信任记录 `trusted-workspaces.json`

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

## 17. 命令免询问规则 `approval-rules.json`

在终端界面审批沙箱外命令（工具名以 `host_command.` 开头）时，用户可以选择“以后不再询问”，产品把命令前缀保存为本 Workspace 的规则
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

## 18. 客户端恢复状态 `client-state.json`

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

## 19. 内部 JSON 文件（不得手工编辑）

以下文件由产品写入并在读取时按合同与摘要校验，手工修改会使对应的进程记录、备份或恢复被拒绝。

| 文件 | 位置 | 用途 | 写入方 | 用户可否编辑 |
|---|---|---|---|---|
| `receipt.json` | `<状态根>/runtime/process-owner/runs/<process_id>/` | 一次命令运行的回执（`harnessix.process-owner-receipt/v1` 或 `v2`）：退出状态与输出观察，与同目录的 `stdout.bin`、`stderr.bin` 一起供启动恢复和输出读取使用 | Process Owner | 否 |
| `manifest.json` | `harnessix state backup --backup-directory` 指定的备份目录 | 备份清单（`harnessix.product-state-backup/v1`）：备份中每个文件的路径与摘要，`state verify`、`state restore` 按它核对 | `harnessix state backup` | 否 |
| `backup-<backup_id>.json` | 状态根旁的锚点目录 `.harnessix-state-owner-<摘要>/` | 备份回执（`harnessix.product-state-backup-receipt/v1`）；恢复只信任这里的回执，不信任备份目录自身 | `harnessix state backup` | 否 |
| `restore-active.json` | 锚点目录 | 未结算恢复的活动指针；存在时产品拒绝初始化该状态根（`product_state_restore_pending`），须先用 `harnessix state recover` 完成或回退 | `harnessix state restore` | 否 |
| `restore-<restore_id>/plan.json`、`result.json`、`rollback.json` | 锚点目录 | 恢复 Journal：恢复计划、完成结果与回退结果 | `harnessix state restore`、`harnessix state recover` | 否 |

锚点目录与状态根同级，名称中的摘要由状态根目录名（NFC 规范化并折叠大小写后）的 SHA-256 得到，因此整体替换状态根不会带走锁、回执与 Journal。

## Windows Git宿主状态与安全配置

Windows `--git-executable`必须是绝对普通EXE，默认stdio复用现有产品私有状态Root。
独立CodingToolRuntime/GitContextSource宿主需显式传入外部私有`git_state_directory`。
该Root内沿用`execution-plans.db`及`process-owner/`，需满足私有权限和所有权要求，
不得与Workspace互相包含或经Junction改指。
Provider保护材料由默认产品传入原Owner，先保护输出后计量和落盘；不把凭据作为Git环境注入。
仓库可执行Filter和外部Include被拒绝，而不是静默接受后运行。完整合同见
[Windows Git读取详设](../changes/m09-r4-windows-native-git-read.md)。
