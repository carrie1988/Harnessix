---
doc_type: change-design
status: reviewing
version: 1
code_revision: 775f3b256b7ff7a21532f553a2c546b8adb09511
owners:
  - core
modules:
  - sandbox
  - execution
related_adrs:
  - docs/adr/0204-selective-network-egress-leaves-main.md
  - docs/adr/0192-parked-features-leave-main-and-stay-under-an-archive-tag.md
  - docs/adr/0066-sandbox-network-and-secret-boundaries.md
related_tests:
  - tests/sandbox/test_network.py
  - tests/sandbox/test_container.py
  - tests/sandbox/test_process_runtime.py
  - tests/integration/test_container_sandbox.py
supersedes: []
---

# 选择性网络出口移出主干

## 1. 文档摘要

容器沙箱里`limited`、`restricted`两种网络模式的执行链（DNS固定、目标授权、出口网关、内部网络证明、启动接线、
Profile存储）从主干删除。产品从未接入这条链。计入现有摘要或属于现行配置校验的合同形状原样保留，`none`与
`full`的全部字节不变；`limited`与`restricted`在三处失败关闭。决策见ADR 0204。

## 2. 需求背景

ADR 0192删除未接入产品的功能时，把`sandbox/egress.py`与`sandbox/store.py`留作单独分析：它们没有源码调用方，
但容器沙箱的测试用出口网关摘要构造Profile。分析发现这两个模块只是一条链的一半，另一半在活代码里：
`ContainerCommandBuilder.prepare`的`egress`参数、启动前的内部网络复核、`ManagedEgressBinding`合同。产品只为
容器构造`NetworkPolicy(mode="none")`，原生沙箱只声明`none`或`full`，用户配置拒绝`none`以外的网络模式，
所以整条链都走不到。出口网关的生命周期（创建内部网络、启动并监督网关容器）也从未实现。

## 3. 设计目标与非目标

目标：

- 删除选择性网络出口的全部运行时代码与专属测试；
- `none`与`full`的行为、错误码、消息、快照摘要、Profile摘要和容器argv逐字节不变；
- `limited`与`restricted`保持失败关闭，不退化成较弱的隔离；
- 可读性策略的批准条目只减少或调低。

非目标：

- 不删除计入摘要的合同字段，不收窄`NetworkMode`（见第6节与ADR 0204的待决项）；
- 不修改`product_config`：它对`resolve_network_policy`与`build_container_sandbox_profile`的调用方式本来就不
  使用被删的参数；
- `execution`包只改`NetworkMode`上方的注释，取值不变；
- 不实现出口网关的生命周期。

## 4. 总体架构

删除前后容器启动路径上与网络有关的部分：

```text
删除前
  NetworkPolicy ──resolve_network_policy(resolver, now)──▶ NetworkPolicySnapshot（含DNS解析记录）
        │                                                        │
        │                              egress_gateway_digest(snapshot, limits)
        ▼                                                        ▼
  build_container_sandbox_profile(network, egress_gateway_digest) ──▶ ContainerSandboxProfile
        │
        ▼
  ContainerCommandBuilder.prepare(..., egress: ManagedEgressBinding, reattest_network)
        ├─ _network：none → --network none；full → --network bridge；
        │            选择性 → --network <内部网络> 加四个代理变量
        └─ _reattest_network：docker network inspect → attest_internal_network → 与egress比较

删除后
  NetworkPolicy(none 或 full) ──resolve_network_policy──▶ NetworkPolicySnapshot（解析记录为空）
        │
        ▼
  build_container_sandbox_profile(network) ──▶ ContainerSandboxProfile（egress_gateway_digest恒为None）
        │
        ▼
  ContainerCommandBuilder.prepare(...)
        └─ _build_network_arguments：none → --network none；full → --network bridge；
                                    limited、restricted → network_policy_unenforceable
```

`sandbox`包不再依赖`sqlite_database`（原先只有`store.py`使用）。

## 5. 接口设计

| 函数 | 删除前 | 删除后 |
|---|---|---|
| `network.resolve_network_policy` | `(policy, *, resolver=system_resolver, now=None)` | `(policy)`；选择性模式抛出`network_policy_unenforceable` |
| `network.authorized_addresses` | `(snapshot, host, port, protocol, *, now=None)` | 删除 |
| `planner.build_container_sandbox_profile` | 带`egress_gateway_digest=None`参数 | 无此参数；摘要载荷与Profile里恒写None |
| `ContainerCommandBuilder.prepare` | 带`egress=None`、`reattest_network=False` | 无这两个参数 |
| `ContainerProcessRuntime.prepare`、`start`、`run` | 带`egress=None` | 无此参数 |
| `container_plan_checks.build_launch_environment` | `(environment, secret_environment, proxy_environment, presets)` | `(environment, secret_environment, presets)` |
| `egress`、`network_isolation`、`store`三个模块的全部公开名字 | 可导入 | 删除 |

产品调用方（`product_config/process_profile.py`对前三个函数的调用、`mcp`对`prepare`的调用）原先就不传被删的
参数，调用代码不需要改。

## 6. 数据结构与领域契约

删除的合同只有`ManagedEgressBinding`：它是`prepare`的运行期参数，不进入任何持久记录或摘要，对应的接口描述
`spec/managed-egress-binding-v1.schema.json`一并删除。

保留的形状（字段、取值与校验器都不变，只改注释）：

| 合同 | 保留的内容 | 现状 |
|---|---|---|
| `NetworkMode` | `none`、`limited`、`restricted`、`full`四个取值 | 后两个没有后端执行 |
| `NetworkPolicy` | `destinations`、`allow_private_addresses`、`resolution_ttl_seconds`及校验器 | 在`none`、`full`下恒为空或默认值 |
| `NetworkDestination`、`NetworkResolution` | 全部字段与校验器 | 没有产品代码构造 |
| `NetworkPolicySnapshot` | `resolutions`及校验器 | 恒为空 |
| `ContainerSandboxProfile` | `egress_gateway_digest`及“只有选择性模式携带”的校验 | 恒为None |
| 环境预设校验 | 不得使用五个代理变量名 | 规则不变 |

保留的原因见ADR 0204：这些字段的值计入快照摘要与Profile摘要，或者属于现行配置校验。

## 7. 流程与数据流

容器命令的准备流程少了两步，其余顺序不变：

1. 复核引擎CLI、批准、计划绑定、环境、Secret、工作区（不变）；
2. 把网络模式翻译成`--network`参数（原先同时产生代理变量）；
3. 拼出固定argv（不变）；
4. 返回前再向引擎证明一次资源限制可用（原先在这之前还按需复核内部网络）。

对`none`模式，删除前的第2步产生空的代理变量集合，内部网络复核在第一行返回，所以引擎查询的次数和顺序与
删除后相同。

## 8. 失败、恢复、取消与超时

- `limited`、`restricted`的三处拒绝：`resolve_network_policy`（`network_policy_unenforceable`）、
  `build_container_sandbox_profile`（`sandbox_profile_invalid`）、`ContainerCommandBuilder.prepare`
  （`network_policy_unenforceable`）。三处都发生在启动任何进程之前，没有需要清理的状态。
- 内部网络复核的5秒查询超时随复核一起删除；其余超时不变。
- 取消与恢复路径不涉及网络模式，没有变化。

## 9. 持久化与事务

- 没有任何已写记录的格式变化。`none`与`full`的快照摘要、容器Profile摘要与删除前逐字节相同，所以升级前
  批准的计划在升级后仍然有效。
- `SQLiteSandboxProfileStore`的`sandbox_profiles`库从未被产品创建，用户的状态目录里没有这个文件；备份、导出
  与旧数据预检都不涉及它。
- 源码文件的增删不影响Process Owner的实现摘要：该摘要只覆盖`processes`包里列出的文件。

## 10. 安全与信任边界

- 隔离强度不降低：`none`仍是`--network none`；`full`仍是引擎默认Bridge并须由上层Policy批准；选择性模式从
  “缺少出口绑定时拒绝”变为“一律拒绝”。
- 能力减少：没有办法把容器的出口限制到指定目标。需要联网的容器命令只能使用`full`。产品目前不为容器开放
  任何网络。
- 环境预设不得使用代理变量名的规则保留，已有配置的校验结果不变。

## 11. 可观测与错误分类

不再产生的错误码（都只出现在被删代码里）：`network_destination_denied`、`network_resolution_failed`、
`network_policy_changed`、`network_gateway_not_required`、`network_tls_identity_denied`、`network_connect_failed`、
`network_proxy_request_denied`、`network_transfer_limit`、`network_attestation_invalid`、`sandbox_store_version`、
`sandbox_store_corrupt`、`sandbox_profile_conflict`、`sandbox_profile_not_found`。

保留的错误码：`network_policy_unenforceable`（含义收窄为“网络模式是`limited`或`restricted`”）、
`network_policy_invalid`、`sandbox_profile_invalid`、`sandbox_environment_invalid`（只剩“环境预设与受管变量重名”
一种情形）。`ContainerCommandBuilder.prepare`拒绝选择性Profile时的消息由“选择性网络缺少匹配的内部网关证明”
改为“容器运行时不支持选择性网络模式”。

## 12. 测试与验证

- 新增`test_none_and_full_policies_freeze_to_the_same_snapshot_every_time`：把`none`、`full`快照的摘要写死；
- 新增`test_profile_digest_still_covers_the_empty_gateway_field`：把一份默认Profile和一份带任务依赖、自定义
  挂载点与环境预设的Profile的摘要写死；四个摘要取自`5cf9c459`的源码；
- 新增三处拒绝的用例：`test_selective_policies_are_refused_instead_of_frozen`、
  `test_profile_planner_refuses_a_selective_network_snapshot`、
  `test_selective_network_profile_is_refused_before_launch`（选择性Profile在测试里手工构造，网关摘要用固定值）；
- 删除的用例：出口网关3个、内部网络证明3个、Profile存储2个、DNS固定与目标授权4个、带出口绑定的容器启动
  1个、启动前网络复核1个；
- 门禁：`make quality BASE=5cf9c459`、`make contracts`、`make documentation`、治理测试通过；全量功能测试的
  失败集合与基线逐条比较，没有新增。

## 13. 源码与测试映射

| 内容 | 源码 | 测试 |
|---|---|---|
| 网络策略快照 | [`network.py`](../../src/harnessix/sandbox/network.py) | [`test_network.py`](../../tests/sandbox/test_network.py) |
| 保留的合同形状 | [`contracts.py`](../../src/harnessix/sandbox/contracts.py)、[`execution/contracts.py`](../../src/harnessix/execution/contracts.py) | 同上 |
| Profile规划 | [`planner.py`](../../src/harnessix/sandbox/planner.py) | [`test_container.py`](../../tests/sandbox/test_container.py) |
| 网络参数与启动环境 | [`container.py`](../../src/harnessix/sandbox/container.py)、[`container_plan_checks.py`](../../src/harnessix/sandbox/container_plan_checks.py) | 同上 |
| 容器进程运行时 | [`process_runtime.py`](../../src/harnessix/sandbox/process_runtime.py) | [`test_process_runtime.py`](../../tests/sandbox/test_process_runtime.py) |
| 接口描述生成 | [`generate_specs.py`](../../scripts/generate_specs.py) | `make contracts` |

## 14. 部署、兼容与回退

- 升级不需要任何操作：没有数据迁移，已批准的计划继续有效。
- 对外部代码：导入`harnessix.sandbox.egress`、`harnessix.sandbox.store`、`harnessix.sandbox.network_isolation`或
  使用被删参数的代码需要固定在删除前的版本。仓库内没有这样的调用方。
- 回退：还原删除提交即可，没有数据格式牵连。
- 取回被删代码：提交`5cf9c459`（补全注释后的版本）或标签`archive/parked-features-b62`（补注释前的版本）。

## 15. 风险与取舍

- **保留了没有后端的形状。** 合同里仍有两个不生效的网络模式和几个恒为空的字段，靠注释说明。取舍是不为
  一次清理改变所有容器Profile的摘要；彻底删除留作ADR 0204的待决项。
- **`resolve_network_policy`的名字不再贴切。** 它不再解析DNS，只冻结策略。改名需要同时修改`product_config`
  里的调用，本次不动，留作后续。
- **静态分析看不到字符串引用。** 删除前检索了全部模块名、符号名与错误码的字符串引用（源码、测试、脚本、
  治理文件、CI配置），并以全量测试的失败集合与基线对比。
- **历史证据文件引用被删路径。** `docs/validation`、`docs/baselines`与`docs/governance/v1-safety-coverage.json`
  固定在各自的源码版本上，按ADR 0191不随删除修改。
