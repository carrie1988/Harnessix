---
doc_type: deployment-design
status: historical
version: 5
code_revision: 34184f7337f55f6cce0c1e2d360ffc3802752c06
owners:
  - core
modules:
  - deployment
  - documentation
related_adrs:
  - docs/adr/0081-single-coding-agent-product-boundary.md
related_tests:
  - tests/governance/test_product_runtime_convergence.py
supersedes: []
---

# 旧Action Plane状态检查与归档手册（历史）

## 1. 文档摘要

本手册原先说明如何只读检查并归档已删除的独立Action HTTP/Worker留下的SQLite或PostgreSQL Effect Journal。
2026-11-30起，配套的归档脚本`scripts/archive_legacy_action_state.py`与它的测试已从仓库删除：Action Plane源码在首个
公开版本0.10.0b1之前就已删除，任何Beta用户都没有这类数据库（负责人决定Beta阶段不保留只为旧数据存在的工具）。

当前产品仍然不读取、不迁移、不执行、也不删除旧Action Journal。确实需要归档这类数据库时，使用删除前的Git Revision
（例如`archive/parked-features-b62`标签或0.10.0b63）里的脚本与本手册的上一版本（version 4）：先停用旧版本，再只读检查、
生成一致归档并按组织的保留策略处置；PostgreSQL仍按原生`pg_dump`一致导出。

保留本文路径，是为了让引用它的历史文档与时点文档链接不断开。变更设计见
[Beta删除兼容代码（第一批）](../changes/beta-compat-removal-batch-q.md)。
