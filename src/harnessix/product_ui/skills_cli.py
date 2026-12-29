"""`harnessix skills list`：列出 Agent 可以使用的 Skill，以及没有采用的文件与原因。"""

import argparse
from collections.abc import Sequence
from pathlib import Path

from harnessix.coding.skills import SkillSurvey, survey_skills, user_skills


def skills_main(argv: Sequence[str] | None = None) -> None:
    """列出一个工作区中可以使用的 Skill。

    Args:
        argv: 命令行参数；None 表示当前进程的。
    """
    parser = argparse.ArgumentParser(prog="harnessix skills", description="查看可用的 Skill")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="列出 Agent 启动时可用的 Skill")
    listing.add_argument("workspace", nargs="?", type=Path, default=Path.cwd())
    workspace = parser.parse_args(argv).workspace.resolve()
    documented = (user_skills(), workspace / ".harnessix" / "skills")
    print("\n".join(_lines(survey_skills(workspace), documented)))


def _lines(survey: SkillSurvey, documented: Sequence[Path]) -> list[str]:
    """生成清单。

    Args:
        survey: 查找的结果。
        documented: 建议用户使用的目录，不存在时也列出。

    Returns:
        各行文字。
    """
    others = [path for path in survey.directories if path.resolve() not in documented]
    own = [skill for skill in survey.skills if skill.scope != "built-in"]
    lines = [f"Skill 目录：{path}" for path in documented]
    lines += [f"Skill 目录：{path}" for path in others if "site-packages" not in path.parts]
    lines += [
        f"{skill.name}  [{skill.scope}]  {skill.description}"
        + ("（被同名的 Skill 取代）" if skill.replaced else "")
        for skill in survey.skills
    ]
    if not own:
        lines.append("没有你安装的 Skill。")
    return lines + [f"未采用：{problem}" for problem in survey.problems]
