---
doc_type: change-design
status: current
version: 1
code_revision: 065be21b319a9349d833b175570354bc95ce2ea9
owners:
  - core
  - product
modules:
  - product_config
  - trusted_actions
  - delivery
  - patches
  - execution
  - models
  - agent
related_adrs:
  - docs/adr/0179-harmless-patch-defects-no-longer-reject-the-batch.md
  - docs/adr/0180-unattended-runs-tell-the-model-their-limits-at-the-start.md
  - docs/adr/0181-working-habits-for-writing-new-code-and-one-completion-rule.md
  - docs/adr/0182-a-summary-cut-off-at-the-output-limit-is-retried-once-in-a-shorter-form.md
  - docs/adr/0129-file-tool-leniency-and-correctable-rejections.md
related_tests:
  - tests/product_config/test_command_profile.py
  - tests/product_config/test_patch_protected_paths.py
  - tests/product_config/test_patch_call_repair.py
  - tests/product_config/test_working_habits.py
  - tests/agent/test_concise_summary_retry.py
  - tests/agent/test_request_notes.py
supersedes: []
---

# NL2RepoBench逐题复盘之后的一轮改动：说清被拒的原因、少让整批作废、从头写新代码的做法

## 1. 文档摘要

2026-11-28对NL2RepoBench回归（39题）做了逐题复盘，对照同一模型上的mini-swe-agent。负责人批准实施其中六项：
四处缺陷（命令超长的拒绝不说原因、路径被拒不指出是哪一项、摘要被截断后原样重试、补丁里无害的瑕疵让整批作废）、
从头写新代码的默认做法、无人值守运行的时限提醒。本文说明六项各改了什么、用户看到什么变化、怎么验证的；
设计取舍分别见ADR 0179至0182。

## 2. 需求背景

回归使用产品提交4150532e（0.10.0b58的内容）、qwen3.8-flash-next、每题120分钟与300次模型调用。
与对照组相比平均得分0.407对0.515，平均用时95.7对78.8分钟。逐题证据见本地报告
`deliverables/2026-11-28-nl2repo-badcase-analysis`（不随仓库发布），要点：

- 被拒绝的工具调用每题白费约9.2分钟（对照组为0）。命令超过16 KB被拒10次、55分钟，拒绝里只有字段清单；
  一批文件里有一个受保护路径、拒绝不指出是哪一项，同一批连发5次；补丁被拒242次，被拒内容的70%本身没有问题。
- 压缩66次里5次失败，4次是摘要写满4096 Token被截断，之后原样重试、再次被截断。
- 得分差来自7道整题丢分的题：到时限时主模块没写完、最终代码会卡住、包入口少一个名字、用了自己起的函数名。
- 19题跑满时限；其中17题在收到“只剩约12分钟”的提醒之后继续工作到被终止。

这些都不是这个评测特有的：真实用户让模型写文件、写新项目时会遇到同样的拒绝与同样的做法问题。

## 3. 设计目标与非目标

- 目标：被拒的调用一次就能改对；不影响意图的瑕疵不再让整批重写；模型从头写新代码时有可照做的默认做法；
  无人值守运行从第一步起知道时限。
- 非目标：
  - 补丁按文件独立生效（一项不合格其余照写）。负责人未批准，整批原子不变。
  - 无人值守运行到时限前由宿主强制收尾。负责人未批准，只做提醒。
  - 命令工具的可选超时参数、卡住的命令的检测。负责人未批准。
  - 某个文件项内容与当前文件相同时跳过这一项（见ADR 0179“没有做的”）。

## 4. 总体架构

六项互不依赖，各自落在已有的入口上，没有新增机制：

| 项 | 落点 | 说明 |
|---|---|---|
| 命令超长的拒绝说明原因 | `product_config/process_command.py` | 校验错误改为固定措辞的`harnessix_`错误，经已有的参数反馈白名单交给模型 |
| 路径被拒指出是哪一项 | `delivery/patch_path_denial.py`（新）、`trusted_actions/preparation_rejection.py` | 用与规划相同的纯路径规则，按模型所发参数重新定位 |
| 相同的编辑跳过并点名 | `patches/contracts.py`、`patches/planner.py`、`execution/public_tool_contracts.py`、`delivery/transaction_action_executor.py`、`trusted_actions/builtin_success.py`、`models/tool_result_text.py` | 成功结果新增v3（多一个`notes`） |
| delete忽略多带的字段 | `agent/call_repair.py` | 提案阶段的结构修复，与已有的修复同一入口 |
| 摘要被截断后改用精简要求 | `agent/compaction_summary_request.py`、`agent/model_history_runtime.py` | ADR 0182 |
| 无人值守运行的时限提醒 | `agent/request_notes.py`、`product_config/server.py` | ADR 0180 |
| 从头写新代码的做法、完成规则 | `product_config/agent_context.py` | ADR 0181 |

## 5. 接口设计与数据结构

- **命令工具（`exec_command.*`、`host_command.*`）**：输入Schema不变。`cmd`超过16384个UTF-8字节时的校验错误
  类型为`harnessix_command_too_long`，正文：
  `cmd is {size} UTF-8 bytes; the limit is 16384. Do not embed file contents in a command: create or edit
  files with apply_patch_batch and then run them with a short command, or split the work into several
  shorter commands`。空白或含NUL的命令为`harnessix_command_invalid`。
  `decode_run_command`与`decode_host_command`把Pydantic校验错误原样抛出（此前一律换成不带信息的`ValueError`），
  其余异常仍换成`ValueError`。
- **补丁规划拒绝**：错误码不变（`delivery_path_denied`、`workspace_path_denied`）。能按参数定位时，说明以
  `files[i]: its path contains the protected name ".gitattributes", which a patch cannot write`这样的句子开头，
  至多点名4项，随后是改法与“整批未写入”；定位不到时（路径穿过符号链接等）沿用原有的通用说明。
  说明只引用files下标与固定规则里的名称，不回显模型提交的路径。
- **补丁成功结果**：新增`harnessix.workspace-patch-output/v3`（`spec/workspace-patch-output-v3.schema.json`），
  比v2多`notes`。只有确有说明时才用v3。
- **系统指令版本**：`harnessix.working-habits/v3`、`harnessix.generic-execution-instructions/v7`、
  `harnessix.external-boundary-execution-instructions/v4`；`harnessix.native-execution-instructions/v5`不变。

## 6. 流程与数据流

- 命令超长：模型提出调用 → 规划边界解码参数失败 → 参数反馈按白名单取出固定措辞 → 模型得到带长度与改法的拒绝，
  没有形成Route，命令没有运行。
- 路径被拒：规划以固定码拒绝 → 网关按模型所发参数用纯路径规则定位 → 点名的拒绝；Route尚未形成。
- 相同的编辑：合同接受 → 规划跳过这些编辑 → 事务只含真实改动 → 发布 → 成功结果v3带说明 → 公开边界按参数重算并核对说明。
- delete多带字段：调用形成之前去掉，之后的记录、审批、审计与执行都是规范调用。

## 7. 失败、恢复、取消与超时

- 说明由规范化参数唯一确定，执行与恢复（`reconcile`）得到相同的成功结果；回滚的参数里没有编辑，恒为v2。
- 两处拒绝都发生在写入之前，没有需要恢复的状态。
- 取消与时限的处理没有变化。

## 8. 持久化与数据流程

- 新写入的补丁成功结果可能是v3；已有会话里的v1、v2结果照常读取与校验。
- 写入事务、审计记录、Route与审批的持久形状不变。
- 系统指令片段的版本号随会话的Context检查记录保存，旧会话续跑时按新版本重新准备。

## 9. 安全与信任边界

- 拒绝说明不回显命令正文、文件路径或文件内容：命令只给字节数，路径只给files下标与固定保护规则里的名称
  （`.gitattributes`、`.env*`等），与ADR 0050/0093“公开失败不回显调用值”一致。
- 受保护路径的范围没有变化，只是指出是哪一项；说明不建议用命令工具绕过保护，需要这类文件时让模型在最终回答里说明。
- delete忽略`content`与`mode`不改变删除什么：路径与`expected_sha256`照常核对。delete带`edits`仍拒绝，避免把
  “删掉一段”执行成“删掉整个文件”。
- 成功结果的说明不是可以任意填写的正文：公开边界按计划参数重算，逐字相等才接受。

## 10. 可观测与错误分类

- 错误码都不变，界面按错误码显示的中文原因不变。
- 导出与事件里，带说明的补丁结果是v3。

## 11. 部署、兼容与回退

- 升级后新会话生效，无需迁移。降级到旧版本后重放含v3结果的会话会在公开边界校验失败。
- 每一项都可以单独回退：各自一个提交，互不依赖。指令的三处变化（工作习惯、通用指令、外部边界指令）也可以分别退回。

## 12. 限制与风险

- 模型是否读懂新的拒绝说明、是否照新的做法去做，离线测试覆盖不到，由真实模型验证与正式评测给出。
- 完成规则同步到评测使用的指令之前没有做对照实验（ADR 0181的取舍）。
- 只做时限提醒，模型可以不照做：同一轮评测里19题有17题在最后一次提醒之后继续工作到被终止（ADR 0180）。
- “文件项内容与当前文件相同”仍让整批作废（3次、6.9分钟）。

## 13. 用户能看到的变化

| 场景 | 之前 | 之后 |
|---|---|---|
| 模型用一条很长的命令写文件 | “参数无效，Agent 会调整后重试”，随后模型又写一条同样超长的命令，几分钟没有进展 | 模型第一次被拒就得知长度超限，改用补丁写文件 |
| 一批文件里有一个不能写的路径（如`.gitattributes`） | 整批被拒，模型把整批原样重发多次 | 模型得知是哪一项，去掉它重发 |
| 一批修改里有一条前后文字相同 | 整批被拒，重写约一分钟 | 直接写入，模型得知哪一条没有改动内容 |
| 删除文件时多带了占位内容 | 整批被拒 | 照常删除 |
| 长任务压缩上下文时摘要写得太长 | 每次等约3分钟、对话没有变短，可能连续几次 | 下一步按精简要求再压缩一次 |
| `harnessix exec`长任务 | 模型到预算用掉一半才知道有时限；云端模型一条提醒也收不到 | 第一步就知道时限、调用上限与到时限的后果 |
| 让Harnessix从头写一个模块或项目 | 没有针对这类任务的默认做法 | 先搭结构、早写测试、交付前核对点名的接口、做完就停 |

## 14. 验证

- 单元与产品路径测试见各ADR的“验证”一节与第15节的映射。
- 全量测试与0.10.0b60（065be21b）在同一台机器上对比失败列表，见合并说明。
- 真实模型验证（self-hosted qwen3.8-flash-next，`harnessix exec`）与正式评测的结果不写入本文，见发布说明。

## 15. 源码与测试映射

| 源码 | 测试 |
|---|---|
| `src/harnessix/product_config/process_command.py` | `tests/product_config/test_command_profile.py` |
| `src/harnessix/delivery/patch_path_denial.py`、`src/harnessix/trusted_actions/preparation_rejection.py` | `tests/product_config/test_patch_protected_paths.py`、`tests/product_config/test_patch_call_repair.py` |
| `src/harnessix/patches/contracts.py`、`src/harnessix/patches/planner.py` | `tests/patches/test_planner.py`、`tests/patches/test_boundaries.py` |
| `src/harnessix/execution/public_tool_contracts.py`、`src/harnessix/trusted_actions/builtin_success.py`、`src/harnessix/delivery/transaction_action_executor.py` | `tests/execution/test_public_tool_contracts.py`、`tests/trusted_actions/test_builtin_success_contracts.py`、`tests/product_config/test_patch_call_repair.py` |
| `src/harnessix/models/tool_result_text.py` | `tests/models/test_tool_result_text.py` |
| `src/harnessix/agent/call_repair.py` | `tests/product_config/test_patch_call_repair.py` |
| `src/harnessix/product_config/agent_context.py` | `tests/product_config/test_working_habits.py`、`tests/product_config/test_zero_config.py`、`tests/product_config/test_generic_execution_context.py` |
| `src/harnessix/agent/compaction_summary_request.py`、`src/harnessix/agent/model_history_runtime.py` | `tests/agent/test_concise_summary_retry.py`、`tests/context/test_compaction_runtime.py` |
| `src/harnessix/agent/request_notes.py`、`src/harnessix/product_config/server.py` | `tests/agent/test_request_notes.py`、`tests/product_config/test_server_and_cli.py` |
