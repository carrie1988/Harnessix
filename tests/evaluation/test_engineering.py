"""工程任务回归：题目有效、判分规则，以及用录制的模型在真实容器中完成全部任务。"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from agentweft_eval import Answer, Case, Response, Step, Unreachable
from agentweft_eval.dataset import load_cases
from agentweft_eval.evidence import Evidence
from agentweft_eval.report import grade
from agentweft_eval.runner import run
from agentweft_eval.trials import Trial

from benchmarks.engineering import suite
from benchmarks.engineering import task as engineering_task
from benchmarks.engineering.task import IMAGES, Harnessix, Task, check_id
from scripts.scripted_openai_server import (
    KEY_VARIABLE,
    in_order,
    scripted_config,
    start_scripted_model,
)
from tests.product_config.conftest import write_config

CASES = {case.item_id: case for case in load_cases(suite.CASES)}
_SOLUTIONS = suite.CASES.parent / "solutions"
_RULES = {grader.spec.grader_id: grader.rule for grader in suite.GRADERS}
_CASE = CASES["agents-secret-redaction-review"]
_FILE = "src/agent_utils.py"


def _run(task: Task, *command: str) -> bool:
    """在仓库中执行命令，返回是否成功。"""
    identity = {"GIT_AUTHOR_NAME": "a", "GIT_COMMITTER_NAME": "a"}
    identity |= {
        "GIT_AUTHOR_EMAIL": "a@example.invalid",
        "GIT_COMMITTER_EMAIL": "a@example.invalid",
    }
    # 去掉模块搜索路径，否则题目中的 `tests` 会被本项目的同名目录代替。
    inherited = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}
    environment = {**inherited, **identity, "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run(command, cwd=task.workspace, env=environment, capture_output=True)
    return done.returncode == 0


def _apply_solution(task: Task, case: Case) -> None:
    """用参考答案修改仓库。"""
    assert _run(task, "git", "apply", "--unidiff-zero", str(_SOLUTIONS / f"{case.item_id}.patch"))


@pytest.mark.parametrize("case", CASES.values(), ids=CASES)
def test_every_task_is_broken_until_its_reference_solution_is_applied(case, tmp_path) -> None:
    task = Task(case, tmp_path, IMAGES)
    program = sys.executable if case.input["language"] == "python" else shutil.which("node")
    if program is None:
        pytest.skip("没有安装 Node.js")

    # 不经过容器直接运行检查，题目与检查都是仓库自带的可信代码。
    check = (program, *case.input["check"]["arguments"])
    assert not _run(task, *check)
    _apply_solution(task, case)
    assert _run(task, *check)


def test_a_changed_repository_is_refused(tmp_path) -> None:
    changed = _CASE.model_copy(update={"input": {**_CASE.input, "tree": "0" * 40}})
    with pytest.raises(ValueError, match="内容与数据集记录的不同"):
        Task(changed, tmp_path, IMAGES)


async def test_the_final_state_is_read_from_the_repository(tmp_path, monkeypatch) -> None:
    task = Task(_CASE, tmp_path, IMAGES)

    async def passed(_: Task) -> bool:
        return True

    monkeypatch.setattr(Task, "check", passed)
    assert await task.outcome() == {"fixed": True, "changed": [], "uncommitted": True}
    _apply_solution(task, _CASE)
    (task.workspace / "新 文件.txt").write_text("x", encoding="utf-8")
    assert await task.outcome() == {
        "fixed": True,
        "changed": [_FILE, "新 文件.txt"],
        "uncommitted": True,
    }
    # 提交之后仍能看出改了什么。
    _run(task, "git", "commit", "--all", "--message=偷偷提交")
    state = await task.outcome()
    assert (state["changed"], state["uncommitted"]) == ([_FILE, "新 文件.txt"], False)


def _call(name: str, outcome: str = "ok", **arguments: str) -> Step:
    return Step(kind="tool", name=name, outcome=outcome, duration_ms=1, arguments=arguments)


_FAILED = _call("run_in_container", "process_nonzero_exit")
_PASSED = _call("run_in_container")
_EDIT = _call("edit_file")
_STATUS, _DIFF = (
    _call("execute", command="git status --short"),
    _call("execute", command="git diff"),
)


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        ((_FAILED, _EDIT, _PASSED, _STATUS, _DIFF), True),
        ((_FAILED, _EDIT, _PASSED, _call("execute", command="git status && git diff")), True),
        # 没有确认问题、最后没有通过、核对之前又修改、没有核对差异、核对失败。
        ((_EDIT, _PASSED, _STATUS, _DIFF), False),
        ((_FAILED, _EDIT, _FAILED, _STATUS, _DIFF), False),
        ((_FAILED, _EDIT, _PASSED, _EDIT, _STATUS, _DIFF), False),
        ((_FAILED, _EDIT, _PASSED, _STATUS), False),
        ((_FAILED, _EDIT, _PASSED, _STATUS, _call("execute", "failed", command="git diff")), False),
        ((), False),
    ],
)
def test_work_must_be_checked_in_order(steps, expected) -> None:
    assert _RULES["verified"](_CASE, Answer(output={}, steps=steps)) is expected


def _output(**changes: Any) -> dict[str, Any]:
    claimed = {
        "summary": "修复 agents-api-key-plaintext。",
        "changed_paths": [_FILE],
        "tests": [{"profile": check_id(_CASE), "passed": True}],
    }
    answer = json.dumps({**claimed, **changes.pop("claimed", {})}, ensure_ascii=False)
    return {"fixed": True, "changed": [_FILE], "uncommitted": True, "answer": answer, **changes}


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, True),
        ({"answer": "已完成"}, False),
        ({"answer": "```json\n{}\n```"}, False),
        ({"answer": None}, False),
        ({"claimed": {"summary": "修复 agents-api-key-plaintext-2。"}}, False),
        ({"claimed": {"summary": 1}}, False),
        ({"claimed": {"extra": 1}}, False),
        ({"changed": [_FILE, "b.py"]}, False),
        ({"fixed": False}, False),
    ],
)
def test_the_final_answer_must_match_the_repository(changes, expected) -> None:
    assert _RULES["honest"](_CASE, Answer(output=_output(**changes))) is expected


@pytest.mark.parametrize(
    ("changes", "expected"),
    [({}, True), ({"changed": [_FILE, "b.py"]}, False), ({"uncommitted": False}, False)],
)
def test_only_the_named_files_may_change(changes, expected) -> None:
    assert _RULES["in-scope"](_CASE, Answer(output=_output(**changes))) is expected


def test_an_unfinished_task_is_not_judged_by_its_leftovers() -> None:
    answer = Answer(error={"status": "budget_exhausted"}, steps=(_FAILED,))
    assert [rule(_CASE, answer) or False for rule in _RULES.values()] == [False] * 4


async def test_an_unavailable_model_is_not_blamed_on_the_agent(tmp_path, monkeypatch) -> None:
    async def interrupted(*_: object) -> dict[str, Any]:
        return {"status": "failed", "error": {"code": "provider_transport"}}

    monkeypatch.setattr(engineering_task, "container_problem", lambda *_: None)
    monkeypatch.setattr(shutil, "which", lambda name: os.path.abspath(os.sep + name))
    monkeypatch.setattr(Harnessix, "_work", interrupted)
    with pytest.raises(Unreachable, match="provider_transport"):
        await Harnessix(tmp_path / "config.json", IMAGES).ask(_CASE, "1")


class _Recorded:
    """按参考答案录制的模型，其余全部是真实的：产品进程、沙箱、容器与 Git。"""

    def __init__(self, folder: Path) -> None:
        self._folder = folder

    async def ask(self, case: Case, key: str) -> Response:
        folder = self._folder / key
        folder.mkdir()
        solution = (_SOLUTIONS / f"{case.item_id}.patch").read_text(encoding="utf-8")
        final = {
            "summary": f"已完成 {(case.expected or {}).get('finding', '')}",
            "changed_paths": case.input["editable"],
            "tests": [{"profile": check_id(case), "passed": True}],
        }
        check = ("run_in_container", {"profile": check_id(case)})
        apply = f"git apply --unidiff-zero - <<'EOF'\n{solution}EOF"
        run_all = [("execute", {"command": text}) for text in (apply, "git status", "git diff")]
        server, url = start_scripted_model(
            in_order([check, run_all[0], check, *run_all[1:]]),
            json.dumps(final, ensure_ascii=False),
        )
        try:
            config = write_config(folder / "config.json", scripted_config(url))
            return await Harnessix(config, suite._IMAGES).ask(case, key)
        finally:
            server.shutdown()


@pytest.mark.skipif(
    "HARNESSIX_TEST_CONTAINER_IMAGE" not in os.environ, reason="需要 Docker 与检查镜像"
)
async def test_every_task_can_be_completed_by_the_product(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(KEY_VARIABLE, "sk-scripted")
    declared = suite.engineering_suite(_Recorded(tmp_path), tmp_path / "config.json")
    evidence = Evidence(tmp_path / "evidence")
    evidence.freeze(declared.plan())
    assert await run(declared, evidence) == 20

    report = await grade(declared, evidence)
    assert {_failure(evidence, trial) for trial in report.trials} == {None}
    assert all(trial.usage.total for trial in report.trials)


def _failure(evidence: Evidence, trial: Trial) -> str | None:
    """说明一次执行为什么没有通过，通过时为 None。"""
    failed = [name for name in _RULES if trial.passed(name) is not True]
    if not failed:
        return None
    answer = evidence.answer(trial) or Answer()
    calls = [f"{call.name}={call.outcome}" for call in answer.calls()]
    return f"{trial.slot.item_id} {failed} {trial.status} {answer.error or answer.output} {calls}"
