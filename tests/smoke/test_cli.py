import json
import logging
import os

import pytest

from harnessix.cli import main
from harnessix.smoke import cli
from harnessix.smoke.contracts import SmokeConfig, SmokeReport

CANARY = "fixture-SECRET-CANARY"


def config():
    return SmokeConfig(
        provider="openai_chat",
        base_url="https://smoke.invalid/v1",
        model="fixture-model",
        api_key_env="HARNESSIX_SMOKE_TEST_KEY",
    )


def invoke(argv, capsys):
    with pytest.raises(SystemExit) as raised:
        main(["model-smoke", *argv])
    output = capsys.readouterr()
    assert CANARY not in output.out + output.err
    return raised.value.code, output


def test_cli_help_is_discoverable_and_sdk_free(capsys):
    with pytest.raises(SystemExit) as raised:
        main(["--help"])
    assert raised.value.code == 0
    help_text = capsys.readouterr().out
    assert "model-smoke" in help_text
    assert "code" in help_text and "agent-server" in help_text
    assert "\n    serve " not in help_text and "worker" not in help_text
    code, output = invoke(["--help"], capsys)
    assert code == 0 and "--allow-network" in output.out


@pytest.mark.parametrize("command", ["serve", "worker"])
def test_retired_action_service_commands_are_rejected(command, capsys):
    with pytest.raises(SystemExit) as raised:
        main([command])
    output = capsys.readouterr()
    assert raised.value.code == 2
    assert command in output.err


def test_disabled_does_not_read_config_provider_or_legacy_service_env(capsys, monkeypatch):
    monkeypatch.setenv("HARNESSIX_LOG_LEVEL", CANARY)
    monkeypatch.setenv("HARNESSIX_DATABASE_URL", CANARY)

    def forbidden(_):
        pytest.fail("禁止读取配置")

    monkeypatch.setattr(cli, "_read_config", forbidden)
    code, output = invoke(["--config", CANARY], capsys)
    report = SmokeReport.model_validate_json(output.out)
    assert code == 2 and report.reason == "network_not_enabled" and report.attempts_started == 0


@pytest.mark.parametrize(
    "args",
    [
        ["--api-key", CANARY],
        [CANARY],
        ["--config"],
        ["--config", CANARY, "--allow-network=SECRET"],
        ["--conf", CANARY],
    ],
)
def test_cli_parse_errors_never_echo_input(args, capsys):
    code, output = invoke(args, capsys)
    assert code == 2 and not output.out
    assert output.err == "model-smoke 参数无效；使用 --help 查看格式。\n"


@pytest.mark.parametrize(
    "raw",
    [
        CANARY.encode(),
        b'{"provider": "openai_chat", "provider": "anthropic"}',
        b'{"timeout_seconds": NaN}',
        b'{"timeout_seconds": Infinity}',
        b"[" * 2000,
        b"x" * 16385,
        b"\xff",
        b"[]",
        b"null",
    ],
)
def test_bad_config_never_echoes_content(raw, tmp_path, capsys):
    path = tmp_path / CANARY
    path.write_bytes(raw)
    code, output = invoke(["--config", str(path), "--allow-network"], capsys)
    assert code == 2 and not output.err
    assert SmokeReport.model_validate_json(output.out).reason == "configuration_invalid"


_FIFO = pytest.param("fifo", marks=pytest.mark.skipif(os.name == "nt", reason="没有命名管道文件"))


@pytest.mark.parametrize("kind", ["missing", "directory", _FIFO])
def test_nonregular_config_rejected_without_blocking(kind, tmp_path, capsys):
    path = tmp_path / CANARY
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    code, output = invoke(["--config", str(path), "--allow-network"], capsys)
    assert (
        code == 2 and SmokeReport.model_validate_json(output.out).reason == "configuration_invalid"
    )


@pytest.mark.parametrize(("passes", "exit_code"), [(True, 0), (False, 1)])
def test_logging_is_silenced_during_the_run_and_restored(
    passes, exit_code, tmp_path, capsys, monkeypatch
):
    path = tmp_path / "config.json"
    path.write_text(config().model_dump_json())
    previous = logging.root.manager.disable
    report = SmokeReport(
        provider="openai_chat",
        scenario="text",
        reason="passed" if passes else "check_failed",
        turn_status="completed",
        attempts_started=1,
        tool_calls=0,
        usage_complete=True,
        content_verified=True,
        replay_verified=True,
    )

    async def fake_run(*args, **kwargs):
        assert logging.root.manager.disable == logging.CRITICAL
        logging.getLogger("smoke.test").critical(CANARY)
        return report

    monkeypatch.setattr(cli, "run_smoke", fake_run)
    code, output = invoke(["--config", str(path), "--allow-network"], capsys)
    assert code == exit_code and not output.err
    assert SmokeReport.model_validate_json(output.out) == report
    assert logging.root.manager.disable == previous


@pytest.mark.parametrize(
    "error,expected,exit_code",
    [(KeyboardInterrupt(), "cancelled", 130), (RuntimeError(CANARY), "internal_error", 1)],
)
def test_cli_exception_cancellation_redacted_and_logging_restored(
    error, expected, exit_code, tmp_path, capsys, monkeypatch
):
    path = tmp_path / "config.json"
    path.write_text(config().model_dump_json())
    previous = logging.root.manager.disable

    async def fake_run(*args, **kwargs):
        raise error

    monkeypatch.setattr(cli, "run_smoke", fake_run)
    code, output = invoke(["--config", str(path), "--allow-network"], capsys)
    assert code == exit_code
    assert logging.root.manager.disable == previous
    report = json.loads(output.out)
    assert report["reason"] == expected
    assert report["attempts_started"] is None and report["known_input_tokens"] is None


def test_cli_missing_credentials_does_not_try_network(tmp_path, capsys, monkeypatch):
    cfg = config()
    path = tmp_path / "config.json"
    path.write_text(cfg.model_dump_json())
    monkeypatch.delenv(cfg.api_key_env, raising=False)
    code, output = invoke(["--config", str(path), "--allow-network"], capsys)
    assert (
        code == 1 and SmokeReport.model_validate_json(output.out).reason == "configuration_invalid"
    )


def test_config_is_read_where_the_platform_has_no_nonblocking_flag(tmp_path, capsys, monkeypatch):
    # Windows没有os.O_NONBLOCK：此前读配置抛AttributeError，报告internal_error。
    cfg = config()
    path = tmp_path / "config.json"
    path.write_text(cfg.model_dump_json())
    monkeypatch.delenv(cfg.api_key_env, raising=False)
    monkeypatch.delattr(os, "O_NONBLOCK", raising=False)
    code, output = invoke(["--config", str(path), "--allow-network"], capsys)
    assert (
        code == 1 and SmokeReport.model_validate_json(output.out).reason == "configuration_invalid"
    )
