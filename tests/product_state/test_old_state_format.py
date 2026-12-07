"""旧数据预检（ADR 0200）：每条规则的旧格式被只读识别并以明确错误拒绝，当前格式通过，
文件逐字节不变。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

from harnessix.domain.errors import KernelError
from harnessix.models.scripted import ScriptedProvider
from harnessix.product_config.codec import decode_product_config_bytes
from harnessix.product_config.contracts import ProductConfigV2
from harnessix.product_runtime import server as product
from harnessix.product_runtime.preflight.runner import (
    ProductPreflightRequest,
    run_product_preflight,
)
from harnessix.product_runtime.provider_bundle import build_provider_bundle
from harnessix.product_state.state_backup.operations import backup_product_state
from harnessix.product_state.state_format.inspection import (
    find_old_state_format,
    require_current_state_format,
)
from tests.product_config.conftest import write_config

_ENVIRONMENT = {"PRIMARY_API_KEY": "old-state-primary", "BACKUP_API_KEY": "old-state-backup"}


@pytest.fixture
async def product_state(tmp_path: Path, config: ProductConfigV2, monkeypatch: pytest.MonkeyPatch):
    """用正式产品装配建出一个当前格式的完整状态目录；Provider与stdio都是替身。"""
    for name, value in _ENVIRONMENT.items():
        monkeypatch.setenv(name, value)

    async def build(snapshot, selection, secrets, *, audit):
        return await build_provider_bundle(
            snapshot, selection, secrets, audit=audit, factory=lambda *_: ScriptedProvider([])
        )

    async def idle(*_):
        pass

    monkeypatch.setattr(product, "build_provider_bundle", build)
    monkeypatch.setattr(product, "run_stdio", idle)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = write_config(tmp_path / "config.json", config)

    async def serve(root: Path) -> None:
        await product.run_product_stdio(
            config_path=config_path,
            profile_id=None,
            workspace=workspace,
            state_directory=root,
            input_stream=io.BytesIO(),
            output_stream=io.BytesIO(),
        )

    root = tmp_path / "state" / "runtime"
    await serve(root)
    return root, serve


def tree_digest(root: Path) -> dict[str, str]:
    """状态目录下每个文件的SHA-256；新增或删除任何文件（含SQLite的辅助文件）都会改变结果。"""
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def write(path: Path, *statements: tuple[str, tuple[object, ...]]) -> None:
    """用普通读写连接改写测试夹具，正常关闭后SQLite合并并删除WAL辅助文件。"""
    with closing(sqlite3.connect(path)) as database, database:
        for sql, parameters in statements:
            database.execute(sql, parameters)


def _thread_row(thread_id: str, projection_version: int = 22) -> tuple[str, tuple[object, ...]]:
    return (
        "INSERT INTO agent_threads VALUES (?,1,'{}',?,?)",
        (thread_id, "0" * 64, projection_version),
    )


def migration_subset(root: Path) -> None:
    write(root / "sessions.db", ("DELETE FROM agent_migrations WHERE version > 30", ()))


def migration_changed(root: Path) -> None:
    write(
        root / "sessions.db",
        ("UPDATE agent_migrations SET checksum = ? WHERE version = 5", ("f" * 64,)),
    )


def old_projection_seal(root: Path) -> None:
    thread_id = str(uuid4())
    seal = json.dumps({"thread_id": thread_id, "projection_version": 21}).encode()
    write(
        root / "sessions.db",
        _thread_row(thread_id, 21),
        ("INSERT INTO agent_projection_publications VALUES (?,?)", (thread_id, seal)),
    )


def projection_seal_without_version(root: Path) -> None:
    thread_id = str(uuid4())
    seal = json.dumps({"thread_id": thread_id, "sequence": 1}).encode()
    write(
        root / "sessions.db",
        _thread_row(thread_id, 20),
        ("INSERT INTO agent_projection_publications VALUES (?,?)", (thread_id, seal)),
    )


def old_first_event(root: Path) -> None:
    thread_id = str(uuid4())
    event = json.dumps({"schema_version": 21, "thread_id": thread_id, "sequence": 1})
    write(
        root / "sessions.db",
        _thread_row(thread_id),
        ("INSERT INTO agent_events VALUES (?,1,?,?)", (thread_id, str(uuid4()), event)),
    )


def historical_artifact(root: Path) -> None:
    thread_id = str(uuid4())
    write(
        root / "sessions.db",
        _thread_row(thread_id),
        (
            "INSERT INTO agent_artifacts (artifact_id, thread_id, turn_id, call_id, "
            "workspace_scope, manifest_json, size_bytes, expires_at, state, body, purpose) "
            "VALUES (?,?,?,?,?,'{}',0,'2026-01-01T00:00:00Z','expired',NULL,'process_output')",
            (str(uuid4()), thread_id, str(uuid4()), str(uuid4()), "a" * 64),
        ),
    )


def action_audit_v1(root: Path) -> None:
    write(
        root / "action-audit.db",
        ("UPDATE action_audit_metadata SET value = '1' WHERE key = 'schema_version'", ()),
    )


def execution_plan_v1(root: Path) -> None:
    payload = json.dumps({"spec_version": "harnessix.execution-plan/v1"})
    write(
        root / "execution-plans.db",
        ("INSERT INTO execution_plans VALUES (?,'f','w','r',?)", (str(uuid4()), payload)),
    )


def _transactions(root: Path) -> Path:
    return root / "workspace-transactions" / "transactions.db"


def transactions_v1(root: Path) -> None:
    write(
        _transactions(root),
        ("UPDATE delivery_metadata SET value = '1' WHERE key = 'schema_version'", ()),
    )


def _transaction_row(payload: dict[str, str]) -> tuple[str, tuple[object, ...]]:
    return (
        "INSERT INTO workspace_transactions VALUES (?,?,'f','published',1,?)",
        (str(uuid4()), str(uuid4()), json.dumps(payload)),
    )


def inline_record_v1(root: Path) -> None:
    payload = {"spec_version": "harnessix.workspace-transaction-record/v1"}
    write(_transactions(root), _transaction_row(payload))


def stored_record_v2(root: Path) -> None:
    payload = {"spec_version": "harnessix.workspace-stored-record/v2"}
    write(_transactions(root), _transaction_row(payload))


def stored_record_v4_with_domain_v3_event(root: Path) -> None:
    current = {
        "spec_version": "harnessix.workspace-stored-record/v4",
        "domain_spec_version": "harnessix.workspace-transaction-record/v4",
    }
    insert, (transaction_id, *rest) = _transaction_row(current)
    old = {**current, "domain_spec_version": "harnessix.workspace-transaction-record/v3"}
    write(
        _transactions(root),
        (insert, (transaction_id, *rest)),
        (
            "INSERT INTO workspace_transaction_events VALUES (?,1,'prepared',?)",
            (transaction_id, json.dumps(old)),
        ),
    )


def process_leases_v1(root: Path) -> None:
    path = root / "process-owner" / "process-leases.db"
    path.parent.mkdir(exist_ok=True)
    write(
        path,
        ("CREATE TABLE process_store_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)", ()),
        ("INSERT INTO process_store_metadata VALUES ('schema_version', '1')", ()),
    )
    # 与产品一样只有本人可读写：停机备份先核对状态树的私有性，再按旧数据规则检查。
    path.parent.chmod(0o700)
    path.chmod(0o600)


# 每条旧格式规则一个夹具：改写函数与应当被点名的Store。
OLD_FORMATS: dict[str, tuple[Callable[[Path], None], str]] = {
    "migration_subset": (migration_subset, "sessions.db"),
    "migration_changed": (migration_changed, "sessions.db"),
    "old_projection_seal": (old_projection_seal, "sessions.db"),
    "projection_seal_without_version": (projection_seal_without_version, "sessions.db"),
    "old_first_event": (old_first_event, "sessions.db"),
    "historical_artifact": (historical_artifact, "sessions.db"),
    "action_audit_v1": (action_audit_v1, "action-audit.db"),
    "execution_plan_v1": (execution_plan_v1, "execution-plans.db"),
    "transactions_v1": (transactions_v1, "workspace-transactions/transactions.db"),
    "inline_record_v1": (inline_record_v1, "workspace-transactions/transactions.db"),
    "stored_record_v2": (stored_record_v2, "workspace-transactions/transactions.db"),
    "stored_record_v4_with_domain_v3_event": (
        stored_record_v4_with_domain_v3_event,
        "workspace-transactions/transactions.db",
    ),
    "process_leases_v1": (process_leases_v1, "process-owner/process-leases.db"),
}


async def test_current_state_passes_and_the_product_reopens_it(product_state) -> None:
    root, serve = product_state
    assert find_old_state_format(root) is None
    require_current_state_format(root)
    await serve(root)
    assert find_old_state_format(root) is None


def test_missing_state_directory_has_no_old_data(tmp_path: Path) -> None:
    assert find_old_state_format(tmp_path / "never-created") is None
    assert not (tmp_path / "never-created").exists()


@pytest.mark.parametrize("name", sorted(OLD_FORMATS))
async def test_old_format_is_refused_by_the_product_without_touching_any_file(
    product_state, name: str
) -> None:
    root, serve = product_state
    mutate, store = OLD_FORMATS[name]
    mutate(root)
    before = tree_digest(root)

    finding = find_old_state_format(root)
    assert finding is not None and finding.store == store
    assert tree_digest(root) == before

    with pytest.raises(KernelError) as refused:
        await serve(root)
    assert refused.value.code == "product_state_version_unsupported"
    message = refused.value.message
    assert store in message and "harnessix data export" in message
    assert "harnessix data delete" in message and "--state-directory" in message
    # 服务端把消息写到stderr的最后一行，客户端只采用一行、不超过 300 个字符的说明。
    assert "\n" not in message and len(message) <= 300
    assert tree_digest(root) == before


@pytest.mark.parametrize(
    ("database", "sql"),
    [
        ("sessions.db", "INSERT INTO agent_migrations VALUES (33, '" + "0" * 64 + "')"),
        ("action-audit.db", "UPDATE action_audit_metadata SET value = '9'"),
        ("workspace-transactions/transactions.db", "UPDATE delivery_metadata SET value = '9'"),
    ],
)
async def test_newer_versions_are_not_reported_as_old_data(
    product_state, database: str, sql: str
) -> None:
    root, _ = product_state
    write(root / database, (sql, ()))
    assert find_old_state_format(root) is None


async def test_unreadable_database_is_left_to_its_store(product_state) -> None:
    root, _ = product_state
    (root / "execution-plans.db").write_bytes(b"not a sqlite database")
    assert find_old_state_format(root) is None


def _preflight(tmp_path: Path, config_path: Path, store_directory: Path | None):
    workspace = tmp_path / "preflight-workspace"
    workspace.mkdir(exist_ok=True)
    request = ProductPreflightRequest(
        mode="doctor",
        config_path=config_path,
        action_config_path=None,
        profile_id=None,
        workspace=workspace,
        state_directory=tmp_path / "preflight-state",
        git_executable=None,
        require_tui=False,
        store_directory=store_directory,
    )
    report = run_product_preflight(
        request,
        dependency_finder=lambda name: object() if name in {"openai", "anthropic"} else None,
        environment=_ENVIRONMENT,
    )
    return report, {item.check_id: item for item in report.checks}


async def test_preflight_reports_old_state_as_a_blocking_check(product_state, tmp_path) -> None:
    root, _ = product_state
    config_path = tmp_path / "config.json"

    report, checks = _preflight(tmp_path, config_path, root)
    assert report.ready
    assert checks["product_state_format"].status == "passed"
    assert checks["product_state_format"].code == "product_state_format_current"

    migration_subset(root)
    before = tree_digest(root)
    report, checks = _preflight(tmp_path, config_path, root)
    check = checks["product_state_format"]
    assert not report.ready
    assert (check.status, check.requirement) == ("failed", "required")
    assert check.code == "product_state_version_unsupported"
    assert check.remediation_id == "export_and_delete_old_state"
    assert tree_digest(root) == before

    _, checks = _preflight(tmp_path, config_path, None)
    assert "product_state_format" not in checks


@pytest.mark.parametrize("name", sorted(OLD_FORMATS))
async def test_backup_of_old_state_has_its_own_error_and_leaves_state_unchanged(
    product_state, tmp_path, name: str
) -> None:
    # 停机备份用同一组规则（含Workspace事务记录的形状）在读取任何Store之前拒绝旧数据。
    root, _ = product_state
    mutate, store = OLD_FORMATS[name]
    mutate(root)
    before = tree_digest(root)
    with pytest.raises(KernelError) as refused:
        await backup_product_state(root, tmp_path / "backup")
    assert refused.value.code == "product_backup_state_version_unsupported"
    assert store in refused.value.message
    assert tree_digest(root) == before
    assert not (tmp_path / "backup").exists()


@pytest.mark.parametrize("version", ["harnessix.product-config/v1", "harnessix.product-config/v3"])
def test_config_of_another_version_is_unsupported_not_invalid(version: str) -> None:
    body = json.dumps({"spec_version": version}).encode()
    with pytest.raises(KernelError) as refused:
        decode_product_config_bytes(body)
    assert refused.value.code == "product_config_version_unsupported"
    assert "harnessix code configure" in refused.value.message


@pytest.mark.parametrize("version", [None, "other.config/v2", 2])
def test_config_without_a_product_version_stays_invalid(version: object) -> None:
    body = json.dumps({} if version is None else {"spec_version": version}).encode()
    with pytest.raises(KernelError) as refused:
        decode_product_config_bytes(body)
    assert refused.value.code == "product_config_invalid"


@pytest.mark.parametrize("version", ["harnessix.product-config/v1", "harnessix.product-config/v3"])
def test_preflight_advises_configure_for_another_config_version(
    tmp_path: Path, version: str
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"spec_version": version}))
    config_path.chmod(0o600)
    before = config_path.read_bytes()
    report, checks = _preflight(tmp_path, config_path, None)
    check = checks["product_config_contract"]
    assert not report.ready
    assert (check.code, check.remediation_id) == (
        "product_config_version_unsupported",
        "regenerate_config",
    )
    assert config_path.read_bytes() == before


async def test_copied_old_state_directory_is_refused_identically(product_state, tmp_path) -> None:
    """复制过来的旧数据同样被拒绝。

    Windows上复制得到的目录沿用新位置上级目录的权限，服务端先以权限不符拒绝（`product_state_invalid`）；
    用户入口的启动预检在此之前就说明它不是私有目录（`product_state_private`，见
    tests/product_runtime/test_preflight.py）。
    """
    root, serve = product_state
    copy = tmp_path / "copied" / "runtime"
    shutil.copytree(root, copy)
    action_audit_v1(copy)
    with pytest.raises(KernelError) as refused:
        await serve(copy)
    expected = "product_state_invalid" if os.name == "nt" else "product_state_version_unsupported"
    assert refused.value.code == expected
    assert find_old_state_format(root) is None
