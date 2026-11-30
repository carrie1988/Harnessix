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

# 写入新库的存储版本；库里记录的是其他版本时拒绝打开。
_SCHEMA_VERSION = "1"


class SQLiteSandboxProfileStore:
    """按内容摘要持久化不可变Sandbox Profile，不存储Secret或宿主路径。

    一个实例持有一条同步SQLite连接，只能在创建它的线程里使用；用完由创建方`close`，
    也可以当作上下文管理器。记录一经写入不再修改或删除。
    """

    def __init__(self, path: str | Path) -> None:
        """打开（必要时创建）Profile库，并核对存储版本。

        Args:
            path: 数据库文件路径；父目录不存在时创建。POSIX上目录收为0700、文件收为0600。

        Raises:
            KernelError: `sandbox_store_version`，库的存储版本不受本程序支持。
            sqlite3.Error: 数据库无法打开或初始化；此时连接已关闭。
        """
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
        """核对存储版本并建表。

        新库写入版本`_SCHEMA_VERSION`；库里记录的是其他版本时拒绝。表`sandbox_profiles`
        以摘要为主键，`payload`是Profile的JSON文本。

        Raises:
            KernelError: `sandbox_store_version`，库的存储版本不受支持。
            sqlite3.Error: 建表失败。
        """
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
        """保存一份Profile；同一摘要下已存有相同内容时什么也不做，可以重复调用。

        入库前把Profile序列化后重新校验一遍，绕过校验构造出来的实例不能入库。
        写入在一个`BEGIN IMMEDIATE`事务里完成，出错时回滚。

        Args:
            profile: 要保存的Profile。

        Raises:
            KernelError: `sandbox_profile_invalid`（Profile不符合合同）；
                `sandbox_profile_conflict`（该摘要下已存有不同的内容）。
            sqlite3.Error: 数据库写入失败。
        """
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
        """按摘要读出一份Profile；读出的记录要重新通过合同校验。

        Args:
            digest: Profile摘要。

        Returns:
            通过合同校验（含摘要自校验）的Profile。

        Raises:
            KernelError: `sandbox_profile_not_found`（没有该摘要的记录）；
                `sandbox_store_corrupt`（库里的记录已不符合合同）。
        """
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
        """把Profile序列化后重新构造一次，使跳过校验得到的实例在这里被拒绝。

        Args:
            profile: 待校验的Profile（可能由`model_construct`构造）。

        Returns:
            重新构造并通过校验的Profile。

        Raises:
            KernelError: `sandbox_profile_invalid`，不符合合同。
        """
        try:
            return ContainerSandboxProfile.model_validate_json(
                profile.model_dump_json(warnings="error")
            )
        except (ValidationError, ValueError, TypeError):
            raise KernelError("sandbox_profile_invalid", "Sandbox Profile不符合契约") from None

    def close(self) -> None:
        """关闭数据库连接；可以重复调用。"""
        if not self._closed:
            self._db.close()
            self._closed = True

    def __enter__(self) -> SQLiteSandboxProfileStore:
        """进入上下文，返回本对象。

        Returns:
            本对象。
        """
        return self

    def __exit__(self, *_: object) -> None:
        """退出上下文时关闭连接；不吞掉块内抛出的异常。

        Args:
            *_: 上下文管理协议传入的异常类型、异常与回溯，不使用。
        """
        self.close()
