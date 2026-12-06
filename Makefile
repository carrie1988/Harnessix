# Harnessix 开发者常用命令的入口；所有命令都经 `uv run` 在 `uv sync` 建立的项目虚拟环境中运行。
# 使用方：本地开发者（`make quality` 是推送前的代码质量门禁，`make check` 是提交前的完整检查）。
# CI（`.github/workflows/ci.yml`）不调用本文件，而是直接运行同样的命令，并把它们拆到 python、lint、
# governance、supply-chain 等任务中并行执行；`make quality` 与 CI 的 lint 任务运行同一组门禁
# （`tests/governance/test_quality_ratchet.py` 检查两边一致）。
# 注意：配方（以 Tab 开头的行）里的 `#` 行会交给 Shell 执行，注释只写在第 0 列。

# 下列目标都不对应同名文件，每次调用都执行配方。
.PHONY: install format lint readability comments structure ratchet quality documentation contracts taskpacks supply-chain typecheck test check run spec

# 质量棘轮的基线提交。为空（默认）时与 `origin/main` 的分叉点（`git merge-base HEAD origin/main`）
# 比较，即本分支合入时 main 一侧的状态；需要与指定提交比较时写 `make quality BASE=<提交>`。
BASE ?=

# 按 `uv.lock` 安装全部依赖：`--locked` 在锁文件与 `pyproject.toml` 不一致时失败而不是改写锁文件；
# `--all-extras` 安装全部 Extra（含 OpenTelemetry）；`--dev` 安装测试与静态检查工具。
# `tests/governance/test_supply_chain.py` 断言本目标包含这条命令。
install:
	uv sync --locked --all-extras --dev

# 自动改写：先按 ruff 格式化全部 Python 文件，再自动修复 ruff 能修的静态检查问题。
format:
	uv run ruff format .
	uv run ruff check --fix .

# 只检查、不改文件：格式是否符合 ruff format，静态检查是否零问题。
lint:
	uv run ruff format --check .
	uv run ruff check .

# 可读性与结构门禁：按 `governance/readability-policy-v1.json` 检查 `src/harnessix` 的文件（600 行代码）、
# 类（100 行代码）与函数（60 行代码、决策复杂度 12）大小，一级包依赖边与依赖环、公共 `__all__` 快照和
# 必需的文档字符串；出现策略未批准的超限或变化、或批准条目已不需要时失败。
readability:
	uv run python scripts/readability_report.py --check --quiet

# 源码注释门禁（`docs/governance/documentation-standard.md` 第 15 节）：`src/harnessix` 与两个评测包里的
# 每个函数、类、字段、常量和模块级变量都要有完整注释；有任何缺失时列出问题并失败。
comments:
	uv run python scripts/code_comment_check.py

# 结构门禁测试：单位命名、词汇层依赖方向、SQLite 单一连接入口、模块搬家后的旧名、模型协议种类只在
# `harnessix.models` 登记，以及可读性、注释检查器和质量棘轮自身的测试。这些测试也在 CI 的 governance
# 任务中随 `tests/governance` 运行。
structure:
	uv run pytest tests/governance/test_unit_names.py tests/governance/test_module_layers.py tests/governance/test_sqlite_entry_point.py tests/governance/test_vocabulary_layer.py tests/governance/test_readability_policy.py tests/governance/test_code_comments.py tests/governance/test_quality_ratchet.py tests/governance/test_provider_kind_registry.py

# 质量棘轮（ADR 0190 第3版）：与基线提交比较，可读性阈值与批准清单、例外清单、检查器豁免集合和
# ruff/mypy 设置只能收紧；有放宽且没有本次新增的例外登记时失败。基线见上面的 `BASE`。
ratchet:
	uv run python scripts/quality_ratchet.py --base "$(BASE)"

# 代码质量合入门禁，与 CI 的 lint 任务（main 的必需检查）运行同一组门禁：格式与静态检查、mypy、
# 可读性策略、源码注释、结构门禁测试和质量棘轮。规范见 `docs/governance/coding-standard.md`。
quality: lint typecheck readability comments structure ratchet

# 文档门禁：按 `governance/documentation-policy-v1.json` 检查全部文档的元数据、链接与 Mermaid 图结构（不渲染图）。
documentation:
	uv run python scripts/documentation_check.py

# 接口描述门禁：由代码中的合同重新生成 JSON Schema，与 `spec/` 下已提交的文件逐字节比较；缺少文件、内容不一致，
# 或 `spec/` 里有生成器不产出的文件（不再生成的历史 Schema 要删除，ADR 0200）时失败。
contracts:
	uv run python scripts/generate_specs.py --check

# 任务包门禁：由 `benchmarks/taskpacks/harnessix-engineering-v2` 重新生成内置 Task Pack，
# 与 `packages/harnessix-evals/src/harnessix_evals/taskpacks/engineering-v2` 逐文件比较，不一致时失败。
taskpacks:
	uv run python scripts/generate_engineering_task_pack.py --check

# 供应链门禁，依次执行：
# 1. 许可证报告与 `governance/license-scan-v2.json` 一致且无违规；
# 2. SBOM 与 `governance/sbom.cyclonedx.json` 一致且通过 Schema 校验；
# 3. Secret 扫描器的固定规则逐条通过正反例自检；
# 4. 离线构建一个 Wheel 到 `dist/secret-gate`（`--offline` 不联网解析构建依赖）；
# 5. 扫描仓库已跟踪文件与第 4 步的 Wheel，任何疑似 Secret 都使目标失败。
supply-chain:
	uv run python scripts/license_scan.py --check
	uv run python scripts/sbom_generate.py --check
	uv run python scripts/secret_scan.py --self-check
	uv build --offline --wheel --out-dir dist/secret-gate
	uv run python scripts/secret_scan.py --artifact-dir dist/secret-gate

# mypy 严格模式检查产品源码与 `packages/` 下两个评测包的源码（严格模式见 `pyproject.toml` 的 `[tool.mypy]`）。
typecheck:
	uv run mypy src packages/evalkit/src packages/harnessix-evals/src

# 运行全部测试（`tests/`），单进程串行，包含标记为 nightly 的慢用例。
test:
	uv run pytest

# 提交前的完整检查：先执行代码质量门禁（`quality`），再按顺序执行其余门禁与全部测试，任何一步失败即停止。
check: quality documentation contracts taskpacks supply-chain test

# 在当前目录启动产品终端界面（等同于运行 `harnessix code`）。
run:
	uv run harnessix code

# 重新生成 `spec/` 下的 JSON Schema（修改合同后运行，再提交生成结果）。只写不删：删除或换掉一个合同版本时，
# 同时删除它不再生成的 Schema 文件，否则 `make contracts` 报“多出未生成文件”。
spec:
	uv run python scripts/generate_specs.py
