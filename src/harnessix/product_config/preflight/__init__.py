"""产品启动前检查与`doctor`：在不启动Agent的前提下报告配置、宿主环境和可用动作是否就绪。

检查只读取事实，不修改配置、不创建状态。

- `runner`：入口`run_product_preflight`；
- `configuration`：配置、Profile、Provider依赖与凭据引用；
- `environment`：平台、Workspace、状态目录、终端与Git；
- `actions`：命令执行等动作能力；
- `state_format`：状态目录里已有的数据是否由当前格式写成（规则见`product_config/state_format`）；
- `support`：耗时记录与脱敏标识。
"""
