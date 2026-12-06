# 贡献指南

## 基本原则

1. Coding Agent公共集成统一使用Agent Protocol；不得新增独立Action HTTP、Worker或框架专用产品入口。
2. 每个Trusted Action Executor必须声明副作用类型、幂等要求和对账能力。
3. 生命周期变更必须补充不变量测试，尤其是重复提交、取消、超时和不确定结果路径。
4. Agent Protocol或Trusted Action Contract发生变化时，代码模型、JSON Schema和中文文档必须同步更新。
5. 不把无关重构与行为变更混入同一次提交。
6. Metric标签不得使用`thread_id`、`turn_id`、`call_id`、`plan_id`等高基数字段。
7. 日志不得记录Prompt、Tool参数、Header、数据库URL、凭据、Diff正文或外部响应正文。
8. 新增生产模块必须说明职责和非职责；新增公共行为及高风险状态机、副作用或恢复入口必须说明适用的前置条件、副作用、幂等、失败和恢复语义。
9. 注释使用简体中文并解释设计原因、边界或不变量，不逐行复述代码；协议名、技术术语和代码标识符保持原文。
10. 不得通过自动更新治理策略掩盖超大文件、热点符号、一级包依赖、依赖环或公共导出增长；确需调整时先提交独立设计决策及行为保持测试。

## 编码规范与合入门禁

[编码规范](docs/governance/coding-standard.md)是本项目的编码规范：命名、结构与大小阈值、分层、注释写法、
行为保持的重构、持久格式兼容，以及门禁、基线和例外流程。main 分支设置了代码质量合入门禁，**未达标禁止合入**：

- 推送前运行`make quality`，它与CI的`lint`任务（main的必需检查）运行同一组门禁；提交前运行完整的`make check`；
- 以可读性整改完成时的提交`c92d07ce`为基线，阈值、批准清单、例外清单和ruff/mypy设置只能收紧，由质量棘轮
  `scripts/quality_ratchet.py`强制；
- 确需放宽时提交ADR、经产品负责人批准并在`governance/quality-exceptions.toml`中登记（编码规范第10.3节），
  重新生成策略文件不能让放宽通过。

## 本地验证

```bash
make install
make check
```

`make check`先运行`make quality`，其中`make readability`会对照版本化策略检查模块说明、公共行为、高风险入口、
超大文件、超大类与函数、一级包依赖、依赖环和静态公共导出。涉及公共合同的变更还必须重新生成Schema并
确认差异符合对应兼容性决策：

```bash
make spec
git diff --exit-code -- spec
```

Pydantic类文档字符串会进入JSON Schema的`description`，不得仅为提高注释覆盖率而新增或修改；
需要改善合同描述时，应作为公共Schema变更单独评审。

新抽象至少应有两个真实使用点，或者能够保护一个明确、稳定的架构边界。

## 贡献许可

Harnessix Code社区版按照`AGPL-3.0-only`发布，并保留独立商业授权能力。提交Issue中的代码、Patch或Pull Request前，贡献者必须确认：

1. 对提交内容拥有完整权利，或者已经获得足以按本节授权的许可；
2. 贡献内容可以作为Harnessix Code的一部分按照`AGPL-3.0-only`公开发布；
3. 向版权所有者Zhang Jinhui及其权利继受者授予永久、全球、非独占、免许可费、不可撤销的版权许可，以复制、修改、制作衍生作品、公开展示、公开执行、再许可和分发该贡献，包括将其纳入独立商业许可版本；
4. 就贡献者能够许可、且会因该贡献本身或与Harnessix Code组合而必然实施的专利权利要求，授予永久、全球、非独占、免许可费的专利许可；
5. 提交中不包含无法披露的雇主、客户、第三方或保密代码。

提交Pull Request即表示贡献者已阅读并同意上述贡献许可。提交记录还必须包含：

```text
Signed-off-by: 贡献者姓名 <贡献者邮箱>
```

维护者可以要求补充权利来源、单独签署贡献者许可协议，或拒绝无法建立清晰权利链的贡献。
