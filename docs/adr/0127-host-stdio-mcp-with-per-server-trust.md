---
doc_type: adr
status: reviewing
version: 3
code_revision: pending
owners: [core]
modules: [mcp, trusted_actions, protocol, app_server, product_runtime, product_actions, product_config, product_ui]
related_adrs:
  - docs/adr/0073-mcp-catalog-binding-and-sandbox.md
  - docs/adr/0113-sandboxed-command-approval-and-host-escalation.md
  - docs/adr/0125-skill-product-wiring.md
  - docs/adr/0093-kernel-owned-public-failure-contract.md
related_tests:
  - tests/product_actions/test_mcp_product.py
  - tests/mcp/test_runtime_actions.py
  - tests/trusted_actions/test_mcp_error_result_runtime.py
  - tests/trusted_actions/test_failure_policy_sources.py
  - tests/product_ui/test_controller_interactions.py
  - tests/product_ui/test_mcp_notice.py
  - tests/product_ui/test_tool_summary.py
  - tests/app_server/test_handshake_protocol_v2.py
  - tests/product_runtime/test_mcp_startup_handshake.py
supersedes: []
---

# ADR 0127 本机stdio MCP与逐个信任

- 状态：评审中。第2版（2026-12-06）：Server继承代理变量，产品给每个Server的启动期限是120秒，启动失败在终端界面提示，见“修订（第2版）”。第3版（2026-12-07）：Server明确报告的错误交给模型、本轮继续，报错后原样重试要再批准；定义不合规的工具单独跳过，会话开头提示，见“修订（第3版）”
- 日期：2026-11-10
- 修订：[ADR 0073](0073-mcp-catalog-binding-and-sandbox.md)第2条（生产MCP只能在容器内运行）

## 背景

ADR 0073规定生产MCP Server只能跑在强Container Sandbox里。社区MCP几乎都以`npx`、`uvx`等本机命令发布，
要求用户先准备不可变镜像，等于1.0没有可用的MCP。2026-11-10用户决定（A1=C）：MCP Server在本机以stdio
方式启动，用户逐个信任，模型的每次工具调用走现有审批。Claude Code、Codex、Cursor采用同一模式。

这样做的代价是Server进程拥有用户本人的权限。审批管得住“模型能不能调用某个工具”，管不住Server程序自己
做什么；一个被投毒的npm包在启动时就能读文件、联网。所以信任必须是显式的、绑定到具体定义的，并在
SECURITY.md中写明。

## 决策

1. **配置位置**：只读用户级`~/.harnessix/mcp.json`，格式沿用通行的
   `{"mcpServers": {"<id>": {"command": "...", "args": [...], "env": {...}}}}`，用户可从其他工具直接复制。
   1.0不读仓库内的MCP配置，避免克隆一个仓库就能让本机启动程序。
2. **信任**：配置里的Server默认不启动。`harnessix mcp trust <id>`把定义的指纹写入信任记录；指纹覆盖
   解析后的可执行文件路径、参数、环境变量名和字面值的摘要。定义任何一项变化即视为未信任。
   `npx`、`uvx`这类启动器下载的包版本不在指纹内，文档提示用户在参数里固定版本。
3. **启动**：经官方SDK的stdio客户端在本机启动，工作目录为工作区根目录；环境只继承PATH、HOME、语言和
   临时目录等少数变量，加上配置中声明的变量。`${NAME}`形式的值启动时从用户环境读取，不写入任何持久文件。
4. **工具与审批**：Server自报的只读标注不可信，所有MCP工具都按“可能有外部副作用”处理：每次调用都要审批，
   终端界面可选“本会话允许”，只放行工具和参数完全相同的调用。`harnessix exec`不自动批准MCP调用。调用发出后的超时、断链或
   `isError`对模型报告为结果未知，不自动重放（第3版起`isError`改为把错误结果交给模型，见“修订（第3版）”）。模型可见名称带Server前缀，沿用ADR 0073的消歧规则。
5. **生命周期**：会话启动时依次连接已信任的Server（SDK的stdio上下文必须在同一任务里进入和退出），单个30秒期限；失败不阻塞会话。`harnessix code doctor`
   报告配置、命令和信任方面的原因；运行时启动失败目前只写入后台日志，终端界面提示留待后续。调用前刷新目录并比较摘要的规则（ADR 0073第8条）保留。
6. **不在1.0范围**：仓库级配置、远端HTTP MCP与OAuth、resources/prompts/sampling、Server向客户端发起的请求。
7. **容器路径保留**：ADR 0073的容器目标继续可用，供需要隔离的部署使用；产品默认不要求容器。

## 被拒绝方案

- **维持容器**（A1-A）：最安全，但用户基本无法使用。
- **本机沙箱运行**（A1-B）：多数MCP要联网，须逐个配置网络与文件策略，工作量约两周；留待企业需求。
- **读取仓库内配置并在首次打开时询问**：交互成本低，但把“打开仓库”变成“可能启动程序”的入口，1.0不做。

## 结果

- 用户可以使用社区MCP，风险由显式信任承担，并在SECURITY.md的信任边界中列出。
- 未配置`mcp.json`时产品行为不变。
- Windows上SDK经pywin32管理子进程，许可已按精确Archive登记（m09-4b第7.1a节）。

## 修订（第2版，2026-12-06）：代理变量、启动期限与启动失败提示

### 背景

2026-12-06的MCP端到端真实测试（macOS、Linux、Windows，同一批用例）发现：

- 第3条只让Server继承少数变量，代理变量不在其中。靠环境变量走代理的用户，`npx`、`uvx`下载不了包，
  联网的Server也连不出去；而在终端里手动运行同一条命令是通的，用户很难查出原因。第3条写了要继承的
  语言与临时目录变量，实现里也没有传。
- 第5条的单个30秒期限：首次运行要下载包的Server（`server-everything`）启动用了33.5秒（Windows）、
  44.5秒（Linux），超过期限，第一次必然失败；包缓存后只要1～3秒。
- 第5条把启动失败的终端提示“留待后续”：失败只写进后台日志，会话里只是少了它的工具，用户无从知道；
  `doctor`对已信任的Server说“会话启动时运行”，像是在说它一定能启动。三个平台相同。

代理变量与启动期限由用户2026-12-06决定（拍板4选A、拍板5选A）；启动失败的提示补上第5条留下的缺口。

### 决策

1. 第3条的继承变量增加代理变量`HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY`，大写与小写两种写法
   都继承（Windows的环境变量不分大小写，只有大写的一份）。配置里声明了同名变量时以声明的为准。继承的
   变量不进信任指纹；带用户名或密码（含`@`）的代理地址作为脱敏值，从工具结果里抹去。语言与临时目录变量
   按第3条补上实现。模型Key等其他变量仍然不传。
2. 第5条的单个期限：产品给每个本机Server的建立连接与首次读取工具列表各120秒。内核默认值仍是30秒，
   供第7条的容器路径使用（镜像里已经装好，不需要下载）。启动期间终端界面显示正在启动哪些Server、
   已等待多久。
3. 第5条的启动失败提示：服务端把没连上的Server（名称与错误码）写进Agent协议握手结果的可选字段
   `unavailable_mcp_servers`（协议§22.4第1条，旧客户端忽略）；终端界面在状态栏提示哪个Server没有启动，
   F1说明原因与处理办法。`doctor`对已信任的Server写明“这里没有试运行”，不再暗示它一定能启动。

### 被拒绝方案

- 代理变量不继承，只在启动失败时提示在`env`里声明：每个Server都要手工加一遍，而且要先失败一次。
- 加一个“所有Server都继承”的全局配置项：多一个概念，默认情况下问题依旧。
- 保持30秒，只提示“再开一次通常就好”：下载一次超过30秒的Server会一直失败（Linux上见过一次133秒）。
- 后台连接、就绪的Server陆续出现：要改ADR 0073“会话开始时固定工具目录”的规则，牵涉审批与会话恢复。

### 结果

- 新增的暴露：代理地址（可能含账号密码）交给已信任的Server。Server本来就以用户本人的权限运行、能读
  用户的文件，增量很小；SECURITY.md写明。
- 真的挂住的Server每次启动最多多等120秒，直到用户撤销对它的信任；界面显示在等哪些Server。

## 修订（第3版，2026-12-07）：Server报错交给模型，按工具跳过不合规的定义

### 背景

2026-12-06的MCP端到端真实测试（macOS、Linux、Windows结果相同）：

- 第4条把`isError`与超时、断链一样报告为结果未知。产品把MCP工具都按有副作用处理，所以Server明确说
  “参数不对”“文件不存在”这类普通错误时，本轮也以“结果无法确认”停下，模型没有机会改参数重试（问题P2，
  用例CAL-10）。Server返回了错误结果，说明这次调用已经结束、Server报告了结局，这与超时、断链不同。
- 读取工具目录时一个工具的定义不合规，整个Server都不启用（`mcp_tool_schema_invalid`）。GitHub官方Server
  有工具把输出Schema的根写成“object或null”，按参数Schema的规则检查不过，46个工具一个都用不了（问题P1的
  后一半）。输出Schema只用来检查结果，Harnessix并不依赖它。

用户2026-12-07决定：拍板1选A（Server明确报告的错误交给模型，本轮继续；超时、断开、取消仍是结果未知），
并定下“报错后原样重试要重新审批”；拍板3选A（只跳过不合规的工具，输出Schema不合规的工具照常可用、
Harnessix不做输出校验），并定下“跳过的工具只在会话里说明”。

### 决策

1. 第4条的`isError`：Server在结果里明确报告错误时，这次调用的结论是`failed`，错误码`mcp_tool_error`，
   Server给的错误结果（限界、抹去秘密值后的`McpToolCallOutput`，`is_error`为真）作为工具结果交给模型，
   本轮继续；只读与有副作用的工具相同。错误结果同成功结果一样经过网关的限界投影、审计摘要、合同与秘密
   检查，不合规时只给`action_failure_output_invalid`、不给正文。公开失败策略版本升为
   `harnessix.public-action-failure/v3`（ADR 0093）。调用发出后的超时、断链、取消，以及结果太大、不合格式，
   仍是结果未知，不自动重放。
2. 报错后的重试：Server可能做了一部分才报错。终端界面对每条`mcp_tool_error`结果撤掉这次调用（工具与参数
   完全相同）的“本会话允许”，模型原样重试时要用户再批准一次；用户再选“本会话允许”后照常生效。参数不同的
   调用本来就要审批。
3. 按工具跳过：读取工具目录时逐个检查定义，不合规的工具不进目录、不注册，原因记为`mcp_tool_schema_invalid`
   （参数Schema没有通过安全检查）或`mcp_tool_definition_invalid`（定义太大，或说明、标注等字段不合规）；
   同一Server的其他工具照常可用。持久化的目录快照格式不变，只含采用的工具；跳过的工具之后变得合规会改变
   目录摘要，按ADR 0073第8条处理会话中途的目录变化。
4. 输出Schema：不合规时Harnessix不采用它，工具照常可用，Harnessix也不按它检查结果。MCP SDK仍按Server声明的
   输出Schema检查结构化结果、不合规时报错，且没有开关可关；这种报错归为`mcp_result_schema_invalid`（结果
   不合格式，按第1条是结果未知），不算连接断开，不停用Server。
5. 提示：服务端把跳过的工具（Server名、清理后的工具名、错误码，最多256个）写进Agent协议握手结果的可选字段
   `skipped_mcp_tools`（协议§22.4第1条，旧客户端忽略）；终端界面在状态栏提示“MCP <名称> 跳过 N 个工具（F1）”，
   F1逐个说明原因。`doctor`与`mcp list`不启动Server，只说明启动失败或跳过的工具会在会话开头提示、按F1查看。
   后台日志只记每个Server跳过的个数。

### 被拒绝方案

- `isError`按成功结果交给模型（结论`succeeded`、正文带错误标记）：审计、遥测与界面都会把失败记成成功。
- 只读工具交给模型、有副作用的仍停下：产品把MCP工具都按有副作用处理，等于没改。
- 报错后的重试沿用“本会话允许”：Server做了一半才报错时，模型的原样重试会在用户不知情时再执行一次。
- 一个工具不合规仍停用整个Server：GitHub这类常用Server整体不可用，用户也看不出是哪个工具的问题。
- 跳过的工具也写进`mcp list`、`doctor`：要启动Server才知道，违背“查看配置不运行程序”。
- 把输出Schema的根放宽为“object或null”后照常校验：只解决这一种写法；Harnessix不依赖输出Schema。

### 结果

- Server的普通报错不再中断本轮，模型可以按错误改参数；与超时、断链的区分以Server是否给出错误结果为准。
- 错误正文来自第三方Server，与成功结果一样是不可信内容；界面只显示去掉控制字符、截短的第一段文字。
- 有副作用的工具报错前若已做了一部分，结论`failed`会少报这部分效果。缓解：错误正文交给模型与用户，
  原样重试要再批准；威胁模型写明。
- 一个Server里不合规的工具对模型不可见，用户在会话开头看到是哪些、为什么；结构化结果不合Server自己声明的
  格式时这次调用失败，Server照常可用。

## 验证要求

- 定义变化、可执行文件变化后信任失效；未信任Server不启动。
- 真实stdio Server夹具：目录读取、调用审批、拒绝、超时与断链、会话结束时进程回收。
- 环境变量最小化，`${NAME}`值不进入持久数据、审计或事件。
- `doctor`报告未信任、定义变化、命令或环境变量缺失、配置错误等原因。
- 第3版：`isError`的错误结果交给模型、本轮继续，正文不合规时只给错误码；报错后原样重试要再批准；
  一个工具定义不合规时同一Server的其他工具可用，握手结果与界面列出跳过的工具；SDK的输出检查报错不停用Server。
