"""以SQLite不可变保存Sandbox Profile，并拒绝同名不同内容的重复注册。"""

from __future__ import annotations

from pathlib import Path

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.sandbox.contracts import ContainerSandboxProfile
from harnessix.sqlite_database import (
    ensure_schema_version,
    open_private_database,
    prepare_private_parent,
)

_SCHEMA_VERSION = "1"


class SQLiteSandboxProfileStore:
    """按内容摘要持久化不可变Sandbox Profile，不存储Secret或宿主路径。"""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._closed = False
        prepare_private_parent(self._path)
        # 本库没有外键；保持原有的连接设置。
        self._db = open_private_database(self._path, foreign_keys=False)
        try:
            self._initialize()
        except BaseException:
            self._db.close()
            self._closed = True
            raise

    def _initialize(self) -> None:
        ensure_schema_version(
            self._db,
            metadata_table="sandbox_store_metadata",
            current=_SCHEMA_VERSION,
            mismatch=KernelError("sandbox_store_version", "Sandbox Profile存储版本不受支持"),
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS sandbox_profiles ("
            "digest TEXT PRIMARY KEY, payload TEXT NOT NULL) STRICT"
        )

    def save(self, profile: ContainerSandboxProfile) -> None:
        checked = self._validate(profile)
        payload = checked.model_dump_json(warnings="error")
        try:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT payload FROM sandbox_profiles WHERE digest = ?", (checked.digest,)
            ).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO sandbox_profiles VALUES (?, ?)", (checked.digest, payload)
                )
            elif row[0] != payload:
                raise KernelError("sandbox_profile_conflict", "Sandbox摘要已经绑定其他内容")
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def load(self, digest: str) -> ContainerSandboxProfile:
        row = self._db.execute(
            "SELECT payload FROM sandbox_profiles WHERE digest = ?", (digest,)
        ).fetchone()
        if row is None:
            raise KernelError("sandbox_profile_not_found", "Sandbox Profile不存在")
        try:
            return ContainerSandboxProfile.model_validate_json(row[0])
        except (ValidationError, ValueError, TypeError):
            raise KernelError("sandbox_store_corrupt", "Sandbox Profile存储记录损坏") from None

    @staticmethod
    def _validate(profile: ContainerSandboxProfile) -> ContainerSandboxProfile:
        try:
            return ContainerSandboxProfile.model_validate_json(
                profile.model_dump_json(warnings="error")
            )
        except (ValidationError, ValueError, TypeError):
            raise KernelError("sandbox_profile_invalid", "Sandbox Profile不符合契约") from None

    def close(self) -> None:
        if not self._closed:
            self._db.close()
            self._closed = True

    def __enter__(self) -> SQLiteSandboxProfileStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
