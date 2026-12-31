---
doc_type: deployment-design
status: current
version: 26
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - deployment
  - product_runtime
related_adrs:
  - docs/adr/0081-single-coding-agent-product-boundary.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/governance/test_installed_product_acceptance.py
  - tests/governance/test_distribution_artifact_boundary.py
  - tests/governance/test_repository_policy.py
  - tests/governance/test_release_workflow.py
  - tests/product_runtime/test_agent_server_process.py
supersedes: []
---

# Harnessix Code 安装与制品

本页面向从源码安装、构建安装包和核对制品的人。只想使用产品时，请看[Beta 快速上手](beta-quickstart.md)与
[用户手册](user-manual.md)。

## 1. 适用范围

- 主干代码的 Agent 核心已经换成 dcode，运行底座换成 AgentWeft（[ADR 0214](../adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md)），
  从 GitHub 安装，不发布到 PyPI。PyPI 上的 `0.10.0b65` 及更早版本使用旧核心，在分支 `maintenance/0.10` 维护。
- 支持 macOS 与 Linux，Windows 是预览支持，没有命令沙箱。
- 没有平台安装器、自动更新器与代码签名。

## 2. 前置条件

| 依赖 | 要求 | 用途 |
|---|---|---|
| Python | 3.14 | 全部；`uv` 可以自动准备 |
| [uv](https://docs.astral.sh/uv/) | 能读取当前 `uv.lock` 的版本 | 安装依赖与构建 |
| Git | 系统可用的版本 | 获取源码；安装 AgentWeft（从 GitHub 按提交安装）；Agent 使用 Git 时也需要 |
| Linux | glibc 2.34 以上，并安装 `bubblewrap` | 内嵌数据库与命令沙箱 |
| Docker 或 Podman | 可选 | 只有执行配置使用容器时需要 |

不需要另外安装数据库：PostgreSQL 随依赖安装，每个工作区使用自己的一份。安装后约占 350 MB。平台的详细要求见
[平台说明](platforms.md)。

## 3. 选择安装方式

```mermaid
flowchart TD
    Start[你的目的] --> Use{只是使用?}
    Use -- 是 --> Tool[uv tool install，见快速上手]
    Use -- 否 --> Dev{修改源码?}
    Dev -- 是 --> Source[第4节：源码开发]
    Dev -- 否 --> Wheel[第5节：构建安装包，按锁定的依赖安装]
    Source --> Doctor[code configure 与 code doctor]
    Wheel --> Doctor
```

## 4. 源码开发

```bash
git clone https://github.com/carrie1988/Harnessix.git
cd Harnessix
uv sync --locked --all-extras --dev
```

`--locked` 保证依赖与 [`uv.lock`](../../uv.lock) 一致，`--dev` 安装测试与检查工具。用于部署时检出经过评审的提交，不要直接跟随 `main`。

确认安装成功：

```bash
uv run harnessix --help
uv run harnessix code configure        # 选择模型服务，只写入环境变量名
uv run harnessix code doctor /path/to/repo
make check                             # 全部门禁与测试
```

`doctor` 只检查，不启动数据库，也不调用模型；完整检查一次安装请用 `harnessix model-smoke`，见[模型冒烟](../model-smoke.md)。

## 5. 构建安装包并按锁定的依赖安装

当前包版本为`0.11.0.dev0`，安装包文件名是`harnessix-0.11.0.dev0-py3-none-any.whl`。`.dev0` 表示主干上还没有发布的版本，正式发布时改为发布版本号。

下面的命令在仓库根目录执行，把安装包装进一个与源码无关的新环境，全部依赖核对哈希。目录必须还不存在。

```bash
mkdir -m 700 ../harnessix-wheel-verify
uv export --locked --no-dev --no-emit-project --no-emit-package agentweft --format requirements.txt --output-file ../harnessix-wheel-verify/requirements.txt
uv export --locked --no-dev --no-emit-project --no-header --no-annotate --format requirements.txt | grep '^agentweft @ git+https://' > ../harnessix-wheel-verify/framework.txt
uv build --offline --wheel --out-dir ../harnessix-wheel-verify/wheel
uv run python -c "from pathlib import Path; import hashlib; r=Path('../harnessix-wheel-verify'); w=list((r/'wheel').glob('*.whl')); assert len(w)==1; p=w[0].resolve(); (r/'wheel-requirement.txt').write_text(p.as_uri()+' --hash=sha256:'+hashlib.sha256(p.read_bytes()).hexdigest()+'\n', encoding='utf-8')"
uv venv --python 3.14 ../harnessix-wheel-verify/venv
cd ../harnessix-wheel-verify
uv pip install --python ./venv/bin/python --require-hashes --no-deps -r requirements.txt
uv pip install --python ./venv/bin/python --no-deps -r framework.txt
uv pip install --python ./venv/bin/python --require-hashes --no-deps --offline -r wheel-requirement.txt
./venv/bin/python -I -m harnessix --help
./venv/bin/python -I -c "import harnessix; from importlib.metadata import version; print(version('harnessix')); print(harnessix.__file__)"
```

最后一条应显示包版本，以及新环境中的安装位置。

- AgentWeft 单独列在 `framework.txt`：uv 不支持为 Git 来源写哈希，由提交编号确定内容。
- 自己计算的哈希只证明安装的就是刚构建的文件，不证明来源。使用别人给的安装包时，先核对发布页给出的 SHA-256。

### 5.1 安装包的边界

- 安装包只含 `src/harnessix`，不含 Git、容器引擎、沙箱程序与模型密钥。
- 所有功能都在基础依赖中，没有可选依赖组；`harnessix[tui]` 等旧写法只会得到一条警告。
- 安装包中写明了 AgentWeft 的 GitHub 地址与提交，`uv` 与 `pip` 安装时自动获取，因此安装时需要 Git，并能访问 GitHub。

### 5.2 源码制品与验证制品边界

发布流程只上传 Wheel。源码包（sdist）只供开发与检查使用，它排除 `docs/validation/**/artifacts` 中已经构建好的验证制品，
以及评测题目的参考答案。原件仍保留在 Git 中，密钥扫描照常覆盖它们。
[`test_distribution_artifact_boundary.py`](../../tests/governance/test_distribution_artifact_boundary.py) 用真实构建检查这条规则。

### 5.3 安装后的完整验收

[源码外安装验收](../../.github/workflows/installed-product-acceptance.yml) 是手动启动的工作流：在 Ubuntu 上构建并扫描唯一的安装包，
再在 macOS 上按第 5 节安装，执行启动、备份、恢复、卸载与重装，确认数据保持不变。脚本是
[`scripts/installed_product_acceptance.py`](../../scripts/installed_product_acceptance.py)，不调用模型。

旧核心各版本的安装、升级与恢复记录见[验证证据](../validation/README.md)，不代表当前代码已经通过同样的验收。

## 6. 开发命令镜像

[`Dockerfile`](../../Dockerfile) 用来构建一个只含命令行的镜像，以普通用户（UID 10001）运行，不监听端口，不属于发行物。
在仓库根目录运行 `docker build -t harnessix .`；构建时从 GitHub 安装 AgentWeft，镜像约 790 MB。

在自己的容器中运行产品时：使用 Python 3.14 与 glibc 2.34 以上的基础镜像；运行用户要在 `/etc/passwd` 中；把状态目录放在
持久卷上；命令由外层容器隔离时，见[平台说明](platforms.md)。

## 7. 目录与权限

| 内容 | 默认位置 | 权限 |
|---|---|---|
| 产品配置 | `~/.harnessix/config.json` | 0600，必须在工作区之外 |
| 状态目录 | `~/.harnessix/workspaces/<工作区指纹>` | 0700，与工作区不能互相包含 |
| 内嵌数据库 | 状态目录的 `runtime/postgres`；以 root 运行时在 `/var/lib/harnessix` | 仅本人可读写 |
| 命令的缓存与临时文件 | macOS 为 `~/Library/Caches/harnessix`，Linux 为 `~/.cache/harnessix` | 仅本人可读写 |
| Agent 的数据与你的 Skill | `~/.harnessix/dcode`、`~/.harnessix/skills` | 仅本人可读写 |

完整的文件清单见[配置说明](configuration.md)。

## 8. 更新与卸载

更新前退出正在运行的产品，按[升级说明](upgrade-and-rollback.md)操作。旧核心的会话不会导入，需要保留时先用旧版本导出。

卸载程序不会删除数据。先用 `harnessix data list` 查看，用 `harnessix data delete` 删除各工作区的数据，再运行
`uv tool uninstall harnessix`。

## 9. 源码与测试

| 内容 | 源码 | 测试 |
|---|---|---|
| 依赖与版本 | [`pyproject.toml`](../../pyproject.toml)、[`uv.lock`](../../uv.lock) | [`test_repository_policy.py`](../../tests/governance/test_repository_policy.py) |
| 命令行入口 | [`cli.py`](../../src/harnessix/cli.py) | [`test_cli_license.py`](../../tests/unit/test_cli_license.py)、[`test_cli_version.py`](../../tests/test_cli_version.py) |
| 启动前检查 | [`preflight.py`](../../src/harnessix/product_runtime/preflight.py) | [`test_preflight.py`](../../tests/product_runtime/test_preflight.py) |
| 服务进程 | [`server.py`](../../src/harnessix/product_runtime/server.py) | [`test_agent_server_process.py`](../../tests/product_runtime/test_agent_server_process.py) |
| 安装验收 | [`installed_product_acceptance.py`](../../scripts/installed_product_acceptance.py) | [`test_installed_product_acceptance.py`](../../tests/governance/test_installed_product_acceptance.py) |
| 发布工作流 | [`release.yml`](../../.github/workflows/release.yml) | [`test_release_workflow.py`](../../tests/governance/test_release_workflow.py) |

## 10. 限制

- 不发布到 PyPI，因为 PyPI 不接受来自 GitHub 的依赖。
- 没有安装器、自动更新、代码签名与正式的容器镜像。
