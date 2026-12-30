"""新旧版本对比：一次执行如何归因，以及从执行、官方判分到报告的全过程。

Harbor 与官方判分命令用脚本代替。
"""

import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from agentweft.contracts import ErrorCode
from agentweft_eval import EvaluationError, Unreachable
from agentweft_eval.evidence import Evidence
from agentweft_eval.report import Report, grade
from agentweft_eval.runner import run

from benchmarks.multilingual import official, suite
from benchmarks.multilingual.harbor import read_response
from benchmarks.multilingual.settings import VARIABLE, Settings
from benchmarks.steps import SERVICE_FAILURES
from harnessix.host.timeline import failure

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="评测只在 Linux 上运行")

_EXIT = "NonZeroAgentExitCodeError"


def _result(
    reason: str | None = "completed",
    raised: str | None = None,
    *,
    name: str = "harnessix",
    **native: Any,
) -> dict[str, Any]:
    """Harbor 的运行结果，`reason` 为 None 表示没有协议摘要。"""
    summary = {"protocol_reason": reason, "observed_input_tokens": 200, **native}
    return {
        "agent_info": {"name": name},
        "agent_result": {
            "n_input_tokens": 7,
            "n_output_tokens": 40,
            "metadata": {"harnessix": summary} if reason else None,
        },
        "exception_info": {"exception_type": raised} if raised else None,
    }


@pytest.fixture
def save(tmp_path: Path) -> Callable[..., Path]:
    """写入一次运行的结果，返回本次执行的目录。"""

    def write(result: dict[str, Any], patch: bytes | None = b"diff\n") -> Path:
        agent = tmp_path / "run-1" / "job" / "task__x" / "agent"
        agent.mkdir(parents=True)
        (agent.parent / "result.json").write_text(json.dumps(result), encoding="utf-8")
        if patch is not None:
            (agent / "patch.diff").write_bytes(patch)
        return tmp_path / "run-1"

    return write


def test_a_finished_task_reports_its_patch_and_usage(save, tmp_path) -> None:
    response = read_response(save(_result()), tmp_path)
    assert (response.status, response.answer.error) == ("completed", None)
    assert response.answer.output == {
        "patch": "run-1/job/task__x/agent/patch.diff",
        "sha256": hashlib.sha256(b"diff\n").hexdigest(),
        "bytes": 5,
    }
    assert (response.usage.input_tokens, response.usage.output_tokens) == (200, 40)
    # 没有事件文件时步骤未知，不能当作没有调用工具。
    assert response.answer.steps is None


@pytest.mark.parametrize(
    ("result", "code"),
    [
        (_result("deadline_exceeded", _EXIT, native_failure_code="cancelled"), "deadline_exceeded"),
        (_result("intervention_required", _EXIT), "intervention_required"),
        (_result("failed", _EXIT, native_failure_code="budget_exhausted"), "budget_exhausted"),
        (
            _result("failed", _EXIT, native_failure_code="provider_authentication"),
            "provider_authentication",
        ),
        (_result("protocol_error", _EXIT), _EXIT),
        (_result("completed", _EXIT), _EXIT),
        (_result("failed", "AgentTimeoutError"), "AgentTimeoutError"),
        # 其他 Agent 没有协议摘要，只看 Harbor 的结果。
        (_result(None, _EXIT, name="mini-swe-agent"), _EXIT),
    ],
)
def test_a_failure_of_the_agent_counts_but_keeps_its_patch(save, tmp_path, result, code) -> None:
    response = read_response(save(result), tmp_path)
    assert (response.status, response.answer.error) == ("system_error", {"code": code})
    assert response.answer.output["bytes"] == 5


@pytest.mark.parametrize(
    "result",
    [_result(), _result("failed", _EXIT, native_failure_code="budget_exhausted")],
)
def test_a_missing_patch_is_not_held_against_the_agent(save, tmp_path, result) -> None:
    """micropython-13569：导出失败时官方不能判分，应当重跑。"""
    with pytest.raises(Unreachable):
        read_response(save(result, patch=None), tmp_path)


@pytest.mark.parametrize(
    "result",
    [
        _result("server_unavailable", _EXIT),
        _result("failed", _EXIT, native_failure_code="provider_transport"),
        # 任务容器的故障、没有取得协议摘要、没有结束却没有异常。
        _result("completed", "EnvironmentStartTimeoutError"),
        _result(None),
        _result("failed"),
        {"agent_info": None, "agent_result": None, "exception_info": None},
    ],
)
def test_a_failure_of_the_environment_can_be_rerun(save, tmp_path, result) -> None:
    with pytest.raises(Unreachable):
        read_response(save(result), tmp_path)


def test_a_run_without_a_result_can_be_rerun(tmp_path) -> None:
    with pytest.raises(Unreachable):
        read_response(tmp_path, tmp_path)


@pytest.mark.parametrize(
    ("reported", "temporary"),
    [
        (ErrorCode.UPSTREAM_THROTTLED, True),
        (ErrorCode.UPSTREAM_UNAVAILABLE, True),
        (ErrorCode.UPSTREAM_TIMEOUT, True),
        (ErrorCode.UPSTREAM_REJECTED, False),
        (ErrorCode.UPSTREAM_INVALID, False),
    ],
)
def test_only_temporary_model_failures_can_be_rerun(reported, temporary) -> None:
    """归因依据的故障码与产品对外给出的一致。"""
    assert (failure({"code": reported, "message": "x"}).code in SERVICE_FAILURES) is temporary


# 代替 Harbor：新版本给出能解决的补丁；旧版本的第一道题没有补丁。
_HARBOR = """#!{python}
import json, os, sys, pathlib
job = json.loads(pathlib.Path(sys.argv[3]).read_text())
agent, task = job["agents"][0]["kwargs"], pathlib.Path(job["tasks"][0]["path"]).name
new = "new" in agent["install_bundle"]
folder = pathlib.Path(job["jobs_dir"]) / "job" / (task + "__abc") / "agent"
folder.mkdir(parents=True)
if new or task != "task-00":
    (folder / "patch.diff").write_text("good" if new else "bad")
assert os.environ["PYTHONPATH"].startswith(agent["prompt_template_path"].split("/benchmarks")[0])
assert os.environ["MEMORY"] == "32g" and job["verifier"] == {{"disable": True}}
summary = {{"protocol_reason": "completed", "observed_input_tokens": 1}}
(folder.parent / "result.json").write_text(json.dumps({{
    "agent_info": {{"name": "harnessix"}},
    "agent_result": {{"metadata": {{"harnessix": summary}}}},
}}))
"""
# 代替官方判分：内容为 `good` 的补丁能解决。
# `task-01` 的其他补丁使测试超时，与官方一样同时列为出错和有歧义。
_SWEBENCH = """#!{python}
import json, pathlib, sys
arguments = sys.argv[1:]
rows = [json.loads(line) for line in open(arguments[arguments.index("-p") + 1])]
assert [row["instance_id"] for row in rows] == [
    arguments[i + 1] for i, value in enumerate(arguments) if value == "-i"
]
kinds = ("resolved_ids", "unresolved_ids", "error_ids", "ambiguous_failure_ids")
report = {{kind: [] for kind in kinds}}
for row in rows:
    name = row["instance_id"]
    if row["model_patch"] == "good":
        report["resolved_ids"].append(name)
    elif name == "task-01":
        report["error_ids"].append(name)
        report["ambiguous_failure_ids"].append(name)
    else:
        report["unresolved_ids"].append(name)
folder = pathlib.Path(arguments[arguments.index("--report-dir") + 1])
(folder / "report.json").write_text(json.dumps(report))
"""


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """一台评测机，有 20 道题。"""
    for name, text in (("harbor", _HARBOR), ("swebench", _SWEBENCH)):
        (tmp_path / name).write_text(text.format(python=sys.executable), encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    for name in ("tasks/prepare-receipt.json", "new.tar.gz", "old.tar.gz", "product.json"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    names = [f"task-{index:02}" for index in range(20)]
    rows = [json.dumps({"item_id": name, "input": name, "labels": ["go"]}) for name in names]
    (tmp_path / "cases.jsonl").write_text("\n".join(rows), encoding="utf-8")
    text = f"""
harbor = "{tmp_path}/harbor"
swebench = "{tmp_path}/swebench"
dataset = "{tmp_path}/full.jsonl"
tasks = "{tasks}"
cases = "{tmp_path}/cases.jsonl"
work = "{tmp_path}/work"
product_config = "{tmp_path}/product.json"
model_relay = "127.0.0.1:1=host:2"
compose = []
concurrency = 8
variables = {{ MEMORY = "32g" }}
candidate = {{ version = "2", bundle = "{tmp_path}/new.tar.gz", code = "{tmp_path}/code-new" }}
baseline = {{ version = "1", bundle = "{tmp_path}/old.tar.gz", code = "{tmp_path}/code-old" }}
"""
    (tmp_path / "settings.toml").write_text(text, encoding="utf-8")
    monkeypatch.setenv(VARIABLE, str(tmp_path / "settings.toml"))
    return Settings.load()


async def test_two_versions_are_compared_by_the_official_result(
    settings, tmp_path, monkeypatch
) -> None:
    declared, evidence = suite.SUITE, Evidence(tmp_path / "evidence")
    evidence.freeze(declared.plan())
    assert await run(declared, evidence) == 20 * 2 * 5

    monkeypatch.setattr(sys, "argv", ["official", str(evidence.root)])
    official.main()
    report: Report = await grade(suite.SUITE, evidence)

    solved = {arm: 0 for arm in ("candidate", "baseline")}
    for trial in report.trials:
        solved[trial.slot.arm_id] += trial.passed("resolved") is True
    assert solved == {"candidate": 100, "baseline": 0}
    # 旧版本没有给出补丁的执行没有官方判定，不能当作已经判过。
    unjudged = {t.slot.item_id for t in report.trials if t.passed("resolved") is None}
    assert unjudged == {"task-00"}


async def test_a_patch_changed_after_the_run_is_refused(settings, tmp_path) -> None:
    evidence = Evidence(tmp_path / "evidence")
    evidence.freeze(suite.SUITE.plan())
    await run(suite.SUITE, evidence)
    next(settings.jobs.glob("*/job/*/agent/patch.diff")).write_text("改过", encoding="utf-8")
    with pytest.raises(ValueError, match="已被改动"):
        official.patches(evidence, settings.jobs)


def test_settings_must_be_given_and_correct(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv(VARIABLE, raising=False)
    with pytest.raises(EvaluationError, match=VARIABLE):
        Settings.load()
    (tmp_path / "a.toml").write_text("harbour = 1", encoding="utf-8")
    monkeypatch.setenv(VARIABLE, str(tmp_path / "a.toml"))
    with pytest.raises(EvaluationError, match="不正确"):
        Settings.load()


def test_a_replaced_bundle_is_a_different_version(settings, tmp_path) -> None:
    before = suite.SUITE.plan().arms
    (tmp_path / "new.tar.gz").write_text("重新打包", encoding="utf-8")
    after = suite.SUITE.plan().arms
    assert [old == new for old, new in zip(before, after, strict=True)] == [False, True]
