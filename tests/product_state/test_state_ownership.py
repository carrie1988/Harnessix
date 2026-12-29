"""状态目录同一时间只能由一个进程使用，并且只有当前用户能访问。"""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from harnessix.domain.errors import KernelError
from harnessix.product_state.owner import (
    owner_lock_path,
    pending_restore_path,
    product_state_owner,
    state_lock,
)
from tests.helpers import wait_until


def _refusal(state: Path) -> str:
    """得出独占一个目录时的错误码。"""
    with pytest.raises(KernelError) as refused, product_state_owner(state):
        pass
    return refused.value.code


def test_a_second_owner_is_refused_until_the_first_one_leaves(tmp_path: Path) -> None:
    state = tmp_path / "state"
    with product_state_owner(state) as root:
        assert root.is_dir()
        assert not owner_lock_path(root).is_relative_to(root)
        assert _refusal(state) == "product_state_busy"
    with product_state_owner(state):
        pass


def test_the_lock_is_released_when_the_process_is_killed(tmp_path: Path) -> None:
    program = (
        "import sys, time, pathlib\n"
        "from harnessix.product_state.owner import product_state_owner\n"
        "with product_state_owner(pathlib.Path(sys.argv[1])):\n"
        "    print('ready', flush=True); time.sleep(60)\n"
    )
    state = tmp_path / "state"
    command = [sys.executable, "-c", program, str(state)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as holder:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "ready\n"
        assert _refusal(state) == "product_state_busy"
        holder.kill()

    def released() -> bool:
        try:
            with product_state_owner(state):
                return True
        except KernelError:
            return False

    # Windows 在进程结束之后才释放它的锁，稍有延迟。
    asyncio.run(wait_until(released))


@pytest.mark.parametrize("alias", ["STATE", "stAte"])
def test_different_spellings_of_a_directory_share_one_lock(tmp_path: Path, alias: str) -> None:
    assert owner_lock_path(tmp_path / alias) == owner_lock_path(tmp_path / "state")
    assert owner_lock_path(tmp_path / "caf\u00e9") == owner_lock_path(tmp_path / "cafe\u0301")


def test_different_directories_are_independent(tmp_path: Path) -> None:
    with product_state_owner(tmp_path / "one"), product_state_owner(tmp_path / "two"):
        pass


@pytest.mark.skipif(os.name != "posix", reason="Windows 用访问控制列表，不用权限位")
def test_a_directory_open_to_others_is_refused(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    state.chmod(0o755)
    assert _refusal(state) == "product_state_invalid"


@pytest.mark.skipif(os.name != "posix", reason="Windows 上创建符号链接需要额外权限")
def test_a_symbolic_link_is_refused(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir(mode=0o700)
    (tmp_path / "state").symlink_to(tmp_path / "real")
    assert _refusal(tmp_path / "state") == "product_state_invalid"


def test_an_unfinished_restore_blocks_the_product_without_creating_the_directory(
    tmp_path: Path,
) -> None:
    state = (tmp_path / "state").resolve()
    with state_lock(state) as root:
        assert not root.exists()
        pending_restore_path(root).write_text("{}")
    assert _refusal(state) == "product_state_restore_pending"
    assert not state.exists()
