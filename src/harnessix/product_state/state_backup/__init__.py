"""产品状态目录的停机备份与验真（`harnessix state`命令）。

备份在产品停止时进行：逐个私有文件复制，再只读核对全部Store的内容与来源认证。不负责运行中的增量备份，
也不负责恢复（见`state_restore`）。

- `operations`：`backup_product_state`、`verify_product_backup`；
- `cli`：命令行入口`state_main`；
- `contracts`：备份清单与回执；
- `files`、`windows`：私有文件的有界读写与不可覆盖发布；
- `validation`、`records`：Schema、Session与各Store记录的只读核对。
"""
