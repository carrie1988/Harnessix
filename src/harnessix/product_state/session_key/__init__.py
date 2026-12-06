"""Session签名密钥的保管：按平台读取或首次创建密钥，并用它打开Session的来源认证Binding。

密钥只用于给本机Session历史签名，与模型凭据无关；任何平台上读取失败都不降级为明文或临时密钥。

密钥材料的归属：`load_session_key`返回的`OwnedSessionKey`归调用方所有，用完必须`close()`清零；
`open_product_session_binding`替调用方完成加载、交给Binding并在退出时清零。清零只覆盖可变的
`bytearray`副本，读文件与解码途中的不可变`bytes`副本只能等解释器回收。密钥正文只存在于私有
密钥文件与进程内存里；本包抛出的错误都是固定文本，不带路径、原因或密钥内容。

- `binding`：入口，`open_product_session_binding`；
- `loader`：按宿主平台选择后端；
- `posix`、`windows`、`windows_files`、`windows_security`、`dpapi`：各平台的私有文件与加密保护；
- `codec`：密钥文件的二进制格式。
"""
