---
doc_type: module-design
status: current
version: 20
code_revision: b3f5ccc5124c6e6f6268964bc40c4d6f59dd4ca2
owners:
  - core
modules:
  - sandbox
related_adrs:
  - docs/adr/0206-protected-workspace-names-have-one-definition.md
  - docs/adr/0063-windows-v1-platform-support.md
  - docs/adr/0066-sandbox-network-and-secret-boundaries.md
  - docs/adr/0067-process-ownership-and-terminal-lifecycle.md
  - docs/adr/0069-unified-coding-action-risk-route.md
  - docs/adr/0073-mcp-catalog-binding-and-sandbox.md
  - docs/adr/0111-native-process-sandbox-backends.md
  - docs/adr/0113-sandboxed-command-approval-and-host-escalation.md
  - docs/adr/0204-selective-network-egress-leaves-main.md
  - docs/adr/0205-workspace-skills-stay-readable-inside-the-native-sandbox.md
related_tests:
  - tests/sandbox/test_capabilities.py
  - tests/sandbox/test_container.py
  - tests/sandbox/test_network.py
  - tests/sandbox/test_process_runtime.py
  - tests/sandbox/test_resource_admission.py
  - tests/mcp/test_container_resource_admission.py
  - tests/integration/test_container_sandbox.py
  - tests/integration/test_product_process_profile.py
  - tests/product_actions/test_process_action.py
  - tests/sandbox/test_native_policy.py
  - tests/sandbox/test_native_probe.py
  - tests/sandbox/test_bubblewrap.py
  - tests/sandbox/test_seatbelt.py
  - tests/product_actions/test_native_sandbox_action.py
supersedes: []
---

# Sandbox模块设计

## 当前增量：仓库Skill目录在沙箱内只读可见（ADR 0205）

- **现象：** 0.10.0b65及以前，工作区的`.harnessix`在沙箱内整体不可见。已提交的仓库Skill在沙箱内的`git status`里显示为已删除，模型据此告诉用户“Skill文件被删掉了”；Skill自带的脚本在沙箱内找不到，模型只能用`git show`取出内容或改用沙箱外命令。2026-12-06在0.10.0b64上做Skill三平台端到端测试时在Linux上发现。
- **修改：** [`NativeSandboxPolicy`](../../src/harnessix/sandbox/native_contracts.py)增加`read_only_visible_paths`，合同要求每一项位于某条拒读路径之内、里面没有别的拒读路径。[`build_native_sandbox_policy`](../../src/harnessix/sandbox/native_policy.py)填入`<工作区>/.harnessix/skills`（其中有受保护路径时不填）。bubblewrap对含有只读可见子目录的拒读目录改用`--tmpfs`、`--ro-bind`挂回子目录、`--remount-ro`三步（[`_directory_mask`](../../src/harnessix/sandbox/bubblewrap.py)），子目录不存在、是符号链接或不是目录时照旧整体遮盖；挂回子目录里的`.env*`照常用`/dev/null`遮盖。Seatbelt把拒读规则拆成写入、读内容、读属性三条（[`_visible_path_rules`](../../src/harnessix/sandbox/seatbelt.py)），例外写在拒绝规则的`require-not`条件里，没有追加放行规则。
- **结果：** 沙箱内能读取、运行仓库Skill的文件，不能修改；Skill目录里的`.env*`、`.harnessix`里的其他内容仍然读不到；整个`.harnessix`仍不可写。用户目录下的Skill不在范围内。
- **平台：** Linux与macOS；Windows没有原生沙箱。
- **测试：** `tests/sandbox/test_native_policy.py`、`test_bubblewrap.py`、`test_seatbelt.py`（macOS上用`sandbox-exec`编译生成的策略文本），`tests/product_actions/test_native_sandbox_action.py`（真实沙箱）。

## 当前增量：已遮盖目录之内的`.env*`不再单独遮盖

- **现象：** 工作区的`.harnessix`之下有`.env*`文件时（例如仓库Skill自带的`.env.example`，或`.harnessix/.env`），Linux沙箱内的每条命令都启动失败：`bwrap: Can't mkdir parents for …/.harnessix/…/.env: Read-only file system`。Agent只能改用沙箱外命令，每条都要审批，也没有沙箱保护。2026-12-06在0.10.0b64上做Skill端到端测试时发现，并以五组最小目录复现：`.env*`在`.harnessix`之下的三组全部失败，没有`.env`与`.env`在仓库根的两组正常。
- **根因：** [`bubblewrap_argv`](../../src/harnessix/sandbox/bubblewrap.py)先把拒读目录（工作区的`.harnessix`在其中）换成只读空目录，再为[`workspace_env_files`](../../src/harnessix/sandbox/bubblewrap.py)找到的每个`.env*`挂`/dev/null`。位于`.harnessix`之内的`.env*`的挂载点在只读空目录里不存在，bwrap建不出来。`denied_path_masks`对拒读路径早已按“外层遮盖已隐藏内层，内层不再单独遮盖”处理，`.env*`清单没有按同一规则处理。
- **修改：** `bubblewrap_argv`跳过位于`masks.directories`之内的`.env*`，不生成遮盖，也不计入参数项数。这些文件所在的目录已整体不可读，文件内容仍然读不到。
- **平台：** 只影响Linux的bubblewrap。macOS的Seatbelt用规则拒读，不建挂载点；Windows没有原生沙箱。
- **测试：** `tests/sandbox/test_bubblewrap.py`（参数翻译）与`tests/product_actions/test_native_sandbox_action.py`（在真实沙箱里运行命令）。

## 当前增量：工作区`.env*`的判定来自共用定义（ADR 0206）

- [`bubblewrap`](../../src/harnessix/sandbox/bubblewrap.py)找工作区`.env`、`.env.*`文件时改用`workspace.protected_name_contracts.is_env_file_name`，`native_policy.is_workspace_env_file`删除。判定不变（`.envrc`、`env`不遮盖），与读取工具同一份名称。
- 工作区拒读目录（`.harnessix`）与其中只读可见的仓库Skill目录（`.harnessix/skills`，ADR 0205）改为`protected_name_contracts`的`SANDBOX_DENIED_WORKSPACE_PATHS`、`SANDBOX_READ_ONLY_VISIBLE_WORKSPACE_PATHS`，[`native_policy`](../../src/harnessix/sandbox/native_policy.py)的`_DENIED_WORKSPACE_PATHS`、`_VISIBLE_WORKSPACE_PATHS`删除；取值与顺序不变，策略摘要不变。HOME下的拒读清单`_DENIED_HOME_PATHS`是另一类规则，不并入。

## 当前增量：选择性网络出口整条链移出主干（ADR 0204）

- **删除：** 出口网关（`egress.py`）、Docker内部网络证明（`network_isolation.py`）、Profile的SQLite存储（`store.py`）、
  `network.authorized_addresses`与`resolve_network_policy`里的DNS解析、`ContainerCommandBuilder.prepare`与
  `ContainerProcessRuntime.prepare/start/run`的`egress`参数和启动前的内部网络复核、
  `build_container_sandbox_profile`的`egress_gateway_digest`参数、`ManagedEgressBinding`合同及
  `spec/managed-egress-binding-v1.schema.json`，连同专属测试。产品从未接入这条链：容器只使用
  `NetworkPolicy(mode="none")`，原生沙箱只声明`none`或`full`，用户配置里`none`以外的网络模式被校验拒绝。
- **保留：** `NetworkMode`的四个取值，`NetworkPolicy`、`NetworkDestination`、`NetworkResolution`、
  `NetworkPolicySnapshot`的字段与校验器，`ContainerSandboxProfile.egress_gateway_digest`（恒为None），以及环境预设
  不得使用代理变量名的规则。这些字段的值计入现有`none`与`full`快照和Profile的摘要，或者属于现行配置校验；
  删改它们会改变摘要或校验结果，留给单独的决定。
- **`limited`与`restricted`现在的行为：** 三处都失败关闭。`resolve_network_policy`不冻结它们
  （`network_policy_unenforceable`）；`build_container_sandbox_profile`构造不出它们的Profile
  （`sandbox_profile_invalid`）；手工构造的Profile到`ContainerCommandBuilder.prepare`被拒绝
  （`network_policy_unenforceable`）。
- **不变：** `none`与`full`的快照摘要、Profile摘要、容器argv和错误码逐字节不变，由
  [`test_network.py`](../../tests/sandbox/test_network.py)与[`test_container.py`](../../tests/sandbox/test_container.py)
  里写死摘要的用例守住。
- 被删代码保留在标签`archive/parked-features-b62`与提交`5cf9c459`里。决策、保留项与恢复方式见
  [ADR 0204](../adr/0204-selective-network-egress-leaves-main.md)，变更设计见[选择性网络出口移出主干](../changes/refactor-remove-selective-network-egress.md)。

## 当前增量：删除第一版宿主沙箱探测`HostSandboxProbe`（Beta删除兼容代码）

- `capabilities.HostSandboxProbe`、`probe_host_sandbox`及其Seatbelt/bubblewrap预检（`_BackendPreflight`等）已于2026-11-30删除，
  同时删除`spec/host-sandbox-probe-v1.schema.json`与对应测试。它被`native_contracts.HostSandboxProbeV2`
  （[`native_probe.py`](../../src/harnessix/sandbox/native_probe.py)）取代后，产品不再读写它，只剩生成器与测试引用。
- 变更设计见[Beta删除兼容代码（第一批）](../changes/beta-compat-removal-batch-q.md)。

## 当前增量：bubblewrap在仓库子目录工作区里遮盖`.env*`（0.10.0b64）

- **现象：** 工作区是Git仓库的子目录时（monorepo里的一个服务），[`bubblewrap.workspace_env_files`](../../src/harnessix/sandbox/bubblewrap.py)只找到已跟踪的`.env*`。`git status --porcelain`的路径总是相对仓库根，代码却拼在工作区下，未跟踪与被忽略的`.env*`都落到不存在的路径而被丢弃；Git命令本身成功，也不会改用目录遍历。`.env`通常被忽略，因此这是常见情形：Linux沙箱里的命令可以读到这些文件，内容随工具结果进入模型服务商。由重构会话补注释时读代码发现，2026-11-30在0.10.0b63的代码上复现（子目录工作区找到0个，目录遍历找到2个）。
- **修改：** 先用`git rev-parse --show-prefix`取工作区在仓库中的前缀；`status`加`-- .`只列工作区之内的条目，去掉前缀后再拼到工作区下。`ls-files`的路径本来就相对工作区，不变。工作区本身被外层仓库忽略时（`git check-ignore -q .`），Git把其下每个子目录都当作整体被忽略的目录、不再深入，改用有界目录遍历；无法判定时同样改用遍历。工作区就是仓库根时，清单与此前相同。
- **平台：** 只影响Linux的bubblewrap。macOS的Seatbelt用不锚定路径的正则拒读所有`.env*`，不经过这份清单；Windows没有原生沙箱。

## 当前增量：Seatbelt放行macOS用户临时目录的写入（ADR 0111第2版，Beta Issue #44）

- [`native_policy.darwin_user_temp_dir`](../../src/harnessix/sandbox/native_policy.py)经`confstr(_CS_DARWIN_USER_TEMP_DIR)`取系统给当前用户的临时目录（`/var/folders/…/T`，解析符号链接后），取不到时为`None`。macOS自带`mktemp`不读`TMPDIR`，总在这里建临时文件，Maven Wrapper的`mktemp -d`因此在沙箱里失败。
- 产品配置把它作为Seatbelt的额外可写目录（见Product Config模块）；策略文本不变，路径照旧只经`-D`参数传入。bubblewrap不变。

## 当前增量：Windows沙箱外命令不继承`PROGRAMFILES(X86)`（0.10.0b13）

- [`native_policy`](../../src/harnessix/sandbox/native_policy.py)的继承白名单去掉`PROGRAMFILES(X86)`：执行计划的环境变量名合同不允许括号，继承它会使Windows上每条沙箱外命令在启动前被拒绝（2026-11-11实机）。白名单内其余变量都符合合同，由`tests/execution/test_plans.py`在所有平台核对。POSIX不受影响。详见[进程模块设计](processes.md)。

## 当前增量：原生进程沙箱合同与探测（ADR 0111 第 1 步）

- 新增 [`native_contracts.py`](../../src/harnessix/sandbox/native_contracts.py)：
  - `harnessix.host-sandbox-probe/v2`：可用性、身份、原因码与保证清单；v1 不变。
  - `harnessix.native-sandbox-policy/v1`：一个工作区、一个后端的可写目录、`.git` 只读覆盖、拒读路径、`.env*` 开关与 Seatbelt 拦截端口。
- 新增 [`native_policy.py`](../../src/harnessix/sandbox/native_policy.py)：
  - 从本机事实确定性推导策略，可写目录与拒读路径冲突时失败关闭；
  - 识别 worktree 与子模块的 Git 目录；
  - 解析本机回环代理端口；
  - 生成沙箱内与沙箱外命令的环境变量白名单。
- 新增 [`native_probe.py`](../../src/harnessix/sandbox/native_probe.py)：
  - 只查固定路径的 `sandbox-exec`、`bwrap`；
  - 识别 Seatbelt 嵌套；
  - 区分 bubblewrap 命名空间被拒与其他预检失败。
- 新增 [`bubblewrap.py`](../../src/harnessix/sandbox/bubblewrap.py)（第 2 步）：
  - 按固定挂载顺序把策略翻译成 `bwrap` 参数：只读根 → 新 `/dev`、`/proc` → 私有 `/tmp`、`/run` → 可写目录 → `.git` 只读 → 拒读遮盖；
  - 只读工作区模式下显式只读挂载工作区，工作区位于`/tmp`、`/run`等被私有挂载覆盖的位置时仍能看到真实内容；
  - 只遮盖实际存在的拒读路径，符号链接按真实目标遮盖；拒读目录嵌套时只遮盖最外层（如 `~/.harnessix` 与其下的默认状态目录），否则 `bwrap` 要在只读空目录里创建内层挂载点而启动失败；
  - 用 `git ls-files` 与 `git status --ignored=matching` 查找工作区 `.env` 文件，非 Git 工作区有界遍历；
  - 超出 `ProcessSpec` 的 128 项参数上限时失败关闭。
- 新增 [`seatbelt.py`](../../src/harnessix/sandbox/seatbelt.py)（第 3 步）：
  - 生成 Seatbelt 策略文本，路径一律经 `-D` 参数传入；
  - 默认拒绝，整机可读并由拒读清单覆盖，写入只限可写目录，`.git` 只读；
  - `.env` 规则只对普通文件生效；
  - 放行宿主回环，但拒绝已配置的代理端口；
  - Mach 服务只放行最小清单；
  - SBPL 以最后一条匹配的规则为准（macOS 27 实测），所以全部放行规则在前、全部拒绝规则在后，单元测试守住这一顺序；
  - 2026-11-07 已在用户普通终端通过真实 Seatbelt 端到端 5 项验收。
- 尚未落地：零配置装配与审批策略。进度见[原生进程沙箱变更设计](../changes/native-process-sandbox.md)。

## 1. 模块摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/sandbox`](../../src/harnessix/sandbox/) |
| 当前职责 | 定义强Container、网络策略、能力探测和执行绑定合同；将已批准Execution Plan物化为固定Docker/Podman兼容argv；提供Container Process监督适配 |
| 非职责 | 不负责Agent决策、Tool Policy、审批签发、Workspace锁、Secret来源、通用Process底层实现、镜像构建/签名、Container Daemon运维或云端远程执行；产品装配由`product_config`拥有 |
| 上游调用者 | 默认产品固定Process Profile、Execution Plan构建方、显式可信Action、MCP Container Target和测试/宿主集成 |
| 下游依赖 | `execution`合同、`workspace`快照、`secrets`短生命周期环境、`processes` Supervisor、Docker/Podman兼容CLI |
| 持久化 | 本包不保存任何数据；Profile由调用方在内存中构造，Execution Plan只以摘要引用它，Plan和Process Lease由其他模块保存 |
| 平台 | 合同与确定性测试覆盖POSIX/Windows；真实Container隔离只在Linux Docker CI验证；Windows/macOS真实强隔离尚未形成发布证据 |
| 代码版本 | 已验收基线`e5b7a8a4072dcb0ed4992ea94e2e0a8420f24a58` |
| 当前完成度 | 固定Profile、无网络、只读Workspace的`container_strong`路径已接入默认产品；e5允许CLI外部配置并以无状态Doctor/启动Owner重复证明能力，已通过七任务CI验收；Host Sandbox Adapter和其他调用方仍是显式组合能力；选择性网络出口已移出主干（ADR 0204） |

本文描述Sandbox包当前实现。不可变执行计划和批准指纹以
[Execution Plan模块设计](execution.md)为事实源；底层Process Owner、Lease、输出和终止语义以
[Process Runtime模块设计](processes.md)为事实源；跨模块高风险路由以
[0.7可信执行设计](../m07-trusted-execution-and-delivery.md)为聚合入口。本文只展开Sandbox自身合同、
物化、网络与Container身份边界。

## 2. 需求背景

审批只能回答“某个确定请求是否获准”，不能限制获准进程实际可访问的宿主文件、网络、进程和凭据。
工作目录也不是安全边界：进程可以使用绝对路径、符号链接、子进程、网络套接字或宿主环境访问计划外
资源。生产Coding Agent执行用户仓库命令和第三方MCP Server时，需要把以下事实从文本约定升级为可
验证执行边界：

1. 哪个Sandbox后端和版本已经通过能力探测；
2. 固定镜像、Workspace挂载模式、身份和资源上限；
3. 网络完全禁用或完全开放的精确语义；选择性出口及其DNS固定的实现已移出主干（ADR 0204），请求选择性网络时
   失败关闭；
4. Secret只在Spawn边界注入且不进入argv、计划或对象表示；
5. Container CLI进程与Daemon中工作负载之间的生命周期差异；
6. 取消、超时、宿主崩溃后如何证明Container不存在；
7. 后端不可用或证据漂移时必须失败关闭，不能静默回退Host执行。

Sandbox模块通过“严格合同 → 能力证据 → Execution Plan绑定 → 启动前复核 → 固定argv → 监督与清理”
缩小执行面。它不宣称抵御受信宿主、Container Daemon或内核失陷，也不把当前库能力外推为默认产品已
启用。

## 3. 设计目标、非目标与关键术语

### 3.1 当前设计目标

1. 所有Sandbox、网络、Profile、Command和Execution对象严格、冻结、自摘要且版本化；
2. 强Container只使用固定SHA-256镜像、数字非Root身份、只读根、最小Capability和明确资源上限；
3. Container启动前复核Plan Approval、能力、Profile、Command、Workspace、环境、Secret和网络绑定；
4. Secret值不进入固定argv、Execution Plan、Profile或Dataclass `repr`；
5. `none`网络模式落实为`--network none`，`full`落实为`--network bridge`；`limited`与`restricted`没有可执行后端，
   一律失败关闭，不退化成`full`或`none`；
6. Container执行绑定Process ID、Execution Digest、Container Name和双标签；
7. 正常、取消和启动失败路径均尝试按身份清理并再次证明Container不存在；
8. 后端二进制、Daemon、Owner能力或计划事实变化时失败关闭；
9. Linux CI以真实固定摘要镜像验证关键隔离参数，而不仅检查argv文本。

`none`的真实验收检查回环接口已启用、所有非回环接口均未设置`IFF_UP`，且IPv4路由、
IPv6地址及路由不指向非回环接口；仍同时检查非Root、零有效Capability、只读边界和实际资源限额。
Linux加载隧道驱动后可能在新命名空间中注册DOWN的默认隧道接口，`bonding_masters`也不是接口目录；
因此不使用`ls /sys/class/net`必须等于`lo`的目录名单假设。真实桥接容器必须被同一检查以
退出码41拒绝，且不产生任何外部网络请求。此处是验收断言修正，不改变生产`--network none`、
Profile或审批合同，也不将显式Engine宿主验证外推为Docker Desktop默认入口通过。

### 3.2 明确非目标

- 不实现Container Engine、镜像仓库、镜像构建、签名验证、SBOM或漏洞扫描；
- 不抵御宿主Root、恶意Container Daemon、内核漏洞或硬件侧信道；
- 不实现Kubernetes、远程Sandbox Pool、微虚拟机或多租户云调度；
- 不通过命令文本推断文件/网络副作用；
- 不把`host_guarded`称为OS强隔离；
- 不提供可执行的Seatbelt/Bubblewrap Host Adapter，当前只有能力探测；
- 不提供选择性网络出口（`limited`、`restricted`）：出口网关、内部网络证明与DNS固定已移出主干（ADR 0204）；
- 不提供默认产品配置、自动后端选择或全局Sandbox Service；
- 不拥有Workspace Snapshot、Execution Approval、Secret Store或Process Lease的数据表；
- 不保证当前Windows/macOS已通过真实Container强隔离与发行验收。

### 3.3 关键术语

| 术语 | 定义 |
|---|---|
| `host_guarded` | 依靠Permission、Approval、最小环境和Process Owner，不提供文件/网络强隔离 |
| `host_sandboxed` | 由Seatbelt或Bubblewrap等Host机制执行的强于Guarded边界；当前仅探测，无执行适配 |
| `container_strong` | 由固定镜像、Namespace/挂载、身份、Capability、资源与网络策略共同落实的Container边界 |
| Requested Capability | Execution Plan要求的Sandbox等级、网络模式和进程能力 |
| Effective Evidence | 运行前探测并摘要的实际后端、版本、可执行文件身份和安全事实 |
| Profile | 镜像、Workspace模式、资源和网络快照组成的不可变Sandbox配置；保留字段`egress_gateway_digest`恒为None |
| Command | 内层工作负载argv与Profile Digest组成的不可变命令 |
| Container Execution | Command、Process Spec与Owner Capability Digest的不可变组合 |

## 4. 当前能力边界

| 能力 | 当前状态 | 默认产品状态 | 证据边界 |
|---|---|---|---|
| 严格Sandbox/Network合同 | 已实现 | 可被显式宿主复用 | Pydantic合同和Schema |
| Docker/Podman引擎探测 | 已实现，强能力准入必须包含资源机制 | 显式固定Process Profile的Doctor与启动装配复用 | 确定性测试；Linux真实Docker集成 |
| Seatbelt/Bubblewrap探测 | 已实现 | 未装配 | 只证明预检结果，不提供命令执行器 |
| Container固定argv | 已实现，返回前实时复核资源 | 验真固定Process Profile使用 | 单元测试和Linux真实Container |
| Container Process Runtime | 已实现 | 固定Process Profile的统一Action使用 | POSIX确定性监督测试；无Windows真实Container运行 |
| MCP Container Stdio | 可显式构造 | 默认Server没有自动配置入口 | Linux真实MCP Container集成测试 |
| 网络策略快照 | 只冻结`none`与`full` | 固定Process Profile使用`none` | 确定性测试，摘要写死 |
| 选择性网络出口（`limited`/`restricted`） | 已移出主干（ADR 0204），请求时失败关闭 | 不提供 | 三处拒绝路径的确定性测试 |
| 三平台强隔离发行 | 未完成 | 不可宣称支持 | 0.9.5发布门禁 |

生产调用方包含[`mcp/runtime.py`](../../src/harnessix/mcp/runtime.py)的显式Container Target与
[`product_actions/process_profile.py`](../../src/harnessix/product_actions/process_profile.py)的固定Process Profile。
后者在Doctor及正式启动装配中探测引擎、镜像和资源，只广告可验证的Tool；没有配置Profile时不自动创建
通用Shell或容器能力。
`sandbox/__init__.py`不导出公共类型，调用方通过具体子模块导入。

## 5. 模块上下文与信任边界

```mermaid
flowchart LR
    Intent[Tool或MCP执行意图] --> Plan[Execution Plan v2]
    Approval[Policy与Approval] --> Plan
    Workspace[Workspace Snapshot] --> Plan
    Probe[Capability Probe] --> Plan
    Plan --> Sandbox[Sandbox模块]
    Secret[Resolved Secret Scope] --> Sandbox
    Sandbox --> CLI[固定Container CLI argv]
    CLI --> Supervisor[Process Supervisor]
    Supervisor --> Engine[Docker或Podman Daemon]
    Engine --> Workload[固定镜像工作负载]
    Workload --> WorkspaceMount[(Workspace Mount)]
```

**图示说明：** Sandbox消费已经冻结的Plan、Profile和短生命周期Secret Scope，只生成或启动受控
Container命令。Process Supervisor拥有宿主进程树与Lease，Container Engine拥有Namespace、资源与
网络模式的强制。任何一个依赖证据不匹配都阻止启动。

**源码映射：** Execution Plan位于[`execution`](../../src/harnessix/execution/)；Sandbox主物化位于
[`container.py`](../../src/harnessix/sandbox/container.py)；Process接线位于
[`process_runtime.py`](../../src/harnessix/sandbox/process_runtime.py)；网络策略快照位于
[`network.py`](../../src/harnessix/sandbox/network.py)。

### 5.1 受信组件

- Harnessix宿主进程与其内存中的Plan、Profile、Secret Provider和Policy结果；
- 固定绝对路径的Container CLI及被探测的Daemon；
- Process Supervisor与Workspace Snapshot实现；
- 数据库目录和操作系统权限；
- 镜像摘要指向内容的供应链真实性，目前仍需外部审查。

### 5.2 不可信输入和工作负载

- 模型或扩展提交的Command argv与Tool参数；
- 用户仓库内容和其中启动的子进程；
- MCP Server代码及其Tool实现；
- Container Inspect输出在严格解析和证明前不可信；
- stdout/stderr及任何可能包含Secret的输出。

### 5.3 禁止边界

1. 未批准Plan不能直接调用Builder生成启动命令；
2. Builder不可在Container不可用时返回Host命令；
3. Workload不得获得Docker Socket、Session DB、Action DB或Secret Store；
4. 选择性网络（`limited`、`restricted`）不得退化成`full`的普通Bridge或`none`，只能拒绝；
5. Container CLI退出不等于Daemon中Container一定消失；
6. Capability Probe成功不等于默认产品已经采用该后端；
7. Profile Digest不是签名，也不证明镜像供应链可信；
8. `host_sandboxed`探测结果不得被当作当前可执行后端。

## 6. 包结构与源码阅读顺序

| 顺序 | 文件 | 关键符号 | 阅读目的 |
|---:|---|---|---|
| 1 | [`contracts.py`](../../src/harnessix/sandbox/contracts.py) | `SandboxContract`、Network/Profile/Command/Execution模型 | 理解严格字段、版本、自摘要和跨字段不变量 |
| 2 | [`planner.py`](../../src/harnessix/sandbox/planner.py) | `build_container_*` | 理解如何从受信输入构建自摘要对象并归一错误 |
| 3 | [`capabilities.py`](../../src/harnessix/sandbox/capabilities.py) | `ContainerEngineProbe`、Probe函数 | 理解Requested与Effective Evidence |
| 4 | [`network.py`](../../src/harnessix/sandbox/network.py) | `resolve_network_policy` | 理解哪些网络策略可以冻结成快照，哪些被拒绝 |
| 5 | [`container.py`](../../src/harnessix/sandbox/container.py) | `ContainerCommandBuilder`、`PreparedContainerLaunch` | 理解执行前复核、固定argv和Container身份清理 |
| 6 | [`process_runtime.py`](../../src/harnessix/sandbox/process_runtime.py) | `ContainerProcessRuntime`、`SupervisedContainerProcess` | 理解Process Owner、取消、等待和清理组合 |
| 7 | [`mcp/runtime.py`](../../src/harnessix/mcp/runtime.py) | `McpContainerStdioTarget` | 理解当前唯一包外生产消费点及其不同生命周期 |
| 8 | [`tests/sandbox`](../../tests/sandbox/) | 确定性测试 | 对照所有拒绝和恢复路径 |
| 9 | [`test_container_sandbox.py`](../../tests/integration/test_container_sandbox.py) | 两个真实Container测试 | 明确Linux Docker真实证据和平台限制 |

## 7. 组件结构与数据流

```mermaid
flowchart TD
    Contracts[contracts.py<br/>严格版本化合同]
    Planner[planner.py<br/>摘要构建]
    Probe[capabilities.py<br/>后端证据]
    Network[network.py<br/>策略快照]
    Builder[container.py<br/>启动物化与清理]
    Runtime[process_runtime.py<br/>Process监督适配]

    Probe --> Planner
    Network --> Planner
    Contracts --> Planner
    Planner --> Builder
    Builder --> Runtime
```

**图示说明：** 合同、Planner与网络策略快照不执行I/O；Probe、Container CLI和Process Supervisor是I/O边界。
Profile由宿主在内存中构造后直接传给Builder。

**源码映射：** 箭头表示数据/调用依赖，不表示所有组件由一个Service自动装配。当前没有
`SandboxService`或统一Factory。

## 8. 严格合同与摘要体系

### 8.1 公共合同基类

`SandboxContract`继承Domain `ContractModel`并强化为：

- `extra="forbid"`：拒绝未知字段；
- `frozen=True`：正常属性赋值不可变；
- `strict=True`：禁止宽松类型转换；
- `allow_inf_nan=False`：数值字段拒绝非有限值。

对象摘要复用`execution.canonical_digest`：将排除Digest字段后的JSON对象按Key排序、紧凑UTF-8编码并
计算SHA-256。Digest提供稳定变化检测，不提供密钥认证、签名或抗数据库管理员篡改证明。

### 8.2 版本化对象

| 合同 | Spec Version | 核心绑定 | 自摘要 |
|---|---|---|---|
| `NetworkPolicy` | `harnessix.network-policy/v1` | Mode、目标、私网开关、TTL | 由Snapshot间接绑定 |
| `NetworkPolicySnapshot` | `harnessix.network-policy-snapshot/v1` | Policy和完整DNS Resolution | 是 |
| `ContainerSandboxProfile` | `harnessix.container-sandbox-profile/v1` | 镜像、挂载、用户、Limits、Network、保留的Gateway Digest字段 | 是 |
| `ContainerCommandSpec` | `harnessix.container-command/v1` | argv和Profile Digest | 是 |
| `ContainerExecutionSpec` | `harnessix.container-execution/v1` | Command、Process Spec、Owner Capability | 是 |
| `ContainerEngineProbe` | `harnessix.container-engine-probe/v1` | 平台、Engine、版本、二进制身份、Rootless | 是 |

所有上述Schema由[`scripts/generate_specs.py`](../../scripts/generate_specs.py)生成到
[`spec`](../../spec/)目录。当前`make check`不运行Schema重生成差异检查，Sandbox Schema也没有专用Golden
测试；重大合同变更必须显式运行生成器并审计Diff。

### 8.3 `model_copy`与受信对象边界

Pydantic冻结模型阻止普通赋值，但Python调用者仍可通过`model_copy(update=...)`构造未重新执行全部
Validator的对象。Builder会复核关键Plan/Profile/Command字段，却不统一把每个输入序列化后重新验证，
也不显式重算Plan/Profile/Command所有Digest。正常Store读取和Planner构建会验证合同；不可信插件不得
直接获得Python对象构造能力，跨进程输入应始终走严格JSON Validation。

## 9. Sandbox等级与后端支持

### 9.1 等级矩阵

| 等级 | 合同含义 | 当前实现 | 当前不能宣称 |
|---|---|---|---|
| `host_guarded` | Host执行加Permission/Approval/Process Owner | Execution/Process模块可表达；Sandbox包不物化Host命令 | 文件、网络或同UID强隔离 |
| `host_sandboxed` | Seatbelt/Bubblewrap等Host OS机制 | `native_probe`产出`HostSandboxProbeV2`，原生沙箱后端见ADR 0111 | 已有可执行Adapter、完整策略或Windows Native Strong |
| `container_strong` | 固定Container配置和网络策略 | Docker/Podman兼容CLI Builder与Process Runtime已实现 | 抵御Daemon/内核、三平台发布完成或所有Tool默认接线 |

### 9.2 失败关闭

Builder只接受`plan.sandbox.level == "container_strong"`，并要求Backend、Backend Version、Capability
Evidence、Profile Digest和Network Mode全部匹配。代码中没有Host Fallback分支。若要降级安全等级，
调用方必须重新生成Execution Intent、Plan、Policy/Approval和Capability Evidence；复用旧批准会因
Fingerprint变化而失败。

## 10. Capability Probe

### 10.1 Container Engine探测时序

```mermaid
sequenceDiagram
    participant H as 受信宿主
    participant P as probe_container_engine
    participant F as Engine可执行文件
    participant D as Container Daemon
    H->>P: 绝对路径与engine kind
    P->>F: resolve/stat/可执行性/身份摘要
    P->>D: version --format（15秒）
    D-->>P: Client|Server版本
    P->>D: info --format（15秒）
    D-->>P: Security Options或Rootless
    P->>D: info固定资源字段（15秒）
    D-->>P: Docker四布尔或Podman v2控制器
    P->>P: 校验返回码、格式、输出上限并计算Digest
    P-->>H: ContainerEngineProbe
```

**图示说明：** Docker解析Security Options列表并检查是否含`rootless`；Podman解析严格`true/false`。
Rootless是证据字段，不是`container_strong`的强制前置条件。任何启动、超时、非零、版本格式、安全信息或
输出上限异常为`sandbox_unavailable`，不自动重试。资源查询只读取Docker的MemoryLimit、CPUCfsPeriod、
CPUCfsQuota、PidsLimit，四项必须严格true；Podman只读取CgroupVersion及Controllers，必须为v2且包含
cpu/memory/pids。资源能力缺失、超时、非零或无效响应为`sandbox_resources_unavailable`。
原v1 Probe字段与Digest不变，独立解析旧Probe不提供实时资源准入；Builder每次准备都会重新验证。

**源码映射：** [`capabilities.py`](../../src/harnessix/sandbox/capabilities.py)的
`probe_container_engine`、`executable_identity_digest`和`ContainerEngineProbe`；测试见
`test_container_probe_uses_daemon_and_security_capability_evidence`、
`test_container_probe_rejects_unparseable_security_evidence`和
`test_container_probe_timeout_fails_closed_without_retry`。

### 10.2 可执行文件身份

身份摘要包含Device、Inode、Size、mtime、ctime和Mode。Builder初始化时保存更直接的同组Tuple，
每次Prepare和Container控制命令前后复核。它能检测多数路径替换，但不是原子`open + fexecve`：最后一次
Stat与Process Supervisor实际Spawn之间仍存在TOCTOU窗口；Windows文件身份语义也尚无真实验收。

### 10.3 Host Sandbox探测

- macOS固定检查`/usr/bin/sandbox-exec`，运行允许Process的Deny-Default最小Profile和`/usr/bin/true`；
- 其他POSIX平台从`PATH`寻找第一个可执行`bwrap`，以只读根、独立Dev/Proc和`--unshare-net`运行
  `/bin/true`；
- Windows只返回`guarded_available=True`和`native_strong_unavailable`；
- Backend只有在预检返回0且可执行身份可计算时才标记可用；
- 探测对象记录Reason Code和Digest。

该预检只证明固定最小命令在探测时可运行，不验证项目所需的完整Filesystem Policy、Egress、资源限制和
逃逸负例。更重要的是，当前没有把Probe转成Seatbelt/Bubblewrap执行argv的生产类。

### 10.4 Probe资源边界

真实`subprocess.run(capture_output=True)`在进程返回后才检查4 KiB/16 KiB输出长度；恶意或失控Daemon CLI
仍可在15秒内产生大输出并占用内存。当前也没有全局Probe并发限制、缓存TTL或自动重新探测策略。Product
Config未装配Probe，宿主必须自行决定启动时机和证据生命周期。

## 11. Network Policy与快照

### 11.1 目标合同

| 字段 | 约束 | 安全意义 |
|---|---|---|
| `kind=domain` | 必须为规范小写IDNA ASCII、至少两段、无尾点、非IP、无通配符 | 避免大小写、尾点、Wildcard和IP伪装 |
| Domain Protocol | 只能`https` | 域名规则不接受明文协议 |
| `kind=cidr` | `ip_network(strict=True)`规范网络 | IP/TCP场景显式授权网段，不冒充域名 |
| `ports` | 1～65535、唯一、升序、最多32项 | 精确限制目标端口 |
| `destinations` | 唯一、规范排序、最多64项 | Digest与比较稳定 |
| `mode=none/full` | 不允许Destinations | 避免模式和规则矛盾 |
| `mode=limited/restricted` | 至少一个Destination | 选择性策略不能为空壳 |
| `allow_private_addresses` | 仅`restricted`可为True | Limited默认拒绝Loopback/私网/保留地址 |
| `resolution_ttl_seconds` | 1～300，默认60 | 限制批准DNS快照生命周期 |

`limited`、`restricted`以及只在这两种模式下取值的`destinations`、`allow_private_addresses`、
`resolution_ttl_seconds`和`NetworkResolution`是保留的合同形状：合同仍按上表校验它们的写法，但没有任何后端
执行它们（ADR 0204）。保留的原因是这些字段的值（`none`与`full`下是空或默认值）计入快照摘要，
快照摘要又计入Profile摘要和已批准的Execution Plan。

### 11.2 冻结快照

`resolve_network_policy(policy)`把`none`或`full`策略冻结成`NetworkPolicySnapshot`。这两种策略没有目标，
快照的`resolutions`为空，摘要只由策略内容决定：同一份策略每次得到同一份快照，不读时钟，也不访问DNS。
策略是`limited`或`restricted`时抛出`network_policy_unenforceable`，不产生快照。

**源码映射：** [`network.py`](../../src/harnessix/sandbox/network.py)的`resolve_network_policy`；合同位于
[`contracts.py`](../../src/harnessix/sandbox/contracts.py)的`NetworkDestination`、`NetworkPolicy`、
`NetworkResolution`和`NetworkPolicySnapshot`；测试见[`test_network.py`](../../tests/sandbox/test_network.py)。

### 11.3～11.4 授权规则与时间边界（ADR 0204删除）

`authorized_addresses`（按快照为一次连接授权并返回冻结地址）、系统DNS解析`system_resolver`以及
`resolve_network_policy`的`resolver`、`now`参数随选择性网络出口一起删除。

## 12. Managed Egress Gateway（ADR 0204删除）

`ManagedEgressGateway`（HTTP CONNECT代理：按快照授权目标、连接冻结地址、在转发前核对TLS SNI、按空闲时间与
字节数限额中继）没有接入产品，已随`egress.py`删除。当时的设计见[ADR 0204](../adr/0204-selective-network-egress-leaves-main.md)
列出的归档位置。

## 13. Internal Network证明（ADR 0204删除）

`attest_internal_network`（核对`docker network inspect`结果：Internal Bridge、策略与网关标签、唯一成员是出口
网关）与`ContainerCommandBuilder`启动前的即时复核没有接入产品，已随`network_isolation.py`和
`ManagedEgressBinding`合同删除。

## 14. Profile、Command与Execution规划

### 14.1 Profile

`ContainerSandboxProfile`绑定：

- 镜像字符串必须以`sha256:<64 lowercase hex>`结尾，可使用裸Digest或`name@digest`；
- Workspace Mount只能`read_only`或`read_write`；
- 默认UID:GID为`65532:65532`且必须是非零数字；
- CPU、Memory、PID、Tmpfs使用严格上下限；
- Network必须是完整自摘要Snapshot；
- `limited/restricted`必须携带Egress Gateway Digest，`none/full`必须不携带；`build_container_sandbox_profile`恒写None，
  所以只能构造`none/full`的Profile，None仍计入Profile Digest；
- Profile Digest覆盖全部字段。

固定Digest防止运行时拉取同Tag新内容，但当前不验证镜像签名、来源Registry、Manifest Platform、SBOM、
漏洞状态或本地Daemon中该Digest内容的供应链授权。`--pull never`只保证运行时不自动下载。

### 14.2 Command

`ContainerCommandSpec`包含1～128个argv元素，总UTF-8加终止符不超过64 KiB；每项非空、无NUL，并绑定
Profile Digest和自身Digest。它支持显式`/bin/sh -c <source>`作为argv，但Shell选择必须已经存在于不可变
Command和Execution Intent中，Builder不会拼接字符串。

### 14.3 Execution

`ContainerExecutionSpec`把Command、Process Spec和Owner Capability Digest冻结为一个Digest，并要求：

- Process Invocation必须为`argv`；
- Process argv必须与Command argv完全相同；
- Terminal必须为`pipe`，当前Container路径不支持PTY；
- Process ID、Lifecycle、Timeout、stdin和输入/输出预算由Process Spec承载；
- Owner Digest必须在`ContainerProcessRuntime.prepare`时等于当前Supervisor Capability。

### 14.4 规划数据流

```mermaid
flowchart LR
    NetPolicy[NetworkPolicy] --> NetSnapshot[NetworkPolicySnapshot]
    NetSnapshot --> Profile[ContainerSandboxProfile]
    EngineProbe[ContainerEngineProbe] --> Capability[ExecutionCapabilityEvidence v2]
    Profile --> SandboxBinding[SandboxBinding v2]
    CommandArgv[内层argv] --> Command[ContainerCommandSpec]
    Profile --> Command
    Command --> Execution[ContainerExecutionSpec]
    Process[ProcessSpec] --> Execution
    Owner[Process Capability] --> Execution
    Capability --> Plan[ExecutionPlan v2]
    SandboxBinding --> Plan
    Execution --> Intent[ExecutionIntent.arguments]
    Intent --> Plan
    Plan --> Approval[Approval Checkpoint]
```

**图示说明：** Intent Arguments必须完整等于Command或Execution JSON；Plan Fingerprint继续覆盖Workspace、
环境摘要、Secret版本、Policy和Capabilities。Approval只绑定Plan Fingerprint，不能跨Profile、命令、网络
或Owner复用。

**源码映射：** Sandbox Planner位于[`planner.py`](../../src/harnessix/sandbox/planner.py)；Execution Plan
构建与核验位于[`execution/planner.py`](../../src/harnessix/execution/planner.py)。

## 15. ContainerCommandBuilder执行前复核

### 15.1 Prepare时序

```mermaid
sequenceDiagram
    participant C as 调用方
    participant B as ContainerCommandBuilder
    participant W as Workspace
    participant E as Engine资源查询
    C->>B: Plan/Approval/Profile/Command/Intent/Env/Secret
    B->>B: 复核Engine文件身份
    B->>B: execution_is_approved
    B->>B: 匹配Backend/Version/Capability/Profile/Network/Intent
    B->>B: 校验环境并匹配Plan摘要
    B->>B: 匹配Secret名称/版本/目标
    B->>W: verify_workspace_snapshot
    W-->>B: 当前Workspace与计划一致
    B->>B: 根Permission与挂载模式一致
    B->>B: 物化network参数，选择性模式在此拒绝
    B->>E: 固定资源字段并复核CLI身份
    E-->>B: 必需资源能力全部可用
    B-->>C: PreparedContainerLaunch
```

**图示说明：** 任一批准、后端、环境、Secret、Workspace、Permission、Network或资源能力事实变化均在Spawn前拒绝。
通用调用默认以Command合同作为Plan Intent；固定Product Process可另传只含`profile/selectors`的
`intent_arguments`，使模型公共意图与宿主派生的Container/Process合同分离，但两者仍必须分别与同一Plan精确匹配。
`external_roots`即使能由Workspace Snapshot表达，Container后端当前也明确拒绝，因为尚无外部根挂载合同。

**源码映射：** [`container.py`](../../src/harnessix/sandbox/container.py)的
`ContainerCommandBuilder.prepare`与`_build_network_arguments`；
`_ContainerEngineAccess`集中拥有CLI身份、`verify_resource_limits`及原有有界控制IO。

### 15.2 Environment与Secret

普通Environment最多128项、总计64 KiB，Key/Value必须是字符串、无NUL且Key不含`=`。重新调用
`bind_environment`后必须与Plan中Value Digest完全相等。Secret只比较`target/name/version`，值来自
`ResolvedSecretEnvironment`短生命周期对象；Windows Target按Casefold比较。

Builder不写入任何代理变量。Profile的环境预设仍不得使用`HTTP_PROXY`、`HTTPS_PROXY`、`NO_PROXY`、`ALL_PROXY`、
`FTP_PROXY`这五个名字：这条合同校验规则原先为出口代理保留，出口代理移除后规则不变，已有配置的校验结果
因此不变。Prepared对象：

- `argv`只含`--env NAME`，不含Value；
- `base_environment`通过`MappingProxyType`冻结且Dataclass `repr=False`；
- `secrets`字段`repr=False`；
- `materialize_environment`只在Secret Scope未关闭时返回合并副本；
- `redaction_values`把原始Bytes交给Process输出脱敏；
- Python字符串和子进程Environment副本仍不能保证物理内存彻底擦除。

### 15.3 Workspace与Permission

Builder调用`verify_workspace_snapshot`，要求Workspace绝对路径并拒绝当前外部根。Profile只读/读写挂载
必须在Snapshot资源中存在`location=workspace,path=.,kind=directory`且Access分别为Read/Write。这里只
验证计划快照和根Permission；Container Mount是最终强制边界，Workspace Lease与提交期CAS仍由其他模块
负责。

## 16. 固定Container argv

### 16.1 固定参数

Builder按固定顺序生成：

| 参数 | 当前值/来源 | 作用 |
|---|---|---|
| Engine | 探测并绑定的绝对路径 | 避免依赖运行时PATH |
| Lifecycle | `run --rm --init --pull never` | Attached运行、Init回收、退出自动删、不自动拉取 |
| Identity | Name、Process ID Label、Execution Digest Label | 支持残留查询和防错删 |
| stdin | Process Spec为Pipe时`--interactive` | 允许Supervisor传入有界stdin |
| Root FS | `--read-only` | 容器根只读 |
| Linux Capability | `--cap-drop ALL` | 去除显式Capability |
| Privilege | `--security-opt no-new-privileges` | 禁止exec提权 |
| IPC | `--ipc none` | 隔离共享IPC |
| PID数量 | `--pids-limit` | 限制进程数量 |
| Memory/CPU | Profile Limits | Cgroup资源约束 |
| 用户 | Profile `run_as` | 数字非Root UID:GID |
| CWD | `/workspace`或其计划子路径 | 固定Container内工作目录 |
| Workspace | 单个显式Bind；可只读 | 不自动挂载宿主其他路径 |
| Tmpfs | `/tmp:rw,noexec,nosuid,nodev,size=...` | 唯一显式可写临时区与容量 |
| File Limit | `nofile=1024:1024` | 限制打开文件数 |
| Stop Timeout | 5秒 | Daemon停止宽限 |
| Network | `--network none`或`--network bridge` | 按Profile的网络模式落实 |
| Environment | 重复`--env NAME` | 值只经Container CLI进程环境传递 |
| Entrypoint/Image | Command argv[0]、固定Digest Image | 不依赖镜像默认Entrypoint |

Builder不挂载Docker Socket，也不生成`--privileged`、`--device`或额外Host Mount。它没有显式固定Seccomp、
AppArmor/SELinux Profile或Rootless要求；这些安全属性目前依赖Daemon默认或Probe观察，未进入Profile与Plan
强制合同。

### 16.2 Mount和路径

Workspace源路径通过Docker `--mount` CSV字段生成，目标固定`/workspace`。Plan CWD为`.`时使用根，否则
拼接`/workspace/<cwd>`；CWD合法性依赖已验证Workspace Snapshot合同。当前不支持第二个External Root、
Named Volume、Socket或设备挂载。

### 16.3 资源限制边界

CPU、Memory、PIDs和Tmpfs具备类型与上下限，argv单测验证精确值。Engine初次探测及每次Prepare必须证明
Memory、CPU CFS和PIDs机制可用，MCP连接前再次复核缓存启动对象。真实Linux测试必须读取cgroup v1/v2的
Memory/PID及CPU Period/Quota文件并核对值，缺失不能跳过；Tmpfs继续做有界超限负对照。
CPU并未执行可量化Throttle基准，物理内存上限不是Swap总量承诺。Workspace读写挂载没有磁盘
Quota，工作负载在Read-Write Profile下可耗尽宿主Workspace所在文件系统。

## 17. Container Process监督

### 17.1 装配时序

```mermaid
sequenceDiagram
    participant H as 调用方
    participant R as ContainerProcessRuntime
    participant B as ContainerCommandBuilder
    participant S as ProcessSupervisor
    participant D as Container Daemon
    H->>R: start(Plan, Profile, Execution)
    R->>B: ensure_container_absent
    B->>D: container ls按Process Label查询
    D-->>B: 必须为空
    R->>B: prepare
    B-->>R: PreparedContainerLaunch
    R->>R: 构造外层ProcessSpec和LaunchBinding
    R->>S: start_prepared
    S->>D: 启动Container CLI进程
    alt 启动成功
        S-->>R: SupervisedProcess
        R-->>H: SupervisedContainerProcess
    else 启动或取消异常
        R->>B: cleanup_container
        B->>D: 强制删除匹配实例并再次查询
        R-->>H: 原错误或Cleanup错误
    end
```

**图示说明：** 内层Execution Process Spec描述工作负载语义；Runtime重新构造外层Process Spec，其argv是
完整Container CLI命令，但保留Process ID、Lifecycle、Timeout、stdin和预算。`ProcessLaunchBinding.kind`
固定为`container`并绑定Plan、环境和Supervisor Capability。

**源码映射：** [`process_runtime.py`](../../src/harnessix/sandbox/process_runtime.py)的
`ContainerProcessRuntime.prepare/start`；Supervisor合同见
[`processes`](../../src/harnessix/processes/)。

### 17.2 Handle行为

`SupervisedContainerProcess`委托`refresh/send_stdin/close_stdin/stop/output`给底层`SupervisedProcess`：

- `wait(cancel)`正常结束后清理Container；Python Task取消时以`asyncio.shield`保护清理后重抛；
- `aclose()`先关闭底层Process，再清理Container；
- 清理受实例级`asyncio.Lock`保护并且成功后幂等；
- `stop()`只停止底层Process，不立即调用Container清理，调用方仍需`wait`或`aclose`；
- `run()`等价于`start + wait`；
- `reconcile(execution)`先由Supervisor对账Process Lease，再清理Container。

当前Wrapper只显式捕获`asyncio.CancelledError`执行Shield Cleanup；其他`_process.wait`异常不在本层
`finally`中保证清理。`aclose`若底层关闭先失败也不会进入后续Cleanup。启动失败路径若Cleanup同时失败，
Cleanup错误可能覆盖原始启动错误。这些属于1.0前需故障注入固定的失败优先级。

### 17.3 Container CLI与工作负载差异

Process Supervisor直接拥有的是Container CLI进程，不是Daemon内工作负载。`--rm`通常在退出后删除实例，
但CLI断连、Daemon延迟或宿主崩溃仍可能留下Container。因此终态返回前必须按稳定Container身份查询和
清理，不能只信CLI Return Code。

## 18. Container身份、清理与恢复

### 18.1 稳定身份

| 事实 | 生成方式 | 用途 |
|---|---|---|
| Container Name | `harnessix-process-<process_id.hex>` | 可预测的唯一名称 |
| Process Label | `com.harnessix.process-id=<uuid>` | 查询候选 |
| Execution Label | `com.harnessix.execution-spec=<digest>` | 防止同Process ID错绑其他执行 |
| Container ID | Engine查询返回12～64位小写Hex | 删除时使用实际ID |

`_container_rows`使用Process Label过滤后，要求最多一行，并严格校验ID、Name、Process Label和Execution
Label。多个候选、格式变化、身份不匹配、查询失败或超限都返回`process_cleanup_failed`，不会猜测并删除。

### 18.2 清理流程

```mermaid
flowchart TD
    Start[cleanup_container] --> Query[按Process Label查询]
    Query --> None{是否无实例}
    None -->|是| Absent[返回absent]
    None -->|否| Identity{唯一且Name/双Label匹配}
    Identity -->|否| Fail[process_cleanup_failed]
    Identity -->|是| Remove[container rm --force ID]
    Remove --> Result{返回码为0}
    Result -->|否| Fail
    Result -->|是| Requery[再次按Label查询]
    Requery --> Empty{是否为空}
    Empty -->|否| Fail
    Empty -->|是| Removed[返回removed]
```

**图示说明：** 清理前后都会复核Engine二进制身份，控制命令使用5秒查询和10秒删除Timeout，stdout/stderr
各限制64 KiB。防错删优先于尽力删除不明实例。

**源码映射：** [`container.py`](../../src/harnessix/sandbox/container.py)的`ensure_container_absent`、
`cleanup_container`、`_container_rows`、`_run_control`和`container_name`。

### 18.3 恢复边界

调用方必须持有原`ContainerExecutionSpec`和可重建Builder，才能按双标签对账。Execution Plan Store和
Process Lease Store分别保存计划与进程事实，Profile不单独持久化；当前没有Sandbox聚合恢复Service自动扫描所有
Container。若Daemon不可达、身份冲突或Supervisor无法证明Owner，系统应保持Cleanup Failed/Unknown，
不得用历史PID或Name盲删。

## 19. MCP Container路径

[`McpContainerStdioTarget`](../../src/harnessix/mcp/runtime.py)要求Prepared Launch、Execution、Profile和Builder
Digest/Name全部一致，并把Sandbox Profile/Network投影到MCP持久状态。连接通过MCP SDK `stdio_client`
直接启动Prepared Container CLI；Async Exit Stack拥有stdio客户端，Target `cleanup()`调用Builder按身份
清理。

该路径与`ContainerProcessRuntime`不同：

- 它消费相同强Container启动对象和清理证明；
- 它不通过`ContainerProcessRuntime.start`建立Sandbox包的`SupervisedContainerProcess`；
- `ContainerExecutionSpec.owner_capability_digest`在准备时已绑定，但实际MCP stdio启动不写Process Lease；
- 连接生命周期由MCP Store/SDK维护，不等价于Process Supervisor的崩溃恢复账本；
- 当前Linux真实测试证明MCP调用和正常关闭，不证明宿主硬崩溃后的Process Lease恢复。

在1.0前应统一确认MCP Container是否必须使用Process Supervisor，或为SDK stdio路径建立等价Owner/恢复合同，
避免出现两套Container生命周期保证。

## 20. Profile持久化（ADR 0204删除）

`SQLiteSandboxProfileStore`（`sandbox_profiles`表，按Profile Digest保存不可变JSON）没有产品调用方，已随
`store.py`删除。Profile不单独持久化：调用方在内存中构造Profile并传给Builder，Execution Plan的Sandbox绑定和
容器命令只以Digest引用它。

## 21. 失败、取消、超时与Unknown

### 21.1 错误类别

| 类别/代码 | 触发条件 | 当前恢复语义 |
|---|---|---|
| `sandbox_unavailable` | Engine/Daemon/Probe启动、超时、响应失败 | 修复后端并重新Probe、Plan和Approval |
| `sandbox_binding_invalid/changed` | 初始Engine路径无效或后续文件身份变化 | 停止启动，重新绑定受信二进制 |
| `sandbox_command_invalid` | Command argv/摘要无效 | 修正Intent并新建Command/Plan |
| `sandbox_execution_invalid` | Command/Process/Owner组合无效 | 重建Execution和Plan |
| `sandbox_profile_invalid` | 镜像、Limits、Network或摘要无效 | 重建Profile并重新批准 |
| `sandbox_capability_mismatch` | Plan、Profile、Command、Backend、Network不匹配 | 丢弃旧批准，重新规划 |
| `approval_required` | Policy不是无审批Allow且Checkpoint无效 | 获取绑定当前Plan的Approval |
| `execution_plan_stale` | Environment或Workspace变化 | 重抓Snapshot并重新规划 |
| `secret_binding_mismatch` | Secret名称/版本/Target与Plan不同 | 重新解析正确版本或重新审批 |
| `network_policy_unenforceable` | 网络模式是`limited`或`restricted` | 不冻结快照、不启动；当前版本没有可执行后端（ADR 0204） |
| `process_already_exists` | 启动前发现同Execution Container | 对账/清理，不能重复启动 |
| `process_cleanup_failed` | 查询、身份、删除或再次证明失败 | 保持非成功/需人工，禁止把CLI退出当产品终态 |

### 21.2 取消时序

```mermaid
sequenceDiagram
    participant U as 调用方
    participant H as SupervisedContainerProcess
    participant P as SupervisedProcess
    participant B as ContainerCommandBuilder
    U->>H: wait(CancelToken)
    H->>P: wait(CancelToken)
    alt 领域取消或超时
        P->>P: 停止完整Process Owner并记录Lease终态
        P-->>H: 终态Lease
        H->>B: cleanup_container
        H-->>U: 终态Lease或Cleanup失败
    else Python Task取消
        P--xH: CancelledError
        H->>B: shield(cleanup_container)
        H--xU: 重抛CancelledError
    end
```

**图示说明：** Process停止与Container删除是两个步骤。即使底层Owner已经终止，Cleanup无法证明时也不能
发布成功终态。启动阶段任意`BaseException`同样触发Cleanup。

**源码映射：** `SupervisedContainerProcess.wait/_cleanup`、`ContainerProcessRuntime.start/run`；底层
停止细节见[Process Runtime模块设计](processes.md)。

### 21.3 Timeout边界

| 操作 | 当前Timeout | 总Deadline问题 |
|---|---:|---|
| Engine version/security/resources | 各15秒 | 三次顺序执行，没有统一15秒总期限 |
| 启动前资源info | 15秒 | 每次Prepare及MCP连接重新执行，无自动重试 |
| Host Sandbox预检 | 5秒 | 单次 |
| Container List | 5秒 | Cleanup可能查询两次 |
| Container Remove | 10秒 | 加两次List后总清理可约20秒以上 |
| Process | Process Spec字段 | 终止宽限、输出排水和Container Cleanup会增加总耗时 |

Probe和Container控制是同步`subprocess.run`；Builder在Async路径通过`asyncio.to_thread`调用，但直接同步
调用者仍会阻塞当前线程。

### 21.4 Unknown语义

Sandbox合同自身没有独立状态机。Unknown由Process Lease或Trusted Action结果表达：

- Engine CLI启动后、Lease提交前崩溃可能已创建Container；
- CLI退出或连接断开不能证明工作负载未执行；
- Cleanup无法查询或身份不匹配时保持Cleanup Failed/Unknown；
- 不得自动重发同一非幂等Command；
- 恢复必须使用Execution Spec、Process Owner和Container双标签查询。

## 22. 安全与隐私边界

### 22.1 当前强制控制

- 固定镜像SHA-256和`--pull never`；
- 数字非Root UID:GID、只读Root FS、Capability Drop和No New Privileges；
- 显式Workspace Mount、Permission匹配和Snapshot重检；
- PID/Memory/CPU/Tmpfs/Nofile预算；
- `none`网络落实为`--network none`；`full`使用引擎默认Bridge，必须由上层Policy明确批准；`limited`与`restricted`
  一律拒绝；
- Secret只经Environment传值、不进argv/repr，输出交给统一Redactor；
- Engine文件身份、Plan/Profile/Execution Digest和Container双标签绑定；
- 后端或证明变化失败关闭，无Host Fallback。

### 22.2 信任与攻击面图

```mermaid
flowchart LR
    subgraph Host[受信宿主]
        Planner[Plan与Approval]
        Builder[Builder]
        Secret[Secret Scope]
        Supervisor[Process Supervisor]
        EngineCLI[Engine CLI]
    end
    subgraph DaemonBoundary[高权限Daemon边界]
        Daemon[Container Daemon]
    end
    subgraph Untrusted[不可信Container]
        Code[仓库代码或MCP]
    end
    Files[(Workspace)]

    Planner --> Builder
    Secret --> Builder
    Builder --> EngineCLI --> Daemon --> Code
    Supervisor --> EngineCLI
    Code --> Files
```

**图示说明：** Container隔离不把Daemon降为不可信组件。获得Daemon Socket通常等价于宿主高权限，本实现
不挂载该Socket，但宿主的CLI和Daemon仍必须受保护。Workspace按Profile可能可写，不能把Container Strong
误解为“不会修改仓库”。

**源码映射：** 固定argv见`ContainerCommandBuilder.prepare`；Secret值
边界见`PreparedContainerLaunch`并由Secrets模块继续保证输出脱敏。

### 22.3 当前剩余风险

1. 无镜像签名、来源Allowlist、SBOM、漏洞门禁和可复现构建证明；
2. Rootless只记录不强制，Seccomp/AppArmor/SELinux依赖Daemon默认且未进入Digest；
3. Engine路径身份存在Stat-to-Exec竞态；
4. Host Sandbox只有Probe，没有实际策略执行器；
5. 没有选择性网络出口：需要联网的容器命令只能用`full`（普通Bridge，必须由上层Policy明确批准），
   不能把出口限制到指定目标；
6. Read-Write Workspace无磁盘Quota，Process可写批准根内任何可访问路径；
7. Secret Environment和Python字符串无法物理保证擦除，Redactor不能检测哈希/压缩/语义外传；
8. MCP stdio与ContainerProcessRuntime形成不同Process Owner/恢复证据；
9. 默认Agent Server未装配Sandbox，高风险Tool是否隔离取决于具体显式宿主。

## 23. 可观测性与审计

Sandbox包当前没有直接依赖Observability端口，也不创建Span、Metric或结构化Log。它通过稳定Kernel Error
Code、Digest和Process Lease向上层提供可观察事实。

### 23.1 可安全记录的字段

| 字段 | 建议 | 原因 |
|---|---|---|
| Sandbox Level/Backend | 低基数Metric/Span | 诊断后端选择 |
| Network Mode | 低基数Metric/Span | 诊断None/Full |
| Error Code | 低基数Metric/Log | 稳定失败分类 |
| Profile/Execution Digest | 受控Trace/审计，可截断显示 | 关联不可变事实；不作Metric Label |
| Engine Version/Rootless | 启动诊断 | 支撑能力漂移分析 |
| Container Name/Process ID | 受控运维日志 | 高基数，不进入Metric |
| argv/Environment/Secret | 禁止普通日志 | 可能含源码、路径和凭据 |

### 23.2 1.0前所需信号

- Probe成功/失败、耗时和Evidence变化；
- Prepare各Fail-Closed阶段与Plan/Profile关联；
- Container Start、CLI Exit、Cleanup Attempt/Result和残留Gauge；
- Active Container、Cleanup Failed和Unknown恢复积压；
- Telemetry Export失败不得改变Sandbox执行和清理结果。

## 24. 平台与部署

### 24.1 平台支持矩阵

| 场景 | macOS | Linux | Windows |
|---|---|---|---|
| 合同/Planner/Network单测 | CI覆盖 | CI覆盖 | CI覆盖 |
| Host Probe | Seatbelt预检 | Bubblewrap预检 | 返回Native Strong不可用 |
| Host Sandboxed执行器 | 未实现 | 未实现 | 未实现 |
| Container Builder | 代码可运行 | 代码可运行 | 代码可运行 |
| Process Runtime确定性测试 | POSIX路径 | POSIX路径 | Sandbox测试运行，但专用用例因POSIX Owner跳过 |
| 真实Container隔离 | 未验证 | Docker CI固定BusyBox Digest通过 | 未验证 |
| 真实MCP Container | 未验证 | Docker CI通过 | 未验证 |
| Podman真实运行 | 未验证 | 未验证 | 未验证 |

Windows的强隔离目标可以采用Docker Desktop或受管WSL2，但“合同在Windows CI通过”不能替代实际Daemon、
路径映射、文件权限、Job Object、取消和残留清理验收。macOS同样需要Docker Desktop或其他受支持Engine的
真实矩阵。

### 24.2 部署前置条件

- 宿主显式选择并固定Container Engine绝对路径；
- Daemon可达且版本/安全响应可解析；
- 固定摘要镜像已预拉取，运行时不自动拉取；
- Product状态目录受保护，Execution/Process Store可恢复；
- Workspace Snapshot与批准资源完整；
- Process Supervisor必须适合当前平台；
- Secret Provider和Streaming Redactor必须在Spawn/Output边界装配；
- 启动时探测失败应阻止对应能力广告，不阻止纯只读不需要该能力的产品功能；
- 关闭时等待Process终止和Container清理，保留无法证明的诊断事实。

### 24.3 当前缺少的产品装配

`bootstrap.py`、`product_config`和默认`AgentApplicationService`没有Container Engine或
`ContainerProcessRuntime`构造。当前默认CLI/TUI也没有让用户选择、诊断和审批Sandbox
Profile的完整交互。实际产品启用必须进入0.9.1/0.9.5正式设计，不能由调用者在业务代码中临时实例化后
宣称默认安全。

## 25. 重点类、函数与生命周期

### 25.1 核心类

| 符号 | 生命周期/状态 | 直接依赖 | 并发/取消 | 不变量 | 禁止职责 |
|---|---|---|---|---|---|
| `ContainerEngineProbe` | 不可变一次探测证据 | Platform、Engine CLI | 同步；每命令15秒 | Digest匹配，Available恒True | 不代表持续健康 |
| `NetworkPolicySnapshot` | 不可变网络策略快照 | 无I/O | 同步 | Domain Resolution完整唯一、Digest匹配 | 只由`none`/`full`策略冻结而来 |
| `ContainerSandboxProfile` | 不可变内容配置 | Network Snapshot、Limits | 无I/O | 固定镜像、Selective Gateway配对、Digest | 不保存Secret值或宿主Path |
| `ContainerCommandBuilder` | 长生命周期绑定一个Engine文件身份 | Plan/Workspace/Secret/Inspect | 同步；Async宿主应`to_thread` | 无Fallback、全事实匹配后才返回argv | 不Spawn通用Process |
| `PreparedContainerLaunch` | 从Prepare到Spawn的短生命周期对象 | Base Env、Secret Scope | 冻结Dataclass；Secret Scope可关闭 | argv无Secret值 | 不持久化明文Secret |
| `ContainerProcessRuntime` | 长生命周期Builder + Supervisor组合 | Process Supervisor | Async Start/Run/Reconcile | Owner Capability和Plan绑定 | 不拥有Policy |
| `SupervisedContainerProcess` | 单个活动Container Handle | SupervisedProcess、Builder | Cleanup Lock；取消Shield | Cleanup成功后幂等 | 不把CLI退出直接当最终清理证明 |

### 25.2 关键函数

| 函数 | 输入/输出 | 核心约束 | 当前错误边界 |
|---|---|---|---|
| `canonical_domain` | String →规范Domain | 输入本身必须已规范，拒绝IP/通配符/单Label | `ValueError` |
| `resolve_network_policy` | Policy → Snapshot | 只冻结`none`/`full`，自摘要 | `network_policy_unenforceable`、`network_policy_invalid` |
| `build_container_sandbox_profile` | 配置 →Profile | 统一Validation Error为稳定Code | `sandbox_profile_invalid` |
| `build_container_command` | argv/Profile →Command | 统一Validation Error | `sandbox_command_invalid` |
| `build_container_execution` | Command/Process/Owner →Execution | Process必须与Command一致 | `sandbox_execution_invalid` |

## 26. 重点字段设计

### 26.1 Network字段

`destinations`、`allow_private_addresses`、`resolution_ttl_seconds`与`NetworkResolution`的各字段只在选择性模式下
取非默认值。选择性模式没有可执行后端（ADR 0204），所以在产品构造的`none`/`full`快照里它们恒为空或默认值；
下表描述的是保留的合同形状。

| 结构/字段 | 类型/必填 | 来源 | 语义/约束 | 持久化 | 敏感级别 | 兼容性 |
|---|---|---|---|---|---|---|
| `NetworkPolicy.mode` | Enum/是 | Policy | none/limited/restricted/full | Profile JSON | 低 | v1固定 |
| `destinations` | 最多64项 | Policy | 唯一有序Domain/CIDR | Profile JSON | 中 | 顺序参与Digest |
| `allow_private_addresses` | Bool | Policy | 仅Restricted可True | Profile JSON | 中 | 改变需新Digest/Approval |
| `resolution_ttl_seconds` | 1～300 | Policy | DNS授权时限 | Profile JSON | 低 | Snapshot冻结 |
| `NetworkResolution.addresses` | 1～16 IP | DNS | 规范去重排序 | Profile JSON | 中 | 不动态刷新 |
| `resolved_at/expires_at` | Aware Datetime | Planner墙钟 | Expiry必须更晚 | Profile JSON | 低 | Offset进入Digest |
| `NetworkPolicySnapshot.digest` | Revision | Planner | 覆盖Policy/Resolution | Profile/Plan | 低 | 变化使批准失效 |

### 26.2 Profile与Execution字段

| 结构/字段 | 类型/必填 | 来源 | 语义/约束 | 持久化 | 敏感级别 | 兼容性 |
|---|---|---|---|---|---|---|
| `image` | String/是 | 受信配置 | 必须固定SHA-256 | Profile摘要进入Plan | 中供应链 | Digest变化需新Plan |
| `workspace_mode` | Read Only/Write | Permission | 必须与根资源Access一致 | Profile摘要进入Plan | 低 | 变化需新Approval |
| `run_as` | UID:GID | 配置 | 两者均非零数字 | Profile摘要进入Plan | 低 | 变化进入Digest |
| `workspace_mode` | `read_only`、`read_write`或`snapshot` | Permission/配置 | `snapshot`挂载执行身份对应的一次性写时复制副本，真实工作区只读取；任务依赖挂载要求非`read_write` | Profile摘要进入Plan | 低 | 新增枚举值，旧值不变 |
| `environment` | 有序`(名, 值)`对，默认空 | 受信配置 | 最多32项、名称合法、单行≤1KB，不得为代理或`HARNESSIX_*`，不得与计划环境或Secret重名 | Profile摘要进入Plan | 低（非Secret） | 默认空不序列化 |
| `workspace_path` | 绝对路径，默认`/workspace` | 受信配置 | 规范路径，不在`/tmp`、`/harnessix`、`/proc`、`/sys`、`/dev`下；挂载目标与起始目录 | Profile摘要进入Plan | 低 | 默认值不序列化，旧Digest不变 |
| `limits.cpus` | Float | 配置 | >0且≤32 | Profile摘要进入Plan | 低 | 变化进入Digest |
| `limits.memory_bytes` | Int | 配置 | 64 MiB～64 GiB | Profile摘要进入Plan | 低 | 同左 |
| `limits.pids` | Int | 配置 | 16～4096 | Profile摘要进入Plan | 低 | 同左 |
| `limits.tmpfs_bytes` | Int | 配置 | 16 MiB～4 GiB | Profile摘要进入Plan | 低 | 同左 |
| `egress_gateway_digest` | Optional Revision | 保留字段，规划函数恒写None | 合同仍要求只有Selective携带；None计入Profile Digest | Profile摘要进入Plan | 低 | 删除字段会改变全部Profile Digest |
| `ContainerCommandSpec.argv` | 1～128 String | Intent | 无空/NUL，总≤64 KiB | Execution Plan | 高内容 | 全量参与Digest |
| `profile_digest` | Revision | Profile | 命令与Profile绑定 | Command/Plan | 低 | 必须精确相等 |
| `ContainerExecutionSpec.process` | `ProcessSpec` | Process Planner | argv相同、Pipe Terminal | Execution Plan | 中 | Process Digest间接绑定 |
| `owner_capability_digest` | Revision | Supervisor | 当前Owner实现证据 | Execution Plan | 低 | 运行前复核 |
| `execution.digest` | Revision | Sandbox Planner | 覆盖Command/Process/Owner | Plan/Container Label | 低 | 稳定恢复身份 |

### 26.3 Prepared Launch字段

| 字段 | 是否持久化 | 语义 | 安全要求 |
|---|---|---|---|
| `argv` | 可由Execution重建，不单独存储 | 外层Engine CLI固定参数 | 不含Secret值 |
| `base_environment` | 不持久化 | 普通环境 | `repr=False`，调用方不得日志展开 |
| `secrets` | 不持久化 | 短生命周期可清零Bytes对象 | Scope关闭后读取失败 |
| `plan_fingerprint` | Plan Store保存 | 当前批准绑定 | 必须等于Plan |
| `profile_digest` | Plan保存 | Sandbox配置身份 | 必须一致 |
| `execution_digest` | Plan保存 | Container工作负载身份 | 普通Command路径可空 |
| `container_name` | 可重建 | Process恢复查询 | 只在Execution路径存在 |

## 27. 核心业务逻辑伪代码

### 27.1 构建网络快照

```text
resolve_policy(policy):
    refuse limited and restricted policies: no backend enforces them
    compute snapshot digest over policy and an empty resolution list
    return immutable snapshot
```

### 27.2 Prepare Container

```text
prepare(plan, checkpoint, profile, command, workspace, environment, secrets):
    verify bound engine file identity
    require plan is approved
    require container_strong and exact backend/version/capability
    require plan profile/network and intent arguments equal current objects
    validate ordinary environment and compare value digests with plan
    compare secret name/version/target bindings without persisting values
    recapture and verify workspace snapshot
    require absolute workspace, no external roots, and matching root access
    materialize none/full network arguments; refuse limited and restricted
    build fixed engine argv with immutable image and resource controls
    reverify bound engine identity and current memory / CPU CFS / pids support
    return prepared launch with secret values outside argv and repr
```

### 27.3 Start、等待与清理

```text
start(execution):
    prove no existing container with this process identity
    prepare launch and bind it to current process supervisor capability
    try start prepared engine CLI under process owner
    on any start exception:
        query, remove, and re-query matching container
        rethrow only after cleanup proof, otherwise report cleanup failure
    return supervised container handle

wait(handle, cancellation):
    delegate timeout/cancel/process-tree stop to process supervisor
    after normal terminal lease, cleanup container and prove absence
    on task cancellation, shield cleanup and rethrow cancellation
    never report product success when cleanup proof fails
```

### 27.4 Egress授权（ADR 0204删除）

出口网关的CONNECT授权流程随`egress.py`删除。

## 28. 源码与测试映射

| 设计元素 | 源码 | 关键符号 | 测试 | 测试符号/证明 |
|---|---|---|---|---|
| 严格合同与Digest | [`contracts.py`](../../src/harnessix/sandbox/contracts.py) | `SandboxContract`及四个Digest函数 | [`test_network.py`](../../tests/sandbox/test_network.py)、[`test_container.py`](../../tests/sandbox/test_container.py) | 构造和漂移负例 |
| Container Probe | [`capabilities.py`](../../src/harnessix/sandbox/capabilities.py) | `probe_container_engine` | [`test_capabilities.py`](../../tests/sandbox/test_capabilities.py) | Security Evidence、非法响应、Timeout不重试 |
| Domain规范 | [`contracts.py`](../../src/harnessix/sandbox/contracts.py) | `canonical_domain`、`NetworkDestination` | [`test_network.py`](../../tests/sandbox/test_network.py) | `test_domain_rules_require_canonical_exact_hostname` |
| 网络策略快照 | [`network.py`](../../src/harnessix/sandbox/network.py) | `resolve_network_policy` | [`test_network.py`](../../tests/sandbox/test_network.py) | `test_none_and_full_policies_freeze_to_the_same_snapshot_every_time`、`test_selective_policies_are_refused_instead_of_frozen` |
| 固定argv与Secret | [`container.py`](../../src/harnessix/sandbox/container.py) | `ContainerCommandBuilder.prepare`、`PreparedContainerLaunch` | [`test_container.py`](../../tests/sandbox/test_container.py) | `test_container_argv_is_fixed_and_never_contains_secret_value` |
| 计划/Workspace漂移 | 同上 | `prepare` | 同上 | `test_container_rechecks_workspace_environment_profile_and_approval` |
| 选择性网络拒绝 | 同上 | `_build_network_arguments` | 同上 | `test_selective_network_profile_is_refused_before_launch` |
| Profile摘要稳定 | [`planner.py`](../../src/harnessix/sandbox/planner.py) | `build_container_sandbox_profile` | 同上 | `test_profile_digest_still_covers_the_empty_gateway_field`、`test_profile_planner_refuses_a_selective_network_snapshot` |
| Execution Plan持久重开 | [`execution/store.py`](../../src/harnessix/execution/store.py) | `SQLiteExecutionPlanStore` | 同上 | `test_execution_plan_v2_round_trips_through_durable_store` |
| Process物化 | [`process_runtime.py`](../../src/harnessix/sandbox/process_runtime.py) | `ContainerProcessRuntime.prepare` | [`test_process_runtime.py`](../../tests/sandbox/test_process_runtime.py) | `test_container_execution_materializes_exact_supervised_process` |
| Owner/Plan漂移 | 同上 | `prepare` | 同上 | `test_container_execution_rejects_owner_or_plan_drift` |
| Container清理 | [`container.py`](../../src/harnessix/sandbox/container.py) | `cleanup_container` | 同上 | `test_container_cleanup_uses_bound_labels_and_verifies_absence` |
| 防错删 | 同上 | `_container_rows` | 同上 | `test_container_cleanup_rejects_spoofed_identity` |
| 启动失败清理 | [`process_runtime.py`](../../src/harnessix/sandbox/process_runtime.py) | `ContainerProcessRuntime.start` | 同上 | `test_container_start_failure_still_verifies_cleanup` |
| 真实Linux隔离 | Container/Process/Secret组合 | `ContainerProcessRuntime.start` | [`test_container_sandbox.py`](../../tests/integration/test_container_sandbox.py) | `test_real_container_enforces_read_only_no_network_limits_and_secret_boundary` |
| 网络隔离负对照 | 同一实际接口、地址和路由检查 | `_NO_EXTERNAL_NETWORK` | 同上 | `test_network_boundary_check_rejects_real_bridge_container` |
| 真实MCP Container | [`mcp/runtime.py`](../../src/harnessix/mcp/runtime.py) | `McpContainerStdioTarget` | 同上 | `test_real_container_runs_mcp_stdio_with_frozen_sandbox_binding` |
| 默认产品固定Profile | [`product_actions/process_profile.py`](../../src/harnessix/product_actions/process_profile.py)、[`process_action.py`](../../src/harnessix/product_actions/process_action.py) | `probe_product_process_profile`、`ProductProcessActionExecutor` | [`test_product_process_profile.py`](../../tests/integration/test_product_process_profile.py) | 固定镜像、批准后运行、只读Workspace、输出Artifact |

## 29. 测试设计与验证证据

### 29.1 当前本地回归

```text
uv run pytest -o addopts='' -q \
  tests/sandbox \
  tests/integration/test_container_sandbox.py
```

在当前macOS工作树未配置固定Container测试镜像时，结果为`150 passed, 3 skipped`（2026-12-05）。Skip的是需要
`HARNESSIX_TEST_CONTAINER_IMAGE`和Docker的真实Container用例。Linux CI的`container-sandbox` Job固定
BusyBox SHA-256、预拉镜像并执行这两个用例；跨平台普通CI还运行`tests/sandbox`确定性合同。

### 29.2 当前证明内容

- Engine版本和Security Evidence探测、15秒Timeout、不自动重试；
- Host Backend只有预检通过才广告；
- Domain规范写法的合同校验；`none`与`full`的快照摘要和Profile摘要固定不变；
- 固定Container argv、Secret不进入argv/repr、Scope关闭拒绝；
- Environment、Workspace、Profile、Command、Owner和Plan漂移拒绝；
- `limited`/`restricted`在快照冻结、Profile规划和启动前三处被拒绝；
- Container双标签清理、防错删和启动失败清理；
- Linux真实非Root、零Capability、None网络、只读根/Workspace、Tmpfs和Secret输出脱敏；
- Linux真实MCP Container启动、调用和正常关闭。

### 29.3 尚缺测试

1. macOS Docker Desktop和Windows Docker Desktop/WSL2真实Container矩阵；
2. Podman真实Rootless/Rootful执行、清理和网络测试；
3. Seatbelt/Bubblewrap实际Execution Adapter及Escape负例；
4. 镜像签名、错误架构、缺失镜像、Daemon升级/重启和Rootless强制；
5. Seccomp/AppArmor/SELinux、Device、Proc/Sysfs、Unix Socket和Docker Socket逃逸测试；
6. Read-Write Workspace磁盘耗尽、CPU Throttle、OOM、PID超限和并发压力；
7. Engine Stat-to-Exec替换竞态与Container Name抢占；
8. `wait/aclose/reconcile`每个Cleanup失败优先级和非Cancelled异常；
9. 宿主硬退出后Process Lease + Container残留的跨进程恢复；
10. MCP stdio启动中断、硬崩溃和Process Owner等价性；
11. 默认产品冷启动、能力广告、用户审批和关闭已接线；外部配置加载、Doctor报告和启动全局恢复已由e5关闭；
12. Schema生成与`spec/*.schema.json`漂移门禁；
13. Sandbox低基数Telemetry及导出故障隔离。

## 30. 已知限制、风险与后续工作

| 优先级 | 当前限制/风险 | 影响 | 后续归属 |
|---|---|---|---|
| P0 | Host Sandboxed只有Probe无执行Adapter | Seatbelt/Bwrap可用也不能执行正式Host Sandbox计划 | 0.9.1/0.9.4 |
| P2 | `limited`/`restricted`只剩合同形状，没有可执行后端 | 请求选择性网络一律失败关闭；彻底删除这两个取值和相关字段需要一次摘要与配置校验变更 | ADR 0204的待决项 |
| P0 | Windows/macOS无真实Container矩阵 | 三平台1.0强隔离声明无证据 | 0.9.5 |
| P0 | 镜像只有Digest，无签名/SBOM/来源/漏洞门禁 | 固定恶意镜像仍然是恶意镜像 | 0.9.4供应链 |
| P1 | MCP Stdio绕过`ContainerProcessRuntime`的Process Lease路径 | 两套Container Owner/崩溃恢复保证 | 0.9.3可靠性 |
| P1 | Cleanup非Cancelled异常与AClose失败无统一Finally | Container可能残留且错误优先级不稳定 | 0.9.3故障注入 |
| P1 | Rootless/Seccomp/MAC策略未强制进入Profile | `container_strong`的后端安全证据仍受Daemon默认影响 | 0.9.4安全审查 |
| P1 | Engine身份是Stat摘要而非原子执行句柄 | 存在路径替换TOCTOU | 0.9.4 |
| P1 | Read-Write Workspace无Quota | 恶意任务可耗尽宿主磁盘 | 0.9.3/0.9.4 |
| P1 | Sandbox无直接Telemetry | 无法量化拒绝、清理失败和残留 | 0.9.2/0.9.3 |
| P2 | `sandbox/__init__.py`无公开导出 | 调用方耦合具体文件，公共API边界不明确 | 0.9.0结构治理后续 |
| P2 | Probe Capture Output先完整缓存后检查大小 | 15秒内异常输出可能占用过多内存 | 0.9.3 |
| P2 | Schema生成门禁未覆盖Windows | Windows发布前可能遗漏平台相关生成差异 | 1.1+评估开发生成器原生适配；R4验证Windows消费及核心产品链 |

## 31. 验收标准

### 31.1 本文档切片验收

- [x] 区分已实现库能力、默认产品接线和1.0目标；
- [x] 说明三个Sandbox等级并明确Host Adapter缺失；
- [x] 覆盖能力探测、网络策略、Profile、Command和Execution合同；
- [x] 给出Prepare、Start、Cancel、Cleanup和恢复流程及源码映射；
- [x] 说明Secret、Workspace、Engine、Daemon、镜像和网络信任边界；
- [x] 映射全部Sandbox生产文件、关键符号和现有测试；
- [x] 用真实本地回归和CI范围区分确定性证据与Linux Container证据；
- [x] 把未实现平台、生命周期、Telemetry和供应链能力列入风险，不标记生产完成。

### 31.2 1.0生产完成门槛

- [ ] 默认Agent/MCP高风险执行统一经过可诊断Sandbox装配，无旁路；
- [ ] Host Sandboxed实现或从产品能力中明确移除，不保留“探测即支持”的歧义；
- [ ] 选择性网络出口重新立项并具备完整生命周期、隔离身份、并发、审计和真实端到端测试，或把`limited`/`restricted`
      从合同中彻底移除（ADR 0204）；
- [ ] macOS/Linux/Windows各自通过真实Container启动、取消、超时、崩溃、恢复和清理矩阵；
- [ ] Docker与所有声明支持的Podman/WSL2组合具备固定兼容矩阵；
- [ ] 镜像来源、签名、SBOM、漏洞与可复现发布门禁闭环；
- [ ] Rootless、Seccomp/MAC、Mount、Device、Socket和Daemon最小权限经过安全审查；
- [ ] Execution/Lease持久事实可在重启后完整恢复并验证引用一致性；
- [ ] Container的Timeout、取消、资源耗尽、Cleanup失败和Unknown均有稳定错误与故障测试；
- [ ] Sandbox关键行为有低基数Metric、Trace、审计和诊断包，Telemetry失败不影响清理；
- [ ] Schema、文档、部署、威胁模型和测试证据与最终实现同步。

## 32. 推荐源码阅读路线

1. 先读[`contracts.py`](../../src/harnessix/sandbox/contracts.py)，画出Network → Profile → Command →
   Execution摘要链；
2. 对照[Execution Plan模块设计](execution.md)理解Plan v2与Approval为什么包住Sandbox对象；
3. 阅读[`capabilities.py`](../../src/harnessix/sandbox/capabilities.py)，区分一次Probe与持续能力；
4. 按`canonical_domain → NetworkPolicy → resolve_network_policy`阅读Network，注意选择性模式只剩合同形状；
5. 逐段阅读`ContainerCommandBuilder.prepare`，对每个Fail-Closed条件定位对应Plan字段；
6. 阅读固定argv后，再读Container Name/Label查询与Cleanup，避免把`--rm`当充分保证；
7. 阅读`ContainerProcessRuntime`和[Process Runtime模块设计](processes.md)，区分CLI Owner与Daemon Workload；
8. 阅读`McpContainerStdioTarget`，比较它与Process Runtime的生命周期差异；
9. 最后从`tests/sandbox`到Linux真实Container测试逐项核对，并以第29.3节识别未覆盖门槛。

## 33. 维护规则

以下变化必须在同一重大提交中更新本文：

- Sandbox Level、Network Mode、公共Schema或Digest字段变化；
- Probe命令、Timeout、Evidence或Backend支持矩阵变化；
- Container固定argv、Mount、User、Capability、Resource或Network参数变化；
- Secret Environment、Redaction或Workspace Permission边界变化；
- Container Process Owner、Name/Label、Cleanup、Cancel、Timeout或Recovery变化；
- 默认产品、MCP、Trusted Action或扩展的Sandbox装配变化；
- 新增真实平台、Engine、镜像供应链或安全验证证据。

长期不可逆的Backend、安全和平台取舍必须进入ADR。实现与文档冲突时，以源码、固定测试和真实运行证据
作为缺陷调查输入，在同一提交修正事实源；不得仅修改表述来掩盖失败关闭、恢复或平台缺口。

### 33.1 e5 Doctor与启动重复证明

[`probe_product_process_profile_attestation`](../../src/harnessix/product_actions/process_profile.py)为Doctor复用正式Container Engine、镜像和
Sandbox构造逻辑，但只接收平台Owner能力证明，不创建Process Lease或执行容器命令。报告只保存能力/Binding/Executor Evidence摘要与
稳定省略原因，不暴露Engine绝对路径、argv、环境值或Secret。正式启动不会信任旧报告，而是以真实Supervisor重复证明并绑定
`ContainerProcessRuntime`，从而把Doctor瞬时观察与可执行Owner严格分开。

## 34. 变更记录

| 文档版本 | 代码版本 | 日期 | 变更摘要 |
|---|---|---|---|
| 19 | `775f3b25` | 2026-12-05 | 选择性网络出口整条链移出主干（ADR 0204）：删除出口网关、内部网络证明、Profile Store、DNS固定与`ManagedEgressBinding`；保留`NetworkMode`四个取值、网络策略各合同的形状和`egress_gateway_digest`字段；`limited`/`restricted`三处失败关闭 |
| 18 | Beta删除兼容代码（第一批）增量 | 2026-11-30 | 删除被`HostSandboxProbeV2`取代、产品不再读写的第一版宿主沙箱探测`HostSandboxProbe`、`probe_host_sandbox`及其预检，连同`spec/host-sandbox-probe-v1.schema.json`与对应测试 |
| 17 | `e2d758ef` 增量 | 2026-11-18 | `native_policy.darwin_user_temp_dir`：Seatbelt另放行macOS用户临时目录的写入（ADR 0111第2版，Beta Issue #44） |
| 16 | `0fe07db5` 增量 | 2026-11-14 | macOS Seatbelt下沙箱内命令的`JAVA_TOOL_OPTIONS`追加`-Djava.io.tmpdir=<私有TMPDIR>`（`native_policy.sandbox_environment`的`jvm_temporary_directory`）：macOS上的JVM不读TMPDIR，默认临时目录在写入范围之外；不扩大写入范围（Beta Issue #25） |
| 15 | `31428e52` 增量 | 2026-11-13 | 沙箱外命令另继承常见开发工具的非机密设置（`native_policy._HOST_TOOL_SETTINGS`，只认完整名字），沙箱内不继承（Beta Issue #20） |
| 8 | `7b35b735` 增量 | 2026-11-11 | Windows沙箱外命令不继承带括号的`PROGRAMFILES(X86)`（0.10.0b13） |
| 7 | `e5b7a8a4072dcb0ed4992ea94e2e0a8420f24a58` | 2026-09-19 | 记录无状态Doctor Attestation与正式Supervisor重复证明由CI 35439332019验收关闭 |
| 6 | `27e0b5918c6497dfe9df10e3f5a9d4c0ed08d8f7` | 2026-09-19 | 同步e5无状态Doctor Attestation与正式Supervisor重复证明边界；等待关闭CI |
| 5 | `4b28fa4010bf1f9590f86a3c2e639916043894c2` | 2026-09-19 | 记录默认固定Container Profile由CI 35434198163完成真实产品镜像与七任务验收 |
| 4 | `030deeb31bb9f2ff64b6ecbd8fd7c98c3419ed86` | 2026-09-19 | 同步固定Container Profile默认产品接线、强能力探测、Supervisor生命周期及真实产品镜像验收；等待全矩阵CI |
| 3 | `809ed2b1a10f5cb462989a12dddf44f83a9d01ab` | 2026-09-19 | 增加Product Process公共Intent与派生Container合同分离的复核路径，并同步Runtime只读恢复接口 |
| 2 | `991b6f267671f5a86870672e9c97a5fbb3991a39` | 2026-09-13 | 同步DOC-1.6公共合同漂移门禁及Windows限制；Sandbox运行合同不变 |
| 1 | `49c798bb6a9b18052f298258ef28bc3e4ef73104` | 2026-09-12 | 建立Sandbox现行模块设计，覆盖合同、能力、Container、网络/Egress、Process监督、持久化、平台证据和产品装配缺口 |

## 33. Container资源准入补充

[资源准入总体与详细设计](../changes/m09-r1-container-resource-admission.md)定义固定字段、类型及大小限制、
Profile省略原因、启动前复核、MCP取消结算和真实cgroup验收。不新增Probe字段、Store或Migration；旧Probe
不能越过实时准入。资源能力失效不阻断按标签清理。Podman v1及不完整控制器响应拒绝使用，不静默回退Host。

## 当前增量：公共词汇改从`harnessix.domain`导入（ADR 0193）

- 错误（`KernelError`、`AgentFailure`）、取消令牌、身份生成、用量与计费观测、公开结果保护端口原先定义在`harnessix.agent`下，
  现在定义在[`harnessix.domain`](../../src/harnessix/domain)；本包只改了导入位置，行为不变。
  见[ADR 0193](../adr/0193-shared-vocabulary-lives-in-the-domain-package.md)。
