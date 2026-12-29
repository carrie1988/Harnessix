"""以真实的产品服务与公共SDK验证Harbor侧协议驱动，只有模型是写好的。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from agentweft.testing.models import call_tool

from harnessix.protocol.contracts import ProtocolLimits, PublicBudget, PublicEvent
from harnessix.sdk.agent_client import AgentClient, AgentSDKError, InProcessAgentTransport
from integrations.harbor import protocol_runner
from integrations.harbor.protocol_runner import drive_protocol_trial
from tests.product_ui.driving import SlowModel

# 让任务停在执行命令时的时限，秒；要大于启动对话与第一次模型回复所需的时间。
_CUT_OFF_S = 2.0


def budget(timeout: float = 15.0) -> PublicBudget:
    return PublicBudget(
        max_steps=4,
        max_tokens=50_000,
        timeout_seconds=timeout,
        max_output_chars=4096,
        max_tool_calls_per_step=4,
    )


async def drive(client: AgentClient, workspace: Path, **options: object) -> dict:
    """在工作区上执行一次试次。"""
    options = {"budget": budget(), "instruction": "PRIVATE-INSTRUCTION", **options}
    return await drive_protocol_trial(client, workspace=str(workspace), trial_id=uuid4(), **options)


def kinds(events: list[PublicEvent]) -> list[str]:
    return [event.data.item.content.kind for event in events if event.data.type == "item_finished"]


async def test_a_completed_turn_leaves_a_receipt_without_any_text(product, model) -> None:
    model.steps = [call_tool("ls", path=str(product.workspace)), "PRIVATE-REPLY"]
    events: list[PublicEvent] = []
    async with product.connected() as client:
        receipt = await drive(client, product.workspace, save=events.append)
    assert receipt["reason"] == receipt["turn_status"] == "completed"
    assert receipt["turn_terminal_confirmed"] and receipt["protocol_evidence_complete"]
    assert receipt["cost_completeness"] == "unknown"
    assert (receipt["model_steps"], receipt["input_tokens"], receipt["output_tokens"]) == (
        2,
        20,
        10,
    )
    assert receipt["tool_results_succeeded"] == 1
    assert receipt["final_assistant_sha256"] == hashlib.sha256(b"PRIVATE-REPLY").hexdigest()
    assert "PRIVATE-" not in json.dumps(receipt)
    assert kinds(events) == ["user_message", "tool_call", "tool_result", "assistant_message"]
    assert events[-1].data.status == "completed"


@pytest.mark.parametrize(
    ("mode", "tool", "approved"),
    [("manual", "write", False), ("auto-edit", "write", True), ("auto", "host", False)],
)
async def test_approvals_follow_the_headless_policy(product, model, mode, tool, approved) -> None:
    """人不在场时策略不能批准的审批，让试次以需要人工介入结束，操作不执行。"""
    made = product.workspace / "made.txt"
    calls = {
        "write": call_tool("write_file", file_path=str(made), content="x"),
        "host": call_tool("run_on_host", command=f"touch {made}", reason="r"),
    }
    model.steps = [calls[tool], "完成"]
    events: list[PublicEvent] = []
    async with product.connected() as client:
        receipt = await drive(client, product.workspace, approval_mode=mode, save=events.append)
    assert receipt["reason"] == ("completed" if approved else "intervention_required")
    assert receipt["auto_approvals"] == (1 if approved else 0)
    assert receipt["approval_mode"] == mode
    assert made.exists() is approved
    # 取消后仍读到Turn结束：摘要与事件都完整。
    assert receipt["turn_terminal_confirmed"] and receipt["protocol_evidence_complete"]
    assert events[-1].data.status == ("completed" if approved else "cancelled")


async def test_events_survive_a_trial_cut_off_by_its_deadline(product, model) -> None:
    """时限到时命令还在运行：命令被终止，已经发生的步骤与取消的结果都在事件里。"""
    model.steps = [call_tool("execute", command="sleep 60")]
    events: list[PublicEvent] = []
    async with product.connected() as client:
        receipt = await drive(
            client, product.workspace, budget=budget(_CUT_OFF_S), save=events.append
        )
    assert receipt["reason"] == "deadline_exceeded"
    assert receipt["turn_terminal_confirmed"] and receipt["protocol_evidence_complete"]
    assert receipt["model_steps"] == 1 and receipt["input_tokens"] == 10
    assert kinds(events) == ["user_message", "tool_call", "tool_result"]


async def test_events_are_saved_while_the_turn_is_still_running(launch, model) -> None:
    """试次进程随时可能被终止，事件不能等到最后才写。"""
    model.steps = ["来不及说完"]
    events: list[PublicEvent] = []
    calling = asyncio.Event()

    def save(event: PublicEvent) -> None:
        events.append(event)
        if event.data.type == "turn_state_changed" and event.data.status == "calling_model":
            calling.set()

    async with launch(model=SlowModel(model, 30)) as product, product.connected() as client:
        trial = asyncio.create_task(drive(client, product.workspace, save=save))
        async with asyncio.timeout(10):
            await calling.wait()
        assert "user_message" in kinds(events)
        trial.cancel()
        with pytest.raises(asyncio.CancelledError):
            await trial
    assert events[-1].data.status == "cancelled"


async def test_model_relay_forwards_loopback_port_to_target() -> None:
    async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"pong:" + await reader.readline())
        await writer.drain()
        writer.close()

    upstream = await asyncio.start_server(echo, "127.0.0.1", 0)
    target = upstream.sockets[0].getsockname()[1]
    (relay,) = await protocol_runner._start_relays([f"127.0.0.1:0=127.0.0.1:{target}"])
    port = relay.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"ping\n")
        await writer.drain()
        assert await reader.read() == b"pong:ping\n"
        writer.close()
    finally:
        relay.close()
        upstream.close()
    with pytest.raises(ValueError):
        await protocol_runner._start_relays([f"0.0.0.0:0=127.0.0.1:{target}"])


async def test_trial_deadline_covers_initialize_without_restarting_agent() -> None:
    class StalledClient:
        calls = 0

        async def initialize(self):
            self.calls += 1
            await asyncio.Event().wait()

    client = StalledClient()
    receipt = await drive_protocol_trial(
        client, workspace="/app", instruction="task", budget=budget(0.01), trial_id=uuid4()
    )
    assert receipt["reason"] == "deadline_exceeded"
    assert receipt["input_tokens"] is None
    assert client.calls == 1


async def test_server_that_never_initializes_is_unavailable_not_agent_failure() -> None:
    class ClosedServer:
        async def initialize(self):
            raise AgentSDKError("server_closed", "App Server输出流已经关闭")

    receipt = await drive_protocol_trial(
        ClosedServer(), workspace="/app", instruction="task", budget=budget(5), trial_id=uuid4()
    )
    assert receipt["reason"] == "server_unavailable"
    assert receipt["turn_terminal_confirmed"] is False


async def test_oversized_event_pages_are_reread_in_smaller_pages(product, model) -> None:
    """事件页超过协商的消息上限时服务端拒绝整页，不能因此丢掉试次。"""
    reply = "R" * 1500
    model.steps = [reply]
    server = product.server(limits=ProtocolLimits(max_message_bytes=4096))
    events: list[PublicEvent] = []
    async with AgentClient(InProcessAgentTransport(server)) as client:
        receipt = await drive(client, product.workspace, save=events.append)
    assert receipt["reason"] == "completed" and receipt["protocol_evidence_complete"]
    assert receipt["final_assistant_sha256"] == hashlib.sha256(reply.encode()).hexdigest()
    assert len({event.cursor for event in events}) == len(events)


def test_events_are_written_line_by_line_and_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"

    class Event:
        def model_dump_json(self) -> str:
            return "{}"

    with protocol_runner._event_log(str(path)) as save:
        save(Event())
        assert path.read_text() == "{}\n"
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError), protocol_runner._event_log(str(path)):
        pass


def test_server_command_binds_git_only_on_request_and_when_detected(
    tmp_path: Path, monkeypatch
) -> None:
    arguments = argparse.Namespace(
        server_config="/etc/harnessix-eval/product.json",
        action_config=None,
        workspace=str(tmp_path),
        state_directory="/tmp/harnessix-state/trial",
        git_read_tools=False,
    )
    probed = []

    def detect(explicit: str | None, workspace: Path) -> str | None:
        probed.append((explicit, workspace))
        return "/usr/bin/git"

    monkeypatch.setattr(protocol_runner, "detected_git_executable", detect)
    plain = protocol_runner.server_command(arguments)
    # 与harnessix exec相同：无人值守方式启动，模型得到同样的上限说明与完成守卫（ADR 0180）。
    assert plain[1:5] == ["-m", "harnessix", "agent-server", "--unattended"]
    assert "--git-executable" not in plain and probed == []

    arguments.git_read_tools = True
    bound = protocol_runner.server_command(arguments)
    assert bound == [*plain, "--git-executable", "/usr/bin/git"]
    # 与harnessix code、harnessix exec相同的探测：不显式指定路径，按工作区判断。
    assert probed == [(None, tmp_path.absolute())]

    # 工作区不在Git仓库内或git不可用：按未配置启动，试次照常进行。
    monkeypatch.setattr(protocol_runner, "detected_git_executable", lambda *_: None)
    assert protocol_runner.server_command(arguments) == plain


def test_startup_failure_still_writes_a_complete_receipt(tmp_path: Path, monkeypatch) -> None:
    instruction = tmp_path / "instruction.txt"
    instruction.write_text("task")
    output = tmp_path / "result.json"
    trial = uuid4()
    monkeypatch.setattr(
        protocol_runner,
        "_run",
        AsyncMock(side_effect=AgentSDKError("server_closed", "App Server输出流已经关闭")),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "runner",
            "--instruction-file",
            str(instruction),
            "--server-config",
            str(tmp_path / "config.json"),
            "--workspace",
            "/app",
            "--state-directory",
            str(tmp_path / "state"),
            "--output",
            str(output),
            "--trial-id",
            str(trial),
            "--approval-mode",
            "auto",
        ],
    )
    with pytest.raises(SystemExit) as exited:
        protocol_runner.main()
    assert exited.value.code == 1
    receipt = json.loads(output.read_text(encoding="utf-8"))
    assert receipt["spec_version"] == "harnessix.harbor-protocol-result/v1"
    assert (receipt["trial_id"], receipt["reason"]) == (str(trial), "server_unavailable")
    assert receipt["runner_error"].startswith("AgentSDKError:server_closed: App Server")
    assert receipt["approval_mode"] == "auto" and receipt["protocol_evidence_complete"] is False


def test_receipt_reservation_prevents_reexecution(tmp_path: Path, monkeypatch) -> None:
    instruction = tmp_path / "instruction.txt"
    instruction.write_text("task")
    output = tmp_path / "result.json"
    state = tmp_path / "state"
    trial = uuid4()
    run = AsyncMock(return_value={"reason": "completed", "trial_id": str(trial)})
    monkeypatch.setattr(protocol_runner, "_run", run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "runner",
            "--instruction-file",
            str(instruction),
            "--server-config",
            str(tmp_path / "config.json"),
            "--workspace",
            "/app",
            "--state-directory",
            str(state),
            "--output",
            str(output),
            "--trial-id",
            str(trial),
        ],
    )
    with pytest.raises(SystemExit) as first:
        protocol_runner.main()
    assert first.value.code == 0
    before = output.read_bytes()
    with pytest.raises(SystemExit) as duplicate:
        protocol_runner.main()
    assert duplicate.value.code == 1
    assert run.await_count == 1
    assert output.read_bytes() == before
    assert output.stat().st_mode & 0o777 == 0o600


def test_existing_state_is_not_implicitly_restarted(tmp_path: Path, monkeypatch) -> None:
    instruction = tmp_path / "instruction.txt"
    instruction.write_text("task")
    state = tmp_path / "state"
    state.mkdir()
    (state / "existing").write_text("preserve")
    run = AsyncMock()
    monkeypatch.setattr(protocol_runner, "_run", run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "runner",
            "--instruction-file",
            str(instruction),
            "--server-config",
            "/config.json",
            "--workspace",
            "/app",
            "--state-directory",
            str(state),
            "--output",
            str(tmp_path / "result.json"),
            "--trial-id",
            str(uuid4()),
        ],
    )
    with pytest.raises(SystemExit) as failure:
        protocol_runner.main()
    assert failure.value.code == 1
    assert run.await_count == 0
    assert (state / "existing").read_text(encoding="utf-8") == "preserve"
