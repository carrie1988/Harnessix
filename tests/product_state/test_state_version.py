"""其他版本写入的数据在启动前被拒绝，文件保持不变。"""

from pathlib import Path

import pytest

from harnessix.domain.errors import KernelError
from harnessix.product_state.version import UNSUPPORTED, require_current_state


def _database(state: Path, version: str) -> None:
    """写一个数据库主版本。"""
    data = state / "postgres" / "data"
    data.mkdir(parents=True)
    (data / "PG_VERSION").write_text(f"{version}\n")


def test_missing_empty_and_current_states_are_accepted(tmp_path: Path) -> None:
    require_current_state(tmp_path / "missing")
    require_current_state(tmp_path)
    _database(tmp_path, "16")
    require_current_state(tmp_path)


def test_sessions_written_by_an_older_version_are_refused(tmp_path: Path) -> None:
    (tmp_path / "sessions.db").write_bytes(b"older")
    with pytest.raises(KernelError) as refused:
        require_current_state(tmp_path)
    assert refused.value.code == UNSUPPORTED
    assert "sessions.db" in refused.value.message
    assert "data export" in refused.value.message
    assert (tmp_path / "sessions.db").read_bytes() == b"older"


def test_a_database_of_another_major_version_is_refused(tmp_path: Path) -> None:
    _database(tmp_path, "17")
    with pytest.raises(KernelError) as refused:
        require_current_state(tmp_path)
    assert refused.value.code == UNSUPPORTED
