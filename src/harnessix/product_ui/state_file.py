"""客户端状态文件的底层读写：私有目录、生命周期锁、带身份核对的读取与原子替换写入。

状态目录与文件只允许当前用户访问（POSIX上目录0700、文件0600）；符号链接、多硬链接、非普通文件
与属主不符的文件一律拒绝，避免被引到别处读写。写入先写同目录的临时文件并落盘，再原子替换。

本模块不负责：状态内容的变更规则（`state_store`）与合同（`contracts`）。
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from harnessix.domain.file_lock import acquire_exclusive_file_lock
from harnessix.product_config.private_directory import make_private_directories
from harnessix.product_ui.contracts import MAX_CLIENT_STATE_BYTES, ClientStateV1
from harnessix.product_ui.errors import ProductUIError


def _is_link_or_junction(path: Path) -> bool:
    """判断路径本身是否是符号链接或Windows Junction（不跟随链接）。

    Args:
        path: 要检查的路径。

    Returns:
        是符号链接，或Python提供`is_junction`且它是Junction时为True。
    """
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _is_private_owner(info: os.stat_result, mode: int) -> bool:
    """判断文件或目录是否只属于当前用户：POSIX上要求属主是当前用户且权限恰好是`mode`。

    Args:
        info: `lstat`或`fstat`的结果。
        mode: 要求的权限位，例如`0o700`、`0o600`。

    Returns:
        符合时为True；非POSIX平台总是True（不检查）。
    """
    return os.name != "posix" or (info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == mode)


def _reject_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """`json.loads`的`object_pairs_hook`：同一对象里出现重复键时抛出`ValueError`。

    标准库默认让后出现的重复键覆盖前面的，这会让两份内容不同的文件解析成同一状态。

    Args:
        pairs: 一个JSON对象的（键，值）列表，按出现顺序。

    Returns:
        由这些键值组成的字典。

    Raises:
        ValueError: 出现重复键。
    """
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("重复字段")
        value[key] = item
    return value


def _reject_json_constant(value: str) -> None:
    """`json.loads`的`parse_constant`：遇到`NaN`或`Infinity`时抛出`ValueError`。

    Args:
        value: 遇到的常量文字（`NaN`、`Infinity`或`-Infinity`），不使用。

    Raises:
        ValueError: 总是抛出。
    """
    del value
    raise ValueError("非有限JSON数值")


def prepare_private_directory(root: Path) -> None:
    """确保状态目录存在且只属于当前用户。

    不存在时逐级创建，本目录权限为0700；已存在时必须是真实目录，不能是符号链接或junction。

    这项检查防止状态目录被符号链接引到别处，或被其他用户读到命令身份与游标。

    Args:
        root: 状态目录的绝对路径。缺失的各级父目录也按0700创建；最后一级用`mkdir`严格创建，
            若在检查与创建之间被别人抢先创建则失败。

    Raises:
        ProductUIError: `client_state_permissions`——目录不是真实目录、属主或权限不符，或无法创建。
    """
    try:
        if root.exists() or _is_link_or_junction(root):
            info = root.lstat()
            if _is_link_or_junction(root) or not stat.S_ISDIR(info.st_mode):
                raise OSError
        else:
            make_private_directories(root.parent)
            root.mkdir(mode=0o700)
            info = root.lstat()
        if not _is_private_owner(info, 0o700):
            raise OSError
    except OSError:
        raise ProductUIError("client_state_permissions", "客户端状态目录权限或身份不安全") from None


def open_state_lock(path: Path) -> int:
    """安全打开并非阻塞获取生命周期锁，返回由调用方持有的描述符。

    锁随描述符存在：调用方关闭描述符即释放。打开时核对锁文件是当前用户的单链接普通文件。

    流程：
    1. 以不跟随符号链接的方式打开（不存在时以0600独占创建）；
    2. 核对锁文件身份与权限；
    3. 文件为空时写入一个字节（Windows按字节加锁）；
    4. 非阻塞地取得排他锁。
    任一步失败都先关闭已打开的描述符再抛出。

    Args:
        path: 锁文件路径（状态目录下的`.client-state.lock`）。

    Returns:
        持有锁的文件描述符；调用方负责在不再需要时关闭它。

    Raises:
        ProductUIError: `client_state_busy`——另一个进程持有这把锁；`client_state_permissions`——
            锁文件的身份或权限不安全，或无法打开。
    """

    flags = os.O_RDWR
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    descriptor: int | None = None
    try:
        descriptor, created = _open_lock_file(path, flags)
        lock_file = _require_private_lock_file(path, descriptor, created=created)
        _ensure_lock_byte(descriptor, lock_file.st_size)
        acquire_exclusive_file_lock(descriptor)
        return descriptor
    except BlockingIOError:
        if descriptor is not None:
            os.close(descriptor)
        raise ProductUIError(
            "client_state_busy", "客户端状态正由另一实例使用", retryable=True
        ) from None
    except OSError:
        if descriptor is not None:
            os.close(descriptor)
        raise ProductUIError("client_state_permissions", "客户端状态锁权限或身份不安全") from None


def _open_lock_file(path: Path, flags: int) -> tuple[int, bool]:
    """打开锁文件：不存在时以`0o600`独占创建，已存在时直接打开。

    Args:
        path: 锁文件路径。
        flags: 打开标志（读写、不跟随链接等），创建时另加`O_CREAT|O_EXCL`。

    Returns:
        （描述符，是否由这次调用创建）。

    Raises:
        OSError: 无法打开；`flags`含`O_NOFOLLOW`时，路径是符号链接也会失败。
    """
    try:
        return os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600), True
    except FileExistsError:
        return os.open(path, flags), False


def _require_private_lock_file(path: Path, descriptor: int, *, created: bool) -> os.stat_result:
    """要求已打开的锁文件是当前用户私有的单链接普通文件。

    打开的对象与路径此刻指向的对象必须是同一个普通文件（设备号与inode相同）且只有一个硬链接，
    这样别人无法通过替换路径或另建硬链接把锁引到别的文件上。POSIX上属主必须是当前用户；
    这次新建的文件先用`fchmod`把权限收为`0o600`（创建时的权限会被umask改写），之后权限必须恰好是
    `0o600`。

    Args:
        path: 锁文件路径。
        descriptor: 已打开的锁文件描述符。
        created: 这次调用是否新建了锁文件。

    Returns:
        锁文件最后一次`fstat`的结果。

    Raises:
        OSError: 任一条件不成立。
    """
    opened = os.fstat(descriptor)
    linked = path.lstat()
    is_same_regular_file = (
        stat.S_ISREG(opened.st_mode)
        and stat.S_ISREG(linked.st_mode)
        and opened.st_dev == linked.st_dev
        and opened.st_ino == linked.st_ino
        and opened.st_nlink == 1
    )
    if not is_same_regular_file or (os.name == "posix" and opened.st_uid != os.getuid()):
        raise OSError
    if created and os.name == "posix":
        os.fchmod(descriptor, 0o600)
        opened = os.fstat(descriptor)
    if not _is_private_owner(opened, 0o600):
        raise OSError
    return opened


def _ensure_lock_byte(descriptor: int, size_bytes: int) -> None:
    """锁文件为空（`size_bytes`为0）时写入一个NUL字节并落盘，再把读写位置移回开头。

    Windows上的锁锁住文件的第一个字节（见`acquire_exclusive_file_lock`），这里保证文件里有这个字节。

    Args:
        descriptor: 已打开的锁文件描述符。
        size_bytes: 锁文件当前大小，单位字节。

    Raises:
        OSError: 写入、落盘或移动读写位置失败。
    """
    if size_bytes == 0:
        os.write(descriptor, b"\0")
        os.fsync(descriptor)
    os.lseek(descriptor, 0, os.SEEK_SET)


def _open_state_file(path: Path) -> tuple[int, int]:
    """以只读方式打开状态文件，并核对它是当前用户私有的单链接普通文件。

    打开后核对打开的对象与路径此刻指向的对象是同一个文件，防止在检查与打开之间被替换。

    Args:
        path: 状态文件路径。

    Returns:
        （描述符，文件字节数）。

    Raises:
        ProductUIError: `client_state_permissions`——是链接、不是普通文件，或属主与权限不符。
        ValueError: 文件为空或超过`MAX_CLIENT_STATE_BYTES`。
        OSError: 文件不存在或无法打开。
    """
    if _is_link_or_junction(path):
        raise ProductUIError("client_state_permissions", "客户端状态文件权限或身份不安全")
    flags = os.O_RDONLY
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags)
    opened = os.fstat(descriptor)
    linked = path.lstat()
    if (
        not stat.S_ISREG(opened.st_mode)
        or not stat.S_ISREG(linked.st_mode)
        or opened.st_dev != linked.st_dev
        or opened.st_ino != linked.st_ino
        or opened.st_nlink != 1
        or not _is_private_owner(opened, 0o600)
    ):
        os.close(descriptor)
        raise ProductUIError("client_state_permissions", "客户端状态文件权限或身份不安全")
    if not 1 <= opened.st_size <= MAX_CLIENT_STATE_BYTES:
        os.close(descriptor)
        raise ValueError
    return descriptor, opened.st_size


def _read_exact(descriptor: int, expected_size: int) -> bytes:
    """读出全部内容；实际长度与打开时看到的不同（例如读取途中被改写）时抛`ValueError`。

    每次最多读64 KiB，总共最多读`MAX_CLIENT_STATE_BYTES`+1字节，文件被改写变长时不会无限读下去。

    Args:
        descriptor: 已打开的状态文件描述符。
        expected_size: 打开时看到的文件大小，单位字节。

    Returns:
        文件的全部字节。

    Raises:
        ValueError: 读到的长度与`expected_size`不同。
        OSError: 读取失败。
    """
    chunks: list[bytes] = []
    # 还允许读取的字节数；比上限多1字节，用来发现文件变长。
    remaining = MAX_CLIENT_STATE_BYTES + 1
    while remaining:
        chunk = os.read(descriptor, min(65_536, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    body = b"".join(chunks)
    if len(body) != expected_size:
        raise ValueError
    return body


def _decode_state(body: bytes, workspace_fingerprint: str) -> ClientStateV1:
    """解析并校验状态：拒绝重复字段与非有限数值，核对版本、合同以及它是否属于当前工作区。

    Args:
        body: 状态文件的全部字节，应为UTF-8编码的JSON对象。
        workspace_fingerprint: 当前工作区的身份指纹。

    Returns:
        通过严格合同校验（含摘要校验）的状态。

    Raises:
        ProductUIError: `client_state_version`——版本不是`harnessix.client-state/v1`；
            `client_state_workspace_mismatch`——指纹不同。
        ValueError: 不是JSON对象、有重复键或非有限数值（含`json.JSONDecodeError`）。
        UnicodeError: 不是合法UTF-8。
        pydantic.ValidationError: 字段、未知字段或摘要不符合合同。
    """
    document = json.loads(
        body.decode("utf-8"),
        object_pairs_hook=_reject_duplicate_pairs,
        parse_constant=_reject_json_constant,
    )
    if not isinstance(document, dict):
        raise ValueError
    if document.get("spec_version") != "harnessix.client-state/v1":
        raise ProductUIError("client_state_version", "客户端状态版本不受支持")
    state = ClientStateV1.model_validate_json(
        json.dumps(document, ensure_ascii=False, allow_nan=False), strict=True
    )
    if state.workspace_fingerprint != workspace_fingerprint:
        raise ProductUIError("client_state_workspace_mismatch", "客户端状态不属于当前Workspace")
    return state


def read_state_file(path: Path, workspace_fingerprint: str) -> ClientStateV1:
    """读取并完整校验状态文件。

    Args:
        path: 状态文件。
        workspace_fingerprint: 当前工作区的身份指纹；状态必须属于它。

    Returns:
        通过合同与摘要校验的状态。

    Raises:
        ProductUIError: `client_state_corrupt`——文件缺失、损坏或摘要不符；
            `client_state_permissions`——文件的身份或权限不安全；`client_state_version`——版本不受
            支持；`client_state_workspace_mismatch`——状态属于另一个工作区。
    """
    descriptor: int | None = None
    try:
        descriptor, expected_size = _open_state_file(path)
        return _decode_state(_read_exact(descriptor, expected_size), workspace_fingerprint)
    except ProductUIError:
        raise
    except FileNotFoundError:
        raise ProductUIError("client_state_corrupt", "客户端状态文件缺失") from None
    except PermissionError:
        raise ProductUIError("client_state_permissions", "客户端状态文件权限或身份不安全") from None
    except OSError, UnicodeError, json.JSONDecodeError, ValidationError, ValueError:
        raise ProductUIError("client_state_corrupt", "客户端状态文件损坏") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _sync_directory(root: Path) -> None:
    """POSIX上把目录项落盘，使刚完成的替换在断电后仍然有效；其他平台不处理。

    Args:
        root: 状态目录。

    Raises:
        OSError: 打开目录或落盘失败。
    """
    if os.name != "posix":
        return
    descriptor = os.open(
        root,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_state_file(root: Path, path: Path, state: ClientStateV1) -> None:
    """把状态原子写入`path`：写满并落盘同目录的临时文件，再替换目标。

    替换之前的任何失败都不改动目标文件；临时文件总会被清除。替换已经成功、但目录落盘失败时
    同样报`client_state_write_failed`，此时磁盘上可能已是新版本，调用方必须重读，不能按内存回退。

    流程：
    1. 序列化，超过上限即拒绝；
    2. 在状态目录里以随机名、0600、独占方式创建临时文件，写满并`fsync`；
    3. 原子替换目标文件，再把目录项落盘；
    4. 无论成败都删除临时文件（替换成功后它已不存在，删除失败被忽略）。

    Args:
        root: 状态目录，临时文件建在这里。
        path: 目标状态文件。
        state: 要写入的状态。

    Raises:
        ProductUIError: `client_state_limit`——内容超过`MAX_CLIENT_STATE_BYTES`；
            `client_state_write_failed`——写入或替换失败。
    """
    # 1. 序列化并检查大小。
    body = (state.model_dump_json(indent=2, warnings="error") + "\n").encode("utf-8")
    if len(body) > MAX_CLIENT_STATE_BYTES:
        raise ProductUIError("client_state_limit", "客户端状态超过大小上限")
    temporary = root / f".client-state.{uuid4().hex}.tmp"
    descriptor: int | None = None
    try:
        # 2. 写满并落盘临时文件。
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= (
            getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        )
        descriptor = os.open(temporary, flags, 0o600)
        if os.name == "posix":
            os.fchmod(descriptor, 0o600)
        remaining = memoryview(body)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError
            remaining = remaining[written:]
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        # 3. 原子替换并落盘目录项。
        os.replace(temporary, path)
        _sync_directory(root)
    except OSError:
        raise ProductUIError("client_state_write_failed", "客户端状态写入失败") from None
    finally:
        # 4. 清理描述符与临时文件。
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        try:
            temporary.unlink()
        except OSError:
            pass
