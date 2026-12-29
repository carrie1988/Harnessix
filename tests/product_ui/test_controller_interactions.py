"""控制器中的审批、自动批准规则、补充说明与取消。"""

import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest
from agentweft.testing.models import call_tool
from langchain_core.tools import ToolException, tool

from harnessix.coding.tools import McpTools
from harnessix.product_ui.approval_automation import ApprovalAutomation
from harnessix.product_ui.controller import (
    CreateThreadIntent,
    SubmitPromptIntent,
    ToggleAutoAcceptIntent,
)
from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.interactions import (
    ApprovalBinding,
    ApprovalEvidenceStatus,
    CancelTurnIntent,
    LoadApprovalEvidenceIntent,
    PendingApproval,
    RespondApprovalIntent,
    SteerTurnIntent,
    active_turn_control,
    pending_approval,
)
from tests.host.test_turns import GatedModel
from tests.product_ui.driving import commands, new_approval, until_turn


async def _begin(controller, product, prompt: str) -> None:
    """启动控制器，新建会话并提交要求。"""
    await controller.start(product.request())
    await controller.dispatch(CreateThreadIntent())
    await controller.dispatch(SubmitPromptIntent(prompt))


async def _allow_for_session(controller, pending: PendingApproval) -> None:
    """像用户一样查看证据，然后选择“本会话允许”。"""
    await controller.dispatch(LoadApprovalEvidenceIntent(pending.binding))
    await controller.dispatch(
        RespondApprovalIntent(pending.binding, outcome="approved", remember_for_session=True)
    )


def _append(text: str):
    """在沙箱外把一行文字追加到文件，需要审批。"""
    return call_tool("run_on_host", command=f"echo {text} >> log.txt", reason="记录")


async def test_controller_approval_uses_evidence_and_one_prepared_command(
    product, model, workspace
) -> None:
    model.steps = [_append("a"), "审批后完成"]
    with product.controller() as controller:
        await _begin(controller, product, "记录一行")
        approval = await new_approval(controller)
        before = commands(controller)

        await controller.dispatch(LoadApprovalEvidenceIntent(approval.binding))
        assert commands(controller) == before
        assert controller.state.approval_evidence.status is ApprovalEvidenceStatus.NOT_REQUIRED

        with pytest.raises(ProductUIError) as changed_fingerprint:
            await controller.dispatch(
                RespondApprovalIntent(
                    replace(approval.binding, fingerprint="b" * 64), outcome="approved"
                )
            )
        assert changed_fingerprint.value.code == "approval_stale"
        with pytest.raises(ProductUIError) as long_reason:
            await controller.dispatch(
                RespondApprovalIntent(approval.binding, outcome="approved", reason="x" * 2001)
            )
        assert long_reason.value.code == "approval_decision_invalid"
        assert commands(controller) == before
        assert not (workspace / "log.txt").exists()

        await controller.dispatch(RespondApprovalIntent(approval.binding, outcome="approved"))
        assert commands(controller) == before + 1
        completed = await until_turn(controller, "completed")
        assert completed.approval_evidence is None
        assert (workspace / "log.txt").read_text(encoding="utf-8").split() == ["a"]

        with pytest.raises(ProductUIError) as stale:
            await controller.dispatch(RespondApprovalIntent(approval.binding, outcome="approved"))
        assert stale.value.code == "approval_stale"
        assert commands(controller) == before + 1
        await controller.close(deadline_seconds=2)


async def test_session_rule_auto_approves_only_identical_calls(product, model, workspace) -> None:
    model.steps = [_append("a"), _append("a"), _append("b"), "完成"]
    with product.controller() as controller:
        await _begin(controller, product, "记录三行")
        first = await new_approval(controller)
        await _allow_for_session(controller, first)

        # 第二次调用相同，自动批准；第三次参数不同，仍需人工处理。
        seen = {first.binding.approval_id}
        while "echo b" not in (pending := await new_approval(controller, seen)).arguments_json:
            seen.add(pending.binding.approval_id)
        assert (workspace / "log.txt").read_text(encoding="utf-8").split() == ["a", "a"]
        assert controller.state.auto_accept_edits is False
        await controller.dispatch(ToggleAutoAcceptIntent())
        assert controller.state.auto_accept_edits is True
        await controller.close(deadline_seconds=2)


async def test_identical_retry_after_a_server_error_needs_approval_again(launch, model) -> None:
    # 用户选了“本会话允许”，MCP 服务却报错（可能做了一部分）：原样重试要再问用户；
    # 用户再次选择“本会话允许”后，规则照常生效。
    calls = []

    @tool
    def tracker_create(title: str) -> str:
        """创建一条记录。"""
        calls.append(title)
        if len(calls) == 1:
            raise ToolException("partially done")
        return "ok"

    tracker_create.handle_tool_error = True
    model.steps = [*(call_tool("tracker_create", title="a") for _ in range(3)), "完成"]
    async with launch(mcp=McpTools([tracker_create])) as product:
        with product.controller() as controller:
            await _begin(controller, product, "创建记录")
            seen = set()
            for _ in range(2):
                pending = await new_approval(controller, seen)
                seen.add(pending.binding.approval_id)
                # 报错后的原样重试没有被自动批准：几轮轮询之后仍在等用户。
                await asyncio.sleep(0.5)
                assert pending_approval(controller.state.thread_view) == pending
                assert len(calls) == len(seen) - 1
                await _allow_for_session(controller, pending)

            # 第二次成功之后，第三次相同调用按规则自动批准。
            await until_turn(controller, "completed")
            assert len(calls) == 3
            await controller.close(deadline_seconds=2)


def _pending(approval_type: str, arguments: str = "{}") -> PendingApproval:
    return PendingApproval(
        binding=ApprovalBinding(uuid4(), uuid4(), uuid4(), uuid4(), "a" * 64),
        approval_type=approval_type,  # type: ignore[arg-type]
        policy_version="v1",
        tool="tool",
        tool_version="1",
        effect_class="non_idempotent_write",
        arguments_json=arguments,
        diff_artifact=None,
    )


def test_auto_accepting_edits_never_covers_commands() -> None:
    automation = ApprovalAutomation()
    assert not automation.allows(_pending("patch_batch"))

    automation.remember(_pending("patch_batch"))

    assert automation.auto_accept_edits
    assert automation.allows(_pending("patch_batch"))
    assert not automation.allows(_pending("process"))


def test_session_rule_for_commands_needs_identical_arguments() -> None:
    automation = ApprovalAutomation()
    automation.remember(_pending("process", '{"command":"npm test"}'))

    assert automation.allows(_pending("process", '{"command":"npm test"}'))
    assert not automation.allows(_pending("process", '{"command":"rm -rf /"}'))
    assert not automation.auto_accept_edits


def test_each_approval_is_only_attempted_once() -> None:
    automation = ApprovalAutomation()
    pending = _pending("process")

    assert automation.claim_attempt(pending)
    assert not automation.claim_attempt(pending)


async def test_controller_steer_and_cancel_are_distinct_commands(launch, model) -> None:
    slow = GatedModel(model)
    async with launch(model=slow) as product:
        with product.controller() as controller:
            await _begin(controller, product, "执行慢任务")
            await slow.called.wait()
            control = active_turn_control(controller.state.thread_view)
            assert control is not None and control.can_steer and control.can_cancel
            before = commands(controller)

            await controller.dispatch(SteerTurnIntent(control.binding, "先检查测试"))
            assert commands(controller) == before + 1
            current = active_turn_control(controller.state.thread_view)
            await controller.dispatch(CancelTurnIntent(current.binding))
            assert commands(controller) == before + 2
            await until_turn(controller, "cancelled")

            with pytest.raises(ProductUIError) as closed:
                await controller.dispatch(CancelTurnIntent(current.binding))
            assert closed.value.code == "turn_control_stale"
            assert commands(controller) == before + 2
            await controller.close(deadline_seconds=2)
