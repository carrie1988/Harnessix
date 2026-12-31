"""Skill：写给模型的任务说明。查找与解析由 dcode 完成，这里只确定位置，并把结果告诉用户。"""

import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from deepagents_code.agent import get_skill_sources
from deepagents_code.skills.load import list_skills

from harnessix.coding import HOME
from harnessix.coding.prompts import Project
from harnessix.product_config.private_directory import make_private_directories

# 每个 Skill 目录中的说明文件。
_MANIFEST = "SKILL.md"
# dcode 解析失败时先写明原因，再写一行没有更多信息的总结。
_SUMMARY = "Skill at %s failed"
# dcode 的来源名称与对外名称；其余来源都属于用户。
_SCOPES = {"Built-in": "built-in", "Project": "workspace"}


@dataclass(frozen=True, slots=True)
class FoundSkill:
    """一个可用的 Skill。

    Attributes:
        name: 名称。
        scope: 来源：`built-in`、`user` 或 `workspace`。
        description: 说明，模型据此决定何时使用。
        replaced: 是否被范围更小的同名 Skill 取代。
    """

    name: str
    scope: str
    description: str
    replaced: bool = False


@dataclass(frozen=True, slots=True)
class SkillSurvey:
    """查找的结果。

    Attributes:
        directories: 查找的目录，靠后的优先。
        skills: 找到的 Skill。
        problems: 没有采用的文件与原因。
    """

    directories: tuple[Path, ...]
    skills: tuple[FoundSkill, ...]
    problems: tuple[str, ...]


def user_skills() -> Path:
    """得出用户自己的 Skill 的位置。

    Returns:
        目录，可能不存在。
    """
    return HOME.parent / "skills"


def _share_user_skills() -> None:
    """让 dcode 从 `~/.harnessix/skills` 读取用户的 Skill。"""
    link = HOME / "agent" / "skills"
    make_private_directories(user_skills())
    make_private_directories(link.parent)
    # 已经存在时不改动，包括同时启动的另一个实例刚刚创建的。
    with suppress(FileExistsError):
        if sys.platform == "win32":
            # 目录联接的作用相同，但普通用户也能创建；创建符号链接需要特殊权限。
            import _winapi

            _winapi.CreateJunction(str(user_skills()), str(link))
        else:
            link.symlink_to(user_skills(), target_is_directory=True)


def skill_directories(workspace: Path) -> list[tuple[Path, str]]:
    """列出 Agent 查找 Skill 的目录，首次使用时创建用户的 Skill 目录。

    Args:
        workspace: 工作区。

    Returns:
        目录与来源，靠后的优先。
    """
    _share_user_skills()
    sources = get_skill_sources(project_context=Project(workspace, workspace))
    return [(Path(path), _SCOPES.get(label.split()[0], "user")) for path, label, *_ in sources]


def survey_skills(workspace: Path) -> SkillSurvey:
    """查找 Agent 在一个工作区中可以使用的 Skill。

    Args:
        workspace: 工作区。

    Returns:
        查找的结果。
    """
    directories = [item for item in skill_directories(workspace) if item[0].is_dir()]
    found: dict[str, FoundSkill] = {}
    replaced: list[FoundSkill] = []
    with _problems() as problems:
        for directory, scope in directories:
            for skill in list_skills(user_skills_dir=directory):
                name = skill["name"]
                if older := found.pop(name, None):
                    replaced.append(FoundSkill(name, older.scope, older.description, replaced=True))
                found[name] = FoundSkill(name, scope, " ".join(skill["description"].split()))
            problems += _misnamed(directory)
    return SkillSurvey(
        tuple(directory for directory, _ in directories),
        (*found.values(), *replaced),
        tuple(problems),
    )


def _misnamed(directory: Path) -> list[str]:
    """找出文件名大小写不对的 Skill。dcode 只认 `SKILL.md`，不会提示。

    Args:
        directory: Skill 目录。

    Returns:
        问题。
    """
    return [
        f"{path}：文件名必须是大写的 {_MANIFEST}，请把这个文件改名"
        for path in sorted(directory.glob("*/*"))
        if path.name != _MANIFEST and path.name.upper() == _MANIFEST.upper()
    ]


@contextmanager
def _problems() -> Iterator[list[str]]:
    """收集 dcode 解析 Skill 时记录的警告。

    Yields:
        问题，在退出之前逐步增加。
    """
    problems: list[str] = []

    class Collector(logging.Handler):
        """把日志变成给用户的说明。"""

        def emit(self, record: logging.LogRecord) -> None:
            """记录一条。

            Args:
                record: 日志。
            """
            if not record.msg.startswith(_SUMMARY):
                problems.append(record.getMessage())

    logger = logging.getLogger("deepagents.middleware.skills")
    collector, propagate = Collector(logging.WARNING), logger.propagate
    logger.addHandler(collector)
    logger.propagate = False
    try:
        yield problems
    finally:
        logger.removeHandler(collector)
        logger.propagate = propagate
