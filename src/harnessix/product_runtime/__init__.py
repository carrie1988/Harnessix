"""产品运行时的组合根：做启动前检查，装配Provider、Agent上下文与工具视图，并启动stdio服务。

本包把用户配置（`harnessix.product_config`）、状态目录（`harnessix.product_state`）、
产品动作（`harnessix.product_actions`）与内核、协议层接到一起。本包不定义配置合同，
不实现Action的执行，不负责备份与恢复。四个产品包的依赖是单向的：
`product_runtime → product_actions → product_state → product_config`；本包在最上层，
可以导入下面三个包，下面三个包都不导入本包（ADR 0203）。

文件角色（按推荐阅读顺序）：

- `cli`：`harnessix config`与`harnessix agent-server`两个命令行入口；
- `server`：从受控路径装配产品stdio运行时，平台或依赖不满足时在开放协议之前失败关闭；
- `preflight`：启动前检查与`doctor`，入口`run_product_preflight`；
- `provider_bundle`：核验Profile选择、解析Environment Secret，装配Provider与安全Fallback；
- `agent_context`、`context_budget`、`model_identity`、`working_habits`：共享指令与动态Context、
  Context输入上限与压缩阈值、模型身份片段、默认工作习惯；
- `coding_tool_view`、`command_ledger`、`wrap_up`：编码阶段的工具视图、命令账本提示与收尾。
"""

from harnessix.product_runtime.preflight.runner import (
    ProductPreflightRequest,
    run_product_preflight,
)

__all__ = [
    "ProductPreflightRequest",
    "run_product_preflight",
]
