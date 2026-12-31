# Harnessix Code

**在本机终端运行、模型自选、每一步受控的 Coding Agent。**

Harnessix Code 根据任务描述自主完成读代码、改代码、运行测试并给出总结。文件修改须经用户批准，命令默认在系统沙箱内执行，进程崩溃后可恢复，全过程在本机留有记录。模型由用户自行选择，既可使用云服务，也可使用自行部署的模型。

> **当前为公开预览版（Beta），不是正式商用版本，不提供任何担保。** 请在可以通过 Git 回退的仓库中使用。
>
> 主干已换用新的 Agent 核心，与 0.10.0b65 的正式对比评测还没有结论。需要稳定的版本时安装 0.10.0b65：
> `uv tool install --python 3.12 harnessix==0.10.0b65`。两个版本的会话数据互不相通。

## 产品定位

- **面向对象：** 希望在本机代码仓库中使用 Coding Agent，同时对模型选择、执行权限和数据去向保持控制的开发者与团队。
- **典型任务：** 缺陷修复、功能修改、补充测试、代码阅读与排查。
- **使用方式：** 终端全屏界面交互使用，或以无头模式接入脚本与 CI。

## 核心特点

| 特点 | 说明 |
|---|---|
| 模型自选 | 不绑定任何模型或厂商：支持 OpenAI 兼容接口与 Anthropic 接口，云服务与自托管模型均可接入 |
| 每一步受控 | 修改文件前展示完整差异并等待批准；沙箱外的命令逐条批准 |
| 默认沙箱 | 命令默认在系统原生沙箱内执行：不能联网，不能写 `.git` 和工作区以外的位置，读不到凭据目录 |
| 可恢复、可审计 | 会话、审批和每一步操作都记录在本机；崩溃或断线后可以继续，已发生的副作用不会被盲目重放 |
| 本地优先 | 代码和对话只发送给用户配置的模型服务商；没有遥测，不向项目方发送任何数据 |
| 开放集成 | 提供终端界面、无头模式、stdio App Server 和 Python SDK，支持 Skills 与 MCP |

## 功能

| 功能 | 说明 |
|---|---|
| 代码读写 | 读取与搜索代码；修改前展示差异；可撤销 Agent 在 7 天内对一个文件最近的修改 |
| 运行命令 | 沙箱内命令（如运行测试）自动执行；需要联网或写 `.git` 时申请在沙箱外执行，由用户批准 |
| 审批 | 逐次批准；可在本会话自动接受文件修改；沙箱外的只读命令不询问，并可按命令前缀保存“以后不再询问”规则 |
| 上下文 | 按模型上下文窗口自动压缩较早的内容；读取仓库中的 `AGENTS.md` 作为项目指令 |
| Git | 查看状态和差异；用户明确要求时，经批准后提交；不会推送 |
| 费用 | 已内置牌价的模型显示费用上限；无头模式可用 `--max-cost` 限制单个任务的费用 |
| Skills | 按需加载个人或仓库内的任务说明，见[使用 Skills](https://github.com/carrie1988/Harnessix/blob/main/docs/operations/skills.md) |
| MCP | 在本机启动用户逐个信任的 MCP Server，每次工具调用都需批准，见[使用 MCP](https://github.com/carrie1988/Harnessix/blob/main/docs/operations/mcp.md) |
| 联网 | 读取网页；设置 `TAVILY_API_KEY` 后可以搜索。每次由用户批准，不能访问内网地址 |
| 子代理 | Agent 可以把独立的子任务交给子代理，同样受审批与限额约束 |
| 集成 | 终端界面 `harnessix code`、无头模式 `harnessix exec`（输出 JSON 摘要）、stdio App Server、Python SDK |

**尚未提供：** Hooks、IDE 插件、图片输入、自动更新。

## 平台与兼容性

| 项目 | 支持情况 |
|---|---|
| macOS | 支持；使用系统自带的 Seatbelt 沙箱，无需额外安装 |
| Linux | 支持 glibc 2.34 及以上（例如 Ubuntu 22.04、Debian 12、RHEL 9）；沙箱依赖 bubblewrap，安装方法见[用户手册](https://github.com/carrie1988/Harnessix/blob/main/docs/operations/user-manual.md) |
| Windows | 预览支持，暂不建议用于日常工作：没有本机沙箱，命令在 PowerShell 中执行，除只读命令和已保存规则的命令外逐条批准；需要沙箱时可在 WSL2 中按 Linux 方式使用 |
| Python | 3.14；通过 [uv](https://docs.astral.sh/uv/) 安装时自动准备，无需单独安装 |
| Git | 推荐安装；工作区位于 Git 仓库内时自动启用 Git 工具 |
| 模型（向导预设） | DeepSeek 官方、阿里云百炼（通义千问、DeepSeek）、智谱 GLM |
| 模型（其他云服务） | 兼容 OpenAI Chat Completions 接口的服务，以及 Anthropic 接口 |
| 模型（自托管） | 同机或局域网内的 OpenAI 兼容端点，需支持工具调用并在流式响应中返回用量；已实测 vLLM 和 Ollama，见[接入自托管模型](https://github.com/carrie1988/Harnessix/blob/main/docs/operations/self-hosted-models.md) |

沙箱不可用时不会静默降级：所有命令改为在沙箱外执行，并逐条要求批准。

## 安装与使用

**前置条件：** 已安装 [uv](https://docs.astral.sh/uv/)，并持有一个模型服务的 API Key（或自托管模型的端点地址）。

```bash
# 1. 安装（需要 Git；国内网络可追加 --index-url https://mirrors.huaweicloud.com/repository/pypi/simple 加速其余依赖）
uv tool install --python 3.14 git+https://github.com/carrie1988/Harnessix

# 2. 配置模型：按向导选择服务商和模型
harnessix code configure

# 3. 设置 API Key（变量名以向导提示为准，以下以 DeepSeek 为例）
export DEEPSEEK_API_KEY=你的Key
#    Windows PowerShell：$env:DEEPSEEK_API_KEY="你的Key"

# 4. 启动前检查：确认配置、沙箱、Git 和模型均可用
harnessix code doctor /path/to/repo --probe-model

# 5. 启动
harnessix code /path/to/repo
```

启动后的使用步骤：

1. **确认信任目录。** 首次在某个目录运行时需要确认，只信任自己的或来源可靠的代码。
2. **描述任务。** 在底部输入框输入任务并按 `Enter` 发送，例如“运行单元测试并修复失败的用例，不要修改测试文件”。
3. **审批。** 需要批准时审批窗口自动弹出，显示完整差异或待执行的命令，可批准或拒绝；拒绝时可以写明原因，Agent 会据此调整。
4. **查看结果。** 任务结束后 Agent 给出总结，用 `git diff` 检查改动。
5. **退出。** 按 `Ctrl+Q`；下次在同一目录启动时自动回到上次的会话。

常用按键：`Ctrl+A` 审批，`Ctrl+E` 切换自动接受修改，`Ctrl+S` 追加说明，`Ctrl+X` 取消任务，`F1` 帮助。

常用命令：

| 命令 | 作用 |
|---|---|
| `harnessix exec --trust-workspace --approval-mode auto-edit --prompt "..."` | 无头模式：运行一个任务，自动接受文件修改，结束后输出 JSON 摘要 |
| `harnessix code approvals` | 查看、撤销已保存的“以后不再询问”规则 |
| `harnessix data diagnostics /path/to/repo --output diag.json` | 生成不含代码和对话的诊断文件，用于反馈问题 |
| `uv tool upgrade harnessix` | 升级 |
| `uv tool uninstall harnessix` | 卸载（不会删除 `~/.harnessix` 中的配置和会话） |

完整的安装、配置、功能和排障说明见[用户手册](https://github.com/carrie1988/Harnessix/blob/main/docs/operations/user-manual.md)。

## 安全与隐私

- 沙箱内的命令不能联网，不能写 `.git` 和工作区以外的位置，读不到 `~/.ssh` 等凭据目录和工作区内的 `.env` 文件。
- 沙箱外的命令与用户本人权限相同，因此需要批准。
- API Key 只从环境变量读取，不写入配置文件，并在输出和记录中按机密保护。
- 代码和对话只发送给用户配置的模型服务商。Harnessix 没有遥测，不向项目方发送任何数据。
- 会话数据保存在本机，默认位于 `~/.harnessix`。

**已知限制：** 预览版尚未经过独立的第三方安全审计；沙箱内的命令可以读取拒读清单以外的文件，这些内容可能随工具结果发送给模型服务商。完整的安全边界和限制见[安全说明](https://github.com/carrie1988/Harnessix/blob/main/SECURITY.md)、[隐私说明](https://github.com/carrie1988/Harnessix/blob/main/PRIVACY.md)和[威胁模型](https://github.com/carrie1988/Harnessix/blob/main/docs/threat-model.md)。

## 评测结果

> 以下是 0.10.0b65 的成绩。Agent 核心改用 dcode 之后的版本需要重新评测，结果出来后更新本节。

2026 年 11 月，在 SWE-bench Multilingual 上与 [mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent) 做了同条件对照。解决率与耗时同等重要，两项一并给出。

| 系统 | 解决率（官方判分） | 平均耗时（每个任务） |
|---|---|---|
| Harnessix（本版本） | 56.0%（47/84） | 20.9 分钟 |
| Harnessix（此前的版本，2026-11-10 构建） | 49.1%（27/55） | 29.0 分钟 |
| mini-swe-agent 2.4.6 | 41.8%（33/79） | 15.9 分钟 |

- **解决率：** 比 mini-swe-agent 高 14.2 个百分点（按题目重采样的 95% 区间为 +1.2 到 +27.8）；比此前的版本高 6.9 个百分点（区间 −4.8 到 +19.0，样本量下不能确定）。
- **耗时：** 比此前的版本少 29%（比值 0.71，区间 0.60 到 0.85）；是 mini-swe-agent 的 1.31 倍（区间 1.10 到 1.55）。

**评测条件**（数字只在下列条件下可比，条件不同的成绩不能直接对比）：

| 项目 | 条件 |
|---|---|
| 题集 | SWE-bench Multilingual（Harbor 数据集版本 37db1088）中以随机种子 20261111 抽取的 30 题（按语言分层，每个仓库最多 2 题；排除题面里带有修复 PR 链接或补丁的题；无法评测的题由同语言的备选题替补），覆盖 Java、Go、Rust、C/C++、JavaScript/TypeScript、PHP、Ruby 共 22 个仓库；抽取后没有用于调优。其中 2 题在本评测环境里连标准答案都通不过官方判分（一题的测试需要 IPv6），对所有系统剔除，有效 28 题 |
| 运行次数 | 本版本与 mini-swe-agent 各 3 次，此前的版本 2 次；因环境故障无效的运行不计入（mini-swe-agent 5 次，此前的版本 1 次） |
| 评测日期 | 2026-11-12 至 2026-11-13；三个系统使用同一台服务器上的同一个模型服务 |
| 判分 | SWE-bench 官方判分程序（swebench 5.0.2），对导出的完整补丁判定；任务由 Harbor 0.25.0 调度 |
| 模型权重 | Qwen3.8-Flash-Next 的 INT8 量化版本（W8A8：权重按通道 INT8、激活按 Token 动态 INT8），不是官方发布的原始精度权重 |
| 推理服务 | vLLM 0.29.0，8 张海光 DCU K100_AI 上运行 2 个副本（每个副本 4 卡张量并行）；最大上下文 262144 Token；开启前缀缓存和 MTP 投机解码（每步 1 个投机 Token）；每个副本最多同时处理 32 个请求 |
| 思考模式 | 三个系统都关闭（请求中 `enable_thinking=false`），运行记录中没有思考内容 |
| 采样参数 | 三个系统都不在请求中指定，使用模型自带的默认值：temperature=1.0、top_p=0.95、top_k=20 |
| 并发 | 同时运行 4 个任务，每个任务固定使用其中一个副本 |
| 运行环境 | 两者都直接在任务容器内执行命令，任务执行期间断网；Harnessix 以无人值守模式运行（自动批准），mini-swe-agent 以 yolo 模式运行 |
| 提示词与工具 | 各用自己的。mini-swe-agent 使用 2.4.6 自带的 SWE-bench 配置，模板原文未改，只改了下表的预算并关闭思考；Harnessix 使用产品内置的系统指令和工具，外加一段描述任务的模板 |
| 耗时口径 | 从任务开始到 Agent 结束的实际用时，包含模型推理和命令执行；与硬件和并发有关，只能在同一环境内比较 |

每个任务的预算：

| 预算项 | Harnessix | mini-swe-agent 2.4.6 |
|---|---|---|
| 模型调用次数 | 最多 100 次 | 最多 100 次 |
| 时长 | 最长 60 分钟 | 最长 60 分钟 |
| 单条命令 | 最长 900 秒 | 最长 900 秒 |
| 单次模型请求 | 最长 1800 秒 | 最长 1800 秒 |
| 单次回复的输出上限 | 16384 Token（实测单次最多 7921，没有触及） | 不设，受服务端上下文 262144 Token 约束（实测单次最多 2637） |
| 累计 Token 上限（输入加输出） | 本版本 1000 万，此前的版本 600 万；都没有任务触及（单题实际最多：本版本 740 万，此前的版本 406 万） | 不设（费用上限关闭） |
| 上下文 | 声明 262144 Token，按产品默认自动压缩（本版本在评测中没有触发压缩） | 保留完整历史，不压缩 |

**与模型发布方公布的成绩不能直接比较。** Qwen3.8-Flash-Next 的模型卡给出的 SWE-bench Multilingual 成绩是 81.0，条件是 mini-SWE-agent、temperature=1.0、top_p=0.95、256K 上下文；该模型默认开启思考，模型卡建议为智能体任务留足输出长度（思考内容 262144 Token、最终回复 131072 Token），没有说明每题的调用次数和时间上限。本评测关闭了思考，使用 INT8 量化权重，每题最多 100 次调用和 60 分钟，任务执行期间断网，只抽取了 30 题；在这些条件下，同一个 mini-swe-agent 的解决率是 41.8%。本评测的目的是在完全相同的条件下比较 Agent 框架本身，不是测量模型能达到的最高成绩。

**合入后的复测：** 上表测的是 2026-11-13 的构建，它包含本版本全部的 Agent 改动。合入主线（同时带入此间主线的修复）后，在改进过程中用过的另一组 30 题上各跑 2 次复测：解决 35/60（合入前同一组题为 33/60），平均耗时 18.1 分钟（合入前 20.9 分钟），没有出现新类型的异常结束。复测之后才合入的主线修复（0.10.0b39、0.10.0b40：搜索到时限时返回已找到的结果、命令说明的补充等）没有在评测集上单独测过。

另外两组题上的结果（模型服务、思考模式、采样参数和预算同上；本版本的结果测于 2026-11-13 至 2026-11-14，此前的版本和 mini-swe-agent 的结果测于 2026-11-10。例外：Verified 一行中此前的版本单次回复输出上限是 4096 Token，有 1 题因此中断）：

| 题集 | Harnessix（本版本） | Harnessix（此前的版本） | mini-swe-agent |
|---|---|---|---|
| SWE-bench Multilingual 另外 30 题中的 29 题，各 2 次；这批题在改进过程中被逐题分析过，结果偏乐观 | 67.2%（39/58），18.6 分钟 | 56.9%（33/58），26.1 分钟 | 67.9%（36/53），12.0 分钟 |
| SWE-bench Verified 25 题中的 23 题（Python），各 1 次 | 16 题，15.4 分钟 | 17 题，15.2 分钟 | 17 题，7.6 分钟 |

**怎么读这些数字：**

- 在没有参与调优的多语言题上，本版本的解决率高于 mini-swe-agent；在另外两组题上两者持平。
- 耗时仍高于 mini-swe-agent：多语言题上约 1.3 到 1.6 倍，Python 题上约 2 倍，并且 Python 题上相比此前的版本没有改善。
- 样本量小，只用了一个模型，多次运行之间有波动；基准成绩不代表在真实项目中的表现。

## 文档

- [用户手册](https://github.com/carrie1988/Harnessix/blob/main/docs/operations/user-manual.md)：安装、配置、使用步骤和全部功能
- [Beta 快速上手](https://github.com/carrie1988/Harnessix/blob/main/docs/operations/beta-quickstart.md)：最简步骤与常见问题
- [配置参考](https://github.com/carrie1988/Harnessix/blob/main/docs/operations/configuration.md)、[诊断](https://github.com/carrie1988/Harnessix/blob/main/docs/operations/diagnostics.md)、[状态备份与恢复](https://github.com/carrie1988/Harnessix/blob/main/docs/operations/recovery.md)
- [架构](https://github.com/carrie1988/Harnessix/blob/main/docs/architecture.md)、[设计文档索引](https://github.com/carrie1988/Harnessix/blob/main/docs/README.md)、[路线图](https://github.com/carrie1988/Harnessix/blob/main/docs/roadmap.md)
- [更新记录](https://github.com/carrie1988/Harnessix/blob/main/CHANGELOG.md)、[项目早期的里程碑记录](https://github.com/carrie1988/Harnessix/blob/main/docs/readme-milestone-history.md)

## 反馈与支持

- 使用问题和建议：在 [GitHub Issues](https://github.com/carrie1988/Harnessix/issues) 提交，可附上诊断文件。
- 安全问题：请勿公开提交 Issue，按[安全说明](https://github.com/carrie1988/Harnessix/blob/main/SECURITY.md)私下报告。
- 反馈中请勿附带密钥、客户数据或未公开的源码。

## 许可

社区版按 [AGPL-3.0-only](https://github.com/carrie1988/Harnessix/blob/main/LICENSE) 发布。闭源使用见[商业许可说明](https://github.com/carrie1988/Harnessix/blob/main/COMMERCIAL_LICENSE.md)，品牌规则见 [TRADEMARKS.md](https://github.com/carrie1988/Harnessix/blob/main/TRADEMARKS.md)，第三方依赖见 [THIRD_PARTY_NOTICES.md](https://github.com/carrie1988/Harnessix/blob/main/THIRD_PARTY_NOTICES.md)。贡献代码前请阅读[贡献指南](https://github.com/carrie1988/Harnessix/blob/main/CONTRIBUTING.md)。
