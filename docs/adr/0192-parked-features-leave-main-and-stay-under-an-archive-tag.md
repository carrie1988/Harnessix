---
doc_type: adr
status: reviewing
version: 1
code_revision: 4746ed156fcdab92d193ce390a09e9567e53481a
owners: [core]
modules: [delivery, product_config, session, governance]
related_adrs:
  - docs/adr/0076-code-readability-and-structural-governance.md
  - docs/adr/0106-v1-release-scope-and-risk-based-gates.md
  - docs/adr/0190-the-readability-gate-checks-the-policy-not-a-snapshot.md
  - docs/adr/0191-point-in-time-documents-may-reference-removed-code-paths.md
related_tests:
  - tests/governance/test_readability_policy.py
  - tests/governance/test_documentation_policy.py
  - tests/unit/test_shard_option.py
supersedes: []
---

# ADR 0192 未接入产品的功能移出主干，以标签归档

- 状态：评审中
- 日期：2026-11-29
- 修订：内置Git交付（受管Worktree、Checkpoint、确定性Commit、Push及其产品装配）、Hooks、Session维护、
  Candidates的源码、测试、接口描述与专用CI设施从主干删除；完整内容保留在标签
  `archive/parked-features-b62`；恢复开发的时间另行决定

## 背景

1.0的范围已经确定：内置Commit与Checkpoint移至1.1（用户决定，2026-11-09），用户提交代码经批准的沙箱外
命令完成；Hooks移出1.0（用户决定，2026-11-10）；公网Push与通用维护平台后置（ADR 0106）。这些功能的实现
此前仍留在主干。对`a90a0006`（0.10.0b62）做静态导入可达性分析，从全部入口（`harnessix`各子命令、SDK、
Process Owner子进程）出发：

- 672个源码模块中有109个不可达，共25503行，占源码的18.2%；
- 引用这些模块的测试文件有181个；其中内置Git交付在`tests/product_config`下的测试族已经只在nightly运行，
  理由写在`tests/conftest.py`里：“用户走不到这些代码”；
- 它们另有35份生成的接口描述、一个原生SQLite扩展工程（`native/`）、两个手动触发的Windows工作流和一组
  按文件点名的治理测试。

留在主干的代价是持续的：每次结构调整都要连带修改这部分源码和测试；读代码的人无法从目录分辨哪些模块
在产品里生效；可读性策略里的超限清单和依赖边有一部分属于不发布的代码。

## 候选方案

1. **留在主干。** 没有迁移成本，上述代价继续存在。
2. **留在仓库，移到主包之外的目录，测试改为nightly。** 恢复开发时代码就在手边；但它仍要随主干的结构
   调整一起维护，否则会在无人察觉时失效。
3. **从主干删除，以标签保留（本决策；用户决定，2026-11-29）。** 主干只包含发布的代码。恢复开发时需要
   按届时的结构重新接入；这些功能此前也没有接入产品，接线工作无论如何都要做。

## 决策

### 删除的内容

| 范围 | 内容 |
|---|---|
| 源码（106个模块，24987行） | `product_config/git_*.py`与`state_backup_v2_*.py`、`coding_scratch.py`（63个）；`delivery/git*.py`（29个）；`hooks/`（4个）；`candidates/`（4个）；`session/maintenance.py`及其`_backup`、`_execution`、`_planning`、`_records`、`_restore`（6个） |
| 空操作接入点 | `product_config/git_review_identity.py`、`git_prepared_native_identity.py`及`action_runtime`中的一处调用：原生身份后端只由`initialize_prepared_git_identity()`启用，源码中没有调用方，产品里这段绑定始终不生效 |
| 测试 | 175个测试文件整体删除；22个文件只删除依赖被删模块的用例和辅助函数 |
| 接口描述 | `spec/`下34份被删合同的生成文件；其余生成文件逐字节不变 |
| 专用设施 | `native/`、`scripts/windows_git_native_branch_observation/`、两个`windows-git-*`工作流及其治理测试 |

### 保留并说明的内容

- **仍在活模块里的二阶支持代码**不在本次删除范围，逐项单独评审后处理：`session/store_publication.py`中的
  Git记录认证与`session/git_prefix_*.py`、`git_publication_contracts.py`；`trusted_actions`中的Git Push结果
  合同与`git_push_*`结果码；`workspace_patch_source_contracts.py`中的`ProductGitDeliverySource`。
- **`sandbox/egress.py`与`sandbox/store.py`**同样没有接入产品，但容器沙箱的测试用出网摘要构造Profile，
  牵涉活合同，单独分析。
- **`evals/_historical_check.py`**不是被导入而是被`evals/checks.py`按路径读取，属于活代码，保留。
- **设计文档与验证证据**保留为历史记录，不随源码删除：变更设计、ADR、调研和验证证据目录不改动
  （ADR 0191）；`docs/modules/hooks.md`、`candidates.md`、`windows-git-native-observation.md`改为历史状态；
  活文档中描述被删代码的章节删除。

### 连带调整

- `ci.yml`两个Windows任务里按文件点名的已删测试路径移除，任务的其余内容不变；
- `tests/conftest.py`中“未接入产品的Git交付测试族只在nightly运行”的规则随该测试族一并删除，nightly只保留
  容量用例；
- 可读性策略删除不再适用的条目（只减不增），`harnessix.hooks`退出公共导出清单；可读性报告的高风险入口
  清单不再点名`GitDeliveryRuntime`。

### 恢复方式

标签`archive/parked-features-b62`指向删除前的最后一个提交（与`v0.10.0b62`相同）。恢复某项功能时从该标签
取回对应的源码、测试与接口描述，按届时主干的包结构调整导入并接入产品；这是一项需要单独立项的开发，
不是回退操作。

## 后果

- 源码从672个模块、140196行降到566个模块、115209行；测试从940个文件、248875行降到768个文件、182379行。
- 公共面变化：`harnessix.hooks`不再可导入；依赖它的外部代码需要固定在0.10.0b62及更早版本。
- 运行时行为不变：被删模块此前没有任何入口可达，唯一的接入点在产品里不生效。
- 风险：静态可达性看不到按路径读取的文件和字符串形式的模块名。本次由全量测试发现并纠正了三处
  （`_historical_check.py`、一张按模块路径动态导入的合同表、定义在活模块里的`GitPushReceipt`）；后续
  删除沿用同样的做法：先检索文件名和模块名的字符串引用，再以全量测试的失败集合与基线对比。

## 验证

- `ruff check`、`ruff format --check`、`mypy`、`scripts/readability_report.py --check`、
  `scripts/generate_specs.py --check`通过；
- 全量功能测试14786项通过；失败集合与`a90a0006`在同一环境下的失败集合一致（基线75项环境性失败中有1项
  属于被删测试）；治理测试通过；
- 文档门禁通过（ADR 0191的规则生效后）。
