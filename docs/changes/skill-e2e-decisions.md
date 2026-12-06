---
doc_type: change-design
status: reviewing
version: 2
code_revision: 839c1d87b17f72f6ae925789e0202d0189cbe5f2
owners:
  - core
modules:
  - sandbox
  - skills
  - trusted_actions
  - product_ui
related_adrs:
  - docs/adr/0205-workspace-skills-stay-readable-inside-the-native-sandbox.md
  - docs/adr/0111-native-process-sandbox-backends.md
  - docs/adr/0125-skill-product-wiring.md
  - docs/adr/0129-file-tool-leniency-and-correctable-rejections.md
  - docs/adr/0142-stale-approved-plan-fails-without-effect.md
related_tests:
  - tests/sandbox/test_native_policy.py
  - tests/sandbox/test_bubblewrap.py
  - tests/sandbox/test_seatbelt.py
  - tests/product_actions/test_native_sandbox_action.py
  - tests/skills/test_agent_tools.py
  - tests/product_ui/test_tool_summary.py
supersedes: []
---

# Skill端到端测试的三项决定：沙箱内只读可见、同名说明、给模型的失败说明

## 1. 文档摘要

2026-12-06在0.10.0b64上做Skill三平台端到端测试，留下三项需要用户决定的问题，用户都选了推荐方案：

1. **（一）沙箱内只读可见仓库Skill目录**：工作区的`.harnessix/skills`在原生沙箱（bubblewrap、Seatbelt）内由
   不可见改为只读可见，`.harnessix`其余内容仍不可见，整个`.harnessix`仍不可写。决策见ADR 0205。
2. **（二）同名Skill的清单说明**：有同名Skill时，给模型的清单写明`user/`、`workspace/`前缀只说明存放位置，
   不是优先级；按用户要求的加载。用户没有指定用哪一份时，Agent不自行挑选、两份都不加载，先问用户、等用户
   选择后再做（第2版，2026-12-07用户决定；第1版只写了“未指定时先问”，测试中模型多数时候没有问）。
3. **（三）给模型的Skill失败说明**：七个`skill_*`错误码给模型固定的英文说明，写明原因和下一步。

这一组改动跨`sandbox`、`skills`、`trusted_actions`、`product_ui`四个包，改了沙箱策略合同
（`spec/native-sandbox-policy-v1.schema.json`多一个带默认值的字段），属于安全边界变化。

## 2. 需求背景

端到端测试（真实终端界面、真实模型DeepSeek，macOS、Linux 247、Windows测试机）看到三类现象：

- **Linux沙箱内看不到仓库Skill。**已提交的Skill在沙箱内的`git status`里显示为已删除，模型据此告诉用户“Skill
  文件被删掉了”；Skill自带的脚本在沙箱内找不到，模型只能用`git show`取出内容，或改用需要逐条审批、没有沙箱
  保护的沙箱外命令。原因是ADR 0111把工作区`.harnessix`整个列入拒读清单。macOS的Seatbelt执行同一份清单。
- **同名Skill选错。**提示词写明用仓库里的那份，DeepSeek仍把两份都加载，自行认定“用户指令优先于项目指令”而
  选了`user/`那份（Linux，6次中1次）。产品按限定名返回的内容是对的，清单没有说明来源与优先级无关。
- **失败说明是内部用语。**七个Skill错误码给模型的只有通用说明“Trusted Action未成功；详细事实请查询审计记录”，
  模型在回答里原样转述（三个平台共12行），也不知道该怎么改。

## 3. 设计目标与非目标

目标：

- 沙箱内能读取、运行仓库Skill的文件；Skill目录里的`.env*`、`.harnessix`的其余内容仍读不到；`.harnessix`
  之下任何位置仍不可写。
- 只读可见的范围只能是拒读路径的一部分，合同层面不能借它放开整条拒读路径。
- 两个后端的翻译都保持各自原有的安全结构：bubblewrap后挂载的覆盖先挂载的；Seatbelt放行规则在前、拒绝规则在后。
- 给模型的清单与失败说明写明来源、原因和下一步，不含Skill名称、路径或文件内容。

非目标：

- 用户目录下的Skill（`~/.harnessix/skills`）不放开：它在HOME的`.harnessix`里，与产品状态目录同处一处。
- 读文件与搜索工具（`tools/workspace.py`）不改，仍拒绝`.harnessix`；Skill内容照旧经Skill工具读取。
- 不改Skill的加载、审计与资源读取流程，也不改对话区的中文原因（第一批修复已加）。
- 不在产品层面弹出同名选择（方案C）：同名且未指定时由清单说明、条目后缀与`skill_name_conflict`的说明要求模型
  先问用户。三平台复测中模型仍常不问时再与用户商量方案C。

## 4. 总体架构

沙箱策略的推导与两个后端的翻译：

```text
build_native_sandbox_policy(facts)
  denied_paths            = 凭据、历史、~/.harnessix、状态目录、<工作区>/.harnessix …
  read_only_visible_paths = (<工作区>/.harnessix/skills)        ← 新字段（ADR 0205）
                            其中含有受保护路径时为空
        │
        ├─ bubblewrap_argv（Linux）
        │    原：--ro-bind <空目录> <工作区>/.harnessix
        │    新：--tmpfs <工作区>/.harnessix
        │        --ro-bind <工作区>/.harnessix/skills <同一路径>      （子目录真实存在、无符号链接时）
        │        --remount-ro <工作区>/.harnessix
        │        挂回子目录里的.env*照常 --ro-bind /dev/null <文件>
        │
        └─ seatbelt_policy（macOS）
             原：(deny file-read* file-write* DENIED…)
             新：(deny file-write* DENIED…)
                 (deny file-read-data file-read-xattr  DENIED… 但不含 VISIBLE…)
                 (deny file-read-metadata             DENIED… 但不含 VISIBLE… 与其上级目录本身)
```

给模型的文字：

```text
skills/prompt.render_skill_listing
  导言 _PREAMBLE
  有同名Skill时：_SAME_NAME_NOTE（前缀不是优先级；未指定时不挑选、不加载，先问用户）   ← 新
  条目 user/<名字>、workspace/<名字> …
  同名条目末尾：_SAME_NAME_ENTRY_SUFFIX（与哪一份同名；未指定时先问用户）              ← 新

trusted_actions/agent_gateway_output._FAILURE_MESSAGES
  STALE_PLAN_CODE（原有）
  skill_not_found、skill_name_conflict、skill_content_changed、
  skill_resource_not_found、skill_resource_path_denied、
  skill_resource_limit、skill_resource_invalid_utf8                      ← 新
```

## 5. 接口设计

| 位置 | 变化 |
|---|---|
| `NativeSandboxPolicy.read_only_visible_paths` | 新字段，`tuple[str, ...]`，默认空，至多4项，去重升序，计入策略摘要 |
| `build_native_sandbox_policy` | 填入`<工作区>/.harnessix/skills`；这个目录里有受保护路径时不填 |
| `BubblewrapMasks.visible` | 新字段：遮盖之上要挂回的子目录（真实路径） |
| `denied_path_masks` | 计算`visible`：只保留被遮盖目录的直接子目录、真实存在、路径上没有符号链接的项 |
| `bubblewrap_argv` | 用`_directory_mask`生成遮盖参数；挂回子目录里的`.env*`照常遮盖 |
| `seatbelt_policy` | 策略带只读可见目录时用`_visible_path_rules`生成三条拒绝规则，新增`VISIBLE_<序号>`、`VISIBLE_PARENT_<序号>`两类`-D`参数 |
| `render_skill_listing` | 有同名Skill时在导言后加`_SAME_NAME_NOTE`，同名条目末尾加`_SAME_NAME_ENTRY_SUFFIX` |
| `_FAILURE_MESSAGES` | 新增七个`skill_*`键 |

调用方不需要改：策略由产品在探测时推导，Skill清单与失败结果由已有路径生成。

## 6. 数据结构与领域契约

`NativeSandboxPolicy`（`harnessix.native-sandbox-policy/v1`）新增字段的合同校验，在`consistent_policy`里按顺序执行：

1. 路径规范、四个路径集合各自去重升序（原有检查扩展到新字段）；
2. 可写目录的范围（原有）；
3. 新增`_require_visible_paths_inside_denied`：每个只读可见目录必须位于某条拒读路径之内，并且自身不等于、
   也不包含任何拒读路径。后一条保证这个字段只能放开拒读路径的一部分；
4. 拦截端口（原有）；摘要（原有，新字段计入）。

接口描述`spec/native-sandbox-policy-v1.schema.json`由`scripts/generate_specs.py`重新生成，只多出这个字段。
合同版本号不变：字段带默认值，策略只在进程内使用。

## 7. 流程与数据流

一次沙箱命令的流程不变：探测时推导策略 → 计算Profile摘要（含策略摘要）→ 规划并冻结到Execution Plan →
系统自动批准（ADR 0113）→ 执行前复核 → 启动前确定遮盖对象 → 翻译成后端参数 → 运行。

变化只在两处：推导策略时多填一个字段；翻译时按字段生成上面的参数。bubblewrap在启动前检查子目录的真实状态
（存在、是目录、无符号链接），不满足时照旧整体遮盖，不报错。

## 8. 失败、恢复、取消与超时

- 只读可见目录不存在、是符号链接或不是目录：bubblewrap照旧整体遮盖，命令照常运行；Seatbelt的规则只是不匹配。
- 合同校验失败（只读可见目录不在拒读路径之内，或包含拒读路径）：策略构造失败，属于程序错误；产品推导只产生
  合法值，用户无法配置这个字段。
- Seatbelt规则文本写错：macOS预检（`_seatbelt_policy_runs`）用同一份策略运行`/usr/bin/true`，失败时整体省略
  沙箱命令工具；单元测试另用`sandbox-exec`编译生成的策略文本。
- 取消与超时路径不变。

## 9. 持久化与事务

没有持久化变化。沙箱策略不落盘，只有它的摘要经Profile摘要进入Execution Plan。升级后摘要会变：升级前已批准、
升级后才执行的沙箱命令在执行前复核时以`execution_plan_stale`结束，没有执行（ADR 0142第2版的既有处理），模型
按当前内容重新发起即可。“不再询问”的命令规则不按摘要保存，不受影响。

## 10. 安全与信任边界

- **放开的范围。**只有工作区的`.harnessix/skills`，只读。它的内容本来就经`skill.load`、`skill.read_resource`
  提供给模型，放开没有扩大模型能读到的信息；放开的是命令执行时的可见性。
- **仍然保护的。**Skill目录里的`.env*`（与工作区其他位置同一规则）；`.harnessix`的其余内容；`.harnessix`之下
  任何位置的写入（Agent不能改写Skill）；用户目录下的Skill与产品状态。
- **不能被借用。**合同要求只读可见目录不包含任何拒读路径，推导时状态目录在Skill目录里就不放开。
- **符号链接。**bubblewrap只挂回解析后路径不变的子目录；Seatbelt按解析后的路径判断，指向别处的`skills`
  不受例外影响。产品本来也不采用符号链接的Skill目录。
- **Seatbelt规则顺序。**例外写在拒绝规则自己的`require-not`条件里，没有在拒绝之后追加放行规则；上级目录
  只放开自身的属性查询，不能列出内容。
- **给模型的文字。**固定文本，不含Skill名称、路径或文件内容。

## 11. 可观测与错误分类

没有新错误码。七个`skill_*`错误码给模型的说明从通用文本改为专门的英文说明（ADR 0129的写法：先说发生了什么，
再说最小的改法）；对话区仍按错误码显示中文原因（`product_ui/tool_summary._ERRORS`），`tool_summary.py`只改了
注释。说明会留在对话历史里，重启后继续这段对话时模型仍会读到，所以不写无条件的“不要重试”：第一版写了
“Do not retry”，Windows复测中用户重启后明确要求重新读取，模型仍按这句拒绝调用，已改为只讲重启之前的情况。

## 12. 测试与验证

- 单元测试：策略字段取值与合同校验；bubblewrap三步挂载的顺序与各种不挂回的情形；Seatbelt三条规则的文字、
  没有追加放行、macOS上由`sandbox-exec`编译；清单在有无同名Skill时的文字；七条失败说明的内容，以及每个有英文
  说明的Skill错误码在对话区都有中文原因。
- 真实沙箱：`tests/product_actions/test_native_sandbox_action.py`经产品Action链路运行命令，核对Skill可读、自带
  脚本可运行、上级目录可查询属性、`.env.example`与`.harnessix`其他内容读不到、任何位置都写不进去，以及已提交的
  Skill不出现在沙箱内的`git status`里。Linux在247上以nobody身份运行（175个沙箱测试通过）；macOS由用户在未被
  沙箱化的普通终端运行。macOS第一次运行时产品行为全部符合预期，但测试最后一条`ls .harnessix`在Seatbelt下按
  设计以非零退出，成了整条命令的结果；测试已改为允许它失败，并在Seatbelt下断言列出被拒绝。
- 门禁：`make quality`、文档检查、接口规格检查通过；全量测试与基线相同的70个本机环境失败，没有新增。
- 三平台端到端复测（真实终端界面、DeepSeek）：B2（指定用仓库那份）8次全部选对；B3、B4、B5模型收到新说明，
  回答里不再出现内部用语；Linux沙箱内Skill脚本直接运行，`git status`不再显示Skill被删除；B5在改正说明后
  7次全部通过。没有指定用哪一份同名Skill时，第1版说明下DeepSeek三次里只有一次先问用户。
- 第2版同名说明（34e64648，测试包0.10.0b65.dev5）三平台复测：B2（指定用仓库那份）每个平台2次，共6次全部
  只读取`workspace/api-guide`，没有多问；B2n（不指定）每个平台3次，共9次全部在第一轮先问用户：两份都没有读取、
  没有改动文件、回答里列出两份，第二轮回答“用仓库里的那份”后只读取`workspace/api-guide`并通过隐藏验收。
  所有会话“已完成”、退出码0。详见`deliverables/2026-12-06-skill-e2e/index.html`第10、11节。

## 13. 源码与测试映射

| 源码 | 测试 |
|---|---|
| `src/harnessix/sandbox/native_contracts.py`（字段与校验） | `tests/sandbox/test_native_policy.py` |
| `src/harnessix/sandbox/native_policy.py`（推导） | `tests/sandbox/test_native_policy.py` |
| `src/harnessix/sandbox/bubblewrap.py`（`_is_revealable`、`_directory_mask`） | `tests/sandbox/test_bubblewrap.py`、`tests/product_actions/test_native_sandbox_action.py` |
| `src/harnessix/sandbox/seatbelt.py`（`_visible_path_rules`、`_denied_parents_of_visible_paths`） | `tests/sandbox/test_seatbelt.py`、`tests/product_actions/test_native_sandbox_action.py` |
| `src/harnessix/skills/prompt.py`（`_SAME_NAME_NOTE`、`_SAME_NAME_ENTRY_SUFFIX`） | `tests/skills/test_agent_tools.py` |
| `src/harnessix/trusted_actions/agent_gateway_output.py`（`_FAILURE_MESSAGES`） | `tests/skills/test_agent_tools.py`、`tests/product_ui/test_tool_summary.py` |
| `spec/native-sandbox-policy-v1.schema.json` | `scripts/generate_specs.py --check` |

## 14. 部署、兼容与回退

- 随产品发布，没有配置项，三个平台同一份代码；Windows没有原生沙箱，只受（二）（三）影响。
- 兼容：策略不落盘，没有旧数据需要处理；升级时的一次性影响见第9节。
- 回退：回退这组提交即恢复整个`.harnessix`不可见；策略摘要再变一次，同样只影响升级前批准、升级后才执行的
  沙箱命令。

## 15. 风险与取舍

- **沙箱内可见范围变大。**取舍：Skill内容本来就提供给模型，放开读取换来脚本能在沙箱内运行、`git status`
  正确；写入与其余内容的保护不变。
- **两个后端行为有一处差异。**bubblewrap下`.harnessix`能列出（只看到`skills`），Seatbelt下不能列出，只能查询
  属性；因此macOS沙箱内的`git status`会多一行“不能打开`.harnessix/`”的警告，Skill目录里新建、尚未跟踪的文件
  在macOS沙箱内的`git status`里不会列出。已跟踪的Skill文件两边都正常。
- **模型不一定照说明做。**同名说明能纠正“自行认定优先级”；第1版“未指定时先问”DeepSeek三次里只照做一次，
  第2版改为明确要求不挑选、不加载、等用户回答，并在同名条目上重复这一点，三平台9次全部先问（第12节）。说明只能
  要求、不能强制，换用其他模型时仍可能不问；产品弹出选择（方案C）留作后备。失败说明的措辞会影响模型是否重试，已用复测验证当前措辞。
