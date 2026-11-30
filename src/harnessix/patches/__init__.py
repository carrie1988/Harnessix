"""精确编辑算法与它的合同。

现行产品的工作区补丁动作（`delivery.trusted_action`）只用到`planner.apply_exact_edits`与
`contracts.ExactEdit`。`contracts`里的提案与清单、`planner`里的整文件准备与复核原是受管副本Patch的
计划入口（专用端口及其运行时已删除，ADR 0197），目前只由测试调用。
"""
