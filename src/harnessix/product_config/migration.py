"""产品配置：以CAS、备份和原子替换迁移旧版配置。"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.file_lock import acquire_exclusive_file_lock
from harnessix.product_config.codec import (
    canonical_product_config_bytes,
    decode_product_config_bytes,
    read_product_config_bytes,
)
from harnessix.product_config.contracts import (
    ConfigMigrationReceipt,
    EnvironmentSecretSourceConfig,
    ProductConfigV1,
    ProductConfigV2,
    ProviderDefinition,
    SecretReference,
    build_migration_receipt,
)


def migrate_v1(config: ProductConfigV1) -> ProductConfigV2:
    """把v1配置换算成v2：每个API Key环境变量变成一份凭据引用加一条环境变量来源。

    凭据命名为`<provider_id>-api-key`、版本`env-v1`；多个Provider共用同一环境变量时共用第一个
    Provider生成的那份凭据。Profile原样保留。纯函数，不读写文件。

    Raises:
        pydantic.ValidationError: 结果不满足v2的图校验（例如回退候选的能力不满足要求）。
    """
    sources: list[EnvironmentSecretSourceConfig] = []
    providers: list[ProviderDefinition] = []
    secrets_by_environment: dict[str, SecretReference] = {}
    for provider in config.providers:
        secret = secrets_by_environment.get(provider.api_key_env)
        if secret is None:
            secret = SecretReference(name=f"{provider.provider_id}-api-key", version="env-v1")
            secrets_by_environment[provider.api_key_env] = secret
            sources.append(
                EnvironmentSecretSourceConfig(
                    secret=secret,
                    environment_variable=provider.api_key_env,
                )
            )
        providers.append(
            ProviderDefinition(
                provider_id=provider.provider_id,
                kind=provider.kind,
                base_url=provider.base_url,
                credential=secret,
                output_token_parameter=provider.output_token_parameter,
            )
        )
    return ProductConfigV2(
        active_profile=config.active_profile,
        secret_sources=tuple(sorted(sources, key=lambda item: item.secret.name)),
        providers=tuple(sorted(providers, key=lambda item: item.provider_id)),
        profiles=config.profiles,
    )


def _write_new(path: Path, body: bytes) -> None:
    """以0600独占创建文件并写入、落盘；文件已存在或路径是符号链接时失败，不覆盖任何东西。"""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        remaining = memoryview(body)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError("short write")
            remaining = remaining[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    if os.name == "posix":
        path.chmod(0o600)


def _sync_directory(path: Path) -> None:
    """把目录项的变化（新建、改名）落盘；只在POSIX上做。"""
    if os.name != "posix":
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _lock(path: Path) -> int:
    """打开（必要时创建）迁移锁文件并非阻塞地加排他锁，返回由调用方关闭的文件描述符。

    加锁前核对锁文件是当前用户独占的普通文件，且打开的正是路径上的那个文件，防止锁被换成
    链接或别人的文件。关闭描述符即释放锁；锁文件留在原处。

    Raises:
        KernelError: `product_config_busy`，另一个进程正在迁移；`product_config_lock`，锁文件
            不安全或无法打开。
    """
    _validate_existing_lock_file(path)
    flags = os.O_RDWR | os.O_CREAT
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor: int | None = None
    try:
        descriptor = os.open(path, flags, 0o600)
        if os.name == "posix":
            os.fchmod(descriptor, 0o600)
        opened = os.fstat(descriptor)
        linked = path.lstat()
        if not _is_same_private_file(opened, linked):
            raise OSError
        acquire_exclusive_file_lock(descriptor)
        return descriptor
    except BlockingIOError:
        _close_if_open(descriptor)
        raise KernelError("product_config_busy", "产品配置正在迁移") from None
    except OSError:
        _close_if_open(descriptor)
        raise KernelError("product_config_lock", "配置迁移锁不可用") from None


def _validate_existing_lock_file(path: Path) -> None:
    """锁文件已存在（含悬空链接）时，核对它是普通文件，且在POSIX上组和其他用户没有任何权限。

    Raises:
        KernelError: `product_config_lock`，读不到文件信息或文件不安全。
    """
    if not (path.exists() or path.is_symlink()):
        return
    try:
        info = path.lstat()
    except OSError:
        raise KernelError("product_config_lock", "配置迁移锁不可用") from None
    is_regular = stat.S_ISREG(info.st_mode)
    is_shared_with_others = os.name == "posix" and bool(info.st_mode & 0o077)
    if not is_regular or is_shared_with_others:
        raise KernelError("product_config_lock", "配置迁移锁不安全")


def _is_same_private_file(opened: os.stat_result, linked: os.stat_result) -> bool:
    """打开的描述符与路径上的目录项是同一个只有一个硬链接的普通文件；POSIX上还须属于当前用户且权限恰为0600。

    同一文件靠设备号加inode确认：打开之后路径被换成别的文件时两者不再相同。
    """
    is_regular_pair = stat.S_ISREG(opened.st_mode) and stat.S_ISREG(linked.st_mode)
    is_same_file = opened.st_dev == linked.st_dev and opened.st_ino == linked.st_ino
    if not (is_regular_pair and is_same_file and opened.st_nlink == 1):
        return False
    if os.name != "posix":
        return True
    return opened.st_uid == os.getuid() and stat.S_IMODE(opened.st_mode) == 0o600


def _close_if_open(descriptor: int | None) -> None:
    """关闭已经打开的描述符；还没打开（None）时什么都不做。"""
    if descriptor is not None:
        os.close(descriptor)


def migrate_product_config_file(
    path: str | Path,
    *,
    expected_source_sha256: str,
    fault: Callable[[str], None] | None = None,
) -> ConfigMigrationReceipt:
    """在迁移锁内把v1配置文件原地替换成v2，并保留一份v1备份。

    步骤：核对文件摘要与调用方看到的一致；写出临时文件；把原文件备份为
    `<文件名>.v1.<源摘要>.bak`；再次核对原文件没有变化；原子替换。文件已是v2时不改任何东西，
    返回`changed=False`的收据，因此可以重复调用。替换之前的失败不改动原文件，已写出的备份
    会保留，下次迁移同一来源时复用；替换之后才失败时文件已经是v2。

    Args:
        path: 配置文件路径。
        expected_source_sha256: 调用方读到的文件字节SHA-256（64位小写十六进制）；与现状不符即拒绝。
        fault: 故障注入点，测试用：在`migration.after_temporary_fsync`、
            `migration.after_backup_fsync`、`migration.after_replace_fsync`三处以该名称调用。

    Returns:
        迁移收据；本函数不写状态库，记入审计链由调用方完成。

    Raises:
        KernelError: `product_config_migration_invalid`，期望摘要格式不对；
            `product_config_busy`或`product_config_lock`，取不到迁移锁；
            `product_config_conflict`，文件与期望摘要不符或迁移期间被改动；
            `product_config_backup_conflict`，同名备份已存在但内容不同；
            `product_config_migration_failed`，写入、换算或落盘失败；
            以及读取、解析配置的错误（见`codec`）。
    """
    if not _is_sha256_hex(expected_source_sha256):
        raise KernelError("product_config_migration_invalid", "迁移期望摘要无效")
    parent, target = _resolve_migration_target(path)
    lock_descriptor = _lock(parent / f".{target.name}.migration.lock")
    temporary = parent / f".{target.name}.{uuid4().hex}.tmp"
    trigger = fault or (lambda _: None)
    try:
        return _migrate_while_locked(parent, target, temporary, expected_source_sha256, trigger)
    except KernelError:
        raise
    except (OSError, ValueError, TypeError):
        raise KernelError("product_config_migration_failed", "产品配置迁移未完成") from None
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass
        os.close(lock_descriptor)


def _is_sha256_hex(value: str) -> bool:
    """`value`是64位小写十六进制的SHA-256摘要。"""
    return len(value) == 64 and all(character in "0123456789abcdef" for character in value)


def _compute_sha256(content: bytes) -> str:
    """字节内容的SHA-256十六进制摘要。"""
    return hashlib.sha256(content).hexdigest()


def _resolve_migration_target(path: str | Path) -> tuple[Path, Path]:
    """配置文件所在目录（解析掉符号链接后的真实路径）与位于该目录下的配置文件路径。

    只解析目录，文件名保持原样，锁文件、临时文件与备份都放在同一个真实目录里。

    Raises:
        KernelError: `product_config_unavailable`，目录不存在或无法解析。
    """
    target = Path(path).absolute()
    try:
        parent = target.parent.resolve(strict=True)
    except (OSError, RuntimeError):
        raise KernelError("product_config_unavailable", "产品配置目录不可用") from None
    return parent, parent / target.name


def _migrate_while_locked(
    parent: Path,
    target: Path,
    temporary: Path,
    expected_source_sha256: str,
    trigger: Callable[[str], None],
) -> ConfigMigrationReceipt:
    """持有迁移锁时执行迁移本身：核对来源、写临时文件、保留备份、再核对、原子替换。

    已是v2的文件不做任何改动，直接返回`changed=False`的收据。临时文件由调用方清理。
    """
    source = read_product_config_bytes(target)
    source_sha256 = _compute_sha256(source)
    if source_sha256 != expected_source_sha256:
        raise KernelError("product_config_conflict", "产品配置源摘要已变化")
    document = decode_product_config_bytes(source, allow_legacy=True)
    if isinstance(document, ProductConfigV2):
        return build_migration_receipt(
            from_version="v2",
            source_sha256=source_sha256,
            target_sha256=source_sha256,
            backup_sha256=None,
            occurred_at=utc_now(),
        )
    migrated = migrate_v1(document)
    body = canonical_product_config_bytes(migrated)
    target_sha256 = _compute_sha256(body)
    backup = parent / f"{target.name}.v1.{source_sha256}.bak"
    _write_new(temporary, body)
    trigger("migration.after_temporary_fsync")
    _ensure_v1_backup(parent, backup, source, source_sha256)
    trigger("migration.after_backup_fsync")
    # 锁内再次核对源字节，避免外部非协作写入覆盖新版本。
    if _compute_sha256(read_product_config_bytes(target)) != source_sha256:
        raise KernelError("product_config_conflict", "产品配置在迁移期间发生变化")
    os.replace(temporary, target)
    _sync_directory(parent)
    trigger("migration.after_replace_fsync")
    return build_migration_receipt(
        from_version="v1",
        source_sha256=source_sha256,
        target_sha256=target_sha256,
        backup_sha256=source_sha256,
        occurred_at=utc_now(),
    )


def _ensure_v1_backup(parent: Path, backup: Path, source: bytes, source_sha256: str) -> None:
    """确保v1来源有一份备份：已有同名备份时核对内容相同（上次未完成的迁移留下的），否则新写一份。

    Raises:
        KernelError: `product_config_backup_conflict`，同名备份已存在但内容不同。
    """
    if backup.exists() or backup.is_symlink():
        if _compute_sha256(read_product_config_bytes(backup)) != source_sha256:
            raise KernelError("product_config_backup_conflict", "配置迁移备份发生冲突")
        return
    _write_new(backup, source)
    _sync_directory(parent)
