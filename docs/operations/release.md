---
doc_type: deployment-design
status: current
version: 4
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - deployment
related_adrs:
  - docs/adr/0106-v1-release-scope-and-risk-based-gates.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/governance/test_release_workflow.py
  - tests/governance/test_supply_chain.py
supersedes: []
---

# 发布流程

## 1. 适用范围

本文说明 Harnessix Code 如何发布 GitHub Release。用户安装方式见[用户手册](user-manual.md)。

新核心不发布到 PyPI：AgentWeft 从 GitHub 安装，PyPI 不接受这种依赖。PyPI 上的 `0.10.0b65` 是使用旧核心的最后一个版本。

发布由推送版本标签触发，全程在 GitHub Actions 中自动完成，无需人工审批，仓库里不保存任何上传密钥：

```mermaid
flowchart LR
    Tag[推送标签 vX] --> Gate[发布前提]
    Gate --> Build[构建并扫描Wheel]
    Build --> Smoke[三平台全新安装冒烟]
    Smoke --> Release[创建GitHub Release]
```

| 阶段 | 内容 | 失败时 |
|---|---|---|
| 发布前提 | 标签等于 `v` 加 `pyproject.toml` 中的版本；`CHANGELOG.md` 有该版本小节且已写明发布日期；标签指向的提交在 `main` 上；该提交的 CI 已有一次通过，见第 1.1 节 | 停止，不构建 |
| 构建 | 只构建一次 Wheel，扫描制品中的密钥，核对文件名并记录 SHA-256 | 停止 |
| 冒烟 | 在 Ubuntu、macOS、Windows 上用 `uv tool install` 安装同一个 Wheel，运行 `harnessix --help` 和 `harnessix license` | 停止 |
| GitHub Release | 附上 Wheel、`SHA256SUMS` 和该版本的 CHANGELOG 小节；预发布版本标为 Pre-release | 可重新运行该任务 |

### 1.1 必须通过的 CI 任务

下面 7 个任务必须全部成功，发布工作流会核对数量：

| 任务 | 内容 |
|---|---|
| `python` | Linux 上除治理测试外的全部测试 |
| `coding-tools-macos` | macOS 上的同一批测试 |
| `container-sandbox` | 真实容器中的执行配置与评测 |
| `lint` | 格式、类型、可读性、注释与结构 |
| `governance` | 文档、协议合同、密钥扫描与治理测试 |
| `supply-chain` | 许可证与 SBOM |
| `documentation` | 渲染全部 Mermaid 图 |

`windows-trusted-execution` 不计入：Windows 是预览支持，不阻挡预览版发布，1.0 之前必须通过。发布工作流不等整轮 CI
结束，这 7 个任务都成功即可。推送标签本身不触发 CI。

全部任务与冒烟都使用 Python 3.14。

### 1.2 AgentWeft 的版本

`pyproject.toml` 用 GitHub 地址与提交编号固定 AgentWeft，这个地址会写入 Wheel，用户安装时由 `uv` 或 `pip` 自动获取。升级 AgentWeft 时：

1. 把 `agentweft` 与 `agentweft-eval` 改为同一个新的提交，它必须已经合入 AgentWeft 的主干；
2. 重新锁定依赖，重新生成 SBOM 与许可证报告；
3. 运行全部测试；Agent 的行为有变化时重新评测。

### 1.3 发布新核心之前的评测

新核心与 0.10.0b65 的正式对比见[评测接入](evaluation-integrations.md#2-比较两个版本)，标准在运行之前已经确定。没有达到标准时，
是否发布由产品负责人决定。

## 2. 一次性设置（维护者）

以下设置只需做一次，必须由项目所有者本人完成。

用仓库规则集（Settings → Rules → Rulesets）限制只有维护者能创建 `v*` 标签，因为推送标签即发布。

## 3. 每次发布的步骤

1. **确定版本号。** 预览期使用 `0.10.0b2` 这类预发布号，正式版从 `1.0.0` 开始。版本号必须是 PEP 440 规范形式，且从未用过。
   两次发布之间，主干使用下一个版本的 `.dev0`，例如 `0.11.0.dev0`，使 `harnessix --version` 能区分主干与已发布的版本；它不用于发布。
2. **更新版本相关文件：**

   ```bash
   # pyproject.toml 中的 version 改为新版本后：
   uv lock
   uv run python scripts/sbom_generate.py
   # 许可证证据索引绑定uv.lock摘要，锁文件一变就要重建（--fetch下载缺失的归档）
   uv run python scripts/license_inventory.py --fetch
   uv run python scripts/license_scan.py
   ```

   - `CHANGELOG.md`：把该版本的标题写成 `## 0.10.0b2（2026-11-20）` 这样的发布日期，不能保留“未发布”；
   - `docs/operations/installation.md` 和 `docs/operations/user-manual.md` 中的当前版本号；
   - `docs/operations/upgrade-and-rollback.md`：本版本有不兼容变化时，写明升级前要做什么。

   遗漏时 `governance` 和 `supply-chain` 检查会失败并指出位置。
3. **合入 `main`，等待 CI 通过。** 发布工作流只认可该提交上第 1.1 节的任务全部成功的一次运行。
4. **打标签并推送：**

   ```bash
   git tag -a v0.10.0b2 -m "Harnessix Code 0.10.0b2"
   git push origin v0.10.0b2
   ```

5. **等待自动发布。** 在 Actions 页面查看这次 Release 运行，全部通过即已创建 GitHub Release。
6. **验证。** 在一台没有装过的机器上运行 `uv tool install --python 3.14 git+https://github.com/carrie1988/Harnessix@v0.10.0b2`，再按用户手册运行一次 `harnessix code doctor`，并完成一个小任务。

## 4. 失败与重试

| 情况 | 处理 |
|---|---|
| CI 还没跑完就推了标签 | 等 CI 通过后，在 Actions 页面重新运行这次 Release |
| 发布前提、构建或冒烟失败 | 尚未发布。修复后删除远端标签（`git push origin :refs/tags/vX`）再重新打；或者直接使用新版本号 |
| 发布后发现问题 | 不要移动标签或替换文件。在 Release 说明中写明问题，修复后发布新版本号 |
| GitHub Release 创建失败 | 重新运行该任务；若已部分创建，先删除该 Release 再重跑 |

## 5. 安全

- 只有创建 GitHub Release 的任务拥有 `contents: write`，其他任务只读。
- 发布没有人工审批，把关依靠发布前提（主线、CI、CHANGELOG）和三平台冒烟；能推送 `v*` 标签就等于能发布。
- 所有 Action 固定到完整提交 SHA。
- 附上的只有 Wheel 与它的摘要。源代码按 AGPL-3.0-only 在 GitHub 公开，`harnessix license` 给出源码地址。

## 6. 回退

已经发布的版本不修改。用户可以用 `uv tool install --python 3.14 git+https://github.com/carrie1988/Harnessix@v<旧版本>` 回到之前的版本；旧核心的版本用
`uv tool install harnessix==0.10.0b65` 安装。Beta 阶段不保证旧版本能读取新版本写下的数据，见[升级说明](upgrade-and-rollback.md)。

## 7. 源码映射

| 内容 | 位置 |
|---|---|
| 发布工作流 | [`release.yml`](../../.github/workflows/release.yml) |
| 持续集成 | [`ci.yml`](../../.github/workflows/ci.yml) |
| 版本、CHANGELOG 检查与发布说明提取 | [`release_check.py`](../../scripts/release_check.py) |
| 工作流形状与检查逻辑的测试 | [`test_release_workflow.py`](../../tests/governance/test_release_workflow.py) |
