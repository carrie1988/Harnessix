"""用一份已验真的备份整体替换状态目录，并在中断后可继续或回退。

恢复是目录级的切换，不合并数据；每一步先写根外的Journal，崩溃后按Journal决定继续还是回退。

- `operations`：`restore_product_state`、`recover_product_state_restore`；
- `prepare`：准备私有副本并确认当前没有活动写入；
- `flow`：目录切换的可重入状态机；
- `journal`：恢复计划、结果与回退决定的持久记录；
- `contracts`：恢复计划与结果的合同。
"""
