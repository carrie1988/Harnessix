"""产品配置：用户配置是什么、怎么校验、怎么读写；本包汇总并导出受支持的公共入口。

本包不装配运行时（见`harnessix.product_runtime`），不负责状态目录的锁、备份与恢复
（见`harnessix.product_state`）。依赖是单向的：`product_runtime → product_state → product_config`。
启动前检查由`harnessix.product_runtime`导出。

文件角色（按推荐阅读顺序）：

- `contracts`、`product_contracts`、`profile_options`、`runtime_options`：Provider、Profile、
  配置快照、配置草案与启动预检事实的合同；
- `codec`、`wizard`：配置文件的严格解码与向导写入；
- `vendors`、`reasoning_models`、`endpoint_probe`：服务商菜单、默认思考的模型
  名单、端点在线探测；
- `action_contracts`、`action_codec`、`native_shells`、`zero_config`：
  执行配置的合同、解码，本机命令允许的Shell，没有执行配置时的默认选择；
- `mcp_config`、`mcp_trust`、`mcp_status`：用户级MCP配置、信任记录与每个Server能否启动的汇总；
- `private_directory`、`private_json`、`cli_json`、`errors`：私有目录的创建、私有JSON的读写、
  命令行JSON输出与错误别名。
"""

from harnessix.product_config.contracts import (
    ConfigurationDiagnostic,
    ConfigurationDiagnosticReport,
    EnvironmentSecretSourceConfig,
    ModelCapabilities,
    ModelProfile,
    ProductConfigSnapshot,
    ProductConfigV2,
    ProfileSelection,
    ProviderDefinition,
    SecretReference,
)
from harnessix.product_config.product_contracts import (
    ConfigurationDraft,
    ConfigurationWriteReceipt,
    ProductPreflightCheck,
    ProductPreflightReport,
)
from harnessix.product_config.wizard import (
    ConfigurationWriteRequest,
    build_product_config,
    write_product_config,
)

__all__ = [
    "ConfigurationDraft",
    "ConfigurationDiagnostic",
    "ConfigurationDiagnosticReport",
    "ConfigurationWriteReceipt",
    "ConfigurationWriteRequest",
    "EnvironmentSecretSourceConfig",
    "ModelCapabilities",
    "ModelProfile",
    "ProductConfigSnapshot",
    "ProductConfigV2",
    "ProductPreflightCheck",
    "ProductPreflightReport",
    "ProfileSelection",
    "ProviderDefinition",
    "SecretReference",
    "build_product_config",
    "write_product_config",
]
