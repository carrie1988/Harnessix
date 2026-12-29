"""在自己的程序中使用 Harnessix：提出要求，逐个回答审批，取得最后的回复。

先运行 `harnessix code configure` 配好模型，再执行：

    python examples/embed_agent.py <产品配置文件> <工作区> <状态目录> "<要求>"
"""

import asyncio
import json
import sys
from collections.abc import Callable
from pathlib import Path
from uuid import UUID, uuid4

from harnessix.protocol.contracts import (
    ApprovalRespondParams,
    ItemPublicEvent,
    PublicApprovalDecision,
    PublicApprovalRequestContent,
    PublicBudget,
    PublicTextContent,
    PublicToolCallContent,
    TurnStatePublicEvent,
)
from harnessix.sdk import AgentClient, SubprocessAgentTransport

type Approve = Callable[[PublicToolCallContent], bool]

# 一次任务的上限，任何一项用完就停止。
_BUDGET = PublicBudget(
    max_steps=50,
    max_tokens=1_000_000,
    timeout_seconds=1800.0,
    max_output_chars=100_000,
    max_tool_calls_per_step=16,
)


async def ask(client: AgentClient, workspace: Path, prompt: str, approve: Approve) -> str:
    """提出一个要求，等到完成。

    Args:
        client: 已经连接的客户端。
        workspace: 服务所在的工作区。
        prompt: 要求。
        approve: 决定是否允许一次工具调用。

    Returns:
        最后的回复。

    Raises:
        RuntimeError: 任务没有完成，说明中有原因。
    """
    thread = await client.create_thread(str(workspace), request_id=uuid4().hex)
    turn = await client.start_turn(thread.thread_id, prompt, request_id=uuid4().hex, budget=_BUDGET)
    calls: dict[UUID, PublicToolCallContent] = {}
    reply = ""
    async for page in client.watch_thread(thread.thread_id, after_cursor=thread.cursor):
        for event in page.replay.events:
            if isinstance(event.data, TurnStatePublicEvent):
                if event.data.status == "completed":
                    return reply
                if event.data.status in {"failed", "cancelled", "interrupted"}:
                    raise RuntimeError(f"任务没有完成：{event.data.error or event.data.status}")
            if not isinstance(event.data, ItemPublicEvent):
                continue
            content = event.data.item.content
            if isinstance(content, PublicTextContent) and content.kind == "assistant_message":
                reply = content.text
            elif isinstance(content, PublicToolCallContent):
                calls[content.call_id] = content
            elif isinstance(content, PublicApprovalRequestContent) and content.decision is None:
                allowed = approve(calls[content.call_id])
                await client.respond_approval(
                    ApprovalRespondParams(
                        request_id=uuid4().hex,
                        thread_id=thread.thread_id,
                        turn_id=turn.turn_id,
                        approval_id=content.approval_id,
                        fingerprint=content.request_fingerprint,
                        decision=PublicApprovalDecision(
                            outcome="approved" if allowed else "rejected", actor="embed-example"
                        ),
                    )
                )
    raise RuntimeError("连接已经关闭")


def _asked_in_terminal(call: PublicToolCallContent) -> bool:
    """在终端里询问用户。

    Args:
        call: 等待审批的工具调用。

    Returns:
        用户是否同意。
    """
    print(f"{call.tool} {json.dumps(call.arguments, ensure_ascii=False)}")
    return input("允许吗？[y/N] ").strip().lower() == "y"


async def _run(command: list[str], workspace: Path, prompt: str) -> None:
    """启动服务进程，提出要求并输出回复。

    Args:
        command: 启动服务的命令。
        workspace: 工作区。
        prompt: 要求。
    """
    async with AgentClient(SubprocessAgentTransport(command)) as client:
        print(await ask(client, workspace, prompt, _asked_in_terminal))


def main(config: str, workspace: str, state: str, prompt: str) -> None:
    """执行一个要求。

    Args:
        config: 产品配置文件。
        workspace: 工作区。
        state: 状态目录，保存会话，不能在工作区里面。
        prompt: 要求。
    """
    root = Path(workspace).resolve()
    command = [sys.executable, "-m", "harnessix", "agent-server", "--config", config]
    command += ["--workspace", str(root), "--state-directory", state]
    asyncio.run(_run(command, root, prompt))


if __name__ == "__main__":
    main(*sys.argv[1:])
