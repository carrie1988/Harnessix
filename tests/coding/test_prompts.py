"""系统指令：按命令的执行方式说明，并带上工作习惯。"""

from pathlib import Path

import pytest

from harnessix.coding.prompts import instructions


def _text(**options: object) -> str:
    """生成系统指令，把换行合并成空格，便于核对整句。"""
    given = {
        "identity": "You are m.",
        "confined": True,
        "host_commands": True,
        "search": False,
        "unattended_steps": None,
        **options,
    }
    return " ".join(instructions(Path("/work"), **given).split())


@pytest.mark.parametrize(
    ("options", "present", "absent"),
    [
        ({}, ["run in a sandbox", "run_on_host runs a command"], ["There is no sandbox"]),
        ({"host_commands": False}, ["run in a sandbox"], ["run_on_host"]),
        (
            {"confined": False, "host_commands": False},
            ["There is no sandbox"],
            ["run in a sandbox", "run_on_host"],
        ),
    ],
    ids=["sandbox", "sandbox-only", "direct"],
)
def test_the_execution_environment_is_described_as_it_is(options, present, absent) -> None:
    text = _text(**options)
    assert all(part in text for part in present)
    assert not any(part in text for part in absent)


def test_limits_are_told_only_without_a_user() -> None:
    assert "This run ends after 300 model calls" in _text(unattended_steps=300)
    assert "This run ends" not in _text()


def test_working_habits_are_included() -> None:
    text = _text()
    assert "it is a regression caused by your change" in text
    assert "First create the whole structure" in text
