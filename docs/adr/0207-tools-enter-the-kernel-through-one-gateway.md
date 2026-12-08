---
doc_type: adr
status: reviewing
version: 2
code_revision: b3f5ccc5124c6e6f6268964bc40c4d6f59dd4ca2
owners: [core]
modules: [agent, tools, trusted_actions, product_runtime, smoke]
related_adrs:
  - docs/adr/0210-skill-tools-run-in-the-direct-tier.md
  - docs/adr/0202-kernel-facade-delegates-to-lifecycle-collaborators.md
  - docs/adr/0069-unified-coding-action-risk-route.md
  - docs/adr/0025-trusted-tool-execution-scope.md
  - docs/adr/0053-tool-concurrency-and-error-taxonomy.md
related_tests:
  - tests/agent/test_tool_gateway.py
  - tests/agent/test_execution_scope.py
  - tests/agent/test_tool_scheduling.py
  - tests/artifacts/test_runtime.py
  - tests/tools/test_kernel.py
  - tests/tools/test_recovery.py
  - tests/tools/test_scoped_runtime.py
  - tests/product_runtime/test_session_baseline_wiring.py
supersedes: []
---

# ADR 0207 工具只经一个网关进入内核：直接层与受管层

- 状态：评审中
- 日期：2026-12-06

## 背景

- 内核有三个工具端口：旧入口`ToolRuntime`（不带执行范围）、`ScopedToolRuntime`（带执行范围，可返回
  Artifact载荷）和`TrustedActionGateway`（Trusted Action）。前两个互斥，所以`AgentRuntime`有`tools`、
  `scoped_tools`、`trusted_actions`三个参数和一条互斥检查（`tool_runtime_conflict`）。
- 产品只用带执行范围的入口和Trusted Action网关。旧入口只剩测试、示例和冒烟运行器在用，内核却为它保留了
  一条分支（不建执行范围，返回Artifact载荷时以`artifact_scope_required`拒绝）和默认的`NoTools`。
- 读代码的人看到“工具运行时”和“网关”并列，容易以为是两套工具系统。“只读工具直接执行、有副作用的工具经
  Router”这条规则只体现在内核的分派分支里，没有一个类型或文档把它说成一个概念。
- ADR 0069规定有文件、进程、网络、Secret或外部副作用的工具都经统一入口；内置读工具留在入口之外是当时划定的
  范围，但没有写明原因。
- 2026-12-06在本机（macOS）实测，同样约2 KB的只读内容各调用200次：经Trusted Action网关（Skill加载）每次
  中位数9.10 ms，计划库与审计库合计写10行、提交4次，并且串行；经只读入口（`read_file`）每次中位数0.54 ms，
  不写库，可以并行。

## 候选方案

1. **保持现状。** 不采纳：三个端口、旧入口分支和互斥检查一直留在内核里，分层规则没有落点。
2. **把内置读工具注册进Router，由策略给出不建计划的轻量流程。** 本轮不采纳：要在Router（1000余行、安全
   关键）里新增分支，改动的是调用最频繁的路径；执行范围、Artifact发布与并行调度都是内核的职责，搬进Router
   要重复实现；适配代码若放在`tools`一侧，`tools`会依赖`trusted_actions`，两个已批准的依赖环会合成一个。
3. **一个网关、两层，层按来源决定（本决策）。**

## 决策

1. 新增`agent.tool_gateway.ToolGateway`，它是`AgentRuntime`唯一的工具参数（第三个位置参数`tools`）。
   `direct`是直接层的工具来源（`DirectToolSource`），`governed`是受管层的Trusted Action网关
   （`TrustedActionGateway`），两层都可以缺省。
2. 层按来源决定，不按工具自报的风险：
   - 直接层只接宿主可信的只读来源，产品里是`CodingToolRuntime`。内核按持久调用建立执行范围后直接执行，
     不建计划、不写Action审计；登记为只读、不要求审批且声明支持并行的调用可以并行。直接层登记的非只读
     工具不向模型广告，调用时以`tool_not_enabled`失败。
   - 受管层是Trusted Action：Router先规划并持久化计划，按策略审批或放行后执行并写审计链；结果未知时只能
     对账，不能重放。内核把这些调用当作串行屏障。
   - 两层的工具名不得重复，否则构造以`duplicate_tool`失败。层的归属在构造时确定，之后不变。
3. 删除旧入口`ToolRuntime`、`NoTools`、`scoped_tools`与`trusted_actions`两个构造参数、互斥检查
   `tool_runtime_conflict`，以及内核里旧入口的分支（含`artifact_scope_required`）。`ScopedToolRuntime`改名
   为`DirectToolSource`，方法不变。没有直接层时，内核对只读工具调用按未注册拒绝（正常情况下不可达）。
4. Skill与MCP的只读工具仍在受管层，调用流程与Action审计不变。让宿主判定可信的扩展只读工具进入直接层
   （不再留Action审计、可以并行）会改变审计范围，是一项产品决定，另行评审。Skill的两项工具已由ADR 0210
   移到直接层（见第2版一节）；MCP工具仍在受管层。
5. 内核内置工具（`update_plan`、`ask_user`）只改变会话自身的状态，由内核直接处理，不经网关。
6. 本决策不改变产品行为：产品的读取一直走带执行范围的入口，现在仍是同一条路径，同样的事件、同样的故障
   注入点。`CodingToolRuntime`不变，它的`execute`仍供工具层的单元测试直接调用。

## 后果

- `AgentRuntime`的构造参数由22个降到20个；`KernelServices`的两个读入口字段合并为`direct_tools`；内核删去
  旧入口的分支与互斥检查。
- 直接构造`AgentRuntime`的代码要改为`AgentRuntime(store, provider, ToolGateway(direct=..., governed=...))`；
  只实现`execute(call, cancel)`的工具要改为实现`execute_scoped(call, scope, cancel)`（不读工作区的实现可以
  忽略`scope`）。仓库内的调用点由一次性脚本机械改写。
- 旧入口不比较Thread的工作区与工具绑定的工作区；直接层与原带范围入口一样按ADR 0025逐字比较，不认符号链接
  或不同写法的同一目录。宿主用`CodingToolRuntime`时要以`str(tools.workspace_root)`建Thread，按未解析路径
  （例如macOS临时目录的`/var/...`，实为`/private/var/...`）建的Thread读取时以`tool_workspace_mismatch`
  失败，不触碰文件。产品的App Server建Thread前先把工作区解析成规范路径，不受影响；`examples/kernel_files.py`
  原按未解析路径建Thread，已改正。为让SDK用户看得出改法，失败时再用一次受读取时限约束的观察判断两条路径
  是否同一目录，是则说明写出两条路径并提示用`workspace_root`建Thread；拒绝与错误码不变，成功路径不多一次
  文件系统访问。
- 测试：只实现旧入口的测试替身经共用的`RecordingTools.execute_scoped`转到各自的`execute`；按“旧入口/带范围
  入口”参数化的测试去掉旧入口一组；只验证两入口互斥和“旧入口不自动升级”的两条测试删除。
- 每个直接层调用执行前都会读一次Thread来建立执行范围，所以一批并行读取开始执行的先后不固定，结果仍按调用
  顺序落账。产品此前就是如此；两条按旧入口写、比较并行开始顺序的测试改为只比较开始的集合，结果与发回模型的
  工具消息仍按调用顺序断言。
- 读和写的区别没有消失，而是从三个并列的端口变成一个网关的两层。

## 验证

- `make quality`（`ruff`、`mypy`、可读性策略、注释检查、结构测试、质量棘轮）通过，棘轮基线为本轮开始时的
  `main`。
- `make documentation`、`make contracts`、`tests/governance`通过。
- 全量功能测试（不含nightly）的失败集合与`main`逐条一致。
- 真实读取运行时的整Turn计时（每Turn 6个模型步骤、每步4个并行读取）在`main`与本分支交替各跑4轮，中位数
  差异在噪声范围内，见变更说明。
- 调用点改写后逐一检查了把已经是网关的变量再包一层的情况（冒烟运行器与网关测试各一处），`mypy`对源码做同样的类型核对。

## 第2版：Skill的两项读取工具移到直接层（2026-12-07）

- 用户2026-12-07决定扩展只读工具也走直接层，本轮只挪Skill。ADR 0210把`skill.load`与`skill.read_resource`
  移到直接层：产品的直接层由`agent.tool_gateway.CompositeDirectToolSource`合成编码工具与Skill工具，受管层
  只剩补丁、命令执行与MCP。
- 决策第2点的分层规则不变：直接层仍只接宿主可信的只读来源。多个直接层来源时工具名同样不得重复
  （`duplicate_tool`）；合成来源不转发Artifact访问，宿主要显式传`artifact_access`。
