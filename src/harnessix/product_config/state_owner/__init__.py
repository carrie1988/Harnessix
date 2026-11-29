"""整个状态目录的独占锁：同一时间只允许一个产品进程打开状态目录里的Store。

- `owner`：`ProductStateOwner`与`product_state_owner`；
- `posix`、`windows`：各平台的锁文件实现。
"""
