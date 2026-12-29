"""查找 Skill：同名时工作区优先，写错的文件说明原因。"""

from pathlib import Path

import pytest

from harnessix.coding import skills
from harnessix.coding.skills import FoundSkill, survey_skills


@pytest.fixture
def directories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """用户的与工作区的 Skill 目录，后者优先。"""
    user, project = tmp_path / "user", tmp_path / "project"
    user.mkdir()
    project.mkdir()
    listed = [(user, "user"), (project, "workspace"), (tmp_path / "missing", "user")]
    monkeypatch.setattr(skills, "skill_directories", lambda _: listed)
    return user, project


def _write(directory: Path, name: str, description: str, file_name: str = "SKILL.md") -> None:
    (directory / name).mkdir()
    text = f"---\nname: {name}\ndescription: {description}\n---\n步骤\n"
    (directory / name / file_name).write_text(text, encoding="utf-8")


def test_the_workspace_replaces_a_skill_with_the_same_name(
    directories: tuple[Path, Path], tmp_path: Path
) -> None:
    user, project = directories
    _write(user, "deploy", "用户的发布步骤")
    _write(user, "review", "检查  代码")
    _write(project, "deploy", "本项目的发布步骤")

    survey = survey_skills(tmp_path)

    assert survey.directories == (user, project)
    assert set(survey.skills) == {
        FoundSkill("review", "user", "检查 代码"),
        FoundSkill("deploy", "workspace", "本项目的发布步骤"),
        FoundSkill("deploy", "user", "用户的发布步骤", replaced=True),
    }
    assert survey.problems == ()


def test_unusable_skills_are_explained(directories: tuple[Path, Path], tmp_path: Path) -> None:
    user, _ = directories
    _write(user, "lower", "文件名不对", file_name="skill.md")
    (user / "broken").mkdir()
    (user / "broken/SKILL.md").write_text("没有开头的说明", encoding="utf-8")

    survey = survey_skills(tmp_path)

    assert "broken" not in {skill.name for skill in survey.skills}
    assert any("必须是大写的 SKILL.md" in problem for problem in survey.problems)
    assert any("broken" in problem for problem in survey.problems)
