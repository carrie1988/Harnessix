---
doc_type: deployment-design
status: current
version: 29
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - deployment
  - product_runtime
  - host
  - product_state
  - app_server
  - sdk
related_adrs:
  - docs/adr/0062-local-first-v1-commercial-boundary.md
  - docs/adr/0071-headless-app-server-and-sdk-lifecycle.md
  - docs/adr/0081-single-coding-agent-product-boundary.md
  - docs/adr/0089-bounded-local-transport-lifecycle.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/product_runtime/test_server.py
  - tests/product_runtime/test_agent_server_process.py
  - tests/product_runtime/test_preflight.py
  - tests/host/test_embedded_postgres.py
  - tests/host/test_turns.py
  - tests/product_state/test_state_ownership.py
  - tests/app_server/test_stdio.py
  - tests/product_ui/test_stdio_product.py
supersedes: []
---

# Harnessix Code 部署与运维

## 1. 摘要

Harnessix Code 安装在用户自己的电脑上：一个命令行程序、每个工作区一个服务进程与一个内嵌数据库。没有需要单独部署的服务，
也不监听网络端口。本页说明它怎样运行、数据放在哪里，具体操作见各专题：

| 主题 | 文档 |
|---|---|
| 快速上手与日常使用 | [快速上手](operations/beta-quickstart.md)、[用户手册](operations/user-manual.md) |
| 安装与制品 | [安装与制品](operations/installation.md) |
| 配置 | [配置参考](operations/configuration.md)、[自托管模型](operations/self-hosted-models.md)、[MCP](operations/mcp.md)、[Skill](operations/skills.md) |
| 平台要求 | [平台与运行环境](operations/platforms.md) |
| 升级与退回 | [升级说明](operations/upgrade-and-rollback.md) |
| 恢复与备份 | [故障恢复](operations/recovery.md) |
| 诊断与观测 | [诊断](operations/diagnostics.md) |
| 发布 | [发布流程](operations/release.md) |

旧版本的部署方式（独立的 Action HTTP 服务与 Worker）已经删除，记录在[部署里程碑历史](deployment-milestone-history.md)。

## 2. 入口

| 命令 | 用途 | 审批 |
|---|---|---|
| `harnessix code` | 终端界面 | 在界面中逐次决定 |
| `harnessix exec` | 无人值守执行一项任务，适合脚本与 CI | 由 `--approval-mode` 决定；MCP 工具从不自动批准 |
| `harnessix agent` | 协议命令行客户端，用于集成与调试 | 列出并逐次决定 |
| [Python SDK](modules/sdk.md) | 从其他程序使用 | 由调用方决定 |
| `harnessix agent-server` | 服务进程，由以上入口启动 | 不适用 |

不提供远程服务、多用户与集中控制面，见[产品章程](product-charter.md)。

## 3. 运行时的进程

```mermaid
flowchart LR
    User[用户] --> UI[界面、exec、agent 或 SDK]
    UI <-->|Agent Protocol<br/>标准输入输出| Server[harnessix agent-server]
    Server --> PG[(内嵌 PostgreSQL<br/>本机套接字)]
    Guard[守护进程] -.服务退出时停止.-> PG
    Server --> Cmd[沙箱中的命令]
    Server --> MCP[用户信任的 MCP 服务]
    Server --> Model[模型服务]
    Server -.可选.-> OTel[用户的 Collector]
```

- 每个工作区同一时间只有一个服务进程；第二个以 `product_state_busy` 拒绝启动。
- `agent-server` 的标准输出只用于协议。启动失败的原因以 JSON 写在标准错误的最后一行。
- 界面退出、标准输入关闭或收到终止信号时：取消正在执行的各轮，停止命令、MCP 服务与数据库，然后退出。等待审批的保留到下次。
- 服务被强行结束时，由守护进程停止数据库，下次启动从检查点继续。

## 4. 启动顺序

1. 确认状态目录中的数据由当前版本写入。
2. 执行启动前检查：配置、密钥、沙箱、工作区与状态目录。只读取，不修改。
3. 读取配置，确认检查之后没有变化。
4. 取得状态目录的独占锁；上次恢复没有完成时拒绝启动。
5. 启动数据库并升级表结构，同时连接用户信任的 MCP 服务。
6. 记录本次使用的配置；调用方指定的配置与记录不同时拒绝启动。
7. 清理过期内容，启动引擎，接管没有结束的任务。
8. 等待客户端握手。

任何一步失败都会按相反的顺序释放已经启动的资源，并给出稳定的错误码。

## 5. 数据位置

| 内容 | 位置 |
|---|---|
| 配置、MCP 声明、信任记录 | `~/.harnessix/` |
| 界面状态与命令免询问规则 | 状态目录 `~/.harnessix/workspaces/<工作区指纹>/` |
| 会话、审批、检查点、修改记录 | 状态目录的 `runtime/postgres`；以 root 运行时在 `/var/lib/harnessix` |
| 锁、备份回执、恢复记录 | 状态目录旁边的 `.harnessix-state-owner-<摘要>/` |
| 数据库的短路径 | `~/.harnessix/run/` 中的符号链接 |
| 命令的缓存、临时文件与过长的输出 | macOS 为 `~/Library/Caches/harnessix`，Linux 为 `~/.cache/harnessix` |

保留期限：对话一直保留；检查点与供撤销的修改保留 7 天，每个会话最近一轮的检查点始终保留；审批时显示的差异到各自的过期时间。
启动时自动清理，不需要维护窗口。每个打开的工作区，数据库约占 130 MB 内存。

## 6. 日常运维

```bash
harnessix code doctor /path/to/repo                # 检查能否启动
harnessix data list                                # 列出各工作区的数据
harnessix data export /path/to/repo --output sessions.json
harnessix data delete --workspace /path/to/repo --confirm <指纹>
```

备份、恢复与中断后的处理见[故障恢复](operations/recovery.md)；全部要求先退出产品。不要自己复制或覆盖数据库文件。

## 7. 安全要求

1. 配置文件 0600，状态目录 0700，都不能位于工作区内；工作区与状态目录不能互相包含。
2. 密钥只通过环境变量提供。
3. 沙箱不能使用时不会改为直接执行：没有执行配置时逐条请你批准，指定了沙箱时拒绝启动。
4. 在容器中运行、并由外层容器负责隔离时，才设置 `HARNESSIX_EXTERNAL_BOUNDARY=1`；此时命令不经审批直接执行。
5. 备份与导出文件含有完整的对话与代码，按敏感数据保管。

详细分析见[威胁模型](threat-model.md)。

## 8. 观测

默认不发送任何数据。设置 `OTEL_EXPORTER_OTLP_ENDPOINT` 后，服务发送模型调用与工具调用的耗时、令牌数与是否成功，不含对话、
代码与密钥，见[观测](modules/observability.md)。没有健康检查端口：是否可以启动用 `doctor` 判断，是否正在运行看协议连接。

## 9. 平台

| 平台 | 状态 |
|---|---|
| macOS（Apple Silicon） | 支持 |
| Linux，glibc 2.34 以上 | 支持；也可以在已经隔离的容器中运行 |
| Windows | 正在适配，完成前不可用；可以在 WSL2 中按 Linux 使用 |

## 10. 源码与测试

| 内容 | 源码 | 测试 |
|---|---|---|
| 命令行入口 | [`cli.py`](../src/harnessix/cli.py)、[`product_ui/cli.py`](../src/harnessix/product_ui/cli.py) | [`tests/product_ui/test_cli.py`](../tests/product_ui/test_cli.py) |
| 启动与组装 | [`product_runtime/server.py`](../src/harnessix/product_runtime/server.py) | [`test_server.py`](../tests/product_runtime/test_server.py)、[`test_agent_server_process.py`](../tests/product_runtime/test_agent_server_process.py) |
| 启动前检查 | [`product_runtime/preflight.py`](../src/harnessix/product_runtime/preflight.py) | [`test_preflight.py`](../tests/product_runtime/test_preflight.py) |
| 数据库与守护 | [`host/postgres.py`](../src/harnessix/host/postgres.py) | [`test_embedded_postgres.py`](../tests/host/test_embedded_postgres.py) |
| 引擎与恢复 | [`host/engine.py`](../src/harnessix/host/engine.py) | [`test_turns.py`](../tests/host/test_turns.py) |
| 状态目录、备份与恢复 | [`product_state/`](../src/harnessix/product_state/) | [`tests/product_state/`](../tests/product_state/) |
| 传输 | [`app_server/stdio.py`](../src/harnessix/app_server/stdio.py)、[`sdk/subprocess.py`](../src/harnessix/sdk/subprocess.py) | [`test_stdio.py`](../tests/app_server/test_stdio.py)、[`test_subprocess_transport.py`](../tests/app_server/test_subprocess_transport.py) |

## 11. 限制

- 从 GitHub 安装，不发布到 PyPI；安装时要能访问 GitHub。
- 一个服务进程中的多个会话共用一个处理器核心。
- 没有安装器、自动更新、代码签名与正式的容器镜像；仓库中的 `Dockerfile` 目前不能构建，见[安装与制品](operations/installation.md#6-开发命令镜像)。
- 旧版本的会话与备份不能读取。
