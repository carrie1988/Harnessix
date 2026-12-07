---
doc_type: change-design
status: reviewing
version: 1
code_revision: b56f708b78bef78142cb22576115783aafb1bbc4
owners:
  - core
modules:
  - workspace
  - delivery
  - skills
related_adrs:
  - docs/adr/0211-environment-files-are-env-and-env-dot-in-every-channel.md
  - docs/adr/0206-protected-workspace-names-have-one-definition.md
  - docs/adr/0172-key-and-certificate-files-are-writable-with-hidden-diffs.md
related_tests:
  - tests/workspace/test_protected_names.py
  - tests/product_actions/test_patch_protected_paths.py
supersedes: []
---

# 网关整理的后续：环境变量文件的范围统一

## 1. 文档摘要

ADR 0206集中保护名称时保留了两项通道差异，并规定改变它们要另立决定。2026-12-07用户决定统一，方向是放宽：

- **环境变量文件（ADR 0211）。** 每个通道都只把`.env`与`.env.*`当作环境变量文件。补丁不再拒绝`.envrc`、
  `.environment`、`.envs/`等只是以`.env`开头的名称；读取工具与原生沙箱本来就是这条规则，不变。
- **Skill来源的名称（ADR 0211）。** Skill来源拒绝与读取工具相同的名称，补上`.harnessix`与`.codex`。

读取工具的定义与版本、工作区`scope`摘要、原生沙箱策略与摘要、补丁合同的名称集合都不变。

## 2. 需求背景

- 补丁规划与补丁合同拒绝任何以`.env`开头的路径段；读取工具、原生沙箱与Skill只拒绝`.env`和`.env.*`。模型能读
  `.envrc`，却不能用补丁改它，只能绕道命令工具。
- Skill来源不拒绝`.harnessix`与`.codex`，读取工具与补丁拒绝。
- 用户在“收紧”（各通道都拒绝以`.env`开头的名称）与“放宽”之间选择了放宽。

## 3. 设计目标与非目标

目标：环境变量文件只有一个判定，各通道一致；Skill来源与读取工具拒绝同样的名称；读取工具、沙箱与已保存的
计划不受影响。

非目标：不改变密钥与证书后缀可写不可读（ADR 0172）、仓库配置可读不可写这两项有意的差异；不改变补丁的审批、
Diff显示与合同名称集合；不改变原生沙箱对HOME下凭据路径的拒读清单。

## 4. 总体架构

```text
workspace.protected_name_contracts
        ├─ is_env_file_name（.env、.env.*）──┬─ delivery.patch_path_denial.protected_path_reason ← planner._protected
        │                                     ├─ delivery.contracts._touches_protected_component
        │                                     └─ sandbox.bubblewrap（Seatbelt用同义正则）
        └─ READ_DENIED_NAMES ────────────────┬─ tools.workspace.WorkspaceReadPolicy / PatchTargetPolicy
                                              └─ skills.runtime.SkillRegistry._sensitive_path
```

## 5. 接口设计

| 符号 | 位置 | 变化 |
|---|---|---|
| `is_env_file_name` | `workspace.protected_name_contracts` | 补丁规划与补丁合同也用它；说明改为通道共用 |
| `PATCH_DENIED_NAME_PREFIX` | `workspace.protected_name_contracts` | 删除 |
| `SKILL_SENSITIVE_NAMES` | `workspace.protected_name_contracts` | 删除，Skill改用`READ_DENIED_NAMES` |
| `protected_path_reason` | `delivery.patch_path_denial` | `.env.*`的说明改为“environment file name (.env.*)” |

## 6. 数据结构与领域契约

- 合同与Schema不变，`spec/`下生成物逐字节相同。
- `READ_DENIED_NAMES`、`PATCH_CONTRACT_PROTECTED_NAMES`与沙箱两组路径的取值不变；补丁合同的判定只放宽，此前能
  构造与加载的计划照常构造与加载。

## 7. 流程与数据流

补丁规划逐段检查规范路径：段在`PATCH_DENIED_NAMES`中时按保护名称说明；是环境变量文件名时按环境变量文件说明；
Windows另查8.3短名称。合同校验用合同名称集合与同一个环境变量文件判定。Skill发现与资源读取逐段检查来源根之内的
相对路径。

## 8. 失败、恢复、取消与超时

拒绝码不变：补丁规划`delivery_path_denied`，Skill`skill_sensitive_path_denied`。此前因`.envrc`等被拒绝的调用不会
自动重试，模型需要重新发起。

## 9. 持久化与事务

没有数据迁移。补丁写`.envrc`等文件与写普通文件相同，经审批、事务与回滚。含`.harnessix`或`.codex`子目录的Skill，
目录摘要因这些文件不再计入而变化，其他Skill的摘要不变。

## 10. 安全与信任边界

- 放宽的是写：模型可以经补丁写`.envrc`、`.environment`与`.envs/`下的文件。补丁照旧逐次审批，审批Review显示
  完整Diff；direnv只在用户执行`direnv allow`后才执行`.envrc`，内容变化后要求重新允许。这些文件此前已经可以读，
  读取范围不扩大。
- 补上的是读：Skill不再把Skill目录里的`.harnessix`、`.codex`子目录当作内容或资源交给模型。
- `.env`与`.env.*`在读取、补丁、沙箱与Skill照旧拒绝。

## 11. 可观测与错误分类

事件、日志字段与错误码不变。给模型的拒绝说明只有`.env.*`变体一句换了措辞。

## 12. 测试与验证

| 检查 | 内容 |
|---|---|
| `tests/workspace/test_protected_names.py` | 35个名称在读取、补丁写目标、补丁规划、补丁合同、沙箱、Skill六个通道上的判定固定为ADR 0211的结果（新增`.envs`）；进入持久数据的名称与沙箱路径取值固定 |
| `tests/product_actions/test_patch_protected_paths.py` | 经真实网关、Agent、SQLite与工作区，补丁审批后写入`.envrc`、`.environment`、`.envs/.local/.django`；`.env`、`.env.local`仍被拒绝且整批不写；定位说明与规划规则在POSIX与Windows路径语义上逐项一致 |
| `main`与本分支对照脚本 | 35个名称×八个判定加两组`scope`字段共286项，只有预期的16项不同（见ADR 0211验证一节）；读取工具四个定义（含版本）逐字节相同；8组原生沙箱策略连同Seatbelt规则文本与bubblewrap遮盖参数逐字节相同 |
| `make quality`、`make documentation`、`make contracts`、`tests/governance`、全量功能测试 | 见分支交接说明 |

## 13. 源码与测试映射

| 变更 | 位置 |
|---|---|
| 共用定义 | `src/harnessix/workspace/protected_name_contracts.py` |
| 补丁规划与合同 | `src/harnessix/delivery/patch_path_denial.py`、`src/harnessix/delivery/contracts.py` |
| Skill来源 | `src/harnessix/skills/runtime.py` |
| 测试 | `tests/workspace/test_protected_names.py`、`tests/product_actions/test_patch_protected_paths.py` |

## 14. 部署、兼容与回退

没有配置变化，没有数据迁移。导入`PATCH_DENIED_NAME_PREFIX`或`SKILL_SENSITIVE_NAMES`的代码改用`is_env_file_name`
与`READ_DENIED_NAMES`。回退即撤销提交；已经写入的`.envrc`等文件不受回退影响。

## 15. 风险与取舍

- 用户选择放宽而不是收紧：收紧更保守，但会让读取工具与沙箱多拒绝`.envrc`等文件，读取工具版本与沙箱策略摘要
  都会变。放宽后的写入仍逐次审批，风险落在用户审批时能看到的Diff上。
- `.envs/`下常放各环境的配置，可能含密钥：读取一直允许，本次只允许经审批写入，不扩大读取面。
