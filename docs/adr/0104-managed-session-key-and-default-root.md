---
doc_type: adr
status: draft
version: 2
code_revision: aa4e1576b36a047170a4564e5dced917a0262971
owners: [core]
modules: [product_state, session, secrets]
related_adrs:
  - docs/adr/0104-managed-session-key-and-default-root.md
related_tests:
  - tests/product_state/test_session_key.py
  - tests/product_state/test_session_key_dpapi.py
  - tests/product_state/test_session_key_windows.py
  - tests/product_state/test_managed_session_root.py
supersedes: []
---

# ADR-0104：默认产品独立本机持久Session密钥

## 背景与决策

库级认证需要稳定独立Key，不能默认继续信任未知旧历史或按Scope重新签发。
默认Product Server强制本机托管Binding；先Key与Session验真，再构造Provider和开放Protocol。
选定POSIX规范私有文件/FD与Darwin扩展ACL拒绝；Windows DPAPI本机作用域加原生Owner/protected DACL与句柄链（v2修订，见下）。

## 选型、约束与取舍

不复用模型Credential，不依赖一次性Epoch，不采用明文失败回退或随机重启Key。
独立本机文件避免引入交互Keyring与额外包，但POSIX不是不可导出或加密后端，不防同UID任意代码。
原库无Key失败关闭，完整原候选在锁内恢复；不补签历史、不覆盖有效Key、不删除未知原数据。
5秒准入限制与线程结算分离，不声称硬抢占OS调用。原Event/Schema/公共DTO不变，Windows实际验收独立记录。

## 验证与剩余边界

[总体详设](../changes/m09-4a-managed-session-key-and-root.md)包含Native API、字段、流程、取消与部署边界。
[研究](../research/managed-session-key-and-root.md)区分固定开源快照与主源文档；未复制泄密实现。
测试包括真实POSIX/ACL/进程退出、默认Root/SDK/双重启及失败清理；Windows替身不能替代原生运行。
Key备份/维护CLI、Artifact正文跨Epoch、物理DB归属、全部Provider/Owner/远端MCP、来源权利和Beta仍开放。
本ADR为范围评审草案，不代表0.9.4a或发布关闭。

## 修订（v2，2026-12-06）：Windows会话密钥按DPAPI本机作用域封存

v1写的是“当前用户DPAPI，不采用机器作用域”，但实现与各已发布版本一直传`0x4`，即`CRYPTPROTECT_LOCAL_MACHINE`。
代码注释把`0x4`误写成`CRYPTPROTECT_UI_FORBIDDEN`（该标志实为`0x1`）。2026-11-29实机核对：已发布版本封存的密钥全部是本机作用域。
负责人2026-11-30决定保持代码与注释原状，本修订改为如实记录。

- 决策：Windows会话密钥用DPAPI本机作用域封存。密钥目录与文件仍要求当前用户Owner和只含当前用户、SYSTEM的protected DACL，句柄链与失败关闭不变。
- 原因：通过SSH密钥登录的Windows会话没有用户凭据，按用户作用域封存会被系统拒绝（错误码5）。改成用户作用域会让这类用户在新工作区无法启动，Windows正式测试机也是这种连接方式。
- 防护边界：本机其他普通用户读不到密钥文件，取决于DACL，而不是DPAPI。文件一旦被拷出这层权限保护（例如备份、复制到别处），这台机器上任何拿到文件内容的进程都能解开它。本机作用域密文离开这台机器后不能解开。
- 已否决：只按用户作用域、不回退（SSH登录用户无法使用）；先试用户作用域、被拒绝时退回本机作用域（收益小，两条路径都要实机验证，留作以后单独评估）。
- 取代：[总体详设](../changes/m09-4a-managed-session-key-and-root.md)与[认证历史详设](../changes/m09-4a-authenticated-history-and-seal.md)中“用户作用域、不使用机器作用域”的表述，以本修订为准；代码注释同样以本修订为准。
- 公开说明：0.10.0b64发布页“已知问题”已写明这一风险。
