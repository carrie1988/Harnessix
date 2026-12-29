"""模型验收：用完整的产品执行固定场景，只有模型是写好的。"""

import re
from pathlib import Path

import pytest
from agentweft.contracts import AgentWeftError, ErrorCode, ModelReply, ModelRequest, Phase
from agentweft.testing.models import ScriptedModel, Step, call_tool

from harnessix.host.engine import BoundModel
from harnessix.smoke.contracts import Scenario, SmokeConfig, SmokeReport
from harnessix.smoke.runner import TEXT_MARKER, run_smoke

pytestmark = pytest.mark.embedded_database
SECRET = "fixture-SECRET-CANARY"
_MARKER = r"HARNESSIX_[0-9a-f]{32}"


@pytest.fixture(autouse=True)
def _credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """配置中写明的密钥。"""
    monkeypatch.setenv("HARNESSIX_SMOKE_TEST_KEY", "fixture-key-0123456789")


def _config(scenario: Scenario = "text") -> SmokeConfig:
    """一个场景的配置。"""
    return SmokeConfig(
        provider="openai_chat",
        base_url="https://smoke.invalid/v1",
        model="fixture-model",
        api_key_env="HARNESSIX_SMOKE_TEST_KEY",
        scenario=scenario,
    )


async def _smoke(scenario: Scenario, *steps: Step) -> SmokeReport:
    """用写好的回复执行一个场景。"""
    models = [BoundModel("fixture", ScriptedModel(*steps), 30)]
    return await run_smoke(_config(scenario), allow_network=True, models=models)


def _found(pattern: str, request: ModelRequest) -> str:
    """从对话中找出最后一处符合的内容。"""
    return re.findall(pattern, str(request.messages))[-1]


def _read(request: ModelRequest) -> ModelReply:
    """读取要求中写明的文件。"""
    return call_tool("read_file", file_path=_found(r"读取 (\S+) 一次", request))


def _write(request: ModelRequest) -> ModelReply:
    """按要求写入文件。"""
    path, content = _found(r"新建 (\S+)，", request), _found(_MARKER, request)
    return call_tool("write_file", file_path=path, content=content)


def _marker(request: ModelRequest) -> str:
    """回答在对话中看到的内容。"""
    return _found(_MARKER, request)


@pytest.mark.parametrize(
    ("scenario", "steps", "tool_calls"),
    [
        ("text", [TEXT_MARKER], 0),
        ("tool", [_read, _marker], 1),
        ("approval", [_write, _marker], 1),
    ],
)
async def test_a_working_model_passes(
    scenario: Scenario, steps: list[Step], tool_calls: int
) -> None:
    report = await _smoke(scenario, *steps)
    assert report.reason == "passed", report
    assert (report.attempts_started, report.tool_calls) == (len(steps), tool_calls)
    assert report.replay_verified
    assert report.approval_restart_verified == (scenario == "approval")
    assert report.execution == "injected"


@pytest.mark.parametrize(
    ("scenario", "steps"),
    [
        ("text", [SECRET]),
        # 没有读取文件就回答。
        ("tool", [SECRET]),
        ("tool", [_read, SECRET]),
        # 没有写入文件，也就没有要求审批。
        ("approval", [_marker]),
    ],
)
async def test_a_wrong_answer_fails_without_quoting_the_model(
    scenario: Scenario, steps: list[Step]
) -> None:
    report = await _smoke(scenario, *steps)
    assert report.reason == "check_failed", report
    assert SECRET not in report.model_dump_json()


async def test_a_failing_model_is_reported_with_our_own_code() -> None:
    error = AgentWeftError(ErrorCode.UPSTREAM_REJECTED, SECRET, phase=Phase.RESULT)
    error.upstream_status = 401
    report = await _smoke("text", error)
    assert report.reason == "runtime_failed"
    assert report.failure_category == "provider"
    assert report.provider_failure is not None
    assert report.provider_failure.code == "provider_authentication"
    assert SECRET not in report.model_dump_json()


async def test_repeated_tool_calls_run_out_of_steps() -> None:
    report = await _smoke("tool", _read, _read)
    assert report.reason == "runtime_failed"
    assert report.failure_category == "budget"


def _names(directory: Path) -> set[str]:
    """列出目录中的内容。"""
    return {path.name for path in directory.iterdir()} if directory.exists() else set()


async def test_nothing_is_left_behind(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    links = Path.home() / ".harnessix" / "run"
    before = _names(links)
    assert (await _smoke("text", TEXT_MARKER)).reason == "passed"
    assert _names(tmp_path) == set()
    assert _names(links) == before


async def test_network_must_be_enabled_explicitly() -> None:
    model = ScriptedModel(TEXT_MARKER)
    report = await run_smoke(_config(), models=[BoundModel("fixture", model, 30)])
    assert report.reason == "network_not_enabled"
    assert not model.requests


async def test_missing_credentials_are_a_configuration_problem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HARNESSIX_SMOKE_TEST_KEY", raising=False)
    report = await run_smoke(_config(), allow_network=True)
    assert report.reason == "configuration_invalid"


def test_a_report_cannot_claim_success_without_evidence() -> None:
    with pytest.raises(ValueError, match="全部场景检查"):
        SmokeReport(reason="passed")
