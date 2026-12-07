"""Windows原生：只读核对已有的受管状态目录，规则与创建后的核对相同，不创建也不修复。"""

from __future__ import annotations

import os
import shutil

import pytest

from harnessix.domain.errors import KernelError

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows原生安全描述符")


def test_directory_created_by_harnessix_passes(tmp_path):
    from harnessix.workspace.windows_private_directory import (
        private_state_directory,
        verify_private_state_directory,
    )

    root = tmp_path / "state" / "runtime"
    private_state_directory(root, parents=True)

    verify_private_state_directory(root)


def test_copied_directory_inherits_the_parent_acl_and_is_rejected(tmp_path):
    """用普通方式复制的目录沿用新位置上级目录的权限，不是私有形态。"""
    from harnessix.workspace.windows_private_directory import (
        private_state_directory,
        verify_private_state_directory,
    )

    original = tmp_path / "state" / "runtime"
    private_state_directory(original, parents=True)
    copied = tmp_path / "copied" / "runtime"
    shutil.copytree(original, copied)

    with pytest.raises(KernelError) as error:
        verify_private_state_directory(copied)
    assert error.value.code == "private_state_invalid"


def test_missing_or_relative_directory_is_rejected_without_creating_it(tmp_path):
    from harnessix.workspace.windows_private_directory import verify_private_state_directory

    missing = tmp_path / "missing"
    with pytest.raises(KernelError):
        verify_private_state_directory(missing)
    assert not missing.exists()
    with pytest.raises(KernelError):
        verify_private_state_directory(missing.relative_to(tmp_path))
