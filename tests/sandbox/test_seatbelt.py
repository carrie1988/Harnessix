"""Seatbelt策略翻译（ADR 0111第2.3–2.5节）：结构、参数化与规则顺序。

真实执行只能在未被沙箱化的普通终端验证（见test_native_sandbox_action.py）。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from harnessix.domain.errors import KernelError
from harnessix.sandbox.native_policy import NativeSandboxFacts, build_native_sandbox_policy
from harnessix.sandbox.seatbelt import SEATBELT_EXECUTABLE, seatbelt_argv, seatbelt_policy

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="原生进程沙箱只在Linux与macOS上提供，策略与参数全是POSIX路径"
)

HOME = Path("/Users/dev")
WORKSPACE = HOME / "src/app"


def _policy(**overrides: object):
    values: dict[str, object] = {
        "backend": "seatbelt",
        "home": HOME,
        "workspace": WORKSPACE,
        "workspace_mode": "read_write",
        "private_tmp": HOME / "Library/Caches/harnessix/sandbox/x/tmp",
        "private_cache": HOME / "Library/Caches/harnessix/sandbox/x/cache",
        "git_directories": (WORKSPACE / ".git",),
        "blocked_loopback_ports": (7890, 7892),
    }
    return build_native_sandbox_policy(NativeSandboxFacts(**(values | overrides)))  # type: ignore[arg-type]


def test_paths_only_travel_as_parameters() -> None:
    hostile = Path('/Users/dev/src/we")(allow default)(x "')
    policy = _policy(write_roots=(hostile,))
    text, parameters = seatbelt_policy(policy)
    assert "/Users/dev" not in text and "(allow default)" not in text
    writable = [item for item in parameters if item.startswith("-DWRITABLE_")]
    assert writable == [
        f"-DWRITABLE_{index}={root}" for index, root in enumerate(policy.writable_roots)
    ]
    assert f"-DWRITABLE_{policy.writable_roots.index(str(hostile))}={hostile}" in parameters


def test_rule_order_lets_protections_override_grants() -> None:
    text, parameters = seatbelt_policy(_policy())
    lines = text.splitlines()

    def index(fragment: str) -> int:
        return next(number for number, line in enumerate(lines) if fragment in line)

    assert lines[:2] == ["(version 1)", "(deny default)"]
    assert index("(allow file-read*)") < index("(deny file-read-data file-read-xattr (require-all")
    assert index("(allow file-write* (subpath") < index("(deny file-write* (subpath")
    assert index('(allow network-outbound (remote ip "localhost:*"))') < index(
        '(deny network-outbound (remote ip "localhost:7890"))'
    )
    assert '(remote ip "localhost:7892")' in text
    assert "vnode-type REGULAR-FILE" in text
    assert "SecurityServer" not in text and "launchservicesd" not in text
    denied = [item for item in parameters if item.startswith("-DDENIED_")]
    assert any(item.endswith("/Users/dev/.ssh") for item in denied)
    assert any(item.endswith("/Users/dev/Library/Keychains") for item in denied)
    assert any(item.startswith("-DREAD_ONLY_0=") and item.endswith("/.git") for item in parameters)


def test_workspace_skills_are_readable_but_not_writable_inside_the_denied_directory() -> None:
    """仓库Skill目录只读可见（ADR 0205）：读取的拒绝规则把它排除在外，写入的拒绝规则不排除。"""
    policy = _policy()
    text, parameters = seatbelt_policy(policy)
    assert [item for item in parameters if item.startswith("-DVISIBLE_")] == [
        f"-DVISIBLE_0={WORKSPACE / '.harnessix/skills'}",
        f"-DVISIBLE_PARENT_0={WORKSPACE / '.harnessix'}",
    ]
    denied = " ".join(
        f'(subpath (param "DENIED_{index}"))' for index in range(len(policy.denied_paths))
    )
    visible = '(subpath (param "VISIBLE_0"))'
    lines = text.splitlines()
    assert f"(deny file-write* {denied})" in lines
    assert (
        f"(deny file-read-data file-read-xattr (require-all (require-any {denied})"
        f" (require-not (require-any {visible}))))"
    ) in lines
    # 上级目录`.harnessix`只放开属性查询（逐级解析路径的程序需要），不放开列目录。
    assert (
        f"(deny file-read-metadata (require-all (require-any {denied})"
        f' (require-not (require-any {visible} (literal (param "VISIBLE_PARENT_0"))))))'
    ) in lines
    assert not any(line.startswith("(allow ") and "VISIBLE" in line for line in lines)
    assert not any(line.startswith("(deny file-read* ") and "DENIED" in line for line in lines)
    # `.env`规则仍在其后：Skill目录里的`.env*`照样读不到。
    assert lines.index(f"(deny file-write* {denied})") < next(
        number for number, line in enumerate(lines) if "vnode-type REGULAR-FILE" in line
    )


@pytest.mark.skipif(
    sys.platform != "darwin" or not os.path.exists(SEATBELT_EXECUTABLE),
    reason="策略文本只能由macOS的sandbox-exec编译",
)
@pytest.mark.parametrize("visible", [True, False])
def test_generated_policy_text_compiles_on_macos(visible: bool) -> None:
    """系统能编译生成的策略文本：规则名或语法写错时sandbox-exec以65退出并指出位置。

    在已被沙箱化的进程里（如Claude会话内）编译通过后套用会被系统拒绝（退出码71，
    `sandbox_apply`），这同样说明编译通过；规则是否按预期生效由真实沙箱测试验证。
    """
    policy = _policy()
    if not visible:
        policy = policy.model_copy(update={"read_only_visible_paths": ()})
    completed = subprocess.run(
        seatbelt_argv(policy, command=("/usr/bin/true",)),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0 or "sandbox_apply" in completed.stderr, completed.stderr


def test_policy_without_visible_paths_denies_reading_and_writing_in_one_rule() -> None:
    policy = _policy()
    bare = policy.model_copy(update={"read_only_visible_paths": ()})
    text, parameters = seatbelt_policy(bare)
    assert "(deny file-read* file-write* (subpath" in text
    assert "require-not" not in text
    assert not any(item.startswith("-DVISIBLE_") for item in parameters)


def test_every_deny_rule_comes_after_every_allow_rule() -> None:
    """SBPL以最后匹配为准；任何放行规则排在拒绝之后都会覆盖拒绝（macOS实测）。"""

    text, _ = seatbelt_policy(_policy())
    lines = text.splitlines()
    allows = [number for number, line in enumerate(lines) if line.startswith("(allow ")]
    denies = [
        number
        for number, line in enumerate(lines)
        if line.startswith("(deny ") and line != "(deny default)"
    ]
    assert denies and max(allows) < min(denies)
    assert lines[-1] == '(deny network-outbound (remote ip "localhost:7892"))'


def test_env_override_and_read_only_mode_change_rules() -> None:
    text, parameters = seatbelt_policy(_policy(allow_workspace_env_files=True))
    assert "vnode-type REGULAR-FILE" not in text
    _, read_only = seatbelt_policy(_policy(workspace_mode="read_only"))
    assert f"-DWRITABLE_0={WORKSPACE}" not in read_only
    assert [item for item in read_only if item.startswith("-DREAD_ONLY_")] == [
        f"-DREAD_ONLY_0={WORKSPACE}"
    ]


def test_argv_shape_and_limits() -> None:
    argv = seatbelt_argv(_policy(), command=("/bin/zsh", "-lc", "echo hi"))
    assert argv[:2] == ("/usr/bin/sandbox-exec", "-p")
    assert argv[-3:] == ("/bin/zsh", "-lc", "echo hi")
    assert len(argv) <= 128
    with pytest.raises(KernelError):
        seatbelt_argv(_policy(backend="bubblewrap", blocked_loopback_ports=()), command=("x",))
