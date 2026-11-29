"""完整 Core 的原 CAS 耐久入口：内容地址不证明 Owner、归属、材料或批准。"""

from __future__ import annotations

import asyncio
import hashlib

import pytest

from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.domain.cancellation import TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.workspace.native_observation_io import UpstreamCheckpointError
from tests.product_config.git_delivery_plan_support import (
    canonical_bytes,
)


def _body(core):
    """独立计算完整预期字节，不调用被测编码器，不丢弃任何父引用。"""
    return canonical_bytes(core.model_dump(mode="json", exclude={"fingerprint"}, warnings="error"))


def _reject(operation, code, *values, **kwargs):
    with pytest.raises(KernelError) as caught:
        operation(*values, checkpoint=lambda: None, **kwargs)
    assert caught.value.code == code
    assert caught.value.__cause__ is None
    assert "新代码" not in str(caught.value)
    assert "native-sensitive" not in str(caught.value)
    return caught.value


def _save_raw(store, body):
    digest = hashlib.sha256(body).hexdigest()
    store.put_blob(digest, body)
    return digest


def _database(store):
    return tuple(store._db.iterdump()), store._db.total_changes


@pytest.mark.parametrize("mode", ["default", "explicit-original", "explicit-caller"])
@pytest.mark.parametrize("entry", ["new-put", "existing-put", "blob"])
@pytest.mark.parametrize(
    "failure",
    [
        TurnCancelled(),
        asyncio.CancelledError(),
        OSError("native-sensitive"),
        KernelError("time_budget_exceeded", "原绝对期限终止"),
    ],
)
def test_original_cas_default_raw_and_explicit_typed_control_at_every_checkpoint(
    tmp_path, mode, entry, failure
):
    """默认入口原异常不变；显式模式只将实际原/调用方检查点包为单个标记。"""
    count, fail_at = 0, None
    order = []
    source = "caller" if mode == "explicit-caller" else "original"

    def tick(kind):
        nonlocal count
        order.append(kind)
        if source == kind:
            count += 1
            if count == fail_at:
                raise failure

    def original():
        tick("original")

    def caller():
        tick("caller")

    body = b"per-operation-durable-core-control"
    digest = hashlib.sha256(body).hexdigest()
    with SQLiteWorkspaceTransactionStore(tmp_path / "state", checkpoint=original) as store:
        kwargs = {} if mode == "default" else {"checkpoint": caller}
        store.put_blob(digest, body, **kwargs)
        blob = store._blobs / digest
        backup = blob.with_name(blob.name + ".known-good")
        if entry == "new-put":
            blob.rename(backup)
        count, order = 0, []
        if entry == "blob":
            store.blob(digest, **kwargs)
        else:
            store.put_blob(digest, body, **kwargs)
        total = count
        assert total >= 2
        assert order == (
            ["original"] * total if mode == "default" else ["original", "caller"] * total
        )
        if entry == "new-put":
            blob.unlink()
            backup.rename(blob)
        for at in range(1, total + 1):
            if entry == "new-put":
                blob.rename(backup)
            count, fail_at = 0, at
            try:
                with pytest.raises(
                    type(failure) if mode == "default" else UpstreamCheckpointError
                ) as caught:
                    if entry == "blob":
                        store.blob(digest, **kwargs)
                    else:
                        store.put_blob(digest, body, **kwargs)
                assert (caught.value if mode == "default" else caught.value.error) is failure
                assert count == at and store._checkpoint is original
            finally:
                fail_at = None
                if entry == "new-put":
                    if blob.exists():
                        assert blob.read_bytes() == body
                        blob.unlink()
                    backup.rename(blob)
            assert not tuple(store._blobs.glob(".*.tmp"))
