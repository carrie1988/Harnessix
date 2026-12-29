"""Harbor侧Agent Protocol客户端；不实现模型循环或费用结算。

审批只按产品无头执行的同一策略（harnessix.exec_cli.approval_policy）自动回应：默认manual
全部转为人工介入并取消；auto-edit批准工作区补丁；auto再批准沙箱内进程调用。
容器内只能经本机回环HTTP访问模型，--model-relay在本进程内把回环端口转发到宿主机地址。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from harnessix.agent_cli import ApprovalPolicy
from harnessix.exec_cli import ApprovalMode, NeedsHumanInput, approval_policy
from harnessix.product_ui.git_detection import detected_git_executable
from harnessix.protocol.contracts import (
    ApprovalRespondParams,
    ItemPublicEvent,
    PublicApprovalDecision,
    PublicApprovalRequestContent,
    PublicBudget,
    PublicEvent,
    PublicQuestionRequestContent,
    PublicTextContent,
    PublicToolCallContent,
    PublicToolResultContent,
    ThreadView,
    TurnStatePublicEvent,
    TurnView,
)
from harnessix.sdk.agent_client import AgentClient, AgentSDKError, SubprocessAgentTransport
from harnessix.sdk.event_pages import read_event_page

try:  # 任务容器内：与本脚本一同上传到同一目录
    import model_relay
except ImportError:  # 仓库内以包方式导入（测试）
    from integrations.harbor import model_relay

_TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
# 取消后等待Turn真正结束的期限；正在运行的命令要先被终止，结果与终态才会写成事件。
_SETTLE_SECONDS = 30
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}

type SaveEvent = Callable[[PublicEvent], object]


@dataclass
class _Trial:
    """正在进行的Turn，以及从它的事件中得到的摘要。

    事件是唯一依据：审批请求、终态、成功的工具数与最终回答都来自同一条事件流，收到即交给save，
    因此试次在任何时刻中断，此前的证据都已经保存。
    """

    client: AgentClient
    trial_id: UUID
    turn: TurnView
    thread_id: UUID
    decide: ApprovalPolicy
    actor: str
    save: SaveEvent
    status: str = "accepted"
    cursor: int = 0
    page_size: int = 64
    stopping: bool = False
    approvals: int = 0
    tools_succeeded: int = 0
    answer_digest: str | None = None
    tools: dict[UUID, str] = field(default_factory=dict)

    @property
    def finished(self) -> bool:
        return self.status in _TERMINAL

    async def follow(self) -> None:
        """处理事件直到Turn结束；遇到策略不能回应的审批或提问时抛出NeedsHumanInput。"""
        while not self.finished:
            page, self.page_size = await read_event_page(
                lambda limit: self.client.next_events(
                    self.thread_id, after_cursor=self.cursor, wait_ms=1000, limit=limit
                ),
                self.page_size,
            )
            for event in page.replay.events:
                self.cursor = event.cursor
                if event.turn_id == self.turn.turn_id:
                    self.save(event)
                    await self._handle(event)
            self.cursor = max(self.cursor, page.replay.scanned_through)

    async def stop(self) -> None:
        """取消Turn并读到它结束；限期内没有结束的，摘要如实写明没有确认终态。"""
        self.stopping = True
        try:
            async with asyncio.timeout(_SETTLE_SECONDS):
                await self.client.cancel_turn(
                    self.thread_id, self.turn.turn_id, request_id=f"harbor-{self.trial_id}-cancel"
                )
                await self.follow()
        except (AgentSDKError, TimeoutError):
            pass

    async def refresh(self) -> None:
        """读取Turn最新的步数、用量与失败原因。"""
        try:
            async with asyncio.timeout(_SETTLE_SECONDS):
                self.turn = (await self.client.get_thread(self.thread_id)).latest_turn or self.turn
        except (AgentSDKError, TimeoutError):
            pass

    async def _handle(self, event: PublicEvent) -> None:
        if isinstance(event.data, TurnStatePublicEvent):
            self.status = event.data.status
        if not isinstance(event.data, ItemPublicEvent):
            return
        content = event.data.item.content
        if event.data.type == "item_started":
            if isinstance(content, PublicApprovalRequestContent) and not self.stopping:
                await self._respond(content)
            elif isinstance(content, PublicQuestionRequestContent) and not self.stopping:
                raise NeedsHumanInput
        elif isinstance(content, PublicToolCallContent):
            self.tools[content.call_id] = content.tool
        elif isinstance(content, PublicToolResultContent):
            self.tools_succeeded += content.outcome == "succeeded"
        elif isinstance(content, PublicTextContent) and content.kind == "assistant_message":
            self.answer_digest = hashlib.sha256(content.text.encode()).hexdigest()

    async def _respond(self, request: PublicApprovalRequestContent) -> None:
        outcome = self.decide(request, self.tools.get(request.call_id))
        if outcome is None:
            raise NeedsHumanInput
        await self.client.respond_approval(
            ApprovalRespondParams(
                request_id=f"harbor-{self.trial_id}-approval-{request.approval_id}",
                thread_id=self.thread_id,
                turn_id=self.turn.turn_id,
                approval_id=request.approval_id,
                fingerprint=request.request_fingerprint,
                decision=PublicApprovalDecision(outcome=outcome, actor=self.actor),
            )
        )
        self.approvals += 1


async def drive_protocol_trial(
    client: AgentClient,
    *,
    workspace: str,
    instruction: str,
    budget: PublicBudget,
    trial_id: UUID,
    approval_mode: ApprovalMode = "manual",
    policy: ApprovalPolicy | None = None,
    save: SaveEvent = lambda event: None,
) -> dict:
    """驱动一次显式试次；策略不能回应的审批或提问即取消，超时清理有界且不重试任务。

    save逐条收到本Turn的公开事件，供逐步记录使用。协议失败时记下错误类型与代码。
    """
    thread: ThreadView | None = None
    trial: _Trial | None = None
    reason, runner_error, initialized = "protocol_error", None, False
    try:
        async with asyncio.timeout(budget.timeout_seconds):
            await client.initialize()
            initialized = True
            thread = await client.create_thread(workspace, request_id=f"harbor-{trial_id}-thread")
            turn = await client.start_turn(
                thread.thread_id, instruction, request_id=f"harbor-{trial_id}-turn", budget=budget
            )
            trial = _Trial(
                client=client,
                trial_id=trial_id,
                turn=turn,
                thread_id=thread.thread_id,
                decide=policy or approval_policy(approval_mode),
                actor=f"harnessix-harbor:{approval_mode}",
                save=save,
            )
            await trial.follow()
            reason = trial.status
    except TimeoutError:
        reason = "deadline_exceeded"
    except NeedsHumanInput:
        reason = "intervention_required"
    except AgentSDKError as error:
        # App Server未完成初始化即失败：产品没有运行过任务，属于环境或安装问题。
        reason = "protocol_error" if initialized else "server_unavailable"
        runner_error = _runner_error(error)
    finally:
        if trial is not None and not trial.finished:
            await trial.stop()
    if trial is not None:
        await trial.refresh()
    return _summary(trial_id, reason, runner_error, approval_mode, thread, trial)


def _runner_error(error: Exception) -> str:
    """异常类型；SDK的说明可以公开，一并写出，其中有服务端退出的原因。"""
    explained = f":{error}" if isinstance(error, AgentSDKError) else ""
    return type(error).__name__ + explained


def _summary(
    trial_id: UUID | str,
    reason: str,
    runner_error: str | None,
    approval_mode: ApprovalMode,
    thread: ThreadView | None = None,
    trial: _Trial | None = None,
) -> dict:
    """试次摘要；没有得到的内容写null，不用零代替。"""
    turn = trial.turn if trial else None
    finished = trial is not None and trial.finished
    return {
        "spec_version": "harnessix.harbor-protocol-result/v1",
        "trial_id": str(trial_id),
        "reason": reason,
        "runner_error": runner_error,
        "thread_id": str(thread.thread_id) if thread else None,
        "turn_id": str(turn.turn_id) if turn else None,
        "turn_status": turn.status if turn else None,
        "failure_category": turn.error.category if turn and turn.error else None,
        "failure_code": turn.error.code if turn and turn.error else None,
        "model_steps": turn.model_steps if turn else None,
        "input_tokens": turn.usage.input_tokens if turn else None,
        "output_tokens": turn.usage.output_tokens if turn else None,
        "usage_source": "agent_protocol_turn",
        "usage_completeness": "unknown",
        "cost_completeness": "unknown",
        "turn_terminal_confirmed": finished,
        "protocol_evidence_complete": finished,
        "approval_mode": approval_mode,
        "auto_approvals": trial.approvals if trial else 0,
        "tool_results_succeeded": trial.tools_succeeded if trial and finished else None,
        "final_assistant_sha256": trial.answer_digest if trial and finished else None,
    }


def _read_instruction(path: Path) -> str:
    with path.open("rb") as source:
        body = source.read(1_048_577)
    if len(body) > 1_048_576:
        raise ValueError("instruction too large")
    return body.decode("utf-8")


async def _start_relays(specs: list[str]) -> list[asyncio.Server]:
    """容器内只允许监听本机回环端口，产品据此以明文HTTP访问模型。"""
    relays = []
    for spec in specs:
        listen, targets = model_relay.parse(spec)
        if listen[0] not in _LOOPBACK:
            raise ValueError("容器内转发只能监听本机回环地址")
        relays.append(await model_relay.start(listen, targets))
    return relays


async def _run(arguments: argparse.Namespace, instruction: str) -> dict:
    relays = await _start_relays(arguments.model_relay)
    try:
        return await _drive(arguments, instruction)
    finally:
        for relay in relays:
            relay.close()


def server_command(arguments: argparse.Namespace) -> list[str]:
    """App Server命令行。

    与`harnessix exec`一样以无人值守方式启动（--unattended）：评测试次没有人接话，模型应当得到
    无人值守运行的全部产品行为，包括Turn开头的上限说明（ADR 0180）。此前只在配置里开启完成守卫，
    其余无人值守行为与`harnessix exec`不一致。

    --git-read-tools时与harnessix code、harnessix exec用同一探测：工作区在Git仓库内且git可运行
    才绑定Git只读能力（git_status等工具与会话基线）；探测不到按未配置启动，不让试次失败。
    """
    command = [
        sys.executable,
        "-m",
        "harnessix",
        "agent-server",
        "--unattended",
        "--config",
        arguments.server_config,
        "--workspace",
        arguments.workspace,
        "--state-directory",
        arguments.state_directory,
    ]
    if arguments.action_config is not None:
        command.extend(["--action-config", arguments.action_config])
    if arguments.git_read_tools:
        git = detected_git_executable(None, Path(arguments.workspace).absolute())
        if git is not None:
            command.extend(["--git-executable", git])
    return command


async def _drive(arguments: argparse.Namespace, instruction: str) -> dict:
    budget = PublicBudget(
        max_steps=arguments.max_steps,
        max_tokens=arguments.max_tokens,
        timeout_seconds=arguments.timeout_seconds,
        max_output_chars=65_536,
        max_tool_calls_per_step=32,
    )
    transport = SubprocessAgentTransport(
        server_command(arguments),
        graceful_shutdown_timeout_seconds=2.0,
        terminate_timeout_seconds=2.0,
    )
    result: dict | None = None
    with _event_log(arguments.events_output) as save:
        try:
            async with AgentClient(transport) as client:
                result = await drive_protocol_trial(
                    client,
                    workspace=arguments.workspace,
                    instruction=instruction,
                    budget=budget,
                    trial_id=UUID(arguments.trial_id),
                    approval_mode=arguments.approval_mode,
                    save=save,
                )
        except AgentSDKError:
            # 关闭已退出的App Server也会报错；已得到的试次结果不能因此丢失。
            if result is None:
                raise
    return result


@contextmanager
def _event_log(path: str | None) -> Iterator[SaveEvent]:
    """本Turn公开事件逐行写入0600文件，收到即落盘；已存在即失败，不覆盖。"""
    if path is None:
        yield lambda event: None
        return
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", buffering=1) as output:
        yield lambda event: output.write(event.model_dump_json() + "\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--instruction-file", required=True)
    parser.add_argument("--server-config", required=True)
    parser.add_argument("--action-config")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--state-directory", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--trial-id", required=True)
    parser.add_argument("--max-steps", type=int, default=16)
    parser.add_argument("--max-tokens", type=int, default=50_000)
    parser.add_argument("--timeout-seconds", type=float, default=300.0)
    parser.add_argument(
        "--approval-mode", choices=("manual", "auto-edit", "auto"), default="manual"
    )
    parser.add_argument("--model-relay", action="append", default=[], help="回环端口=宿主机:端口")
    parser.add_argument("--events-output", help="本Turn公开事件JSONL，供逐步记录使用")
    parser.add_argument(
        "--git-read-tools", action="store_true", help="探测git并向App Server绑定Git只读能力"
    )
    arguments = parser.parse_args()
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        instruction = _read_instruction(Path(arguments.instruction_file))
        state = Path(arguments.state_directory)
        if state.exists() and any(state.iterdir()):
            raise ValueError("已有状态必须经显式恢复流程处理")
        # 在启动App Server前独占占位，重入不能先重复调用模型再发现结果文件已存在。
        descriptor = os.open(arguments.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            try:
                result = asyncio.run(_run(arguments, instruction))
            except (AgentSDKError, OSError, ValueError) as error:
                # App Server或转发未能启动时仍写出完整摘要，空文件会让Harbor整个Job中断。
                result = _summary(
                    arguments.trial_id,
                    "server_unavailable",
                    _runner_error(error),
                    arguments.approval_mode,
                )
            json.dump(result, output)
        raise SystemExit(0 if result["reason"] == "completed" else 1)
    except (AgentSDKError, OSError, ValueError):
        raise SystemExit(1) from None
    finally:
        logging.disable(previous_logging)


if __name__ == "__main__":
    main()
