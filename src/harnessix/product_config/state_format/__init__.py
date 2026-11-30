"""旧数据预检：只读判断产品状态目录里的数据是不是由当前格式写成（ADR 0200）。

beta阶段只读写当前格式，不再兼容更早版本写下的数据。产品在任何Store打开、任何启动恢复扫描读取之前，
先用本子包只读检查一遍状态目录；发现旧版本写下的数据就拒绝，并告诉用户用原来的版本导出、再清理，
原数据一个字节都不改。规则只依据存储版本、迁移集合与记录里的版本标记，不依赖各Store读取旧格式的代码，
因此这些读取代码删除之后，检测照样成立。

- `inspection`：入口`find_old_state_format`、`require_current_state_format`与错误构造；
- `session_store`：`sessions.db`的判定规则；
- `action_stores`：Action审计库、执行计划库、Workspace事务库与Process租约库的判定规则。
"""
