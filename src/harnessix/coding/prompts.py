"""编程 Agent 的系统指令，以及从工作区读取的项目说明。"""

import os
from datetime import date
from pathlib import Path

from deepagents_code.agent import get_system_prompt
from deepagents_code.project_utils import ProjectContext

# 每一级目录中的说明文件，只使用存在的第一个。
_FILES = ("AGENTS.override.md", "AGENTS.md")

# 经评测验证的工作习惯，用英文与 dcode 的系统指令保持一致。
_PRACTICES = Path(__file__).with_name("practices.md").read_text(encoding="utf-8")

# 执行环境一节的开头，总是带有。
_ENVIRONMENT = """
### Execution environment

- Write every message in the user's language, including short progress notes between tool calls.
"""
# 能执行命令时的说明。
_COMMANDS = """\
- Commands run in a new shell at the working directory, so do not cd there first. If any part of a
  pipeline fails, the whole command fails. The exit code is returned with the output: do not append
  echo $? or || true, which hides failures.
"""
# Windows 上能执行命令时的说明，代替上一段。
_POWERSHELL = """\
- Commands run in PowerShell on Windows, not bash: use PowerShell syntax and cmdlets. Each command
  starts in a new shell at the working directory, so do not cd there first. Chain commands with ';'
  because && may be unavailable. The exit code is returned with the output, and an earlier native
  program that failed is reported at the end.
"""
# 命令不在沙箱中执行时的说明。
_DIRECT = """\
- There is no sandbox: commands run directly in this environment and all their changes persist. If
  the user has to approve each command, batch related steps.
"""
# 命令在沙箱中执行时的说明。
_SANDBOX = """\
- execute and the file tools run in a sandbox: they can write only the workspace and temporary
  directories, have no network access, and cannot read credentials or .env files or modify .git. A
  forbidden file looks empty, like a device or unreadable there, which does not mean the file itself
  is broken; ask the user when you need its content.
"""
# 可以经批准在沙箱外执行命令时的说明。
_ON_HOST = """\
- run_on_host runs a command outside the sandbox, and the user approves every call. Use it only for
  a commit the user asked for, or when a command needs the network (for example to install
  dependencies) or must write outside the workspace; never to avoid an ordinary failure.
"""
# 提交与推送的规矩。
_GIT = """\
- Do not commit, branch or stash unless the user asks, and never push. If git reports no author
  identity, ask the user which name and email to use; never reuse an identity from the history.
"""


def instructions(
    cwd: Path,
    *,
    identity: str,
    confined: bool | None,
    host_commands: bool,
    search: bool,
    unattended_steps: int | None,
) -> str:
    """生成系统指令：dcode 的指令，加上执行环境与工作习惯。

    Args:
        cwd: 工作目录。
        identity: 告诉模型它是谁。
        confined: 命令是否在沙箱中执行；None 表示不能在本机执行命令。
        host_commands: 是否提供在沙箱外执行命令的工具。
        search: 是否提供搜索网页的工具。
        unattended_steps: 无人值守时最多调用多少次模型；有用户在场时为 None。

    Returns:
        系统指令。
    """
    interactive = unattended_steps is None
    upstream = get_system_prompt(interactive=interactive, cwd=cwd, has_tavily=search)
    # dcode 不提供日期，模型写入记忆与变更记录时会编造。会变化的内容放在最后，不影响前面的缓存。
    ending = f"\nToday is {date.today().isoformat()}.\n"
    if not interactive:
        ending += (
            f"\nThis run ends after {unattended_steps} model calls, at once and without a final"
            " answer. Have your work in place and finish before then.\n"
        )
    shell = _POWERSHELL if os.name == "nt" else _COMMANDS
    commands = "" if confined is None else shell + (_SANDBOX if confined else _DIRECT)
    environment = _ENVIRONMENT + commands + (_ON_HOST if host_commands else "")
    about = f"\n### Identity\n\n{identity}\n"
    return "".join((upstream, about, environment, _GIT, "\n", _PRACTICES, ending))


class Project(ProjectContext):
    """项目位置，在 dcode 读取的内容之外，增加 Harnessix 一直支持的位置。"""

    def project_agent_md_paths(self) -> list[Path]:
        """列出项目说明。每一级中 `AGENTS.override.md` 优先于 `AGENTS.md`。

        Returns:
            存在的文件。
        """
        root = self.user_cwd
        choices = ([root / ".harnessix" / "AGENTS.md"], [root / name for name in _FILES])
        found = [next((path for path in paths if path.is_file()), None) for paths in choices]
        return [path for path in found if path]

    def project_skills_dir(self) -> Path:
        """得出项目 Skill 的位置。

        Returns:
            工作区中的 `.harnessix/skills`。
        """
        return self.user_cwd / ".harnessix" / "skills"
