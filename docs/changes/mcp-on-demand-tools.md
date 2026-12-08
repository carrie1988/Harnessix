---
doc_type: change-design
status: current
version: 2
code_revision: 8cfb478719fdf2cd4af472aa62620796eaa12d0e
owners:
  - core
modules:
  - agent
  - context
  - product_runtime
  - product_ui
related_adrs:
  - docs/adr/0209-mcp-tools-load-on-demand.md
  - docs/adr/0207-tools-enter-the-kernel-through-one-gateway.md
  - docs/adr/0157-nameless-tool-calls-are-rejected-individually.md
related_tests:
  - tests/agent/test_tool_search.py
  - tests/product_runtime/test_mcp_deferral.py
  - tests/product_ui/test_tool_summary.py
supersedes: []
---

# MCP工具按需加载

## 1. 文档摘要

接了工具很多的MCP Server时，会话开始只给模型一份工具清单（名称和一行说明），模型用内置工具`tool_search`
加载要用的工具，加载后从下一步起完整定义才进请求。内核提供通用机制（宿主声明哪些工具按需加载），产品决定
什么时候对MCP工具这样做。决策与取舍见[ADR 0209](../adr/0209-mcp-tools-load-on-demand.md)。

第2版（2026-12-08，ADR 0209第2版）：清单整份不超过输入预算的十分之一（至多8192字节），`tool_search`的说明
改为“指令里可能列出了其中一些，其余的用关键词找”。此前16K窗口里固定8192字节的清单放不进第一步，被整段
省略，模型却从说明得知有清单，于是先去工作区找。

## 2. 需求背景

- MCP端到端测试P10/UX-04：150个工具的Server每一步固定占约3.6万Token，16K窗口的模型刚开会话就以
  `context_budget_exceeded`结束，用户只能撤销信任。压缩只压历史，救不了每步固定的工具定义。
- 测试报告F6（放不进窗口时的提示不说是MCP工具造成的）由用户2026-12-06决定并入本方案：MCP工具占用的上下文
  有了上限，这种失败不再由MCP工具引起。
- 用户2026-12-06决定：参考业界主流方案（Claude Code工具搜索、Anthropic `defer_loading`、OpenAI `tool_search`、
  Cursor动态发现、VS Code 128个上限），在远端MCP之前做完并闭环验证。

## 3. 设计目标与非目标

目标：工具多少都不让会话一开始放不进窗口；工具少时请求逐字节不变；不绑定厂商；加载状态可恢复。
非目标：厂商原生的工具搜索；按Server分组激活；改变MCP调用的信任与审批。

## 4. 总体架构

```mermaid
flowchart LR
  P[产品启动 _mcp_deferral] -->|达到门限| G[ToolGateway.deferred]
  P -->|清单片段| C[Context指令]
  G --> K[ToolCatalog]
  K -->|视图选择后去掉未加载的| R[本步请求的工具]
  M[模型] -->|tool_search| E[ToolCallExecutor]
  E -->|加载结果落账| S[(Session)]
  S -->|DeferredToolSet.loaded| K
```

## 5. 接口设计与数据结构

- `agent.tool_gateway.DeferredTools(names, max_loaded_bytes)`；`ToolGateway.deferred`默认None。
- `agent.tool_search`：`tool_search_descriptor`、`ToolSearchInput(query)`、`DeferredToolSet`（`loaded`、`search`）、
  `deferred_tool_set`（校验，错误码`tool_deferral_invalid`）、`TOOL_SEARCH_TOOL`、`MAX_LOADED_TOOLS = 64`。
- `ToolCatalog.model_tools_for_turn(thread, turn)`（原为`(turn)`）、`advertised_without_view(thread, turn)`、`deferred`。
- `HostNoticePublisher.append_request_notes(thread, turn)`（原为`(thread_id, turn)`）。
- `runtime_configuration.builtin_tool_definitions`新增关键字`tool_search_enabled`。
- `model_input_budget.tool_document`（原私有`_tool_document`），`context.contracts.MAX_TOOL_DOCUMENTS = 256`。
- 产品：`product_runtime.mcp_deferral`（`plan_mcp_deferral`、`render_mcp_listing(mcp_tools, max_bytes)`、`McpDeferral`；
  第2版起`plan_mcp_deferral`按`min(MAX_LISTING_BYTES, 输入上限 // 10)`渲染清单）；
  `product_ui.tool_summary.call_result_text`。
- `tool_search`结果`output`：`loaded`、`tools`（`name`、`description`）、`unknown`、`resolved`（所写名称 → 完整名称）、
  `suggested`、`over_limit`、`unloaded`、`note`。

## 6. 流程与数据流

1. 产品启动：`_mcp_deferral`按MCP定义字节数与工具总数决定；需要时`ToolGateway(deferred=...)`，清单进Context。
2. 每步：`ToolCatalog`用宿主视图选择，再按`DeferredToolSet.loaded(thread, turn)`去掉未加载的按需工具。
3. 模型调用`tool_search`：执行器核对契约后以`DeferredToolSet.search`的结果代替执行，按普通结果落账。
4. 下一步：已加载集合从持久结果推出，被加载的工具出现在请求里，调用照常经审批执行。
5. 模型直接调用未加载的工具：按本步请求核对，记为`unregistered_tool`拒绝，不执行。

## 7. 失败、恢复、取消与超时

- `tool_search`参数无效：本次调用失败（`tool_invalid_arguments`），Turn继续。
- 恢复、重试、Fork：已加载集合只从持久结果推出，结论相同；工具在重启后消失时自然不再出现。
- 一步的工具超过256个：`tool_catalog_too_large`结束本轮（此前是`runtime_error`）。

## 8. 持久化与数据流程

不新增持久格式。`tool_search`的调用与结果是普通的工具调用Item，结果`output`里的`loaded`是推出已加载集合的
唯一依据。

## 9. 安全与信任边界

- 清单是项目指令优先级（MCP的名称与说明来自第三方）；导言写明它们不是指令。
- 加载不授予执行权限：MCP调用仍逐次审批，`harnessix exec`仍不自动批准。
- 按需加载时，模型提出的调用只按本步请求核对，不能绕过加载调用已登记但未广告的工具；拒绝不保留名称和参数
  （ADR 0157）。

## 10. 可观测与错误分类

- 新错误码`tool_deferral_invalid`（构造）、`tool_catalog_too_large`（选择），按`tool_`前缀归入TOOL类。
- 对话记录显示“加载工具 … → 已加载 N 个：…”，有超出上限或卸下时附个数。

## 11. 部署、兼容与回退

- 没有达到门限或宿主不声明时行为与此前逐字节相同。
- 回退：去掉`_mcp_deferral`的调用即恢复全部发送；已有会话里的`tool_search`结果只是普通历史。

## 12. 风险与取舍

- 用到未加载的工具要多一步，加载时Provider前缀缓存失效一次。
- 关键词匹配不懂近义词；清单里有名称，模型可以点名加载。英文关键词按词匹配、只加载命中多的，少加载用不上的工具，
  代价是写得很偏的关键词可能一个也搜不到，模型需要换词或点名。
- 点名只写了名称后几段时，只在恰好对应一个按需工具时才自动加载，不会加载错；对应多个或写错的只给建议。
- 清单片段是可选片段，预算很紧时可能被Context Engine省去；此时模型仍可从`tool_search`的说明得知用法。
  第1版的清单固定8192字节，在16K窗口里第一步就放不进，说明却写着“在指令里按名字列出”，模型会先去工作区找
  （2026-12-08诊断）。第2版清单随输入预算缩小，说明只说“可能列出了一些，其余的用关键词找”。

## 13. 验证

- 内核：`tests/agent/test_tool_search.py`（23项，含两处变异检查：不按请求核对调用、目录说明基准）。
- 产品：`tests/product_runtime/test_mcp_deferral.py`、`tests/product_ui/test_tool_summary.py`。
- 真实端到端：UX-04（150个工具）在macOS上，16K窗口由“会话开不起来”变为完成任务（20,160 Token），常规窗口
  35,625 → 29,338 Token；三平台复测与MCP任务评测（开/关对比完成率、耗时、Token）见测试报告。
- 第2版：`test_mcp_deferral.py`里清单不超过输入预算十分之一、16K窗口里清单片段放得进来（按真实请求的内置工具
  大小；恢复固定8192字节时失败）；`test_tool_search.py`里说明不再声称全部列出。三平台用假模型服务抓第一步请求
  确认有清单，并回归UX-04、UX-05、UX-06与EV用例。

## 14. 源码与测试映射

| 源码 | 测试 |
|---|---|
| `src/harnessix/agent/tool_search.py`、`tool_catalog.py`、`tool_gateway.py`、`runtime_assembly.py`、`tool_execution.py`、`model_sampling.py`、`host_notices.py` | `tests/agent/test_tool_search.py` |
| `src/harnessix/product_runtime/mcp_deferral.py`、`server.py` | `tests/product_runtime/test_mcp_deferral.py` |
| `src/harnessix/product_ui/tool_summary.py`、`rendering.py` | `tests/product_ui/test_tool_summary.py` |
