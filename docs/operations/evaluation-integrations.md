---
doc_type: deployment-design
status: current
version: 12
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners: [core]
modules: [evals, observability, sdk]
related_adrs:
  - docs/adr/0110-evaluation-integrations.md
  - docs/adr/0120-system-neutral-evaluation-platform.md
  - docs/adr/0121-external-boundary-native-process-profile.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/evaluation/test_multilingual.py
  - tests/evaluation/test_steps.py
  - tests/evalkit/test_harbor.py
  - tests/evalkit/test_langfuse.py
  - tests/integrations/product/test_harbor_protocol.py
  - tests/integrations/product/test_harnessix_steps.py
  - tests/integrations/test_harbor_adapter.py
  - tests/integrations/test_harbor_pipeline.py
  - tests/integrations/test_harnessix_configs.py
  - tests/integrations/test_network_isolation.py
  - tests/integrations/test_model_relay.py
  - tests/integrations/test_official_grader.py
  - tests/integrations/test_swebench_tasks.py
supersedes: []
---

# 评测接入：Harbor、SWE-bench 与 Langfuse

## 1. 用哪一条

| 目的 | 做法 |
|---|---|
| 检查一次改动是否让工程任务退步 | [`benchmarks/engineering`](../../benchmarks/engineering/)，只需要 Docker，见[测试与评测规范](../testing-and-evals.md) |
| 比较 Harnessix 两个版本的解决率与耗时 | [`benchmarks/multilingual`](../../benchmarks/multilingual/)，见第 2 节 |
| 与其他编程 Agent 比较，或者重新读取以前的运行 | 旧流水线 [`pipeline.py`](../../integrations/harbor/pipeline.py) 与 [`evalkit`](../../packages/evalkit/)，见第 5 节 |

前两种由 AgentWeft 的评测工具冻结计划、执行、判分并给出结论。它们都不进入产品安装包。

以前的结果与当时的配置保存在 [`benchmarks/harbor`](../../benchmarks/harbor/)、[`benchmarks/swebench`](../../benchmarks/swebench/) 与
[验证证据](../validation/README.md)，只作历史记录。

## 2. 比较两个版本

题目来自 SWE-bench Multilingual 的开发集，共 60 题；每题在每个版本上各做 5 次。两个版本使用同一台机器、同一个模型、同一批
任务镜像与同样的预算。

题数决定能不能得出结论。判定要求变差的 95% 上界不超过允许差值：30 题时即使逐题结果完全一致，上界也接近 10 个百分点；两个版本
水平相同时，30 题各做 3 次约有三成机会通过，各做 9 次仍是三成；60 题各做 5 次约有四分之三。增加次数不能代替增加题目。

### 2.1 设置文件

设置写在评测机的 TOML 文件中，用环境变量 `HARNESSIX_BENCHMARK` 指定。写错名称会直接报错：

```toml
harbor = "/data/harbor/.venv/bin/harbor"          # Harbor 命令，安装在它自己的环境中
swebench = "/data/swebench/.venv/bin/swebench"    # 官方判分命令
dataset = "/data/swebench/multilingual.jsonl"     # 官方判分使用的完整数据集
tasks = "/data/tasks/multilingual-dev"            # 已准备的任务目录
work = "/data/runs/2026-12-30"                    # 保存运行结果与判分
product_config = "/data/config/product.json"      # 产品配置，决定模型，两个版本相同
model_relay = "127.0.0.1:18100=host.docker.internal:18100"
compose = [
  "/data/code/integrations/harbor/compose/raw-github-mirror.yaml",
  "/data/code/integrations/harbor/compose/network-isolation.yaml",
  "/data/code/integrations/harbor/compose/task-memory-limit.yaml",
]
concurrency = 4                                   # 同时执行的任务数，默认 4
workers = 4                                       # 官方判分的并发数，默认 4

[variables]                                       # 上面的 Compose 文件需要的变量
HARNESSIX_TASK_MEMORY = "32g"

[candidate]
version = "0.10.0b66"
bundle = "/data/bundles/candidate.tar.gz"         # 离线安装包
code = "/data/code"                               # 提供适配代码的仓库目录，版本必须与安装包相同

[baseline]
version = "0.10.0b65"
bundle = "/data/bundles/baseline.tar.gz"
code = "/data/code-0.10"
```

`cases` 默认使用开发集；换成其他题目时写该文件的位置。Compose 文件需要哪些变量，见各文件中的 `${…:?required}`。

### 2.2 执行

```bash
export HARNESSIX_BENCHMARK=/data/settings.toml
python -m agentweft_eval freeze benchmarks.multilingual.suite:SUITE /data/evidence
python -m agentweft_eval run    benchmarks.multilingual.suite:SUITE /data/evidence
python -m benchmarks.multilingual.official /data/evidence
python -m agentweft_eval report benchmarks.multilingual.suite:SUITE /data/evidence
```

- 冻结之后，用例、判据、安装包、产品配置与任务都不能再改，内容摘要写入计划。发现问题时新建计划重跑，不修改已冻结的运行。
- `run` 可以中断后重新执行，只补没有完成的用例。任务容器或模型服务的故障不算 Agent 的失败，会重跑。
- 官方判分用 `swebench eval`，不访问外网。补丁使测试卡死等有歧义的失败按没有解决计；官方没有给出结论的
  用例不写判定，结论会是待验证。

### 2.3 判据

| 判据 | 标准 |
|---|---|
| 解决率 | 新版本最多比旧版本低 10 个百分点 |
| 耗时中位数 | 新版本最多比旧版本慢 2 分钟 |

开发集只用来发现退步，不能代表没有见过的任务。没有见过的题目只用于最后一次确认，看过结果之后不能再当作没有见过；不要根据它
调整提示词或配置。

## 3. 准备评测机

| 准备 | 工具 |
|---|---|
| Harbor 环境 | 独立安装 [`requirements.txt`](../../integrations/harbor/requirements.txt)（Harbor 0.25.0），不影响产品的依赖 |
| 任务目录 | [`swebench_tasks.py`](../../integrations/harbor/swebench_tasks.py)：`lock` 记录上游任务的摘要，`prepare` 核对文件并构建只增加离线条件的镜像 |
| GitHub 原始文件 | [`raw_mirror.py`](../../integrations/harbor/raw_mirror.py)：`collect` 收集判分需要的文件，`ca` 生成证书，运行时作为附加服务提供 |
| 模型访问 | [`model_relay.py`](../../integrations/harbor/model_relay.py)：在宿主机上转发到模型服务；有多个副本时，同一任务固定使用一个副本 |
| 离线安装包 | [`build_bundle.py`](../../integrations/harbor/build_bundle.py)：包含 Python 3.14、产品 Wheel 与带哈希的全部依赖 |
| 产品配置 | [`harnessix_configs.py`](../../integrations/harbor/harnessix_configs.py)：由产品的配置向导生成，只允许覆盖登记过的字段 |

以上脚本在仓库根目录运行，需要 `PYTHONPATH="$PWD:$PWD/packages/evalkit/src"`，各自支持 `--help`。

Harbor 环境：

```bash
uv venv integrations/harbor/.venv --python 3.12
uv pip install --python integrations/harbor/.venv/bin/python -r integrations/harbor/requirements.txt
```

离线安装包的依赖清单用 `uv export --frozen --no-dev --no-emit-project` 导出。其中的 AgentWeft 是 Git 依赖，
不带哈希，需要先构建成 Wheel。

### 隔离与资源

- **断网。** 使用 `network-isolation.yaml` 时，任务容器在 Agent 运行期间只连接内部网络：只能访问模型转发与原始文件镜像，不能
  访问公网、外部域名与宿主机端口。安装阶段仍可以联网。不要与 `host-gateway.yaml` 同时使用。
- **内存上限。** 使用 `task-memory-limit.yaml` 并设置 `HARNESSIX_TASK_MEMORY`。超出时只结束该任务容器内占用最多的进程。
- **密钥。** 自托管模型不检查密钥时，仍要设置至少 16 个字符的值，见[自托管模型](self-hosted-models.md)。

## 4. Harbor 适配器

[`HarnessixAgent`](../../integrations/harbor/harnessix_agent.py) 在任务容器中安装产品，用[协议客户端](../../integrations/harbor/protocol_runner.py)启动
`agent-server --unattended` 并完成一轮对话，得到的行为与 `harnessix exec` 相同。

1. 安装：解压离线安装包，写入产品配置；按容器自身的环境与任务语言生成执行配置；记录系统信息。
2. 运行：任务容器本身就是隔离边界（`HARNESSIX_EXTERNAL_BOUNDARY=1`），命令不再使用产品的沙箱。
3. 审批：`manual` 遇到审批即取消；`auto-edit` 批准文件修改；`auto` 再批准沙箱内的进程。遇到提问或策略不能回答的审批时，取消
   这一轮并记为 `intervention_required`。
4. 收尾：导出相对开始时的完整补丁 `patch.diff`、公开事件 `harnessix-events.jsonl` 与摘要 `harnessix-summary.json`。事件边运行边
   写入，中断时此前的记录仍然保留。

任务说明模板只写评测自身的事实（只有非测试源码的改动计分等），不写工作方法。结果变差时改产品，不往模板里加规则。

产品模型不能由 Harbor 的 `--model` 指定，只能写在产品配置中。Harbor 的重试次数固定为 0。

## 5. 旧流水线与 evalkit

保留它是为了与 mini-swe-agent 等系统比较，以及重新读取以前的运行。新的版本对比使用第 2 节的方法。

```bash
export PYTHONPATH="$PWD:$PWD/packages/evalkit/src"
P=integrations/harbor/.venv/bin/python
$P integrations/harbor/pipeline.py freeze --help   # 冻结计划，写出各组别的 Harbor 配置
$P integrations/harbor/pipeline.py run --help      # 运行一个组别
$P integrations/harbor/pipeline.py finish --help   # 导入、官方判分并生成报告
```

也可以单独使用 evalkit：

```bash
uv run --frozen python -m evalkit import-harbor \
  --plan plan.json --arm harnessix --job-directory evidence/jobs/completed-job \
  --evidence-root evidence --source-timezone UTC \
  --parser integrations.harnessix_eval.harbor_parser:HarnessixResultParser \
  --output trials.json
uv run --frozen python -m evalkit report \
  --plan plan.json --trials trials.json --evidence-root evidence \
  --grader harbor-reward=evalkit.harbor:HarborRewardGrader --output run-report.json
```

- 只接受 Harbor 0.25.0 已经结束、没有自动重试的运行，而且必须覆盖计划中的全部题目与重复次数；缺失的结果保留在分母中。
- 基础设施与模型服务的故障、没有导出补丁都记为 `infra_error`，可以重跑；审批中止、用完预算与 Agent 自身的失败记为 `system_error`。
- `consistency` 逐题列出两个判分器不一致的地方。
- 两次运行按题配对比较得分与耗时，用 [`compare_runs.py`](../../integrations/harbor/compare_runs.py)。

## 6. 发送到 Langfuse

[Compose 文件](../../integrations/langfuse/compose.yaml)部署一套只监听本机 3300 端口的 Langfuse，镜像由
[镜像锁](../../integrations/langfuse/images.lock.json)固定。凭据在首次启动时生成，保存在状态目录的 `credentials.env`（0600），
不写入版本库；数据卷还在而凭据丢失时拒绝启动。

```bash
uv run --frozen python integrations/langfuse/local_stack.py up \
  --state-directory "$HOME/.local/state/harnessix/langfuse"
```

`stop` 停止服务并保留数据。不能访问 Docker Hub 时，用 `pull-images --mirror <镜像源主机>` 拉取并核对镜像，再以
`up --image-source local` 启动。

第 2 节的结果只保存在证据目录。旧流水线的报告用 evalkit 发送：

```bash
uv run --frozen python -m evalkit export --report run-report.json --output langfuse-export.json \
  --allow-network --langfuse-base-url http://127.0.0.1:3300 --verify --readback-report readback.json
```

不加 `--allow-network` 时只生成本地文件。凭据从 `LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY` 读取；远端地址必须使用 HTTPS。
`--verify` 会读回全部记录逐项核对，一致时才返回 `verified`。重复发送使用相同的编号，不会产生重复记录。

是否发送题目与回答的正文由运行计划决定，默认只发送元数据。

## 7. 结果的使用规则

1. 先冻结计划再运行；事后由已有结果推出的计划标记为 `backfilled`，不能当作事先登记的证据。
2. 失败、缺失与无效的用例保留在分母中，不能只报告成功的部分。
3. 原始文件不修改；补丁、事件与判分都登记摘要，内容改变即拒绝。
4. 费用未知时记为未知，不补成 0，也不重新估价。
5. 用例不足 20 个时，AgentWeft 只给出“待验证”。

## 8. 限制

- [`run_acceptance.py`](../../integrations/harbor/run_acceptance.py) 的离线验收矩阵目前不能运行：它的夹具镜像使用 Python 3.12，而
  产品需要 3.14，依赖清单中的 AgentWeft 也还没有发布。
- 只对照 Harbor 0.25.0 验证过；升级时先核对安装、运行与结果的接口。
- 模型调用的开始时间由上一步的结束时间推算，因为协议不公开发出请求的时刻。

## 9. 外部接口

- [Harbor 自定义 Agent](https://docs.harborframework.com/agents/custom-agents)
- [Harbor 独立判分](https://docs.harborframework.com/tasks/separate-verifier)
- [Langfuse 接收 OpenTelemetry](https://langfuse.com/integrations/native/opentelemetry)
- [Langfuse 评分更新](https://langfuse.com/faq/all/tracing-data-updates)
