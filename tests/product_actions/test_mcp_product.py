"""本机stdio MCP的产品接入（ADR 0127）：配置、信任、未信任不启动、逐次审批、会话结束回收进程。"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.tool_gateway import ToolGateway
from harnessix.domain.models import ApprovalDecision, ApprovalOutcome, EffectClass, RiskLevel
from harnessix.execution.store import SQLiteExecutionPlanStore
from harnessix.mcp.runtime import McpSkippedTool
from harnessix.models.contracts import ResponseCompleted, ResponseStarted, ToolCallCompleted
from harnessix.models.scripted import ScriptedProvider
from harnessix.product_actions.action_composition import build_fixed_product_action_environment
from harnessix.product_actions.mcp_composition import mcp_host_target, open_product_mcp
from harnessix.product_config.mcp_config import load_mcp_config, resolve_mcp_server
from harnessix.product_config.mcp_status import (
    mcp_problem_text,
    mcp_server_statuses,
    trusted_mcp_servers,
)
from harnessix.product_config.mcp_trust import mcp_trust_path, trust_mcp_server
from harnessix.product_ui.mcp_cli import mcp_main
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import ToolResultContent, TurnStatus
from harnessix.trusted_actions.router import TrustedActionRouter
from harnessix.trusted_actions.store import SQLiteActionAuditStore
from tests.agent.helpers import answer
from tests.agent.test_trusted_action_runtime import approval

FIXTURE = Path(__file__).parents[1] / "mcp/fixtures/host_stdio_server.py"


def _write_config(home: Path, servers: dict[str, object]) -> None:
    path = home / ".harnessix/mcp.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def _fixture_server(pid_file: Path, **env: str) -> dict[str, object]:
    return {"command": sys.executable, "args": [str(FIXTURE), str(pid_file)], "env": env}


def test_config_accepts_the_common_format_and_isolates_bad_entries(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        {
            "good": {"command": "python3", "args": ["-m", "server"], "env": {"A": "1"}},
            "remote": {"url": "https://mcp.example/sse"},
            "extra": {"command": "x", "cwd": "/tmp"},
            "9bad": {"command": "x"},
            "typed": {"type": "stdio", "command": "x"},
        },
    )
    report = load_mcp_config(tmp_path / ".harnessix/mcp.json")
    assert [item.server_id for item in report.servers] == ["good", "typed"]
    assert dict(report.problems) == {
        "9bad": "mcp_server_id_invalid",
        "extra": "mcp_server_field_unsupported",
        "remote": "mcp_remote_unsupported",
    }
    assert load_mcp_config(tmp_path / "missing.json").servers == ()
    (tmp_path / "dup.json").write_text('{"mcpServers": {}, "mcpServers": {}}')
    assert load_mcp_config(tmp_path / "dup.json").file_problem == "mcp_config_invalid_json"


def test_an_unreadable_config_is_not_reported_as_invalid_json(tmp_path: Path) -> None:
    # 0.10.0b63及以前：读不了mcp.json（没有读权限、路径是目录）也报“不是合法JSON”。
    folder = tmp_path / "folder.json"
    folder.mkdir()
    assert load_mcp_config(folder).file_problem == "mcp_config_unreadable"
    if os.name == "posix" and os.geteuid() != 0:
        locked = tmp_path / "locked.json"
        locked.write_text('{"mcpServers": {}}')
        locked.chmod(0)
        assert load_mcp_config(locked).file_problem == "mcp_config_unreadable"


def test_env_references_are_expanded_at_launch_and_kept_out_of_the_fingerprint(
    tmp_path: Path,
) -> None:
    _write_config(
        tmp_path,
        {"s": {"command": sys.executable, "args": ["${ROOT}/x"], "env": {"TOKEN": "${SECRET}"}}},
    )
    definition = load_mcp_config(tmp_path / ".harnessix/mcp.json").servers[0]
    first, problem = resolve_mcp_server(definition, {"SECRET": "value-1", "ROOT": "/r"})
    second, _ = resolve_mcp_server(definition, {"SECRET": "value-2", "ROOT": "/r"})
    assert problem is None and first is not None and second is not None
    assert first.arguments == ("/r/x",) and first.environment == {"TOKEN": "value-1"}
    assert first.secret_values == ("value-1",)
    assert first.fingerprint == second.fingerprint
    assert "value-1" not in first.fingerprint
    missing, code = resolve_mcp_server(definition, {"ROOT": "/r"})
    assert missing is None and code == "mcp_env_missing:SECRET"


def test_server_inherits_language_and_temp_variables_unless_declared(tmp_path: Path) -> None:
    # ADR 0127：语言与临时目录变量随用户环境传给Server；其他变量（如模型Key）不传。
    # 这里的环境没有代理变量，代理见下一个测试。
    _write_config(
        tmp_path,
        {"s": {"command": sys.executable, "env": {"TMPDIR": "/declared", "TOKEN": "${SECRET}"}}},
    )
    definition = load_mcp_config(tmp_path / ".harnessix/mcp.json").servers[0]
    environ = {
        "LANG": "zh_CN.UTF-8",
        "LC_ALL": "zh_CN.UTF-8",
        "TMPDIR": "/user-tmp",
        "SECRET": "value",
        "DEEPSEEK_API_KEY": "model-key",
    }

    resolved, problem = resolve_mcp_server(definition, environ)
    unset, _ = resolve_mcp_server(definition, {"SECRET": "value"})

    assert problem is None and resolved is not None and unset is not None
    assert resolved.environment == {
        "LANG": "zh_CN.UTF-8",
        "LC_ALL": "zh_CN.UTF-8",
        "TMPDIR": "/declared",
        "TOKEN": "value",
    }
    assert resolved.secret_values == ("value",)
    # 继承的变量不进指纹：换一个终端语言不会让信任失效。
    assert resolved.fingerprint == unset.fingerprint
    assert unset.environment == {"TMPDIR": "/declared", "TOKEN": "value"}


def test_server_inherits_proxy_variables_and_hides_proxy_credentials(tmp_path: Path) -> None:
    # ADR 0127第2版：终端里能用的代理，Server里也能用；大小写两种写法都传。
    _write_config(tmp_path, {"s": {"command": sys.executable, "env": {"NO_PROXY": "declared"}}})
    definition = load_mcp_config(tmp_path / ".harnessix/mcp.json").servers[0]
    environ = {
        "HTTPS_PROXY": "http://user:pass@proxy.example:7890",
        "http_proxy": "http://127.0.0.1:7890",
        "ALL_PROXY": "socks5://127.0.0.1:7891",
        "NO_PROXY": "localhost",
        "OPENAI_API_KEY": "model-key",
    }

    resolved, problem = resolve_mcp_server(definition, environ)
    without_proxy, _ = resolve_mcp_server(definition, {})

    assert problem is None and resolved is not None and without_proxy is not None
    assert resolved.environment == {
        "HTTPS_PROXY": "http://user:pass@proxy.example:7890",
        "http_proxy": "http://127.0.0.1:7890",
        "ALL_PROXY": "socks5://127.0.0.1:7891",
        "NO_PROXY": "declared",
    }
    # 带用户名和密码的代理地址从工具结果里抹去；不带的不算秘密。
    assert resolved.secret_values == ("http://user:pass@proxy.example:7890",)
    # 代理变了不需要重新信任。
    assert resolved.fingerprint == without_proxy.fingerprint


def test_product_servers_get_two_minutes_to_start(tmp_path: Path) -> None:
    # 拍板5：npx、uvx第一次运行要下载包，实测超过30秒；产品给每个Server 120秒。
    _write_config(tmp_path, {"s": {"command": sys.executable}})
    definition = load_mcp_config(tmp_path / ".harnessix/mcp.json").servers[0]
    resolved, _ = resolve_mcp_server(definition, {})
    assert resolved is not None

    target = mcp_host_target(resolved, tmp_path)

    assert target.startup_timeout_seconds == 120.0


@pytest.mark.parametrize(
    ("command", "problem"),
    [("./server", "mcp_command_not_found"), ("no-such-command-xyz", "mcp_command_not_found")],
)
def test_relative_or_missing_commands_are_unavailable(
    tmp_path: Path, command: str, problem: str
) -> None:
    _write_config(tmp_path, {"s": {"command": command}})
    definition = load_mcp_config(tmp_path / ".harnessix/mcp.json").servers[0]
    assert resolve_mcp_server(definition, {"PATH": "/usr/bin"}) == (None, problem)


def test_trust_is_bound_to_the_definition(tmp_path: Path) -> None:
    pid = tmp_path / "pid"
    _write_config(tmp_path, {"fixture": _fixture_server(pid)})
    environ = {"PATH": os.environ.get("PATH", "")}
    assert mcp_server_statuses(environ, home=tmp_path).servers[0].state == "untrusted"
    assert trusted_mcp_servers(environ, home=tmp_path) == ()

    resolved = mcp_server_statuses(environ, home=tmp_path).servers[0].resolved
    assert resolved is not None
    trust_mcp_server(mcp_trust_path(tmp_path), "fixture", resolved.fingerprint)
    assert [item.definition.server_id for item in trusted_mcp_servers(environ, home=tmp_path)] == [
        "fixture"
    ]

    _write_config(tmp_path, {"fixture": {**_fixture_server(pid), "args": [str(FIXTURE), "other"]}})
    assert mcp_server_statuses(environ, home=tmp_path).servers[0].state == "changed"
    assert trusted_mcp_servers(environ, home=tmp_path) == ()


def test_startup_line_names_the_servers_a_session_waits_for(tmp_path: Path) -> None:
    # 打开会话要等已信任的Server逐个启动：界面用这句话说明在等什么，未信任的不在其中。
    from harnessix.product_config.mcp_status import mcp_startup_line

    environ = {"PATH": os.environ.get("PATH", "")}
    assert mcp_startup_line(trusted_mcp_servers(environ, home=tmp_path)) is None
    names = ["alpha", "beta", "gamma", "delta", "untrusted"]
    _write_config(tmp_path, {name: _fixture_server(tmp_path / name) for name in names})
    for status in mcp_server_statuses(environ, home=tmp_path).servers:
        if status.server_id != "untrusted":
            assert status.resolved is not None
            trust_mcp_server(
                mcp_trust_path(tmp_path), status.server_id, status.resolved.fingerprint
            )

    trusted = trusted_mcp_servers(environ, home=tmp_path)
    assert mcp_startup_line(trusted) == "正在启动 4 个 MCP Server（alpha、beta、delta 等）"
    assert mcp_startup_line(trusted[:2]) == "正在启动 2 个 MCP Server（alpha、beta）"


def test_cli_lists_trusts_and_untrusts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Windows的用户目录取自USERPROFILE
    _write_config(tmp_path, {"fixture": _fixture_server(tmp_path / "pid")})
    with pytest.raises(SystemExit) as listed:
        mcp_main(["list"])
    assert listed.value.code == 0 and "fixture  [未信任]" in capsys.readouterr().out
    with pytest.raises(SystemExit) as trusted:
        mcp_main(["trust", "fixture"])
    out = capsys.readouterr().out
    assert trusted.value.code == 0 and "以你的权限在本机运行" in out and "已信任" in out
    with pytest.raises(SystemExit):
        mcp_main(["list"])
    listing = capsys.readouterr().out
    assert "fixture  [已信任]" in listing
    # list不启动Server：告诉用户启动失败、跳过的工具在会话界面里看（ADR 0127第3版）。
    assert "有工具被跳过时，界面底部会提示，按 F1 看原因" in listing
    mcp_main(["untrust", "fixture"])
    assert "已撤销信任" in capsys.readouterr().out
    with pytest.raises(SystemExit) as unknown:
        mcp_main(["trust", "nope"])
    # 说清楚是名字不对，并列出现有的名字；不显示内部错误码。
    err = capsys.readouterr().err
    assert unknown.value.code == 2
    assert err.strip() == (
        "无法信任 nope：~/.harnessix/mcp.json 里没有叫这个名字的 Server。现有的：fixture"
    )

    _write_config(tmp_path, {})
    with pytest.raises(SystemExit):
        mcp_main(["trust", "nope"])
    assert "这个文件里还没有任何 Server" in capsys.readouterr().err


def _process_gone(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.skipif(os.name != "posix", reason="进程存活检查使用POSIX信号0")
async def test_host_server_tools_wait_for_approval_and_run_after_it(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    pid_file = tmp_path / "server.pid"
    _write_config(tmp_path, {"fixture": _fixture_server(pid_file, FIXTURE_TOKEN="${TOKEN}")})
    environ = {"PATH": os.environ.get("PATH", ""), "TOKEN": "token-from-user-env"}
    resolved = mcp_server_statuses(environ, home=tmp_path).servers[0].resolved
    assert resolved is not None
    plans = SQLiteExecutionPlanStore(tmp_path / "state/plans.db")
    audit = SQLiteActionAuditStore(tmp_path / "state/audit.db")
    router = TrustedActionRouter(plans=plans, audit=audit, workspace_root=lambda _: workspace)
    environment = build_fixed_product_action_environment(workspace)
    step = [
        ResponseStarted(response_id="mcp-response"),
        ToolCallCompleted(
            call_id="mcp-call", tool="mcp__fixture__write_marker", arguments={"name": "marker"}
        ),
        ResponseCompleted(finish_reason="tool_calls"),
    ]
    async with open_product_mcp(router, environment, workspace, (resolved,)) as mcp:
        assert mcp is not None and mcp.failures == () and len(mcp.gateways) == 1
        gateway = mcp.gateways[0]
        descriptors = {item.name: item for item in gateway.definitions()}
        assert set(descriptors) == {"mcp__fixture__echo", "mcp__fixture__write_marker"}
        # Server自称只读也不能免审批。
        echo = descriptors["mcp__fixture__echo"]
        assert echo.requires_approval and echo.effect_class is EffectClass.IDEMPOTENT_WRITE
        assert echo.risk_level is RiskLevel.HIGH and echo.description.startswith("[MCP fixture]")

        provider = ScriptedProvider([step, answer("done")])
        store = SQLiteSessionStore(tmp_path / "session.db")
        async with AgentRuntime(store, provider, ToolGateway(governed=gateway)) as runtime:
            thread = await runtime.create_thread(str(workspace))
            turn = await runtime.run_turn(thread.thread_id, "go", request_id="mcp")
            assert turn.status is TurnStatus.WAITING_APPROVAL
            assert not (workspace / "marker").exists()
            request = approval(turn)
            await runtime.reply_approval(
                thread.thread_id,
                turn.turn_id,
                request.approval_id,
                fingerprint=request.request_fingerprint,
                decision=ApprovalDecision(outcome=ApprovalOutcome.APPROVED, actor="user"),
            )
            turn = await runtime.resume_turn(thread.thread_id, turn.turn_id)
        assert turn.status is TurnStatus.COMPLETED
        results = [i.content for i in turn.items if isinstance(i.content, ToolResultContent)]
        assert [result.outcome for result in results] == ["succeeded"]
        assert (workspace / "marker").read_text(encoding="utf-8") == "token-from-user-env"
        assert "token-from-user-env" not in json.dumps(results[0].model_dump(mode="json"))
        pid = int(pid_file.read_text(encoding="utf-8"))
    assert _process_gone(pid)
    audit.close()
    plans.close()


async def test_unreachable_server_does_not_block_the_session(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    script = tmp_path / "exit.py"
    script.write_text("import sys\nsys.exit(3)\n")
    _write_config(tmp_path, {"broken": {"command": sys.executable, "args": [str(script)]}})
    resolved = mcp_server_statuses({}, home=tmp_path).servers[0].resolved
    assert resolved is not None
    plans = SQLiteExecutionPlanStore(tmp_path / "state/plans.db")
    audit = SQLiteActionAuditStore(tmp_path / "state/audit.db")
    router = TrustedActionRouter(plans=plans, audit=audit, workspace_root=lambda _: workspace)
    environment = build_fixed_product_action_environment(workspace)
    async with open_product_mcp(router, environment, workspace, (resolved,)) as mcp:
        assert mcp is not None and mcp.gateways == ()
        assert [server for server, _ in mcp.failures] == ["broken"]
        # 失败原因会经握手结果显示在界面上：必须有中文说明，不能原样显示错误码。
        reason = mcp.failures[0][1]
        assert mcp_problem_text(reason) != reason
    assert router.bindings(source="mcp") == ()
    audit.close()
    plans.close()


async def test_a_bad_tool_is_skipped_and_the_rest_of_the_server_is_registered(
    tmp_path: Path,
) -> None:
    # ADR 0127第3版：一个工具不合规只跳过它，Server照常连上，其他工具照常注册。
    workspace = tmp_path / "repo"
    workspace.mkdir()
    _write_config(tmp_path, {"fixture": _fixture_server(tmp_path / "pid", FIXTURE_BAD_TOOL="1")})
    resolved = (
        mcp_server_statuses({"PATH": os.environ.get("PATH", "")}, home=tmp_path).servers[0].resolved
    )
    assert resolved is not None
    plans = SQLiteExecutionPlanStore(tmp_path / "state/plans.db")
    audit = SQLiteActionAuditStore(tmp_path / "state/audit.db")
    router = TrustedActionRouter(plans=plans, audit=audit, workspace_root=lambda _: workspace)
    environment = build_fixed_product_action_environment(workspace)
    async with open_product_mcp(router, environment, workspace, (resolved,)) as mcp:
        assert mcp is not None and mcp.failures == () and len(mcp.gateways) == 1
        assert mcp.skipped == (
            McpSkippedTool(
                server_id="fixture", name="regex_search", reason="mcp_tool_schema_invalid"
            ),
        )
        names = {item.name for item in mcp.gateways[0].definitions()}
        assert names == {"mcp__fixture__echo", "mcp__fixture__write_marker"}
        assert mcp_problem_text(mcp.skipped[0].reason) != mcp.skipped[0].reason
    audit.close()
    plans.close()


def test_doctor_explains_each_server_and_stays_silent_without_config(tmp_path: Path) -> None:
    from harnessix.product_config.mcp_status import mcp_doctor_lines

    assert mcp_doctor_lines({}, home=tmp_path) == []
    _write_config(
        tmp_path,
        {
            "fixture": _fixture_server(tmp_path / "pid"),
            "remote": {"url": "https://mcp.example/sse"},
        },
    )
    lines = mcp_doctor_lines({"PATH": os.environ.get("PATH", "")}, home=tmp_path)
    assert lines == [
        "- MCP fixture：未信任，不会启动；运行 harnessix mcp trust fixture",
        "- MCP remote：不可用（暂不支持远端 MCP（url 或非 stdio 类型））",
    ]
    # 已信任的Server：doctor没有试运行它，不说成“正常”，并告诉用户启动失败时在哪里看。
    environ = {"PATH": os.environ.get("PATH", "")}
    fixture = mcp_server_statuses(environ, home=tmp_path).servers[0].resolved
    assert fixture is not None
    trust_mcp_server(mcp_trust_path(tmp_path), "fixture", fixture.fingerprint)
    assert mcp_doctor_lines(environ, home=tmp_path)[0] == (
        "- MCP fixture：已信任，会话开始时启动"
        "（这里没有试运行；启动失败或有工具被跳过时，界面底部会提示，按 F1 看原因）"
    )
