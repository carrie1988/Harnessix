---
doc_type: module-design
status: current
version: 185
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - product_config
related_adrs:
  - docs/adr/0075-provider-profile-secret-and-safe-fallback.md
  - docs/adr/0111-native-process-sandbox-backends.md
  - docs/adr/0121-external-boundary-native-process-profile.md
  - docs/adr/0127-host-stdio-mcp-with-per-server-trust.md
  - docs/adr/0146-thinking-intensity-tiers.md
  - docs/adr/0201-provider-kinds-are-registered-only-in-the-models-package.md
  - docs/adr/0203-product-config-splits-into-four-packages.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/product_config/test_contracts_and_codec.py
  - tests/product_config/test_action_contracts.py
  - tests/product_config/test_wizard.py
  - tests/product_config/test_zero_config.py
  - tests/product_config/test_endpoint_probe.py
  - tests/product_config/test_private_json_concurrency.py
  - tests/product_config/test_thinking_config.py
supersedes: []
---

# 产品配置（product_config）模块设计

## 模块摘要

[`src/harnessix/product_config`](../../src/harnessix/product_config/) 定义用户能配置什么、怎样校验、怎样安全地读写。
用户看到的每一项说明见[配置参考](../operations/configuration.md)。

- 上游：[`product-runtime`](product-runtime.md) 读取配置并启动；[`product-ui`](product-ui.md) 的配置向导写入配置。
- 下游：[`models`](models.md) 的端点规则、[`domain`](domain.md)。
- 不负责：读取密钥的值、创建模型、执行命令。

## 需求背景

配置由用户手写或由向导生成，错误的配置要在启动之前发现，并说明是哪一项。配置中不能出现密钥；工作区可能来自不可信的
仓库，因此不能从工作区读取配置。

## 设计目标

1. 读取时一次检查全部规则，包括各项之间的引用；未知字段一律拒绝。
2. 错误只给出稳定的错误码与位置，不回显配置内容。
3. 写入是原子的，文件只有当前用户能读写；同时修改时拒绝后来者，不覆盖。
4. 没有编写配置时也能使用：自动选择沙箱与命令解释器。

## 架构

```mermaid
flowchart TB
    subgraph 模型配置
      W[wizard<br/>由选择生成] --> F[(config.json)]
      F --> C[codec<br/>严格解析] --> K[contracts<br/>校验与引用检查]
    end
    subgraph 执行配置
      A[(actions.json)] --> AC[action_codec] --> AK[action_contracts]
      Z[zero_config<br/>没有配置时的默认] --> AK
    end
    subgraph MCP
      M[(mcp.json)] --> MC[mcp_config] --> MS[mcp_status]
      T[(mcp-trust.json)] --> MS
    end
    K & AK & MS --> R[product_runtime]
```

## 三类配置

| 配置 | 内容 | 文件 |
|---|---|---|
| 模型 | 端点、密钥所在的环境变量、模型与备用模型、压缩时机、重试次数 | [`contracts.py`](../../src/harnessix/product_config/contracts.py) |
| 执行 | 沙箱与命令解释器、可写目录、容器、是否允许修改文件 | [`action_contracts.py`](../../src/harnessix/product_config/action_contracts.py) |
| MCP | 要启动的服务，以及用户确认过的指纹 | [`mcp_config.py`](../../src/harnessix/product_config/mcp_config.py)、[`mcp_trust.py`](../../src/harnessix/product_config/mcp_trust.py) |

配置向导使用的服务商与推荐模型在 [`vendors.py`](../../src/harnessix/product_config/vendors.py)，已知模型的窗口长度在
[`wizard.py`](../../src/harnessix/product_config/wizard.py)。

## 写入流程

1. 向导收集选择，生成完整配置并校验。
2. 检查目标文件现在的内容与用户看到的一致；不一致时停止。
3. 写入临时文件并落盘，再替换原文件。
4. 重新读取并确认内容。

信任记录与审批规则使用 [`private_json.py`](../../src/harnessix/product_config/private_json.py)：先取得独占锁，再读取、修改、替换，多个进程同时修改不会丢失
内容。

## 接口与合同

| 名称 | 说明 |
|---|---|
| `load_product_config` | 读取并校验模型配置，返回带摘要的快照 |
| `write_product_config` | 新建或替换模型配置，返回不含密钥的收据 |
| `zero_config_action_config` | 没有执行配置时选择沙箱与解释器 |
| `mcp_server_statuses`、`trusted_mcp_servers` | 每个 MCP 服务的状态；可以启动的服务 |
| `endpoint_probe.probe_chat_endpoint` | 联网检查端点、模型与工具调用，只在用户要求时执行 |

启动时使用的配置以摘要识别。预检之后文件发生变化时拒绝启动，见 [`product-runtime`](product-runtime.md)。

## 失败处理

| 情况 | 处理 |
|---|---|
| 不是合法 JSON、有重复或未知字段 | 拒绝整个文件，给出错误码与位置 |
| 引用了不存在的端点、模型或密钥 | 校验失败 |
| 备用模型形成循环 | 校验失败 |
| 单个 MCP 服务的定义有问题 | 只影响这个服务 |
| 写入之后无法确认 | 说明结果不明，提示用户检查文件 |

## 安全

- 配置只保存环境变量的名称。明文 HTTP 只允许本机，或用户明确声明的内网服务。
- 目录权限 0700，文件权限 0600，权限过宽时拒绝使用。
- MCP 服务的指纹包括命令、参数、环境变量名与命令文件的内容，任何一项变化都要重新信任。
- 不读取工作区中的配置。

## 测试

- [`tests/product_config/test_contracts_and_codec.py`](../../tests/product_config/test_contracts_and_codec.py)、[`tests/product_config/test_action_contracts.py`](../../tests/product_config/test_action_contracts.py)：校验规则。
- [`tests/product_config/test_wizard.py`](../../tests/product_config/test_wizard.py)：生成与原子写入，包括中途失败。
- [`tests/product_config/test_zero_config.py`](../../tests/product_config/test_zero_config.py)：默认配置。
- [`tests/product_config/test_private_json_concurrency.py`](../../tests/product_config/test_private_json_concurrency.py)：多个进程同时修改。
- [`tests/product_config/test_mcp_trust.py`](../../tests/product_config/test_mcp_trust.py)：命令文件或定义变化后信任失效。

## 源码阅读顺序

1. [`contracts.py`](../../src/harnessix/product_config/contracts.py)：从 `ProductConfigV2` 开始。
2. [`codec.py`](../../src/harnessix/product_config/codec.py)、[`wizard.py`](../../src/harnessix/product_config/wizard.py)
3. [`action_contracts.py`](../../src/harnessix/product_config/action_contracts.py)、[`zero_config.py`](../../src/harnessix/product_config/zero_config.py)
4. [`mcp_config.py`](../../src/harnessix/product_config/mcp_config.py)、[`mcp_status.py`](../../src/harnessix/product_config/mcp_status.py)

## 限制

- 单次请求与响应的字节上限、固定提示词前缀、紧凑工具结果等几项只为读取已有配置保留，不再生效，向导也不再写入；各项说明见
  [配置参考](../operations/configuration.md)。
- 密钥只能来自环境变量，不支持系统钥匙串。
- 不支持远端 MCP 服务。
