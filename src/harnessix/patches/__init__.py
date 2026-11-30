"""精确编辑算法与它的合同。

现行产品的工作区补丁动作（`delivery.trusted_action`）用`contracts.ExactEdit`描述模型发来的编辑，用
`planner.apply_exact_edits`算出编辑后的完整文件；读写文件与事务由Delivery负责。
"""
