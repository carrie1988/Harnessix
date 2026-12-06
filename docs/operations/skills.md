---
doc_type: deployment-design
status: current
version: 1
code_revision: 2bd5846d15c59130f33055481cd73880d09b1d48
owners:
  - core
modules:
  - skills
  - product_config
related_adrs:
  - docs/adr/0074-skill-snapshot-and-hook-action-boundary.md
  - docs/adr/0125-skill-product-wiring.md
related_tests:
  - tests/skills/test_agent_tools.py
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

## 文件格式

```markdown
---
name: python-style
description: 这个仓库的 Python 约定。修改 Python 代码时使用。
version: 1.0.0
---

具体要求写在这里。需要时可以让 Agent 读取 references/banner.md。
```

- `name`：小写字母、数字以及 `.`、`_`、`-`，最多 64 个字符。
- `description`：最多 1024 个字符。Agent 靠它判断何时使用，请写清楚适用场景。
- `version`：可选。
- 文件名必须是大写的 `SKILL.md`。写成 `skill.md` 不会被采用，`harnessix skills list` 会提示改名。
- 文件用 UTF-8 编码，开头带不带 BOM 都可以（Windows 记事本和 PowerShell 5.1 的 `Set-Content -Encoding UTF8` 会写入 BOM）。
- 正文最多 256 KiB。同一目录下的文本文件可以作为资源读取，最多 64 个，每个最多 64 KiB。

## 检查是否生效

```bash
harnessix skills list /path/to/repo
```

输出可用的 Skill，以及未被采用的文件、原因和改法：

```text
Skill 目录：~/.harnessix/skills
Skill 目录：/path/to/repo/.harnessix/skills
python-style  [workspace]  这个仓库的 Python 约定。修改 Python 代码时使用。
未采用：user/notes/skill.md：文件名必须是大写的 SKILL.md，请把这个文件改名（skill_manifest_name_case）
已跳过：workspace/python-style/.env：凭据类文件或目录，不提供给 Agent（skill_sensitive_path_denied）
```

- “未采用”表示这份 Skill 没有生效，冒号后面是原因和改法，括号里是错误码。
- “已跳过”表示 Skill 目录里的这个文件或目录不会提供给 Agent：`.env`、密钥文件、`.git` 这类凭据类内容。同一目录里的 Skill 不受影响。
- Skill 目录里的符号链接不会被读取。把别处的 Skill 目录用符号链接放进来不会生效，清单会写“未采用……是符号链接或特殊文件”，请把内容复制进来。
- Skill 目录本身是符号链接（Windows 上包括 Junction）时不会被采用，清单最后一行会列出这个目录和原因。

## 行为说明

- Skill 在 Agent 启动时读取一次。修改后要重启才生效；运行中改动的 Skill 会读取失败，不会读到一半新一半旧的内容。
- 个人和仓库里有同名 Skill 时，不会互相覆盖，两份分别以 `user/名称` 和 `workspace/名称` 列出。你在请求里说明用哪一份（例如“用仓库里的那份”）时，Agent 照你说的用；没有说明时，Agent 会先问你用哪一份，等你回答后再做。
- 还不支持远程安装、自动更新，也不能把 Skill 目录本身设为符号链接。

## 安全

Skill 只是文本，权限不会因此变化：

- Skill 里提到的脚本不会自动运行。Agent 要运行时仍走普通的命令工具和审批。
- `SKILL.md` 里声明的工具、权限或 Hook 都不生效。
- Agent 的文件修改和沙箱命令不能写入 `.harnessix` 目录，不能自己改写 Skill。经你批准的沙箱外命令不受此限，审批时请留意。
- 在 macOS 和 Linux 的沙箱里，命令能读取和运行仓库 Skill（`.harnessix/skills`）里的文件，例如 Skill 自带的脚本，但不能修改；其中的 `.env`、`.env.*` 文件仍然读不到，`.harnessix` 里的其他内容也读不到。你自己的 Skill（`~/.harnessix/skills`）在沙箱里读不到，Skill 要运行其中的脚本时，Agent 会改用沙箱外命令，需要你审批。Windows 没有沙箱，命令都经你审批后运行
- 仓库里的 Skill 和 `AGENTS.md` 一样来自仓库内容。打开不信任的仓库前，先看看 `.harnessix/skills` 里写了什么。
