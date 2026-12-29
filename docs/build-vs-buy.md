---
doc_type: governance
status: current
version: 3
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - documentation
  - product
related_adrs:
  - docs/adr/0064-agpl-and-commercial-dual-licensing.md
  - docs/adr/0081-single-coding-agent-product-boundary.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/governance/test_repository_policy.py
  - tests/governance/test_product_runtime_convergence.py
supersedes: []
---

# 自研与复用边界

通用能力使用成熟的上游实现，自己只写产品特有的部分。2026 年 12 月之前 Agent 循环、工具、会话存储与执行治理都是自研的，
改变的原因见 [ADR 0214](adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md)。

## 1. 决策表

| 能力 | 决策 | 说明 |
|---|---|---|
| Agent 循环、文件工具、命令工具、上下文压缩、子 Agent、Skill | 复用 dcode | [`coding`](modules/coding.md) 只补它没有的行为，例如审批前的差异、撤销、没做完就停下时的提示 |
| MCP 的连接与调用 | 复用 dcode 与官方协议 SDK | 配置、信任与审批规则自研 |
| 可恢复任务、检查点、审批等待、事件 | 复用 AgentWeft | [`host`](modules/host.md) 把一轮对话作为一个任务 |
| 数据库 | 复用 PostgreSQL，程序随安装包提供 | 会话的表结构自研 |
| 模型调用 | 复用 LangChain 与供应商 SDK | 连接、代理、重试、参数修复与错误说明自研 |
| 系统沙箱、容器 | 复用 Seatbelt、bubblewrap、Docker | 读写范围与参数自研，见 [`sandbox`](modules/sandbox.md) |
| 审批规则 | 自研 | 哪些操作要批准，决定产品的安全性 |
| 协议与 Python SDK | 自研合同，使用 JSON-RPC | 对外公开并保持兼容，不受上游升级影响 |
| 终端界面 | 自研，使用 Textual 渲染 | 交互方式是产品的一部分 |
| 观测 | 复用 AgentWeft 与 OpenTelemetry | 只决定发送什么内容 |
| 评测 | 复用 `agentweft_eval`、Harbor 与 SWE-bench 官方判分 | 题目与判据自研 |
| 搜索、Git、Shell | 使用系统程序 | 不重新实现 |

## 2. 怎样扩展上游

1. 先查上游是否已经支持，再查能否用它的中间件或配置实现，最后才自己写。
2. 只使用上游的公开接口。必须依赖内部接口时，用测试固定所依赖的行为，升级时能立即发现变化。
3. 通用的改进提交给上游或 AgentWeft，不在本仓库长期保留副本。
4. 上游的名称与类型不出现在公开协议中，替换上游时客户端不受影响。
5. 不关闭或削弱上游已有的能力；因安全原因限制时写明理由。

## 3. 引入新依赖

新增依赖之前回答：

1. 标准库、已有的依赖或上游能否解决？
2. 它是否处理持久化、权限或密钥？失败、取消与释放资源的行为是否满足要求？
3. 是否支持 Python 3.14，以及 macOS 与 Linux？
4. 许可证能否与 `AGPL-3.0-only` 一起发布？是否有人维护？
5. 引入之后减少的代码是否多于增加的复杂度？

运行时依赖要经过 ADR 或评审；每次变化都要更新许可证报告与 SBOM，见[发布流程](operations/release.md)。直接复制的代码要保留来源与
许可证说明。
