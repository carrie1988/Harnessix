---
doc_type: adr
status: reviewing
version: 1
code_revision: b56f708b78bef78142cb22576115783aafb1bbc4
owners: [core]
modules: [workspace, delivery, skills]
related_adrs:
  - docs/adr/0206-protected-workspace-names-have-one-definition.md
  - docs/adr/0172-key-and-certificate-files-are-writable-with-hidden-diffs.md
  - docs/adr/0111-native-process-sandbox-backends.md
  - docs/adr/0074-skill-snapshot-and-hook-action-boundary.md
  - docs/adr/0068-transactional-workspace-and-git-delivery.md
related_tests:
  - tests/workspace/test_protected_names.py
  - tests/product_actions/test_patch_protected_paths.py
supersedes: []
---

# ADR 0211 环境变量文件在每个通道都只指`.env`与`.env.*`

- 状态：评审中
- 日期：2026-12-07

## 背景

- ADR 0206把工作区保护名称集中成一份定义，同时列出集中后仍保留的通道差异，并规定改变它们要另立决定。
  其中两项不是有意设计的：
  - 补丁规划与补丁合同拒绝任何以`.env`开头的路径段，`.envrc`（direnv）、`.environment`、`.envs/`
    （cookiecutter-django用它分环境存放配置）都不能写；读取工具、原生沙箱与Skill来源只拒绝`.env`和
    `.env.*`。结果是模型能读`.envrc`，却不能用补丁改它，只能绕道命令工具。
  - Skill来源不拒绝`.harnessix`与`.codex`，读取工具与补丁拒绝。
- 2026-12-07用户决定统一，并在“收紧”（各通道都拒绝以`.env`开头的名称）与“放宽”（各通道都只拒绝`.env`
  和`.env.*`）之间选择了放宽。

## 候选方案

1. **保持现状。** 不采纳：用户决定统一。
2. **收紧：各通道都拒绝以`.env`开头的名称。** 不采纳（用户选择放宽）：读取工具、原生沙箱遮盖与Skill都会多
   拒绝`.envrc`等文件；读取名称进入工作区`scope`摘要，读取工具的版本与沙箱策略都会变。
3. **放宽：各通道都只拒绝`.env`和`.env.*`（本决策）。**

## 决策

1. 环境变量文件在每个通道都只指`casefold`后等于`.env`或以`.env.`开头的路径段，判定只有
   `workspace.protected_name_contracts.is_env_file_name`一份。补丁规划（含给模型的拒绝说明）与补丁合同改用
   它，不再拒绝只是以`.env`开头的名称；`.env`与`.env.*`照旧不能写。删除`PATCH_DENIED_NAME_PREFIX`。
2. Skill来源拒绝与读取工具相同的名称`READ_DENIED_NAMES`，补上`.harnessix`与`.codex`；删除
   `SKILL_SENSITIVE_NAMES`。检查针对Skill来源根之内的相对路径，Skill来源根本身位于`.harnessix/skills`时不受
   影响，受影响的只有Skill目录内部名为`.harnessix`或`.codex`的子目录。
3. 给模型的拒绝说明：`.env.*`变体由“its path contains a protected name (.env*)”改为
   “its path contains an environment file name (.env.*)”；`.env`本身仍按保护名称说明。
4. 以下不变：读取工具与补丁写目标的判定、读取工具的定义与版本、工作区`scope`摘要；原生沙箱对`.env`文件的
   遮盖（Linux bubblewrap按`is_env_file_name`，macOS Seatbelt按正则`/\.env(\.[^/]*)?$`，不分大小写）与
   沙箱策略摘要；补丁合同的名称集合`PATCH_CONTRACT_PROTECTED_NAMES`。ADR 0206列出的另外两项差异是有意的，
   保留：密钥与证书后缀可写不可读（ADR 0172）；Agent规则目录与Git的属性、子模块、LFS配置可读不可写。

## 后果

- 模型可以经补丁新建、修改、删除`.envrc`、`.environment`与`.envs/`下的文件。补丁照旧逐次审批，审批
  Review显示完整Diff。direnv只在用户执行`direnv allow`之后才执行`.envrc`，内容变化后要求重新允许；这些文件
  此前已经可以读，本决策不扩大读取范围。
- 补丁合同只放宽，此前能构造与加载的计划照常构造与加载；此前因这些名称被拒绝的调用不会自动重试。
- 含`.harnessix`或`.codex`子目录的Skill，这些子目录里的文件不再被发现，也不能作为资源读取，这类Skill的
  目录摘要因此变化；其他Skill不受影响。
- 特征测试`tests/workspace/test_protected_names.py`的期望改为本决策的结果，并新增`.envs`一项。

## 验证

- 同一脚本在`main`（b56f708b）与本分支逐项比较35个名称在八个判定上的结果（读取、补丁写目标、补丁规划、
  逐字的拒绝说明、补丁合同、沙箱的环境变量文件判定、Skill、密钥证书判定）以及读取与补丁写目标的`scope`字段，
  共286项，只有本决策预期的16项不同：`.envrc`、`.environment`、`.env_backup`、`.envs`在补丁规划、拒绝说明、
  补丁合同三处由拒绝变为放行（12项）；`.env.local`、`.Env.Production`的拒绝说明换成新措辞（2项）；
  `.harnessix`、`.codex`在Skill由放行变为拒绝（2项）。
- 读取工具四个定义（含版本）逐字节相同；原生沙箱策略按8组固定事实构造，连同Seatbelt规则文本与
  bubblewrap遮盖参数逐字节相同，所以Linux、macOS沙箱的行为不变；Windows的读取端口使用同一组读取名称，
  补丁判定按平台参数在POSIX与Windows两种路径语义上测试。
- 产品路径测试：经真实网关、Agent、SQLite与工作区，补丁在审批后写入`.envrc`、`.environment`与
  `.envs/.local/.django`；`.env`、`.env.local`仍以`delivery_path_denied`拒绝且整批不写入。
