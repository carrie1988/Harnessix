"""工具对外显示的名称，由 dcode 决定，界面据此说明操作、整理命令与检查结果。"""

# 在沙箱内执行命令。
EXECUTE = "execute"
# 经用户批准，在沙箱外执行命令。
RUN_ON_HOST = "run_on_host"
# 在用户配置的容器中执行命令。
RUN_IN_CONTAINER = "run_in_container"
# 执行命令的全部工具。
COMMANDS = frozenset({EXECUTE, RUN_ON_HOST, RUN_IN_CONTAINER})
# 读取与搜索文件。
READS = frozenset({"ls", "read_file", "glob", "grep"})
# 撤销 Agent 对一个文件最近的一次修改。
UNDO = "undo_edit"
# 修改文件。
EDITS = frozenset({"write_file", "edit_file", "delete", UNDO})
# 更新计划。
PLAN = "write_todos"
