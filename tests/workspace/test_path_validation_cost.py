"""路径校验的纯计算：已规范的路径原样返回，不缓存跨次输入，不提供物理路径或权限证明。"""

from __future__ import annotations

import pytest

from harnessix.workspace import paths as candidate


@pytest.mark.parametrize("platform", ["posix", "windows"])
def test_validated_canonical_path_returns_original_string_without_reconstruction(platform):
    value = "/".join([f"层{i:02d}" for i in range(25)] + ["源码.py"])
    assert candidate.normalize_workspace_path(value, platform) is value


def test_repeated_calls_still_validate_each_original_input(monkeypatch):
    calls = []
    drive = candidate._DRIVE_PREFIX

    class ObservedDrive:
        def match(self, value):
            calls.append(value)
            return drive.match(value)

    monkeypatch.setattr(candidate, "_DRIVE_PREFIX", ObservedDrive())
    value = "目录/源码.py"
    for platform in ("posix", "windows", "posix"):
        assert candidate.normalize_workspace_path(value, platform) is value
    assert calls == [value, value, value]  # 不引入跨次输入或认证缓存。
