---
doc_type: change-design
status: reviewing
version: 1
code_revision: b3f5ccc5124c6e6f6268964bc40c4d6f59dd4ca2
owners:
  - core
modules:
  - agent
  - tools
  - trusted_actions
  - product_runtime
  - smoke
  - artifacts
  - workspace
  - delivery
  - sandbox
  - skills
related_adrs:
  - docs/adr/0207-tools-enter-the-kernel-through-one-gateway.md
  - docs/adr/0206-protected-workspace-names-have-one-definition.md
  - docs/adr/0202-kernel-facade-delegates-to-lifecycle-collaborators.md
  - docs/adr/0172-key-and-certificate-files-are-writable-with-hidden-diffs.md
  - docs/adr/0069-unified-coding-action-risk-route.md
  - docs/adr/0025-trusted-tool-execution-scope.md
related_tests:
  - tests/agent/test_tool_gateway.py
  - tests/workspace/test_protected_names.py
  - tests/agent/test_execution_scope.py
  - tests/tools/test_recovery.py
  - tests/tools/test_scoped_runtime.py
  - tests/product_actions/test_patch_protected_paths.py
  - tests/product_runtime/test_session_baseline_wiring.py
supersedes: []
---

# 可扩展性整理：工具经一个网关进入内核，保护名称只有一份定义

## 1. 文档摘要

两项行为保持的结构整理：

- **工具网关（ADR 0207）。** `AgentRuntime`只有一个工具参数`ToolGateway`，分直接层（宿主可信的只读工具，
  产品里是`CodingToolRuntime`）与受管层（Trusted Action）。删除旧工具入口`ToolRuntime`、`NoTools`、
  `scoped_tools`/`trusted_actions`两个构造参数和互斥检查；`ScopedToolRuntime`改名`DirectToolSource`。
- **保护名称（ADR 0206）。** 模型不能读或不能写的工作区路径名称集中到`workspace.protected_name_contracts`，读取工具、
  补丁规划与合同、原生沙箱、Skill来源改为引用它；补丁规划与给模型的拒绝说明合成一份规则。

产品的执行路径、事件、审计、工具版本、持久数据和用户可见文字都不变。

## 2. 需求背景

- 内核有三个工具端口，其中两个互斥，`AgentRuntime`为此有三个参数和一条互斥检查；产品只用其中两个，旧入口
  只剩测试、示例和冒烟运行器在用。读代码的人看到“工具运行时”和“网关”并列，容易以为是两套工具系统；
  “只读工具直接执行、有副作用的工具经Router”这条规则只体现在内核的分派分支里。
- 工作区保护名称在五个模块里各写一份，补丁规划还从读取工具导入私有常量；取值靠注释保持一致，没有检查。

## 3. 设计目标与非目标

目标：内核只有一个工具入口，分层规则有一个类型承载；保护名称只有一处定义，各通道的差异写明；两项都不改变
任何行为与性能。

非目标：不把内置读工具搬进Router（ADR 0207候选方案2）；不改变Skill与MCP只读工具的层归属与审计；不统一
各通道的保护范围（`.envrc`等差异另立决定）；不并入沙箱对HOME凭据路径的拒读清单。

## 4. 总体架构

```text
AgentRuntime(store, provider, ToolGateway(direct=..., governed=...))
        │
        ├─ 内置工具 update_plan / ask_user ──────────── 内核直接处理（只改会话状态）
        │
        ├─ 直接层 DirectToolSource（CodingToolRuntime）── 执行范围 → execute_scoped，可并行，无计划与Action审计
        │
        └─ 受管层 TrustedActionGateway ──────────────── Router计划 → 审批 → 执行 → 审计 / 对账，串行屏障

workspace.protected_name_contracts（名称与组合）
        ├─ tools.workspace.WorkspaceReadPolicy / PatchTargetPolicy   读取与补丁写目标
        ├─ delivery.patch_path_denial.protected_path_reason ← planner._protected   补丁规划与拒绝说明
        ├─ delivery.contracts._touches_protected_component           补丁合同
        ├─ sandbox.bubblewrap（is_env_file_name）                     原生沙箱遮盖`.env*`
        ├─ sandbox.native_policy（工作区拒读与只读可见目录）           原生沙箱策略
        └─ skills.runtime.SkillRegistry._sensitive_path              Skill来源
```

`workspace.protected_name_contracts`不导入任何模块；四个使用方原本就依赖`workspace`包，包依赖图不变。

## 5. 接口设计

| 符号 | 位置 | 变化 |
|---|---|---|
| `ToolGateway(direct=None, governed=None)` | `agent.tool_gateway`（新增） | `AgentRuntime`的第三个位置参数`tools` |
| `DirectToolSource` | `agent.ports` | 原`ScopedToolRuntime`改名，方法`definitions()`、`execute_scoped(call, scope, cancel)`不变 |
| `ToolRuntime`、`NoTools`、`scoped_tools`、`trusted_actions`、`tool_runtime_conflict` | `agent` | 删除 |
| `KernelServices.direct_tools` | `agent.kernel_services` | 两个读入口字段合为一个 |
| `READ_DENIED_NAMES`、`PATCH_CONTRACT_PROTECTED_NAMES`、`PATCH_DENIED_NAMES`、`SKILL_SENSITIVE_NAMES`、`is_env_file_name` 等 | `workspace.protected_name_contracts`（新增） | 各通道引用 |
| `PROTECTED_COMPONENTS`、`is_workspace_env_file`、`_DENIED_NAMES`、`_DENIED_SUFFIXES`、`_SENSITIVE_NAMES`、`_SENSITIVE_SUFFIXES` | `delivery.contracts`、`sandbox.native_policy`、`tools.workspace`、`skills.runtime` | 删除，改引用共享名称 |

## 6. 数据结构与领域契约

- 合同与Schema不变：`spec/`下生成物逐字节相同。
- `READ_DENIED_NAMES`的排序结果与此前`_DENIED_NAMES`相同，读取工具四个定义的版本与工作区`scope`摘要逐字节
  相同；`PATCH_CONTRACT_PROTECTED_NAMES`与此前`PROTECTED_COMPONENTS`相同，已保存的计划照常校验与加载。

## 7. 流程与数据流

- 工具调用：内核按名称查目录。内置工具由内核处理；直接层工具由内核读一次Thread建立`ToolExecutionScope`后
  调用`execute_scoped`，结果按调用顺序落账；受管层工具交给Trusted Action网关。层归属在构造时确定，两层同名
  以`duplicate_tool`拒绝构造；直接层登记的非只读工具不向模型广告，调用时以`tool_not_enabled`失败。
- 路径判定：每个通道对路径逐段`casefold`后，与本通道的组合比较；补丁规划先求拒绝说明，说明非空即拒绝。

## 8. 失败、恢复、取消与超时

- 没有直接层时，内核对只读工具调用按未注册拒绝（正常情况下不可达）。
- 直接层调用的取消、超时、故障注入点（`runtime.before_tool`、`runtime.after_tool`）与恢复路径与此前带范围入口
  相同；受管层的计划持久化、审批与对账不变。
- 保护名称的拒绝码不变：读取`path_denied`，补丁规划`delivery_path_denied`，合同校验失败照旧。
- 直接层与原带范围入口一样按ADR 0025逐字比较Thread工作区与工具绑定的工作区，旧入口不比较。Thread按未解析
  路径（符号链接、macOS临时目录的`/var/...`）建立时，读取以`tool_workspace_mismatch`失败，不触碰文件。
  失败时`tools.runtime._workspace_mismatch`再用一次受读取名额与读取时限约束的观察判断两条路径是否同一目录，
  是则说明写出两条路径并提示用`workspace_root`建Thread；观察失败、超时或运行时已关闭时说明与此前相同。

## 9. 持久化与事务

没有变化。会话库、计划库、审计库、Artifact库的写入次数与内容不变；直接层调用不写计划与Action审计，与此前
带范围入口相同。

## 10. 安全与信任边界

- 层按来源决定而不是按工具自报的风险：只有宿主装配的可信只读来源进入直接层；Skill与MCP的只读工具仍在受管层，
  Action审计范围不变。
- 每个通道拒绝的名称集合与集中前逐项相同（见第12节特征测试），没有通道因集中而放宽。

## 11. 可观测与错误分类

事件、日志字段、错误码与给模型的拒绝说明（含补丁的逐项说明文字）不变。删除的`tool_runtime_conflict`只在
同时传入两个互斥入口时出现，产品从未触发。唯一改动的文字是`tool_workspace_mismatch`在Thread工作区与已绑定
工作区是同一目录的不同写法时的说明（见第8节）；产品的App Server按规范路径建Thread，不会出现这种情况。

## 12. 测试与验证

| 检查 | 内容 |
|---|---|
| `tests/agent/test_tool_gateway.py` | 没有网关时目录为空；两层同名拒绝构造；只有直接层时读取可用；直接层从不执行有副作用的工具 |
| `tests/tools/test_scoped_runtime.py` | 工作区是符号链接时，以`tools.workspace_root`建的Thread经直接层读取成功；以链接路径建的Thread以`tool_workspace_mismatch`失败且不触碰文件，说明写出链接路径与改法；`<root>/.`照样拒绝并给出改法，不同目录的说明不变 |
| 示例 | CI运行的`examples.kernel_files`、`kernel_search`、`kernel_artifacts`、`host_process`在本机逐个运行通过 |
| `tests/workspace/test_protected_names.py` | 34个名称在读取、补丁写目标、补丁规划、补丁合同、沙箱、Skill六个通道上的判定固定为集中前`main`的结果；进入持久数据与摘要的名称和沙箱路径取值固定 |
| 集中前后对照脚本 | 七处判定（另含逐字的补丁拒绝说明）、读取工具四个定义与`scope`摘要在`main`与本分支逐字节相同；原生沙箱策略（8组固定事实）逐字段相同、摘要相同 |
| 整Turn计时 | 每Turn 6个模型步骤、每步4个并行读取，`main`与本分支交替各4轮，中位数差异在噪声范围内 |
| `make quality`、`make documentation`、`make contracts`、`tests/governance` | 全部通过，棘轮基线为`main` |
| 全量功能测试（不含nightly） | 失败集合与`main`逐条一致 |

## 13. 源码与测试映射

| 变更 | 位置 |
|---|---|
| 工具网关 | `src/harnessix/agent/tool_gateway.py`（新增）、`agent/ports.py`、`agent/runtime.py`、`agent/runtime_assembly.py`、`agent/runtime_configuration.py`、`agent/kernel_services.py`、`agent/tool_execution.py`、`agent/model_sampling.py` |
| 工作区不匹配的说明 | `src/harnessix/tools/runtime.py`（`_workspace_mismatch`）、`tests/tools/test_scoped_runtime.py` |
| 装配点 | `product_runtime/server.py`、`smoke/runner.py`、示例、`scripts/soak_artifact_growth.py`、评测包的`task_pack_trial.py` |
| 保护名称 | `src/harnessix/workspace/protected_name_contracts.py`（新增）、`tools/workspace.py`、`delivery/contracts.py`、`delivery/patch_path_denial.py`、`delivery/planner.py`、`sandbox/bubblewrap.py`、`sandbox/native_policy.py`、`skills/runtime.py` |
| 测试替身与参数化 | `tests/agent/helpers.py`（`RecordingTools.execute_scoped`）、去掉旧入口一组的参数化测试 |

## 14. 部署、兼容与回退

没有数据迁移，没有配置变化。直接导入内部模块构造`AgentRuntime`的代码要改为传`ToolGateway`；导入已删除名字的
代码改为导入新位置（见`CHANGELOG.md`“未发布”）。原用旧入口、用`CodingToolRuntime`的宿主要以
`str(tools.workspace_root)`建Thread；产品的App Server建Thread前已把工作区解析成规范路径，不受影响。回退即
撤销两次提交。

## 15. 风险与取舍

- 直接层调用开始执行的先后不固定（每个调用先读一次Thread），结果仍按调用顺序落账；产品此前就是如此。两条
  按旧入口写、比较并行开始顺序的测试（`test_planning_tool`、`test_chat_batch_serial_execution`的并发2一组）
  改为只比较开始的集合；结果与发回模型的工具消息仍按调用顺序断言。
- 保护名称集中后，各通道的差异仍在（`.envrc`补丁拒绝、读取放行；Skill不拒绝`.harnessix`与`.codex`）。集中
  让差异可见，但统一它们会改变用户可见行为，留作产品决定。
- 读取工具的逐段检查保留内联写法，不调用共享函数：它在整仓搜索的热路径上，多一层调用会增加开销。代价是
  “`.env`加`.env.*`”的组合写法在读取策略、Skill来源与`is_env_file_name`三处各写一次（名称本身共用），由
  特征测试守住一致。
