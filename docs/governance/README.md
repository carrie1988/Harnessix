---
doc_type: governance-index
status: current
version: 41
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - documentation
related_adrs:
  - docs/adr/0077-versioned-documentation-contract-and-gates.md
  - docs/adr/0190-the-readability-gate-checks-the-policy-not-a-snapshot.md
related_tests:
  - tests/governance/test_documentation_policy.py
  - tests/governance/test_generated_specs.py
  - tests/governance/test_quality_ratchet.py
supersedes: []
---

# Harnessix Code 治理规范

## 1. 目标

让源码、文档与测试保持一致：从任何一方都能找到另外两方，质量规则由自动检查执行，而且只能收紧。

## 2. 规范

| 文档 | 内容 |
|---|---|
| [编码规范](coding-standard.md) | 命名、结构与大小阈值、分层、注释、重构、持久格式，以及质量门禁与例外流程 |
| [文档规范](documentation-standard.md) | 文档职责、结构、状态、链接与评审规则 |
| [文档、源码与测试追踪矩阵](documentation-traceability.md) | 每个源码包对应的文档与测试 |
| [测试与评测规范](../testing-and-evals.md) | 测试分层、评测方法与判定规则 |
| [发布流程](../operations/release.md) | 发布前提、步骤与失败处理 |

模板：[详细设计](templates/detailed-design-template.md)、[模块设计](templates/module-design-template.md)、
[重大变更设计](templates/change-design-template.md)、[ADR](templates/adr-template.md)、
[源码研究](templates/source-reading-template.md)。

## 3. 自动检查

| 命令 | 检查内容 | 规则来源 |
|---|---|---|
| `make documentation` | 元数据、链接、锚点、索引完整性、Mermaid 图类型 | [文档策略](../../governance/documentation-policy-v1.json)、[检查器](../../scripts/documentation_check.py) |
| `make quality` | 格式、类型、大小与复杂度阈值、注释、分层与依赖环、规则是否被放宽 | [可读性策略](../../governance/readability-policy-v1.json)、[例外清单](../../governance/quality-exceptions.toml) |
| `make contracts` | 生成的协议合同与源码是否一致 | [`spec/`](../../spec/) |
| `make supply-chain` | 依赖锁定、SBOM、许可证与密钥扫描 | [许可证策略](../../governance/license-policy-v2.json)、[SBOM](../../governance/sbom.cyclonedx.json) |

持续集成对每个合并请求运行以上检查，Mermaid 图在 Linux 上实际渲染。

## 4. 索引

- [文档中心](../README.md)：面向读者的入口；
- [ADR 索引](../adr/README.md)：决策的状态，以及哪些仍在起作用；
- [源码研究索引](../research/README.md)：冻结的参考资料；
- [验证证据索引](../validation/README.md)：历史验收的版本、预算与结果。

## 5. 历史资料

- [文档现状盘点](documentation-inventory.md)与[起始基线](../baselines/documentation-doc1.0-start.json)：文档治理开始时的数量与缺口；
- [文档整改待办](documentation-remediation-backlog.md)：当时的执行顺序与验收边界；
- [安装与扩展来源审查](install-and-extension-source-review-v1.md)、[许可权利链](license-rights-chain-v1.md)：0.10 发布前的审查记录。
