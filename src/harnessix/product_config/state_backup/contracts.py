"""完整产品备份的闭合布局与有限清单；摘要证明复制一致，信任来自根外本机回执。"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from harnessix.domain.models import ContractModel

# 一份备份的规模上限：受管文件数、总字节数、单个文件字节数、清单JSON的字节数。
MAX_STATE_FILES = 4096  # 受管文件数上限，单位是个
MAX_STATE_BYTES = 2 * 1024**3  # 全部受管文件合计字节数上限：2 GiB
MAX_STATE_FILE_BYTES = 256 * 1024**2  # 单个受管文件字节数上限：256 MiB
MAX_BACKUP_MANIFEST_BYTES = 1024**2  # `manifest.json`字节数上限：1 MiB
# 只读核验时的上限：每张表的行数，以及每个载荷列的合计字节数。
MAX_STATE_ROWS = 100_000  # 每张表的行数上限，单位是行
MAX_STATE_PAYLOAD_BYTES = 64 * 1024**2  # 每个载荷列的合计字节数上限：64 MiB

# 完整状态必须具备的数据库（相对状态目录的路径）；缺任何一个都不能备份。
DATABASES = (
    "action-audit.db",
    "execution-plans.db",
    "product-config.db",
    "sessions.db",
    "workspace-leases.db",
    "workspace-transactions/transactions.db",
)
# 进程租约库可以不存在；清单里有process类文件时它必须存在。
PROCESS_DATABASE = "process-owner/process-leases.db"
# Session签名密钥文件，随状态一起备份。
KEY_FILE = "session-auth/key.v1"
# 小写十六进制的SHA-256。
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", strict=True)]


def state_file_kind(path: str) -> Literal["database", "key", "blob", "process"]:
    """路径属于受管事实的闭合集合；不接受绝对路径、别名、任意扩展或执行程序。

    Args:
        path: 相对状态目录的POSIX路径。

    Returns:
        文件的类别。

    Raises:
        ValueError: 路径写法不规范，或不属于任何受管类别。
    """
    if str(PurePosixPath(path)) != path or path.startswith("/") or "\\" in path:
        raise ValueError("备份路径不规范")
    if path in (*DATABASES, PROCESS_DATABASE):
        return "database"
    if path == KEY_FILE:
        return "key"
    if re.fullmatch(r"workspace-transactions/blobs/[0-9a-f]{64}", path):
        return "blob"
    match = re.fullmatch(
        r"process-owner/runs/([0-9a-f-]{36})/(receipt\.json|stdout\.bin|stderr\.bin)", path
    )
    if match and str(UUID(match[1])) == match[1]:
        return "process"
    raise ValueError("备份包含未受管事实")


def ephemeral_state_file(path: str) -> bool:
    """判断状态目录里的`path`是否是不备份、可以在列举途中消失的生命周期文件。

    受管数据库的`-wal`、`-shm`、`-journal`文件由SQLite Backup消费，不单独复制；四个锁文件
    （`session-auth/.lock`、`product-action-runtime.lock`与两个`*.runtime.lock`）是OS锁与初始化锁，
    不是可恢复的业务所有权。

    Args:
        path: 相对状态目录的POSIX路径。

    Returns:
        属于上述生命周期文件时为真。
    """
    return path in {
        "session-auth/.lock",
        "product-action-runtime.lock",
        "sessions.db.runtime.lock",
        "action-audit.db.runtime.lock",
    } or any(
        path == database + suffix
        for database in (*DATABASES, PROCESS_DATABASE)
        for suffix in ("-wal", "-shm", "-journal")
    )


def state_directory_allowed(path: str) -> bool:
    """判断`path`是否是状态目录里允许出现的子目录：固定的几个容器目录，或某次进程运行的目录。

    Args:
        path: 相对状态目录的POSIX路径。

    Returns:
        是`session-auth`、`workspace-transactions`、`workspace-transactions/blobs`、`process-owner`、
        `process-owner/runs`之一，或是`process-owner/runs/<规范小写UUID>`时为真。
    """
    if path in {
        "session-auth",
        "workspace-transactions",
        "workspace-transactions/blobs",
        "process-owner",
        "process-owner/runs",
    }:
        return True
    match = re.fullmatch(r"process-owner/runs/([0-9a-f-]{36})", path)
    return bool(match and str(UUID(match[1])) == match[1])


# 清单里的一个受管文件：相对状态目录的POSIX路径、类别、字节数与SHA-256。
# 校验器保证类别就是该路径所属的类别，不属于受管集合的路径进不了清单。
class ProductStateFile(ContractModel):
    path: str = Field(min_length=1, max_length=160)  # 相对状态目录的POSIX路径，1 到 160 个字符
    # 文件类别（`state_file_kind`）：`database`数据库，`key`Session密钥文件，`blob`工作区事务
    # 的内容块，`process`某次进程运行的回执或输出。
    kind: Literal["database", "key", "blob", "process"]
    size_bytes: int = Field(ge=0, le=MAX_STATE_FILE_BYTES)  # 文件字节数
    sha256: Digest  # 文件内容的SHA-256，小写十六进制

    @model_validator(mode="after")
    def valid_path(self) -> Self:
        """`kind`必须等于`state_file_kind(path)`；路径不属于受管集合时同样失败。"""
        if state_file_kind(self.path) != self.kind:
            raise ValueError("备份路径与类别不匹配")
        return self


# 备份目录里的manifest.json：一次备份的身份、创建时间、平台、Session密钥身份和全部受管文件。
# 由备份写入，验真与恢复读取。清单自身不构成信任：可信与否取决于状态目录之外的锚点里
# 是否有一份摘要与清单原字节相符的回执（ProductStateBackupReceipt）。
# 校验器保证：文件按路径升序且不重复，必备数据库与密钥文件齐全，总容量不超限，
# 带进程文件时进程租约库也在。
class ProductStateBackupManifest(ContractModel):
    # 合同版本标识，固定为`harnessix.product-state-backup/v1`。
    spec_version: Literal["harnessix.product-state-backup/v1"] = "harnessix.product-state-backup/v1"
    backup_id: UUID  # 本次备份的随机标识；回执文件名是`backup-<backup_id>.json`
    created_at: AwareDatetime  # 创建备份的时间（带时区）
    # 创建备份的平台（`os.name`）：`posix`或`nt`；验真时平台不同即拒绝
    # （`product_backup_platform_mismatch`）。
    platform: Literal["posix", "nt"]
    store_id: UUID  # Session密钥文件记录的逻辑Store身份
    key_id: UUID  # Session密钥文件记录的密钥标识
    # 全部受管文件，按路径升序且不重复；至少 7 项（6 个必备数据库加密钥文件）。
    files: tuple[ProductStateFile, ...] = Field(min_length=7, max_length=MAX_STATE_FILES)

    @model_validator(mode="after")
    def complete_layout(self) -> Self:
        """核对清单的布局完整：有序无重复、必备文件齐全、总容量与进程文件的约束成立。"""
        paths = [entry.path for entry in self.files]
        if paths != sorted(set(paths)) or not set((*DATABASES, KEY_FILE)) <= set(paths):
            raise ValueError("备份清单缺失、重复或顺序无效")
        if sum(entry.size_bytes for entry in self.files) > MAX_STATE_BYTES:
            raise ValueError("备份总容量超限")
        if any(entry.kind == "process" for entry in self.files) and PROCESS_DATABASE not in paths:
            raise ValueError("Process事实缺少原Lease库")
        return self


class ProductStateBackupReceipt(ContractModel):
    """只能从原Root的外部私有锚点读取，不能由不可信备份自身提供。"""

    # 合同版本标识，固定为`harnessix.product-state-backup-receipt/v1`。
    spec_version: Literal["harnessix.product-state-backup-receipt/v1"] = (
        "harnessix.product-state-backup-receipt/v1"
    )
    backup_id: UUID  # 对应备份的`backup_id`
    manifest_sha256: Digest  # 对应备份`manifest.json`原字节的SHA-256
    store_id: UUID  # 备份时Session密钥文件记录的逻辑Store身份
    key_id: UUID  # 备份时Session密钥文件记录的密钥标识
