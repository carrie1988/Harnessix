---
doc_type: change-design
status: reviewing
version: 1
code_revision: ef091fc009605d89098764040fd24395604097c8
owners:
  - core
modules:
  - skills
  - agent
  - trusted_actions
  - product_actions
  - product_runtime
  - product_ui
related_adrs:
  - docs/adr/0210-skill-tools-run-in-the-direct-tier.md
  - docs/adr/0207-tools-enter-the-kernel-through-one-gateway.md
  - docs/adr/0125-skill-product-wiring.md
  - docs/adr/0174-a-protection-check-that-cannot-finish-fails-only-that-call.md
related_tests:
  - tests/skills/test_agent_tools.py
  - tests/product_runtime/test_product_skill_tools.py
  - tests/agent/test_trusted_action_runtime.py
  - tests/product_ui/test_tool_summary.py
supersedes: []
---

# 网关整理的后续：Skill读取工具移到直接层

## 1. 文档摘要

- **Skill工具走直接层（ADR 0210）。** `skill.load`与`skill.read_resource`不再经Trusted Action，由内核在执行范围内
  直接执行：不建计划、不写Action审计，同一步的多个Skill调用可以并行。模型看到的工具定义与结果逐字节不变，
  只有工具在列表里的位置变了。
- **受管层的恢复缺陷。** 不需审批的受管调用执行中进程退出后，重开时网关把停在`running`的计划交给只接受终态的
  投影而抛错，产品每次启动都失败。b65上Skill是唯一走到这里的工具；Skill移走后产品不再触发，网关本身也按
  已有的恢复规则修好。

## 2. 需求背景

- ADR 0207分出直接层与受管层时，Skill与MCP的只读工具留在受管层，等待另行决定。
- 2026-12-07用户决定扩展只读工具也走直接层，并选择本轮只挪Skill、在b65发布之后做；MCP照旧逐次审批。
- 受管层给Skill的只有每次调用写入的计划与审计行和串行执行；ADR 0207实测每次Skill加载中位数9.10 ms，
  `read_file`为0.54 ms。

## 3. 设计目标与非目标

目标：

- 模型看到的结果逐字节不变：参数错误、读取失败、成功输出的每个字段都与受管层相同，有差异的只有ADR 0210“后果”
  列出的几处。
- 参数检查、失败码归一与通用说明只有一份规则，直接层与受管层共用，不各写一份。
- 从b65升级不需要迁移：旧会话里的受管Skill结果照常发给模型，审计库里遗留的Skill计划不影响启动。

非目标：

- MCP工具不动，也不提供“把MCP工具标为只读”的配置。
- 不修Skill正文大于结果上限时整轮失败的已有缺陷（ADR 0210后果第6点），不改通用失败说明的措辞（后果第3点）。
- 不改变“恢复结果未定时启动失败”的现行规则（见第8节）。

## 4. 总体架构

```mermaid
flowchart LR
    Model[模型] --> Kernel[AgentRuntime]
    Kernel --> Gateway[ToolGateway]
    Gateway --> Direct[CompositeDirectToolSource]
    Direct --> Coding[CodingToolRuntime]
    Direct --> Skills[SkillAgentTools]
    Skills --> Registry[SkillRegistry]
    Gateway --> Governed[受管层：补丁、命令、MCP]
    Governed --> Router[TrustedActionRouter]
```

- `agent.tool_gateway.CompositeDirectToolSource`把多个直接层来源合成一个：构造时读取并固定各来源的目录，
  工具名重复以`duplicate_tool`失败；调用按工具名分派给登记它的来源。
- `skills.agent_tools.SkillAgentTools`是Skill的直接层来源，持有启动时冻结的目录与注册表。
- 产品的`product_runtime.server._direct_tools`在有Skill时合成“编码工具在前、Skill工具在后”，没有Skill时直接用
  编码工具。

## 5. 接口设计

| 接口 | 位置 | 说明 |
|---|---|---|
| `build_skill_agent_tools(registry, catalog, *, protected_secret_values=())` | `skills.agent_tools` | 返回`SkillAgentTools`；目录与注册表不一致时`skill_catalog_mismatch` |
| `SkillAgentTools.definitions()`、`execute_scoped(call, scope, cancel)` | `skills.agent_tools` | `DirectToolSource`协议；先过取消检查与执行范围核对 |
| `CompositeDirectToolSource(*sources)` | `agent.tool_gateway` | 至少一个来源（否则`invalid_runtime_configuration`）；不转发`ArtifactAccessScope` |
| `decode_model_input(input_model, arguments)` | `trusted_actions.planning` | 规范JSON复制后按pydantic模型解码 |
| `decode_model_arguments(arguments, decode, schema)` | `trusted_actions.planning` | 凭据字段检查与输入合同校验，错误与受管层规划拒绝相同 |
| `public_execution_failure_code(family, code)` | `trusted_actions.public_outcomes` | 按执行阶段的公开码表归一，未登记为`action_failed` |
| `GENERIC_FAILURE_MESSAGE` | `trusted_actions.agent_gateway_output` | 没有专门说明的失败码给模型的通用说明 |
| `open_product_skills(sources)` | `product_actions.skill_composition` | 只交出目录与`SkillAgentTools`，不再注册Router定义 |

删除或移动的：`skills.actions.build_skill_agent_tools`（移到`skills.agent_tools`）、`SkillLoadToolInput`与
`SkillResourceToolInput`（同上）、`agent_gateway_output._FAILURE_MESSAGES`里的七个Skill说明（同上）、
`builtin_success.skill_name_resource_identifier`。

## 6. 数据结构与领域契约

- 工具定义：名称、版本`"1"`、描述、输入Schema、只读、低风险、不需审批、支持并行，与受管层相同。会话里
  持久化的调用记录（版本、指纹、效果类别、是否需审批）因此不变，b65的旧调用在新版本里照常通过合同核对。
- 工具结果：`ToolResultContent`的`action_id`与`trusted_action`为`null`；`outcome`、`output`、`error`与受管层相同。
- 不新增持久格式，不改任何已有格式。

## 7. 流程与数据流

1. 内核按持久调用建立执行范围，交给`CompositeDirectToolSource`，后者按工具名交给`SkillAgentTools`。
2. `SkillAgentTools`检查取消与执行范围，再用`decode_model_arguments`核对参数：凭据字段与合同错误记为失败结果
   （`raw_secret_rejected`、`tool_invalid_arguments`），其他错误原样抛出。
3. 按名称（与资源路径）从冻结目录补齐摘要，经注册表读取；任何异常经`public_execution_failure_code`归一为
   公开错误码，说明取Skill专门说明或通用说明。
4. 成功内容经`SecretLeakGuard`核对后作为输出；之后内核照常做结果大小校验与公开输出保护。

## 8. 失败、恢复、取消与超时

- 取消：执行前检查一次，与其他直接层工具相同。
- 公开输出保护做不完：按ADR 0174只让这一次调用失败（受管层时整轮失败）。
- 进程中断：直接层没有可续跑的执行边界，Skill调用执行中或Skill结果之后进程退出，重开后本轮以
  `interrupted`（`process_interrupted`）结束，与`read_file`相同。
- 受管层的恢复缺陷：不需审批的受管调用（受管层里只有策略放行的低风险只读调用）执行中进程退出，重开续跑时
  `prepare_action`拿到同一份停在`running`的计划，交给只接受终态的投影，抛出`trusted_action_not_terminal`；
  启动恢复的异常按设计使启动失败，而重开时什么都没写，于是每次启动都失败。b65实测三次重开都失败。现在
  `prepare_action`与审批后执行、收尾恢复相同：`running`与`reconciling`先收敛为`unknown`，之后只对账、不重新
  执行（`agent.md`第24.4节）。对账得不出结论时结果记为`unknown`，按现行规则以`uncertain_effect`使这次启动失败；
  结果已经记入会话，再次启动即可打开，该轮停在可显式续跑的边界。“恢复结果未定时启动失败一次”是补丁与命令
  早已有的行为，本轮不改。
  （ADR 0212起启动不再失败：恢复按运行中的同一规则以`interrupted`结束该轮，见
  `docs/changes/startup-recovery-and-oversized-results.md`。）

## 9. 持久化与事务

- Skill调用不再写执行计划库与审计库；会话事件照常写入。
- Skill运行时自己的访问记录照旧写在进程私有的临时目录，退出时删除。
- 审计库里b65留下的Skill计划不被任何会话引用；启动扫描只对产品内置Route计算“没有会话引用”，不因它们失败。

## 10. 安全与信任边界

- 直接层只接宿主可信的只读来源：Skill目录由宿主在启动时发现并冻结，读取时按清单摘要核对，路径与名称规则
  与受管层相同（ADR 0211）。
- 凭据字段检查、Secret输出核对、公开输出保护都保留。少的是每次调用的审计行；持久事实是会话里的调用与结果。

## 11. 可观测与错误分类

- 错误码集合不变：`skill_*`七个、`tool_invalid_arguments`、`raw_secret_rejected`、`executor_error`、
  `action_failed`、`skill_catalog_mismatch`。
- 对话区的Skill错误说明来源改为`skills.agent_tools._FAILURE_MESSAGES`（`product_ui.tool_summary`的注释与测试随之
  更新），显示不变。

## 12. 测试与验证

- `tests/skills/test_agent_tools.py`：经真实`AgentRuntime`与直接层跑Skill调用；没有Action记录；参数错误与受管层
  规划拒绝的说明相同；意外异常与未登记错误码按公开码表归一；执行范围不符时拒绝；同一步的Skill调用并行；
  与编码工具合成时重名拒绝、按名分派。
- `tests/product_runtime/test_product_skill_tools.py`：真实产品启动，工具顺序、四个结果、没有`action_id`、
  审计库里没有Skill计划；在`main`上失败。
- `tests/agent/test_trusted_action_runtime.py::test_runtime_reopens_after_crash_inside_a_governed_read_that_needs_no_approval`：
  不需审批的受管读取执行中进程退出；第一次重开对账、不重新执行，以`uncertain_effect`失败；第二次重开成功；
  在`main`上失败。
- 对照脚本（不入库）：42种情况的内核对照、产品路径对照、从b65升级的两种状态、耗时，结果见ADR 0210“验证”。

## 13. 源码与测试映射

| 源码 | 变化 | 测试 |
|---|---|---|
| `skills/agent_tools.py` | 新增：Skill的直接层来源 | `tests/skills/test_agent_tools.py` |
| `skills/actions.py` | 只留受管接口 | `tests/skills/test_runtime.py` |
| `agent/tool_gateway.py` | 新增`CompositeDirectToolSource` | `tests/skills/test_agent_tools.py` |
| `trusted_actions/planning.py` | 抽出`decode_model_input`、`decode_model_arguments` | `tests/trusted_actions`、`tests/skills` |
| `trusted_actions/public_outcomes.py` | 新增`public_execution_failure_code` | 同上 |
| `trusted_actions/agent_gateway_output.py` | `GENERIC_FAILURE_MESSAGE`公开，Skill说明移出 | `tests/product_ui/test_tool_summary.py` |
| `trusted_actions/agent_gateway_support.py` | `prepare_action`恢复停在执行中的计划 | `tests/agent/test_trusted_action_runtime.py` |
| `trusted_actions/builtin_success.py` | Skill成功核对不再需要资源标识 | `tests/trusted_actions/test_builtin_success_contracts.py` |
| `product_actions/skill_composition.py`、`extension_composition.py` | 不再注册Skill定义 | `tests/product_runtime/test_product_skill_tools.py` |
| `product_runtime/server.py` | `_direct_tools`合成直接层，显式`artifact_access` | 同上 |
| `product_ui/tool_summary.py` | 注释指向新位置 | `tests/product_ui/test_tool_summary.py` |

## 14. 部署、兼容与回退

- 不需要迁移；旧会话照常打开（见第6、9节）。
- 回退到b65：本版本写下的Skill结果没有`action_id`，b65读取会话时照常接受（直接层结果本来就没有它），b65会
  重新向Router注册Skill定义。已实测：本版本写出的状态由b65重开再跑一轮，发给模型的消息与本版本重开时逐字节相同。

## 15. 风险与取舍

- 少了每次Skill调用的审计行。Skill是宿主冻结的本地只读内容，调用与结果已在会话里，取舍按用户决定。
- 工具顺序变化会改变每步请求的前缀，对前缀缓存的影响只在升级后的第一轮。
- 通用失败说明仍提到审计记录，待用户决定是否改写。
