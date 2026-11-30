"""只读加载内置Task Pack，并把固定检查定义转换为产品Container Profile。"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.product_config.action_contracts import (
    ProductProcessProfile,
    build_product_process_profile,
)
from harnessix_evals.task_pack_contracts import CodingEvalTaskPack

# 内置 Task Pack 清单`manifest.json`的读取上限：1 MiB（1048576 字节），与 Evals 模块设计第 10 节
# 的文件上限表一致。
_MAX_TASK_PACK_MANIFEST_BYTES = 1024 * 1024
# 代码内登记的内置 Task Pack：（Pack ID，版本）到包内`taskpacks/`下资源目录名的映射。只有登记在
# 这里的组合可以加载，不接受运行时传入的路径或 URL。
_TASK_PACKS = {
    ("harnessix-engineering", 1): "engineering-v1",
    ("harnessix-engineering", 2): "engineering-v2",
    ("harnessix-seed", 1): "v1",
}
# 每个内置 Pack ID 的可用版本，升序排列；未指定版本时取最后一个（最新版本）。必须与
# `_TASK_PACKS`的键保持一致。
_TASK_PACK_VERSIONS = {
    "harnessix-engineering": (1, 2),
    "harnessix-seed": (1,),
}


@dataclass(frozen=True, slots=True)
class LoadedCodingEvalTaskPack:
    """已经通过严格合同和资源根身份校验的内置Task Pack。

    由`builtin_coding_eval_task_pack`创建，交给物化器、Profile 投影与离线 Suite 组合使用；这些
    使用方都会用`_verified_builtin_task_pack`重新核验，不信任调用方传入的对象。实例不可变。

    Attributes:
        manifest: 已按严格模式解析、Archive 已核对的 Pack 清单。
        resource_root: 解析后的 Pack 资源根目录（包内`taskpacks/<目录>`），Archive 路径相对于它。
    """

    manifest: CodingEvalTaskPack
    resource_root: Path


def _read_regular(path: Path, max_bytes: int, *, code: str, label: str) -> bytes:
    """以不跟随符号链接的方式读取一个有大小上限的普通文件。

    流程：
    1. 以只读、`O_CLOEXEC`和`O_NOFOLLOW`（平台支持时）打开文件；最后一级路径是符号链接时打开失败；
    2. 用打开后的描述符核对它是普通文件，且大小在 1 字节到`max_bytes`之间；
    3. 以 64 KiB 为块读取，最多读`max_bytes + 1`字节；
    4. 读到的字节数必须等于打开时的大小且不超过上限，防止文件在读取期间被改写或追加。
    任一步失败都转换为同一个`KernelError`；描述符在任何情况下都会关闭。

    Args:
        path: 要读取的文件路径。
        max_bytes: 允许的最大字节数，必须大于 0。
        code: 失败时`KernelError`使用的错误码，由调用方按资源类型指定。
        label: 写进错误消息的资源名称，例如“Task Pack Manifest”。

    Returns:
        文件的全部字节。

    Raises:
        KernelError: 文件缺失、是符号链接、不是普通文件、为空、超过上限或读取期间大小变化时抛出，
            错误码为`code`，消息为“<label>缺失、类型无效或超过上限”。
    """
    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0))
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or not 1 <= info.st_size <= max_bytes:
            raise OSError
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining:
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        body = b"".join(chunks)
        if len(body) != info.st_size or len(body) > max_bytes:
            raise OSError
        return body
    except OSError:
        raise KernelError(code, f"{label}缺失、类型无效或超过上限") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _resource(root: Path, relative: str, *, code: str, label: str) -> Path:
    """把 Pack 资源目录内的相对路径解析为一个确认在目录内的普通文件。

    防止清单里的路径借助`..`或符号链接指向资源目录以外的文件：解析后的真实路径必须在`root`之内，
    并且与未解析的拼接路径完全相同（即路径上没有符号链接），最后一级不能是符号链接。

    Args:
        root: 已解析的 Pack 资源根目录。
        relative: 清单里的相对路径，例如`manifest.json`或`archives/<名称>.tar`。
        code: 失败时`KernelError`使用的错误码。
        label: 写进错误消息的资源名称。

    Returns:
        解析后的绝对路径。

    Raises:
        KernelError: 错误码为`code`。路径不存在或无法解析时消息为“<label>资源不可用”；解析结果是
            根目录本身或在根目录之外时为“<label>资源逃逸Task Pack目录”；路径上有符号链接或目标不是
            普通文件时为“<label>资源类型无效”。
    """
    try:
        selected = (root / relative).resolve(strict=True)
    except (OSError, RuntimeError):
        raise KernelError(code, f"{label}资源不可用") from None
    if selected == root or root not in selected.parents:
        raise KernelError(code, f"{label}资源逃逸Task Pack目录")
    try:
        info = (root / relative).lstat()
    except OSError:
        raise KernelError(code, f"{label}资源不可用") from None
    if selected != root / relative or not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise KernelError(code, f"{label}资源类型无效")
    return selected


def _verify_resources(root: Path, manifest: CodingEvalTaskPack) -> None:
    """核对清单里每个仓库 Archive 的大小与 SHA-256。

    Args:
        root: 已解析的 Pack 资源根目录。
        manifest: 已通过合同校验的 Pack 清单。

    Raises:
        KernelError: 错误码都是`eval_task_pack_archive_invalid`：Archive 路径逃逸、不是普通文件、
            超过 64 MiB，或字节数与 SHA-256 和清单不一致。
    """
    for repository in manifest.repositories:
        archive = _resource(
            root,
            repository.archive_file,
            code="eval_task_pack_archive_invalid",
            label="Task Pack Archive",
        )
        body = _read_regular(
            archive,
            64 * 1024 * 1024,
            code="eval_task_pack_archive_invalid",
            label="Task Pack Archive",
        )
        if (
            len(body) != repository.archive_bytes
            or hashlib.sha256(body).hexdigest() != repository.archive_sha256
        ):
            raise KernelError("eval_task_pack_archive_invalid", "Task Pack Archive摘要或大小不一致")


def _load_builtin_directory(directory: str) -> LoadedCodingEvalTaskPack:
    """从包内`taskpacks/<directory>`加载一个内置 Task Pack，并核对全部 Archive。

    流程：
    1. 定位与本模块同目录的`taskpacks/<directory>`；不存在时抛`eval_task_pack_not_found`；
    2. 资源根必须是目录、不是符号链接，且解析后的路径与原路径相同，否则抛`eval_task_pack_invalid`；
    3. 读取不超过 1 MiB 的`manifest.json`并以严格模式解析；失败抛`eval_task_pack_invalid`；
    4. 核对每个仓库 Archive 的大小与摘要；失败抛`eval_task_pack_archive_invalid`。

    Args:
        directory: `_TASK_PACKS`里登记的资源目录名。

    Returns:
        已校验的 Pack 清单与解析后的资源根目录。

    Raises:
        KernelError: 见流程各步的错误码。
    """
    try:
        # 1. 资源根只能是本模块旁边的`taskpacks/`目录，不接受外部路径。
        catalog_root = Path(__file__).resolve(strict=True).with_name("taskpacks")
        candidate = catalog_root / directory
        info = candidate.lstat()
    except (OSError, RuntimeError):
        raise KernelError("eval_task_pack_not_found", "内置Task Pack资源不存在") from None
    # 2. 资源根不能是符号链接，也不能经由符号链接到达。
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise KernelError("eval_task_pack_invalid", "内置Task Pack资源根类型无效")
    try:
        root = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        raise KernelError("eval_task_pack_invalid", "内置Task Pack资源根不可用") from None
    if root != candidate:
        raise KernelError("eval_task_pack_invalid", "内置Task Pack资源根不能是符号链接")
    # 3. 读取并严格解析清单。
    manifest_path = _resource(
        root,
        "manifest.json",
        code="eval_task_pack_invalid",
        label="Task Pack Manifest",
    )
    body = _read_regular(
        manifest_path,
        _MAX_TASK_PACK_MANIFEST_BYTES,
        code="eval_task_pack_invalid",
        label="Task Pack Manifest",
    )
    try:
        manifest = CodingEvalTaskPack.model_validate_json(body, strict=True)
    except (ValidationError, ValueError):
        raise KernelError("eval_task_pack_invalid", "Task Pack Manifest损坏或不受支持") from None
    # 4. 核对 Archive 的大小与摘要，清单与资源文件绑定后才返回。
    _verify_resources(root, manifest)
    return LoadedCodingEvalTaskPack(manifest=manifest, resource_root=root)


def builtin_coding_eval_task_pack(
    pack_id: str = "harnessix-seed",
    pack_version: int | None = None,
) -> LoadedCodingEvalTaskPack:
    """只按代码内置ID与版本加载Task Pack，不接受外部路径或URL。

    Args:
        pack_id: 内置 Pack ID，默认`harnessix-seed`；可用 ID 见`builtin_coding_eval_task_pack_ids`。
        pack_version: Pack 版本；为`None`时取该 Pack 的最新版本。

    Returns:
        已校验的 Pack 清单与资源根目录。

    Raises:
        KernelError: Pack ID 或版本没有登记时为`eval_task_pack_not_found`；资源目录或清单无效、
            或清单里的 ID 与版本和登记不一致时为`eval_task_pack_invalid`；Archive 与清单不一致时为
            `eval_task_pack_archive_invalid`。
    """

    try:
        versions = _TASK_PACK_VERSIONS[pack_id]
        version = versions[-1] if pack_version is None else pack_version
        directory = _TASK_PACKS[(pack_id, version)]
    except (KeyError, TypeError):
        raise KernelError("eval_task_pack_not_found", "内置Task Pack不存在") from None
    loaded = _load_builtin_directory(directory)
    if loaded.manifest.pack_id != pack_id or loaded.manifest.pack_version != version:
        raise KernelError("eval_task_pack_invalid", "Task Pack Catalog与Manifest身份不一致")
    return loaded


def builtin_coding_eval_task_pack_ids() -> tuple[str, ...]:
    """返回稳定排序的内置Task Pack ID。

    Returns:
        全部内置 Pack ID，按字典序升序排列。
    """

    return tuple(sorted(_TASK_PACK_VERSIONS))


def builtin_coding_eval_task_pack_versions(pack_id: str) -> tuple[int, ...]:
    """返回指定内置Task Pack的不可变版本集合。

    Args:
        pack_id: 内置 Pack ID。

    Returns:
        该 Pack 的全部版本，升序排列。

    Raises:
        KernelError: Pack ID 没有登记时抛出，错误码`eval_task_pack_not_found`。
    """

    try:
        return _TASK_PACK_VERSIONS[pack_id]
    except (KeyError, TypeError):
        raise KernelError("eval_task_pack_not_found", "内置Task Pack不存在") from None


def _verified_builtin_task_pack(
    loaded: LoadedCodingEvalTaskPack,
) -> LoadedCodingEvalTaskPack:
    """重新核验调用方对象确实等同于代码目录中的内置Task Pack。

    防止调用方传入伪造或篡改过的加载对象（例如用`model_construct`绕过校验构造的清单，或指向其他
    目录的资源根）。

    流程：
    1. 把调用方的清单导出为 JSON 再按严格模式重新解析，绕过校验构造的清单在这一步被拒绝；
    2. 按清单里的 ID 与版本从代码登记表找到资源目录，并从代码目录重新加载一份；
    3. 调用方的资源根解析后必须等于其原值，并等于重新加载的资源根；
    4. 调用方的清单必须与重新加载的清单完全相等。

    Args:
        loaded: 调用方提供的已加载 Pack。

    Returns:
        从代码目录重新加载的 Pack；调用方应改用这个对象，而不是传入的对象。

    Raises:
        KernelError: 第 1、2 步失败或资源根无法解析时为`eval_task_pack_invalid`，消息“Task Pack
            不是受信内置资源”；资源根不一致时为`eval_task_pack_invalid`，消息“Task Pack资源根
            身份不一致”；清单不一致时为`eval_task_pack_invalid`，消息“Task Pack Manifest与内置版本
            不一致”。重新加载时的 Archive 错误为`eval_task_pack_archive_invalid`。
    """

    try:
        manifest = CodingEvalTaskPack.model_validate_json(
            loaded.manifest.model_dump_json(), strict=True
        )
        directory = _TASK_PACKS[(manifest.pack_id, manifest.pack_version)]
        expected = _load_builtin_directory(directory)
        candidate_root = loaded.resource_root.resolve(strict=True)
    except (KeyError, OSError, RuntimeError, ValidationError, ValueError, AttributeError):
        raise KernelError("eval_task_pack_invalid", "Task Pack不是受信内置资源") from None
    if candidate_root != loaded.resource_root or candidate_root != expected.resource_root:
        raise KernelError("eval_task_pack_invalid", "Task Pack资源根身份不一致")
    if manifest != expected.manifest:
        raise KernelError("eval_task_pack_invalid", "Task Pack Manifest与内置版本不一致")
    return expected


def build_task_pack_product_profile(
    loaded: LoadedCodingEvalTaskPack,
    profile_id: str,
    container_engine: Path,
) -> ProductProcessProfile:
    """把已校验Pack Profile绑定到当前宿主Engine，保持镜像、命令和资源不可改写。

    Trial 用它生成 Action 配置里唯一登记的 Process Profile，工具名为`run_profile.<profile_id>`。

    流程：
    1. 重新核验 Pack 等同于代码目录里的内置 Pack；
    2. 取出 Profile，解析 Container Engine 路径并确认它是可执行的普通文件；
    3. 构造产品 Process Profile：版本追加`+taskpack.<Profile 摘要前 16 位>`，选择器策略为`none`
       （模型不能传入选择器），网络为`none`，镜像、命令、参数、时限、输出上限和资源限制照搬
       Pack Profile。

    Args:
        loaded: 调用方提供的已加载 Pack，会被重新核验。
        profile_id: 要投影的 Profile ID，通常是 Case 绑定的 Profile。
        container_engine: 宿主上 Container Engine 可执行文件的路径（例如`docker`）；会被解析为
            真实路径后写入 Profile。

    Returns:
        产品的固定 Container Process Profile。

    Raises:
        KernelError: Pack 核验失败时为`eval_task_pack_invalid`或`eval_task_pack_archive_invalid`；
            Profile 不存在时为`eval_task_pack_profile_not_found`；Engine 不存在、不是普通文件或不可
            执行时为`eval_task_pack_profile_invalid`。产品构造 Profile 时的校验错误原样向上传出。
    """

    verified = _verified_builtin_task_pack(loaded)
    try:
        profile = verified.manifest.profile(profile_id)
        engine = container_engine.resolve(strict=True)
        engine_info = engine.stat()
    except KeyError:
        raise KernelError(
            "eval_task_pack_profile_not_found", "Task Pack检查Profile不存在"
        ) from None
    except (OSError, RuntimeError, ValidationError, ValueError):
        raise KernelError(
            "eval_task_pack_profile_invalid", "Task Pack检查Profile或Engine无效"
        ) from None
    if not stat.S_ISREG(engine_info.st_mode) or not os.access(engine, os.X_OK):
        raise KernelError("eval_task_pack_profile_invalid", "Task Pack检查Profile或Engine无效")
    return build_product_process_profile(
        profile_id=profile.profile_id,
        version=f"{profile.version}+taskpack.{profile.profile_sha256[:16]}",
        description=profile.description,
        container_engine=str(engine),
        image=profile.image,
        program=profile.program,
        arguments=profile.arguments,
        selector_policy="none",
        timeout_seconds=profile.timeout_seconds,
        max_output_bytes=profile.max_output_bytes,
        network_mode="none",
        cpu_limit=profile.cpu_limit,
        memory_bytes=profile.memory_bytes,
        process_limit=profile.process_limit,
    )
