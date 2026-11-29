"""根身份鲜读不枚举成员；完整 Snapshot 的内容与父历史验真仍是独立边界。"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from harnessix.domain.errors import KernelError
from harnessix.workspace.snapshot import capture_workspace_snapshot
from harnessix.workspace.snapshot_capture import capture_workspace_binding

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX fresh root binding")


def _source(root: Path):
    snapshot = capture_workspace_snapshot(root)
    return SimpleNamespace(workspace=snapshot)


@pytest.mark.parametrize("replace_ancestor", [False, True])
def test_root_path_drift_during_binding_is_rejected(tmp_path, replace_ancestor):
    parent = tmp_path / "parent"
    root = parent / "root"
    root.mkdir(parents=True)
    calls = 0

    def check():
        nonlocal calls
        calls += 1
        if calls == 3:
            (parent if replace_ancestor else root).rename(tmp_path / "original")
            root.mkdir(parents=True)

    with pytest.raises(KernelError) as caught:
        capture_workspace_binding(root, platform="posix", checkpoint=check)
    assert caught.value.code == "workspace_workspace_changed"
