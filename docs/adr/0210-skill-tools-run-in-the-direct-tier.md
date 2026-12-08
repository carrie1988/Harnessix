---
doc_type: adr
status: reviewing
version: 2
code_revision: ade635f5815029878e75e614c2d6a457515de47e
owners: [core]
modules: [skills, agent, trusted_actions, product_actions, product_runtime]
related_adrs:
  - docs/adr/0207-tools-enter-the-kernel-through-one-gateway.md
  - docs/adr/0125-skill-product-wiring.md
  - docs/adr/0074-skill-snapshot-and-hook-action-boundary.md
  - docs/adr/0174-a-protection-check-that-cannot-finish-fails-only-that-call.md
  - docs/adr/0212-startup-recovery-ends-a-turn-with-an-unknown-result.md
  - docs/adr/0213-an-oversized-read-result-fails-only-that-call.md
related_tests:
  - tests/skills/test_agent_tools.py
  - tests/product_runtime/test_product_skill_tools.py
  - tests/agent/test_trusted_action_runtime.py
  - tests/product_ui/test_tool_summary.py
supersedes: []
---

# ADR 0210 Skill的两项读取工具走工具网关的直接层

- 状态：评审中
- 日期：2026-12-07
- 修订：第2版（2026-12-08）给Skill直接层自己的通用失败说明；后果第3、6点与验证第5点的遗留事项分别由本版、ADR 0213与ADR 0212处理，见文末

## 背景

- ADR 0207把工具分成两层：直接层是宿主可信的只读工具，内核在执行范围内直接执行，不建计划、不写Action审计，
  可以并行；受管层是Trusted Action，经Router规划、审批、执行并写审计链。当时产品的`skill.load`与
  `skill.read_resource`留在受管层（决策第4点），理由是让扩展只读工具进入直接层会改变审计范围，要另行决定。
- Skill的两项工具只读、低风险、不需审批：读的是启动时发现并冻结的本地目录，内容按清单摘要核对，输出经公开
  输出保护。受管层给它们的只有每次调用写入的计划与审计行，以及串行执行；ADR 0207实测每次Skill加载中位数
  9.10 ms，`read_file`为0.54 ms。
- 2026-12-07用户决定Skill与MCP的只读工具也走直接层，并选择本轮只挪Skill、在b65发布之后做；MCP照旧逐次
  审批，没有新的决定之前不提供“把MCP工具标为只读”的配置。

## 候选方案

1. **保持现状。** 不采纳：用户已决定移动。
2. **Skill与MCP只读工具一起移动。** 本轮不采纳（用户选择只挪Skill）：MCP工具的只读声明来自外部服务器，
   需要先决定由谁判定可信。
3. **只挪Skill，模型看到的结果逐字节不变（本决策）。**

## 决策

1. 新增`skills.agent_tools`：`build_skill_agent_tools(registry, catalog)`返回`SkillAgentTools`，它是一个
   `DirectToolSource`。工具名、版本（`"1"`）、描述、输入Schema、效果类别（只读）、风险（低）、不需审批、
   支持并行都与受管层时相同。`SkillLoadToolInput`、`SkillResourceToolInput`与七个`skill_*`错误码的英文说明
   随之从`skills.actions`、`trusted_actions.agent_gateway_output`移到这里。
2. 模型看到的结果与受管层逐字节相同。为此两层共用同一份规则，不各写一份：
   - 参数检查用`trusted_actions.planning.decode_model_arguments`：先查疑似明文凭据字段
     （`raw_secret_rejected`），再按输入合同校验，说明文字同受管层规划拒绝（`tool_invalid_arguments`）；
   - 读取失败的错误码经`trusted_actions.public_outcomes.public_execution_failure_code`按Skill执行阶段的公开
     码表归一，未登记的一律是`action_failed`；没有专门说明的错误码沿用受管层的通用说明
     `GENERIC_FAILURE_MESSAGE`；
   - 成功输出照旧经`SecretLeakGuard`。
3. 产品启动时`product_actions.skill_composition.open_product_skills`只交出目录与`SkillAgentTools`，不再向Router
   注册Skill定义，`extension_composition`的受管网关只剩MCP。`product_runtime.server._direct_tools`用新的
   `agent.tool_gateway.CompositeDirectToolSource`把编码工具与Skill工具合成直接层；合成之后它不再是
   `CodingToolRuntime`本身，Artifact访问改为显式传`artifact_access=resources.tools`。MCP按需加载的门限
   照旧按每步工具总数计算，Skill工具只是从受管层计数移到直接层计数，总数不变。
4. `skills.actions`保留给显式宿主使用的受管接口（`build_skill_action_definitions`、`SkillActionGateway`），
   不再含模型工具。`trusted_actions.builtin_success`里Skill成功结果的核对不再需要模型调用对应的资源标识。
5. 内核不变：直接层的执行范围、结果大小校验、公开输出保护与并行规则对Skill照常适用。

## 后果

模型能看到的只有下面第1点；其余各点只在边界情况下出现，模型看到的结果相同或只差一个计数。

1. **工具顺序。** 每步发给模型的工具列表里，两项Skill工具从受管层（`apply_patch_batch`、
   `rollback_workspace_patch`之后）移到直接层末尾（`read_artifact`之后）。工具定义本身不变。
2. **不再有Action审计。** Skill调用不写执行计划库与审计库，结果不带`action_id`与`trusted_action`。Skill运行时
   自己的访问记录照旧写在进程私有的临时目录，退出时删除。会话里的调用与结果仍是持久记录。
3. **通用失败说明。** 没有专门说明的读取失败（例如意外异常记为`executor_error`）给模型的说明仍是“Trusted
   Action未成功；详细事实请查询审计记录”，以保持逐字节相同；Skill调用已没有审计记录，这句话是否改写留待
   另行决定。（第2版已改写，见文末。）
4. **大小上限。** 结果大小校验不计`trusted_action`、但计`action_id`；`action_id`变为`null`后，同一份Skill
   内容离上限多出约34个字符。
5. **公开输出保护做不完。** 受管层时整轮失败；直接层按ADR 0174只让这一次调用失败，同批调用与本轮继续。
6. **正文超过结果上限（已有缺陷，未在本轮修复）。** Skill正文上限`MAX_SKILL_DOCUMENT_BYTES`（256 KiB）大于
   结果上限`max_output_chars`（65,536），这样的Skill在两层都使本轮以`tool_output_too_large`失败，轮次状态与
   错误码相同；只有历史里补记的那条结果不同：受管层记为成功、输出为空，直接层记为`failed`、错误码
   `tool_output_too_large`。（ADR 0213起只让这一次加载失败，本轮继续。）
7. **进程中断后的恢复。** Skill调用执行中进程退出、或Skill结果之后下一次模型请求之前进程退出时，重开后本轮
   以`interrupted`（`process_interrupted`）结束，与`read_file`相同；用户发下一条消息继续。受管层时这两种情况
   分别由网关续跑、按可续跑边界保留；但前一种在b65上有缺陷：重开时网关把停在`running`的计划交给只接受
   终态的投影，抛出`trusted_action_not_terminal`，产品每次启动都失败。本决策之后产品不再走这条路径；受管层
   本身的缺陷另行修复（见“验证”第5点）。
8. **从b65升级。** 历史里的受管Skill调用与结果（带`action_id`与`trusted_action`）原样保留并照常发给模型；
   审计库里遗留的Skill计划不被引用，启动扫描不因它们失败。

## 验证

1. **逐项对照。** 同一脚本在`main`（ef091fc0）与本分支用真实`AgentRuntime`跑42种情况：加载与读资源成功；
   同名冲突与带来源的名称；资源路径的各种写法（越界、绝对路径、不存在、`.env`、过大、非UTF-8、`SKILL.md`、
   反斜杠、`./`、`//`、大小写、末尾斜杠）；参数错误（空值、缺字段、多字段、类型错、过长、空串、疑似凭据字段
   含嵌套、资源路径缺失或为空或过长）；接近上限与超过上限的正文；同一步多个调用（混合成功与失败、并行读取）；
   注册表抛出意外异常与未登记错误码的`KernelError`；内容在发现之后变化。比较模型看到的全部字段（`outcome`、
   `output`、`error`、`diff_artifact`，JSON与纯文本两种格式），除工具顺序、`action_id`与第6点那条补记结果外
   逐字节相同。
2. **产品路径。** 经`run_product_stdio`真实启动跑一轮（工作区与用户目录各一个Skill，同一步里加载、读资源、
   `read_file`、加载不存在的Skill），两边的工具定义、说明与发给模型的消息相同，只有工具顺序不同；新测试
   `tests/product_runtime/test_product_skill_tools.py`固定这条路径（含审计库里没有Skill计划），在`main`上失败。
3. **升级。** 用`main`写出状态（一轮已完成的Skill调用），分别以`main`与本分支重开再跑一轮：发给模型的消息逐
   字节相同。另用`main`写出“Skill读取中进程退出”的状态：`main`重开三次都以`trusted_action_not_terminal`
   启动失败；本分支第一次重开即成功，该轮记为`interrupted`，下一轮正常完成。反方向也试过：本分支写出的状态由
   `main`重开再跑一轮，发给模型的消息与本分支重开时逐字节相同。
4. **耗时。** 真实产品路径每轮一步、4个Skill调用加一次回答，两边交替各跑3次、每次30轮：每轮中位数
   `main` 223～232 ms，本分支205～219 ms，每轮约少15 ms（每次调用约4 ms）。与真实模型的耗时相比可以忽略。
5. **受管层恢复缺陷的修复。** 不需审批的受管调用执行中进程退出，重开续跑时`prepare_action`现在与审批后执行、
   收尾恢复相同：先把`running`或`reconciling`收敛为`unknown`，之后只对账、不重新执行（`agent.md`第24.4节的规则）。
   结果未定时照旧以`uncertain_effect`使本次启动失败，结果已记入会话，再次启动即可打开；修复前每次启动都失败。
   （ADR 0212起这次启动不再失败，该轮以`interrupted`结束。）
   回归测试`test_runtime_reopens_after_crash_inside_a_governed_read_that_needs_no_approval`在`main`上失败。

## 第2版：Skill直接层的通用失败说明（2026-12-08）

- **背景。** 第1版为了让模型看到的结果逐字节不变，没有专门说明的Skill读取失败（意外异常`executor_error`、未登记的
  错误码`action_failed`，以及来源不可用、清单变化、正文超过256 KiB等少见情况）仍给模型受管层那句“Trusted
  Action未成功；详细事实请查询审计记录”。Skill调用已经不写审计记录，模型也没有查询审计的工具；这句话会被模型
  原样转述给用户（0.10.0b64及以前用户就是这样看到的）。2026-12-08用户决定改写（“都按推荐”）。
- **决策。**
  1. [`skills.agent_tools`](../../src/harnessix/skills/agent_tools.py)新增私有的`_GENERIC_FAILURE_MESSAGE`：“The skill could
     not be read, and nothing else was affected. Continue without it; if the task needs this skill, tell the user
     that it could not be loaded.”，与七条专门说明同样是写给模型的英文，结构是“发生了什么；下一步怎么做”。
  2. `trusted_actions.agent_gateway_output`的通用说明改回私有的`_GENERIC_FAILURE_MESSAGE`，只给受管层用，文字不变。
  3. 对话区：这类失败显示“失败：读取 Skill 没有成功（<错误码>）”（`tool_summary._SKILL_FALLBACK`，`skill_`开头、没有
     专门原因的码）；`executor_error`、`action_failed`照旧是“执行时出错”“执行没有成功”。此前显示的是写给模型那句
     话的首句。
- **后果。** 只有这类少见失败时模型看到的说明变了；七条专门说明、参数错误、成功结果都不变。第1版“验证”第1点的
  逐字节对照不再适用于这一种情况。
- **验证。** `tests/skills/test_agent_tools.py::test_unexpected_read_failures_use_the_public_code_table`（说明是新句子、
  不含“Trusted Action”）；`tests/product_ui/test_tool_summary.py::test_other_skill_failures_read_as_a_chinese_reason_not_the_english_model_text`。
