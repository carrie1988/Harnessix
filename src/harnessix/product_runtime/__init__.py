"""产品运行时：启动前检查，按用户配置组装引擎，并通过标准输入输出提供服务。

- `cli`：`harnessix config` 与 `harnessix agent-server` 命令；
- `server`：组装并运行产品服务；
- `preflight`：启动前检查，也用于 doctor 命令；
- `diagnosis`：检查模型配置的依赖与密钥。
"""

from harnessix.product_runtime.preflight import ProductPreflightRequest, run_product_preflight

__all__ = ["ProductPreflightRequest", "run_product_preflight"]
