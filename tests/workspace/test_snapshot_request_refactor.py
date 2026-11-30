"""快照资源请求的准入：错误码、捕获输入帧与请求序列，不替换原生端口。"""

from __future__ import annotations

import pytest

from harnessix.domain.errors import KernelError
from harnessix.workspace.contracts import WorkspaceResourceRequest
from harnessix.workspace.snapshot import _build_snapshot_requests, capture_workspace_snapshot


@pytest.mark.parametrize("mode", ["implicit-cwd-limit", "input-limit", "duplicate"])
def test_admission_errors_keep_the_capture_input_frame(tmp_path, mode):
    count = 256 if mode == "implicit-cwd-limit" else 257
    requests = tuple(
        WorkspaceResourceRequest(path=f"leaf-{index}", access="read") for index in range(count)
    )
    if mode == "duplicate":
        request = WorkspaceResourceRequest(path=".", access="read")
        requests = (request, request)
    with pytest.raises(KernelError) as caught:
        capture_workspace_snapshot(tmp_path, resources=requests)
    frame = caught.value.__traceback__
    while frame is not None and frame.tb_frame.f_code is not capture_workspace_snapshot.__code__:
        frame = frame.tb_next
    assert frame is not None and frame.tb_frame.f_locals["resources"] == requests
    expected = "workspace_snapshot_duplicate" if mode == "duplicate" else "workspace_snapshot_limit"
    assert caught.value.code == expected


@pytest.mark.parametrize("platform", ["posix", "windows"])
@pytest.mark.parametrize("explicit", [False, True])
def test_requested_sequence_preserves_mixed_locations_and_cwd_position(platform, explicit):
    """最终Snapshot排序不能代替准入序列验证；原请求不得排序或按根重新分组。"""
    cwd = WorkspaceResourceRequest(path=".", access="read")
    original = [
        WorkspaceResourceRequest(path="z-leaf", access="write"),
        WorkspaceResourceRequest(location="cache", path=".", access="read"),
        WorkspaceResourceRequest(path="a-leaf", access="execute"),
    ]
    if explicit:
        original.insert(1, cwd)
    resources = tuple(original)
    requested = _build_snapshot_requests(resources, ".", platform)
    assert requested == (original if explicit else [*original, cwd])
    assert resources == tuple(original)
    assert requested is not original
