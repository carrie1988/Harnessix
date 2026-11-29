---
doc_type: change-design
status: reviewing
version: 1
code_revision: 4746ed156fcdab92d193ce390a09e9567e53481a
owners:
  - core
modules:
  - delivery
  - product_config
  - session
  - governance
  - documentation
related_adrs:
  - docs/adr/0190-the-readability-gate-checks-the-policy-not-a-snapshot.md
  - docs/adr/0191-point-in-time-documents-may-reference-removed-code-paths.md
  - docs/adr/0192-parked-features-leave-main-and-stay-under-an-archive-tag.md
related_tests:
  - tests/governance/test_readability_policy.py
  - tests/governance/test_documentation_policy.py
  - tests/governance/test_installed_product_acceptance.py
  - tests/unit/test_shard_option.py
  - tests/execution/test_public_tool_contracts.py
  - tests/trusted_actions/test_schemas.py
supersedes: []
---

# 结构整理第一阶段：两项门禁调整与未接入功能移出主干

## 1. 文档摘要

本次变更是“先做减法，再调结构”的结构整理的第一阶段，包含三件事：

1. 可读性门禁只校验策略，不再逐字节比对最终报告（ADR 0190）；
2. 文档门禁允许时点型文档引用历史上存在过的代码路径（ADR 0191）；
3. 内置Git交付、Hooks、Session维护、Candidates从主干删除，保留在标签`archive/parked-features-b62`
   （ADR 0192）。

运行时行为不变：被删除的模块没有任何产品入口可达。

## 2. 需求背景

对`a90a0006`（0.10.0b62）的结构体检得到三个事实：

- 109个源码模块（25503行，18.2%）从任何入口都不可达，是已决定不随1.0发布的功能；
- 可读性最终报告在1715次提交中被改写340次，改写原因是合计值变化，不携带评审信息；
- 文档门禁对全部文档按当前工作区校验链接，删除源码会让记录历史事实的文档成批报错。

后两项使任何删除或移动源码的改动都附带大量机械修改，因此与第一项的删除一起处理。

## 3. 设计目标与非目标

目标：

- 主干只保留发布的代码，删除的内容可以从固定标签完整取回；
- 门禁只在需要人判断的事项上报错；
- 删除前后，保留代码的测试结果一致。

非目标：

- 不改变任何运行时行为、持久格式或对外协议；
- 不处理仍在活模块里为被删功能保留的支持代码（见第12节），它们需要逐项阅读后单独处理；
- 不调整包结构、不拆分`AgentRuntime`，这些属于后续阶段。

## 4. 总体架构：删除与保留

删除范围由静态导入可达性确定：从`harnessix.cli`的各子命令模块、`harnessix.sdk`、Process Owner子进程
入口出发，沿`import`（含函数内延迟导入）求闭包，闭包之外的模块是候选；再用两种检查排除误判：

- 检索被删文件名和模块名在源码、测试、脚本、工作流、配置中的字符串引用；
- 运行全量测试，与删除前同一环境下的失败集合对比。

第二步纠正了三处静态分析看不到的引用：`evals/_historical_check.py`由`evals/checks.py`按路径读取；
`tests/execution/test_public_tool_contracts.py`按模块路径字符串动态导入；`GitPushReceipt`的规范定义在
活模块`execution/public_tool_contracts.py`里。三者都保留。

| 类别 | 处理 |
|---|---|
| 不可达且无字符串/路径引用的模块 | 删除（106个，清单见ADR 0192） |
| `sandbox/egress.py`、`sandbox/store.py` | 不可达，但活测试用出网摘要构造容器Profile；保留，单独分析 |
| `artifacts/batch_diff.py`、`models/scripted.py` | 不可达；前者随后续的开关清理处理，后者是示例和测试使用的脚本Provider，保留 |
| 活模块中的Git支持代码 | 保留，后续逐项处理 |

## 5. 接口设计与数据结构

- 公共导出：`harnessix.hooks`包删除，退出`governance/readability-policy-v1.json`的公共面清单；其余公共
  导出不变。
- 生成的接口描述：`spec/`删除34份被删合同的文件；`git-push-receipt-v1`因其合同仍在活模块中而保留，
  改由`execution.public_tool_contracts`导出生成；其余239份逐字节不变。
- 门禁脚本接口：`scripts/readability_report.py`删除`--check-final-report`；
  `scripts/documentation_check.py`的命令行不变，`validate_links`新增仅限关键字的
  `verify_git_revisions`参数（默认读取Git历史）。
- 文档策略：`governance/documentation-policy-v1.json`新增`point_in_time_doc_types`、
  `point_in_time_statuses`、`historical_target_prefixes`三个必填字段。

## 6. 流程与数据流

文档门禁对“目标不存在”的判定流程：

```text
链接或related_tests的目标在工作区不存在
        │
        ├─ 文档不是时点型，或目标不在代码目录前缀下 ──▶ 报错
        │
        ▼
读取仓库历史上被删除过的路径（git log --diff-filter=D）与未提交的删除
        │
        ├─ 读取失败（不是仓库、命令失败、超时）──▶ 报错
        ├─ 目标在集合内，或是集合内某文件的上级目录 ──▶ 通过
        └─ 其余 ──▶ 报错
```

可读性门禁的流程不变，只少了与最终报告比对的一步。

## 7. 失败、恢复、取消与超时

- 文档门禁读取Git历史沿用策略里的`git_timeout_seconds`；失败或超时按报错处理，不放行。
- 本次变更不涉及运行时的失败、恢复、取消或超时路径：`action_runtime`删除的一处调用在产品里不生效
  （原生身份后端只由`initialize_prepared_git_identity()`启用，源码中没有调用方）。
- 从标签恢复被删功能是重新接入的开发工作，步骤见ADR 0192。

## 8. 持久化与数据流程

- 不改变任何数据库结构、事件版本或状态目录布局。
- 被删模块管理的`git-delivery.db`等状态文件只由被删代码创建，产品从未创建过它们；已有安装的状态目录
  不受影响。
- 备份与恢复使用的`state_backup_*`、`state_restore_*`保留；只为Git交付服务的`state_backup_v2_*`删除。

## 9. 安全与信任边界

- 没有新增入口、权限或信任关系。
- 删除的`git_review_identity`绑定在产品里不生效，删除后审批运行时的身份、Owner与审计路径不变。
- 文档门禁的新例外不扩大到文档之间的链接，也不接受从未存在过的路径；策略加载会拒绝把`docs/`加入
  历史引用前缀。

## 10. 可观测与错误分类

- 运行时的错误码、遥测与日志不变。
- 门禁输出的变化：可读性检查不再报“最终可读性报告已漂移”；文档检查对时点型文档的历史引用不再报
  `link_target_missing`与`metadata_target_missing`。

## 11. 部署、兼容与回退

- 安装包减少106个模块；命令行子命令与行为不变。
- 导入`harnessix.hooks`、`harnessix.candidates`或被删的`harnessix.delivery.git*`、
  `harnessix.product_config.git_*`的外部代码需要固定在0.10.0b62及更早版本。
- 回退：整体回退到`a90a0006`即恢复全部内容；单项功能的恢复从标签`archive/parked-features-b62`取回。
- CI：两个Windows任务里按文件点名的已删测试路径移除；nightly不再包含Git交付测试族。

## 12. 限制、风险与后续差距

- 活模块中仍有为被删功能保留的代码，尚未处理：`session/store_publication.py`的Git记录认证及
  `session/git_prefix_*.py`、`git_publication_contracts.py`；`trusted_actions`的Git Push结果合同与
  `git_push_*`结果码；`workspace_patch_source_contracts.py`的`ProductGitDeliverySource`；
  `session/maintenance_contracts.py`的遗留合同。
- `docs/modules/delivery.md`、`trusted-actions.md`的通用章节里仍有少量提及被删功能的句子，表格行与整章
  已清理，剩余句子在文档专项中改写。
- 静态可达性分析的盲区（按路径读取、字符串形式的模块名）只能靠检索与全量测试补足；本环境下进程监督与
  压力基准相关的75项测试因环境限制本就失败，这些区域的回归由CI与三平台正式测试覆盖。

## 13. 验证

| 检查 | 结果 |
|---|---|
| `ruff check`、`ruff format --check` | 通过 |
| `mypy src packages/evalkit/src` | 通过（583个源文件） |
| `scripts/readability_report.py --check` | 通过 |
| `scripts/generate_specs.py --check` | 通过；保留的生成文件逐字节不变 |
| 全量功能测试（`-m "not nightly"`，不含治理） | 14786项通过；失败集合与`a90a0006`一致（基线75项环境性失败，其中1项属于被删测试） |
| 治理测试 | 通过 |
| `scripts/documentation_check.py` | 通过 |

## 14. 源码与测试映射

| 变更 | 位置 | 测试 |
|---|---|---|
| 可读性门禁 | `scripts/readability_report.py`、`Makefile`、`.github/workflows/ci.yml` | `tests/governance/test_readability_policy.py` |
| 文档门禁历史引用 | `scripts/documentation_check.py`、`governance/documentation-policy-v1.json` | `tests/governance/test_documentation_policy.py` |
| 审批运行时去掉空操作绑定 | `src/harnessix/product_config/action_runtime.py` | `tests/product_config/test_action_runtime.py` |
| 接口描述生成 | `scripts/generate_specs.py`、`spec/` | `tests/execution/test_public_tool_contracts.py`、`tests/trusted_actions/test_schemas.py` |
| Windows任务与分片规则 | `.github/workflows/ci.yml`、`tests/conftest.py`、`tests/shard_weights.json` | `tests/governance/test_installed_product_acceptance.py`、`tests/unit/test_shard_option.py` |
