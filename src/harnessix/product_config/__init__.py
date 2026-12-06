"""产品配置：用户配置是什么、怎么校验、怎么读写；本包汇总并导出受支持的公共入口。

本包不装配运行时（见`harnessix.product_runtime`），不执行Action（见`harnessix.product_actions`），
不负责状态目录的锁、备份与恢复（见`harnessix.product_state`）。四个产品包的依赖是单向的：
`product_runtime → product_actions → product_state → product_config`；本包在最底层，
上面三个包可以导入本包，本包不导入它们（ADR 0203）。启动前检查的入口`run_product_preflight`与
`ProductPreflightRequest`由`harnessix.product_runtime`导出。

文件角色（按推荐阅读顺序）：

- `contracts`、`product_contracts`、`profile_options`、`runtime_options`：Provider、Profile、
  配置快照、配置草案与启动预检事实的合同；
- `codec`、`store`、`wizard`：配置文件的严格解码、SQLite里的不可变配置快照与活动Profile、向导写入；
- `vendors`、`reasoning_models`、`endpoint_probe`、`read_time_limit`：服务商菜单、
  服务端默认思考的模型名单、端点在线探测、工作区读取时限；
- `action_contracts`、`action_codec`、`action_store`、`native_shells`、`zero_config`：Action（命令、
  进程、补丁）配置的合同、解码与存储，本机命令允许的Shell，零配置时的默认命令工具；
- `mcp_config`、`mcp_trust`、`mcp_status`：用户级MCP配置、信任记录与每个Server能否启动的汇总；
- `private_directory`、`private_json`、`cli_json`、`errors`：私有目录的创建、私有JSON的读写、
  命令行JSON输出与错误别名。
"""

from harnessix.product_config.contracts import (
    ConfigAuditEvent,
    ConfigurationDiagnostic,
    ConfigurationDiagnosticReport,
    EnvironmentSecretSourceConfig,
    ModelCapabilities,
    ModelProfile,
    ProductConfigSnapshot,
    ProductConfigV2,
    ProfileSelection,
    ProviderDefinition,
    ProviderFallbackDecision,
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
    "ConfigAuditEvent",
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
    "ProviderFallbackDecision",
    "SecretReference",
    "build_product_config",
    "write_product_config",
]
