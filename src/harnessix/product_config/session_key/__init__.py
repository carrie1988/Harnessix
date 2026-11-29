"""Session签名密钥的保管：按平台读取或首次创建密钥，并用它打开Session的来源认证Binding。

密钥只用于给本机Session历史签名，与模型凭据无关；任何平台上读取失败都不降级为明文或临时密钥。

- `binding`：入口，`open_product_session_binding`；
- `loader`：按宿主平台选择后端；
- `posix`、`windows`、`windows_files`、`windows_security`、`dpapi`：各平台的私有文件与加密保护；
- `codec`：密钥文件的二进制格式。
"""
