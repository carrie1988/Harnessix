from __future__ import annotations

import os
import stat
from pathlib import Path
from uuid import uuid4

import pytest

from harnessix.domain.errors import KernelError
from harnessix.product_config.codec import load_product_config
from harnessix.product_config.contracts import ProductConfigSnapshot, ProductConfigV2
from harnessix.product_config.store import SQLiteProductConfigStore
from tests.product_config.conftest import write_config


def test_store_activation_cas_hash_chains_and_corruption(
    tmp_path: Path, config: ProductConfigV2
) -> None:
    path = write_config(tmp_path / "config.json", config)
    snapshot = load_product_config(path)
    assert isinstance(snapshot, ProductConfigSnapshot)
    with SQLiteProductConfigStore(tmp_path / "state" / "config.db") as store:
        store.save_snapshot(snapshot)
        event = store.activate(snapshot, "primary", expected_active_sha256=None)
        assert event is not None and event.operation == "activated"
        assert store.activate(snapshot, "primary", expected_active_sha256=None) is None
        assert store.active() == (snapshot.config_sha256, "primary")
        assert [item.operation for item in store.config_events()] == ["loaded", "activated"]
        # 当前版本不写`migrated`事件；收据摘要字段只为保持审计事件格式与摘要不变而保留。
        assert all(item.migration_receipt_sha256 is None for item in store.config_events())
        with pytest.raises(KernelError) as error:
            store.activate(snapshot, "backup", expected_active_sha256="0" * 64)
        assert error.value.code == "product_config_conflict"
        changed = store.activate(
            snapshot,
            "backup",
            expected_active_sha256=snapshot.config_sha256,
            expected_active_profile="primary",
        )
        assert changed is not None
        assert changed.previous_active_sha256 == snapshot.config_sha256
        assert changed.previous_active_profile == "primary"
        with pytest.raises(KernelError) as error:
            store.activate(
                snapshot,
                "primary",
                expected_active_sha256=snapshot.config_sha256,
                expected_active_profile="primary",
            )
        assert error.value.code == "product_config_conflict"
        store._db.execute(
            "UPDATE product_config_events SET digest = ? WHERE sequence = 1", ("0" * 64,)
        )
        with pytest.raises(KernelError) as error:
            store.config_events()
        assert error.value.code == "product_config_store_corrupt"
        before = store._db.execute("SELECT COUNT(*) FROM product_config_events").fetchone()
        with pytest.raises(KernelError) as error:
            store.activate(
                snapshot,
                "primary",
                expected_active_sha256=snapshot.config_sha256,
                expected_active_profile="backup",
            )
        assert error.value.code == "product_config_store_corrupt"
        after = store._db.execute("SELECT COUNT(*) FROM product_config_events").fetchone()
        assert before == after
        with pytest.raises(KernelError) as error:
            store.record_fallback(
                config_sha256=snapshot.config_sha256,
                thread_id=uuid4(),
                turn_id=uuid4(),
                step=1,
                from_profile="primary",
                from_provider="primary",
                to_profile="backup",
                to_provider="backup",
                failure_code="transport",
            )
        assert error.value.code == "product_config_store_corrupt"


def test_active_profile_and_fallback_graph_corruption_fail_closed(
    tmp_path: Path, config: ProductConfigV2
) -> None:
    snapshot = load_product_config(write_config(tmp_path / "config.json", config))
    assert isinstance(snapshot, ProductConfigSnapshot)
    with SQLiteProductConfigStore(tmp_path / "active.db") as store:
        store.save_snapshot(snapshot)
        store.activate(snapshot, "primary", expected_active_sha256=None)
        store._db.execute(
            "UPDATE product_config_active SET profile_id = 'missing' WHERE singleton = 1"
        )
        with pytest.raises(KernelError) as error:
            store.active()
        assert error.value.code == "product_config_store_corrupt"

    with SQLiteProductConfigStore(tmp_path / "fallback-graph.db") as store:
        store.save_snapshot(snapshot)
        with pytest.raises(KernelError) as error:
            store.record_fallback(
                config_sha256=snapshot.config_sha256,
                thread_id=uuid4(),
                turn_id=uuid4(),
                step=1,
                from_profile="backup",
                from_provider="backup",
                to_profile="primary",
                to_provider="primary",
                failure_code="transport",
            )
        assert error.value.code == "product_config_fallback_invalid"
        assert store.fallback_events() == ()


def test_store_rejects_shared_parent_and_linked_database(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX所有者、权限与硬链接语义")
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    with pytest.raises(KernelError) as error:
        SQLiteProductConfigStore(shared / "config.db")
    assert error.value.code == "product_config_store_permissions"
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755

    private = tmp_path / "private"
    with SQLiteProductConfigStore(private / "config.db"):
        pass
    linked = private / "linked.db"
    os.link(private / "config.db", linked)
    with pytest.raises(KernelError) as error:
        SQLiteProductConfigStore(private / "config.db")
    assert error.value.code == "product_config_store_permissions"


def test_fallback_audit_chain_detects_payload_and_head_corruption(
    tmp_path: Path, config: ProductConfigV2
) -> None:
    snapshot = load_product_config(write_config(tmp_path / "config.json", config))
    assert isinstance(snapshot, ProductConfigSnapshot)
    with SQLiteProductConfigStore(tmp_path / "fallback.db") as store:
        store.save_snapshot(snapshot)
        decision = store.record_fallback(
            config_sha256=snapshot.config_sha256,
            thread_id=uuid4(),
            turn_id=uuid4(),
            step=1,
            from_profile="primary",
            from_provider="primary",
            to_profile="backup",
            to_provider="backup",
            failure_code="rate_limit",
        )
        assert store.fallback_events() == (decision,)
        store._db.execute(
            "UPDATE provider_fallback_head SET digest = ? WHERE singleton = 1",
            ("0" * 64,),
        )
        with pytest.raises(KernelError) as error:
            store.fallback_events()
        assert error.value.code == "product_config_store_corrupt"
        before = store._db.execute("SELECT COUNT(*) FROM provider_fallback_events").fetchone()
        with pytest.raises(KernelError) as error:
            store.record_fallback(
                config_sha256=snapshot.config_sha256,
                thread_id=uuid4(),
                turn_id=uuid4(),
                step=2,
                from_profile="primary",
                from_provider="primary",
                to_profile="backup",
                to_provider="backup",
                failure_code="transport",
            )
        assert error.value.code == "product_config_store_corrupt"
        after = store._db.execute("SELECT COUNT(*) FROM provider_fallback_events").fetchone()
        assert before == after
