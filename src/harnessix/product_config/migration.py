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
    if path.exists() or path.is_symlink():
        try:
            info = path.lstat()
        except OSError:
            raise KernelError("product_config_lock", "配置迁移锁不可用") from None
        if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and info.st_mode & 0o077):
            raise KernelError("product_config_lock", "配置迁移锁不安全")
    flags = os.O_RDWR | os.O_CREAT
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor: int | None = None
    try:
        descriptor = os.open(path, flags, 0o600)
        if os.name == "posix":
            os.fchmod(descriptor, 0o600)
        opened = os.fstat(descriptor)
        linked = path.lstat()
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(linked.st_mode)
            or opened.st_dev != linked.st_dev
            or opened.st_ino != linked.st_ino
            or opened.st_nlink != 1
            or (
                os.name == "posix"
                and (opened.st_uid != os.getuid() or stat.S_IMODE(opened.st_mode) != 0o600)
            )
        ):
            raise OSError
        acquire_exclusive_file_lock(descriptor)
        return descriptor
    except BlockingIOError:
        if descriptor is not None:
            os.close(descriptor)
        raise KernelError("product_config_busy", "产品配置正在迁移") from None
    except OSError:
        if descriptor is not None:
            os.close(descriptor)
        raise KernelError("product_config_lock", "配置迁移锁不可用") from None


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
    if len(expected_source_sha256) != 64 or any(
        character not in "0123456789abcdef" for character in expected_source_sha256
    ):
        raise KernelError("product_config_migration_invalid", "迁移期望摘要无效")
    target = Path(path).absolute()
    try:
        parent = target.parent.resolve(strict=True)
    except (OSError, RuntimeError):
        raise KernelError("product_config_unavailable", "产品配置目录不可用") from None
    target = parent / target.name
    lock_descriptor = _lock(parent / f".{target.name}.migration.lock")
    temporary = parent / f".{target.name}.{uuid4().hex}.tmp"
    trigger = fault or (lambda _: None)
    try:
        source = read_product_config_bytes(target)
        source_sha256 = hashlib.sha256(source).hexdigest()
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
        target_sha256 = hashlib.sha256(body).hexdigest()
        backup = parent / f"{target.name}.v1.{source_sha256}.bak"
        _write_new(temporary, body)
        trigger("migration.after_temporary_fsync")
        if backup.exists() or backup.is_symlink():
            if hashlib.sha256(read_product_config_bytes(backup)).hexdigest() != source_sha256:
                raise KernelError("product_config_backup_conflict", "配置迁移备份发生冲突")
        else:
            _write_new(backup, source)
            _sync_directory(parent)
        trigger("migration.after_backup_fsync")
        # 锁内再次核对源字节，避免外部非协作写入覆盖新版本。
        if hashlib.sha256(read_product_config_bytes(target)).hexdigest() != source_sha256:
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
