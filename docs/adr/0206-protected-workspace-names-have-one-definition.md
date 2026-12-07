---
doc_type: adr
status: reviewing
version: 2
code_revision: b3f5ccc5124c6e6f6268964bc40c4d6f59dd4ca2
owners: [core]
modules: [workspace, tools, delivery, sandbox, skills]
related_adrs:
  - docs/adr/0172-key-and-certificate-files-are-writable-with-hidden-diffs.md
  - docs/adr/0170-windows-short-names-are-denied-for-model-paths.md
  - docs/adr/0111-native-process-sandbox-backends.md
  - docs/adr/0074-skill-snapshot-and-hook-action-boundary.md
  - docs/adr/0068-transactional-workspace-and-git-delivery.md
  - docs/adr/0207-tools-enter-the-kernel-through-one-gateway.md
  - docs/adr/0199-vocabulary-modules-import-only-vocabulary-modules.md
  - docs/adr/0211-environment-files-are-env-and-env-dot-in-every-channel.md
related_tests:
  - tests/workspace/test_protected_names.py
  - tests/product_actions/test_patch_protected_paths.py
  - tests/delivery/test_key_certificate_patch_policy.py
  - tests/sandbox/test_bubblewrap.py
  - tests/skills/test_runtime.py
supersedes: []
---

# ADR 0206 工作区保护名称只有一份定义

- 状态：评审中
- 日期：2026-12-06

## 背景

- 模型不能读或不能写的工作区路径名称（`.git`、`.harnessix`、凭据目录、私钥文件、`.env`类文件、密钥与证书
  后缀等）分散在五个模块里，各写一份：读取工具（`tools.workspace._DENIED_NAMES`、`_DENIED_SUFFIXES`）、
  补丁合同（`delivery.contracts.PROTECTED_COMPONENTS`）、补丁规划与给模型的拒绝说明（`delivery.planner._protected`、
  `delivery.patch_path_denial.protected_path_reason`，两处规则相同、各写一遍）、原生沙箱
  （`sandbox.native_policy.is_workspace_env_file`）和Skill来源（`skills.runtime._SENSITIVE_NAMES`、
  `_SENSITIVE_SUFFIXES`）。
- 补丁规划为了拒绝凭据名称，从读取工具导入了私有常量`_DENIED_NAMES`；几处取值靠注释“与读取工具相同”保持
  一致，没有检查。新增一个名称要逐处找，漏改一处，某个通道就放行了别的通道拒绝的路径。
- 各通道的范围本来就不同，而且有的差异进入了持久数据：读取名称的排序结果参与工作区`scope`摘要和读取工具的
  版本；补丁合同的名称用于校验已保存的计划。

## 候选方案

1. **保持现状。** 不采纳：名称继续分散，私有常量继续跨包导入。
2. **一个统一的判定函数，各通道都调用它。** 不采纳：各通道的范围不同（见决策第3点），合成一个函数要么改变
   某个通道的判定，要么靠参数开关重新拼出五套规则；读取工具逐段检查路径，是整仓搜索的热路径，多一层函数
   调用就多一份开销。
3. **共享名称与组合，各通道保留自己的判定（本决策）。**

## 决策

1. 新增`workspace.protected_name_contracts`，集中定义基本名称：版本库与Agent状态目录、凭据名称、只拒绝写的仓库配置、
   `.env`文件名与`.env.`变体前缀、补丁拒绝的`.env`前缀、密钥与证书后缀；并给出各通道的组合：
   `READ_DENIED_NAMES`、`PATCH_CONTRACT_PROTECTED_NAMES`、`PATCH_DENIED_NAMES`、`SKILL_SENSITIVE_NAMES`，以及
   沙箱用的`is_env_file_name`、工作区拒读目录`SANDBOX_DENIED_WORKSPACE_PATHS`（`.harnessix`）与其中只读可见
   的目录`SANDBOX_READ_ONLY_VISIBLE_WORKSPACE_PATHS`（`.harnessix/skills`，ADR 0205）。状态目录名
   `.harnessix`只写一次，读取、补丁与沙箱的名称都由它组成。模块不依赖其他模块，按ADR 0199的命名是词汇模块（以`_contracts`结尾），
   补丁合同这样的词汇模块可以导入它，不新增词汇层的例外；`tools`、`delivery`、`sandbox`、`skills`原本
   就依赖`workspace`包，不新增包依赖。
2. 各通道改为引用这些名称，判定写法不变：读取工具的逐段检查仍写在`WorkspaceReadPolicy.parts`里，只是改用
   共享常量；补丁规划`planner._protected`直接用`protected_path_reason`的结论，规划与给模型的说明从此只有一份
   规则；沙箱删除自己的`is_workspace_env_file`、`_DENIED_WORKSPACE_PATHS`与`_VISIBLE_WORKSPACE_PATHS`，
   改用共享定义。
3. 本决策不改变任何通道的判定。集中之后仍保留的通道差异，是现行范围：
   - 补丁拒绝任何以`.env`开头的段（`.envrc`、`.environment`也不能写）；读取、沙箱与Skill只拒绝`.env`和
     `.env.*`，`.envrc`可以读。
   - Skill来源不拒绝`.harnessix`与`.codex`；读取与补丁拒绝。
   - 补丁合同只拒绝版本库、Agent状态与仓库配置名称，不含凭据名称；凭据名称由补丁规划拒绝。合同名称用于
     校验已保存的计划，不随规划扩大。
   - 补丁可以写密钥与证书后缀的文件（ADR 0172）；读取与Skill拒绝。
   改变其中任何一项都会改变用户可见行为，要另立决定。前两项已由ADR 0211改变（见第2版一节）。
4. 名称取值不变：`READ_DENIED_NAMES`的排序结果与此前的`_DENIED_NAMES`相同，读取工具的版本与工作区`scope`
   摘要不变；`PATCH_CONTRACT_PROTECTED_NAMES`与此前的`PROTECTED_COMPONENTS`相同，已保存的计划照常加载；
   沙箱的两组工作区路径取值与顺序不变，沙箱策略摘要不变。
5. 本决策只覆盖工作区内的名称。原生沙箱对HOME下凭据路径的拒读清单（`native_policy._DENIED_HOME_PATHS`）
   是另一类规则（按HOME相对路径，范围远大于这里的名称），不并入。

## 后果

- 新增一个名称只改`workspace.protected_name_contracts`一处，按它属于哪一类决定哪些通道拒绝。
- `delivery.contracts.PROTECTED_COMPONENTS`与`sandbox.native_policy.is_workspace_env_file`两个名字删除，仓库内
  的引用已改为新模块；`delivery`不再导入`tools.workspace`的私有常量。
- 新增特征测试`tests/workspace/test_protected_names.py`：34个名称在六个通道上的判定逐项固定为集中前`main`
  （b3f5ccc5）的结果，另固定进入持久数据的两组名称的取值。任一通道漂移都会失败。

## 验证

- 集中前后同一脚本逐项比较：34个名称在读取、补丁写目标、补丁规划、给模型的拒绝说明（逐字）、补丁合同、
  沙箱与Skill七处的判定完全相同；读取工具四个定义（含版本）与工作区`scope`摘要逐字节相同。
- 原生沙箱策略按固定事实构造（两个后端、两种工作区模式、状态目录是否位于`.harnessix/skills`之内，共8组），
  集中前后逐字段相同，摘要相同。
- `make quality`、`make documentation`、`make contracts`、`tests/governance`与全量功能测试，见变更设计
  `docs/changes/refactor-unified-tool-gateway.md`。

## 第2版：环境变量文件与Skill名称由ADR 0211统一（2026-12-07）

- 决策第3点的前两项差异已由ADR 0211改变：环境变量文件在每个通道都只指`.env`与`.env.*`，补丁不再拒绝
  `.envrc`、`.environment`等只是以`.env`开头的名称，`PATCH_DENIED_NAME_PREFIX`删除；Skill来源拒绝与读取
  工具相同的名称`READ_DENIED_NAMES`（补上`.harnessix`、`.codex`），`SKILL_SENSITIVE_NAMES`删除。
- 另外两项差异（密钥与证书后缀可写不可读、仓库配置可读不可写）是有意的，不变。决策第4点所列进入持久数据
  的名称取值与沙箱路径都不变。
