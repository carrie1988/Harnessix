---
doc_type: adr
status: current
version: 2
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners: [core]
modules: [coding, host, sandbox, app_server, product_runtime]
related_adrs:
  - docs/adr/0190-the-readability-gate-checks-the-policy-not-a-snapshot.md
related_tests:
  - tests/coding/test_confinement.py
  - tests/host/test_turns.py
  - tests/governance/test_sqlite_entry_point.py
supersedes: []
---

# ADR 0214 Agent 核心换成 dcode，运行底座换成 AgentWeft

- 状态：已接受，产品负责人 2026-12-29 批准
- 日期：2026-12-29

## 背景

- Harnessix 自己实现了执行内核、工具、审批账本、补丁、进程监督、MCP、Skill、上下文压缩、会话存储与评测包，共约
  8.2 万行源码、988 个类、198 条跨包依赖。大部分改动都花在维护这些通用能力上，而不是编程体验本身。
- 开源的 dcode（`deepagents-code`）已经提供完整的编程 Agent；AgentWeft 提供可恢复任务、审批、观测与评测。
- 产品负责人要求：功能对齐，性能与业务指标不劣化，代码复杂度下降，尽量复用 dcode 已有的能力。

## 候选方案

1. **保持自研核心。** 不采纳：复杂度继续增长，通用能力要长期自己维护。
2. **只换运行底座，保留自研 Agent。** 不采纳：工具、压缩、Skill、MCP 仍是重复实现，复杂度下降有限。
3. **直接使用 dcode 自带的界面与存储。** 不采纳：会丢掉 Harnessix 的界面、协议、SDK、审批规则与沙箱策略。
4. **Agent 核心用 dcode，运行底座用 AgentWeft，保留 Harnessix 的产品部分（本决策）。**

## 决策

1. 分层与职责：

   | 部分 | 位置 | 来源 |
   |---|---|---|
   | 界面、命令行、协议、SDK、配置 | `product_ui`、`cli.py`、`exec_cli.py`、`protocol`、`sdk`、`product_config` | 保留 |
   | Agent 核心：提示词、工具、压缩、Skill、MCP | `coding` | dcode，只补它没有的行为 |
   | 命令沙箱 | `sandbox` | 保留策略，由新核心调用 |
   | 任务、检查点、审批、观测 | `host` | AgentWeft |
   | 评测 | `benchmarks` | `agentweft_eval` |

   两部分只在 `app_server.service.AgentApplicationService` 相接：一轮对话是 AgentWeft 的一个任务。
2. 会话与检查点存放在随产品安装的 PostgreSQL 中，每个工作区一个，只监听本机套接字。旧版 SQLite 会话不导入。
3. 检查点与修改记录保留 7 天，每个会话最近一轮始终保留（`host.retention`）。
4. 旧核心的源码、测试与自建评测包删除，不保留两套实现。
5. 会话开始时，为用户还没有提交的改动保存副本，最多 256 MB，放在工作区之外（`coding.existing_changes`）。ADR 0131 曾因存储、
   大小与敏感内容而不采用这个办法；评测表明只靠提示仍会误删，而未提交的内容无法从 Git 找回，因此改为保存，并限定大小、
   保留次数，不保存 `.env` 等不能提供给模型的文件。

## 已批准的质量规则变化

`scripts/quality_ratchet.py --base e1ea8af7` 报告的放宽都已登记到 `governance/quality-exceptions.toml`：

| 检查项 | 条目 | 旧 | 新 |
|---|---|---|---|
| `sqlite_entry_point._ALLOWED` | `product_runtime/cli.py` | 不在清单中 | 在清单中 |
| `comment_check.DEFAULT_ROOTS` | `packages/evalkit/src`、`packages/harnessix-evals/src/harnessix_evals` | 要检查 | 目录已删除，不再列出 |

第一项：

- 用途：`harnessix config diagnose --state-database <文件>` 把每次启动使用的配置保存到用户指定的 SQLite 文件。旧版经
  统一的连接入口写入，该入口随会话存储一起删除。
- 为什么不整改：参数的含义就是 SQLite 文件，改用别的格式会破坏现有用法；为一处写入重建连接入口只会增加代码。
- 总数从 2 处降到 1 处。
- 收回条件：以后取消这个参数时，同时删除登记。

第二项只是去掉已经不存在的目录，其余代码的检查范围不变。

跨包依赖由 198 条降到 62 条，依赖环由 3 个降到 0 个。

## 后果

1. **复杂度下降。** 源码由 82,080 行降到约 18,100 行，类由 988 个降到约 280 个，函数由 5,026 个降到约 1,320 个，
   没有超过 600 行的文件。
2. **可恢复性提高。** 服务被强行结束后，下次启动从检查点继续，已开始的命令不重做。
3. **要求 Python 3.14 与 glibc 2.34 以上。** 安装体积由 77 MB 增到约 348 MB，数据库常驻约 129 MB 内存。
4. **行为差异。** 撤销按文件逐次进行且只保留 7 天；7 天前的轮次不能再分叉；没有跨多个文件的原子修改；工具名改为
   dcode 的名称；旧备份不能恢复到新版本。
5. **只在 GitHub 发布。** AgentWeft 采用 Apache-2.0，不发布到 PyPI；Harnessix 按提交从 GitHub 安装它，因此自己也只创建
   GitHub Release，因为 PyPI 不接受 Git 依赖。
6. **Windows 使用同一套核心与运行底座。** 差别只在数据库的启动方式、命令的解释程序与路径写法，见 `docs/modules/host.md` 与
   `docs/modules/coding.md`。Windows 没有命令沙箱，仍是预览支持。
7. **旧版本单独维护。** 旧核心的代码与测试保存在分支 `maintenance/0.10`，主干只有新实现。

## 验证

1. `tests/coding`、`tests/host`、`tests/app_server` 与 `tests/product_runtime` 使用真实的数据库、沙箱与服务进程。
2. `python -m scripts.host_benchmark` 测量多步、多轮、多会话与强行结束后重启，超过上限时以非零状态退出。
3. `benchmarks/engineering`：真实模型完成 10 道工程题，两轮共 40 次，39 次修好。
4. `benchmarks/multilingual`：新旧版本在同一批任务上配对运行，由 SWE-bench 官方判分。通过标准在运行前确定：
   解决率最多低 10 个百分点，耗时中位数最多慢 2 分钟。
