---
doc_type: deployment-design
status: current
version: 17
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - product_runtime
  - sandbox
  - host
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/coding/test_confinement.py
  - tests/host/test_embedded_postgres.py
  - tests/product_runtime/test_preflight.py
supersedes: []
---

# Harnessix Code 平台与运行环境

## 1. 支持情况

| 平台 | 状态 | 命令沙箱 |
|---|---|---|
| macOS，Apple Silicon | 支持 | 系统自带的 Seatbelt |
| Linux，glibc 2.34 以上 | 支持 | 需要安装 `bubblewrap` |
| 已经隔离的 Linux 容器 | 支持 | 由外层容器隔离，需要在执行配置中声明 |
| Windows | 预览，见[第 6 节](#6-windows) | 无，命令由你批准；需要沙箱时在 WSL2 中按 Linux 使用 |

需要 Python 3.14。安装后约占 350 MB，运行时内嵌的数据库约占 130 MB 内存。

glibc 2.34 对应 Ubuntu 22.04、Debian 12、RHEL 9 以及更新的版本。

## 2. 文件系统

- 状态目录必须属于当前用户，且其他用户不能访问。
- 状态目录与工作区不能互相包含，用户配置放在工作区之外。
- 状态目录不要放在网络文件系统上。
- 用户目录的路径不能过长：数据库的套接字路径最多 103 个字符。

## 3. 用户

- 当前用户必须在系统用户表中。在容器中用 `--user` 指定任意编号时，需要在 `/etc/passwd` 中加入它。
- 以 root 运行时，数据库由 `nobody` 启动，数据放在 `/var/lib/harnessix`；删除容器前先备份。

## 4. 命令与进程

- 命令没有交互式终端，标准输入为空。
- 取消时停止命令和它的全部子进程。
- 沙箱中的命令不能联网，也不能访问凭据。需要时 Agent 会请求在沙箱外执行，由你批准。

## 5. 容器命令

执行配置可以指定固定摘要的镜像，让 Agent 在其中执行命令。容器没有网络，每次使用新的容器。镜像需要提前下载，产品不会
自动下载。

## 6. Windows

- 命令在 PowerShell 中执行，没有沙箱：只读命令和已保存规则的命令自动执行，其余逐条由你批准。批准后的命令拥有你的全部权限。
- 文件工具仍然只能修改工作区，不能读取凭据。
- 建议安装 [Git for Windows](https://git-scm.com/download/win)。没有它时 Agent 不能自动得知分支、语言版本等环境信息，其他功能不受影响。
- 数据库监听 `127.0.0.1` 上的随机端口，用随机密码登录。安全软件询问时，允许它在本机通信。
- 状态目录必须在 NTFS 磁盘上，访问权限依赖它。
- 自动测试在 Windows Server（x64）上以管理员运行，其他版本与普通用户没有单独验收。

## 7. 源码与测试

- 沙箱：[`src/harnessix/sandbox/confinement.py`](../../src/harnessix/sandbox/confinement.py)、[`tests/coding/test_confinement.py`](../../tests/coding/test_confinement.py)
- 数据库：[`src/harnessix/host/postgres.py`](../../src/harnessix/host/postgres.py)、[`tests/host/test_embedded_postgres.py`](../../tests/host/test_embedded_postgres.py)、[`tests/host/test_windows_postgres.py`](../../tests/host/test_windows_postgres.py)
- 容器：[`src/harnessix/coding/containers.py`](../../src/harnessix/coding/containers.py)、[`tests/coding/test_containers.py`](../../tests/coding/test_containers.py)

## 8. 历史

1.0 之前各平台的验收记录见 [验证证据](../validation/README.md) 与
[范围收敛计划](../changes/m09-to-v1-release-scope-convergence.md)。
