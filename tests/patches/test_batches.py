import pytest
from pydantic import ValidationError

from harnessix.patches.batch_contracts import (
    MAX_BATCH_FILES,
    MAX_BATCH_PROPOSAL_BYTES,
    PatchBatchProposal,
)
from harnessix.patches.contracts import MAX_EDIT_BYTES, ExactEdit, PatchProposal
from harnessix.tools.workspace import Workspace
from tests.patches.test_planner import proposal


@pytest.fixture
def group(tmp_path):
    for name in ("one.py", "two.py"):
        (tmp_path / name).write_bytes(b"before\r\n")
    with Workspace(tmp_path) as workspace:
        args = PatchBatchProposal(
            files=tuple(proposal(workspace, path=p) for p in ("one.py", "two.py"))
        )
        yield workspace, args


@pytest.mark.parametrize(
    "kind", ["empty", "duplicate", "too_many", "injection", "path", "path_alias"]
)
def test_invalid_group_proposal(group, kind):
    _, args = group
    data = args.model_dump(mode="json")
    if kind == "empty":
        data["files"] = []
    elif kind == "duplicate":
        data["files"] = [data["files"][0]] * 2
    elif kind == "too_many":
        data["files"] = [
            {**data["files"][0], "path": f"{i}.py"} for i in range(MAX_BATCH_FILES + 1)
        ]
    elif kind == "injection":
        data["approved"] = True
    elif kind == "path":
        data["files"][1]["path"] = "../outside"
    else:
        # 不通过路径规范化把不同请求悄悄合并。
        data["files"][1]["path"] = "./one.py"
    import json

    with pytest.raises(ValidationError):
        PatchBatchProposal.model_validate_json(json.dumps(data))


def test_total_proposal_utf8_budget_at_boundary():
    # 每文件两项各128 KiB，两个文件恰好512 KiB；额外一个字节即拒绝。
    old = "中" * (MAX_EDIT_BYTES // 3)  # 131070 字节
    edit = ExactEdit(old_text=old, new_text="xx")
    members = tuple(
        PatchProposal(path=f"{i}.py", expected_revision="0" * 64, edits=(edit, edit))
        for i in range(2)
    )
    assert (
        sum(len(e.old_text.encode()) + len(e.new_text.encode()) for p in members for e in p.edits)
        == MAX_BATCH_PROPOSAL_BYTES
    )
    assert PatchBatchProposal(files=members)
    extra = PatchProposal(
        path="extra.py", expected_revision="0" * 64, edits=(ExactEdit(old_text="x", new_text=""),)
    )
    with pytest.raises(ValidationError):
        PatchBatchProposal(files=(*members, extra))
