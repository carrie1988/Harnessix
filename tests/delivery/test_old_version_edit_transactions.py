"""0.10.0b40及更早版本记录的edit事务（ADR 0200）：当前语义复核不通过时，加载、执行与对账都给出
“旧版本记录”的明确结论，而不是笼统的前置条件失败。

这里模拟读取兼容（ADR 0141之前语义的复核）删除之后的情形：事务按旧语义（只逐字节匹配、new_text原样
写入）记录，复核时只按当前语义重新应用编辑。读取兼容仍在时，同样的事务照常通过（见
`tests/delivery/test_trusted_action_patch.py`）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from harnessix.domain.errors import KernelError
from harnessix.patches.contracts import ExactEdit
from harnessix.patches.planner import apply_exact_edits
from tests.delivery.test_trusted_action_patch import CRLF_SOURCE, _crlf_edit, _planned_action

# 晚于全部测试事务的创建时间：把它设为当前语义的发布时间，测试事务就成了“旧版本记录的事务”。
_LATER_RELEASE = datetime(2100, 1, 1, tzinfo=UTC)


def _old_semantics(before: bytes, edits: tuple[ExactEdit, ...], *_: object, **__: object) -> bytes:
    """ADR 0141之前的edit语义：只逐字节匹配，new_text原样写入。"""
    [edit] = edits
    return before.replace(edit.old_text.encode(), edit.new_text.encode())


def _current_semantics_only(
    before: bytes, edits: tuple[ExactEdit, ...], operation: object, **options: object
) -> bytes:
    """读取兼容删除后的复核：忽略记录的后像摘要，只按当前语义重新应用编辑。"""
    options.pop("recorded_sha256", None)
    return apply_exact_edits(before, edits, operation, **options)  # type: ignore[arg-type]


def _recorded_by_old_version(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    proposal = _crlf_edit(root, "    a = 1", "    a = 1\n    z = 0")
    with monkeypatch.context() as earlier_release:
        earlier_release.setattr(
            "harnessix.delivery.trusted_action.apply_exact_edits", _old_semantics
        )
        planned = _planned_action(root, tmp_path, proposal)
    monkeypatch.setattr(
        "harnessix.delivery.trusted_action.apply_exact_edits", _current_semantics_only
    )
    return proposal, planned


async def test_old_version_edit_is_named_on_load_execute_and_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    proposal, planned = _recorded_by_old_version(root, tmp_path, monkeypatch)
    router, executor, planner, plans, audit, transactions, leases, route = planned
    monkeypatch.setattr(
        "harnessix.delivery.trusted_action.EDIT_NEWLINE_SEMANTICS_RELEASED_AT", _LATER_RELEASE
    )
    try:
        with pytest.raises(KernelError) as loaded:
            planner.load(route.plan, proposal)
        assert loaded.value.code == "workspace_patch_recorded_by_old_version"
        assert "0.10.0b40" in loaded.value.message and "不能回滚" in loaded.value.message

        reconciled = await executor.reconcile(route.plan, proposal)
        assert (reconciled.kind, reconciled.error_code) == (
            "manual_intervention",
            "workspace_patch_recorded_by_old_version",
        )

        outcome = await router.execute(route.plan.execution.plan_id)
        assert (outcome.kind, outcome.error_code) == (
            "failed",
            "workspace_patch_recorded_by_old_version",
        )
        assert (root / "app.py").read_bytes() == CRLF_SOURCE.encode()
    finally:
        for store in (transactions, leases, plans, audit):
            store.close()


def test_a_transaction_created_after_the_release_keeps_the_ordinary_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 发布时间之后创建的事务按当前语义记录；复核不通过说明记录与参数不符，仍是原来的前置条件失败。
    root = tmp_path / "workspace"
    proposal, planned = _recorded_by_old_version(root, tmp_path, monkeypatch)
    _, _, planner, plans, audit, transactions, leases, route = planned
    try:
        with pytest.raises(KernelError) as loaded:
            planner.load(route.plan, proposal)
        assert loaded.value.code == "workspace_patch_precondition_failed"
    finally:
        for store in (transactions, leases, plans, audit):
            store.close()
