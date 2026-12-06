---
doc_type: adr
status: reviewing
version: 1
code_revision: bd8eee59f37a527c51637563ce0bf5ed0f50ce56
owners: [core]
modules: [governance, models, product_config, product_ui, smoke]
related_adrs:
  - docs/adr/0015-anthropic-provider.md
  - docs/adr/0075-provider-profile-secret-and-safe-fallback.md
  - docs/adr/0190-the-readability-gate-checks-the-policy-not-a-snapshot.md
  - docs/adr/0199-vocabulary-modules-import-only-vocabulary-modules.md
related_tests:
  - tests/governance/test_provider_kind_registry.py
  - tests/models/test_provider_registry.py
  - tests/product_config/test_provider_kind_extension.py
supersedes: []
---

# ADR 0201 模型协议种类只在models包内登记

- 状态：评审中
- 日期：2026-12-05
- 修订：协议种类的类型、静态特征表与构造函数注册表都放在`harnessix.models`；包外按特征判断、经注册表构造；
  新增结构门禁禁止包外出现协议种类字面量与具体适配器

## 背景

产品支持两种模型协议：`openai_chat`（OpenAI Chat Completions及兼容端点）与`anthropic`（Anthropic Messages）。
内核一侧只有`ModelProvider.stream`一个端口，与协议无关；但在`harnessix.models`之外，按协议种类写的分支散在
8个文件里：21处协议种类字面量、24处对具体配置类或适配器类的引用，`ProviderKind`字面量类型定义了两份
（`product_config.contracts`与`smoke.contracts`）。“模型无关”是产品原则，新增第三种协议是最可能发生的扩展，
按现状需要逐个文件找出这些分支再各加一支，漏掉一处不会有任何检查报错。

## 候选方案

1. **维持现状，新增协议时逐处加分支。** 不采纳：改动点分散、没有清单，遗漏只能靠人工发现。
2. **插件发现机制（entry points或运行时注册API）。** 不采纳：产品没有第三方协议适配器的需求，动态注册让
   “有哪些协议”不再能从源码静态读出，也让合同里的字面量类型无法穷举。
3. **静态登记表加惰性构造函数，登记点全部在`harnessix.models`（本决策）。**

## 决策

1. `harnessix.models.config`是协议种类的唯一定义处：`ProviderKind`字面量类型只有这一份；
   `PROVIDER_KIND_TRAITS`为每种协议登记一条静态特征`ProviderKindTraits`——错误消息里的称呼、连接配置类、
   SDK模块名、SDK的自定义Header环境变量名、是否为Chat Completions协议。`models.config`已经是三个配置合同模块
   登记过的导入对象（ADR 0199），放在这里不新增分层例外。
2. `harnessix.models.provider_registry`是构造Provider的唯一入口：`PROVIDER_CONSTRUCTORS`为每种协议登记一个
   构造函数，`create_provider(kind, config, api_key=…, proxy=…)`按种类调用。适配器模块与代理传输仍在构造函数
   内部导入，进程只加载实际用到的那一种SDK。
3. `harnessix.models`之外不按协议种类分支：配置合同的选项校验、配置诊断、配置向导、`doctor`端点探测、
   `configure`命令行与冒烟验收都查`ProviderKindTraits`的特征；产品装配与冒烟验收经`create_provider`构造。
   “Chat专属选项是否可用、服务商预设与端点探测是否适用”统一由`chat_completions`这一个特征回答。
4. 不做插件发现、不提供运行时注册API：两张表都是只读映射，新增协议是一次源码变更。
5. 新增一种协议的步骤：`ProviderKind`加一个取值；新增它的连接配置类（`ModelHTTPConfig`的子类，声明
   `proxy_url`）；`PROVIDER_KIND_TRAITS`加一条；新增适配器模块；`PROVIDER_CONSTRUCTORS`加一条；加它自己的测试。
   这种协议若需要产品配置里的专有选项，仍要按配置合同的版本规则扩展`ProviderDefinition`，这不在本决策消除的
   范围内。
6. 结构门禁`tests/governance/test_provider_kind_registry.py`加入`make structure`与CI的`lint`任务，强制三条：
   `ProviderKind`、特征表、注册表三处登记一致且顺序相同；`harnessix.models`之外，值恰好等于某个协议种类的
   字符串常量只能是`ALLOWED_KIND_DATA`登记的数据常量（当前只有“服务商预设所用的协议种类”一条，只减不增）；
   包外不出现具体配置类与适配器类的名字，也不导入适配器模块。

## 后果

- 新增协议的改动集中在`harnessix.models`，包外代码不需要改；遗漏登记会被门禁的“三处一致”检查指出。
- 行为保持：配置文件格式、`spec/`下生成的Schema、错误码与用户可见文案逐字节不变。校验错误消息里的协议称呼
  改为取自特征表，对`anthropic`得到的文本与原先相同。
- 两处时序变化，不改变结果：`httpx2`由导入`models.proxy`时加载改为第一次构造Anthropic代理传输时加载；
  产品装配先构造连接配置、再导入适配器模块（原先相反），只有“SDK未安装”与“连接配置不合法”同时成立时，
  先报出的异常才不同。
- 产品装配用字段字典加`model_validate`构造连接配置，失去了对关键字参数名的静态检查；字段名由配置类的
  `extra="forbid"`在运行期校验，并由两种协议各自的装配测试覆盖。

## 验证

- `tests/governance/test_provider_kind_registry.py`：登记一致、包外无字面量、包外无具体类，以及规则自身的正控。
- `tests/models/test_provider_registry.py`：每种协议构造出自己的适配器；配置类不符时拒绝；代理地址经该协议的
  传输构造函数；导入注册表不加载任何SDK。
- `tests/product_config/test_provider_kind_extension.py`：临时登记第三种协议，产品装配、选项校验与冒烟验收的
  代码不经修改即按登记工作。
- 改动前后在`harnessix.models`之外：协议种类字面量21处降为0处（另有1处登记过的数据常量），具体配置类与
  适配器引用24处降为0处。
