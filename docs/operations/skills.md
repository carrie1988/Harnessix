---
doc_type: deployment-design
status: current
version: 2
code_revision: 2bd5846d15c59130f33055481cd73880d09b1d48
owners:
  - core
modules:
  - coding
  - product_ui
related_adrs:
  - docs/adr/0074-skill-snapshot-and-hook-action-boundary.md
  - docs/adr/0125-skill-product-wiring.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/coding/test_skills.py
  - tests/coding/test_confinement.py
supersedes: []
---

# 使用 Skills

Skill 是一份写给 Agent 的任务说明，可以附带参考文件。Agent 启动时只看到名称和描述，任务相关时才读取全文，所以装多个 Skill 也不会占用多少上下文。

## 放在哪里

| 位置 | 用途 |
|---|---|
| `~/.harnessix/skills/<目录名>/SKILL.md` | 个人使用，所有仓库可见 |
| `<仓库>/.harnessix/skills/<目录名>/SKILL.md` | 随仓库共享给团队 |

请先运行一次 `harnessix code configure`，再创建个人目录。如果先建了目录，配置会因 `~/.harnessix` 权限过宽而失败，运行 `chmod 700 ~/.harnessix` 即可。

为其他编程 Agent 准备的 Skill 也能直接使用：`~/.agents/skills`、`<仓库>/.agents/skills`、`~/.claude/skills` 和 `<仓库>/.claude/skills` 存在时同样会读取。

## 文件格式

```markdown
---
name: python-style
description: 这个仓库的 Python 约定。修改 Python 代码时使用。
version: 1.0.0
---

具体要求写在这里。需要时可以让 Agent 读取 references/banner.md。
```

- `name`：小写字母、数字和单个连字符，最多 64 个字符，并与目录名相同。不符合时 Skill 仍可使用，但 `harnessix skills list` 会提示改名。
- `description`：必填，最多 1024 个字符，超出的部分不会给模型看。Agent 靠它判断何时使用，请写清楚适用场景。
- `version` 等其他字段可以写，不影响使用。
- 文件名必须是大写的 `SKILL.md`。写成 `skill.md` 时，Linux 上不会生效；macOS 的磁盘通常不区分大小写，能用但换一台机器就可能失效。两种情况 `harnessix skills list` 都会提示改名。
- 文件用 UTF-8 编码，最大 10 MiB。同一目录下可以放参考文件和脚本，在正文里写明相对路径，Agent 需要时读取。

## 检查是否生效

```bash
harnessix skills list /path/to/repo
```

输出可用的 Skill，以及未被采用的文件、原因和改法：

```text
Skill 目录：<主目录>/.harnessix/skills
Skill 目录：/path/to/repo/.harnessix/skills
python-style  [workspace]  这个仓库的 Python 约定。修改 Python 代码时使用。
python-style  [user]  我自己的 Python 习惯。（被同名的 Skill 取代）
未采用：<主目录>/.harnessix/skills/notes/skill.md：文件名必须是大写的 SKILL.md，请把这个文件改名
```

- 方括号里是来源：`user` 是你自己的，`workspace` 是仓库里的，`built-in` 是随 Harnessix 提供的。
- “未采用”列出有问题的文件和原因，例如没有写 `description`、开头的格式不对。

## 行为说明

- 会话开始时确定有哪些 Skill 以及它们的说明，之后不再变化：新增 Skill、改了名称或说明后，新开一个会话才生效。正文在每次使用时读取，改了马上生效。
- **同名时用哪一份**：只用一份，按下面的顺序，靠后的优先：随 Harnessix 提供的 → `~/.harnessix/skills` → `~/.agents/skills` → `<仓库>/.harnessix/skills` → `<仓库>/.agents/skills` → `~/.claude/skills` → `<仓库>/.claude/skills`。`harnessix skills list` 会标出被取代的那份。
- 还不支持远程安装和自动更新。

## 安全

Skill 只是文本，权限不会因此变化：

- Skill 里提到的脚本不会自动运行。Agent 要运行时仍走普通的命令工具和审批。
- `SKILL.md` 里声明的工具、权限或 Hook 都不会放宽审批。
- Agent 的文件工具和沙箱里的命令不能写入 `.harnessix` 目录，不能自己改写那里的 Skill。仓库的 `.agents/skills`、`.claude/skills` 和 `AGENTS.md` 一样按普通文件处理，Agent 可以修改，请像审查代码一样审查这些改动。经你批准的沙箱外命令不受限制，审批时请留意。
- 在 macOS 和 Linux 的沙箱里，命令能读取和运行 Skill 目录里的文件，例如 Skill 自带的脚本，但不能修改你自己的 Skill；`.env`、`.env.*` 文件仍然读不到。Windows 没有沙箱，命令都经你审批后运行。
- 仓库里的 Skill 和 `AGENTS.md` 一样来自仓库内容。打开不信任的仓库前，先看看 `.harnessix/skills`、`.agents/skills` 和 `.claude/skills` 里写了什么。
