"""证据文件的有界读取与私有原子写入：0600、fsync后替换、不跟随符号链接。"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from evalkit.contracts import ArtifactRef
from evalkit.digest import bytes_digest
from evalkit.errors import EvalkitError


def read_bytes(path: Path, max_bytes: int, *, require_private: bool = False) -> bytes:
    """只读普通文件；超过上限、是链接或（按需）权限不是0600时拒绝。

    流程（任一步失败都转换为同一个错误码，不区分原因，也不回显路径）：
    1. 以`O_NOFOLLOW`打开：路径的最后一段是符号链接时打开失败；`O_CLOEXEC`防止描述符
       泄漏给子进程。只有最后一段受此保护，中间目录可以是符号链接；
    2. 对已打开的描述符做`fstat`：不是普通文件、大小超过`max_bytes`，或要求私有而权限位
       不恰好是0600时拒绝；
    3. 按每次至多 64 KiB 分块读取，最多读`max_bytes + 1`字节：文件在`fstat`之后变大时
       能读到超出的部分并拒绝，而不是读入无界内容；
    4. 无论成功失败都关闭描述符。

    Args:
        path: 要读取的文件路径。
        max_bytes: 允许的最大文件大小，单位是字节；恰好等于上限的文件可以读取。
        require_private: 为真时要求文件权限位恰好是0600（只有属主可读写），用于读取
            evalkit自己写出的试次文件与运行报告。

    Returns:
        文件的完整内容。

    Raises:
        EvalkitError: 文件缺失、是符号链接、不是普通文件、超过上限、权限不符或读取出错时
            抛出，错误码`file_invalid`。
    """
    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size > max_bytes
            or (require_private and info.st_mode & 0o777 != 0o600)
        ):
            raise OSError
        chunks: list[bytes] = []
        # 还允许读取的字节数；比上限多 1 字节，用来发现fstat之后才变大的文件。
        remaining = max_bytes + 1
        while remaining:
            chunk = os.read(descriptor, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        body = b"".join(chunks)
        if len(body) > max_bytes:
            raise OSError
        return body
    except OSError:
        raise EvalkitError("file_invalid", "证据文件缺失、不是普通文件或超过上限") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def read_model[T: BaseModel](
    path: Path, model: type[T], max_bytes: int, *, require_private: bool = False
) -> T:
    """有界读取一个JSON文件，并按严格模式校验为指定合同。

    Args:
        path: 合同文件的路径，规则同`read_bytes`。
        model: 目标合同类型，例如`RunPlan`、`ArmTrials`、`EvalRunReport`。
        max_bytes: 文件大小上限，单位是字节。
        require_private: 为真时要求文件权限恰好是0600，见`read_bytes`。

    Returns:
        校验通过的合同实例。

    Raises:
        EvalkitError: 文件不可读（见`read_bytes`），或内容不是合法JSON、不符合合同时抛出，
            错误码都是`file_invalid`。
    """
    body = read_bytes(path, max_bytes, require_private=require_private)
    try:
        return model.model_validate_json(body, strict=True)
    except (ValueError, ValidationError):
        raise EvalkitError("file_invalid", "证据文件不符合合同") from None


def read_json_object(path: Path, max_bytes: int) -> dict[str, Any]:
    """读取外部系统的原始JSON对象；只解析，不解释字段。

    Args:
        path: 外部系统（例如Harbor）写出的JSON文件路径，规则同`read_bytes`；不要求0600。
        max_bytes: 文件大小上限，单位是字节。

    Returns:
        解析得到的JSON对象（字典）。

    Raises:
        EvalkitError: 文件不可读（见`read_bytes`）、不是合法JSON、嵌套过深，或顶层不是JSON
            对象时抛出，错误码都是`file_invalid`。
    """
    try:
        value = json.loads(read_bytes(path, max_bytes))
    except (ValueError, RecursionError):
        raise EvalkitError("file_invalid", "证据文件不是有效JSON") from None
    if not isinstance(value, dict):
        raise EvalkitError("file_invalid", "证据文件必须是JSON对象")
    return value


def write_model(path: Path, model: BaseModel, max_bytes: int) -> None:
    """在目标目录内写0600临时文件，fsync后原子替换；目标是符号链接时拒绝。

    流程：
    1. 把合同序列化为缩进 2 格的JSON加换行，编码为UTF-8；超过`max_bytes`时不写任何文件；
    2. 严格解析父目录（必须已存在）；目标路径本身是符号链接时拒绝；
    3. 在同一目录下以`O_EXCL`和0600权限创建临时文件`.<文件名>.<随机十六进制>.tmp`，
       循环写入全部字节，`fsync`后关闭；
    4. 用`os.replace`把临时文件原子替换为目标文件，读者只会看到旧内容或完整的新内容；
    5. 对父目录执行`fsync`，使替换在断电后仍然保留。
    第 2～4 步失败时删除已创建的临时文件，目标文件保持写入前的状态；第 5 步失败时目标
    已被替换为新内容，仍抛出`file_write_failed`。

    Args:
        path: 输出文件路径；父目录必须已存在，目标存在时被整体替换。
        model: 要写出的合同实例。
        max_bytes: 序列化结果的大小上限，单位是字节。

    Raises:
        EvalkitError: 序列化结果超过上限时为`file_too_large`；目标是符号链接时为
            `file_path_denied`；父目录不存在、创建、写入、同步或替换失败时为`file_write_failed`。
    """
    body = (model.model_dump_json(indent=2) + "\n").encode()
    if len(body) > max_bytes:
        raise EvalkitError("file_too_large", "输出超过大小上限")
    descriptor: int | None = None
    # 尚未替换到目标位置的临时文件；替换成功后置为None，finally据此决定是否删除。
    temporary: Path | None = None
    try:
        # 定位目标：父目录取真实路径，目标本身不能是符号链接。
        parent = path.parent.resolve(strict=True)
        target = parent / path.name
        if target.is_symlink():
            raise EvalkitError("file_path_denied", "输出目标不能是符号链接")
        # 写临时文件：O_EXCL保证不会打开别人预先放置的文件；创建时的权限就是0600
        # （再受进程umask约束，只会更严），写入过程中不存在可被他人读取的窗口。
        temporary = parent / f".{path.name}.{uuid4().hex}.tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        remaining = memoryview(body)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError
            remaining = remaining[written:]
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        # 原子替换，再同步父目录使目录项的变化落盘。
        os.replace(temporary, target)
        temporary = None
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except EvalkitError:
        raise
    except OSError:
        raise EvalkitError("file_write_failed", "输出写入失败") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def artifact_ref(name: str, path: Path, evidence_root: Path, max_bytes: int) -> ArtifactRef:
    """登记证据库内的冻结制品；路径必须位于证据库根目录下且不是链接。

    流程：
    1. 严格解析证据库根目录；
    2. `path`本身是符号链接，或其真实路径不在根目录之下时拒绝，防止登记库外文件；
    3. 有界读取全部内容并计算摘要；
    4. 以真实路径相对于根目录的POSIX形式登记。

    Args:
        name: 制品名称，必须符合`Identifier`格式，例如`harbor_result`。
        path: 制品文件路径，必须已存在。
        evidence_root: 证据库根目录，必须已存在。
        max_bytes: 制品大小上限，单位是字节。

    Returns:
        制品的名称、内容摘要与相对路径。

    Raises:
        EvalkitError: 制品是符号链接或不在根目录内时为`artifact_outside_root`；
            制品不可读或超过上限时为`file_invalid`（见`read_bytes`）。
        OSError: `evidence_root`或`path`不存在时由严格路径解析抛出，本函数不转换。
        pydantic.ValidationError: `name`不符合`Identifier`格式，或相对路径超过 512 个字符时抛出。
    """
    root = evidence_root.resolve(strict=True)
    if path.is_symlink() or not path.resolve(strict=True).is_relative_to(root):
        raise EvalkitError("artifact_outside_root", "制品不在证据库根目录内")
    body = read_bytes(path, max_bytes)
    return ArtifactRef(
        name=name, digest=bytes_digest(body), path=path.resolve().relative_to(root).as_posix()
    )


def read_artifact(ref: ArtifactRef, evidence_root: Path, max_bytes: int) -> bytes:
    """按登记路径读取制品并核对摘要；内容变化即拒绝。

    流程：
    1. 严格解析证据库根目录，拼出制品路径；路径解析后（含`..`与中间符号链接）不在根目录
       之下时拒绝；
    2. 有界读取全部内容（最后一段是符号链接时由`read_bytes`拒绝）；
    3. 内容摘要与登记摘要不同时拒绝。

    Args:
        ref: 登记时生成的制品身份。
        evidence_root: 证据库根目录，必须已存在。
        max_bytes: 制品大小上限，单位是字节。

    Returns:
        摘要核对一致的制品完整内容。

    Raises:
        EvalkitError: 路径越出根目录时为`artifact_outside_root`；制品不可读或超过上限时为
            `file_invalid`；内容与登记摘要不一致时为`artifact_digest_mismatch`。
        OSError: `evidence_root`不存在时由严格路径解析抛出，本函数不转换。
    """
    root = evidence_root.resolve(strict=True)
    path = root / ref.path
    if not path.resolve(strict=False).is_relative_to(root):
        raise EvalkitError("artifact_outside_root", "制品不在证据库根目录内")
    body = read_bytes(path, max_bytes)
    if bytes_digest(body) != ref.digest:
        raise EvalkitError("artifact_digest_mismatch", "制品内容与登记摘要不一致")
    return body
