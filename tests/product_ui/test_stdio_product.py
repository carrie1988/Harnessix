"""服务运行在单独的进程中：退出后重新启动，仍能恢复会话。"""

import sys

from harnessix.product_ui.controller import (
    ControllerPhase,
    CreateThreadIntent,
    ProductController,
    StartRequest,
    SubmitPromptIntent,
)
from harnessix.product_ui.session import RecoverableAgentSession
from harnessix.product_ui.state_store import ClientStateStore
from harnessix.sdk import SubprocessAgentTransport
from tests.product_ui.driving import commands, texts, until_turn


async def test_controller_recovers_cold_transcript_through_restarted_stdio_process(
    tmp_path, workspace
) -> None:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    command = (sys.executable, "-m", "tests.product_ui.stdio_server", str(state), str(workspace))

    def connect() -> SubprocessAgentTransport:
        return SubprocessAgentTransport(command)

    with ClientStateStore(tmp_path / "client", workspace_identity=str(workspace)) as store:
        first = ProductController(RecoverableAgentSession(store, connect))
        await first.start(StartRequest(workspace=str(workspace)))
        await first.dispatch(CreateThreadIntent())
        thread_id = first.state.selected_thread_id
        assert thread_id is not None
        await first.dispatch(SubmitPromptIntent("验证真实stdio冷恢复"))
        await until_turn(first, "completed")
        assert (await first.close(deadline_seconds=10)).clean
        assert commands(first) == 3

    with ClientStateStore(tmp_path / "client", workspace_identity=str(workspace)) as reopened:
        second = ProductController(RecoverableAgentSession(reopened, connect))
        restored = await second.start(
            StartRequest(workspace=str(workspace), resume_thread_id=thread_id)
        )
        assert restored.phase is ControllerPhase.READY
        assert restored.selected_thread_id == thread_id
        assert texts(second) == [
            ("user_message", "验证真实stdio冷恢复"),
            ("assistant_message", "stdio恢复完成"),
        ]
        assert commands(second) == 3
        assert (await second.close(deadline_seconds=10)).clean
