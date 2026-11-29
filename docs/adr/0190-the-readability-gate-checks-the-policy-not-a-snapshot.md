---
doc_type: adr
status: reviewing
version: 1
code_revision: 4746ed156fcdab92d193ce390a09e9567e53481a
owners: [core]
modules: [governance, documentation]
related_adrs:
  - docs/adr/0076-code-readability-and-structural-governance.md
related_tests:
  - tests/governance/test_readability_policy.py
supersedes: []
---

# ADR 0190 可读性门禁只校验策略，不再逐字节比对最终报告

- 状态：评审中
- 日期：2026-11-29
- 修订：ADR 0076第2.1、2.6节规定的“当前报告必须与冻结的最终报告逐字节相等”取消；阈值、豁免清单、
  一级包依赖边、依赖环与公共导出快照这些策略检查全部保留，仍是唯一门禁

## 背景

ADR 0076建立了两层检查：

1. `governance/readability-policy-v1.json`中的策略：文件、符号的长度和复杂度阈值，逐项批准的超限清单，
   批准的一级包依赖边和依赖环，公共`__all__`快照；
2. `docs/baselines/readability-0.9.0-final.json`：一份完整报告，CI、`make readability`和治理测试都要求
   当前源码生成的报告与它逐字节相等。

第二层是为了让“任何结构事实的变化都被看见”。但这份报告的摘要里有源码总行数、函数总数等合计值，任何源码
改动都会改变它。实测结果：

- 仓库1715次提交中有340次改写了这份文件；2026年11月的657次提交中有199次；
- 修复提交`656e3212`只改了2个源文件共11行，仍必须同时重新生成并提交这份文件；
- 它被改写的原因几乎都是合计值变化，而不是出现了策略关心的超限、依赖或公共面变化。

一份每次改动都要重新生成的快照不再起评审作用：改写它是机械步骤，没有人在这一步做判断。真正的约束
（新增超限文件、热点增长、新依赖边、新依赖环、公共面变化）由第一层策略检查独立给出，并不依赖这份快照。

## 候选方案

1. **维持现状。** 每次源码改动继续重新生成最终报告。不采纳：改动成本持续存在，而它拦不住任何策略检查
   拦不住的问题。
2. **取消逐字节比对，保留策略检查（本决策）。** 约束不减少，每次改动少一个必须同步的文件。
3. **保留快照，但只比对其中的超限清单与依赖部分。** 这些部分已经由策略文件逐项表达，再保留一份等价副本
   没有新增信息。不采纳。

## 决策

1. `scripts/readability_report.py`删除`--check-final-report`参数；`--check`按策略文件校验，行为不变。
2. `Makefile`的`readability`目标和`ci.yml`中的两处调用改为只带`--check`。
3. `tests/governance/test_readability_policy.py`只断言当前源码满足策略；起始基线
   `docs/baselines/readability-0.9.0-start.json`的断言保留，它是一次性的历史事实，不随源码变化。
4. 删除`docs/baselines/readability-0.9.0-final.json`。需要完整报告时用`--write-report`随时生成；历史
   版本可从Git历史读取。
5. 策略文件的更新规则不变：新增超限、扩大预算、新增依赖边或公共面变化仍须在变更中显式修改策略文件，
   由评审判断。删除已不适用的条目（文件已删除或已降到阈值以下）不需要单独决策。

## 后果

- 正面：与策略无关的源码改动不再附带一个必须同步的生成文件；门禁输出只剩需要判断的事项。
- 负面：仓库中不再保存一份随时可读的完整报告，查看合计值需要运行脚本。
- 不变：阈值（文件600行、符号100行、判定复杂度20）、已批准的超限预算、依赖与公共面检查。

## 验证

- `tests/governance/test_readability_policy.py`：当前源码满足策略；独立回退（缺模块说明、新增超限文件、
  新依赖边、新依赖环、公共面变化）在一次检查中全部报告。
- `uv run python scripts/readability_report.py --check --quiet`在当前源码上返回0。
