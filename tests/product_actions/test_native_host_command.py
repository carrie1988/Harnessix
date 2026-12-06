"""沙箱外命令host_command（ADR 0113第2.2节）：逐条人工批准、必填理由、如实记为host_guarded。"""

from __future__ import annotations

import os
from pathlib import Path
from uuid import UUID

import pytest

from harnessix.exec_cli import approval_policy
from harnessix.processes.supervisor_capabilities import probe_posix_process_capability
from harnessix.product_actions.native_process import (
    attest_native_process_profile,
    native_process_binding,
    native_process_descriptor,
    native_process_executor_id,
)
from harnessix.product_actions.process_command import decode_host_command
from harnessix.product_runtime.agent_context import _NATIVE_EXECUTION_INSTRUCTIONS
from harnessix.protocol.contracts import PublicApprovalRequestContent
from tests.product_actions.test_native_process_action import _native_case, _result
from tests.product_actions.test_native_process_profile import native_profile

pytestmark = pytest.mark.skipif(os.name != "posix", reason="沙箱外命令只支持POSIX Process Owner")


def host_profile(**overrides: object):
    return native_profile(backend="host", profile_id="host-shell", **overrides)


def test_identity_schema_and_description() -> None:
    profile = host_profile()
    descriptor = native_process_descriptor(profile)
    assert descriptor.name == "host_command.host-shell"
    assert descriptor.version.startswith("harnessix.host-command/v2:")
    assert native_process_executor_id(profile) == "product.host-command.host-shell"
    assert native_process_binding(profile).executor_id == "product.host-command.host-shell"
    assert set(descriptor.input_schema["required"]) == {"cmd", "reason"}
    assert "需要用户批准" in descriptor.description and "没有隔离" in descriptor.description
    assert descriptor.requires_approval


@pytest.mark.parametrize(
    "arguments",
    [
        {"profile": "host-shell", "cmd": "pip install x"},
        {"profile": "host-shell", "cmd": "pip install x", "reason": "  "},
        {"profile": "host-shell", "cmd": "pip install x", "reason": "two\nlines"},
        {"profile": "host-shell", "cmd": "pip install x", "reason": "x" * 501},
        {"profile": "other", "cmd": "pip install x", "reason": "需要联网"},
    ],
)
def test_reason_is_required_and_bounded(arguments: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        decode_host_command("host-shell", arguments)  # type: ignore[arg-type]


def test_attestation_needs_no_boundary_assertion_and_records_host_guarded() -> None:
    reason, attested = attest_native_process_profile(
        host_profile(environment=()),
        probe_posix_process_capability(),
        environ={
            "PATH": "/usr/bin:/bin",
            "HOME": "/home/dev",
            "HTTPS_PROXY": "http://127.0.0.1:7890",
            "MODEL_API_KEY": "secret",
            "HARNESSIX_PRODUCT_CONFIG": "/x",
        },
        secret_names=("MODEL_API_KEY",),
    )
    assert reason == "verified" and attested is not None
    assert (attested.sandbox.level, attested.sandbox.backend, attested.sandbox.network) == (
        "host_guarded",
        "host",
        "full",
    )
    assert attested.native_sandbox is None
    # 沙箱外命令需要联网，继承代理变量；模型凭据与Harnessix变量永不继承。
    assert attested.environment["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert "MODEL_API_KEY" not in attested.environment
    assert "HARNESSIX_PRODUCT_CONFIG" not in attested.environment


def test_headless_auto_mode_never_approves_host_commands() -> None:
    decide = approval_policy("auto")
    content = PublicApprovalRequestContent(
        approval_type="process",
        approval_id=UUID(int=1),
        call_id=UUID(int=2),
        request_fingerprint="a" * 64,
        policy_version="trusted-coding-action/v2",
    )
    assert decide(content, "host_command.host-shell") is None
    assert decide(content, "exec_command.shell") == "approved"


async def test_host_command_runs_only_after_a_human_approval(tmp_path: Path) -> None:
    profile = host_profile()
    async with _native_case(
        tmp_path,
        "echo outside > outside.txt",
        profile,
        environ={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    ) as case:
        # 宿主不自动批准沙箱外命令：轮次停在等待审批。
        assert case.approval.decision is None
        assert case.approval.policy_id == "default.approve-canonical-effect"
        assert not (case.workspace / "outside.txt").exists()
        completed = await case.approve_and_resume()
        result = _result(completed)
        assert result.outcome == "succeeded"
        assert (case.workspace / "outside.txt").read_text(encoding="utf-8") == "outside\n"
        plan = case.router.status(case.approval.plan_id).plan
        assert plan.binding.tool == "host_command.host-shell"
        assert {(item.kind, item.access) for item in plan.resources} == {
            ("process", "execute"),
            ("workspace", "write"),
            ("network", "connect"),
        }


def test_native_instructions_route_requested_commits_through_host_commands() -> None:
    assert "run git add and git commit through host_command" in _NATIVE_EXECUTION_INSTRUCTIONS
    assert "unless the user asks" in _NATIVE_EXECUTION_INSTRUCTIONS
    assert "Never push." in _NATIVE_EXECUTION_INSTRUCTIONS


async def test_an_overdue_host_command_approval_ends_the_turn_on_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Beta Issue #39：审批晚于截止时间（approval_expired）后客户端续跑同一Turn。宿主命令的审批
    此前原样返回等待，exec一直等下去；现在与重启恢复相同，按时限失败收尾，命令不执行。"""
    from datetime import timedelta

    from harnessix.domain.errors import KernelError
    from harnessix.domain.models import ApprovalDecision, ApprovalOutcome
    from harnessix.thread.models import TurnStatus

    async with _native_case(
        tmp_path,
        "echo outside > outside.txt",
        host_profile(),
        environ={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    ) as case:
        thread = await case.agent.store.get_thread(case.thread_id)
        created = thread.turns[-1].created_at
        monkeypatch.setattr(
            "harnessix.thread.approvals.utc_now", lambda: created + timedelta(days=1)
        )
        with pytest.raises(KernelError) as late:
            await case.agent.reply_approval(
                case.thread_id,
                case.turn_id,
                case.approval.approval_id,
                fingerprint=case.approval.request_fingerprint,
                decision=ApprovalDecision(outcome=ApprovalOutcome.APPROVED, actor="late"),
            )
        assert late.value.code == "approval_expired"
        finished = await case.agent.resume_turn(case.thread_id, case.turn_id)
        assert finished.status is TurnStatus.FAILED
        assert finished.error is not None and finished.error.code == "time_budget_exceeded"
        assert not (case.workspace / "outside.txt").exists()
        # 计划从未获批：系统拒绝，调用记为未执行，而不是未知效果。
        result = _result(finished)
        assert result.outcome == "cancelled"
        assert result.error is not None and result.error.code == "time_budget_exceeded"
        assert case.router.status(case.approval.plan_id).state == "denied"


async def test_a_denial_message_from_a_host_command_gets_no_sandbox_hint(tmp_path: Path) -> None:
    """沙箱外的命令即使输出里有Operation not permitted，也不提示改用沙箱外执行（ADR 0176）。"""
    from harnessix.trusted_actions.sandbox_denial import SANDBOX_DENIAL_HINT

    async with _native_case(
        tmp_path,
        "echo 'mkdir: /x: Operation not permitted' >&2; exit 1",
        host_profile(),
        environ={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    ) as case:
        result = _result(await case.approve_and_resume())
    assert result.error is not None and result.error.code == "process_nonzero_exit"
    assert "non-zero status" in result.error.message
    assert SANDBOX_DENIAL_HINT not in result.error.message
