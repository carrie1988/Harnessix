"""停机备份与恢复：内容一致、来源可信，中断后能继续或回退。"""

import json
import os
from collections.abc import Callable
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from harnessix.domain.errors import KernelError
from harnessix.product_state import restore as restoring
from harnessix.product_state.backup import Deadline, backup_state, measure, verify_backup
from harnessix.product_state.cli import state_main
from harnessix.product_state.owner import (
    owner_lock_path,
    pending_restore_path,
    product_state_owner,
    state_lock,
)
from harnessix.product_state.restore import RestoreResult, recover_restore, restore_state

RECORD = "postgres/data/record"


def _soon() -> Deadline:
    """足够完成一次操作的时限。"""
    return Deadline(30)


@pytest.fixture
def state(tmp_path: Path) -> Path:
    """一个有数据的状态目录。内容不需要是真的数据库。"""
    root = tmp_path.resolve() / "state"
    with product_state_owner(root):
        (root / "postgres/data/pg_notify").mkdir(parents=True)
        (root / RECORD).write_text("before")
        (root / "postgres/data/PG_VERSION").write_text("16\n")
    return root


@pytest.fixture
def backup(state: Path) -> Path:
    """一份备份，之后状态目录里的数据又有变化。"""
    target = state.parent / "backup"
    backup_state(state, target, _soon())
    (state / RECORD).write_text("after")
    return target


def _identity(backup: Path) -> UUID:
    """得出备份的编号。"""
    return UUID(json.loads((backup / "manifest.json").read_text())["backup_id"])


def _restore(state: Path, backup: Path, restore_id: UUID) -> RestoreResult:
    """用备份替换状态目录。"""
    return restore_state(
        state, backup, restore_id=restore_id, confirmed=_identity(backup), deadline=_soon()
    )


def _code(action: Callable[[], object]) -> str:
    """得出失败时的错误码。"""
    with pytest.raises(KernelError) as failed:
        action()
    return failed.value.code


def test_a_backup_contains_everything_including_empty_directories(state: Path) -> None:
    target = state.parent / "backup"
    manifest = backup_state(state, target, _soon())
    assert "postgres/data/pg_notify" in manifest.contents.directories
    assert measure(target / "state", _soon()) == measure(state, _soon()) == manifest.contents
    assert (target / ".gitignore").read_text() == "*\n"
    if os.name == "posix":
        assert (target.stat().st_mode & 0o077) == 0
    # 准备备份的临时目录没有留下。
    assert {path.name for path in state.parent.iterdir()} == {
        *("state", "backup"),
        owner_lock_path(state).parent.name,
    }


def test_a_backup_can_be_verified_after_the_state_is_lost(state: Path, backup: Path) -> None:
    manifest = verify_backup(state, backup, _soon())
    state.rename(state.parent / "lost")
    assert verify_backup(state, backup, _soon()) == manifest


@pytest.mark.parametrize("change", ["edited", "added", "removed"])
def test_a_changed_backup_is_refused_and_the_state_is_kept(
    state: Path, backup: Path, change: str
) -> None:
    record = backup / "state" / RECORD
    if change == "edited":
        record.write_text("forged")
    elif change == "added":
        record.with_name("extra").touch()
    else:
        record.unlink()
    assert _code(lambda: verify_backup(state, backup, _soon())) == "product_backup_changed"
    assert _code(lambda: _restore(state, backup, uuid4())) == "product_backup_changed"
    assert (state / RECORD).read_text() == "after"
    assert not pending_restore_path(state).exists()


def test_a_backup_with_a_rewritten_manifest_is_not_trusted(state: Path, backup: Path) -> None:
    manifest = json.loads((backup / "manifest.json").read_text())
    manifest["created_at"] = "2020-01-01T00:00:00Z"
    (backup / "manifest.json").write_text(json.dumps(manifest))
    assert _code(lambda: verify_backup(state, backup, _soon())) == "product_backup_untrusted"
    (backup / "manifest.json").write_text("{}")
    assert _code(lambda: verify_backup(state, backup, _soon())) == "product_backup_invalid"


def test_a_backup_never_overwrites_or_nests(state: Path, backup: Path) -> None:
    assert _code(lambda: backup_state(state, backup, _soon())) == "product_backup_exists"
    inside = state / "backup"
    assert _code(lambda: backup_state(state, inside, _soon())) == "product_backup_overlap"
    assert not inside.exists()


def test_a_running_product_is_neither_backed_up_nor_replaced(state: Path, backup: Path) -> None:
    with product_state_owner(state):
        other = state.parent / "other"
        assert _code(lambda: backup_state(state, other, _soon())) == "product_state_busy"
        assert _code(lambda: _restore(state, backup, uuid4())) == "product_state_busy"


def test_a_directory_without_data_is_not_backed_up(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    code = _code(lambda: backup_state(missing, tmp_path / "backup", _soon()))
    assert code == "product_backup_state_invalid"
    assert not missing.exists()


def test_running_out_of_time_leaves_nothing_behind(state: Path) -> None:
    target = state.parent / "backup"
    assert _code(lambda: backup_state(state, target, Deadline(0))) == "product_state_timeout"
    assert not target.exists()
    assert not [path for path in state.parent.iterdir() if "backup" in path.name]


def test_restoring_replaces_the_state_and_keeps_the_previous_one(state: Path, backup: Path) -> None:
    restore_id = uuid4()
    result = _restore(state, backup, restore_id)
    assert result.status == "restored" and result.retained_previous_state
    assert (state / RECORD).read_text() == "before"
    previous = state.parent / f".harnessix-restore-{restore_id}.previous"
    assert (previous / RECORD).read_text() == "after"
    with product_state_owner(state):
        pass


def test_repeating_a_restore_does_not_undo_newer_work(state: Path, backup: Path) -> None:
    restore_id = uuid4()
    first = _restore(state, backup, restore_id)
    (state / RECORD).write_text("newer")
    assert _restore(state, backup, restore_id) == first
    assert (state / RECORD).read_text() == "newer"
    other = state.parent / "other"
    backup_state(state, other, _soon())
    assert _code(lambda: _restore(state, other, restore_id)) == "product_restore_id_conflict"


def test_a_lost_state_is_restored(state: Path, backup: Path) -> None:
    state.rename(state.parent / "lost")
    result = _restore(state, backup, uuid4())
    assert not result.retained_previous_state
    assert (state / RECORD).read_text() == "before"


def test_restoring_requires_the_right_confirmation(state: Path, backup: Path) -> None:
    def restore() -> object:
        """确认了另一份备份。"""
        return restore_state(state, backup, restore_id=uuid4(), confirmed=uuid4(), deadline=_soon())

    assert _code(restore) == "product_restore_confirmation_mismatch"
    assert (state / RECORD).read_text() == "after"


class _PowerLoss(Exception):
    """模拟进程在这一步之后消失。"""


def _interrupted(
    monkeypatch: pytest.MonkeyPatch, state: Path, backup: Path, restore_id: UUID, renames: int
) -> None:
    """让恢复在完成指定次数的改名之后中断。"""
    rename, done = os.rename, []

    def failing(source: Path, target: Path) -> None:
        """达到次数后不再改名。"""
        if len(done) == renames:
            raise _PowerLoss
        rename(source, target)
        done.append(target)

    with monkeypatch.context() as patched:
        patched.setattr(restoring.os, "rename", failing)
        if renames == 2:
            patched.setattr(
                restoring, "write_private_json", _Recorder(restoring.write_private_json)
            )
        with pytest.raises(_PowerLoss):
            _restore(state, backup, restore_id)


class _Recorder:
    """写完恢复意图之后，写结果时中断。"""

    def __init__(self, write: Callable[[Path, object], None]) -> None:
        """记住真正的写入函数。"""
        self._write = write

    def __call__(self, path: Path, document: object) -> None:
        """意图照常写入，结果写不成。"""
        if path.name != "restore-active.json":
            raise _PowerLoss
        self._write(path, document)


@pytest.mark.parametrize("renames", [0, 1, 2])
@pytest.mark.parametrize("had_state", [True, False])
@pytest.mark.parametrize("direction", ["complete", "rollback"])
def test_an_interrupted_restore_can_be_completed_or_rolled_back(
    monkeypatch: pytest.MonkeyPatch,
    state: Path,
    backup: Path,
    renames: int,
    had_state: bool,
    direction: restoring.Direction,
) -> None:
    if not had_state:
        state.rename(state.parent / "lost")
        # 原来没有状态目录，因此只有一次改名。
        renames = {0: 0, 1: 2, 2: 2}[renames]
    restore_id = uuid4()
    _interrupted(monkeypatch, state, backup, restore_id, renames)
    # 恢复完成之前，产品不能启动，也不能开始另一次恢复。
    with pytest.raises(KernelError) as refused, product_state_owner(state):
        pass
    assert refused.value.code == "product_state_restore_pending"
    assert _code(lambda: _restore(state, backup, uuid4())) == "product_state_restore_pending"

    result = recover_restore(state, confirmed=restore_id, direction=direction)
    if direction == "complete":
        assert (state / RECORD).read_text() == "before"
        assert result.retained_previous_state == had_state
    else:
        assert result.status == "rolled_back" and not result.retained_previous_state
        assert state.exists() == had_state
        assert not had_state or (state / RECORD).read_text() == "after"
    assert not [path for path in state.parent.iterdir() if path.name.endswith(".candidate")]
    assert recover_restore(state, confirmed=restore_id, direction=direction) == result


def test_a_rollback_that_has_started_cannot_turn_into_a_restore(
    monkeypatch: pytest.MonkeyPatch, state: Path, backup: Path
) -> None:
    restore_id = uuid4()
    _interrupted(monkeypatch, state, backup, restore_id, 2)
    with monkeypatch.context() as patched:
        # 回退时，副本删到一半中断。
        patched.setattr(restoring.shutil, "rmtree", _fail)
        with pytest.raises(_PowerLoss):
            recover_restore(state, confirmed=restore_id, direction="rollback")

    def resume() -> object:
        """改为继续恢复。"""
        return recover_restore(state, confirmed=restore_id, direction="complete")

    assert _code(resume) == "product_restore_rollback_pending"
    recover_restore(state, confirmed=restore_id, direction="rollback")
    assert (state / RECORD).read_text() == "after"


def _fail(*_: object, **__: object) -> None:
    """总是中断。"""
    raise _PowerLoss


def test_only_an_unfinished_restore_can_be_recovered(state: Path) -> None:
    def recover() -> object:
        """处理一次不存在的恢复。"""
        return recover_restore(state, confirmed=uuid4(), direction="complete")

    assert _code(recover) == "product_restore_not_pending"


def test_commands_report_a_summary_without_paths(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = state.parent / "backup"
    places = ["--state-directory", str(state), "--backup-directory", str(target)]
    state_main(["backup", *places])
    created = json.loads(capsys.readouterr().out)
    assert set(created) == {"status", "backup_id", "files", "size_bytes"}
    state_main(["verify", *places])
    assert json.loads(capsys.readouterr().out) == created | {"status": "verified"}
    confirm = ["--confirm-backup", created["backup_id"], "--restore-id", str(uuid4())]
    state_main(["restore", *places, *confirm])
    assert json.loads(capsys.readouterr().out)["status"] == "restored"
    with state_lock(state), pytest.raises(SystemExit) as exited:
        state_main(["verify", "--state-directory", str(state), "--backup-directory", "/missing"])
    assert exited.value.code == 2
    assert json.loads(capsys.readouterr().err)["code"] == "product_backup_invalid"
