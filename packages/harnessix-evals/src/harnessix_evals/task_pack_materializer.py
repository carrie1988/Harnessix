"""从内置Task Pack Archive构造私有、单提交且可恢复的Eval工作区。"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import UUID

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix_evals.task_pack import (
    LoadedCodingEvalTaskPack,
    _read_regular,
    _resource,
    _verified_builtin_task_pack,
)
from harnessix_evals.task_pack_contracts import (
    CodingEvalTaskPack,
    CodingEvalTaskPackCase,
    CodingEvalTaskPackMaterialization,
    CodingEvalTaskPackRepository,
)

# Archive 文件大小上限，也是解包后全部普通文件大小之和的上限：64 MiB，与仓库合同的
# `archive_bytes`上限一致。
_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
# Archive 成员数与 Git 树文件数的上限：100000，与仓库合同的`tracked_files`上限一致。
_MAX_ARCHIVE_MEMBERS = 100_000
# 单条固定 Git 命令标准输出的上限，也是 Review Finding 所在源码文件的读取上限：16 MiB。
_MAX_TREE_BYTES = 16 * 1024 * 1024
# `materialization.json`的写入与读取上限：128 KiB，与 Evals 模块设计第 10 节的文件上限表一致。
_MAX_MANIFEST_BYTES = 128 * 1024
# 物化时每条 Git 命令的时限，单位为秒；超时以`eval_task_pack_git_failed`失败。
_GIT_TIMEOUT_SECONDS = 30
# 基线提交的固定提交说明；与固定作者、时间一起保证重建出的提交 ID 等于仓库声明的`source_revision`。
_COMMIT_MESSAGE = "Harnessix Eval Task Pack baseline"
# 执行固定 Git 命令的环境：不读取用户全局与系统配置、不取可选锁、不分页、不提示输入凭据、
# 使用 C 语言环境与固定的`PATH`，使 Git 的行为与输出不受宿主配置影响。
_GIT_ENVIRONMENT = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_PAGER": "cat",
    "GIT_TERMINAL_PROMPT": "0",
    "LANG": "C",
    "LC_ALL": "C",
    "PATH": "/usr/bin:/bin",
}


@dataclass(frozen=True, slots=True)
class MaterializedCodingEvalTaskPackCase:
    """一个Task Pack Case已物化的私有Git工作区和身份清单。

    由`materialize_task_pack_case`或`load_materialized_task_pack_case`创建，交给 Trial 执行与评分；
    实例不可变。

    Attributes:
        run_root: Run 目录，权限 0700，目录名是 Run ID；同时是产品状态根目录。
        workspace: Run 目录下的`workspace`子目录，权限 0755，是只有一个基线提交的 Git 仓库。
        case: 本次执行的 Case（取自重新核验后的 Pack）。
        manifest: 已写入或已核对的物化清单。
    """

    run_root: Path
    workspace: Path
    case: CodingEvalTaskPackCase
    manifest: CodingEvalTaskPackMaterialization


def _git_executable(path: Path) -> Path:
    """解析并校验 Git 可执行文件。

    Args:
        path: 调用方提供的 Git 可执行文件路径。

    Returns:
        解析后的真实路径。

    Raises:
        KernelError: 路径不存在、不是普通文件或当前用户不可执行时抛出，错误码
            `eval_task_pack_git_invalid`。
    """
    try:
        candidate = path.resolve(strict=True)
        info = candidate.stat()
    except (OSError, RuntimeError):
        raise KernelError("eval_task_pack_git_invalid", "Task Pack Git绑定无效") from None
    if not stat.S_ISREG(info.st_mode) or not os.access(candidate, os.X_OK):
        raise KernelError("eval_task_pack_git_invalid", "Task Pack Git绑定无效")
    return candidate


def _run_git(
    git: Path,
    cwd: Path,
    arguments: tuple[str, ...],
    *,
    environment: dict[str, str] | None = None,
) -> bytes:
    """在固定环境里执行一条 Git 命令，返回标准输出。

    命令总是附加`-c core.autocrlf=false`，标准输入接空设备，标准错误丢弃，时限 30 秒。

    Args:
        git: 已校验的 Git 可执行文件。
        cwd: 执行命令的工作目录，通常是 Workspace。
        arguments: Git 子命令及其参数。
        environment: 完整的进程环境；为`None`时使用`_GIT_ENVIRONMENT`。

    Returns:
        命令的全部标准输出字节。

    Raises:
        KernelError: 无法启动、超过 30 秒、退出码非零或标准输出超过 16 MiB 时抛出，错误码
            `eval_task_pack_git_failed`。
    """
    env = _GIT_ENVIRONMENT if environment is None else environment
    try:
        result = subprocess.run(
            (str(git), "-c", "core.autocrlf=false", *arguments),
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        raise KernelError("eval_task_pack_git_failed", "Task Pack固定Git命令失败") from None
    if result.returncode != 0 or len(result.stdout) > _MAX_TREE_BYTES:
        raise KernelError("eval_task_pack_git_failed", "Task Pack固定Git命令失败")
    return result.stdout


def _git_text(body: bytes) -> str:
    """把 Git 输出按严格 UTF-8 解码，并去掉末尾的一个换行。

    Args:
        body: Git 命令的标准输出，例如`rev-parse`打印的对象 ID。

    Returns:
        解码后的文本。

    Raises:
        KernelError: 输出不是合法 UTF-8 时抛出，错误码`eval_task_pack_git_failed`。
    """
    try:
        return body.decode("utf-8", errors="strict").removesuffix("\n")
    except UnicodeError:
        raise KernelError("eval_task_pack_git_failed", "Task Pack Git输出不是UTF-8") from None


def _tree_inventory(git: Path, root: Path, revision: str) -> tuple[str, int]:
    """计算一个提交的完整文件清单摘要与文件数。

    Args:
        git: 已校验的 Git 可执行文件。
        root: Git 仓库目录。
        revision: 要列出的提交，物化与重开时传`HEAD`。

    Returns:
        二元组：`git ls-tree -r -z --full-tree <revision>`原始输出的 SHA-256，以及条目数（以 NUL
        结尾的记录数，即文件数）。

    Raises:
        KernelError: Git 命令失败时为`eval_task_pack_git_failed`；文件数不在 1 到 100000 之间时为
            `eval_task_pack_tree_invalid`。
    """
    body = _run_git(git, root, ("ls-tree", "-r", "-z", "--full-tree", revision))
    files = body.count(b"\0")
    if not 1 <= files <= _MAX_ARCHIVE_MEMBERS:
        raise KernelError("eval_task_pack_tree_invalid", "Task Pack Git树文件数无效")
    return hashlib.sha256(body).hexdigest(), files


def _safe_archive_members(
    archive: tarfile.TarFile,
    repository: CodingEvalTaskPackRepository,
) -> list[tarfile.TarInfo]:
    """逐个检查 Archive 成员，只放行安全的普通文件与目录。

    防止解包时写出 Workspace 以外的文件、覆盖 Git 元数据或带入特殊文件与特殊权限：
    - 成员数在 1 到 100000 之间；
    - 名称（目录去掉末尾的`/`）非空、UTF-8 不超过 1024 字节、不是绝对路径、已是规范形式、不含
      反斜杠、不超过 64 段；每段不是空串、`.`或`..`，不区分大小写地不等于`.git`，不超过 255 字节，
      不含 ASCII 控制字符；名称不重复；
    - 只允许目录与普通文件（拒绝符号链接、硬链接、设备等）；不带 setuid、setgid 或 sticky 位；
      目录权限恰为 0755 且大小为 0，文件权限是 0644 或 0755；
    - 普通文件的大小之和不超过 64 MiB，普通文件数等于仓库声明的`tracked_files`。

    Args:
        archive: 已打开的未压缩 tar Archive。
        repository: Archive 所属的仓库声明。

    Returns:
        全部成员，顺序与 Archive 相同。

    Raises:
        ValueError: 任一条件不满足时抛出（不带消息），由调用方转换为
            `eval_task_pack_archive_invalid`。
    """
    members = archive.getmembers()
    if not 1 <= len(members) <= _MAX_ARCHIVE_MEMBERS:
        raise ValueError
    files = 0
    total = 0
    paths: set[str] = set()
    for member in members:
        name = member.name[:-1] if member.isdir() and member.name.endswith("/") else member.name
        path = PurePosixPath(name)
        parts = name.split("/")
        mode = member.mode & 0o777
        if (
            not name
            or len(name.encode("utf-8")) > 1024
            or path.is_absolute()
            or str(path) != name
            or "\\" in name
            or len(parts) > 64
            or any(
                part in {"", ".", ".."}
                or part.casefold() == ".git"
                or len(part.encode("utf-8")) > 255
                or any(ord(character) < 32 or ord(character) == 127 for character in part)
                for part in parts
            )
            or name in paths
            or not (member.isdir() or member.isfile())
            or member.mode & 0o7000
            or (member.isdir() and mode != 0o755)
            or (member.isfile() and mode not in {0o644, 0o755})
            or member.size < 0
            or (member.isdir() and member.size != 0)
        ):
            raise ValueError
        paths.add(name)
        if member.isfile():
            files += 1
            total += member.size
        if total > _MAX_ARCHIVE_BYTES:
            raise ValueError
    if files != repository.tracked_files:
        raise ValueError
    return members


def _extract_archive(
    archive_path: Path,
    workspace: Path,
    repository: CodingEvalTaskPackRepository,
) -> None:
    """把 Archive 解包到 Workspace，并核对许可证文件。

    流程：
    1. 以未压缩 tar 格式打开 Archive，经`_safe_archive_members`检查全部成员；
    2. 用`data`过滤器解包到 Workspace；
    3. 许可证文件必须是普通文件（不是符号链接），内容的 SHA-256 等于声明。

    Args:
        archive_path: Pack 资源目录内已核对过的 Archive 路径。
        workspace: 新建的空 Workspace 目录。
        repository: Archive 所属的仓库声明。

    Raises:
        KernelError: 任一步失败时抛出，错误码`eval_task_pack_archive_invalid`。已写出的文件不在
            这里清理，由调用方删除整个 Run 目录。
    """
    try:
        with tarfile.open(archive_path, mode="r:") as archive:
            members = _safe_archive_members(archive, repository)
            archive.extractall(workspace, members=members, filter="data")
        license_path = workspace / repository.license.license_file
        info = license_path.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise OSError
        if (
            hashlib.sha256(license_path.read_bytes()).hexdigest()
            != repository.license.license_sha256
        ):
            raise ValueError
    except (OSError, tarfile.TarError, ValueError):
        raise KernelError(
            "eval_task_pack_archive_invalid", "Task Pack Archive结构或许可证无效"
        ) from None


def _verify_review_oracle(workspace: Path, case: CodingEvalTaskPackCase) -> None:
    """把Review Finding绑定到Archive内的精确源码行字节，而不是信任清单声明。

    非 Review 类 Case（没有 Oracle）直接返回。对每个 Finding：
    1. 源码路径解析后必须与拼接路径相同（路径上没有符号链接）并位于 Workspace 内；
    2. 读取不超过 16 MiB 的普通文件，内容必须是合法 UTF-8；
    3. `end_line`不超过文件行数；第`start_line`到`end_line`行（含行尾换行符）的原始字节的
       SHA-256 必须等于`evidence_sha256`。

    Args:
        workspace: 已解包、尚未提交的 Workspace 目录。
        case: 本次物化的 Case。

    Raises:
        KernelError: 任一 Finding 不满足时抛出，错误码`eval_task_pack_review_oracle_invalid`。
    """

    oracle = case.review_oracle
    if oracle is None:
        return
    try:
        root = workspace.resolve(strict=True)
        for finding in oracle.required_findings:
            expected = workspace / finding.path
            target = expected.resolve(strict=True)
            if target != expected or root not in target.parents:
                raise OSError
            body = _read_regular(
                target,
                _MAX_TREE_BYTES,
                code="eval_task_pack_review_oracle_invalid",
                label="Task Pack Review Oracle源码",
            )
            body.decode("utf-8", errors="strict")
            lines = body.splitlines(keepends=True)
            if finding.end_line > len(lines):
                raise ValueError
            evidence = b"".join(lines[finding.start_line - 1 : finding.end_line])
            if hashlib.sha256(evidence).hexdigest() != finding.evidence_sha256:
                raise ValueError
    except KernelError:
        raise
    except (OSError, RuntimeError, UnicodeError, ValueError):
        raise KernelError(
            "eval_task_pack_review_oracle_invalid",
            "Task Pack Review Oracle源码证据不匹配",
        ) from None


def _commit_environment(repository: CodingEvalTaskPackRepository) -> dict[str, str]:
    """构造创建基线提交时使用的进程环境。

    Args:
        repository: 仓库声明，提供提交时间。

    Returns:
        `_GIT_ENVIRONMENT`加上固定的作者与提交者姓名（`Harnessix Eval`）、邮箱
        （`eval@harnessix.invalid`），以及取自`commit_created_at`的作者与提交时间（UTC 时写成`Z`）。
    """
    timestamp = repository.commit_created_at.isoformat().replace("+00:00", "Z")
    return {
        **_GIT_ENVIRONMENT,
        "GIT_AUTHOR_NAME": "Harnessix Eval",
        "GIT_AUTHOR_EMAIL": "eval@harnessix.invalid",
        "GIT_COMMITTER_NAME": "Harnessix Eval",
        "GIT_COMMITTER_EMAIL": "eval@harnessix.invalid",
        "GIT_AUTHOR_DATE": timestamp,
        "GIT_COMMITTER_DATE": timestamp,
    }


def _create_baseline_commit(
    git: Path,
    workspace: Path,
    repository: CodingEvalTaskPackRepository,
) -> None:
    """在已解包的 Workspace 里创建唯一的基线提交。

    依次执行`git init`、把`HEAD`指向`refs/heads/main`、`git add --force --all`（包括被忽略的文件），
    然后以固定作者、时间和说明提交，并关闭提交签名。树相同、元数据固定，所以提交 ID 可以重现。

    Args:
        git: 已校验的 Git 可执行文件。
        workspace: 已解包的 Workspace 目录。
        repository: 仓库声明，提供提交时间。

    Raises:
        KernelError: 任一条 Git 命令失败或超时时抛出，错误码`eval_task_pack_git_failed`。
    """
    _run_git(git, workspace, ("init", "--quiet"))
    _run_git(git, workspace, ("symbolic-ref", "HEAD", "refs/heads/main"))
    _run_git(git, workspace, ("add", "--force", "--all"))
    _run_git(
        git,
        workspace,
        ("-c", "commit.gpgsign=false", "commit", "--quiet", "--no-gpg-sign", "-m", _COMMIT_MESSAGE),
        environment=_commit_environment(repository),
    )


def _write_manifest(path: Path, manifest: CodingEvalTaskPackMaterialization) -> None:
    """以原子替换的方式写入物化清单，文件权限 0600。

    流程：
    1. 序列化为缩进 2 格的 JSON 并加换行，超过 128 KiB 时拒绝；
    2. 在同一目录以`O_EXCL`与`O_NOFOLLOW`创建权限 0600 的临时文件，写完后`fsync`；
    3. 原子替换目标文件，再`fsync`所在目录，使替换在崩溃后仍然可见；
    4. 无论成功与否都尝试删除临时文件。

    Args:
        path: 目标文件，即 Run 目录下的`materialization.json`。
        manifest: 要写入的物化清单。

    Raises:
        KernelError: 序列化结果超过 128 KiB 时为`eval_task_pack_materialization_too_large`；
            任一文件操作失败时为`eval_task_pack_materialization_failed`。
    """
    body = (manifest.model_dump_json(indent=2) + "\n").encode("utf-8")
    if len(body) > _MAX_MANIFEST_BYTES:
        raise KernelError("eval_task_pack_materialization_too_large", "Task Pack物化清单过大")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor: int | None = None
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
        )
        remaining = memoryview(body)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError
            remaining = remaining[written:]
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError:
        raise KernelError(
            "eval_task_pack_materialization_failed", "Task Pack物化清单写入失败"
        ) from None
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        try:
            temporary.unlink()
        except OSError:
            pass


def _read_manifest(path: Path) -> CodingEvalTaskPackMaterialization:
    """读取并严格解析物化清单。

    Args:
        path: Run 目录下的`materialization.json`。

    Returns:
        解析后的物化清单。

    Raises:
        KernelError: 文件缺失、是符号链接、不是普通文件、为空或超过 128 KiB 时为
            `eval_task_pack_materialization_invalid`（消息“Task Pack物化清单缺失、类型无效或超过
            上限”）；权限不是 0600 或内容不满足合同时同为`eval_task_pack_materialization_invalid`
            （消息“Task Pack物化清单损坏或权限无效”）。
    """
    body = _read_regular(
        path,
        _MAX_MANIFEST_BYTES,
        code="eval_task_pack_materialization_invalid",
        label="Task Pack物化清单",
    )
    try:
        info = path.stat()
        if info.st_mode & 0o777 != 0o600:
            raise OSError
        return CodingEvalTaskPackMaterialization.model_validate_json(body, strict=True)
    except (OSError, ValidationError, ValueError):
        raise KernelError(
            "eval_task_pack_materialization_invalid", "Task Pack物化清单损坏或权限无效"
        ) from None


def _create_workspace_directory(path: Path) -> None:
    """只为新私有Run Root创建精确权限的Workspace，不修补已有目录。

    先以 0755 创建目录，再经不跟随符号链接的描述符把权限设为 0755，消除进程`umask`的影响。
    权限 0755 是为了让以非 root 用户运行的 Container 能读取只读挂载；私有边界由父目录 0700 保证。

    Args:
        path: 新 Run 目录下的`workspace`路径，调用前必须不存在。

    Raises:
        OSError: 目录已存在或创建、设置权限失败时抛出，由调用方转换为
            `eval_task_pack_materialization_failed`。
    """
    os.mkdir(path, 0o755)
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchmod(descriptor, 0o755)
    finally:
        os.close(descriptor)


def _secured_directory(path: Path, expected_mode: int) -> None:
    """要求一个目录存在、不是符号链接，且权限位恰为期望值。

    Args:
        path: 要检查的目录，Run 目录（期望 0700）或 Workspace（期望 0755）。
        expected_mode: 期望的权限位，只比较低 9 位。

    Raises:
        KernelError: 错误码都是`eval_task_pack_materialization_incomplete`：目录不存在时消息为
            “Task Pack物化目录不完整”，类型或权限不符时为“Task Pack物化目录不安全”。
    """
    try:
        info = path.lstat()
    except OSError:
        raise KernelError(
            "eval_task_pack_materialization_incomplete", "Task Pack物化目录不完整"
        ) from None
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or info.st_mode & 0o777 != expected_mode
    ):
        raise KernelError("eval_task_pack_materialization_incomplete", "Task Pack物化目录不安全")


def _checked_pack(loaded: LoadedCodingEvalTaskPack) -> LoadedCodingEvalTaskPack:
    """重新核验调用方传入的 Pack 等同于代码目录里的内置 Pack。

    Args:
        loaded: 调用方提供的已加载 Pack。

    Returns:
        从代码目录重新加载的 Pack，见`task_pack._verified_builtin_task_pack`。

    Raises:
        KernelError: 核验失败时抛出，错误码见`task_pack._verified_builtin_task_pack`。
    """
    return _verified_builtin_task_pack(loaded)


def _require_manifest(
    manifest: CodingEvalTaskPackMaterialization,
    pack: CodingEvalTaskPack,
    case: CodingEvalTaskPackCase,
    repository: CodingEvalTaskPackRepository,
    run_id: UUID,
) -> None:
    """核对已有物化清单与 Pack、Case、仓库和 Run ID 一致。

    比较 Run ID、Pack 身份与摘要、Case、任务身份与指纹、仓库 ID、来源提交与树、Archive 摘要、
    基线树摘要、文件数和 Archive 字节数。`baseline_revision`与`created_at`不在比较之列。

    Args:
        manifest: 从 Run 目录读取的物化清单。
        pack: 重新核验后的 Pack 清单。
        case: 本次要执行的 Case。
        repository: Case 引用的仓库。
        run_id: 本次要执行的 Run ID。

    Raises:
        KernelError: 任一项不相等时抛出，错误码`eval_task_pack_materialization_mismatch`。
    """
    task = case.task
    if (
        manifest.run_id != run_id
        or manifest.pack_id != pack.pack_id
        or manifest.pack_version != pack.pack_version
        or manifest.pack_sha256 != pack.pack_sha256
        or manifest.case_id != case.case_id
        or manifest.task_id != task.task_id
        or manifest.task_version != task.task_version
        or manifest.task_fingerprint != task.fingerprint
        or manifest.repository_id != repository.repository_id
        or manifest.source_revision != repository.repository.source_revision
        or manifest.source_tree_oid != repository.source_tree_oid
        or manifest.source_archive_sha256 != repository.archive_sha256
        or manifest.baseline_tree_sha256 != repository.repository.baseline_tree_sha256
        or manifest.tracked_files != repository.tracked_files
        or manifest.archive_bytes != repository.archive_bytes
    ):
        raise KernelError("eval_task_pack_materialization_mismatch", "Task Pack物化身份不匹配")


def load_materialized_task_pack_case(
    loaded: LoadedCodingEvalTaskPack,
    runs_root: Path,
    git_executable: Path,
    case_id: str,
    run_id: UUID,
) -> MaterializedCodingEvalTaskPackCase:
    """重开同一Run的Task Pack工作区，只读取固定HEAD身份而不覆盖Agent变更。

    流程：
    1. 重新核验 Pack，取出 Case 与它引用的仓库；
    2. 校验 Git 可执行文件；检查 Run 目录权限为 0700、物化清单可读且权限为 0600、Workspace
       权限为 0755；
    3. 物化清单的身份字段必须与 Pack、Case、仓库和 Run ID 一致；
    4. Workspace 的 HEAD 提交、树对象、`ls-tree`摘要与文件数必须仍等于 Pack 声明。

    Args:
        loaded: 调用方提供的已加载 Pack，会被重新核验。
        runs_root: 存放 Run 目录的父目录（Case 目录下的`runs`）。
        git_executable: Git 可执行文件的路径。
        case_id: Case ID。
        run_id: 要重开的 Run ID，对应`runs_root/<run_id>`。

    Returns:
        重开后的物化结果；Workspace 里 Agent 尚未提交的修改原样保留。

    Raises:
        KernelError: Pack 核验失败时错误码见`task_pack._verified_builtin_task_pack`；Case 或仓库
            不存在时为`eval_task_pack_case_not_found`；Git 无效时为`eval_task_pack_git_invalid`；
            目录缺失或权限不符时为`eval_task_pack_materialization_incomplete`；清单损坏时为
            `eval_task_pack_materialization_invalid`；清单身份不一致时为
            `eval_task_pack_materialization_mismatch`；Git 命令失败时为`eval_task_pack_git_failed`；
            基线提交或树已变化时为`eval_task_pack_materialization_changed`。
    """

    # 1. 只信任代码目录里的内置 Pack，并找到 Case 与仓库。
    verified = _checked_pack(loaded)
    pack = verified.manifest
    try:
        case = pack.case(case_id)
        repository = pack.repository(case.repository_id)
    except KeyError:
        raise KernelError("eval_task_pack_case_not_found", "Task Pack Case不存在") from None
    # 2. Git 可执行文件与目录形态：Run 目录 0700、Workspace 0755，清单可读且权限为 0600。
    git = _git_executable(git_executable)
    try:
        root = runs_root.resolve(strict=True)
        run_root = root / str(run_id)
        _secured_directory(run_root, 0o700)
        manifest = _read_manifest(run_root / "materialization.json")
        workspace = run_root / manifest.workspace_directory
        _secured_directory(workspace, 0o755)
    except KernelError:
        raise
    except (OSError, RuntimeError):
        raise KernelError(
            "eval_task_pack_materialization_incomplete", "Task Pack物化目录不完整"
        ) from None
    # 3. 清单身份与本次调用一致。
    _require_manifest(manifest, pack, case, repository, run_id)
    # 4. 只读取提交与树的身份，不检查也不改动工作区与暂存区里 Agent 的修改。
    head = _git_text(_run_git(git, workspace, ("rev-parse", "--verify", "HEAD^{commit}")))
    tree_oid = _git_text(_run_git(git, workspace, ("rev-parse", "--verify", "HEAD^{tree}")))
    tree_sha256, files = _tree_inventory(git, workspace, "HEAD")
    if (
        head != repository.repository.source_revision
        or tree_oid != repository.source_tree_oid
        or tree_sha256 != repository.repository.baseline_tree_sha256
        or files != repository.tracked_files
    ):
        raise KernelError("eval_task_pack_materialization_changed", "Task Pack基线提交或树已变化")
    return MaterializedCodingEvalTaskPackCase(run_root, workspace, case, manifest)


def materialize_task_pack_case(
    loaded: LoadedCodingEvalTaskPack,
    runs_root: Path,
    git_executable: Path,
    case_id: str,
    run_id: UUID,
) -> MaterializedCodingEvalTaskPackCase:
    """从内置Archive物化固定Case；同一Run ID存在时只执行严格重开。

    把 Case 的 Archive 变成一个只有单个提交的私有 Git 仓库，步骤与 Evals 模块设计第 6.1 节一致。

    流程：
    1. 重新核验 Pack，取出 Case 与仓库，校验 Git 可执行文件；
    2. 运行根目录与 Pack 资源目录必须互不包含；
    3. `runs_root/<run_id>`已存在时转为`load_materialized_task_pack_case`严格重开；
    4. 读取 Archive，核对字节数与 SHA-256；
    5. 创建 0700 的 Run 目录与 0755 的 Workspace，安全解包，核对许可证与 Review Finding；
    6. 以固定环境执行`git init`、`git add`和一次提交；
    7. 核对提交 ID、树对象 ID、`ls-tree`摘要与文件数，写入`materialization.json`。
    第 5 到 7 步任一失败都会删除本次创建的 Run 目录。

    Args:
        loaded: 调用方提供的已加载 Pack，会被重新核验。
        runs_root: 存放 Run 目录的已存在父目录（Case 目录下的`runs`）；不能包含 Pack 资源目录，
            也不能位于其中。
        git_executable: Git 可执行文件的路径。
        case_id: Case ID。
        run_id: Run ID，Run 目录名为它的字符串形式。

    Returns:
        物化或重开后的结果。

    Raises:
        KernelError: Pack 核验、Case 查找与 Git 校验的错误码同`load_materialized_task_pack_case`；
            运行根目录无法解析或与资源目录互相包含时
            为`eval_task_pack_materialization_path_invalid`；Archive 无效时
            为`eval_task_pack_archive_invalid`；Finding 不匹配时
            为`eval_task_pack_review_oracle_invalid`；Git 命令失败时为`eval_task_pack_git_failed`；
            重建出的提交或树与声明不一致时为`eval_task_pack_source_mismatch`；
            清单过大时为`eval_task_pack_materialization_too_large`；其他文件系统错误
            为`eval_task_pack_materialization_failed`。重开路径的错误码见
            `load_materialized_task_pack_case`。
    """

    # 1. 只信任代码目录里的内置 Pack，并找到 Case 与仓库。
    verified = _checked_pack(loaded)
    pack = verified.manifest
    try:
        case = pack.case(case_id)
        repository = pack.repository(case.repository_id)
    except KeyError:
        raise KernelError("eval_task_pack_case_not_found", "Task Pack Case不存在") from None
    git = _git_executable(git_executable)
    # 2. 运行根目录与 Pack 资源目录必须互不包含，防止 Agent 的修改落进 Pack 资源。
    try:
        root = runs_root.resolve(strict=True)
        resource_root = verified.resource_root
    except (OSError, RuntimeError):
        raise KernelError(
            "eval_task_pack_materialization_path_invalid", "Task Pack路径无效"
        ) from None
    if root == resource_root or root in resource_root.parents or resource_root in root.parents:
        raise KernelError(
            "eval_task_pack_materialization_path_invalid", "Task Pack资源与运行根必须分离"
        )
    # 3. Run 目录已存在（含悬空的符号链接）时只做严格重开，不覆盖。
    run_root = root / str(run_id)
    if run_root.exists() or run_root.is_symlink():
        return load_materialized_task_pack_case(loaded, root, git, case_id, run_id)
    # 4. 读取 Archive 并核对字节数与摘要。
    archive = _resource(
        resource_root,
        repository.archive_file,
        code="eval_task_pack_archive_invalid",
        label="Task Pack Archive",
    )
    body = _read_regular(
        archive,
        _MAX_ARCHIVE_BYTES,
        code="eval_task_pack_archive_invalid",
        label="Task Pack Archive",
    )
    if (
        len(body) != repository.archive_bytes
        or hashlib.sha256(body).hexdigest() != repository.archive_sha256
    ):
        raise KernelError("eval_task_pack_archive_invalid", "Task Pack Archive摘要或大小不一致")

    # 从这里起，任何失败都删除本次新建的 Run 目录；`created`表示 Run 目录确实由本次调用创建。
    created = False
    try:
        os.mkdir(run_root, 0o700)
        created = True
        workspace = run_root / "workspace"
        # 父目录0700维持宿主私有边界；Workspace需允许固定非root容器读取只读挂载。
        _create_workspace_directory(workspace)
        # 5. 安全解包并核对许可证；Review 类 Case 再核对每个 Finding 所指源码行的摘要。
        _extract_archive(archive, workspace, repository)
        _verify_review_oracle(workspace, case)
        # 6. 以固定环境创建唯一的基线提交。
        _create_baseline_commit(git, workspace, repository)
        # 7. 重建出的提交、树、文件清单必须与 Pack 声明一致，然后写入物化清单。
        head = _git_text(_run_git(git, workspace, ("rev-parse", "--verify", "HEAD^{commit}")))
        tree_oid = _git_text(_run_git(git, workspace, ("rev-parse", "--verify", "HEAD^{tree}")))
        tree_sha256, files = _tree_inventory(git, workspace, "HEAD")
        if (
            head != repository.repository.source_revision
            or tree_oid != repository.source_tree_oid
            or tree_sha256 != repository.repository.baseline_tree_sha256
            or files != repository.tracked_files
        ):
            raise KernelError(
                "eval_task_pack_source_mismatch", "Task Pack Archive无法重建固定Git来源"
            )
        manifest = CodingEvalTaskPackMaterialization(
            run_id=run_id,
            pack_id=pack.pack_id,
            pack_version=pack.pack_version,
            pack_sha256=pack.pack_sha256,
            case_id=case.case_id,
            task_id=case.task.task_id,
            task_version=case.task.task_version,
            task_fingerprint=case.task.fingerprint,
            repository_id=repository.repository_id,
            source_revision=repository.repository.source_revision,
            source_tree_oid=repository.source_tree_oid,
            source_archive_sha256=repository.archive_sha256,
            baseline_revision=head,
            baseline_tree_sha256=tree_sha256,
            tracked_files=files,
            archive_bytes=len(body),
            created_at=utc_now(),
        )
        _write_manifest(run_root / "materialization.json", manifest)
        return MaterializedCodingEvalTaskPackCase(run_root, workspace, case, manifest)
    except KernelError:
        if created:
            shutil.rmtree(run_root, ignore_errors=True)
        raise
    except (OSError, RuntimeError, ValueError):
        if created:
            shutil.rmtree(run_root, ignore_errors=True)
        raise KernelError("eval_task_pack_materialization_failed", "Task Pack物化失败") from None
