"""`harnessix config diagnose`：离线检查产品配置，结果与错误都不含密钥。"""

import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import pytest

from harnessix.product_config.contracts import ProductConfigV2
from harnessix.product_runtime import cli
from harnessix.product_runtime.cli import config_main
from tests.product_config.conftest import write_config

SECRET = "diagnose-canary-secret"


@pytest.fixture
def config_file(tmp_path: Path, config: ProductConfigV2, monkeypatch: pytest.MonkeyPatch) -> Path:
    """一份写好的配置，它使用的密钥都已经在环境变量中。"""
    monkeypatch.setenv("PRIMARY_API_KEY", SECRET)
    monkeypatch.setenv("BACKUP_API_KEY", SECRET)
    return write_config(tmp_path / "config.json", config)


def _diagnose(*arguments: object) -> int:
    with pytest.raises(SystemExit) as finished:
        config_main(["diagnose", *map(str, arguments)])
    assert isinstance(finished.value.code, int)
    return finished.value.code


def test_a_usable_configuration_is_reported_as_ready(
    config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _diagnose("--config", config_file) == 0

    printed = capsys.readouterr().out
    assert json.loads(printed)["ready"] is True
    assert SECRET not in printed


def test_a_missing_key_is_reported_without_an_error(
    config_file: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PRIMARY_API_KEY")
    monkeypatch.delenv("BACKUP_API_KEY")

    assert _diagnose("--config", config_file) == 2

    captured = capsys.readouterr()
    assert json.loads(captured.out)["ready"] is False
    assert captured.err == ""


def test_the_checked_configuration_can_be_kept(
    config_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "records/config.db"
    for _ in range(2):
        assert _diagnose("--config", config_file, "--state-database", database) == 0

    report = json.loads(capsys.readouterr().out.splitlines()[0])
    with closing(sqlite3.connect(database)) as opened:
        rows = opened.execute("SELECT config_sha256, payload FROM product_config_snapshots")
        [(digest, payload)] = rows.fetchall()
    assert digest == report["config_sha256"]
    assert SECRET not in payload
    if os.name == "posix":
        assert stat.S_IMODE(database.stat().st_mode) == 0o600


def test_an_unreadable_configuration_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _diagnose("--config", tmp_path / "missing.json") == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err)["code"].startswith("product_config")


def test_an_unexpected_failure_does_not_reveal_its_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(_: str) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(cli, "load_product_config", fail)

    assert _diagnose("--config", "/missing") == 2

    captured = capsys.readouterr()
    assert json.loads(captured.err)["code"] == "product_internal_failure"
    assert SECRET not in captured.err + captured.out
