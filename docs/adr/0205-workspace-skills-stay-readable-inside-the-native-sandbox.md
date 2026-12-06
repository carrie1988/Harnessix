---
doc_type: adr
status: reviewing
version: 1
code_revision: b3f5ccc5124c6e6f6268964bc40c4d6f59dd4ca2
owners: [core]
modules: [sandbox, skills, product_actions]
related_adrs:
  - docs/adr/0111-native-process-sandbox-backends.md
  - docs/adr/0113-sandboxed-command-approval-and-host-escalation.md
  - docs/adr/0125-skill-product-wiring.md
  - docs/adr/0142-stale-approved-plan-fails-without-effect.md
related_tests:
  - tests/sandbox/test_native_policy.py
  - tests/sandbox/test_bubblewrap.py
  - tests/sandbox/test_seatbelt.py
  - tests/product_actions/test_native_sandbox_action.py
supersedes: []
---

# ADR 0205 仓库Skill目录在原生沙箱内只读可见

- 状态：评审中
- 日期：2026-12-06
- 修订：工作区的`.harnessix/skills`在原生沙箱（bubblewrap与Seatbelt）内由“不可见”改为“只读可见”；
  `.harnessix`的其余内容仍然不可见，整个`.harnessix`仍然不可写（用户决定，2026-12-06）

## 背景

ADR 0111把工作区的`.harnessix`整个列入拒读清单：沙箱内的命令读不到、也写不了它。仓库Skill放在
`<工作区>/.harnessix/skills/<目录>/SKILL.md`，通常提交进Git，并且可以自带脚本。2026-12-06在0.10.0b64上
做Skill三平台端到端测试时，这条规则在Linux上造成两个现象：

1. **已提交的Skill在沙箱内的`git status`里显示为已删除。** 沙箱里`.harnessix`是空目录，Git对照索引后把
   每个Skill文件列为` D`。一次普通的编码任务里，模型据此告诉用户“Skill文件被删掉了”，实际上文件都在。
2. **Skill自带的脚本不能在沙箱内运行。** Skill正文让Agent运行`.harnessix/skills/<目录>/scripts/…`时，沙箱里
   没有这个文件。模型要么用`git show`把脚本内容取出来再执行，要么改用沙箱外命令：每条都要你审批，也没有
   沙箱保护。

把这个目录藏起来并没有保护任何东西：Skill正文与资源文件本来就经`skill.load`、`skill.read_resource`提供给
模型。需要保护的是另外两件事，它们不受这次修改影响：Agent不能改写Skill（写入仍被拒绝），`.harnessix`里
Skill以外的内容不能被读到。

macOS的Seatbelt执行同一份拒读清单，同样读不到这个目录；Windows没有原生沙箱，命令经审批后在宿主上运行，
没有这两个现象。

## 候选方案

1. **只放开`.harnessix/skills`，只读（本决策）。** 两个现象都消失；写保护与其余内容的隔离不变。代价是沙箱
   策略合同增加一个字段，两个后端各增加一段翻译。
2. **保持不可见，在给模型的Skill清单里说明“沙箱内看不到Skill目录”。** 不改沙箱，但两个现象都还在，只是
   多了一句解释；`git status`的输出仍然是错的，模型是否照说明行事也没有保证。
3. **放开整个`.harnessix`的读取。** 实现最简单，但工作区`.harnessix`里Skill以外的内容也随之可读，超出了
   解决这两个现象所需要的范围。

## 决策

### 合同

`NativeSandboxPolicy`增加字段`read_only_visible_paths`：拒读路径之内仍然只读可见的目录，至多4项，去重
升序，计入策略摘要。合同校验两条：

- 每一项都位于某条拒读路径之内；
- 每一项都不等于任何拒读路径，里面也没有别的拒读路径。

第二条保证这个字段只能放开一条拒读路径的一部分，不能用来放开整条拒读路径。

策略推导（`build_native_sandbox_policy`）目前只填一项：`<工作区>/.harnessix/skills`。这个目录里面还有别的
拒读路径时不填，例如用户把状态目录指到`<工作区>/.harnessix/skills/state`：此时Skill目录随`.harnessix`一起
保持不可见，行为与本决策之前相同。

### 沙箱内看到的结果

| 位置 | 读 | 写 |
|---|---|---|
| `<工作区>/.harnessix/skills`及其下全部文件 | 可以 | 不可以 |
| 其中名为`.env`、`.env.*`的文件 | 不可以（规则与工作区其他位置相同，`allow_workspace_env_files`可放行） | 不可以 |
| `<工作区>/.harnessix`下的其他内容 | 不可以 | 不可以 |
| `<工作区>/.harnessix`目录本身 | bubblewrap：能列出，只看到`skills`；Seatbelt：能查询属性，不能列出 | 不可以，不能在里面新建任何东西 |

用户目录下的Skill（`~/.harnessix/skills`）不在本决策范围内，沙箱内仍然读不到；它们不在仓库里，没有上面的
`git status`现象，其自带脚本仍需改用沙箱外命令运行。

### bubblewrap

遮盖一个拒读目录原来是一步：`--ro-bind <空目录> <目录>`。目录里有只读可见的子目录时改为三步：

1. `--tmpfs <目录>`：换成一个空的内存目录；
2. `--ro-bind <子目录> <子目录>`：把子目录以只读方式挂回（源取自宿主，挂载点由bwrap在内存目录里创建）；
3. `--remount-ro <目录>`：把内存目录改为只读。

一个子目录只在三个条件都满足时才挂回，否则整个目录照旧用空目录遮盖：它是被遮盖目录的直接子目录；它是
真实存在的目录；路径解析符号链接后不变。最后一条的原因是，`.harnessix`或`skills`是符号链接时挂回的会是
链接指向的位置；产品本来也不采用符号链接的Skill目录。

`.env*`的遮盖（ADR 0111第2.3节）相应调整：位于被遮盖目录之内的`.env*`仍不单独遮盖，但位于挂回的子目录
之内的重新变得可读，照常用`/dev/null`遮盖。

在247（bubblewrap 0.6.1）上以nobody身份实测：`.harnessix`里只看到`skills`，Skill自带脚本能运行，Skill目录
里的`.env.example`读不到，`.harnessix`之下任何位置都不能写入或新建，工作区其余部分照常可写。

### Seatbelt

原来的一条规则`(deny file-read* file-write* <拒读路径…>)`在策略带只读可见目录时改为三条，仍然全部排在
放行规则之后：

1. `(deny file-write* <拒读路径…>)`：写入一律拒绝，只读可见目录也不可写；
2. `(deny file-read-data file-read-xattr …)`：拒绝读取拒读路径之内、又不在只读可见目录之内的位置；
3. `(deny file-read-metadata …)`：在第2条的范围上再排除只读可见目录的上级目录本身。

第3条的原因：逐级解析路径的程序（Node加载脚本、`realpath`）要先查询每一级目录的属性；`.harnessix`的属性
查不到时，它们打不开`.harnessix/skills`里的文件。放开的只是`.harnessix`这一个目录自身的属性，它仍不能列出，
里面其他文件的内容与属性仍读不到。

例外都写在拒绝规则自己的条件里（`require-not`），没有在拒绝规则之后追加放行规则，“放行在前、拒绝在后”
的顺序不变。不带只读可见目录的策略仍然生成原来的一条规则。

Seatbelt按解析符号链接之后的路径判断，`skills`是指向别处的符号链接时，例外对链接目标不起作用。

## 后果

- **升级时的一次性影响。** 新字段计入策略摘要，策略摘要计入沙箱Profile摘要。升级前已批准、升级后才执行的
  沙箱命令在执行前复核时以`execution_plan_stale`结束，没有执行（ADR 0142第2版的既有处理）；模型按当前内容
  重新发起即可，沙箱命令由宿主自动批准（ADR 0113）。“不再询问”的命令规则不按摘要保存，不受影响。
- **读工具不变。** 读文件与搜索工具仍然拒绝`.harnessix`（`tools/workspace.py`），Skill内容照旧经`skill.load`与
  `skill.read_resource`读取。沙箱命令与读工具对`.harnessix/skills`的可见范围从此不同。
- **macOS上沙箱内的`git status`仍有一行警告。** Seatbelt下`.harnessix`不能列出，Git在查找未跟踪文件时报
  `warning: could not open directory '.harnessix/'`；已跟踪的Skill文件不受影响，不再报错。这行警告在本决策
  之前就有。Skill目录里新建、尚未跟踪的文件在macOS沙箱内的`git status`里不会列出。
- **接口描述。** `spec/native-sandbox-policy-v1.schema.json`增加一个带默认值的字段；策略只在进程内使用，
  不落盘，没有旧数据需要处理。

## 验收

- 合同与推导：`tests/sandbox/test_native_policy.py`（字段取值；例外不能放开整条拒读路径或无关位置；
  Skill目录里有受保护路径时不放开）。
- bubblewrap参数：`tests/sandbox/test_bubblewrap.py`（三步挂载的顺序；目录缺失、是符号链接或不是目录时照旧
  整体遮盖；挂回目录里的`.env*`照常遮盖）。
- Seatbelt规则：`tests/sandbox/test_seatbelt.py`（三条规则的文字；没有追加放行；macOS上由`sandbox-exec`编译
  生成的策略文本，规则名或语法写错时测试失败）。
- 真实沙箱：`tests/product_actions/test_native_sandbox_action.py`经产品Action链路运行命令，核对Skill可读、
  自带脚本可运行、`.env.example`读不到、`.harnessix`其余内容读不到、任何位置都不可写，以及已提交的Skill在
  `git status`里不出现。Linux在247上以nobody身份运行；macOS必须在未被沙箱化的普通终端运行。
