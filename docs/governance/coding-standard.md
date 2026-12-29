---
doc_type: governance
status: current
version: 3
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - governance
  - documentation
related_adrs:
  - docs/adr/0190-the-readability-gate-checks-the-policy-not-a-snapshot.md
  - docs/adr/0193-shared-vocabulary-lives-in-the-domain-package.md
  - docs/adr/0194-one-entry-point-for-sqlite-connections.md
  - docs/adr/0199-vocabulary-modules-import-only-vocabulary-modules.md
  - docs/adr/0201-provider-kinds-are-registered-only-in-the-models-package.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/governance/test_quality_ratchet.py
  - tests/governance/test_readability_policy.py
  - tests/governance/test_code_comments.py
  - tests/governance/test_unit_names.py
  - tests/governance/test_module_layers.py
  - tests/governance/test_sqlite_entry_point.py
  - tests/governance/test_vocabulary_layer.py
supersedes: []
---

# Harnessix 编码规范

## 1. 目的与适用范围

本规范是 Harnessix 的编码规范，来自 2026 年 11 月主干可读性整改所使用的改写规则。产品负责人的要求是：main
分支设置代码质量合入门禁，未达标禁止合入，防止代码结构和可读性劣化；以整改完成时的状态为基线，此后只能更好。

- **读者**：所有贡献者，以及在本仓库中编写或修改代码的 AI 编码会话。AI 会话在修改代码前先读完本文件，
  提交前运行第 10 节列出的门禁。
- **范围**：`src/harnessix` 的产品代码受第 10 节全部门禁约束；`benchmarks/`、`integrations/` 与 `packages/evalkit` 受 ruff
  约束，mypy 与源码注释门禁覆盖其中的一部分（见第 10.1 节）；`scripts/` 与 `tests/` 受 ruff 约束。命名、结构与注释规则
  对全部代码适用，门禁没有覆盖的由评审检查。
- **与其他文档的关系**：注释的必写内容与格式以[文档工程规范](documentation-standard.md)第 15 节为准，
  本文件不重复；文档本身的写法见该规范第 1～14 节。

## 2. 基本原则

1. **行为优先不变**：改善可读性的改动不改变对外行为；行为变更与重构不放在同一次提交中。
2. **代码自解释**：好名字和清楚的结构优先于注释；注释说明“为什么”、约束与边界，而不是复述代码。
3. **一个单元一个职责**：模块、类、函数、字段都能用一句话说清它负责什么；说不清就拆开。
4. **先复用，后新增**：编程 Agent 的通用能力由 dcode 提供，任务、审批、观测与评测由 AgentWeft 提供
   （[ADR 0214](../adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md)），先确认它们没有，再自己写。新抽象至少有两个
   真实使用点，或者保护一个明确、稳定的架构边界。
5. **只收紧，不放宽**：阈值、批准清单、例外清单和静态检查配置只能收紧（第 10 节）。
6. **拿不准就不改**：无法确认等价的改写不做；无法确认的理由不写进注释；疑问在评审中提出。

## 3. 命名

### 3.1 函数与方法

用动词短语说清做什么。固定前缀的含义如下，同一含义只用同一个前缀：

| 前缀 | 含义 |
|---|---|
| `build_*` | 构造并返回一个新对象，不产生副作用 |
| `load_*`、`read_*` | 从文件、数据库或网络读取 |
| `write_*`、`publish_*` | 写出；`publish_*` 用于对外可见的原子发布 |
| `validate_*` | 校验输入，失败时抛出异常 |
| `require_*` | 断言前提成立，不成立时抛出异常 |
| `is_*`、`has_*`、`can_*`、`should_*` | 返回布尔值 |

禁止含糊的名字：`handle`、`process`、`do_*`、`run2`、`helper`、`util`、`data`、`info`、`tmp`、`x`、`_impl`
等。这些词说不出函数做了什么，读者只能去读函数体。

### 3.2 类、常量、参数与变量

- **类**用名词说清它是什么；`Protocol` 的名字说清它向使用者提供的能力。
- **常量**全大写；数值常量带单位后缀：`_SECONDS`、`_MILLISECONDS`、`_BYTES`、`_TOKENS`、`_CHARS`、`_COUNT`。
- **数值参数与变量**在单位不明显时带单位：写 `timeout_seconds`，不写 `timeout`。
- **集合**用复数名；**布尔值**用 `is_`、`has_` 开头。

### 3.3 单位

单位后缀必须是真实单位，规则与检查见[文档工程规范](documentation-standard.md)第 15.4 节：`_tokens` 只表示
Provider 报告的真实 Token 数；按 UTF-8 字节数估算的值写作 `_utf8_bytes`。

### 3.4 名实相符、缩写与统一

- 名字与实际含义不一致的必须改。例如一个名为 `output_token_limit`、值却是字符数的变量，改为说明真实单位的名字。
- 不用缩写；公认的 `id`、`url`、`json`、`sha256`、`utf8`、`io` 除外。
- 同一概念在一个包里只用一个名字；Thread、Turn、Item、Artifact、Workspace、Profile、Provider 等术语全仓库统一。

### 3.5 可以改名与不能改名的范围

- **可以改**：私有名字（下划线开头）、模块内部名字、局部变量、私有方法的参数。改名时同步全部引用，包括
  测试里 `monkeypatch.setattr(..., "名字", ...)` 和 `getattr` 使用的字符串（全仓库搜索）。
- **不能直接改**：公共 `__all__` 中的名字（清单见 `governance/readability-policy-v1.json` 的 `public_api`）、
  `harnessix.sdk` 的公开接口、pydantic 合同的字段名、JSON 键、事件与协议方法名、错误码、CLI 选项、环境变量名、
  持久化格式中的任何字符串，以及模块文件名。这些名字的改动属于公共契约或持久格式变更，按第 9 节办理。
- 公共但未导出的函数（不在 `__all__` 中、跨模块使用）可以改名，但要同步所有调用方；不能确认是否有外部使用时不改。

## 4. 结构与大小

### 4.1 阈值

可读性门禁（`scripts/readability_report.py`，策略 `governance/readability-policy-v1.json`）对 `src/harnessix`
使用下列阈值，超过即失败，除非该文件或符号在策略中有批准条目：

| 对象 | 阈值 | 口径 |
|---|---|---|
| 文件 | 600 行代码 | 代码行：含代码 Token 的行，不含注释、空行和文档字符串；跨多行的字符串字面量每行都计入 |
| 类（含全部方法） | 100 行代码 | 同上；类不计决策复杂度 |
| 函数与方法 | 60 行代码，决策复杂度 12 | 决策复杂度：基础值 1，每个 `if`、`for`、`while`、条件表达式、推导式（及其中的 `if`）、布尔运算中多出的分支、`except`/`else`/`finally` 分支、非默认 `match` 分支各加 1；嵌套定义单独计算 |

阈值只计“需要读懂的代码量”：补充文档字符串和注释不会让文件或函数变长。

### 4.2 超过阈值时的改写手法

按优先级使用：

1. **有名字的中间量**：嵌套表达式、长布尔条件拆成变量，变量名说清含义（`trigger_cap`、`is_terminal_turn`）。
2. **卫语句**：用提前返回、提前抛错代替多层嵌套的 `if`/`else`。
3. **抽出命名步骤**：按“做哪几件事”拆成私有函数，每个步骤一个函数，函数名就是步骤名；主函数读起来像一份步骤清单。
4. **表驱动**：一长串只在常量上不同的 `if`/`elif`，在确实等价时改成映射表。
5. **具名常量**：魔法数字改为模块级常量，上方注释说明取值理由（只写能从代码、测试或文档确认的理由）。

### 4.3 参数、类与文件

- 函数参数超过 5 个时，把相关参数收成一个有名字的数据类（参数对象）。
- 一个类只承担一个职责；类超过阈值时按职责拆出协作类，而不是把方法搬成模块级函数来规避计数。
- 文件超过 600 行代码时，按职责拆成同包内的几个模块；拆分只移动代码、不改逻辑，导入方同步更新。

## 5. 分层与共享词汇

1. **词汇模块只依赖词汇模块**（[ADR 0199](../adr/0199-vocabulary-modules-import-only-vocabulary-modules.md)）：
   `harnessix.domain` 的全部模块以及名为 `contracts` 或以 `_contracts` 结尾的模块，在运行期
   只能导入词汇模块和包的 `__init__`。已知例外登记在 `tests/governance/test_module_layers.py` 的
   `APPROVED_EXCEPTIONS`，只减不增。
2. **公共词汇在 `harnessix.domain`**（[ADR 0193](../adr/0193-shared-vocabulary-lives-in-the-domain-package.md)）：
   多个包共用的标识、错误、用量与取消等类型定义在这里，不在某个运行时包里各自定义。
3. **一级包依赖**：新增一级包依赖边要在可读性策略中显式登记，由评审判断方向是否正确；依赖环只减不增。
4. **会话数据只存 PostgreSQL**：由 `harnessix.host` 读写。可以使用 `sqlite3` 的文件登记在
   `tests/governance/test_sqlite_entry_point.py`，目前只有 `product_runtime/cli.py`（保存启动配置）；新增需要按第 10.3 节批准。
5. **评测代码不进入产品包**：产品源码不导入 `benchmarks/`、`integrations/` 与 `packages/`。
6. **模型协议种类只在 `harnessix.models` 登记**（[ADR 0201](../adr/0201-provider-kinds-are-registered-only-in-the-models-package.md)）：
   需要按协议区别对待时查 `models.config.PROVIDER_KIND_TRAITS` 里的特征，不在各处比较协议种类的字面量。例外只有
   `host.models.chat_model`：它是创建模型的唯一入口，按协议选择对应的类。这一条由评审检查。
7. **删除的旧包不再出现**：`tests/governance/test_vocabulary_layer.py` 列出自研核心的旧包名，重新出现同名的包或引用即失败。

## 6. 注释

注释的必写内容、写法和门禁以[文档工程规范](documentation-standard.md)第 15 节为准：函数与方法写 Google
风格文档字符串（`Args:`、`Returns:`/`Yields:`、`Raises:`），普通类写 `Attributes:`，合同类（pydantic 模型与
Enum）只写类上方与字段旁的 `#` 注释、不写文档字符串，常量与模块级变量写 `#` 注释，配置文件写 `#` 注释；
单位写法见第 15.4 节。`scripts/code_comment_check.py` 检查注释是否齐全，内容是否准确由评审判断。

下列关键逻辑除了齐全，还要完整到读者不看调用方、不读测试也能理解：

- **算法**（匹配、预算与配额、指纹、分页、重试与退避等）：写清输入、输出、核心思路（几步完成、
  每步做什么）、不变量与边界条件；公式写出含义，例如“触发点 = 窗口 × 1/2 − 固定开销”。
- **流程**（一轮任务的执行、审批、工具调用、恢复、进程启动与回收、握手与重连）：入口的文档字符串按顺序列出
  步骤，并写明每一步失败时的去向：抛什么错、状态停在哪里、能否重试。
- **状态机**（Turn、Item、工具调用登记、备份与恢复记录）：列出状态、允许的迁移与触发条件；拒绝非法
  迁移的检查旁注明它防止什么。
- **并发、锁与取消**：持有哪个锁、为什么在这里持有、取消发生在每个位置时的结果、哪些操作必须在
  `asyncio.shield` 中完成及原因。
- **安全边界**（路径校验、符号链接、权限、公开输出保护、密钥材料、审批）：防的是什么攻击或误用，为什么这样的
  检查足够。
- **持久化格式与兼容**：写入的记录、版本号的含义、读取旧版本时的处理。

## 7. 中文注释的写法

- **主语明确**：每句话说清谁做什么。少用“它”“这个”“该”“此处”；必须用时，指代对象要在同一句或上一句中出现过。
- **用确切的说法**：不用“一些”“某些”“适当”“相关处理”“等等”“可能会”“大概”“尽量”这类含糊词。写清具体的条件、
  数值和单位（“超过 1 MiB 时拒绝”，而不是“过大时拒绝”）；条件写成“当……时”“只有……才”“若……则……，否则……”。
- **完整**：说明正常路径，也说明边界与失败：输入为空、超限、并发、取消、重复调用时分别发生什么，抛出哪个异常、
  哪个错误码，状态停在哪里。
- **准确**：注释与代码一致，改了代码就同步改注释；不写推测，不写无法从代码、测试或文档确认的理由。
- **规范**：完整的句子，中文标点，句末加句号；代码标识符、错误码、文件名、配置项用反引号括起来并原样书写；
  数字与单位之间留空格（`30 秒`、`1 MiB`），单位写全称或通用缩写。
- **不写的内容**：不复述代码（“i 加 1”），不写开发过程、日期、工单号和讨论记录，不写没有负责人的待办。

示例：

- 不合格：`# 处理一下超时的情况`
- 合格：`# 读取超过设置的时限仍未返回时放弃本次读取，工具结果为 tool_timeout；不影响同一轮的其他调用。`

## 8. 行为保持的重构

为可读性而改写代码时，下列内容必须保持不变：

- 对外行为：返回值、抛出的异常类型、`KernelError` 的错误码与消息文字、副作用及其顺序（写文件、写库、提交事件、
  发起请求的先后）、锁与事务的范围、`asyncio` 的任务、`shield` 与取消结构、遥测调用、故障注入点字符串及其在流程中的位置；
- 公共名字与签名；pydantic 合同的字段、校验结果与错误消息；`spec/` 下生成的接口描述逐字节不变（`make contracts`）；
- 发给模型的任何文字：提示词、工具描述、工具 Schema；
- 测试的断言：只有测试直接替换了被改名或移动的私有成员时，测试才跟随新位置修改；不删除、不放宽测试；
- 求值顺序：短路求值、可能抛异常的表达式的先后、生成器只消费一次等。

不能确认等价时不改；改写中发现的缺陷与死代码不在同一次提交中修，单独报告。改写前后运行同一组测试，失败集合必须相同。

## 9. 持久格式与兼容

- 合同字段、JSON 键、事件名、错误码和持久化记录中的字符串不因命名规则直接改名。确需改名时作为带版本号的格式
  变更：提高格式版本，保留对旧版本的读取，写 ADR，并重新生成 `spec/`。暂不改名、但单位与名字不符的持久或公开
  字段，字段注释写明真实单位，登记在 `tests/governance/test_unit_names.py` 的 `KEPT_CONTRACT_FIELDS` 中，只减不增。
- pydantic 合同类的文档字符串与 `Field(description=...)` 会进入 JSON Schema，不为补注释而新增或修改；
  需要改善 Schema 描述时作为公共 Schema 变更单独评审。
- 治理文件的格式变化同样带版本号：例如可读性策略的格式版本写在文件内的 `spec_version` 中，读取方按版本处理。

## 10. 门禁、基线与例外

### 10.1 门禁清单

| 门禁 | 检查内容 | 本地命令 |
|---|---|---|
| ruff 格式 | 全部 Python 文件符合 `ruff format` | `make lint` |
| ruff 静态检查 | `pyproject.toml` 中 `[tool.ruff]` 的规则集与行宽 | `make lint` |
| mypy 严格模式 | `src/harnessix`、多语言与工程评测、Harbor 配置和宿主基准，范围见 `pyproject.toml` 的 `[tool.mypy]` | `make typecheck` |
| 可读性策略 | 第 4.1 节的阈值、一级包依赖边与依赖环、公共导出快照、模块与公共行为说明 | `make readability` |
| 源码注释 | [文档工程规范](documentation-standard.md)第 15 节 | `make comments` |
| 结构门禁测试 | 单位命名、词汇层依赖、SQLite 使用范围、已删除的旧包，以及门禁自身的测试 | `make structure` |
| 质量棘轮 | 规则只能收紧（第 10.2 节） | `make ratchet`，可加 `BASE=<提交>` |

`make quality` 依次运行以上全部门禁；CI 的 `lint` 任务运行同一组命令（`tests/governance/test_quality_ratchet.py`
检查两边一致），它是 main 分支的必需检查，任何一项失败的变更都不能合入。`make check` 先运行 `make quality`，
再运行文档、接口描述、供应链门禁与全部测试。推送前至少运行 `make quality`。

### 10.2 基线与质量棘轮

基线是 b64 发布的代码内容，提交 `7a9386e0d58a238d1bfbae6bcc8ff62ea7d57e1e`：可读性整改完成并合入发布前修复后的状态。策略在整改完成时
（提交 `c92d07ce`）按第 4.1 节的阈值重新生成，所有超过阈值的文件与符号按当时的大小批准：4 个文件、77 个符号
（50 个类、27 个函数）。批准值就是当时的大小，此后只能变小。核心换成 dcode 之后，还剩 0 个文件、8 个符号。

门禁分两层：

1. 可读性检查、注释检查等回答“当前源码是否满足当前规则”。批准条目对应的文件或符号已删除、改名或降到阈值以内时，
   可读性检查要求从策略中删除该条目，批准清单随整改缩小。
2. 质量棘轮（`scripts/quality_ratchet.py`）回答“当前规则是否比基线更宽”。它把基线提交中的规则（`git show` 读取）
   与当前工作区的规则比较，下列任何一项放宽都会失败：可读性阈值调高，文档字符串开关关闭，批准条目新增或批准值
   调高，批准的依赖环新增；`APPROVED_EXCEPTIONS`、`KEPT_CONTRACT_FIELDS` 等例外清单新增条目；注释检查器的豁免
   集合新增成员，检查器的检查范围或规则减少；ruff 不再选中某条规则、新增忽略或排除、行宽调高；mypy 严格性开关
   变弱、`overrides` 中新增 `ignore_errors` 或 `ignore_missing_imports` 等放宽项；新出现会覆盖 `pyproject.toml`
   的 `ruff.toml` 或 `mypy.ini`。

棘轮的比较基线：

- CI 中，Pull Request 与目标分支的基线提交比较；推送与推送前的分支头比较。新分支第一次推送（推送前的提交号为
  40 个 0）或强制推送后旧提交已不在历史中时，改与 `origin/main` 的分叉点比较。
- 本地 `make quality` 默认与 `origin/main` 的分叉点比较，`make quality BASE=<提交>` 与指定提交比较。
- `tests/governance/test_quality_ratchet.py` 另外把当前规则与基线提交 `7a9386e0` 比较，作为长期的下限。

下面两种新增批准条目不算放宽：

- **阈值在同一次变更中调低**：新条目的批准值不超过基线阈值时，它登记的是基线规则下本来就允许的现状。
- **改名、搬家或拆分**：新条目可以沿用一个被删除条目的批准值（不能更大）。符号须与被删除条目种类相同，且在同一
  模块或同名；文件须在同一目录或同名；新符号或新文件在基线中必须不存在，已有的符号不能借用别的批准值来变大。

记录整改成果的方法：代码变小后运行
`uv run python scripts/readability_report.py --write-policy governance/readability-policy-v1.json --quiet`
重新生成策略，再运行 `make quality`。重新生成只能记录收紧；任何放宽都会被棘轮拦下，不能靠重新生成策略通过。

### 10.3 例外的批准

确需放宽一项规则时：

1. 先尝试整改：拆分函数或类、解开依赖、修正命名。整改做不到才申请例外。
2. 写一份 ADR：说明为什么现在不能整改、放宽哪一项、放宽多少、何时以及如何收回。
3. 产品负责人批准该 ADR。
4. 在 `governance/quality-exceptions.toml` 末尾为棘轮报告的每一项放宽追加一条 `[[exceptions]]` 登记：`check` 与
   `entry` 原样抄写棘轮输出中的检查项与条目，`adr` 写 ADR 的路径，`approved_by` 写批准人的角色。登记与 ADR、
   代码改动放在同一次变更中提交。

一条登记只在新增它的那次变更中生效：棘轮只用“当前有、基线没有”的登记放行对应的放宽，已合入的登记不能再次
使用。登记只追加、不修改、不删除，作为审计记录保留。评审时检查登记与 ADR 一致、ADR 已获批准。

### 10.4 main 分支保护

分支保护是 GitHub 仓库设置，按下列取值配置：

- **必需状态检查**：`lint`（本规范的全部门禁）、`governance` 与 `python`；要求分支在合入前与 main 同步。
- `supply-chain`、`coding-tools-macos`、`container-sandbox` 与 `documentation` 不拦合入，但发布前必须全部通过
  （见[发布流程](../operations/release.md)）。
- `windows-trusted-execution` 不列为必需检查：Windows 正在适配，验收在真实 Windows 环境中进行。
- **对管理员同样生效**；**禁止强制推送**；**禁止删除** main。

必需检查按提交号核对。直接推送到 main 时，被推送的提交必须已经在其他分支上通过全部必需检查：先推送功能分支并
等待 CI 通过，再把 main 快进到同一个提交。

## 11. 提交前自查

- [ ] 名字符合第 3 节：动词开头的函数、名词的类、带单位的数值、没有含糊名与缩写；
- [ ] 新增或修改的函数、类不超过第 4.1 节的阈值，超过时已按第 4.2 节改写；
- [ ] 没有新增依赖环，词汇模块没有导入运行时模块；
- [ ] 新增或修改的函数、类、字段、常量、模块级变量和配置文件按[文档工程规范](documentation-standard.md)第 15 节写了完整注释；
- [ ] 重构提交没有改变第 8 节列出的行为，`spec/` 没有变化；
- [ ] `make quality` 通过；需要放宽的规则已按第 10.3 节办理。
