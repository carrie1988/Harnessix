---
doc_type: module-design
status: current
version: 44
code_revision: a69806a85ee6b3028415830f1e3aee2ab1868bc4
owners:
  - core
modules:
  - processes
  - execution
  - agent
  - artifacts
  - sandbox
related_adrs:
  - docs/adr/0097-typed-binary-publication-and-owner-protection.md
  - docs/adr/0038-host-process-lifecycle.md
  - docs/adr/0039-process-action-plane-admission.md
  - docs/adr/0040-agent-process-action-saga.md
  - docs/adr/0041-process-output-artifact.md
  - docs/adr/0042-process-saga-recovery-and-cancellation.md
  - docs/adr/0043-git-and-controlled-test-feedback.md
  - docs/adr/0067-process-ownership-and-terminal-lifecycle.md
  - docs/adr/0069-unified-coding-action-risk-route.md
  - docs/adr/0091-action-runtime-fencing-and-bounded-reconciliation.md
  - docs/adr/0168-host-overhead-per-model-step.md
related_tests:
  - tests/processes/test_owner_standby.py
  - tests/processes/test_diagnostic_preview.py
  - tests/product_config/test_process_diagnostic_preview.py
  - tests/trusted_actions/test_process_preview_projection.py
  - tests/processes/test_posix_raw_receipt.py
  - tests/product_config/test_git_delivery_process.py
  - tests/processes/test_raw_output_receipt.py
  - tests/processes/test_raw_receipt_supervision.py
  - tests/product_config/test_product_state_backup.py
  - tests/processes/test_receipt_snapshot_transition.py
  - tests/processes/test_output_binary_contracts.py
  - tests/processes/test_windows_receipt_contracts.py
  - tests/processes/test_output_protection.py
  - tests/processes/test_contracts.py
  - tests/processes/test_runtime.py
  - tests/processes/test_lifecycle.py
  - tests/processes/test_crash_boundary.py
  - tests/product_config/test_process_action.py
  - tests/agent/test_legacy_process_compatibility.py
  - tests/processes/test_supervision_contracts.py
  - tests/processes/test_supervision_store.py
  - tests/processes/test_supervisor.py
  - tests/processes/test_trusted_output.py
  - tests/processes/test_windows_input.py
  - tests/processes/test_windows_supervisor.py
  - tests/integration/test_product_process_profile.py
  - tests/evals/test_runner.py
  - tests/product_config/test_action_recovery.py
supersedes: []
---

# Harnessix Code Process Runtime模块设计

## 当前增量：Owner被杀后等待不再挂住（0.10.0b64）

- **现象：** `SupervisedProcess.refresh`只在“完全没有回执”时检查Owner是否已退出。Owner写过`running`回执之后被SIGKILL（内存不足被系统杀掉、用户误杀），之后每次读到的都是同一份回执，`refresh`直接返回`running`；`wait()`永远不返回，取消时`stop()`发不出命令（控制通道已断，`process_control_lost`被吞掉），接着等终态，同样挂住。2026-11-29在0.10.0b63上实测：杀掉Owner后12秒内`wait()`与其取消都没有结束，Lease停在`stopping`。
- **修改：** [`supervisor`](../../src/harnessix/processes/supervisor.py)的`refresh`先看Owner是否已退出，再读回执（Owner退出前写下的最后一份回执一定读得到，不会把正常结束误判为丢失）。Owner已退出而回执缺失时照旧记为`unknown/cleanup_failed`；回执存在但不是终态时记为`unknown/host_lost`，与恢复端`reconcile`对丢失Owner的处理相同。目标进程是否还在运行无法由Supervisor确认（没有PID控制权限），所以结果是“未知”而不是“已停止”。
- **平台：** `SupervisedProcess`由POSIX与Windows Supervisor共用，三个平台同样修复。

## 当前增量：下一条命令的Owner提前启动（ADR 0168第2版D6）

- 产品负责人2026-11-18批准，条件是三个平台正式验证。每条命令此前都要现场启动一个Owner解释器并导入pydantic与合同
  模块，Linux评测机上约215毫秒、本机约145毫秒。
- `PosixProcessSupervisor(standby_owner=True)`在每次交出Start帧之后，用后台线程为下一条命令启动一个Owner
  （[`owner_standby.py`](../../src/harnessix/processes/owner_standby.py)的`OwnerStandby`）。它以`--runs-directory`启动、阻塞在
  控制管道上，读到完整的Start帧后按Process ID定位运行目录，做与现场启动相同的检查，然后才创建目标进程
  （[`posix_owner._run`](../../src/harnessix/processes/posix_owner.py)）。Lease、运行目录与Start帧的顺序不变，提前的只是Owner进程。
- 待命Owner不带任何一条命令的配置：argv（含沙箱前缀）、cwd、环境、凭据、终端模式、期限、预算与输出保护都在
  Start帧里，Owner身份与令牌按命令生成。一个待命Owner只交给一条命令；至多一个；启动失败、交接前已退出、启动前
  测得的能力摘要与冻结的不同、写Start帧时管道断开，都回收它并现场启动，这个Supervisor此后不再准备待命Owner。
  Supervisor关闭时终止并回收它；宿主崩溃时它读到控制EOF自行退出。交接的其他异常与现场启动同一规则
  （`failed/launch_failed`，不重放）。
- 只有产品运行时的Supervisor开启（见[产品配置模块设计](product-config.md)）；直接构造的Supervisor默认关闭。
  Windows不变：`WindowsProcessSupervisor`没有这个选项，`windows_owner.py`不变，共用的交接函数`deliver_owner_start`
  在Windows上只走现场启动一支。`owner_standby.py`加入POSIX Owner能力摘要的模块清单。
- 测得（`scripts/command_path_bench.py`，40条简单命令，交替各三轮）：进程启动macOS 144→8毫秒、Linux 208→7毫秒，
  每条命令的宿主开销macOS 336→182毫秒、Linux 403→208毫秒。表格与安全论证见ADR 0168“修订（第2版）”。
- 回归：[`tests/processes/test_owner_standby.py`](../../tests/processes/test_owner_standby.py)覆盖只用一次、配置不串用、
  使用前崩溃、实现摘要不符、启动失败、并发、取消、关闭、宿主强杀与运行目录检查；
  `tests/processes/test_windows_supervisor.py::test_windows_supervisor_starts_every_owner_on_the_spot`在Windows实机核对
  没有待命Owner。真实Owner进程在测试里经`tests/processes/helpers.owner_imports_this_checkout`导入被测的这份源码
  （几个工作树共用一个可编辑安装时，Owner按site-packages可能导入另一棵树）。

### 三平台正式验证清单

POSIX（macOS与Linux各一遍）：

1. `pytest tests/processes/test_owner_standby.py tests/processes/test_supervisor.py tests/processes/test_posix_raw_receipt.py tests/benchmarks/test_command_path_bench.py`全部通过。
2. 终端界面跑至少3个真实任务，每个任务有十条以上Shell命令（含一条沙箱外命令与一条运行较久、中途取消的命令）：
   全部正常结束；运行过第一条命令之后，空闲时`ps -o pid,ppid,command -A | grep harnessix.processes.posix_owner`
   只有一个带`--runs-directory`的进程，命令运行时另有该命令自己的Owner；取消的命令及其子进程都已退出。
3. 退出终端界面后上述进程一个也不剩；用`kill -9`强杀持有产品运行时的进程（`ps`里带`--runs-directory`那个进程的
   父进程）后，几秒内带`--runs-directory`的进程也自行退出。
4. `harnessix exec`跑一个多命令任务，结果与完成证据正常。

Windows（实机）：

1. `pytest tests/processes/test_windows_supervisor.py tests/processes/test_windows_owner_lifecycle.py tests/processes/test_windows_raw_receipt.py tests/tools/test_windows_git.py tests/product_config/test_windows_host_command.py`全部通过，
   其中`test_windows_supervisor_starts_every_owner_on_the_spot`证明三条命令各自现场启动Owner、没有待命Owner。
2. 终端界面跑至少3个真实任务（PowerShell命令、沙箱外命令、中途取消一条`Start-Sleep 60`）：全部正常结束；
   `Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Select-Object ProcessId,ParentProcessId,CommandLine`
   在空闲时看不到`harnessix.processes.windows_owner`进程，命令运行时的Owner命令行都带`--run-directory`，没有
   `--runs-directory`。
3. 取消与退出终端界面后没有遗留的`windows_owner`、目标进程或其子进程；Ctrl+C只作用于终端界面。
4. `harnessix exec`跑一个多命令任务，结果与0.10.0b52相同（命令耗时不应有变化）。

## 当前增量：Owner回执的轮询从1毫秒起加倍（ADR 0168）

- `SupervisedProcess.wait`与POSIX启动后等待启动结果的轮询，间隔由固定的20毫秒、10毫秒改为
  [`receipt_polling.receipt_poll_delays`](../../src/harnessix/processes/receipt_polling.py)给出的1、2、4、8……毫秒，到原间隔为止。
  简单命令的回执在几毫秒内出现，固定间隔让每条命令平均白等半个间隔；运行较久的命令几次之后回到原间隔。
- 启动结果仍最多轮询500次，总等待约4.975秒（原为5秒）。回执的读取、认证与Lease迁移不变，Owner与其能力摘要不变。
- 回归见`tests/processes/test_receipt_polling.py`；既有的Supervisor与生命周期测试覆盖行为。`supervisor.py`为新增的导入多一行，
  预算说明见[P0门禁恢复§7](../changes/p0-ci-gate-recovery.md)。

## 当前增量：macOS僵尸进程组在宿主进程运行时一侧的同类误报（0.10.0b14）

- 2026-11-11 CI macOS的`test_output_stop_threshold_closes_pipes_without_claiming_eof`再次得到`cleanup_failed`。该用例走的是[`HostProcessRuntime`](../../src/harnessix/processes/runtime.py)（Git只读工具与评测检查使用的宿主进程运行时），不是`posix_owner`。0.10.0b11只修了`posix_owner`里的同类判断（有它自己的僵尸组回归）；下面0.10.0b11一节把CI的这项失败归到`posix_owner`是错的，以本节为准。
- 原因相同：输出超限后宿主关闭管道，子进程因写入失败自行退出；asyncio在自己的线程里回收子进程，`_settle`先于回收运行时，macOS对只剩僵尸的进程组`killpg`返回EPERM，`_signal`判为失败，结果记为`cleanup_failed`并关闭该运行时的准入（此后的调用报`process_closed`）。
- `_settle`改经`_signal_group`发信号：被拒绝时等`process_exited`（asyncio回收直接子进程之后才通知，最多2秒）再试一次；回收后组内没有其他成员时`killpg`按ESRCH报告组已不存在。这里不能像`posix_owner`那样`poll`，否则会与asyncio的子进程Watcher争抢退出状态（见`test_timeout_does_not_steal_delayed_native_child_watcher`）。信号确实发不出去时结论不变（`cleanup_failed`、关闭准入），只是多等至多两次、每次2秒。
- 回归：`tests/processes/test_runtime_zombie_group.py`用真实的未回收组长在macOS上稳定复现（修复前`_settle`返回`failed`）。Linux对僵尸组`killpg`成功，行为不变。

## 当前增量：Windows沙箱外命令可以执行（0.10.0b13）

- 2026-11-11 Windows 11实机：沙箱外PowerShell命令在批准后一律以效果未知中止。继承的系统变量`PROGRAMFILES(X86)`带括号，执行计划的`EnvironmentBinding`与`ProcessOwnerStart`的变量名规则都不允许括号，分别报`execution_environment_denied`与`process_spec_invalid`。变量名规则属于已冻结的合同（Git交付计划v1 Schema按摘要冻结，0.10.0b13第一次尝试放宽规则被冻结测试拦下），因此不改合同：[`native_policy`](../../src/harnessix/sandbox/native_policy.py)的继承白名单去掉`PROGRAMFILES(X86)`。0.10.0b13中Windows命令读不到该变量；0.10.0b14按用户决定由PowerShell固定前缀在命令运行前补上（见[产品配置模块设计](product-config.md)），合同不变。
- 这两个错误都发生在建立Lease、创建进程之前；Lease确认不存在时，宿主与原生进程执行器现在把它们归为确定未执行（`process_preflight_failed`），不再报效果未知并中止整轮。
- `tests/product_config/test_windows_host_command.py`的两个真实PowerShell用例此前因Windows CI步骤超时从未运行，现于Windows实机通过；`tests/execution/test_plans.py`在所有平台覆盖Windows继承变量的绑定。

## 当前增量：macOS僵尸进程组不再误报清理失败（0.10.0b11）

- macOS对只剩未回收僵尸的进程组，`killpg`（含探测信号0）返回EPERM而不是ESRCH（2026-11-10本机实测）。命令因输出上限、超时或取消被停止时，子进程收到SIGTERM后已退出、事件循环尚未`poll`，等待期满升级SIGKILL时[`posix_owner`](../../src/harnessix/processes/posix_owner.py)把EPERM当成信号失败，结果记为`cleanup_failed`（结局未知），而进程其实已经停止。CI macOS连续两轮在`test_output_stop_threshold_closes_pipes_without_claiming_eof`复现（更正：该用例实际走`HostProcessRuntime`，那一处在0.10.0b14修正，见上一节；本节的修正由`tests/processes/test_posix_owner_zombie_group.py`验证）。
- `_request_stop`与`_escalate_if_needed`向进程组发信号前先`poll`回收已退出的组长；组内没有其他成员时`killpg`按ESRCH报告组已不存在。组内仍有存活成员时行为不变。Linux对僵尸组`killpg`成功，不受影响。

## 当前增量：v4预览去除终端转义序列

**背景。** SWE-bench运行中，带颜色的pytest输出有6次得到空的`diagnostic_preview`：v3要求整个归档流
都是可显示UTF-8，颜色码里的ESC使整流`text=null`，模型只能另读归档Artifact。新结果改为
[`PublicProcessOutputSummaryV4`](../../src/harnessix/processes/public_output.py)
（`version=trusted-process-output/v4`，[Schema](../../spec/public-process-output-summary-v4.schema.json)）：

| 字段 | 约束 |
|---|---|
| `diagnostic_preview.<流>.text` | 原流须是合法UTF-8；去除完整终端转义序列后，整个正文仍须可显示，再取最后至多8192字节（预算只算正文）；否则为`null` |
| `offset` | 预览对应原流区间`[offset, 归档末尾)`的起点：紧接最后一个未展示的正文字节，与归档分片`offset`同义；`text=null`时为0 |
| `removed_escape_bytes` | 新增：该区间内被去除的转义序列字节数；`offset+size_bytes+removed_escape_bytes`等于归档字节数，不超过`persisted_bytes`；`text=null`时为0 |
| `size_bytes`、`truncated` | `size_bytes`为`text`的UTF-8字节数；`truncated`改为`size_bytes+removed_escape_bytes < observed_bytes`：只去除了颜色码的完整流不算截断 |

去除范围（[`trusted_output.py`](../../src/harnessix/processes/trusted_output.py)的`_TERMINAL_ESCAPE_SEQUENCE`）：
CSI（`ESC [`参数/中间字节及终止字节，如颜色、清行）；OSC、DCS、SOS、PM、APC控制串（以BEL或`ESC \`结束，
正文不含C0控制字符，不会越过终止符吞掉后续输出）；其余ESC后接可选中间字节与一个终止字节的序列（如`ESC 7`、
`ESC ( B`）。可见性规则不放宽：孤立或未结束的ESC、控制串内的控制字符、BEL/退格等其他C0控制符、DEL、
C1控制符、Bidi控制符和非法UTF-8仍使该流`text=null`；转义序列切开的多字节字符不会被拼回。

**为何用字节数而非布尔值标注去除。** 预览不再与原流某段逐字节相同；`removed_escape_bytes`让DTO能独立验证
预览区间不越过持久字节、`truncated`如实（布尔值无法校验这两点），也让读取方按`offset`在归档中定位原文。
紧凑文本渲染在其大于0时注明`terminal escape sequences removed`，模型不会把正文当作逐字节原样输出。

兼容：v3、v2与v1只用于已审计历史。`trusted_process_public_output(include_preview=True)`派生v4，
`legacy_preview="trusted-process-output/v3"`或`"…/v2"`按原版本重建；`recorded_process_public_output`
按原审计Hash依次匹配v4、v3、v2、v1，不给旧终态追加新预览；Artifact读取按已提交版本重建并精确比较；
公开校验按`version`选择v1/v2/v3/v4闭合DTO。v3的常量、DTO与Schema不变，原v3用例改用`legacy_preview`继续覆盖；
无转义序列的流上v4与v3预览相同，只多`removed_escape_bytes=0`。Secret扫描仍覆盖整个原始归档双流。
回归见[预览合同](../../tests/processes/test_diagnostic_preview.py)、
[产品批准链](../../tests/product_config/test_process_diagnostic_preview.py)与
[投影边界](../../tests/trusted_actions/test_process_preview_projection.py)。

## 当前增量：v3尾部诊断预览（每流8 KiB）

> v3现只用于已审计历史；新结果见上一节v4。

**背景。** 2026-11-09 holdout part 1步数分析：v2每流只给前1024字节，Python Traceback的异常行和pytest
失败摘要都在流末尾，模型只能另发`read_artifact`读取日志。新结果改为
[`PublicProcessOutputSummaryV3`](../../src/harnessix/processes/public_output.py)
（`version=trusted-process-output/v3`，[Schema](../../spec/public-process-output-summary-v3.schema.json)）：

| 字段 | 约束 |
|---|---|
| `diagnostic_preview.<流>.text` | 归档流最后至多`MAX_PROCESS_TAIL_PREVIEW_STREAM_BYTES`（8192）字节，起点后移到完整UTF-8字符；可见性规则与v2相同：整个归档流须是可显示UTF-8，否则为`null` |
| `offset` | 新增：预览首字节在该流中的字节偏移，与归档分片`offset`同义；`offset+size_bytes ≤ persisted_bytes`，`text=null`时为0 |
| `size_bytes`、`truncated` | 同v2：`truncated`按已观察字节判断（`size_bytes < observed_bytes`），大于0的`offset`表示前面另有输出 |

8 KiB的取舍：常见Traceback和pytest失败摘要（short test summary加计数行）在数KB内；两流正文最多16 KiB，
最坏全部需JSON转义时约32 KiB，仍低于默认64 KiB单结果视图（ADR 0057）、默认`max_output_chars`
65536及1 MiB公开扫描预算（`secrets/publication.py`的`MAX_SCAN_BYTES`）；Secret扫描仍覆盖整个归档双流。
若宿主把单结果视图配置得比约34 KiB更小，大输出的命令结果可能超限，需要相应放宽。

兼容：v2与v1只用于已审计历史。`trusted_process_public_output(include_preview=True)`派生v3，
`legacy_preview=True`只重建v2；Owner重建（容器与宿主命令共用
[`recorded_process_public_output`](../../src/harnessix/processes/trusted_output.py)）按原审计Hash依次匹配v3、v2、v1，
不给旧终态追加新预览；Artifact读取按已提交版本重建并精确比较；公开校验按`version`选择v1/v2/v3闭合DTO。
v2的1024字节常量与Schema不变，原v2用例改用`legacy_preview`继续覆盖。回归见[预览合同](../../tests/processes/test_diagnostic_preview.py)、
[产品批准链](../../tests/product_config/test_process_diagnostic_preview.py)与
[投影边界](../../tests/trusted_actions/test_process_preview_projection.py)。

## 当前增量：经审计的有界诊断预览

> v2（1 KiB前缀）现只用于已审计历史；新结果见本文开头的v4。

**背景与目标。** R3旧候选四份报告的八次模型调用累计输入约5.4～5.8万Token；
Profile只返回元数据，模型另发`read_artifact`读取Base64日志。现在直接提供可显示的短诊断，
减少这类往返；不提高任务Token、期限、压缩阈值，不删基线、最终检查或Git反馈。
提示词不保证模型行为，离线通过也不证明完整真实质量通过。

### 契约与调用链

```mermaid
sequenceDiagram
    participant O as Process Owner
    participant E as Product Executor
    participant R as Router
    participant P as Output Provider
    participant S as Session与Artifact
    O->>E: 验真的Lease及持久流
    E->>R: v2公开输出与原v1归档Hash
    R->>R: 保留终态及输出Hash 不保存诊断正文
    P->>O: 重建同一规范归档
    P->>P: 按原审计Hash选择v2或历史v1
    P->>S: 完整正文保护后发布原归档
    S->>S: 原Session保护与v2 DTO校验
```

| 对象／字段 | 源码及约束 |
|---|---|
| `PublicProcessOutputSummaryV2` | [`public_output.py`](../../src/harnessix/processes/public_output.py)：`version=trusted-process-output/v2`，严格禁止额外字段；旧v1及Eval DTO不变 |
| `diagnostic_preview.stdout/stderr` | 各流`text`、`size_bytes`、`truncated`；最多1024 UTF-8字节，`truncated`按已观察字节判断，不等同于归档`complete` |
| `text=null` | 归档前缀含非法UTF-8或非显示控制字符时不替换字节、不展示伪造文本；模型仍可用原Artifact分页 |
| 原文档 | [`trusted_output.py`](../../src/harnessix/processes/trusted_output.py)：文档及Base64分片保持v1、原规范字节及SHA；多字节文本只在完整字符处截断 |
| 审计与恢复 | [`process_action.py`](../../src/harnessix/product_config/process_action.py)：新执行的预览进入原输出Hash；重建先匹配v2，再精确匹配历史v1，均不匹配则拒绝，无重新执行 |
| 读取与公开 | [`action_output_store.py`](../../src/harnessix/artifacts/action_output_store.py)按已提交版本重建并精确比较；[`public_outcomes.py`](../../src/harnessix/trusted_actions/public_outcomes.py)按版本选闭合DTO并核对计划、Hash |

核心流程为：`验真Owner流 → 构造原归档 → 派生v2预览 → 终态审计 → Owner重建与双Hash复核
→ 全归档二进制/Secret保护 → 原Session发布 → Artifact分页按相同版本回验`。
Secret扫描仍覆盖整个归档双流，包括预览之外及分片边界，不因预览截断而减少扫描。
取消、期限、输出损坏、Owner缺失或投影拒绝保留原效果语义，不刷新期限、不补写成功、不重放。
此处升版是公开Process输出DTO，不是归档格式、Agent Item或输入/执行权限合同的升版。

### 指令、测试与验收边界

共享[`agent_context.py`](../../src/harnessix/product_config/agent_context.py)升至v6：先用预览，截断、
null或诊断不足时再读日志；正文2745 UTF-8字节，仍小于原2751护栏。它不是自动跳过验证的规则。
三个新增测试文件覆盖UTF-8边界、控制字符、双流、公示字段/Hash篡改、原v1恢复、取消/期限、
Owner缺失、Secret跨分片及预览外拒绝；实际Product批准链和分页均有回归，不将模拟Owner当作容器验收。
本轮同一非editable安装包494项：492 PASS、2 FAIL；两项旧迁移测试在前一安装包同样失败，
原失败保留，不能据此宣称全套回归或商用通过。全量Schema检查的四项存量漂移同样保留；新v2与旧v1合同单测通过。
后继独立新候选已完成20 Trial，严格1/20、必需测试7/20，仍未通过；22份实际结果有预览，
但7项Trial仍读Artifact，不宣称节省输入。完整结果见[当前路线图](../roadmap.md#当前r3新候选完整20-trial已结束质量门禁未通过)。
R4仍须原期限只读重开及默认完整写链验收。

> **0.9.1f3收敛说明：** 旧`ProcessActionExecutor`、`ProcessAgentBridge`、`RunTestsAgentBridge`和
> Process Artifact发布器已物理删除；第10～12节、22.3、32.3和35.4只保留删除前设计的历史解释，不是当前调用链。
> 新运行统一经Trusted Action、Execution Plan、Process Supervisor/Owner执行。旧Session中的Process事件和旧Artifact
> 仍可只读解码，但审批、恢复和重放均被拒绝。

## 1. 模块摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/processes/`](../../src/harnessix/processes/) |
| 当前职责 | 定义固定Host Process工具与受监督进程合同，完成POSIX/Windows进程树所有权、pipe/PTY、stdin、输出脱敏与持久化、Lease/CAS、取消/超时/关闭及重启后保守恢复；向产品Action恢复扫描提供只读Active Lease清单 |
| 兼容职责 | 保留旧Process Session事件、Action状态枚举和旧Process Output Artifact的只读解码；不保留旧执行、审批或发布能力 |
| 非职责 | 不决定模型是否应运行命令，不替代Execution Plan审批，不提供OS文件/网络隔离，不拥有Action Journal或Session Store，不把进程退出码解释为测试/业务成功 |
| 上游调用者 | Trusted Action/Sandbox、Product Config固定Process与Eval Action、只读Git工具 |
| 下游依赖 | `execution`授权计划、`workspace`快照、`secrets`解析/脱敏、SQLite Lease Store、POSIX进程组、Windows Job Object/ConPTY |
| 主要持久状态 | Process Lease当前投影与完整快照事件；产品Action以Execution Plan/Action Audit/Lease/Artifact分层持有事实 |
| 当前产品状态 | 默认产品只条件广告宿主固定、强Container验证通过的`run_profile.<id>`；Eval通过专用Trusted Action组合复用POSIX Supervisor；任意模型`host.process`不进入产品目录 |
| 代码版本 | f2c公开意图与派生ProcessSpec绑定已验收；0.9.1f3删除旧Action Saga，Revision `a81868cae5b8092d565a6f465e8a9441b0e1c67b`已通过六实例全矩阵CI |

Process Runtime解决的不是“如何调用`subprocess`”，而是以下生产问题：命令何时被授权、由谁拥有完整进程树、
调用方取消或崩溃后谁负责回收、输出如何有界且不泄露Secret、重启后哪些事实可证明，以及何时必须报告
`unknown`而不是假定执行未发生。

## 2. 需求背景

Coding Agent执行命令具有比普通函数调用更复杂的生命周期：

- 目标进程可以创建后代、继承句柄、打开终端并在根进程退出后继续运行；
- Shell source、argv、cwd、环境和可执行文件解析共同决定实际效果；
- stdout/stderr可能无限输出、包含二进制、无效UTF-8和Secret；
- 调用方Task取消不等于内核进程已退出；
- 宿主崩溃后数字PID可能复用，不能作为跨重启控制权限；
- 命令已启动但结果未持久化时，自动重放可能重复写文件、发网络请求或执行迁移；
- Windows普通spawn后再加入Job Object存在后代在绑定前逃逸的竞态；
- PTY是终端字节流，不等价于三根普通pipe，尤其Windows ConPTY的EOF和关闭语义不同。

因此模块将“授权计划”“进程描述”“平台能力”“启动物化”“Owner控制”“输出证明”和“持久Lease”拆开，并让
每层都拥有可验证合同。

## 3. 设计目标与非目标

### 3.1 设计目标

1. **先授权后spawn**：Supervised链只消费精确有效的`ExecutionPlanV2`与Approval Checkpoint；
2. **稳定执行身份**：`ProcessSpec.process_id`、Plan fingerprint、Spec/Capability/Launch摘要一起进入Lease；
3. **进程树所有权**：POSIX以新Session/Process Group管理，Windows以不可breakaway Job Object管理；
4. **消除Windows归属窗口**：pipe模式挂起创建→加入Job→恢复，ConPTY在`CreateProcessW`属性中同时绑定Job；
5. **独立Owner**：Agent/App宿主不直接承担目标生命周期，私有控制管道断开时Owner主动收敛进程树；
6. **持久恢复**：Lease使用CAS状态和append-only快照事件；重启只消费HMAC回执，不凭PID猜测；
7. **有界I/O**：stdin单帧、累计输入、输出持久前缀、控制帧和终端尺寸均有显式上限；
8. **Secret零持久明文**：Secret只经内存启动帧注入，输出先流式脱敏再计量、摘要和写盘；
9. **真实终态**：退出、启动失败、清理失败和未知效果分开，非零returncode不等于运行时失败；
10. **兼容历史数据**：0.5 Process Session事件和Artifact保持可读，但不再批准、恢复或执行；
11. **跨平台合同一致**：macOS/Linux和Windows共享Spec/Lease语义，平台差异由Capability与Owner实现显式表达。

### 3.2 明确非目标

- 不默认向模型开放任意Shell或argv；
- 不把cwd、进程组或Job Object当作文件系统/网络Sandbox；
- 不阻止POSIX目标主动`setsid`、使用内核漏洞或访问当前用户可访问资源；
- 不提供CPU、内存、PID或网络资源隔离；这些由Container Sandbox/cgroup等能力负责；
- 不根据命令退出码判断测试通过、构建成功或业务正确；
- 不允许重启后按历史PID发送信号、重新发送stdin或自动重放命令；
- 不提供远端执行池、分布式Lease、终端多客户端复用或WebSocket传输；
- 不统一迁移0.5兼容Action链与0.7 Supervised链为同一产品入口；
- 不保证恶意同UID进程无法读取状态库、替换输出或取得Owner token；
- 不承诺普通宿主Process达到`container_strong`隔离级别。

## 4. 当前执行链与历史兼容边界

模块中存在固定Host Runtime与Supervised Runtime两层执行能力；旧Agent/Action Saga只剩事件与Artifact读取合同：

```mermaid
flowchart TB
    subgraph Legacy[0.5 固定宿主Process兼容链]
        LReq[ProcessRequest] --> LRuntime[HostProcessRuntime POSIX]
        LRuntime --> LResult[ProcessResult/Base64有界双流]
    end
    subgraph Saga[0.5 Agent + Action Plane Saga 已删除]
        Tool[host.process / run_tests] --> Bridge[ProcessAgentBridge]
        Bridge --> Journal[(Action Journal唯一审批)]
        Journal --> Executor[ProcessActionExecutor]
        Executor --> LRuntime
        LResult --> Artifact[Process Output Artifact]
        Journal --> Session[Session受限投影]
    end
    subgraph Supervised[0.7 跨平台监督链]
        Plan[ExecutionPlanV2] --> Spec[ProcessSpec]
        Spec --> Supervisor[POSIX/Windows Supervisor]
        Supervisor --> Lease[(Process Lease Store)]
        Supervisor --> Owner[独立Process Owner]
        Owner --> Tree[Process tree + pipe/PTY]
        Owner --> Files[脱敏输出 + HMAC Receipt]
        Files --> Supervisor
    end
    Supervised --> Container[ContainerProcessRuntime复用]
```

### 4.1 0.5固定宿主链

[`HostProcessRuntime`](../../src/harnessix/processes/runtime.py)只支持POSIX、固定cwd、宿主预注册程序表、显式环境、
pipe双流和单个前台调用。它在同一进程内持有目标句柄，没有独立Lease Store；崩溃后的效果由Action Journal标记
`UNKNOWN`并进入人工处置。

### 4.2 0.5 Agent/Action Saga（历史）

删除前的[`ProcessActionExecutor`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/action_executor.py)、
[`ProcessAgentBridge`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/agent_runtime.py)和Session投影复用通用Action Plane。Action Journal
曾以Action Journal作为唯一审批和执行事实，Session只保存受限镜像。当前源码不再包含该链，新运行不能创建对应事件。

### 4.3 0.7 Supervised链

[`PosixProcessSupervisor`](../../src/harnessix/processes/supervisor.py)和
[`WindowsProcessSupervisor`](../../src/harnessix/processes/supervisor.py)消费`ExecutionPlanV2`、持久`ProcessLease`，
以独立Owner、输出文件和签名回执实现跨平台进程树监督。Container运行时也复用此Owner生命周期。

### 4.4 当前收口边界

固定Host Runtime不是默认模型工具；Supervised链由受信产品Action经`trusted_actions + ExecutionPlanV2 +
ProcessSupervisor`统一路由。旧Agent Bridge已删除，任何新增能力不得复制审批或恢复状态机。

## 5. 模块上下文与信任边界

```mermaid
flowchart LR
    Model[模型/客户端] --> Agent[Agent Runtime]
    Agent --> PublicTool[受限Tool定义]
    PublicTool --> Policy[Policy/Approval]
    Policy --> Plan[Execution Plan]
    Plan --> Proc[Process Runtime]
    Secret[Secret Provider] --> Proc
    Workspace[Workspace Snapshot] --> Proc
    Proc --> OS[POSIX / Windows]
    Proc --> Lease[(Lease Store)]
    Proc --> Output[(私有输出/Receipt)]
    Output --> Artifact[受控Artifact/公开摘要]
    OS --> Target[目标程序/容器客户端]
```

### 5.1 可信输入

| 输入 | 必须由谁提供 | Process模块如何核对 |
|---|---|---|
| Tool风险与效果 | 宿主Registry/Trusted Action Binding | 兼容链固定HIGH、NON_IDEMPOTENT_WRITE、审批和幂等；新链消费Plan |
| `ExecutionPlanV2` | 受信Planner + Store | Approval、Workspace、Capability、环境、Secret和Spec逐层比较 |
| `ProcessSpec` | 受信Tool/Container Planner | 自摘要、模式形状、预算和Capability检查 |
| Workspace根 | 宿主映射 | `verify_workspace_snapshot`后构造绝对cwd |
| 环境 | 宿主配置 | 不继承父环境；按平台计算摘要并与Launch Binding比较 |
| Secret值 | Secret Provider | 名称/版本/目标与Plan匹配后注入；不写Plan/Lease/Receipt |
| Capability | 平台Probe | spawn前重算实现摘要并与Supervisor冻结能力比较 |
| Owner回执 | 独立Owner | Process ID、Owner identity和HMAC-SHA256验证 |

### 5.2 禁止旁路

- 未持久或未批准的Plan不能直接传入spawn私有实现；
- 数字PID不能成为重启后的控制句柄；
- Session里的Process审批Item不能直接授权Executor；
- 模型不能提供环境、Secret值、可执行路径映射或Sandbox级别；
- Container客户端退出不能直接解释为容器工作负载已清理；
- 输出文件不能不经Lease摘要校验直接发布给模型；
- 非零returncode不能被Action执行器改写为传输失败。

## 6. 包结构与阅读顺序

生产包共5,579行，建议按责任簇阅读，而不是按文件名排序。

### 6.1 0.7 Supervised主链

| 顺序 | 文件 | 关键符号 | 阅读目的 |
|---:|---|---|---|
| 1 | [`supervision_contracts.py`](../../src/harnessix/processes/supervision_contracts.py) | `ProcessSpec`、`ProcessCapabilityProbe`、`ProcessLaunchBinding`、`ProcessLease` | 理解稳定身份、状态和不变量 |
| 2 | [`supervision_planner.py`](../../src/harnessix/processes/supervision_planner.py) | `build_process_spec`、`build_process_launch_binding`、`prepare_process_lease` | 理解Plan、能力、环境和Lease如何绑定 |
| 3 | [`supervision_store.py`](../../src/harnessix/processes/supervision_store.py) | `SQLiteProcessLeaseStore` | 理解CAS、事件和损坏检查 |
| 4 | [`owner_protocol.py`](../../src/harnessix/processes/owner_protocol.py) | `ProcessOwnerStart`、`ProcessOwnerCommand` | 理解内存控制帧及I/O预算 |
| 5 | [`owner_receipt.py`](../../src/harnessix/processes/owner_receipt.py) | `ProcessOwnerReceipt`、`sign_owner_receipt`、`read_owner_receipt` | 理解HMAC、原子发布和恢复证据 |
| 6 | [`owner_output.py`](../../src/harnessix/processes/owner_output.py) | `CapturedProcessOutput` | 理解先脱敏、后计量、摘要和落盘 |
| 7 | [`supervisor_capabilities.py`](../../src/harnessix/processes/supervisor_capabilities.py) | `probe_posix_process_capability`、`probe_windows_process_capability` | 理解平台Owner能力如何绑定解释器、实现模块和PTY证据 |
| 8 | [`supervisor.py`](../../src/harnessix/processes/supervisor.py) | `SupervisedProcess`、`PosixProcessSupervisor`、`WindowsProcessSupervisor` | 跟随计划复核、启动、控制和reconcile |
| 9 | [`owner_standby.py`](../../src/harnessix/processes/owner_standby.py) | `deliver_owner_start`、`OwnerStandby`、`spawn_posix_owner` | 理解Start帧交给哪个Owner、待命Owner何时丢弃（ADR 0168 D6） |
| 10 | [`posix_owner.py`](../../src/harnessix/processes/posix_owner.py) | `_Owner` | 理解Session/Process Group、selector、TERM/KILL和回执 |
| 11 | [`windows_job.py`](../../src/harnessix/processes/windows_job.py) | `WindowsJobObject` | 理解挂起归属和kill-on-close |
| 12 | [`windows_conpty.py`](../../src/harnessix/processes/windows_conpty.py) | `spawn_conpty`、`WindowsConPtyProcess` | 理解ConPTY与Job原子属性、EOF和resize |
| 13 | [`windows_owner.py`](../../src/harnessix/processes/windows_owner.py) | `_Owner` | 理解Windows有界队列和Job生命周期 |

### 6.2 0.5兼容与Agent Saga

| 顺序 | 文件 | 关键符号 | 阅读目的 |
|---:|---|---|---|
| 1 | [`contracts.py`](../../src/harnessix/processes/contracts.py) | `ProcessRequest`、`ProcessLimits`、`ProcessStream`、`ProcessResult` | 理解旧POSIX结果合同 |
| 2 | [`capture.py`](../../src/harnessix/processes/capture.py) | `CaptureProtocol` | 理解旧双流有界内存捕获 |
| 3 | [`runtime.py`](../../src/harnessix/processes/runtime.py) | `HostProcessRuntime` | 理解固定程序、环境、取消和组回收 |
| 4 | [`action_executor.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/action_executor.py) | `ProcessActionExecutor`、`process_action_tool` | 理解Action Journal准入和UNKNOWN |
| 5 | [`bridge_contracts.py`](../../src/harnessix/processes/bridge_contracts.py) | `AgentProcessCallPlan` | 理解Thread/Turn/Call到Action的稳定身份 |
| 6 | [`agent_bridge.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/agent_bridge.py) | `prepare_process_action`、`process_snapshot_matches` | 理解确定性Action构造与跨库核对 |
| 7 | [`session_projection.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/session_projection.py) | `process_approval_request`、`process_action_state` | 理解Action事实到Session的只读投影 |
| 8 | [`agent_runtime.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/agent_runtime.py) | `ProcessAgentBridge` | 理解prepare/decide/sync/observe Saga |
| 9 | [`output_artifact.py`](../../src/harnessix/processes/output_artifact.py) | `ProcessOutputDocument` | 理解旧ProcessResult的二进制安全Artifact |
| 10 | [`test_contracts.py`](../../src/harnessix/processes/test_contracts.py)、[`test_profiles.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/test_profiles.py) | `TestProfile`、`RunTestsAgentBridge` | 理解模型仅选Profile的测试入口 |

## 7. 公共合同与Schema

### 7.1 0.5兼容合同

| 合同 | 版本 | Schema | 作用 |
|---|---|---|---|
| `ProcessRequest` | 结构v1 | [`process-request-v1`](../../spec/process-request-v1.schema.json) | 固定程序别名、argv与时限 |
| `ProcessLimits` | 结构v1 | [`process-limits-v1`](../../spec/process-limits-v1.schema.json) | 捕获、输出停止、TERM宽限和pipe排水预算 |
| `ProcessStream` | 结构v1 | [`process-stream-v1`](../../spec/process-stream-v1.schema.json) | Base64捕获前缀、观察摘要、截断与EOF |
| `ProcessResult` | `host-process-result/v1` | [`process-result-v1`](../../spec/process-result-v1.schema.json) | PID、returncode、停止/终止事实和双流 |
| `AgentProcessCallPlan` | `agent-host-process/v1` | [`agent-process-call-plan-v1`](../../spec/agent-process-call-plan-v1.schema.json) | Agent调用、Action、主体和批准的稳定跨库身份 |
| `ProcessOutputDocument` | `process-output/v1`摘要+chunk | [`process-output-document-v1`](../../spec/process-output-document-v1.schema.json) | 旧Action结果捕获前缀的规范JSONL Artifact |

### 7.2 0.7 Supervised合同

| 合同 | `spec_version` | Schema | 作用 |
|---|---|---|---|
| `ProcessSpec` | `harnessix.process-spec/v1` | [`process-spec-v1`](../../spec/process-spec-v1.schema.json) | 命令、终端、I/O、生命周期和预算 |
| `ProcessCapabilityProbe` | `harnessix.process-capability/v1` | [`process-capability-v1`](../../spec/process-capability-v1.schema.json) | 平台Owner能力及实现摘要 |
| `ProcessLaunchBinding` | `harnessix.process-launch-binding/v1` | [`process-launch-binding-v1`](../../spec/process-launch-binding-v1.schema.json) | Plan到实际Process物化的摘要 |
| `ProcessLease` | `harnessix.process-lease/v1` | [`process-lease-v1`](../../spec/process-lease-v1.schema.json) | 持久状态、Owner身份、deadline和输出证明 |
| `ProcessOutputObservation` | 结构v1 | [`process-output-observation-v1`](../../spec/process-output-observation-v1.schema.json) | 脱敏后观察流与持久前缀摘要 |
| `ProcessOwnerStart` | `harnessix.process-owner-start/v1` | [`process-owner-start-v1`](../../spec/process-owner-start-v1.schema.json) | Supervisor到Owner的一次启动帧 |
| `ProcessOwnerCommand` | `harnessix.process-owner-command/v1` | [`process-owner-command-v1`](../../spec/process-owner-command-v1.schema.json) | stdin/close/resize/stop控制帧 |
| `ProcessOwnerReceipt` | `harnessix.process-owner-receipt/v1` | [`process-owner-receipt-v1`](../../spec/process-owner-receipt-v1.schema.json) | Owner运行/终态签名证据 |

所有Process/Supervision合同均禁止额外字段、冻结、严格类型并拒绝NaN/Infinity。Schema只是边界格式；运行权限仍
来自Execution Plan或Action Journal，不来自“能构造一个合法ProcessSpec”。

## 8. 0.5 `ProcessRequest`与`ProcessResult`

### 8.1 请求和宿主限制

| 字段/限制 | 当前边界 | 说明 |
|---|---:|---|
| `program` | 1～64规范字符 | 是宿主预注册别名，不是任意路径 |
| `arguments` | 最多128项、UTF-8合计≤65536字节 | 不得含NUL，`repr`隐藏但会进入Action请求 |
| `timeout_seconds` | `0 < t ≤ 3600` | 还必须≤宿主`max_timeout_seconds` |
| 每流捕获 | 默认24576，最大1 MiB | stdout/stderr分别保留前缀 |
| 观察输出停止阈值 | 默认8 MiB，最大64 MiB | 双流观察合计达阈值即停止 |
| TERM宽限 | 默认0.2秒，最大5秒 | 之后升级SIGKILL |
| pipe排水 | 默认0.5秒，最大5秒 | 超时强制关读端，`eof=False` |

### 8.2 Result语义

`ProcessResult`包含PID、真实returncode、`stop_reason`、`termination`、双流与耗时。`ProcessStream`要求：

- Base64必须规范编码；
- 解码长度等于`captured_bytes`；
- `observed_bytes >= captured_bytes`；
- `truncated`精确表示观察量大于捕获量；
- 若观察量等于捕获量，正文SHA-256必须等于`observed_sha256`；
- `cleanup_failed`必须且只能对应`termination="failed"`。

Action执行成功只表示进程调用生命周期已得到确定结论。returncode为非零、超时或被取消仍可形成确定
`ProcessResult`；测试是否通过由上层Profile根据`stop_reason == exited && returncode == 0`判断。

## 9. 0.5 `HostProcessRuntime`

### 9.1 构造绑定

构造器只在POSIX可用，并冻结：

- 绝对且存在的cwd，其设备号和inode；
- 1～32个命名程序，每个必须是绝对、存在、普通、可执行文件；
- 程序设备号、inode、大小、mtime、ctime和mode；
- 明确环境映射，键只能来自固定allowlist，默认仅`PATH/LANG/LC_ALL`；
- 环境值不得含NUL，总计≤8192字节；
- `ProcessLimits`。

上述完整绑定生成`binding_fingerprint`并进入Action Tool版本。每次spawn前重新核对cwd和程序文件身份；不搜索
模型提供的PATH来选择主程序，不继承父进程环境/stdin，不使用Shell。

### 9.2 正常与停止时序

```mermaid
sequenceDiagram
    participant C as 受信调用方
    participant R as HostProcessRuntime
    participant A as asyncio transport
    participant G as POSIX Process Group
    participant O as CaptureProtocol
    C->>R: run(ProcessRequest, CancelToken)
    R->>R: strict请求、program、预算、文件身份复核
    R->>A: subprocess_exec(shell=false, close_fds, start_new_session)
    A->>G: 启动目标与后代
    G-->>O: stdout/stderr bytes
    O->>O: 保留有界前缀、累计摘要
    alt 正常退出
        A-->>R: process_exited
    else timeout/cancel/close/output/io
        R->>R: 记录首个stop reason
    end
    R->>G: SIGTERM，宽限后必要时SIGKILL
    R->>O: 等待pipe排水；超时强制关闭
    R-->>C: ProcessResult
```

### 9.3 取消与并发

- 单实例同时最多一个活动运行；不排队，第二个调用返回`process_busy`；
- Deadline从准入开始计算，包含spawn前等待；
- `CancelToken`取消会停止并排空内部Task，然后返回`cancelled`结果；
- 调用方Task取消会先停止和排空，再重新抛出`CancelledError`；
- `aclose`拒绝新调用，停止活动组且重复关闭幂等；
- `_settle`等待直接子进程回收，不把协程取消传播到不可中断内核清理；
- 组终止成功后只等asyncio回收；失败后备只发原进程组信号，不通过Transport/Popen抢先`waitpid`或新增裸PID控制。
  [完整竞争复现、时序与测试映射](../changes/m09-r1-single-child-reaper.md)保留真实255失败与原失败关闭语义；
- 组终止失败会返回`cleanup_failed/failed`并熔断该Runtime实例。

### 9.4 兼容链限制

POSIX进程组不是安全容器：目标可主动脱组，宿主被`SIGKILL`时没有持久Owner接管，数字PID不可在重启后安全
控制。该链的硬退出恢复只能由Action Journal报告`UNKNOWN`和人工处置，不能声称已清理全部后代。

## 10. 0.5 Action Plane准入（历史）

[`process_action_tool`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/action_executor.py)注册固定合同：

| 属性 | 值 |
|---|---|
| Tool | `host.process` |
| Effect | `NON_IDEMPOTENT_WRITE` |
| Risk | `HIGH` |
| 幂等键 | 强制 |
| Approval | 强制 |
| Reconciliation | 不支持，未知效果进入人工处置 |
| Tool version | `host-process-action/v1.<binding_fingerprint>` |

`ProcessActionExecutor`每次通过工厂获得独立`HostProcessRuntime`，避免并发Action共享单活动槽。执行前再次核对
持久Tool描述、绑定fingerprint、风险和审批能力。当前兼容执行器拒绝`secret_refs`，因为旧Runtime没有Secret
Provider绑定。

```mermaid
flowchart TD
    Submit[ActionRequest持久化] --> Policy{Policy}
    Policy -->|deny| Denied[DENIED]
    Policy -->|require| Approval[PENDING_APPROVAL]
    Approval -->|approved| Ready[READY]
    Ready --> Worker[独立Action Worker]
    Worker --> Runtime[新HostProcessRuntime]
    Runtime --> Evidence{清理+双流EOF完整?}
    Evidence -->|是| Succeeded[Action SUCCEEDED<br/>returncode仍在ProcessResult]
    Evidence -->|否| Unknown[Action UNKNOWN]
    Unknown --> Manual[MANUAL_INTERVENTION<br/>不按PID重放/终止]
```

`FAILED`用于已证明没有启动的合同、绑定、Secret或启动错误；已启动后证据不完整必须`UNKNOWN`。Action Worker或
宿主硬退出导致RUNNING Lease过期时，通用Journal同样转`UNKNOWN`，不回READY。

## 11. Agent Process跨库Saga（历史）

### 11.1 唯一审批权威

Agent Session和Action Journal没有全局事务。进程Action以Action Journal的`ApprovalRecord`为唯一执行许可；
Session中的`ProcessApprovalRequestContent`只是用于UI、Replay和Turn状态的受限投影，不能传给Executor。

### 11.2 稳定身份

[`AgentProcessCallPlan`](../../src/harnessix/processes/bridge_contracts.py)绑定：

- Thread、Turn、Call和绝对Workspace；
- Agent ToolCall fingerprint与稳定request ID；
- Action UUIDv5、Action request fingerprint和Tool版本；
- Host binding fingerprint和Principal fingerprint；
- 稳定幂等键；
- program、argv摘要和timeout；
- 完整Agent展示计划的`approval_fingerprint`。

Action ID与幂等键都从同一规范身份派生。同一Thread/Turn/Call、Workspace、Tool、参数、主体和Host binding重建
得到同一Action；任一授权事实改变都会产生不同身份。

### 11.3 双指纹语义

| 指纹 | 绑定对象 | 用途 |
|---|---|---|
| `plan.approval_fingerprint` | 完整`AgentProcessCallPlan` | Session审批请求展示和完整调用归属 |
| `plan.action_fingerprint` | 原`ActionRequest` | Action Journal的实际ApprovalRecord |

Session请求要求自己的`request_fingerprint == approval_fingerprint`；一旦决定存在，又要求
`decision.request_fingerprint == action_fingerprint`。这避免把UI投影指纹误当成Executor许可。

### 11.4 正常Saga

```mermaid
sequenceDiagram
    participant K as Agent Runtime
    participant B as ProcessAgentBridge
    participant J as Action Journal
    participant S as Session Store
    participant W as Action Worker
    K->>B: prepare(ToolCall, Scope)
    B->>B: 确定性构造Action与AgentProcessCallPlan
    B->>J: submit(ActionRequest)
    J-->>B: PENDING_APPROVAL Snapshot
    B-->>K: Session审批投影
    K->>S: 持久WAITING_APPROVAL
    K->>B: decide(ApprovalDecision)
    B->>J: 先写唯一Action ApprovalRecord
    J-->>B: READY/DENIED
    B-->>K: 镜像同一决定
    K->>S: 持久WAITING_ACTION或拒绝终态
    W->>J: claim/execute host.process
    K->>B: observe一次
    B->>J: get(Action)
    B-->>K: 等待状态或终态+ProcessResult
    K->>S: 原子提交状态、ToolResult和可选Artifact
```

### 11.5 崩溃与取消

- Action提交成功、Session审批Item未写：重启以稳定身份重取同一Action并补投影；
- Action决定已写、Session仍待批准：`sync_decision`只读权威决定，不再提交第二份批准；
- 同决定并发提交幂等，不同决定由Journal事务一胜一冲突；
- Agent取消WAITING状态只终止Turn等待，不撤销Action批准、不删除READY、不声称RUNNING进程已停止；
- `observe`每次只读取一次Action，不在Bridge内轮询、执行或把UNKNOWN回READY；
- RUNNING/RECONCILING过期由Action Journal产生带`lease_expired`的UNKNOWN结果；
- UNKNOWN/MANUAL_INTERVENTION不会恢复模型循环或重放命令。

## 12. `run_tests`旧受控前端（历史）

[`RunTestsAgentBridge`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/test_profiles.py)不向模型暴露命令或argv，只接受：

```json
{"profile":"unit"}
```

宿主预注册并排序最多32个`TestProfile`，每项固定名称、说明、program、arguments和timeout。构造时验证Profile程序
存在于底层`ProcessActionExecutor`白名单、timeout不超过Host限制、Workspace与执行器一致。模型选择Profile后才
由受信Bridge转换为`ProcessRequest`，再复用同一Action审批、Worker和Artifact链。

```mermaid
flowchart LR
    Model[模型 profile名] --> Public[RunTestsInput]
    Profiles[宿主TestProfiles] --> Resolve[解析]
    Public --> Resolve
    Resolve --> Request[固定ProcessRequest]
    Request --> Saga[Process Agent Saga]
    Saga --> Result[ProcessResult]
    Result --> Judge{exited且returncode=0?}
    Judge -->|是| Pass[passed=true]
    Judge -->|否且生命周期确定| Fail[passed=false]
    Judge -->|效果不确定| Unknown[unknown，不伪装测试失败]
```

这是0.5兼容链最适合模型的命令入口；它仍以宿主权限运行，不能替代Container Sandbox。历史Eval新运行已经由下述f2c适配替代该Bridge/Worker链。

### 12.1 Eval Trusted Action对Process Supervisor的复用

[`product_config/eval_action.py`](../../src/harnessix/product_config/eval_action.py)保留相同公开合同`run_tests {profile}`，但不再构造旧`ProcessRequest`或Action Journal记录。宿主先冻结Launcher、Profile、Workspace Snapshot、Supervisor Capability、环境和`host_guarded + network=full`Sandbox证据；Router批准的公开Profile通过`intent_arguments`绑定，完整argv只由受信Profile确定性派生为`ProcessSpec`。

`build_process_launch_binding`默认仍要求`ExecutionPlan.intent.arguments == ProcessSpec`，保证现有Container与Host调用无变化；只有显式传入`intent_arguments`的受信适配器才能证明“公开意图”和“派生物化”之间的关系。错误Profile、Workspace、Capability、Sandbox、Environment或资源摘要在启动前失败关闭。Process ID等于Execution Plan ID，因此同Plan不能生成第二个Lease。

```mermaid
flowchart LR
    Model[模型固定Profile] --> Intent[公开Action Intent]
    Host[Launcher + Profile + Capability] --> Derive[派生ProcessSpec]
    Intent --> Router[Trusted Action Router]
    Router --> Approval[Execution Approval]
    Approval --> Bind[Process Launch Binding]
    Derive --> Bind
    Bind --> Supervisor[POSIX Supervisor]
    Supervisor --> Lease[(Process Lease + Output)]
    Lease --> Artifact[确定性passed投影]
```

测试正常退出但returncode非零时，可信Action本身成功而`passed=false`；超时、取消、输出限制、启动或清理失败保持Process失败/UNKNOWN语义。Router终态响应丢失后，恢复只读取同一Lease与输出并补Session投影；`reconcile`发现Lease不存在时返回`process_not_started`，绝不借恢复机会首次启动。

## 13. `ProcessSpec`设计

### 13.1 字段

| 字段 | 类型/边界 | 语义 |
|---|---|---|
| `process_id` | UUID | 稳定运行身份；同一ID禁止第二次spawn |
| `invocation` | `argv/posix_sh/cmd/powershell` | 显式调用模式，不自动猜Shell |
| `argv` | 最多128项、合计≤64 KiB | `argv`模式唯一命令载荷；每项非空且无NUL |
| `shell_source` | 可选、≤64 KiB | Shell模式唯一命令载荷；必须非空白且无NUL |
| `terminal` | `pipe/pty` | I/O端口形态 |
| `stdin` | `closed/pipe` | 默认关闭；pipe必须有正输入预算 |
| `lifecycle` | `foreground/background` | 持久语义标签和上层等待选择 |
| `timeout_seconds` | `0 < t ≤ 86400` | 生成带时区deadline |
| `output_bytes` | 1～64 MiB | stdout+stderr共享持久前缀预算 |
| `input_bytes` | 0～1 MiB | 累计接受的stdin预算 |
| `columns/rows` | 20～1000 / 5～1000 | PTY初始尺寸；pipe中仍为合同字段但不使用 |
| `digest` | SHA-256 | 除digest外完整Spec规范摘要 |

### 13.2 调用形状

```mermaid
flowchart TD
    Mode{invocation}
    Mode -->|argv| Argv[必须非空argv<br/>shell_source必须无]
    Mode -->|posix_sh/cmd/powershell| Shell[shell_source必须非空<br/>argv必须空]
    Argv --> Input{stdin}
    Shell --> Input
    Input -->|closed| Zero[input_bytes=0]
    Input -->|pipe| Positive[input_bytes>0]
    Zero --> Digest[digest自校验]
    Positive --> Digest
```

Shell source原文进入Spec和Execution Plan批准。POSIX固定物化为`/bin/sh -c source`；Windows固定物化为
`cmd.exe /d /s /c source`或`powershell.exe -NoLogo -NoProfile -NonInteractive -Command source`，不由模型拼接
前缀。

## 14. Capability与实现证明

### 14.1 `ProcessCapabilityProbe`

| 平台 | Owner backend | 调用模式 | PTY |
|---|---|---|---|
| POSIX | `posix_session` | `argv`、`posix_sh` | 当前实现声明支持 |
| Windows | `windows_job_object` | `argv`、`cmd`、`powershell` | 仅真实系统Build/API满足ConPTY时支持 |

所有Probe固定支持pipe、background、process tree和`atomic_containment=True`，并绑定`implementation_digest`。
Digest自身还覆盖完整Capability字段。

### 14.2 实现摘要

POSIX摘要包含当前Python可执行文件的路径、设备、inode、大小、mtime及Owner/协议/回执/Supervisor相关模块正文
摘要。Windows摘要包含Python、`cmd.exe`、`powershell.exe`路径/大小/mtime及Windows Job/ConPTY/Owner相关模块。
每次spawn前重新探测；安装或关键实现发生变化必须重新规划Execution Plan。

当前Windows Probe是全量能力探测：即使只计划`argv`，缺少受信`cmd.exe`或`powershell.exe`也会使实现摘要不可
证明。POSIX摘要当前没有绑定`/bin/sh`文件身份，这是受控Shell路径的已知缺口。

## 15. `ProcessLaunchBinding`

Launch Binding将抽象批准计划继续绑定到实际物化：

| 字段 | 绑定内容 |
|---|---|
| `kind` | `host`或`container` |
| `platform` | 当前Process Capability平台 |
| `plan_fingerprint` | 完整Execution Plan身份 |
| `intent_arguments_digest` | Plan Intent参数摘要 |
| `process_spec_digest` | 实际启动Spec摘要 |
| `capability_digest` | 当前Owner能力摘要 |
| `environment` | 实际普通环境名称和值摘要 |
| `digest` | 完整Launch Binding自摘要 |

Host绑定要求Plan Intent参数逐字段等于`ProcessSpec`、Plan v2 Provider证据等于Process Capability、环境等于
Plan环境，且不能使用`container_strong`计划。Container绑定允许外层Spec是由受信Container Builder物化的
Docker客户端命令，但要求计划为`container_strong`，后续由Sandbox同时核对内层ContainerExecutionSpec。

## 16. Process Lease数据模型

### 16.1 不可变绑定

[`process_lease_binding`](../../src/harnessix/processes/supervision_contracts.py)定义迁移过程中永不改变的字段：

- process/plan ID与Plan fingerprint；
- Process Spec、Capability、Launch Binding摘要；
- foreground/background生命周期；
- 256位随机Owner token；
- 带时区deadline。

PID、Owner identity、时间、输出和终态是观察事实，可随相邻sequence推进，但不能改变执行授权。

### 16.2 重点字段

| 字段 | 语义与约束 | 敏感性 |
|---|---|---|
| `state` | prepared/starting/running/stopping/exited/failed/unknown | 低基数状态 |
| `sequence` | 从0开始，每次Store迁移+1 | CAS版本 |
| `owner_token` | 32字节随机hex，HMAC key | 高敏感；`repr=False`但会写入Lease JSON |
| `owner_identity` | 每次Owner随机32字节hex | 只与同一Owner回执匹配 |
| `pid` | 目标根进程观察值 | 不是恢复控制权限 |
| `deadline` | 计划时限的UTC/带时区时间 | Owner独立执行超时 |
| `stdout/stderr` | 脱敏后完整观察与持久前缀摘要 | 不含正文 |
| `returncode` | 仅`exited`允许 | Windows可为DWORD范围，POSIX可负信号值 |
| `stop_reason` | 终态原因 | unknown只允许host_lost/cleanup_failed/unknown |

### 16.3 运行身份完整性

`owner_identity + pid + started_at`只能全部存在或全部缺失：

- `running/stopping/exited`必须完整存在；
- `prepared/starting/failed`不得存在；
- `unknown`可带完整运行身份，也可在启动事实不可证明时全部缺失；
- `exited/failed/unknown`必须同时有`finished_at`和`stop_reason`；
- `failed`只表示确定未启动，原因固定`launch_failed`。

## 17. Lease状态机

```mermaid
stateDiagram-v2
    [*] --> prepared
    prepared --> starting
    prepared --> failed
    prepared --> unknown
    starting --> running
    starting --> exited
    starting --> failed
    starting --> unknown
    running --> running: 输出进度回执
    running --> stopping: cancel/close
    running --> exited
    running --> unknown
    stopping --> stopping: 输出进度回执
    stopping --> exited
    stopping --> unknown
    exited --> [*]
    failed --> [*]
    unknown --> [*]
```

| 当前状态 | 允许后继 | 说明 |
|---|---|---|
| `prepared` | starting/failed/unknown | Lease已持久，Owner尚未证明启动 |
| `starting` | running/exited/failed/unknown | 快速命令可在Supervisor看到running前直接退出 |
| `running` | running/stopping/exited/unknown | 同状态迁移保存输出进度 |
| `stopping` | stopping/exited/unknown | 保留停止意图，running回执不能倒退状态 |
| 终态 | 无 | 不重开，不用同一process ID再次执行 |

Owner Receipt有自己的sequence；Lease sequence记录Store事件顺序。`SupervisedProcess`在当前句柄内忽略不递增的
Owner Receipt，并把新回执转换为相邻Lease sequence。

## 18. SQLite Process Lease Store

### 18.1 表结构

```mermaid
erDiagram
    PROCESS_STORE_METADATA {
        TEXT key PK
        TEXT value
    }
    PROCESS_LEASES {
        TEXT process_id PK
        TEXT plan_id
        TEXT plan_fingerprint
        TEXT state
        INTEGER sequence
        TEXT payload
    }
    PROCESS_LEASE_EVENTS {
        TEXT process_id PK,FK
        INTEGER sequence PK
        TEXT state
        TEXT payload
    }
    PROCESS_LEASES ||--|{ PROCESS_LEASE_EVENTS : "完整快照事件"
```

Store Schema版本为`2`。初始化使用SQLite WAL、`synchronous=FULL`、外键、5秒busy timeout；POSIX父目录和DB
分别chmod为0700/0600。未知Schema返回`process_store_version`。

### 18.2 创建与CAS迁移

```text
create(lease):
    require state=prepared and sequence=0
    BEGIN IMMEDIATE
    if process_id absent:
        insert current row and event 0 atomically
    elif every indexed field and payload identical:
        idempotent success
    else:
        process_lease_conflict

transition(before, after):
    require immutable binding unchanged
    require after.sequence = before.sequence + 1
    require state edge allowed
    BEGIN IMMEDIATE
    require database current row == complete before snapshot
    update current row with expected sequence
    append full after snapshot event
    COMMIT
```

### 18.3 读取完整性

`load/active`不只解析payload，还交叉核对：

- 冗余process ID、plan ID、Plan fingerprint、state和sequence；
- 当前sequence对应事件必须存在；
- 最新事件state和payload必须与当前投影完全相等；
- Process Lease严格合同和跨字段状态不变量。

因此篡改冗余state不能从`active()`隐藏待恢复进程。当前实现只验证**最新事件**，不扫描全部历史sequence或维护
事件Hash Chain；更早事件的删除/篡改不会在普通`load`时被发现。

## 19. Supervised启动主流程

```mermaid
sequenceDiagram
    participant C as Trusted Consumer
    participant S as ProcessSupervisor
    participant E as Execution/Workspace/Secret
    participant L as Lease Store
    participant O as Owner Worker
    participant T as Target Process
    C->>S: start(plan v2, spec, capability, current facts)
    S->>E: approval + capability re-probe + workspace + env + secret复核
    S->>L: require process_id不存在
    S->>S: 构造Launch Binding、Lease、OwnerStart
    S->>L: create prepared/0
    S->>S: 创建私有run目录
    S->>L: prepared/0 → starting/1
    S->>O: 启动Owner并经匿名管道发送Start JSONL
    O->>T: 建立进程树归属后spawn/exec
    O->>O: 输出先脱敏并fsync
    O->>O: 原子发布HMAC running receipt
    S->>O: 读取并验证receipt
    S->>L: starting → running（CAS）
    S-->>C: SupervisedProcess句柄
```

### 19.1 spawn前门禁

Supervisor按顺序执行：

1. 实例未关闭；
2. `execution_is_approved`为真；
3. 调用方Capability等于Supervisor冻结Capability，现场重新探测仍相等；
4. 相同process ID不存在；若存在，即使绑定相同也返回`process_already_exists`，禁止自动重放；
5. Workspace Snapshot重新验证；
6. 物化普通环境摘要等于Launch Binding；
7. 实际Secret `(target,name,version)`等于Plan且不与普通环境冲突；
8. Spec/Capability/Plan满足调用模式、PTY、后台和进程树能力；
9. OwnerStart满足绝对cwd、精确环境、deadline和I/O预算合同。

### 19.2 启动故障归因

| 切点 | Lease结果 | 目标是否可证明启动 |
|---|---|---|
| Lease创建前 | 无Lease | 未调用Owner |
| `prepared`后run目录创建失败 | `failed/launch_failed` | 未启动Owner |
| `starting`后匿名管道创建失败，或启动线程明确返回普通异常 | `failed/launch_failed`，sequence=2 | 未得到Owner；关闭本次已创建的管道，重开保留终态，禁止同ID重放 |
| `starting`后Owner spawn/Start发送失败 | `failed/launch_failed` | Supervisor杀死已创建Owner；不宣称有运行结果 |
| Owner发布`failed` Receipt | `failed/launch_failed` | Owner证明目标未建立运行身份 |
| Owner已启动目标但无法证明清理 | `unknown/cleanup_failed` | 禁止自动重放 |
| 待命Owner交接前不可用（启动失败、已退出、能力摘要不符、写Start帧时管道断开） | 不改变Lease；回收它，本条现场启动（ADR 0168 D6） | 它没有读到完整Start帧，未启动目标；现场启动不构成重放 |
| 500次轮询（间隔1毫秒起加倍到10毫秒，约5秒）内未报告启动结果 | 先请求关闭并等待，再抛`process_launch_failed` | 持久Lease可能为exited或unknown，诊断必须读取Lease |

[`_start_bound`](../../src/harnessix/processes/supervisor.py#L417)将管道创建纳入原启动保护块，
普通异常复用原失败结算。`CancelledError`不属于`Exception`，不据此将仍可能运行的后台spawn写成failed；
Git宿主仍先排空原启动任务，再停止并认证真实回执。定向[管道/启动前异常负控](../../tests/processes/test_supervisor.py#L330)
验证FD关闭、持久终态、无活动Lease、重开及禁止重放；原[真实spawn取消回归](../../tests/processes/test_posix_raw_receipt.py#L374)保留。

## 20. Owner控制协议

### 20.1 Start帧

`ProcessOwnerStart`经匿名控制管道传输一次，不写run目录。它包含Process/Owner身份、Owner token、物化argv、绝对
cwd、完整目标环境、Secret变量名、终端/stdin、deadline、I/O预算、尺寸和终止宽限。

边界：

- Start/累计控制缓冲最大1 MiB；
- 环境最多128项、UTF-8总计≤128 KiB；
- Secret名称必须有序唯一且为环境键的子集；
- Owner token、argv和environment均`repr=False`，但这不是内存加密；
- 控制管道不继承给目标进程。

### 20.2 Command帧

| operation | 必需字段 | 限制 | 无效处理 |
|---|---|---|---|
| `stdin` | 规范Base64数据 | 单帧1～64 KiB；累计受Spec预算 | Owner停止为input_limit/cleanup失败 |
| `close_stdin` | 无 | 幂等逻辑关闭 | 多余字段拒绝 |
| `resize` | columns+rows | 20～1000 / 5～1000，仅PTY有效 | pipe收到resize进入cleanup_failed |
| `stop` | cancelled/closed | 只接受两个外部停止原因 | 其他reason拒绝 |

所有帧以一行规范JSON传输。控制EOF表示Agent/Supervisor宿主丢失，Owner请求`host_lost`停止目标树。

```mermaid
flowchart LR
    Handle[SupervisedProcess] -->|JSONL commands| Pipe[私有控制管道]
    Pipe --> Owner[Owner event loop]
    Owner -->|stdin bytes| Target[Target]
    Owner -->|resize| Pty[PTY]
    Owner -->|TERM/KILL or Job terminate| Tree[Process tree]
    Pipe -->|EOF| Lost[host_lost]
    Lost --> Tree
```

当前没有显式命令频率/resize速率限制；Windows有界队列和管道背压限制内存，POSIX selector直接消费。产品若开放
高频交互客户端，需要增加独立速率合同。

## 21. Owner Receipt与恢复证据

### 21.1 回执字段

`ProcessOwnerReceipt`可表示`running/exited/failed/unknown`，绑定Process ID、Owner identity、Owner sequence、
运行身份、时间、returncode/stop reason、双流观察和HMAC。

### 21.2 发布顺序

```mermaid
sequenceDiagram
    participant T as Target/Streams
    participant O as Owner
    participant F as stdout.bin/stderr.bin
    participant R as receipt.json
    participant S as Supervisor
    T-->>O: 输出字节
    O->>O: StreamingSecretRedactor
    O->>F: 写有界前缀
    O->>F: fsync双流
    O->>O: 构造观察并用owner_token HMAC-SHA256
    O->>R: 临时0600文件写入+fsync
    O->>R: os.replace原子发布
    O->>R: POSIX目录fsync
    S->>R: O_NOFOLLOW读取、64 KiB上限、严格JSON
    opt Windows WinError 5/32或CRT EACCES瞬时冲突
        S->>R: 最长0.912秒有界重读
    end
    S->>S: Process ID/Owner identity/HMAC compare_digest
    S->>F: 按Lease持久长度/摘要读取
```

输出必须先持久并同步，回执才能引用该前缀。Receipt最大64 KiB，临时文件使用`O_EXCL`和0600；POSIX读取增加
`O_NOFOLLOW`。Windows上并发`os.replace`可能让读取端短暂收到WinError 5/32，也可能由CRT只投影成不携带
`winerror`的`PermissionError(errno=EACCES)`；读取仅对这三种Windows瞬时访问冲突按
`0/2/10/50/100/250/500 ms`七次机会有界重读，累计等待不超过0.912秒。POSIX `EACCES`、文件缺失、
长度/JSON/Schema/HMAC错误及其他I/O错误仍立即失败关闭，重读不会接受半文件或掩盖持久篡改。最终I/O失败只附加
`winerror:errno:attempt`低基数诊断，不记录路径或原始异常正文。HMAC key是Lease中的Owner token，目的是识别本次
Owner事实并拒绝随机/串线回执，不是抵御能读取状态数据库的同UID攻击者。

### 21.3 回执映射

| Receipt | Lease转换 |
|---|---|
| `running` | starting/running→running；若已stopping则保持stopping；更新运行身份与输出 |
| `failed` | →failed，固定launch_failed，无运行身份 |
| `exited` | →exited，保留真实returncode和stop reason |
| `unknown` | →unknown，保留可证明的完整运行身份或全部为空 |

当前句柄只接受比`_last_receipt_sequence`新的Receipt。终态关闭控制FD并不再迁移。

## 22. 输出、脱敏与完整性

### 22.1 Supervised输出

[`CapturedProcessOutput`](../../src/harnessix/processes/owner_output.py)对每个流执行：

```text
raw target bytes
→ StreamingSecretRedactor.feed/finish
→ observed byte count + full redacted SHA-256
→ apply shared remaining output allowance
→ persist redacted prefix + prefix SHA-256
→ fsync before receipt publication
```

`ProcessOutputObservation`保存脱敏后：

- `observed_bytes/sha256`：Owner实际观察的完整脱敏字节；
- `persisted_bytes/persisted_sha256`：在共享预算内落盘的前缀；
- `truncated == persisted_bytes < observed_bytes`；
- `eof`：是否自然完成流关闭。

stdout/stderr共享`ProcessSpec.output_bytes`。超过预算会请求停止进程树；本次已读chunk仍计入observed，但落盘只到
剩余额度。`SupervisedProcess.output`每次按Lease声明长度读取完整前缀并验证SHA-256，文件截短/替换失败关闭。

### 22.2 PTY流

POSIX和Windows PTY都投影为组合stdout流；stderr记录为空且`eof=True`。终端本身已合并输出，调用方不能再把
stderr空值解释为目标没有写标准错误。

### 22.3 0.5 Process Output Artifact（只读历史合同）

兼容链的`ProcessResult`在Action Journal中保存每流最多1 MiB Base64前缀。`ProcessOutputDocument`把它转换为：

- 第一行唯一`summary`；
- stdout全部12 KiB chunk，再按顺序写stderr chunk；
- 连续offset、规范Base64、捕获/观察双摘要；
- 每行和总Artifact字节上限；
- `complete`只在双流都EOF且未截断时为真。

Artifact发布由[`artifacts/process_output.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/artifacts/process_output.py)在Session事务中完成；若完整
已捕获前缀超过Artifact上限，返回`None`而不是二次静默截断。模型历史只看到摘要与受限Artifact引用，不看到PID、
Action私有身份或原始Base64正文。

## 23. POSIX Owner实现

### 23.1 进程树与I/O

- 目标pre-exec先`setsid()`建立新Session/Process Group；
- Linux额外设置`PR_SET_PDEATHSIG=SIGKILL`并复核parent PID；
- pipe模式分别以非阻塞selector读取stdout/stderr；
- PTY模式建立master/slave、设置controlling terminal和尺寸，stdout/stderr合并；
- stdin以非阻塞缓冲写入，关闭PTY stdin时发送EOT字节；
- 根进程正常退出后仍向残留进程组发送TERM，避免后代继续运行；
- 首个stop reason获胜，TERM宽限后对仍存在的进程组发送KILL；
- 控制EOF、deadline、输入/输出超限、I/O错误和显式停止使用同一收敛路径。

### 23.2 POSIX终止时序

```mermaid
sequenceDiagram
    participant O as POSIX Owner
    participant R as Root Process
    participant G as Process Group
    participant P as Pipes/PTY
    alt timeout/cancel/host_lost/limit
        O->>G: SIGTERM
        O->>O: 等待terminate_grace
        O->>G: 必要时SIGKILL
    else Root自然退出
        R-->>O: returncode
        O->>G: 若组仍存在则TERM清理后代
    end
    G-->>P: 剩余输出/EOF
    O->>O: finish redactor + fsync
    alt I/O或清理可证明
        O->>O: 发布exited Receipt
    else 无法证明
        O->>O: 发布unknown/cleanup_failed Receipt
    end
```

### 23.3 POSIX边界

Process Group不是cgroup或Sandbox。恶意目标可主动`setsid/setpgid`脱离；macOS没有Linux parent-death signal；Owner
自身被强杀、不可中断内核任务或脱组后代持有pipe时不能承诺完整回收。此时应保守归因unknown，不把
`supports_process_tree`解释为对恶意代码的强隔离证明。

## 24. Windows Job Object与ConPTY

### 24.1 pipe模式：挂起归属

```mermaid
sequenceDiagram
    participant O as Windows Owner
    participant P as CreateProcess
    participant J as Job Object
    O->>J: 创建并设置KILL_ON_JOB_CLOSE
    O->>P: CREATE_SUSPENDED + NEW_PROCESS_GROUP
    P-->>O: pid/handle（尚未执行用户代码）
    O->>J: AssignProcessToJobObject
    O->>J: IsProcessInJob复核
    O->>P: NtResumeProcess
    alt 任一步失败
        O->>P: kill/wait
        O-->>O: failed或unknown Receipt
    end
```

这样目标在执行用户代码前就属于Job。Job设置`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`，Owner持有最后句柄；控制宿主
丢失时Owner终止Job，Owner异常退出时关闭最后Job句柄也清理整棵树，不回退到根PID或`taskkill`。

### 24.2 ConPTY模式：原子启动属性

ConPTY使用`STARTUPINFOEXW`同时设置：

- `PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE`；
- `PROC_THREAD_ATTRIBUTE_JOB_LIST`；
- `STARTF_USESTDHANDLES`，三个标准句柄为`INVALID_HANDLE_VALUE`；
- Unicode环境块；
- 当前Job Object。

一次`CreateProcessW`完成终端和Job归属，避免“先运行再Assign”的窗口。返回后再次用`IsProcessInJob`证明归属。
ConPTY仅在Windows Build≥17763且所需API存在时广告，能力不足返回`process_pty_unavailable`。

### 24.3 Windows输入语义

[`WindowsTtyInputNormalizer`](../../src/harnessix/processes/windows_conpty.py)保持跨chunk状态：

- LF转换为CR，但已有CR后的LF不重复；
- Backspace `0x08`转换为DEL `0x7f`；
- `close_stdin`向ConPTY发送`Ctrl+Z + CR`控制台EOF键，只做逻辑关闭；
- 不提前关闭输入传输或Pseudo Console，避免触发`CTRL_CLOSE_EVENT`和错误退出；
- 原始模式程序若不解释EOF键，仍由deadline/stop收敛。

Windows Owner以最大64项事件队列和32项stdin队列提供有界线程间背压；队列溢出转输入/清理失败，不建立无界
内存缓冲。

## 25. `SupervisedProcess`句柄

| 方法 | 当前行为 | 权限/限制 |
|---|---|---|
| `refresh()` | 读取HMAC Receipt并CAS推进Lease | 终态幂等返回；缺Receipt且本地Owner退出→unknown |
| `wait(cancel)` | 轮询直到终态，间隔1毫秒起加倍到20毫秒 | Token取消只发送一次stop；Task取消先停止并等待终态再抛出 |
| `send_stdin(bytes)` | 单帧1～64 KiB | 需仍持有私有控制FD |
| `close_stdin()` | 发送逻辑关闭 | Owner端幂等 |
| `resize(c,r)` | 严格尺寸Command | pipe最终进入清理失败，调用方应先按Spec判断 |
| `stop(reason)` | running先持久stopping，再发送stop | 控制丢失时保留状态并等待Receipt/unknown |
| `output(stream)` | 读取Lease声明前缀并验摘要 | 不是增量cursor；每次返回完整当前前缀 |
| `aclose()` | 活动进程先closed stop并wait，再关控制FD | 重复关闭幂等 |

每个句柄以`asyncio.Lock`串行化refresh、stop和控制写。控制FD只属于创建它的Supervisor进程；重启恢复句柄没有
该FD，因此只能观察Receipt，不能重新发送输入或停止命令。

## 26. 取消、超时、关闭与后台语义

### 26.1 停止原因

| 原因 | 触发者 | 目标终态 |
|---|---|---|
| `exited` | 根进程退出并清理后代 | exited + returncode |
| `timeout` | Owner wall-clock deadline | exited或unknown |
| `cancelled` | CancelToken/Task | stopping→exited或unknown |
| `closed` | 句柄/Supervisor关闭 | stopping→exited或unknown |
| `output_limit` | 脱敏后观察输出超预算 | exited或unknown |
| `input_limit` | 累计输入或Windows队列超限 | exited或unknown |
| `io_error` | 控制/stdin/输出I/O失败 | exited或unknown，取决于清理证明 |
| `host_lost` | 控制管道EOF/恢复观察失败 | Owner尝试收敛；恢复端无证明时unknown |
| `launch_failed` | 未形成目标运行身份 | failed |
| `cleanup_failed/unknown` | 证据不足 | unknown |

### 26.2 foreground/background

`lifecycle`进入Spec和Lease。`start()`对两者都返回可控句柄；`run()`对两者都会等待终态。background的实际价值
是上层可以保留句柄并不立即wait，状态仍由Lease持久；它不表示进程在Supervisor优雅关闭或宿主崩溃后继续运行：

- `Supervisor.aclose()`会关闭并回收所有当前句柄，包括background；
- 宿主硬退出导致控制EOF，Owner主动终止树；
- 重启只能`reconcile(process_id)`观察Owner结果，不能重连交互控制；
- 当前包没有面向产品客户端的后台任务列表、终端重连或长期Session管理器。

## 27. 重启恢复与PID禁用

```mermaid
flowchart TD
    Load[load ProcessLease] --> Terminal{已终态?}
    Terminal -->|是| Return[原样返回]
    Terminal -->|否| Prepared{prepared?}
    Prepared -->|是| Failed[failed/launch_failed<br/>可证明未启动Owner]
    Prepared -->|否| Receipt[读取HMAC Receipt]
    Receipt -->|新running/terminal| CAS[CAS推进Lease]
    CAS --> Terminal2{终态?}
    Terminal2 -->|是| Return
    Terminal2 -->|否| Wait[有界等待Owner因控制EOF收敛]
    Receipt -->|缺失/Owner不可证明| Wait
    Wait -->|终态Receipt| Return
    Wait -->|仍无终态| Unknown[unknown/host_lost]
```

`reconcile`对starting/running/stopping建立**无控制FD**句柄，最多等待约1秒或终止宽限派生窗口，持续验证Receipt。
若Owner没有发布终态，转`unknown/host_lost`。恢复端不会：

- `kill(pid)`或`taskkill(pid)`；
- 重新发送Start帧、命令或stdin；
- 将starting回到prepared或ready；
- 为同一process ID创建第二个目标；
- 根据PID消失推断命令没有外部副作用。

## 28. Container复用边界

[`ContainerProcessRuntime`](../../src/harnessix/sandbox/process_runtime.py)把受信Container argv物化为外层
`ProcessSpec`，再以`ProcessLaunchBinding(kind="container")`调用`start_prepared`。Process Supervisor负责Docker/
Podman客户端进程的Owner、I/O、取消和Lease；Sandbox层额外负责：

- 内层`ContainerExecutionSpec`与Execution Plan参数；
- image/Profile/Network/Egress/Secret/Workspace；
- 稳定容器名称和双标签；
- 启动前不存在性检查；
- 客户端结束、失败、取消和恢复后的`container rm --force`；
- 再查询证明容器实例已不存在。

```mermaid
flowchart LR
    Plan[ExecutionPlanV2] --> Builder[ContainerCommandBuilder]
    ContainerSpec[ContainerExecutionSpec] --> Builder
    Builder --> Prepared[PreparedContainerLaunch]
    Prepared --> Binding[container ProcessLaunchBinding]
    Binding --> Supervisor[Process Supervisor]
    Supervisor --> Client[受监督docker/podman客户端]
    Client --> Instance[容器工作负载]
    Instance --> Cleanup[Sandbox身份核对与清理]
    Cleanup --> ProductTerminal[产品级终态]
```

外层客户端`exited`不等于容器实例已结束；只有Sandbox清理证明完成后才能形成容器级确定终态。

### 28.1 默认产品固定Profile适配

[`ProductProcessActionExecutor`](../../src/harnessix/product_config/process_action.py)把Agent公共`profile/selectors`调用适配为
`ExecutionPlanV2 + ContainerExecutionSpec + ProcessSpec`，再复用本节的Supervisor和Lease。`process_id`与Action `plan_id`相同，
使Router Audit、Execution Approval、Process Lease和输出Artifact可以按同一稳定身份对账。

适配器不会把任意命令交给Host Runtime：Profile在产品启动时固定Program、argv、不可变镜像、网络none、只读Workspace、资源预算
和Secret版本。取消导致Router先记录`unknown`，Supervisor停止Owner后留下终态Lease；恢复调用`reconcile`读取同一Lease，禁止再次
调用`run`。终态stdout/stderr只按Lease中的长度、SHA-256、截断和EOF事实重建，不信任内存返回值。


## 29. 并发与生命周期

| 对象 | 并发模型 | 当前约束 |
|---|---|---|
| `HostProcessRuntime` | 单活动Task | busy即拒绝，不排队 |
| `ProcessActionExecutor` | 每Action新Runtime | 并发由Action Journal/Worker和工厂隔离 |
| `ProcessAgentBridge` | 无后台轮询 | 每操作只读/写一次Action事实 |
| `SQLiteProcessLeaseStore` | 同步SQLite，BEGIN IMMEDIATE | 实例使用默认线程约束；无显式跨线程锁 |
| `ProcessSupervisor` | 单事件循环可启动多ID | `_handles`字典无独立锁；每个句柄自有asyncio Lock |
| POSIX Owner | 单线程selector | 控制和I/O都在一个事件循环 |
| Windows Owner | 主循环+有界reader/stdin线程 | event queue 64、stdin queue 32 |
| Windows Owner spawn | 全局`_WINDOWS_SPAWN_LOCK` | 仅保护控制Handle临时继承窗口 |
| 待命Owner（`OwnerStandby`，仅POSIX产品运行时） | 后台线程启动，事件循环先取走再等待 | 每个Supervisor至多一个；用一次；任何一次不可用后不再准备 |

Supervisor保留每个已启动句柄直到整体`aclose()`，终态后不会从`_handles`移除。长期大量短进程会增长内存字典和
run目录/Lease事件；当前没有按进程关闭释放、TTL、归档或垃圾回收API。

## 30. 数据流与敏感数据

```mermaid
flowchart TB
    ModelArgs[模型可见参数] --> Plan[(Execution/Action计划)]
    HostEnv[宿主普通环境] --> EnvHash[Plan环境摘要]
    HostEnv --> StartPipe[OwnerStart内存管道]
    SecretValue[Secret明文] --> StartPipe
    SecretMeta[名称/版本/目标] --> Plan
    StartPipe --> Target[目标进程精确环境]
    Target --> Raw[原始输出]
    Raw --> Redactor[流式Secret脱敏]
    Redactor --> Files[(私有stdout/stderr)]
    Redactor --> Obs[观察摘要]
    Obs --> Lease[(Process Lease)]
    Files --> Verified[摘要校验读取]
    Verified --> Artifact[受限Artifact/模型摘要]
```

### 30.1 数据分类

| 数据 | 存储位置 | 是否明文 | 控制 |
|---|---|---:|---|
| ProcessSpec argv/Shell | Execution Plan/调用方合同 | 是 | 完整审批；不得放Secret |
| 普通环境 | Plan仅摘要；OwnerStart内存 | 运行时明文 | 精确映射、不继承父环境 |
| Secret值 | OwnerStart内存和目标环境 | 运行时明文 | 版本绑定、输出流式脱敏、不写Lease/Receipt |
| Owner token | Lease数据库 | 是hex key | 私有状态目录、`repr=False`、不对外投影 |
| PID | Lease/兼容Action Result | 是 | 只作观察，不作恢复权限；模型投影移除 |
| stdout/stderr | 私有run文件或兼容Action/Artifact | 脱敏后字节 | 大小、摘要、EOF、权限和Artifact授权 |
| Approval actor/reason | Action/Execution审批库 | 是 | 不由Process输出或日志复制 |

## 31. 安全设计

### 31.1 威胁与控制

| 威胁 | 当前控制 | 剩余风险 |
|---|---|---|
| 未批准命令spawn | Execution Approval或Action Journal唯一批准 | 私有spawn实现仍依赖宿主不旁路 |
| 参数/环境/Workspace漂移 | Plan、Launch Binding、Snapshot和运行时摘要复核 | 文件在最终exec前仍可能发生TOCTOU |
| 可执行文件替换 | 旧Host Runtime绑定inode/mtime等；新链绑定argv与环境 | 新Supervised链不自动绑定目标可执行文件身份 |
| Shell路径替换 | Windows实现摘要绑定cmd/PowerShell | POSIX `/bin/sh`未进入实现摘要 |
| 子进程逃逸 | POSIX Session/Group；Windows原子Job | POSIX恶意`setsid`可脱组；Host不是强Sandbox |
| 宿主死亡孤儿 | 控制EOF触发独立Owner清理；Windows Job kill-on-close；LinuxPDEATHSIG | macOS/Owner自身强杀与脱组后代不能完全证明 |
| PID复用误杀 | 恢复绝不按PID控制 | unknown需要人工/外部观测处理 |
| Secret出现在输出 | 跨chunk流式Redactor先于计量/落盘 | 仅覆盖已解析Secret精确值；派生/编码形式不自动识别 |
| 输出替换/截短 | O_EXCL/O_NOFOLLOW创建、Receipt顺序、Lease前缀摘要 | 同UID攻击者可读token并伪造；文件类型/Owner/链接复核不完整 |
| Owner回执串线 | process ID、owner identity、HMAC、sequence | Owner receipt sequence未持久为独立Lease字段 |
| 重复执行 | 稳定process ID，已存在一律拒绝；Action幂等键 | 新意图可显式创建新ID，需上层控制语义 |
| 状态库篡改 | 严格合同、冗余列和最新事件交叉核对 | 旧事件无Hash Chain；同UID/磁盘攻击不在边界内 |
| Windows句柄逃逸 | close_fds、handle_list、spawn lock、Job | Windows ACL和复杂父Job策略需真机部署验证 |

### 31.2 执行边界结论

`host_guarded/host_sandboxed` Process只提供授权、生命周期和输出安全，不约束目标读取用户文件或联网。执行不可信
仓库代码必须使用通过探测的`container_strong`计划及Sandbox资源/网络策略。Job Object和Process Group是进程树
生命周期机制，不是权限降级或多租户隔离。

## 32. 失败语义

### 32.1 规划/准入

| 错误码 | 条件 | 处理 |
|---|---|---|
| `process_spec_invalid` | 模式、argv/source、预算、尺寸或摘要非法 | 修正并生成新Spec/Plan |
| `process_capability_invalid` | Probe形状或摘要错误 | 重新探测，不降级 |
| `process_capability_mismatch` | Plan/Spec/平台/PTY/环境/Owner能力不匹配 | 旧批准失效，重新规划 |
| `approval_required` | Execution Plan未精确批准 | 停止spawn |
| `secret_binding_mismatch` | Secret版本/目标或环境冲突 | 重新解析并规划 |
| `process_already_exists` | process ID已创建 | 查询原Lease，禁止重放 |
| `process_lease_conflict` | 同一ID绑定不同授权 | 调查稳定身份错误 |

### 32.2 Owner/运行

| 错误码/状态 | 条件 | 恢复 |
|---|---|---|
| `process_launch_failed` | Owner/目标在可证明启动前失败，或启动握手超时 | 读取Lease区分failed/exited/unknown；不用同ID重试 |
| `process_control_lost` | 当前控制FD写失败 | 等待Receipt；无证据转unknown |
| `process_not_owned` | 恢复句柄或终态无控制通道 | 只能观察，不能输入/停止 |
| `process_input_invalid` | stdin分片类型/大小非法 | 修正调用；不发送部分帧 |
| `process_terminal_invalid` | 尺寸非法或ConPTY resize失败 | 停止交互并读取Lease |
| `process_output_corrupt` | 输出文件不可读、长度或摘要不符 | 失败关闭，不返回空输出 |
| `process_owner_receipt_missing/invalid` | Receipt缺失、损坏、串线或MAC错误 | 活Owner继续等待；Owner已退则unknown；损坏保留诊断 |
| `process_store_corrupt/version` | Lease索引、payload、最新事件或Schema不可信 | 停止恢复，正式迁移/修复 |
| `process_lease_stale` | CAS前置快照已被推进 | 重载Lease，不重放副作用 |
| `unknown` | 清理、宿主或I/O证据不足 | 不重开，交由上层对账/人工处置 |

### 32.3 兼容Agent链（历史）

| 错误码/状态 | 含义 |
|---|---|
| `process_auto_execute_forbidden` | Agent Bridge拒绝审批请求线程内直接执行，必须有独立Worker |
| `tool_contract_changed/process_binding_changed` | Tool、Host程序或环境绑定与批准时不同 |
| `process_projection_mismatch/incomplete` | Session镜像与Action Journal权威事实不一致 |
| `approval_conflict` | 同一Action已有不同人工决定 |
| `process_effect_unknown` | 组清理或双流终止证据不完整 |
| `process_manual_reconciliation_required` | 不支持按历史PID自动核对，转人工处置 |

## 33. 可观测性与运维

Process包当前没有直接OpenTelemetry Trace/Metric/Log埋点。可审计事实来自：

- Execution Plan/Approval；
- Process Lease当前投影和相邻完整快照事件；
- HMAC Owner Receipt与脱敏输出摘要；
- 兼容链Action Journal的Policy、Approval、Lease、Result和Effect Receipt；
- Agent Session中的受限Process Action投影；
- Process Output Artifact及其Manifest。

推荐诊断关联顺序：

```text
thread/turn/call（若来自Agent）
→ action_id 或 execution plan_id
→ process_id + spec/capability/launch digest
→ Lease sequence/state/stop_reason
→ owner_identity + receipt sequence
→ stdout/stderr observed/persisted digest
→ Action/Container reconciliation evidence
```

不得把argv、Shell source、环境、Secret名称/值、Owner token或输出正文写入Metric标签或普通日志。后续应增加低
基数指标：启动/运行/停止耗时、各stop reason、unknown、Receipt/Store损坏、输出/输入预算、活动后台数和run目录
占用；导出失败不能阻塞Owner清理。

## 34. 重点类、接口与数据结构

### 34.1 重点符号

| 符号 | 职责 | 输入/输出 | 不变量 | 副作用/取消 |
|---|---|---|---|---|
| `HostProcessRuntime` | 0.5固定POSIX执行 | ProcessRequest→ProcessResult | 固定program/cwd/env；单活动 | spawn、组TERM/KILL；取消排空 |
| `ProcessActionExecutor` | 兼容Action执行器 | ActionSnapshot+参数→ExecutionOutcome | HIGH/审批/幂等/不自动对账 | 每次独立Runtime |
| `ProcessAgentBridge` | Agent×Action Saga | prepare/decide/sync/observe | Journal唯一批准；Session只投影 | 不执行、不轮询 |
| `RunTestsAgentBridge` | Profile前端 | profile名→固定ProcessRequest | Workspace/program/timeout绑定 | 复用同一Saga |
| `ProcessSpec` | 监督命令合同 | 模式+I/O+预算→自摘要模型 | argv/source互斥；stdin预算一致 | 无 |
| `ProcessCapabilityProbe` | Owner能力证明 | 平台探测→自摘要模型 | backend/模式/实现一致 | 读取实现文件身份 |
| `ProcessLaunchBinding` | 实际物化身份 | Plan+Spec+Capability+Env→摘要 | host/container语义匹配 | 无 |
| `ProcessLease` | 持久生命周期快照 | 授权+观察→冻结快照 | 运行身份/终态完整 | Store事件 |
| `SQLiteProcessLeaseStore` | Lease CAS与事件 | create/transition/load/active | 不可变绑定、相邻sequence、最新事件一致 | SQLite事务 |
| `SupervisedProcess` | 单进程控制句柄 | refresh/wait/stdin/stop/output | 终态不再控制；Receipt HMAC | 控制管道、取消收敛 |
| `PosixProcessSupervisor` | POSIX启动与恢复 | Plan+Spec→句柄/Lease | 先持久starting，后Owner spawn | 子Owner、私有run目录 |
| `WindowsProcessSupervisor` | Windows启动与恢复 | 同上 | Capability和命令行限制 | 受控Handle继承 |
| `CapturedProcessOutput` | 输出脱敏和前缀持久化 | raw bytes+allowance→Observation | 先脱敏后摘要；只创建一次 | 文件写/fsync |
| `ProcessOwnerReceipt` | Owner恢复证据 | 状态+输出+HMAC | 运行/终态形状严格 | 原子文件发布 |
| `WindowsJobObject` | Windows树所有权 | suspended PID→Job | 归属后再恢复；kill-on-close | Win32 Handle |
| `spawn_conpty` | 原子ConPTY+Job创建 | argv/env/size→Process wrapper | 两个ProcThread属性同时生效 | Win32 pipes/handles |

### 34.2 公共方法

| 端口/方法 | 调用者 | 前置条件 | 顺序/幂等 | 权限 |
|---|---|---|---|---|
| `build_process_spec` | 可信Planner | 已选择显式模式和预算 | 同字段+同ID得到同digest | 无副作用 |
| `prepare_process_lease` | Supervisor/测试 | Plan/Spec/Capability/Binding一致 | 新Owner token默认随机 | 生成敏感token |
| `ProcessSupervisor.start` | Host/Trusted Action | 精确批准与当前事实 | process ID存在即拒绝 | spawn权限 |
| `start_prepared` | Container Runtime | kind必须container | 不允许Host伪装 | 容器客户端spawn |
| `run` | 前台组合调用 | 同start | 启动后等待终态 | 取消先收敛 |
| `reconcile(process_id)` | 重启恢复 | Lease Store可读 | 只推进已有Lease | 无PID控制 |
| `SupervisedProcess.output` | Artifact/UI宿主 | Receipt/Lease已刷新 | 每次全前缀、只读 | 私有run目录读取 |
| `SQLiteProcessLeaseStore.active` | Supervisor/运维 | Store完整 | 先校验所有记录再过滤 | 本地状态读取 |

## 35. 核心业务逻辑伪代码

### 35.1 Supervised启动

```text
function start(plan, spec, supplied_capability, current_runtime_facts):
    require supervisor.open
    require execution_is_approved(plan, checkpoint)
    require supplied_capability == frozen_supervisor_capability
    require probe_capability_now() == frozen_supervisor_capability
    require lease_store.load(spec.process_id) is NOT_FOUND

    launch = build_process_launch_binding(plan, spec, capability, actual_environment)
    verify_workspace_snapshot(plan.workspace, workspace)
    require hash(actual_environment) == launch.environment
    require resolved_secret_bindings == plan.secrets

    lease = prepare_process_lease(plan, spec, capability, launch)
    start_frame = ProcessOwnerStart(exact argv/cwd/env/deadline/budgets)
    lease_store.create(lease prepared/0)
    create_private_run_directory()
    lease_store.transition(prepared/0, starting/1)
    owner, control_pipe = spawn_owner()
    write_start_frame(control_pipe)
    wait_for_signed_running_or_terminal_receipt()
    if no proof within launch window:
        stop_and_wait_owner()
        raise process_launch_failed
    return SupervisedProcess
```

### 35.2 Owner主循环

```text
function owner(start):
    create stdout/stderr files exclusively
    establish process-tree containment before user code runs
    spawn target with exact cwd/environment and no shell guessing
    publish_running_receipt_after_output_fsync()

    while target/tree/streams are active:
        consume bounded control frames and I/O
        redact output before counting and writing
        enforce deadline, input budget and output budget
        on control EOF: request_stop(host_lost)
        on first stop reason: terminate complete owned tree
        periodically publish signed progress receipt

    finish streams and redactor
    if cleanup and I/O are provable:
        publish exited receipt with actual returncode
    else:
        publish unknown/cleanup_failed receipt
```

### 35.3 重启恢复

```text
function reconcile(process_id):
    lease = store.load(process_id)
    if lease terminal:
        return lease
    if lease prepared:
        transition to failed/launch_failed
        return

    handle = observation_only_handle(no control fd, expected owner identity)
    for bounded recovery window:
        receipt = read_and_verify_hmac_receipt()
        if receipt newer:
            CAS lease from receipt
        if lease terminal:
            return
    transition lease to unknown/host_lost
    return
```

### 35.4 Agent Saga（历史）

```text
function agent_prepare(call, scope):
    process = trusted_frontend.resolve(call)
    action, plan = deterministically_prepare_same_action(call, scope, principal, process)
    snapshot = action_service.submit(action)
    require snapshot exactly matches plan
    project pending approval into Session

function agent_decide(plan, decision):
    snapshot = action_service.get(plan.action_id)
    if journal has no decision:
        action_service.decide_approval(plan.action_id, decision)
    reload on transaction conflict
    require recorded decision exactly matches
    project journal decision into Session

function agent_observe(plan):
    snapshot = action_service.get(plan.action_id)  # once only
    require exact cross-store identity
    return waiting projection OR terminal summary/process evidence
```

## 36. 源码与测试映射

| 设计元素 | 源码 | 关键符号 | 测试 | 测试符号 |
|---|---|---|---|---|
| 旧请求/限制/流合同 | [`contracts.py`](../../src/harnessix/processes/contracts.py) | `ProcessRequest`、`ProcessLimits`、`ProcessStream` | [`test_contracts.py`](../../tests/processes/test_contracts.py) | `test_request_fails_closed`、`test_limits_are_finite_and_bounded`、`test_stream_metadata_cannot_claim_wrong_capture` |
| 固定程序和精确环境 | [`runtime.py`](../../src/harnessix/processes/runtime.py) | `HostProcessRuntime` | [`test_runtime.py`](../../tests/processes/test_runtime.py) | `test_argv_is_not_shell_and_environment_is_not_inherited`、`test_exact_launch_environment_does_not_merge_parent` |
| 旧输出有界与双流排空 | [`capture.py`](../../src/harnessix/processes/capture.py) | `CaptureProtocol` | [`test_runtime.py`](../../tests/processes/test_runtime.py) | `test_large_dual_stream_drained_without_unbounded_capture`、`test_output_stop_threshold_closes_pipes_without_claiming_eof` |
| 旧取消/超时/组回收 | [`runtime.py`](../../src/harnessix/processes/runtime.py) | `_settle` | [`test_lifecycle.py`](../../tests/processes/test_lifecycle.py) | `test_timeout_reaps_root_and_stops_same_group_grandchild`、`test_cancel_during_spawn_keeps_handle_until_cleanup` |
| 旧宿主硬退出限制 | [`runtime.py`](../../src/harnessix/processes/runtime.py) | `HostProcessRuntime` | [`test_crash_boundary.py`](../../tests/processes/test_crash_boundary.py) | `test_host_hard_exit_does_not_falsely_claim_process_group_containment` |
| Action审批与执行一次 | [`action_executor.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/action_executor.py) | `ProcessActionExecutor` | [`test_action_executor.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/tests/processes/test_action_executor.py) | `test_persistent_approval_executes_once_and_records_binary_result` |
| 非零退出是结果 | [`action_executor.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/action_executor.py) | `execute` | [`test_action_executor.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/tests/processes/test_action_executor.py) | `test_command_exit_is_result_not_action_transport_failure` |
| 兼容硬退出UNKNOWN不重放 | [`action_executor.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/action_executor.py) | `reconcile` | [`test_action_crash_boundary.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/tests/processes/test_action_crash_boundary.py) | `test_hard_exit_recovers_unknown_without_pid_kill_or_replay` |
| 稳定Agent/Action身份 | [`bridge_contracts.py`](../../src/harnessix/processes/bridge_contracts.py)、[`agent_bridge.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/agent_bridge.py) | `AgentProcessCallPlan`、`prepare_process_action` | [`test_agent_bridge_contracts.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/tests/processes/test_agent_bridge_contracts.py) | `test_prepare_is_deterministic_and_binds_complete_action_identity`、`test_action_identity_changes_with_authority_or_intent` |
| Action事实唯一投影 | [`agent_bridge.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/agent_bridge.py)、[`session_projection.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/session_projection.py) | `process_snapshot_matches`、`process_action_state` | [`test_agent_bridge_contracts.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/tests/processes/test_agent_bridge_contracts.py) | `test_journal_snapshot_is_the_only_matching_action_fact` |
| `run_tests` Profile限制 | [`test_profiles.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/src/harnessix/processes/test_profiles.py) | `RunTestsAgentBridge` | [`test_test_profiles.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/tests/processes/test_test_profiles.py) | `test_run_tests_only_exposes_profile_and_reports_test_failure`、`test_run_tests_rejects_unknown_profile_and_model_arguments` |
| ProcessSpec/Lease合同 | [`supervision_contracts.py`](../../src/harnessix/processes/supervision_contracts.py) | `ProcessSpec`、`ProcessLease` | [`test_supervision_contracts.py`](../../tests/processes/test_supervision_contracts.py) | `test_process_spec_requires_one_exact_invocation_and_self_digest`、`test_process_lease_binds_plan_spec_capability_and_deadline` |
| Launch Binding | [`supervision_planner.py`](../../src/harnessix/processes/supervision_planner.py) | `build_process_launch_binding` | [`test_supervision_contracts.py`](../../tests/processes/test_supervision_contracts.py) | `test_process_launch_binding_covers_plan_materialization_and_environment` |
| Receipt HMAC、短读与Windows共享冲突 | [`owner_receipt.py`](../../src/harnessix/processes/owner_receipt.py) | `verify_owner_receipt`、`read_owner_receipt` | [`test_supervision_contracts.py`](../../tests/processes/test_supervision_contracts.py) | `test_process_owner_receipt_mac_binds_identity_and_payload`、`test_process_owner_receipt_reads_short_regular_file_chunks`、`test_process_owner_receipt_retries_windows_sharing_conflict`、`test_process_owner_receipt_retries_windows_crt_access_denied`、`test_process_owner_receipt_does_not_retry_posix_access_denied`、`test_process_owner_receipt_bounds_persistent_windows_sharing_conflict`、`test_process_owner_receipt_does_not_retry_invalid_content` |
| Lease CAS与最新事件完整性 | [`supervision_store.py`](../../src/harnessix/processes/supervision_store.py) | `create`、`transition`、`_decode_current` | [`test_supervision_store.py`](../../tests/processes/test_supervision_store.py) | `test_process_lease_store_is_append_only_durable_and_cas_guarded`、`test_process_lease_store_rejects_index_or_event_divergence` |
| 平台Owner能力证明 | [`supervisor_capabilities.py`](../../src/harnessix/processes/supervisor_capabilities.py) | `posix_process_implementation_digest`、`windows_process_implementation_digest` | [`test_supervisor.py`](../../tests/processes/test_supervisor.py)、[`test_windows_supervisor.py`](../../tests/processes/test_windows_supervisor.py) | Capability绑定平台、实现文件和可执行文件；不支持平台失败关闭 |
| 精确环境、Secret脱敏 | [`supervisor.py`](../../src/harnessix/processes/supervisor.py)、[`owner_output.py`](../../src/harnessix/processes/owner_output.py) | `_start_bound`、`CapturedProcessOutput` | [`test_supervisor.py`](../../tests/processes/test_supervisor.py) | `test_pipe_process_uses_exact_environment_and_redacts_secret` |
| pipe/PTY控制 | [`supervisor.py`](../../src/harnessix/processes/supervisor.py)、[`posix_owner.py`](../../src/harnessix/processes/posix_owner.py) | `send_stdin`、`resize`、`_Owner` | [`test_supervisor.py`](../../tests/processes/test_supervisor.py) | `test_pipe_stdin_and_pty_resize_are_explicit` |
| 输出预算/终止/完整前缀 | [`owner_output.py`](../../src/harnessix/processes/owner_output.py) | `CapturedProcessOutput` | [`test_supervisor.py`](../../tests/processes/test_supervisor.py) | `test_output_limit_stops_tree_and_preserves_verified_prefix` |
| 超时、取消和持久stop reason | [`supervisor.py`](../../src/harnessix/processes/supervisor.py) | `wait`、`stop`、`aclose` | [`test_supervisor.py`](../../tests/processes/test_supervisor.py) | `test_timeout_kills_descendant_process_group`、`test_cancel_token_and_close_are_durable_stop_reasons` |
| 控制丢失/PID非权威恢复 | [`supervisor.py`](../../src/harnessix/processes/supervisor.py) | `reconcile` | [`test_supervisor.py`](../../tests/processes/test_supervisor.py) | `test_control_loss_is_reconciled_without_pid_authority` |
| 启动失败与重复禁用 | [`supervisor.py`](../../src/harnessix/processes/supervisor.py) | `_start_bound` | [`test_supervisor.py`](../../tests/processes/test_supervisor.py) | `test_launch_failure_is_terminal_and_duplicate_is_not_replayed` |
| 待命Owner | [`owner_standby.py`](../../src/harnessix/processes/owner_standby.py)、[`posix_owner.py`](../../src/harnessix/processes/posix_owner.py) | `OwnerStandby`、`deliver_owner_start`、`_run` | [`test_owner_standby.py`](../../tests/processes/test_owner_standby.py) | `test_each_command_gets_only_its_own_configuration_from_a_standby_owner`、`test_a_standby_owner_that_died_before_use_is_never_used_again`、`test_a_standby_owner_does_not_outlive_a_host_killed_without_cleanup` |
| 输出文件篡改失败关闭 | [`supervisor.py`](../../src/harnessix/processes/supervisor.py) | `SupervisedProcess.output` | [`test_supervisor.py`](../../tests/processes/test_supervisor.py) | `test_output_artifact_tampering_fails_closed` |
| Windows输入规范化 | [`windows_conpty.py`](../../src/harnessix/processes/windows_conpty.py) | `WindowsTtyInputNormalizer`、`signal_eof` | [`test_windows_input.py`](../../tests/processes/test_windows_input.py) | `test_windows_tty_input_normalizes_newlines_backspace_and_chunk_boundary`、`test_windows_conpty_eof_uses_console_key_without_closing_transport` |
| Windows Job完整树 | [`windows_job.py`](../../src/harnessix/processes/windows_job.py)、[`windows_owner.py`](../../src/harnessix/processes/windows_owner.py) | `assign_suspended`、`_Owner` | [`test_windows_supervisor.py`](../../tests/processes/test_windows_supervisor.py) | `test_windows_timeout_terminates_complete_job_tree`、`test_windows_job_assigns_suspended_process_before_resume` |
| Windows ConPTY | [`windows_conpty.py`](../../src/harnessix/processes/windows_conpty.py) | `spawn_conpty` | [`test_windows_supervisor.py`](../../tests/processes/test_windows_supervisor.py) | `test_windows_conpty_unicode_input_resize_and_tree_owner` |
| Windows Owner丢失恢复 | [`supervisor.py`](../../src/harnessix/processes/supervisor.py) | `WindowsProcessSupervisor.reconcile` | [`test_windows_supervisor.py`](../../tests/processes/test_windows_supervisor.py) | `test_windows_owner_loss_closes_job_and_restart_reconciles` |

## 37. 测试设计与当前覆盖

### 37.1 模块基线

[`tests/processes/`](../../tests/processes/)当前收集154个测试用例。本地POSIX基线为149通过、5个Windows真机用例
跳过；Windows专用CI执行Supervision合同、Store、输入和Windows Supervisor测试。覆盖面包括：

- 旧固定Runtime合同、二进制双流、环境/FD隔离、超时、取消、信号和硬退出边界；
- Action审批、绑定漂移、未知效果、并发决定和不重放；
- Agent稳定身份、Session只读投影、受控Profile；
- ProcessSpec/Capability/Launch/Lease/Receipt合同；
- SQLite CAS、非法迁移、冗余索引和最新事件损坏；
- POSIX pipe/PTY/stdin、进程组、输出预算、Secret脱敏、控制丢失和恢复；
- Windows挂起Job、ConPTY、Unicode输入、完整树超时和Owner丢失；
- Process Output Artifact的完整测试位于[`tests/artifacts/`](../../tests/artifacts/)。

### 37.2 跨模块验证

| 场景 | 测试入口 |
|---|---|
| Agent Process Saga硬退出和重开 | [`tests/agent/test_process_agent_crash.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/tests/agent/test_process_agent_crash.py) |
| Process Output事务发布/损坏/TTL | [`tests/artifacts/test_process_output.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/tests/artifacts/test_process_output.py)、[`test_process_output_crash.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/tests/artifacts/test_process_output_crash.py) |
| Coding反馈闭环与双Provider SDK | [`tests/agent/test_coding_feedback_loop.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/tests/agent/test_coding_feedback_loop.py)、[`test_coding_feedback_sdk.py`](https://github.com/carrie1988/Harnessix/blob/3f37fe8ae0646d3327254ce9677110b94f7c5e80/tests/agent/test_coding_feedback_sdk.py) |
| Container复用统一Owner | [`tests/sandbox/test_process_runtime.py`](../../tests/sandbox/test_process_runtime.py)、[`tests/integration/test_container_sandbox.py`](../../tests/integration/test_container_sandbox.py) |
| Execution批准与环境/Secret绑定 | [`tests/execution/`](../../tests/execution/)、[`tests/secrets/`](../../tests/secrets/) |

### 37.3 尚未覆盖或证据不足

1. POSIX Supervised链没有针对恶意`setsid`脱组、Owner自身`SIGKILL`和脱组后代长期持pipe的完整收敛测试；
2. macOS缺少Linux parent-death signal，对Owner自身异常死亡的孤儿行为没有强证明；
3. 新Supervised链没有目标可执行文件identity/最终exec TOCTOU测试；
4. POSIX `/bin/sh`身份未绑定Capability，缺少Shell替换漂移测试；
5. background没有产品级列表、终端重连、跨Supervisor控制恢复和大规模长时Soak；
6. Owner控制命令没有速率/滥用压力测试；
7. Lease Store没有全部历史事件连续性/Hash Chain校验、磁盘满和事务中途断电测试；
8. `owner_token`数据库泄露、Receipt重放和同UID恶意文件替换不在当前威胁验证范围；
9. Supervised输出run目录没有TTL/配额/回收及磁盘耗尽闭环；
10. `SupervisedProcess.output`没有增量cursor/分页和多客户端并发读取合同；
11. Supervised公共Schema当前主要由生成脚本维护，模块测试没有逐个断言所有checked-in Schema与代码相等；
12. Windows真机矩阵证明GitHub-hosted runner环境，不等价于全部Windows版本、企业父Job和安全软件组合；
13. CPU、内存、PID、网络和文件系统逃逸只在Container层验证，Host Supervisor不具备这些隔离；
14. 0.5 Agent Bridge与0.7 Supervised链尚无统一产品级端到端接入测试；
15. 托管Windows Runner在Owner并发更新回执期间重复出现`process_owner_receipt_invalid`；当前仅对WinError 5/32
    及Windows CRT投影的`PermissionError(errno=EACCES)`执行最长0.912秒有界重读，POSIX `EACCES`和其他错误仍
    失败关闭。高频发布/读取Soak、文件身份观测及安全软件组合证据尚未补齐，不能扩大为无条件重试。

## 38. 当前限制与演进方向

| 当前限制 | 直接影响 | 正确演进方向 |
|---|---|---|
| 默认产品只装配外部Action Config中的固定Container Profile，不开放任意Host Process | 常见测试必须预先定义Profile，不能临时执行模型生成命令 | e5已提供配置/Doctor；0.9.5完善安装体验，继续保持最小权限 |
| 0.5与0.7存在两套运行合同 | Agent Saga和跨平台Owner保证无法自动叠加 | 设计兼容Adapter，把Agent调用统一映射到ExecutionPlanV2+Supervisor，不复制审批 |
| 新链不绑定目标可执行文件身份 | PATH、Workspace或系统文件变化可能在批准后改变实际程序 | 增加Executable Resolution/Identity合同或强制Container固定镜像 |
| POSIX `/bin/sh`不在实现摘要 | Shell实现漂移不改变Capability | 将Shell绝对路径、inode/摘要和平台版本纳入能力证据 |
| POSIX进程组可被主动脱离 | Host Supervisor不能约束恶意程序完整树 | 不提高Host隔离声明；不可信代码使用Container/cgroup/namespace |
| background不可重连控制 | 重启后只能观察，不可继续交互 | 先定义认证的Owner control endpoint、fencing和输入审计，再实现重连 |
| Supervisor句柄/run目录不回收 | 长期进程密集使用增长内存和磁盘 | 终态句柄释放、输出归档、配额、TTL和安全GC |
| Lease只核对最新事件 | 历史审计链可被局部改写 | 添加连续事件校验/Hash Chain与完整扫描工具 |
| Store/输出路径安全检查不完备 | 同UID或不可信状态根可替换文件 | 复用安全状态根、FD链、Owner/mode/link/file identity校验 |
| Owner token明文持久 | 状态库读者可伪造Receipt | 明确同UID信任边界；需要时使用OS key protection或进程隔离签名 |
| 无Process Telemetry | 线上unknown、停止延迟和容量难诊断 | 加低基数指标/Trace且与Owner清理故障隔离 |
| 无命令控制速率 | 高频stdin/resize可能造成资源压力 | 版本化每秒帧/字节预算与有界错误语义 |
| Supervised输出无通用Artifact发布 | 产品客户端难分页读取长后台输出 | 增加基于Lease摘要的只读Artifact/cursor，不复制文件正文 |
| Schema生成未纳入独立CI diff门禁 | 新合同可能与checked-in Schema漂移 | 添加`generate_specs.py`无差异门禁和模块级合同测试 |
| Windows部署身份边界有限 | 私有目录ACL和父Job兼容性依赖环境 | 加Windows ACL、企业Job、旧Build和恢复安装矩阵 |
| Windows回执并发读写存在共享冲突 | WinError 5/32及CRT `EACCES`使用最长0.912秒有界重读，POSIX `EACCES`与其他异常仍失败关闭 | 在0.9.3增加高频发布/读取Soak、文件身份观测与故障注入；不得无证据扩大可重试错误集合 |

## 39. 验收标准

当前Process模块设计事实满足：

- [x] 0.5固定Process、Action准入、Agent Saga和Test Profile合同明确分层；
- [x] 0.7 ProcessSpec、Capability、Launch Binding、Lease、Owner协议和Receipt具有严格Schema；
- [x] Process ID、Execution Plan、Spec、Capability、环境和Secret进入启动门禁；
- [x] Lease当前投影、相邻事件、CAS和最新事件完整性持久化；
- [x] POSIX pipe/PTY、stdin、deadline、输出预算和进程组回收通过真实子进程测试；
- [x] Windows挂起Job、ConPTY原子Job属性、输入规范化和Owner丢失进入真机CI；
- [x] 输出在计量和落盘前流式Secret脱敏，并以Receipt/Lease摘要验证；
- [x] 取消、Task取消、关闭、超时、输入/输出上限和启动失败具有明确终态；
- [x] 重启不按PID控制、不重复spawn，证据不足进入unknown；
- [x] Container客户端生命周期复用统一Supervisor并由Sandbox补充实例清理；
- [x] 固定Container Profile产品链使用ExecutionPlanV2 + Supervisor且恢复不重放；
- [x] 历史Eval新运行从旧Process Bridge/Worker迁入Trusted Action + Supervisor链，审批与结果响应丢失不重放已通过全矩阵CI验收；
- [x] 旧Process执行Bridge、Worker和发布器已删除；历史Session事件与`process_output`正文只保留只读Reader并有稳定拒绝/损坏测试；
- [ ] POSIX恶意脱组、Owner强杀和长后台Soak达到预冻结阈值；
- [ ] 可执行文件身份、状态路径、全事件完整性、容量和安全GC闭环；
- [ ] 产品级后台列表、认证重连、分页输出和低基数Telemetry；
- [ ] Windows/macOS/Linux发行环境的权限、升级、恢复和Dogfooding证据。

已勾选项证明当前源码的实现边界，不表示Host Process已经是强Sandbox，也不表示默认产品可安全执行任意第三方
仓库命令。未完成项必须进入后续0.9纵向切片，不以文档声明替代实现和验证。

## 40. 变更维护规则

以下任一变化必须在同一提交更新本文、Schema、源码/测试映射和安全评审：

- `ProcessRequest/Result`、`ProcessSpec/Lease/Capability/Launch`或Owner协议字段、版本和大小限制；
- invocation、Shell物化、PTY、stdin、background和终端EOF语义；
- Execution Plan、Action Approval、Agent Session投影或Test Profile边界；
- Process ID、Owner token/identity、Capability/Implementation digest和HMAC算法；
- Lease状态、迁移表、sequence、CAS、事件表、Schema版本和损坏检查；
- POSIX Session/Group/PDEATHSIG或Windows suspended Job/ConPTY启动顺序；
- 输出脱敏、共享预算、摘要、EOF、Artifact格式和读取校验；
- 取消、超时、关闭、控制丢失、启动握手、unknown和reconcile逻辑；
- run目录、数据库、文件权限、清理、容量、备份和恢复；
- Container复用、默认产品装配、三平台支持或Telemetry声明。

## 41. 相关设计与历史证据

- 当前系统边界：[总体架构](../architecture.md)；
- 授权前置合同：[Execution Plan模块设计](execution.md)；
- 0.5当前增量历史：[Coding Tool Runtime设计](../m05-coding-tools.md)；
- 0.7当前增量历史：[可信执行与工程交付](../m07-trusted-execution-and-delivery.md)；
- 源码研究：[可信执行与交付源码研究](../research/trusted-execution-and-delivery.md)；
- 旧Process生命周期：[ADR 0038](../adr/0038-host-process-lifecycle.md)；
- Action准入与Saga：[ADR 0039](../adr/0039-process-action-plane-admission.md)、
  [ADR 0040](../adr/0040-agent-process-action-saga.md)、
  [ADR 0042](../adr/0042-process-saga-recovery-and-cancellation.md)；
- Artifact与测试Profile：[ADR 0041](../adr/0041-process-output-artifact.md)、
  [ADR 0043](../adr/0043-git-and-controlled-test-feedback.md)；
- 跨平台Owner决策：[ADR 0067](../adr/0067-process-ownership-and-terminal-lifecycle.md)；
- 统一Action方向：[ADR 0069](../adr/0069-unified-coding-action-risk-route.md)。

里程碑和ADR记录当时的切片状态；本文维护`processes`包在标注提交上的现行事实。旧资料中的“后续实现”若已经
落地，应以当前源码、Schema和测试为准；旧链未迁移的边界也不得因新Supervisor存在而被写成已自动解决。

### 41.1 e5无状态证明与旧Profile恢复

e5把固定Profile探测拆为[`AttestedProductProcessProfile`](../../src/harnessix/product_config/process_profile.py)和
`VerifiedProductProcessProfile`。Doctor只构造前者：验证平台Owner实现、Container Engine、不可变镜像、Sandbox、资源和Secret版本，
但不创建`ContainerProcessRuntime`、Lease数据库或业务进程；正式启动才把同一证明与平台Supervisor绑定为后者。

启动恢复旧Process Route时，Owner按上一活动Action配置重新证明旧Profile并重建精确Binding。旧`running/reconciling`先转
`unknown`，Reconciler只读取Process Lease和输出摘要，不再次Spawn；旧Engine、镜像、Owner或Secret版本无法证明时，产品启动
失败关闭而不是退回Host Process。该边界由[`test_action_runtime.py`](../../tests/product_config/test_action_runtime.py)与
[`test_server_and_cli.py`](../../tests/product_config/test_server_and_cli.py)覆盖，真实固定镜像继续由Container集成测试约束。

### 41.2 0.9.3c跨Store孤儿Process扫描

[`PosixProcessSupervisor`](../../src/harnessix/processes/supervisor.py)与`WindowsProcessSupervisor`共享的观察层新增
`active_leases()`，只返回Lease Store中当前非终态的严格`ProcessLease`副本，不返回PID、输出正文、命令或控制句柄。产品恢复扫描
通过最小[`ProductProcessSupervisor`](../../src/harnessix/product_config/action_runtime_types.py)协议使用该清单，避免恢复模块依赖具体
平台实现。

扫描按`lease.plan_id`匹配`executor_id`前缀为`product.process-profile.`的Action Route。只有Route处于
`running/unknown/reconciling`才视为合法恢复归属；Route缺失或已经终态时，扫描调用既有`supervisor.reconcile(process_id)`观察并
收敛Lease，同时将其计为`process_orphan_leases`并阻止产品启动。扫描不会按历史PID发送信号，不重新Spawn，也不把Reconcile成功
外推为Action Route成功。

Action Route的Execute Deadline由所有固定Process Profile最大超时加30秒清理余量决定，且不低于300秒；Process Profile自身Deadline
仍是进程Owner的权威强制期限。两层期限避免Router先于Supervisor的终止、输出排空和Lease提交把写效果误判为普通失败。完整设计见
[0.9.3c详细设计](../changes/m09-3c-action-runtime-fencing-and-recovery.md)和
[ADR 0091](../adr/0091-action-runtime-fencing-and-bounded-reconciliation.md)。

## 42. 变更记录

| 文档版本 | 代码版本 | 日期 | 变更摘要 |
|---|---|---|---|
| 44 | ADR 0168第2版D6增量 | 2026-11-18 | 产品运行时的POSIX Supervisor保有待命Owner：交出Start帧后为下一条命令提前启动Owner，按Start帧里的Process ID定位运行目录；一次只一个、用一次，任何异常回收并现场启动、此后不再准备；Windows不变（`owner_standby.py`） |
| 43 | ADR 0168增量 | 2026-11-16 | Owner回执的轮询间隔从1毫秒起加倍到原固定间隔（等待终态20毫秒、等待启动结果10毫秒），启动结果仍最多轮询500次（`receipt_polling.receipt_poll_delays`） |
| 42 | `a69806a8` 增量 | 2026-11-14 | Windows固定Git读取新增换行设置探测用途：不关闭系统级配置、用户级配置经`GIT_CONFIG_GLOBAL`指向宿主解析的文件，绑定指纹另记用途（ADR 0043第2版） |
| 38 | `dad55d32` 增量 | 2026-11-11 | macOS僵尸进程组：`HostProcessRuntime`发信号被拒绝时等回收后重试，不再误报cleanup_failed并关闭运行时（0.10.0b14） |
| 37 | `b86793a7` 增量 | 2026-11-11 | Windows不再继承带括号的`PROGRAMFILES(X86)`；启动前失败归为确定未执行（0.10.0b13） |
| 36 | `c7b13fb3` 增量 | 2026-11-11 | macOS僵尸进程组：发信号前先回收已退出组长，停止命令不再误报cleanup_failed（0.10.0b11） |
| 35 | `0f1948c3a258943698a8fe3e4309b81e78b8d5b3` | 2026-10-04 | 同步固定0f Windows材料三组Job、核心Trusted Execution五步成功后可读性失败及Snapshot候选本机回归不替代原生验收的边界 |
| 15 | `0bc942bce8aeb22747a06515732936d1a312cd02` | 2026-09-20 | 0.9.3c向产品恢复扫描提供低敏Active Lease清单，明确孤儿Lease只Reconcile、不按PID控制或重Spawn，并让Route期限覆盖Process清理余量 |
| 14 | `0798d84a6ba76d0b658f912c9c41f60b5645629b` | 2026-09-20 | CRT EACCES有界重读与POSIX失败关闭边界由CI 35472231908完成Linux双版本、macOS、Windows、固定Container和Documentation六实例验收 |
| 13 | `634765887237f9bc4d3d2cb6c76f2cc6d554e692` | 2026-09-20 | 根据Windows CI的`receipt_io=0:13:attempt=1`证据补充CRT EACCES有界重读候选，同时固定POSIX EACCES继续失败关闭 |
| 12 | `a81868cae5b8092d565a6f465e8a9441b0e1c67b` | 2026-09-20 | 记录旧Process Action Saga删除、历史只读兼容和Windows归档修复由CI 35453082992完成全矩阵验收 |
| 11 | `3f37fe8ae0646d3327254ce9677110b94f7c5e80` | 2026-09-19 | 同步f3物理删除旧Process执行Saga、历史Session/Artifact只读兼容和稳定拒绝边界 |
| 10 | `89485f321b1a0f73a2e552818298c24b30e3cb3e` | 2026-09-19 | 记录f2c公开意图/派生ProcessSpec绑定、Lease不重放和确定性测试结论由CI 35446341997验收关闭 |
| 9 | `c67f48dfffb683d61c3a91d813c0add25596202f` | 2026-09-19 | 同步f2c Eval Trusted Action对Supervisor的公开意图/派生ProcessSpec绑定、Lease不重放和确定性测试结论候选 |
| 8 | `e5b7a8a4072dcb0ed4992ea94e2e0a8420f24a58` | 2026-09-19 | 记录无状态Profile证明、正式Runtime绑定及旧Profile只对账恢复由CI 35439332019验收关闭 |
| 7 | `27e0b5918c6497dfe9df10e3f5a9d4c0ed08d8f7` | 2026-09-19 | 同步e5无状态Profile证明、正式Runtime绑定及按旧Profile只对账恢复候选；等待关闭CI |
| 6 | `4b28fa4010bf1f9590f86a3c2e639916043894c2` | 2026-09-19 | 记录固定Container Profile默认产品链由CI 35434198163完成真实镜像及七任务验收，并修复本节Markdown换行 |
| 5 | `030deeb31bb9f2ff64b6ecbd8fd7c98c3419ed86` | 2026-09-19 | 同步固定Container Profile进入默认Trusted Action组合、Plan ID到Process ID绑定、取消UNKNOWN和Lease只对账恢复；等待全矩阵CI验收 |
| 4 | `809ed2b1a10f5cb462989a12dddf44f83a9d01ab` | 2026-09-19 | 同步固定Container Process所需的Owner只读输出接口，并把平台能力证明从Supervisor生命周期职责中拆出 |
| 3 | `e717a87e21d7d03b46a44a59ab203f3a8c80f9e9` | 2026-09-13 | 将Windows共享冲突重读扩展为最长0.912秒，并为最终I/O失败增加不含路径与正文的低基数诊断 |
| 2 | `e717a87e21d7d03b46a44a59ab203f3a8c80f9e9` | 2026-09-13 | 根据三平台CI故障增加仅限WinError 5/32的回执有界重读合同及正反故障注入 |
| 1 | `c7449164a2bbf08164472a36c11102dc408ebb15` | 2026-09-12 | 建立Process Runtime现行事实源，区分0.5兼容Saga与0.7跨平台Supervisor，覆盖合同、Lease/CAS、Owner协议、POSIX/Windows/PTY、输出脱敏、取消恢复、Container复用、测试和已知限制 |

## 26. 正式公开失败摘要与诊断工件边界

[`public_output.py`](../../src/harnessix/processes/public_output.py)定义严格额外字段拒绝的
PublicProcessStreamSummary、PublicProcessOutputSummary与PublicEvalOutputSummary；
与[`trusted_output.py`](../../src/harnessix/processes/trusted_output.py)的既有public_output形状一致，
不改变JSONL文档或canonical_digest。公开流只含字节计数、摘要、截断与EOF，不含stdout正文。
失败摘要须绑定计划Profile与Process ID，停止原因受有限ProcessStopReason约束；Eval passed只由终态派生。
complete=false可能来自归档截断，不能因此误报持久流损坏；complete=true要求双流EOF且无持久截断。

Router只保留通过合同的失败元数据，诊断字节继续由Owner重建并在所属Session中发布Artifact。
Gateway核对Output SHA及ArtifactRef SHA，但Shape验证不替代Owner字节完整性、Store所属域及权限。
详细架构、字段、正常/失败/恢复时序、兼容与测试映射见
[结构化失败详设](../changes/m09-4a-returned-failure-boundary.md)及[正式回归](../../tests/trusted_actions/test_process_failure_projection.py)。
成功Eval测试不通过仍为业务结果，不改变FAILED/UNKNOWN恢复语义，不增加新部署组件。


## 34. 成功Process与Eval反馈的Owner投影合同

[`PublicProcessOutputSummary / PublicEvalOutputSummary`](../../src/harnessix/processes/public_output.py)仍只包含
有界元数据，诊断字节继续由Owner归档。Gateway成功投影不再跳过校验：要求计划profile、process_id、
正式Artifact引用和审计双SHA一致。Process零退出成功，Eval非零退出仍SUCCEEDED但passed=false。

投影独立预算为1MiB/64层/10256节点/10秒，不改变Process运行、I/O收集和归档自身预算；不能用
投影超时证明Process已失败。实际动作Audit保持事实，Runtime反馈失败走查询优先终结，不重启命令。
参见[成功输出投影详设](../changes/m09-4a-success-output-projection-boundary.md)及
[正式Lease形状回归](../../tests/trusted_actions/test_process_success_projection.py)。

## 0.9.4a 类型化二进制公开与持久前保护

新增独立Start v2私有封套，嵌套原v1并携带仅保护用途的有界瞬时原材料。父Supervisor在创建Lease前验证池、联合模式与控制帧，Owner先脱敏再计量、Hash及落盘；模型材料不进入目标环境、argv、Lease或回执。

[完整增量详设](../changes/m09-4a-typed-binary-output-publication.md)提供接口/字段、四种图、伪代码和逐步源码阅读路径；
[固定版本验收](../validation/typed-binary-publication-2026-09-28-v1/README.md)区分真实本机Owner、产品合同替身、独立旧版负例及完整回归。
普通自定义Base64、历史Session、跨重启正文证明、其他出口与整体发布仍开放，不能从当前切片推导全部Secret安全。

## Process事实的停机备份与只读校验

[`SQLiteProcessLeaseStore`](../../src/harnessix/processes/supervision_store.py)新增只读构造模式，不准备目录或执行DDL。
完整备份可携带原Process Lease库和受管Run目录；缺少相应库的输出文件不能被接纳。
原Lease的执行计划、Owner身份、回执HMAC及stdout/stderr摘要由
[`state_backup_records.py`](../../src/harnessix/product_config/state_backup_records.py)核验。

运行中Process事实拒绝形成停机备份；终态和`UNKNOWN`按原事实保存。
验真不构造Supervisor，不读取历史PID的当前系统归属，不杀进程，也不再次执行命令。
原生端口存在不证明完整Windows产品可用；平台限制和实际验收分别记录。
完整持久化、取消、故障及测试范围见[产品备份详设](../changes/m09-r1-product-state-backup.md)。

## 固定Windows Git只读进程装配

[`git_read_windows.py`](../../src/harnessix/processes/git_read_windows.py)提供固定Git查询的宿主装配：
换行设置探测（ADR 0043第2版）使用独立用途的绑定：环境不关闭系统级配置，`GIT_CONFIG_GLOBAL`指向宿主解析出的
用户级配置文件，指纹另记用途`git-user-line-endings/v1`；原完整Execution Plan先落盘，随后由原WindowsProcessSupervisor启动唯一Owner；
取消包括启动线程期间取消，先通过私有Token请求停机并排空，再交付原取消信号。
Plan、Lease、签名Receipt和双流仍位于原`execution-plans.db`及`process-owner/`。
启动只收敛source_id=`harnessix.git_read`的旧只读查询，不重放、不用历史数字PID控制进程。
该类`UNKNOWN`在后继启动继续拒绝；单次启动最多收敛16件本类活动Lease，超过上限在收敛前拒绝。
首轮原生焦点失败独立保留，冷Receipt退出回归增加Owner线程栈与有界回收，不能将CI中断计作完成。
有界诊断确认Windows主线程关闭阻塞读FD导致Owner不能独立退出；读线程成功启动后持有该FD关闭责任。
快速命令归属核验前移到恢复挂起目标之前，并使用原已打开Handle，不在恢复后重新按PID判定启动结果。
共享Lease/Receipt状态及POSIX Owner不变；原生冷Receipt、快速退出码、取消与产品备份仍由实际Windows运行验收。
`4b643f1`原生焦点34通过、5跳过、1失败，Owner及固定读取回归已通过，完整备份来源Root权限仍失败；
实际原件与Go/No-Go见[Git与Owner验证报告](../validation/windows-native-git-read-2026-09-28-v1/README.md)。
详见[Windows Git读取设计](../changes/m09-r4-windows-native-git-read.md)。

## Windows私有状态与完整恢复增量

[总体与详细设计](../changes/m09-r1-windows-private-state.md)统一Windows产品Root、SQLite、
事务Blob及Process目录/输出的创建与备份验权：新受管目录采用用户Owner、protected用户/SYSTEM
可继承双ACE；非Key子文件采用有限TokenOwner和精确私有继承形态。
原Key目录/Key仍要求用户Owner、protected、双ACE flags=0，不能使用状态例外。
既有旧式或公开权限目录只拒绝，不自动修改ACL。原Root锁、SQLite锁、备份清单、来源验真及恢复状态机不变。
原生默认SDK验收扩展至完整备份、同机Root恢复及重开读取旧事实；部分断言或本地skip不构成通过。

## Windows原始字节输出与并发Receipt发布

[`owner_output.py`](../../src/harnessix/processes/owner_output.py)及
[`supervisor.py`](../../src/harnessix/processes/supervisor.py)明确采用二进制FD，确保LF/CRLF、Ctrl-Z、
NUL及无效UTF-8均不经CRT转换。脱敏、输出额度、部分写入和原MAC仍按实际持久前缀计量。
[`windows_receipt.py`](../../src/harnessix/processes/windows_receipt.py)通过Workspace的原生低层IO
完成Flush后的单次NT名称切换；旧Reader保留旧MAC快照，新Reader获得新回执，原序号/CAS推进规则不变。
写入前失败仅清理本次临时Handle；Rename错误或未决不自动删、重试或降级。

[完整详设第20节](../changes/m09-r1-windows-private-state.md#20-原始字节持久化与windows回执并发发布)
包含需求、数据流、时序、字段、伪代码及失败/部署边界；原快速退出与SDK完整恢复仍须原生验收。
历史摘要不符只拒绝，不转换旧文件或补签。共享IO不引入Process到Delivery依赖，也不修改治理阈值。

正式Windows Receipt读取使用同一共享端口的只读ShareRead/Delete模式，禁止Write共享；
旧FD保留原MAC，名称切换后的新读者验证新MAC。外部不兼容CRT Reader仍拒绝，不自动绕过。
原Key、锁及备份源共享不变；转换后的FD与转换前原Handle各有唯一关闭归属。
详见[原生后继事实和读取合同](../changes/m09-r1-windows-private-state.md#208-后继原生事实与正式reader合同)。

固定实现`9186cb2`原生Git/Owner/完整备份焦点119通过、5跳过，原事务/审批60通过，Session认证88通过。
后继产品重启基准仍有2个启动失败，整体Windows Job失败；
[完整原件与评审结论](../validation/windows-private-state-2026-09-28-v1/README.md)保留失败，不关闭首发门禁。

## Windows Receipt未绑定快照的名称周转

[完整设计](../changes/m09-r1-windows-receipt-snapshot.md)区分损坏与旧Handle无名称：
后者不接受正文或更新Lease，只释放原资源、在原七次总预算内重新打开同一受管名称。
普通文件、单链接、固定父链、最终路径、MAC及序号不放宽；MAC、非法来源与正文错误不重试。
路径观察失败时只有同一Handle链接数已为零才归入周转，不扩大通用Windows Workspace规则。
原生打开/元数据Barrier和固定旧绑定负对照必须实际成立，才能验收该候选；
原SDK Git链偶发失败尚不能归因于这一窗口，后继原焦点成功不替代候选专项结果。

## Git交付用途与原进程流合同

[`HostProcessRuntime`](../../src/harnessix/processes/runtime.py)只扩充宿主环境键名白名单：
`GIT_NO_REPLACE_OBJECTS`、`GIT_NO_LAZY_FETCH`、`GIT_ALLOW_PROTOCOL`。
白名单本身不进入原绑定摘要；普通Git的有效环境和限额未改变，因此默认宿主绑定载荷保持。
模型不能通过此白名单指定环境，交付用途的环境与命令由原宿主装配固定。

[`WindowsGitReadProcess`](../../src/harnessix/processes/git_read_windows.py)只在交付用途启用
`purpose=git-delivery-baseline/v1`绑定、禁用lazy fetch及9MiB ProcessSpec输出护栏；
原默认绑定、8MiB输出阈值、Owner、Lease、原始字节及脱敏发布合同不变。
POSIX与Windows完整读取仍要求正常退出、完整stdout/stderr EOF；1MiB前缀截断不等于完整流截断。
产品使用原`observed_bytes/observed_sha256`核对8MiB以内原对象，不扩大捕获前缀或可接受镜像容量。
Windows的`ProcessOutputObservation`仍描述脱敏后字节，不得用于原始Git blob证明。
后继私有Receipt v2独立认证原始统计，旧v1、缺失认证及被保护改写的元数据必须拒绝，不能停用落盘保护。

原Windows Execution/Owner输出属于正式既有Process持久布局；本切片不创建Git业务账本或第二套进程模型。
详见[`基准详细设计`](../changes/m09-r4-product-git-baseline.md)及
[`离线端口契约`](../../tests/tools/test_git_delivery_reader.py)；模拟不替代同候选原生Job/NTFS验收。

### Windows pipe原始统计与安全发布分离

[`CapturedProcessOutput`](../../src/harnessix/processes/owner_output.py)在脱敏前累计原始字节数和SHA256，
随后沿原流程更新脱敏观察与有界持久前缀。新增统计只有`observed_bytes/sha256/eof`，
不缓存额外原始正文、不创建raw输出文件，也不替换原`ProcessStream`或`ProcessLease`字段。
短保护值被替换为更长占位符时，两组计数可以大小相反，不能互相推导。

[`Receipt v2`](../../src/harnessix/processes/owner_receipt.py)要求`raw_stdout/raw_stderr`同时存在，
同一MAC覆盖版本、原生命周期事实及两组新观察。v1仍按原模型、规范化字节和MAC验证；
新Reader显式识别v1/v2，旧Reader拒绝v2，不降级、不补零、不重签历史。
正式机器合同分别为[原v1](../../spec/process-owner-receipt-v1.schema.json)与
[新v2](../../spec/process-owner-receipt-v2.schema.json)，原v1 Schema不修改。

[`Windows Owner`](../../src/harnessix/processes/windows_owner.py)仅对真实pipe签发v2，
读取前明确设置CRT二进制模式；ConPTY继续v1。原输出限额数值保持，pipe原始双流与
脱敏双流分别检查同一限额，EOF保护尾窗发布也不能绕过。取消、超时等既有停止原因不被限额覆盖。
原始统计推进会触发既有有界进度发布，即使脱敏器尚未吐出正文也不遗漏已观察进度。

[`Supervisor`](../../src/harnessix/processes/supervisor.py)的私有终态读取端口重新核验MAC，
并与原退出Lease的身份、时间、退出原因、发布观察及已接受序号交叉核对；终态缓存不能代替原件认证。
[`完整备份Reader`](../../src/harnessix/product_config/state_backup_records.py)共用双版本解析，
恢复保留原Receipt字节、只校验现有文件、不按PID控制或重放进程。含v2的新状态不能广告可供旧Reader降级恢复。

总体及详细设计、字段、伪代码、失败矩阵和原生验收条件见
[原始Git观察设计](../changes/m09-r4-authenticated-raw-git-observation.md)。
本机合同、真实POSIX Owner和备份恢复通过，不构成Windows CRT、Job、NTFS或消费者环境验收。


### POSIX pipe原始认证与Git受控执行增量

[`posix_owner.py`](../../src/harnessix/processes/posix_owner.py)对pipe的运行、正常退出、
启动失败及未知结算发布原Receipt v2，沿已有CapturedProcessOutput取得raw统计；PTY保持v1，
不推断合并终端输出为独立pipe事实。历史v1仍按原字节/MAC验证，不重签或迁移旧回执。

原始双流与保护后双流分别按原ProcessSpec额度限流，EOF尾窗同样检查，不扩大任何配额。
唯一的进度位置和启动失败回执构造现在位于
[`owner_output.py`](../../src/harnessix/processes/owner_output.py)，Windows旧观察模块保留兼容导出。
各平台正常/未知生命周期仍由原Owner发布，PID控制、Session/Job回收及Store CAS语义不变。

[`Git受控IO详设`](../changes/m09-r4-git-supervised-command-io.md)说明新产品内部端口如何
消费原批准并在取消/超时后结算Owner；stdio正文和原始输出不进入Plan或公开日志。
正常命令结果要求MAC、原Lease终态、EOF、长度、SHA与完整持久正文一致；内部命令成功
不等于业务Commit或完整8MiB对象支持。默认产品Git写入、完整业务备份和商用R4仍开放。


## 完整对象输入对原进程契约的消费

[完整对象输入设计](../changes/m09-r4-git-object-material-input.md)不修改本模块的Owner协议、
通用1MiB输入、MAC、Lease或关闭状态机。原Supervisor启动安装包内固定基础Python根程序，
根PID必须与认证Lease一致；内层Git留在原POSIX进程组或Windows Job，不新建独立进程树。

根stdin只消费不超过64KiB的manifest和EOF；完整8MiB正文由受信子程序核验后取得RO普通文件。
原Owner认证根程序双流，不能宣称直接观察了Git stdin。
正文保护使用原Owner启动前校验并冻结的同一集合，物化结果仍须完整独立对象回读。

Git宿主的可能送达标志覆盖 `Supervisor.__aexit__` 与私有清理，原关闭失联不能覆盖业务未知效果。
此归类不吞掉原关闭故障或伪造Lease终态；实际原回执与恢复核对仍为进程事实权威。
真实故障与快照死亡屏障保留PID、MAC、raw EOF/长度/SHA及实际回收验证，
单机跳过Windows测试不等于原生验收通过。默认Git写入、完整业务恢复及商用门禁继续开放。

## Windows完整Git材料并行原生验收（当前）

本模块的Windows Supervisor、Owner、Receipt、原始流观察及完整对象输入进程契约保持不变；旧CI认证raw／Git
合并的27个选择器迁至`windows-git-native-material`的三个独立Windows矩阵组：
`authenticated-raw`（16项）、`object-input`（6项）和`cas-reference`（5项）。
各矩阵成员使用同一CI候选提交、锁定依赖，
`fail-fast=false`，各pytest步骤仍为5分钟；原`windows-trusted-execution` job其余所有步骤保持。

本次仅改变CI调度与验收边界，不是生产缺陷修复。原完整8MiB容量、对象格式和原断言不变，
原材料源码与原最低专项18输入均不改。并行矩阵可能增加总runner分钟，不声称原CI总预算保持。
固定`0f1948c3a258943698a8fe3e4309b81e78b8d5b3`的[CI Run37136790041](https://github.com/carrie1988/Harnessix/actions/runs/37136790041)、attempt 1中，
authenticated-raw、object-input和cas-reference三个完整Windows材料Job分别为141秒、180秒和119秒并均为`success`；27个selector和1306个本地收集参数节点的集合保持不变，
不得表述为Windows原生1306节点无跳过通过。

核心[windows-trusted-execution Job111242837353](https://github.com/carrie1988/Harnessix/actions/runs/37136790041/job/111242837353)的NTFS事务与审批编码写链、Git读取与取消回收、产品重启与State创建、
完整业务状态备份、完整业务状态恢复五个业务步骤均为`success`，其后readability检查失败，整个Run仍为FAIL，后续广泛回归未运行。
[容器沙箱Job111242837229](https://github.com/carrie1988/Harnessix/actions/runs/37136790041/job/111242837229)和[文档Job111242837340](https://github.com/carrie1988/Harnessix/actions/runs/37136790041/job/111242837340)为`success`。
旧[Run37134036729](https://github.com/carrie1988/Harnessix/actions/runs/37134036729)及308秒失败保留，不认定308秒为唯一超时根因。

Snapshot候选修复后的本机材料回归为1283通过、23个Windows-only跳过、零失败／错误；新增4项直接helper请求序列断言后，相关测试现为12项，最终关联回归为58节点、54通过／4个Windows-only跳过、零失败／错误。
该结果不替代进程Owner、回执、Windows原生材料或完整产品验收。固定0f的原生`PASS`不证明Snapshot候选的原生`PASS`，R4及R1～R6仍保持开放。

完整分组契约、失败／取消语义、步骤保持及原生验证边界见
[Windows完整Git材料的并行原生验收详设](../changes/m09-r4-windows-native-material-acceptance.md)。
