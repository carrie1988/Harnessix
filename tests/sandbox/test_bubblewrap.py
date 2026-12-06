"""bubblewrap参数翻译与启动准备（ADR 0111第2.3节）。"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from harnessix.domain.errors import KernelError
from harnessix.processes.supervision_contracts import ProcessSpec
from harnessix.sandbox.bubblewrap import (
    PROCESS_ARGV_LIMIT,
    BubblewrapMasks,
    bubblewrap_argv,
    denied_path_masks,
    prepare_private_directories,
    workspace_env_files,
)
from harnessix.sandbox.native_contracts import NativeSandboxPolicy
from harnessix.sandbox.native_policy import NativeSandboxFacts, build_native_sandbox_policy

posix_only = pytest.mark.skipif(
    os.name == "nt", reason="原生进程沙箱只在Linux与macOS上提供，策略与参数全是POSIX路径"
)


def _policy(root: Path, **overrides: object) -> NativeSandboxPolicy:
    home = root / "home"
    workspace = home / "src/app"
    (workspace / ".git").mkdir(parents=True, exist_ok=True)
    values: dict[str, object] = {
        "backend": "bubblewrap",
        "home": home,
        "workspace": workspace,
        "workspace_mode": "read_write",
        "private_tmp": home / ".cache/harnessix/sandbox/x/tmp",
        "private_cache": home / ".cache/harnessix/sandbox/x/cache",
        "git_directories": (workspace / ".git",),
    }
    return build_native_sandbox_policy(NativeSandboxFacts(**(values | overrides)))  # type: ignore[arg-type]


def _pairs(argv: tuple[str, ...], flag: str, arity: int = 2) -> list[tuple[str, ...]]:
    return [
        tuple(argv[index + 1 : index + 1 + arity])
        for index, item in enumerate(argv)
        if item == flag
    ]


def test_argv_limit_matches_process_spec() -> None:
    assert ProcessSpec.model_fields["argv"].metadata[0].max_length == PROCESS_ARGV_LIMIT


@posix_only
def test_translation_orders_mounts_so_protections_win(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    masks = BubblewrapMasks(directories=(str(tmp_path / "home/.ssh"),), files=())
    argv = bubblewrap_argv(
        policy,
        executable="/usr/bin/bwrap",
        command=("/bin/sh", "-c", "true"),
        masks=masks,
        env_files=(str(Path(policy.workspace) / ".env"),),
        hidden_roots=("/tmp", "/run"),
    )
    assert argv[:6] == (
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
    )
    assert argv[-6:] == ("--chdir", policy.workspace, "--", "/bin/sh", "-c", "true")
    order = [argv.index(item) for item in ("--ro-bind", "--dev", "--tmpfs", "--bind")]
    assert order == sorted(order)
    binds = _pairs(argv, "--bind")
    assert {source for source, _ in binds} == set(policy.writable_roots)
    ro = _pairs(argv, "--ro-bind")
    assert ro[0] == ("/", "/")
    git_index = argv.index(str(Path(policy.workspace) / ".git"))
    assert git_index > max(argv.index(root) for root in policy.writable_roots)
    assert (policy.private_cache + "/.empty", str(tmp_path / "home/.ssh")) in ro
    assert ("/dev/null", str(Path(policy.workspace) / ".env")) in ro
    assert _pairs(argv, "--tmpfs", 1) == [("/tmp",), ("/run",)]


@posix_only
def test_overflow_fails_closed_with_distinct_reasons(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    command = ("/bin/sh", "-c", "true")
    many = BubblewrapMasks(files=tuple(f"/x/{index}" for index in range(60)))
    with pytest.raises(KernelError) as error:
        bubblewrap_argv(policy, executable="/b", command=command, masks=many)
    assert error.value.code == "sandbox_policy_too_large"
    env_files = tuple(f"/w/{index}/.env" for index in range(40))
    with pytest.raises(KernelError) as error:
        bubblewrap_argv(
            policy, executable="/b", command=command, masks=BubblewrapMasks(), env_files=env_files
        )
    assert error.value.code == "workspace_secret_files_unmaskable"


@posix_only
def test_seatbelt_policy_is_rejected(tmp_path: Path) -> None:
    policy = _policy(tmp_path, backend="seatbelt")
    with pytest.raises(KernelError):
        bubblewrap_argv(policy, executable="/b", command=("x",), masks=BubblewrapMasks())


@posix_only
def test_only_existing_denied_paths_are_masked_by_real_target(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".aws").mkdir(parents=True)
    (home / ".netrc").write_text("machine x")
    dotfiles = tmp_path / "dotfiles/ssh"
    dotfiles.mkdir(parents=True)
    (home / ".ssh").symlink_to(dotfiles)
    masks = denied_path_masks(_policy(tmp_path))
    assert str((home / ".aws").resolve()) in masks.directories
    assert str(dotfiles.resolve()) in masks.directories
    assert masks.files == (str((home / ".netrc").resolve()),)
    assert not any(".kube" in item for item in masks.directories)


@posix_only
def test_nested_denied_paths_keep_only_the_outermost_mask(tmp_path: Path) -> None:
    """外层遮盖已隐藏内层；再遮盖内层会让bwrap在只读空目录里建挂载点而启动失败。"""
    home = tmp_path / "home"
    runtime = home / ".harnessix/workspaces/abc/runtime"
    runtime.mkdir(parents=True)
    (home / ".harnessix/config.json").write_text("{}")
    elsewhere = tmp_path / "state"
    elsewhere.mkdir()
    policy = _policy(
        tmp_path,
        protected_paths=(runtime, home / ".harnessix/config.json", elsewhere),
    )
    masks = denied_path_masks(policy)
    assert masks.directories == tuple(
        sorted((str((home / ".harnessix").resolve()), str(elsewhere.resolve())))
    )
    assert masks.files == ()


def _null_masked(argv: tuple[str, ...]) -> list[str]:
    return [target for source, target in _pairs(argv, "--ro-bind") if source == "/dev/null"]


@posix_only
def test_env_files_in_the_hidden_part_of_a_masked_directory_get_no_mount(tmp_path: Path) -> None:
    """被整体遮盖的目录里的`.env`已经读不到；再给它挂`/dev/null`，挂载点在只读空目录里建不出来。

    0.10.0b64及以前，工作区`.harnessix`下有`.env*`时bwrap报`Can't mkdir parents`，沙箱内的每条
    命令都无法启动。只读可见的Skill目录里的`.env*`是例外：它们重新可读，照常遮盖。
    """
    policy = _policy(tmp_path)
    workspace = Path(policy.workspace)
    skill = workspace / ".harnessix/skills/style"
    skill.mkdir(parents=True)
    (skill / ".env.example").write_text("KEY=\n")
    (workspace / ".harnessix/notes").mkdir()
    (workspace / ".harnessix/notes/.env").write_text("SECRET=1\n")
    (workspace / ".harnessix/.env").write_text("SECRET=1\n")
    (workspace / ".env").write_text("SECRET=1\n")
    masks = denied_path_masks(policy)
    assert str(workspace / ".harnessix") in masks.directories
    env_files = workspace_env_files(workspace, git=None)
    assert len(env_files) == 4

    argv = bubblewrap_argv(
        policy,
        executable="/usr/bin/bwrap",
        command=("/bin/true",),
        masks=masks,
        env_files=env_files,
    )

    assert _null_masked(argv) == [str(workspace / ".env"), str(skill / ".env.example")]


@posix_only
def test_workspace_skills_are_bound_back_read_only_over_the_masked_directory(
    tmp_path: Path,
) -> None:
    """仓库Skill目录在沙箱内只读可见（ADR 0205）；`.harnessix`的其余内容仍然读不到。

    0.10.0b64及以前整个`.harnessix`被换成空目录：已提交的Skill在沙箱内的Git里显示为已删除，
    Skill自带的脚本在沙箱内运行不了。
    """
    policy = _policy(tmp_path)
    state = Path(policy.workspace) / ".harnessix"
    (state / "skills/style/scripts").mkdir(parents=True)
    (state / "other").mkdir()
    masks = denied_path_masks(policy)
    assert masks.visible == (str(state / "skills"),)

    argv = bubblewrap_argv(policy, executable="/usr/bin/bwrap", command=("/bin/true",), masks=masks)

    start = argv.index("--tmpfs", argv.index("--bind"))
    assert argv[start : start + 7] == (
        "--tmpfs",
        str(state),
        "--ro-bind",
        str(state / "skills"),
        str(state / "skills"),
        "--remount-ro",
        str(state),
    )
    assert (policy.private_cache + "/.empty", str(state)) not in _pairs(argv, "--ro-bind")
    assert str(state / "other") not in argv


@posix_only
@pytest.mark.parametrize("shape", ["missing", "skills_symlink", "state_symlink", "skills_file"])
def test_skills_that_are_missing_or_reached_through_a_symlink_stay_masked(
    tmp_path: Path, shape: str
) -> None:
    """只有真实存在、路径上没有符号链接的Skill目录才露出；其余情况整个目录照旧遮盖。"""
    policy = _policy(tmp_path)
    state = Path(policy.workspace) / ".harnessix"
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "skills").mkdir(parents=True)
    if shape == "state_symlink":
        state.symlink_to(elsewhere, target_is_directory=True)
    else:
        state.mkdir()
    if shape == "skills_symlink":
        (state / "skills").symlink_to(elsewhere / "skills", target_is_directory=True)
    if shape == "skills_file":
        (state / "skills").write_text("not a directory")

    masks = denied_path_masks(policy)

    assert masks.visible == ()
    masked = str(elsewhere.resolve()) if shape == "state_symlink" else str(state)
    argv = bubblewrap_argv(policy, executable="/usr/bin/bwrap", command=("/bin/true",), masks=masks)
    assert (policy.private_cache + "/.empty", masked) in _pairs(argv, "--ro-bind")
    assert "--remount-ro" not in argv


@posix_only
def test_private_tmp_is_emptied_before_each_command(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    prepare_private_directories(policy)
    leftover = Path(policy.private_tmp) / "leftover"
    leftover.write_text("x")
    prepare_private_directories(policy)
    assert list(Path(policy.private_tmp).iterdir()) == []
    assert (Path(policy.private_cache) / ".empty").is_dir()


def _layout(workspace: Path) -> None:
    for relative in (
        ".env",
        "svc/.env.local",
        "svc/.ENV.prod",
        "node_modules/pkg/.env",
        "deep/a/b/c/d/e/f/g/h/i/.env",
    ):
        path = workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("SECRET=1\n")
    (workspace / ".env.d").mkdir()
    (workspace / ".venv-like/.env").mkdir(parents=True)  # 名为.env的虚拟环境目录不遮盖
    (workspace / ".envrc").write_text("use nix\n")


def test_walk_finds_env_files_but_skips_dependencies_and_directories(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _layout(workspace)
    found = workspace_env_files(workspace, git=None)
    assert found == tuple(
        sorted(str(workspace / item) for item in (".env", "svc/.env.local", "svc/.ENV.prod"))
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="需要git")
def test_git_listing_covers_tracked_untracked_and_ignored(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _layout(workspace)
    (workspace / ".gitignore").write_text(".env*\nnode_modules/\n")
    git = Path(shutil.which("git") or "git")
    subprocess.run([str(git), "init", "-q", str(workspace)], check=True)
    found = workspace_env_files(workspace, git=git)
    assert str(workspace / ".env") in found
    assert str(workspace / "svc/.env.local") in found
    assert str(workspace / "deep/a/b/c/d/e/f/g/h/i/.env") in found
    assert not any("node_modules" in item for item in found)
    assert not any(item.endswith(".envrc") for item in found)


def _git_repository(root: Path) -> Path:
    git = Path(shutil.which("git") or "git")
    subprocess.run([str(git), "init", "-q", str(root)], check=True)
    return git


@pytest.mark.skipif(shutil.which("git") is None, reason="需要git")
def test_git_listing_in_a_repository_subdirectory_finds_the_workspace_env_files(
    tmp_path: Path,
) -> None:
    """monorepo里的子目录工作区：status的路径相对仓库根，去掉工作区前缀后才落在工作区内。

    0.10.0b63及以前直接拼到工作区下，未跟踪与被忽略的`.env`全部漏掉，沙箱里的命令可以读到。
    """
    repository = tmp_path / "mono"
    workspace = repository / "服务 a"
    _layout(workspace)
    (workspace / "tracked").mkdir()
    (workspace / "tracked/.env.example").write_text("KEY=\n")
    (repository / "other").mkdir()
    (repository / "other/.env").write_text("SECRET=1\n")
    (repository / ".gitignore").write_text(".env\n.env.local\nnode_modules/\n")
    git = _git_repository(repository)
    subprocess.run([str(git), "-C", str(workspace), "add", "tracked/.env.example"], check=True)

    found = workspace_env_files(workspace, git=git)

    expected = (
        ".env",  # 被忽略
        "svc/.env.local",  # 被忽略
        "svc/.ENV.prod",  # 未跟踪
        "deep/a/b/c/d/e/f/g/h/i/.env",  # 被忽略，超出目录遍历的深度
        "tracked/.env.example",  # 已跟踪
    )
    assert found == tuple(sorted(str(workspace / item) for item in expected))


@pytest.mark.skipif(shutil.which("git") is None, reason="需要git")
def test_workspace_ignored_by_the_enclosing_repository_is_walked(tmp_path: Path) -> None:
    """工作区本身被外层仓库忽略时，Git把其下每个子目录当作整体被忽略的目录，改用目录遍历。"""
    repository = tmp_path / "home"
    workspace = repository / "scratch/app"
    _layout(workspace)
    (repository / ".gitignore").write_text("scratch/\n")
    git = _git_repository(repository)

    found = workspace_env_files(workspace, git=git)

    assert found == workspace_env_files(workspace, git=None)
    assert str(workspace / "svc/.env.local") in found
