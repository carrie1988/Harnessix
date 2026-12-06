---
doc_type: change-design
status: reviewing
version: 1
code_revision: bd8eee59f37a527c51637563ce0bf5ed0f50ce56
owners:
  - core
modules:
  - models
  - product_config
  - product_ui
  - smoke
  - governance
related_adrs:
  - docs/adr/0201-provider-kinds-are-registered-only-in-the-models-package.md
  - docs/adr/0199-vocabulary-modules-import-only-vocabulary-modules.md
  - docs/adr/0015-anthropic-provider.md
related_tests:
  - tests/governance/test_provider_kind_registry.py
  - tests/models/test_provider_registry.py
  - tests/product_config/test_provider_kind_extension.py
  - tests/product_config/test_provider_proxy.py
supersedes: []
---

# 可扩展性整理：模型协议种类的单一注册表

## 1. 文档摘要

“支持哪些模型协议、每种协议怎样构造”收敛到`harnessix.models`包内的两张只读表：`models.config`的
`PROVIDER_KIND_TRAITS`（静态特征）与`models.provider_registry`的`PROVIDER_CONSTRUCTORS`（构造函数）。
产品配置、配置向导、命令行与冒烟验收不再按协议种类写分支。配置文件格式、`spec/`下的Schema、错误码与
用户可见文案不变。决策见ADR 0201。

## 2. 需求背景

产品只有`openai_chat`与`anthropic`两种协议，内核只认`ModelProvider.stream`一个端口；但包外按协议种类写的
分支散在8个文件：

| 文件 | 协议种类字面量 | 具体配置类或适配器引用 |
|---|---|---|
| `product_config/contracts.py` | 3 | 0 |
| `product_config/product_contracts.py` | 1 | 0 |
| `product_config/runtime.py` | 4 | 10 |
| `product_config/wizard.py` | 1 | 0 |
| `product_ui/cli.py` | 1 | 0 |
| `product_ui/configure_cli.py` | 7 | 0 |
| `smoke/contracts.py` | 4 | 6 |
| `smoke/runner.py` | 0 | 8 |
| 合计 | 21 | 24 |

`ProviderKind`字面量类型定义了两份。新增第三种协议要逐个文件找出这些分支，遗漏没有任何检查报错。

## 3. 设计目标与非目标

目标：新增一种协议只改`harnessix.models`——一个配置类、一个适配器模块、两条登记；包外不出现协议种类的
字面量与具体适配器，由结构门禁保证。

非目标：不做插件发现、entry points或运行时注册API；不改变任何协议的线上行为；不抽象两种协议各自的流状态机；
不改`ProviderDefinition`里Chat专属选项的字段布局（这是持久化的配置合同）；不动`agent/runtime.py`与
`product_config/server.py`。

## 4. 总体架构

```text
product_config.contracts ─┐
product_config.product_contracts ─┤
product_config.wizard ─┤   查特征
product_ui.cli / configure_cli ─┼──────────▶ models.config
smoke.contracts ─┘                           ProviderKind · PROVIDER_KIND_TRAITS · provider_kind_traits
                                                       ▲
product_config.runtime ─┐   构造                      │ 键集合一致（结构门禁）
smoke.runner ─┴──────────▶ models.provider_registry
                           PROVIDER_CONSTRUCTORS · create_provider
                                │ 调用时才导入
                                ▼
              models.openai_chat / models.anthropic + models.proxy 的传输构造函数
```

特征表放在`models.config`而不是注册表模块：三个配置合同模块（词汇层）只允许导入已登记的`models.config`
（ADR 0199），注册表模块导入端口合同、构造适配器，不属于词汇层。

## 5. 接口设计

| 符号 | 位置 | 作用 |
|---|---|---|
| `ProviderKind` | `models.config` | 协议种类的字面量类型，仓库内只有这一份 |
| `ProviderKindTraits` | `models.config` | 一种协议的静态特征：`display_name`、`config_model`、`sdk_module`、`custom_headers_env`、`chat_completions` |
| `PROVIDER_KIND_TRAITS` / `PROVIDER_KINDS` | `models.config` | 只读特征表与按登记顺序的种类元组（命令行`choices`与提示文字取自后者） |
| `provider_kind_traits(kind)` | `models.config` | 查一种已校验协议的特征；未登记时`KeyError` |
| `ManagedModelProvider` | `models.provider_registry` | 注册表构造出的对象的类型：实现`ModelProvider`并支持`async with` |
| `PROVIDER_CONSTRUCTORS` | `models.provider_registry` | 只读注册表：协议种类 → 构造函数`(config, api_key, proxy)` |
| `create_provider(kind, config, *, api_key=None, proxy=None)` | `models.provider_registry` | 构造Provider的唯一入口 |
| `VENDOR_PROVIDER_KIND` | `product_config.vendors` | 服务商预设所用的协议种类；数据常量，不是分支 |

## 6. 数据结构与领域契约

合同字段不变：`ProviderDefinition.kind`、`ConfigurationDraft.provider_kind`、`SmokeConfig.provider`的类型仍是
同样两个取值的字面量，只是改为引用`models.config.ProviderKind`；`spec/`下生成的Schema逐字节不变。
`ProviderKindTraits`是进程内的冻结数据类，不持久化、不进协议。

## 7. 流程与数据流

产品装配`default_provider_factory(definition, profile, api_key)`：

1. 取特征`provider_kind_traits(definition.kind)`；
2. 组装15个各协议共用的连接字段；`chat_completions`为真时再加10个Chat专属字段；
3. `model_request_proxy`选出代理地址（规则不变）；
4. `traits.config_model.model_validate(fields)`得到连接配置，交给`create_provider`。

冒烟验收：`SmokeConfig.provider_config()`按特征决定是否带`output_token_parameter`，用`traits.config_model`
构造；`smoke.runner`调用`create_provider(config.provider, config.provider_config())`。

校验与界面：选项校验、向导的`compact_tool_results`默认值、`doctor`端点探测、`configure`的服务商预设与思考
预设，原先比较`kind == "openai_chat"`之处一律改查`chat_completions`。

## 8. 失败、恢复、取消与超时

- 未安装某种协议的SDK：`ImportError`仍在构造Provider时抛出，由原有的调用方转成原有的提示文字。
- 把一种协议的配置交给另一种协议：`create_provider`抛出`TypeError`；现有调用方都从同一条特征取配置类，
  不会触发。
- 两处时序变化，结果不变：`httpx2`改为第一次构造Anthropic代理传输时才导入；产品装配先校验连接配置、后导入
  适配器模块，只在“SDK未安装”与“连接配置不合法”同时成立时改变先报出的异常。
- 重试、取消、超时逻辑没有改动。

## 9. 持久化与事务

没有变化。配置文件、会话库与各Store都不涉及。

## 10. 安全与信任边界

- API Key读取、Header污染检查（`custom_headers_env`指向的变量非空即拒绝）与代理选择规则不变；环境变量名
  由特征表提供，值与原先硬编码的相同。
- 注册表不接受运行时注册，进程内无法通过配置或环境变量加入新的协议实现。

## 11. 可观测与错误分类

错误码与消息文本不变。校验消息里的协议称呼取自`display_name`，`anthropic`得到的文本与原先逐字节相同
（`Anthropic不能配置OpenAI…`、`Anthropic 不接受 Chat 专属参数`、`--vendor 使用 OpenAI 兼容接口，不能与
Anthropic 接口同用`）。命令行`--provider-kind`的可选值与顺序、交互提示`Provider类型(openai_chat/anthropic)`
由`PROVIDER_KINDS`生成，文本不变。

## 12. 测试与验证

| 检查 | 内容 |
|---|---|
| `tests/governance/test_provider_kind_registry.py` | 三处登记一致且同序；包外没有协议种类字面量（登记的数据常量除外）；包外不点名具体配置类与适配器；规则自身的正控 |
| `tests/models/test_provider_registry.py` | 每种协议构造出自己的适配器；配置类不符时`TypeError`；未登记时`KeyError`；代理地址经该协议的传输构造函数；导入注册表不加载SDK |
| `tests/product_config/test_provider_kind_extension.py` | 临时登记第三种协议`echo`：产品装配、选项校验消息、冒烟配置类都按登记工作，包外代码未作修改 |
| 既有装配与代理测试 | `tests/product_config/test_provider_proxy.py`等改为在`harnessix.models.proxy`上替换传输构造函数，断言不变 |
| 全量功能测试、`make quality`、`make documentation`、`make contracts` | 见合入说明 |

## 13. 源码与测试映射

| 变更 | 位置 |
|---|---|
| 协议种类类型与特征表 | `src/harnessix/models/config.py` |
| 构造函数注册表 | `src/harnessix/models/provider_registry.py`（新增） |
| `httpx2`惰性导入 | `src/harnessix/models/proxy.py` |
| 选项校验改查特征 | `product_config/contracts.py`、`product_config/product_contracts.py`、`smoke/contracts.py` |
| 装配改经注册表 | `product_config/runtime.py`、`smoke/runner.py` |
| 界面与向导改查特征 | `product_config/wizard.py`、`product_ui/cli.py`、`product_ui/configure_cli.py` |
| 服务商预设的协议种类 | `product_config/vendors.py` |
| 门禁接入 | `Makefile`的`structure`、`.github/workflows/ci.yml`的`lint`任务 |

## 14. 部署、兼容与回退

没有数据迁移。`product_config.contracts.ProviderKind`与`smoke.contracts.ProviderKind`两个名字不再存在，仓库内的
导入已改为`models.config.ProviderKind`。回退即撤销本次提交。

## 15. 风险与取舍

- 产品装配用字段字典加`model_validate`构造连接配置，换来“共用字段只写一次”，失去对关键字参数名的静态检查；
  字段名由配置类的`extra="forbid"`在运行期拒绝，并由两种协议的装配测试覆盖。
- 新协议的配置类必须声明`proxy_url`（共用连接字段之一）。基类`ModelHTTPConfig`没有这个字段，本次不上提：
  上提会改变`spec/openai-chat-config-v1.schema.json`里字段的顺序，不属于行为保持的改动。
- `chat_completions`一个特征同时回答“Chat专属选项可用”“服务商预设适用”“端点探测适用”“已知上下文窗口可查”。
  当前两种协议下这些问题的答案总是一致；将来出现答案不一致的协议时，把这个特征拆开，而不是回到按种类比较。
- 新协议若需要产品配置里的专有选项，仍要按配置合同的版本规则扩展`ProviderDefinition`与向导，这部分不在
  本次消除的范围内。
