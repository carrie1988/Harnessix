---
doc_type: adr
status: reviewing
version: 1
code_revision: 775f3b256b7ff7a21532f553a2c546b8adb09511
owners: [core]
modules: [sandbox, execution]
related_adrs:
  - docs/adr/0066-sandbox-network-and-secret-boundaries.md
  - docs/adr/0192-parked-features-leave-main-and-stay-under-an-archive-tag.md
  - docs/adr/0200-beta-drops-old-data-compatibility.md
related_tests:
  - tests/sandbox/test_network.py
  - tests/sandbox/test_container.py
  - tests/sandbox/test_process_runtime.py
  - tests/governance/test_readability_policy.py
supersedes: []
---

# ADR 0204 选择性网络出口移出主干，合同形状保留

- 状态：评审中
- 日期：2026-12-05
- 修订：容器沙箱的选择性网络出口（`limited`、`restricted`两种网络模式的执行链）从主干删除；计入现有摘要或
  属于现行配置校验的合同形状保留；这两种模式在三处失败关闭

## 背景

ADR 0192把未接入产品的功能移出主干时，留下了一项单独分析：`sandbox/egress.py`与`sandbox/store.py`同样没有
接入产品，但容器沙箱的测试用出口网关摘要构造Profile，牵涉活合同。对`5cf9c459`做的分析结论如下。

**这条链有多大。** 选择性网络出口不止那两个模块，它是一条贯穿容器运行时的链：

| 环节 | 位置 | 作用 |
|---|---|---|
| DNS固定 | `sandbox/network.py`的`resolve_network_policy` | 解析策略里的域名，把地址与有效期冻结进快照 |
| 目标授权 | `sandbox/network.py`的`authorized_addresses` | 按快照为一次连接授权，返回冻结的地址 |
| 出口网关 | `sandbox/egress.py`的`ManagedEgressGateway` | HTTP CONNECT代理：授权目标，核对TLS SNI，限额中继 |
| 内部网络证明 | `sandbox/network_isolation.py`的`attest_internal_network` | 核对Docker内部网络只连着出口网关 |
| 启动接线 | `sandbox/container.py`、`process_runtime.py`的`egress`参数 | 接入内部网络，写入代理变量，启动前复核网络 |
| 运行期合同 | `ManagedEgressBinding` | 上面两步之间传递的出口绑定 |
| Profile存储 | `sandbox/store.py`的`SQLiteSandboxProfileStore` | 按摘要保存Profile |

**产品到不了这条链。**

- 源码里没有任何模块导入`sandbox/egress.py`与`sandbox/store.py`；`sandbox/network_isolation.py`只被启动前的网络
  复核导入，而复核对`none`与`full`模式第一行就返回。
- 产品为容器构造的网络策略只有`NetworkPolicy(mode="none")`；原生沙箱、原生进程和Windows的Git只读进程只声明
  `none`或`full`。没有调用方传出口绑定，也没有调用方给Profile传出口网关摘要。
- 用户配置的`network_mode`字段在类型上能写`limited`、`restricted`，但配置校验拒绝`none`以外的任何取值。
- 出口网关的创建、监督与清理从未实现：没有代码创建内部网络或启动网关容器。

**哪些部分不能直接删。** 容器Profile的摘要进入已批准的Execution Plan；网络快照的摘要又进入Profile摘要。
摘要由合同的全部字段算出，取默认值的字段也计入：`egress_gateway_digest`的`null`、空的`destinations`、
`allow_private_addresses`、`resolution_ttl_seconds`和空的`resolutions`都在摘要里。删掉其中任何一个字段，现有
`none`与`full`快照和所有容器Profile的摘要都会变。

## 候选方案

1. **保持现状。** 没有成本，也没有收益：读代码的人要先弄清这约1500行为什么没有调用方。
2. **只删两个无人导入的模块。** `egress.py`与`store.py`可以直接删，但启动接线、内部网络证明和出口绑定合同留在
   活代码里，成为一条没有实现支撑的半截链，比现状更难读。
3. **删掉整条执行链，保留计入摘要或属于配置校验的合同形状（本决策；用户决定，2026-12-05）。** 运行时不再有
   选择性网络的代码，`none`与`full`的全部字节不变。
4. **连合同形状一起删。** 最干净，但会改变所有容器Profile与网络快照的摘要、13份接口描述，以及用户配置里
   写了`limited`或`restricted`时的报错路径。这是一次格式变更，不属于“只删走不到的代码”，见“待决项”。

## 决策

### 删除的内容

| 范围 | 内容 |
|---|---|
| 整个模块 | `sandbox/egress.py`（出口网关、TLS ClientHello解析、网关摘要）；`sandbox/network_isolation.py`（内部网络证明）；`sandbox/store.py`（Profile的SQLite存储） |
| `sandbox/network.py` | `authorized_addresses`及其辅助函数、系统DNS解析`system_resolver`、`resolve_network_policy`里的解析循环与`resolver`、`now`两个参数 |
| `sandbox/container.py` | `prepare`的`egress`与`reattest_network`参数、启动前的内部网络复核、选择性模式的网络参数与代理变量 |
| `sandbox/process_runtime.py` | `prepare`、`start`、`run`的`egress`参数 |
| `sandbox/planner.py` | `build_container_sandbox_profile`的`egress_gateway_digest`参数 |
| `sandbox/container_plan_checks.py` | `build_launch_environment`的代理变量参数与“调用方环境覆盖代理变量”的检查（代理变量恒为空，检查恒不触发） |
| 合同 | `ManagedEgressBinding` |
| 接口描述 | `spec/managed-egress-binding-v1.schema.json`；其余189份逐字节不变 |
| 测试 | `test_egress.py`、`test_network_isolation.py`、`test_profile_store.py`三个文件；`test_network.py`、`test_container.py`、`test_process_runtime.py`里的选择性路径用例 |

### 保留的内容及原因

| 保留项 | 位置 | 不删的原因 |
|---|---|---|
| `NetworkMode`的`limited`、`restricted`两个取值 | `execution/contracts.py` | 用户配置的`network_mode`用这个类型。收窄以后，配置里写`limited`的报错从“Product Action v1只允许无网络Process Profile”变成枚举不合法，属于配置校验行为变化；同时改动13份接口描述 |
| `ContainerSandboxProfile.egress_gateway_digest`及其校验器 | `sandbox/contracts.py` | `null`计入Profile摘要；删字段会改变所有容器Profile的摘要 |
| `NetworkPolicy`的`destinations`、`allow_private_addresses`、`resolution_ttl_seconds`，`NetworkPolicySnapshot.resolutions`，以及元素类型`NetworkDestination`、`NetworkResolution` | `sandbox/contracts.py` | 字段值计入快照摘要，快照摘要计入Profile摘要 |
| 环境预设不得使用`HTTP_PROXY`、`HTTPS_PROXY`、`NO_PROXY`、`ALL_PROXY`、`FTP_PROXY` | `sandbox/contracts.py` | 现行配置校验规则；删除后原先被拒绝的配置会变成可接受 |

保留项的注释改为说明现状：它们是保留的形状，没有后端执行。

### `limited`与`restricted`的行为

三处都失败关闭，任何一处都不退化成`full`或`none`：

1. `resolve_network_policy`拒绝冻结：`network_policy_unenforceable`；
2. `build_container_sandbox_profile`构造不出Profile：合同要求选择性模式带出口网关摘要，规划函数恒写None，
   结果是`sandbox_profile_invalid`；
3. 绕过前两步手工构造的Profile到`ContainerCommandBuilder.prepare`被拒绝：`network_policy_unenforceable`。

### 恢复方式

被删代码在两处可以取回：

- 提交`5cf9c459`（本次删除提交`775f3b25`的父提交）：补全注释之后的版本，`egress.py`626行；
- 标签`archive/parked-features-b62`（指向`a90a0006`）：补注释之前的版本，`egress.py`297行。

两处都包含`sandbox/egress.py`、`store.py`、`network_isolation.py`、完整的`network.py`和三份专属测试。恢复不是
回退操作：出口网关的生命周期（创建内部网络、启动并监督网关容器、清理）从未实现，需要单独立项。

## 待决项：是否连合同形状一起删

留给产品负责人决定，本次不做。

- **背景：** 保留项让合同里留着没有后端的两个网络模式和几个恒为空的字段。读合同的人需要靠注释才知道它们
  不生效。
- **做法：** 把`NetworkMode`收窄为`none`与`full`；删除`egress_gateway_digest`、`destinations`、
  `allow_private_addresses`、`resolution_ttl_seconds`、`resolutions`及两个元素类型；用户配置的`network_mode`改用
  收窄后的类型。
- **后果：** 所有容器Profile与网络快照的摘要变一次。升级前批准、升级后才执行的容器命令会被判为已过期并
  提示重新批准（现有的过期处理，不丢数据）。13份接口描述变化。配置里写`limited`或`restricted`时仍被拒绝，
  报错文字不同。
- **建议：** 不单独做。ADR 0200冻结了当前格式；等下一次本来就要改变Profile或计划摘要的变更时一并删除，
  用户只经历一次批准过期。

## 后果

- 源码净减1419行（`sandbox`包从17个文件降到14个），测试净减439行，接口描述从190份降到189份。
- 公共面变化：`harnessix.sandbox.egress`、`harnessix.sandbox.store`、`harnessix.sandbox.network_isolation`不再可导入；
  上表列出的参数从各函数签名中消失。源码与测试里没有其他调用方使用它们。
- `none`与`full`的行为不变：快照摘要、Profile摘要、容器argv、错误码与消息逐字节相同；新增的测试把两种模式
  的快照摘要和两份Profile摘要写死。
- 选择性模式的可见变化只有一处：手工构造的选择性Profile到达`ContainerCommandBuilder.prepare`时，错误码仍是
  `network_policy_unenforceable`，消息由“选择性网络缺少匹配的内部网关证明”改为“容器运行时不支持选择性网络
  模式”。产品到不了这里。
- 可读性策略只减不增：删除`ManagedEgressGateway`的超限批准和`sandbox->sqlite_database`依赖边；
  `ContainerCommandBuilder`的批准由282行降到210行，`ContainerProcessRuntime`由139行降到132行。

## 验证

- `make quality BASE=5cf9c459`（格式、静态检查、mypy、可读性策略、注释门禁、结构门禁、质量棘轮）通过；
- `make contracts`通过，`spec/`只少一份文件；`make documentation`通过；治理测试通过；
- 全量功能测试的失败集合与`5cf9c459`在同一环境下的失败集合逐条比较：没有新增；基线里
  `tests/sandbox/test_egress.py`的两条环境性失败随文件删除而消失；
- 用同一段脚本分别在`5cf9c459`与删除后的源码上计算`none`、`full`快照及各挂载方式Profile的JSON与摘要，
  结果逐字节相同。
