---
doc_type: adr
status: reviewing
version: 1
code_revision: b56f708b78bef78142cb22576115783aafb1bbc4
owners: [core]
modules: [agent, models, thread, product_runtime, product_ui]
related_adrs:
  - docs/adr/0127-host-stdio-mcp-with-per-server-trust.md
  - docs/adr/0207-tools-enter-the-kernel-through-one-gateway.md
  - docs/adr/0157-nameless-tool-calls-are-rejected-individually.md
related_tests:
  - tests/agent/test_tool_search.py
  - tests/product_runtime/test_mcp_deferral.py
supersedes: []
---

# ADR 0209 MCP工具按需加载：会话开始只列名称，模型用`tool_search`加载要用的工具

- 状态：评审中
- 日期：2026-12-06

## 背景

- 每个已信任MCP Server的全部工具定义（名称、说明、输入Schema）每一步都随请求发给模型。MCP端到端测试
  （2026-12-06，P10）接一个提供150个工具的Server，一句最简单的话一步就用掉约3.6万个Token；16K窗口的模型
  刚开会话就以`context_budget_exceeded`结束，用户只能撤销Server的信任。压缩只压历史，工具定义是每步的
  固定开销，压缩救不了。
- 工具超过256个时，`ContextBuildInput.tool_documents`（上限256份）校验失败，Turn以`runtime_error`结束；
  OpenAI兼容接口通常一次最多接受128个工具。
- 业界做法（2026-12-06核实）：
  - Claude Code默认开启工具搜索：会话开始只加载工具名称和Server说明，定义占窗口10%以上时延后加载
    （`ENABLE_TOOL_SEARCH=auto`），模型用搜索工具找到后才加载完整定义。
  - Anthropic API的工具搜索工具与`defer_loading`：5个Server约5.5万Token的定义省下85%以上；允许客户端
    自己实现搜索。OpenAI Responses API也有`tool_search`与`defer_loading`。
  - Cursor只给模型工具名称，按需取定义（实测Token减少46.9%）；VS Code一次请求最多128个工具，超过时按组
    折叠成“虚拟工具”。
- Harnessix不绑定模型和厂商（本地模型、小窗口都要能用），所以不能依赖某一家的服务端工具搜索。

## 候选方案

| 方案 | 做法 | 结论 |
|---|---|---|
| A 只提示 | 窗口放不下时在界面上说明是哪些Server工具太多 | 不采用：用户仍要手动撤销信任，没有解决问题 |
| B 按Server分组 | 每个Server折叠成一个“激活”桩工具，激活后整组加载 | 不采用：一个Server本身就有150个工具时仍会放不下 |
| C 宿主侧按需加载 | 会话开始只列名称与一行说明；内核内置`tool_search`，模型搜索或点名后才把完整定义加进请求 | 采用 |
| D 用厂商的工具搜索 | Anthropic `defer_loading`、OpenAI `tool_search` | 不采用：只有部分厂商支持，违背不绑定厂商；以后可作为Provider的优化 |

## 决策

### 合同：宿主声明哪些工具按需加载，内核负责机制

1. `ToolGateway`新增`deferred: DeferredTools | None`（默认None）。`DeferredTools`有两项：`names`是按需加载的
   工具名，只能是直接层或受管层登记的工具，不能是内核内置工具，也不能为空；`max_loaded_bytes`是已加载
   工具定义合计的上限（UTF-8字节，与请求里工具文档的计法相同，至少1）。不合法时构造以
   `tool_deferral_invalid`失败。为None时行为与此前逐字节相同：不登记`tool_search`，请求里的工具、指令与
   历史都不变。
2. 给出`deferred`时，内核登记内置工具`tool_search`（版本`harnessix.tool-search/v1`，只读、低风险、不需要
   审批、不并行）。它只改变本会话之后请求里的工具，不执行任何宿主工具，所以`harnessix exec`里也直接可用。
3. 参数是一个`query`字符串：
   - `select:名称1,名称2`：按名称加载，最多20个；不存在或不是按需加载的名称列进`unknown`。
   - 其他文字：按关键词在按需加载工具的名称与说明里搜索，最多加载5个最匹配的。
4. 结果是JSON对象：`loaded`（这次加载的工具名）、`tools`（每个的名称与一行说明）、`unknown`、`unloaded`
   （因上限卸下的工具名），以及一句下一步怎么做的说明。结果不含输入Schema：完整定义从下一步起出现在请求的工具里。
5. 已加载集合从持久事实推出，不新增持久格式：Thread里（含Fork快照）所有成功的`tool_search`结果的`loaded`
   按出现顺序合并，同名以最后一次为准，只看仍是按需加载的工具；从最近加载的往前取，个数不超过64、定义合计
   不超过`max_loaded_bytes`（最近加载的一个总是保留，即使它自己就超过上限）。恢复、重试、Fork得到相同的
   集合；Server重启后工具没了的名称自然消失。超出上限时最早加载的先卸下，`tool_search`的结果在`unloaded`
   里写明这次卸下了哪些，模型需要时可以再加载。
6. 每步的工具 = 宿主工具视图选出的工具，去掉“按需加载且未加载”的。视图仍拿到全部可广告工具，视图的
   判断不因按需加载而改变；视图强制调用的工具总是保留；互斥组去掉未加载的成员，剩下不足2个的组不再
   约束。目录说明（视图收窄时补发给模型的说明）以同样去掉未加载工具的集合为比较基准，加载不会额外产生
   说明。
7. 按需加载打开后，模型提出的调用只按本步请求里的工具核对（没有视图时也一样，否则模型可以绕过加载直接
   调用）。调用未加载的工具与调用不存在的工具一样记为`unregistered_tool`拒绝，不保留名称和参数
   （ADR 0157）。发给模型的拒绝反馈不变：它只由拒绝原因决定、不随当前目录变化，历史前缀因此稳定；“先加载
   再调用”写在`tool_search`的说明与宿主的清单里。
8. 本步要发给模型的工具（视图选择并去掉未加载的之后）超过256个时，以`tool_catalog_too_large`结束，提示把
   部分工具改为按需加载；此前是Context规划的输入校验失败，Turn以看不出原因的`runtime_error`结束。上限只在
   这一处判断，有视图把工具收窄到256个以内的宿主不受影响。

### 产品：MCP工具超过门限时按需加载

1. 产品启动时算一次（会话期间不变，保持请求前缀稳定）：已连上的MCP工具定义的UTF-8字节数达到输入预算的
   10%，或模型可见的工具总数超过128个时，全部MCP工具按需加载，`max_loaded_bytes`取输入预算的10%；否则照旧
   全部发送。这样MCP工具占用的上下文不会超过输入预算的10%加上清单，接了工具很多的Server也不会在会话一开始
   就放不进窗口（测试报告F6：此前只能报“放不进配置的上下文窗口”，用户不知道是MCP工具造成的；用户
   2026-12-06决定F6并入本方案，不再单独改提示）。
2. 按需加载时，Context多一个项目指令优先级的片段（与Skill清单相同的信任级别：MCP的说明来自第三方，不能
   当作系统指令）：一句用法说明，然后每个工具一行“名称: 说明”（说明折叠空白后截到100个字符），整份不超过
   8192字节，放不下的只给出个数，可以用关键词搜索找到。片段内容在会话期间不变。
3. 终端界面把`tool_search`显示为“加载工具”：搜索文字或点名的名称，以及加载了哪些工具。

### 不做

- 不按Server分组激活；除了超出上限时卸下最早加载的，不随会话自动卸载。
- 不改变MCP调用的信任与审批：加载只让模型看到定义，调用仍逐次审批。
- 厂商原生的工具搜索留待以后作为Provider优化，不影响本合同。

## 后果

- 工具很多时每步的固定开销从“全部定义”降到“名称清单 + 已加载的定义”；P10的150个工具从约3.6万Token
  降到清单的几千Token。小窗口模型可以正常开会话。
- 用到一个未加载的工具要多一步`tool_search`；每次加载改变请求里的工具，Provider的前缀缓存在这一步失效
  一次。
- 工具少（低于门限）的用户请求逐字节不变，不受影响。
- 搜索是简单的关键词匹配，不懂近义词；模型搜不到时可以从清单里点名加载。

## 验证

- 内核单元测试：`deferred`为空时请求不变；搜索与点名加载；已加载集合从持久结果推出（恢复、Fork、64上限、
  工具消失）；视图强制工具与互斥组；未加载调用被拒；`tool_deferral_invalid`、
  `tool_catalog_too_large`。
- 产品测试：门限两侧；清单片段的上限与信任级别；终端界面的显示。
- 三平台真实复现P10（16K窗口 + 150个工具）：会话能开，模型先加载再调用并完成任务。
- MCP任务评测：同一组任务在按需加载开与关两种情况下比较完成率、耗时与Token；不接MCP时的回归。
