"""回滚0.10.0b40及更早版本记录的修改（ADR 0200）：当前版本无法复核时，模型与用户看到
“旧版本记录、不能回滚”，而不是笼统的“Action规划上下文构造失败”。

模拟读取兼容（ADR 0141之前语义的复核）删除之后的情形，见
`tests/delivery/test_old_version_edit_transactions.py`的说明。
"""

from __future__ import annotations

import hashlib

import pytest

from harnessix.delivery.trusted_action_contracts import WorkspacePatchFile, WorkspacePatchInput
from harnessix.patches.contracts import ExactEdit
from harnessix.thread.models import TurnStatus
from tests.agent.helpers import answer
from tests.delivery.test_old_version_edit_transactions import (
    _LATER_RELEASE,
    _current_semantics_only,
    _old_semantics,
)
from tests.delivery.test_trusted_action_patch import _action_step, _approval
from tests.product_config.test_product_patch_rollback import approve, product, result, rollback_step


@pytest.mark.parametrize("released_before_patch", [False, True])
async def test_rollback_of_an_old_version_edit_says_it_cannot_be_rolled_back(
    tmp_path, monkeypatch, released_before_patch: bool
) -> None:
    async with product(tmp_path) as (root, runtime, provider, *_):
        target = root / "src/modified.py"
        original = b"a = 1\r\nb = 2\r\n"
        target.write_bytes(original)
        edit = WorkspacePatchFile(
            operation="edit",
            path="src/modified.py",
            expected_sha256=hashlib.sha256(original).hexdigest(),
            edits=(ExactEdit(old_text="a = 1", new_text="a = 1\nz = 0"),),
        )
        with monkeypatch.context() as earlier_release:
            earlier_release.setattr(
                "harnessix.delivery.trusted_action.apply_exact_edits", _old_semantics
            )
            provider.steps = (_action_step(WorkspacePatchInput(files=(edit,))), answer("修改完成"))
            thread = await runtime.create_thread(str(root))
            waiting = await runtime.run_turn(thread.thread_id, "加一行", request_id="patch")
            original_id = _approval(waiting).plan_id
            assert result(await approve(runtime, thread.thread_id, waiting)).outcome == "succeeded"
        patched = target.read_bytes()

        monkeypatch.setattr(
            "harnessix.delivery.trusted_action.apply_exact_edits", _current_semantics_only
        )
        if not released_before_patch:
            # 修改由0.10.0b40或更早的版本记录：创建时间早于当前语义的发布时间。
            monkeypatch.setattr(
                "harnessix.delivery.trusted_action.EDIT_NEWLINE_SEMANTICS_RELEASED_AT",
                _LATER_RELEASE,
            )
        provider.steps = (rollback_step(original_id), answer("无法回滚"))
        completed = await runtime.run_turn(thread.thread_id, "撤销上次修改", request_id="rollback")

        # 规划上下文的拒绝结束这一轮：Turn以这个错误码与固定消息失败，回滚调用记为已取消。
        assert completed.status is TurnStatus.FAILED
        failure = completed.error
        assert failure is not None and result(completed).outcome == "cancelled"
        if released_before_patch:
            # 不是旧版本记录的修改：复核不通过仍按内部原因不公开处理（修改前的行为）。
            assert failure.code == "trusted_action_context_failed"
        else:
            assert failure.code == "workspace_patch_recorded_by_old_version"
            assert "0.10.0b40" in failure.message and "不能回滚" in failure.message
        assert target.read_bytes() == patched
