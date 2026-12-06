"""各通道的保护名称来自同一份定义（ADR 0206）：逐通道固定现行判定，任何一处漂移都会失败。

期望值取自集中定义之前的`main`（b3f5ccc5）：读取工具、补丁写目标、补丁规划、补丁合同、原生沙箱与
Skill来源对同一批名称的判定。通道之间的差异（例如`.envrc`读取放行、补丁拒绝）是现行范围，
改变它要另立决定，并同时改这里的期望。
"""

from __future__ import annotations

import pytest

from harnessix.delivery.contracts import _touches_protected_component
from harnessix.delivery.patch_path_denial import protected_path_reason
from harnessix.skills.runtime import SkillRegistry
from harnessix.tools.contracts import ReadToolError
from harnessix.tools.workspace import PatchTargetPolicy, WorkspaceReadPolicy
from harnessix.workspace.protected_name_contracts import (
    PATCH_CONTRACT_PROTECTED_NAMES,
    READ_DENIED_NAMES,
    SANDBOX_DENIED_WORKSPACE_PATHS,
    SANDBOX_READ_ONLY_VISIBLE_WORKSPACE_PATHS,
    is_env_file_name,
)

# 通道名：读取工具、补丁写目标策略、补丁规划（含给模型的拒绝说明）、补丁合同、原生沙箱、Skill来源。
READ = "read"
PATCH_TARGET = "patch_target"
PATCH_PLAN = "patch_plan"
PATCH_CONTRACT = "patch_contract"
SANDBOX = "sandbox"
SKILL = "skill"

# 名称（作为`dir/<名称>`的末段）→ 拒绝它的通道。
EXPECTED_DENIALS: dict[str, set[str] | frozenset[str]] = {
    ".agents": {PATCH_PLAN, PATCH_CONTRACT},
    ".aws": {READ, PATCH_TARGET, PATCH_PLAN, SKILL},
    ".codex": {READ, PATCH_TARGET, PATCH_PLAN, PATCH_CONTRACT},
    ".ENV": {READ, PATCH_TARGET, PATCH_PLAN, PATCH_CONTRACT, SANDBOX, SKILL},
    ".env": {READ, PATCH_TARGET, PATCH_PLAN, PATCH_CONTRACT, SANDBOX, SKILL},
    ".env.local": {READ, PATCH_TARGET, PATCH_PLAN, PATCH_CONTRACT, SANDBOX, SKILL},
    ".Env.Production": {READ, PATCH_TARGET, PATCH_PLAN, PATCH_CONTRACT, SANDBOX, SKILL},
    ".env_backup": {PATCH_PLAN, PATCH_CONTRACT},
    ".environment": {PATCH_PLAN, PATCH_CONTRACT},
    ".envrc": {PATCH_PLAN, PATCH_CONTRACT},
    ".GIT": {READ, PATCH_TARGET, PATCH_PLAN, PATCH_CONTRACT, SKILL},
    ".git": {READ, PATCH_TARGET, PATCH_PLAN, PATCH_CONTRACT, SKILL},
    ".gitattributes": {PATCH_PLAN, PATCH_CONTRACT},
    ".gitignore": frozenset(),
    ".gitmodules": {PATCH_PLAN, PATCH_CONTRACT},
    ".gnupg": {READ, PATCH_TARGET, PATCH_PLAN, SKILL},
    ".harnessix": {READ, PATCH_TARGET, PATCH_PLAN, PATCH_CONTRACT},
    ".lfsconfig": {PATCH_PLAN, PATCH_CONTRACT},
    ".ssh": {READ, PATCH_TARGET, PATCH_PLAN, SKILL},
    "a.p12": {READ, SKILL},
    "a.pfx": {READ, SKILL},
    "cert.PEM": {READ, SKILL},
    "env": frozenset(),
    "id_dsa": {READ, PATCH_TARGET, PATCH_PLAN, SKILL},
    "id_ecdsa": {READ, PATCH_TARGET, PATCH_PLAN, SKILL},
    "id_ed25519": {READ, PATCH_TARGET, PATCH_PLAN, SKILL},
    "ID_RSA": {READ, PATCH_TARGET, PATCH_PLAN, SKILL},
    "id_rsa": {READ, PATCH_TARGET, PATCH_PLAN, SKILL},
    "id_rsa.pub": frozenset(),
    "keys": frozenset(),
    "README.md": frozenset(),
    "server.key": {READ, SKILL},
    "src": frozenset(),
    "x.env": frozenset(),
}


def _read_denied(policy: WorkspaceReadPolicy, path: str) -> bool:
    try:
        policy.parts(path)
    except ReadToolError:
        return True
    return False


def _denying_channels(name: str) -> set[str]:
    path = f"dir/{name}"
    decisions = {
        READ: _read_denied(WorkspaceReadPolicy(), path),
        PATCH_TARGET: _read_denied(PatchTargetPolicy(), path),
        PATCH_PLAN: protected_path_reason(path, "posix") is not None,
        PATCH_CONTRACT: _touches_protected_component([path]),
        SANDBOX: is_env_file_name(name),
        SKILL: SkillRegistry._sensitive_path(path),
    }
    return {channel for channel, denied in decisions.items() if denied}


@pytest.mark.parametrize("name", sorted(EXPECTED_DENIALS))
def test_every_channel_keeps_its_current_decision(name):
    assert _denying_channels(name) == set(EXPECTED_DENIALS[name])


def test_name_sets_that_persisted_data_depends_on_keep_their_values():
    """读取名称进入工作区`scope`摘要与读取工具版本，合同名称用于校验已保存的计划，沙箱的两组路径
    进入沙箱策略摘要：取值与顺序都不能变。"""
    assert (
        WorkspaceReadPolicy().scope_fields()["denied_names"]
        == sorted(READ_DENIED_NAMES)
        == [
            ".aws",
            ".codex",
            ".env",
            ".git",
            ".gnupg",
            ".harnessix",
            ".ssh",
            "id_dsa",
            "id_ecdsa",
            "id_ed25519",
            "id_rsa",
        ]
    )
    assert PATCH_CONTRACT_PROTECTED_NAMES == {
        ".agents",
        ".codex",
        ".git",
        ".gitattributes",
        ".gitmodules",
        ".harnessix",
        ".lfsconfig",
    }
    assert SANDBOX_DENIED_WORKSPACE_PATHS == (".harnessix",)
    assert SANDBOX_READ_ONLY_VISIBLE_WORKSPACE_PATHS == (".harnessix/skills",)
