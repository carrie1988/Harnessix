"""产品状态目录的运维：独占锁、Session签名密钥、停机备份与恢复、旧数据预检。

本包不读写用户配置（见`harnessix.product_config`），不装配也不执行Action（见
`harnessix.product_actions`），不启动产品（见`harnessix.product_runtime`）。四个产品包的依赖是单向的：
`product_runtime → product_actions → product_state → product_config`；本包只导入`product_config`，
`product_actions`与`product_runtime`可以导入本包，本包不导入它们（ADR 0203）。

子包（按推荐阅读顺序）：

- `state_owner`：整个状态目录的独占锁，同一时间只允许一个产品进程打开状态目录里的Store；
- `session_key`：Session签名密钥的保管，以及用它打开Session的来源认证Binding；
- `state_format`：旧数据预检，只读判断状态目录里的数据是不是由当前格式写成；
- `state_backup`：产品停止时的备份与验真（`harnessix state`命令）；
- `state_restore`：用一份已验真的备份整体替换状态目录，中断后可继续或回退。
"""
