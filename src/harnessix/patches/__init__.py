"""精确编辑算法与历史事件里的Patch合同。

现行产品的工作区补丁动作（`delivery.trusted_action`）只用到`planner.apply_exact_edits`与
`contracts.ExactEdit`。`contracts`里的提案与清单、`planner`里的整文件准备与复核（目前只由测试调用），
以及其余`*_contracts`模块，描述Session历史中受管副本Patch的计划、审批与效果（专用端口及其运行时已
删除），供事件模型读取和校验旧记录。
"""
