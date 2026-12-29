---
doc_type: module-design
status: current
version: 22
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - sandbox
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/coding/test_confinement.py
  - tests/coding/test_containers.py
supersedes: []
---

# 本机沙箱（sandbox）模块设计

## 模块摘要

[`src/harnessix/sandbox`](../../src/harnessix/sandbox/) 决定命令能读写什么、能看到哪些环境变量，并转换成操作系统
沙箱的参数：macOS 使用 Seatbelt，Linux 使用 bubblewrap。它只生成参数，不启动用户的命令。

- 上游：`coding.machine` 执行命令，`product_runtime` 做启动检查。
- 下游：只依赖标准库与操作系统。

## 需求背景

模型给出的命令不可信。让用户逐条审批会打断工作，因此命令默认自动执行，但只能在沙箱中执行，造成的影响限于工作区。

## 设计目标

1. 命令只能写入工作区、私有目录与用户另外允许的目录。
2. 看不到凭据、其他工作区和其他程序的数据。
3. 不能使用网络。macOS 上可以访问本机端口，但不能访问本机的网络代理。
4. 文件工具与命令使用同一个范围，没有第二套规则。
5. 沙箱不能使用时停止，不改为直接执行。

## 架构

```mermaid
flowchart LR
    C[执行配置] --> W[host.workplace]
    W --> B[Boundary<br/>一个工作区的读写范围]
    B --> F[文件工具]
    B --> S[seatbelt：macOS]
    B --> L[bubblewrap：Linux]
    P[probe] --> D[启动检查与 doctor]
```

## 执行流程

1. `probe.sandbox_status` 在沙箱中执行一条无害的命令，确认能够使用。
2. `host.workplace` 由执行配置得出 `Boundary`。
3. 每次执行命令时，`seatbelt` 或 `bubblewrap` 由 `Boundary` 生成参数，`coding.machine` 启动它。
4. Linux 上根目录挂载失败时命令并没有开始（`never_started`），最多再试 5 次。

## 接口与数据结构

| 名称 | 说明 |
|---|---|
| `Boundary` | 工作区、私有目录、隐藏目录、可见的例外、另外允许写入的目录、是否只读、端口与环境变量 |
| `seatbelt`、`bubblewrap` | 生成启动命令 |
| `host_environment` | 沙箱外命令的环境变量，同样不含密钥 |
| `sandbox_status` | 沙箱能否使用，以及不能使用的原因码 |
| `container_problem` | 容器引擎与镜像能否使用，不会下载镜像 |

## 失败处理

| 原因码 | 含义 |
|---|---|
| `seatbelt_not_installed`、`bubblewrap_not_installed` | 系统没有沙箱程序 |
| `seatbelt_nested_unavailable` | 已经在另一个沙箱中，macOS 不允许嵌套 |
| `seatbelt_preflight_failed` | 系统拒绝执行 |
| `native_backend_platform_mismatch` | 当前系统没有支持的沙箱 |

查找工作区中的 `.env` 时，条目超过 200,000 个就拒绝执行，而不是漏掉一部分。

## 安全与信任边界

| 内容 | 处理 |
|---|---|
| SSH 密钥、云服务凭据、钥匙串、浏览器数据、命令历史 | 不能读，不能写 |
| 工作区中的 `.env` 与 `.env.*` | 默认不能读；执行配置可以放行 |
| 共用临时目录 | 不可见；使用私有目录。macOS 只放行 `mktemp` 的随机文件名 |
| 环境变量 | 只传递允许列表中的，模型密钥与数据库口令不会进入命令 |
| 网络 | 禁止；需要网络的命令使用 `run_on_host`，每次由用户批准 |
| 本机端口 | macOS 可以监听与访问，供测试使用；环境变量与系统设置中的网络代理端口除外。其他本机服务没有自己的登录验证时，命令可以使用它。Linux 的沙箱有独立的本机网络，访问不到沙箱外的端口 |

## 测试与验证

- [`tests/coding/test_confinement.py`](../../tests/coding/test_confinement.py)：在真实沙箱中尝试越界读写、读取凭据、访问网络与逃逸，两个系统都执行。
- [`tests/coding/test_containers.py`](../../tests/coding/test_containers.py)：传给容器引擎的隔离参数、工作区副本与清理，引擎用脚本代替；CI 中另外在真实容器中尝试联网、写入与取得 root 权限。

## 源码阅读顺序

1. [`confinement.py`](../../src/harnessix/sandbox/confinement.py)：从 `Boundary` 开始，再看 `seatbelt` 与 `bubblewrap`。
2. [`probe.py`](../../src/harnessix/sandbox/probe.py)：能否使用沙箱。
3. [`containers.py`](../../src/harnessix/sandbox/containers.py)：查询容器引擎。

## 限制

- Windows 没有对应的沙箱：命令直接执行，由用户批准。文件工具仍然只能写入 `Boundary` 允许的范围，凭据位置同样不能读取。
- macOS 上没有识别出的本机代理端口可能成为外传途径。
- macOS 上文件名含点号的 `mktemp -t` 前缀不可用。
- 命令可以写入工作区中的任何文件，这类改动没有逐个审批，也不能用 `undo_edit` 撤销。
