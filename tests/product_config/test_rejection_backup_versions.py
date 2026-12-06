"""备份只接受当前格式（ADR 0200）：完整的32个迁移、v22事件与投影；旧迁移集合与旧记录以旧数据拒绝。

0.10.0b64及以前，备份还接受冻结的v30/v31迁移集合与v20记录，并能原样恢复后再由正式初始化升级。
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from contextlib import closing
from importlib.resources import files

import pytest

from harnessix.domain.errors import KernelError
from harnessix.models.scripted import ScriptedProvider
from harnessix.product_runtime import server as product
from harnessix.product_runtime.provider_bundle import build_provider_bundle
from harnessix.product_state.state_backup.files import PrivateStateTree
from harnessix.product_state.state_backup.operations import (
    backup_product_state,
)
from harnessix.product_state.state_backup.validation import (
    _SESSION_MIGRATION_CHECKSUMS,
    _session_schema,
    original_key,
)
from tests.product_config.conftest import write_config
from tests.session.test_authenticated_history import binding, business_rows
from tests.session.test_rejection_publication_versions import original_v20_store, raises_code


def resource_checksums():
    return {
        int(resource.name.split("_", 1)[0]): hashlib.sha256(resource.read_bytes()).hexdigest()
        for resource in files("harnessix.session.migrations").iterdir()
        if resource.name.endswith(".sql")
    }


def schema_fixture(database, version):
    database.execute("PRAGMA application_id=1213748043")
    database.execute("CREATE TABLE agent_migrations(version INTEGER PRIMARY KEY,checksum TEXT)")
    database.execute("CREATE TABLE agent_threads(projection_version INTEGER)")
    database.execute("CREATE TABLE agent_events(event_json TEXT)")
    checksums = resource_checksums()
    database.executemany(
        "INSERT INTO agent_migrations VALUES (?,?)",
        [(index, checksums.get(index, "0" * 64)) for index in range(1, version + 1)],
    )


def test_resource_checksums_equal_frozen_complete_v32_contract():
    assert resource_checksums() == dict(enumerate(_SESSION_MIGRATION_CHECKSUMS, 1))
    assert len(_SESSION_MIGRATION_CHECKSUMS) == 32
    for name in ("0031_unknown_tool_rejection.sql", "0032_tool_result_working_set.sql"):
        sql = files("harnessix.session.migrations").joinpath(name).read_text(encoding="utf-8")
        body = "\n".join(line for line in sql.splitlines() if not line.startswith("--"))
        assert body.strip() == "SELECT 1;"


@pytest.mark.parametrize("version", range(34))
def test_backup_only_accepts_the_complete_current_set_not_any_prefix(version):
    # 旧前缀（含此前接受的30、31个）在核对Schema之前已由旧数据检查以专门的错误码拒绝；
    # 走到Schema核对时只有完整的32个才通过。
    with closing(sqlite3.connect(":memory:")) as database:
        schema_fixture(database, version)
        if version == 32:
            _session_schema(database)
        else:
            with raises_code("product_backup_state_invalid"):
                _session_schema(database)


@pytest.mark.parametrize(
    ("version", "changed"),
    [(version, changed) for version in (30, 31, 32) for changed in range(1, version + 1)],
)
def test_every_applied_checksum_is_frozen(version, changed):
    with closing(sqlite3.connect(":memory:")) as database:
        schema_fixture(database, version)
        database.execute(
            "UPDATE agent_migrations SET checksum=? WHERE version=?", ("f" * 64, changed)
        )
        with raises_code("product_backup_state_invalid"):
            _session_schema(database)


@pytest.mark.parametrize("version", [30, 31, 32])
@pytest.mark.parametrize("missing", [1, 15, 30])
@pytest.mark.parametrize("replace", [False, True])
def test_gap_or_unknown_version_rejects_even_with_supported_row_count(version, missing, replace):
    with closing(sqlite3.connect(":memory:")) as database:
        schema_fixture(database, version)
        database.execute("DELETE FROM agent_migrations WHERE version=?", (missing,))
        if replace:
            database.execute("INSERT INTO agent_migrations VALUES (33,?)", ("0" * 64,))
        with raises_code("product_backup_state_invalid"):
            _session_schema(database)


@pytest.mark.parametrize("version", [30, 31, 32])
@pytest.mark.parametrize("application_id", [0, 42])
def test_backup_database_identity_is_not_relaxed(version, application_id):
    with closing(sqlite3.connect(":memory:")) as database:
        schema_fixture(database, version)
        database.execute(f"PRAGMA application_id={application_id}")
        with raises_code("product_backup_state_invalid"):
            _session_schema(database)


@pytest.mark.parametrize("version", [30, 31, 32])
def test_duplicate_migration_rows_cannot_be_collapsed_into_supported_collection(version):
    with closing(sqlite3.connect(":memory:")) as database:
        schema_fixture(database, version)
        database.execute("ALTER TABLE agent_migrations RENAME TO original_migrations")
        database.execute("CREATE TABLE agent_migrations(version INTEGER,checksum TEXT)")
        database.execute("INSERT INTO agent_migrations SELECT * FROM original_migrations")
        database.execute(
            "INSERT INTO agent_migrations SELECT * FROM original_migrations WHERE version=1"
        )
        with raises_code("product_backup_state_invalid"):
            _session_schema(database)


@pytest.mark.parametrize("fact", ["event", "projection"])
@pytest.mark.parametrize(("migrations", "hidden"), [(30, 21), (30, 22), (31, 22)])
def test_old_backup_cannot_hide_newer_facts_without_minimum_reader_marker(fact, migrations, hidden):
    with closing(sqlite3.connect(":memory:")) as database:
        schema_fixture(database, migrations)
        if fact == "event":
            database.execute(
                "INSERT INTO agent_events VALUES (?)", (json.dumps({"schema_version": hidden}),)
            )
        else:
            database.execute("INSERT INTO agent_threads VALUES (?)", (hidden,))
        with raises_code("product_backup_state_invalid"):
            _session_schema(database)


@pytest.fixture
async def empty_product_state(tmp_path, config, monkeypatch):
    """正式默认装配创建完整Store，固定Provider从不接收模型请求。"""
    root, workspace = tmp_path / "state", tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("PRIMARY_API_KEY", "rejection-backup-primary-fixture")
    monkeypatch.setenv("BACKUP_API_KEY", "rejection-backup-secondary-fixture")

    async def build(snapshot, selection, secrets, *, audit):
        return await build_provider_bundle(
            snapshot, selection, secrets, audit=audit, factory=lambda *_: ScriptedProvider([])
        )

    async def idle(*_):
        pass

    monkeypatch.setattr(product, "build_provider_bundle", build)
    monkeypatch.setattr(product, "run_stdio", idle)
    await product.run_product_stdio(
        config_path=write_config(tmp_path / "config.json", config),
        profile_id=None,
        workspace=workspace,
        state_directory=root,
        input_stream=io.BytesIO(),
        output_stream=io.BytesIO(),
    )
    return root


@pytest.mark.parametrize("version", [30, 32])
async def test_backup_of_original_v30_or_v20_state_is_refused_as_old_data(
    empty_product_state, tmp_path, version
):
    # 30：只应用了前30个迁移的原v30库；32：迁移已补齐，但Thread的首个事件仍是v20。
    root = empty_product_state
    with PrivateStateTree(root) as tree, closing(original_key(tree)) as material:
        with binding(material.store_id, material.key_id, key=bytes(material.key)) as proof:
            store, _, _ = await original_v20_store(
                root / "sessions.db", proof, workspace=root.parent / "workspace"
            )
            if version == 32:
                # 较早的库不再原地升级（ADR 0200），这里直接补齐迁移记录，首个事件仍是v20。
                with closing(sqlite3.connect(store.path)) as database, database:
                    database.executemany(
                        "INSERT INTO agent_migrations VALUES (?,?)",
                        [(index, _SESSION_MIGRATION_CHECKSUMS[index - 1]) for index in (31, 32)],
                    )
            before = business_rows(store.path)
            destination = tmp_path / "backup"
            with pytest.raises(KernelError) as refused:
                await backup_product_state(root, destination)
            assert refused.value.code == "product_backup_state_version_unsupported"
            assert "sessions.db" in refused.value.message
            assert not (destination / "manifest.json").exists()
            assert business_rows(store.path) == before
