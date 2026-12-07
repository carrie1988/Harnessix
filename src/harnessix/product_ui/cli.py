"""`harnessix code`的入口：解析命令行、运行启动预检、装配终端界面并启动Agent Server子进程。

子命令`configure`、`doctor`、`approvals`在这里分派，默认行为是打开全屏终端界面。其他入口
（`exec`、`data`）也使用这里的约定：默认配置文件、默认状态目录、Agent Server的启动命令。

本模块不负责：预检项本身（`product_runtime.preflight`）、界面与交互（`app`、`controller`）、
Agent Server的实现。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NoReturn
from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.models.config import provider_kind_traits
from harnessix.product_config.cli_json import print_json
from harnessix.product_config.codec import load_product_config
from harnessix.product_config.endpoint_probe import EndpointProbe, probe_provider_endpoint
from harnessix.product_config.errors import ProductConfigError
from harnessix.product_config.mcp_status import (
    mcp_doctor_lines,
    mcp_startup_line,
    trusted_mcp_servers,
)
from harnessix.product_config.product_contracts import (
    PreflightMode,
    ProductPreflightReport,
)
from harnessix.product_config.zero_config import zero_config_wanted
from harnessix.product_runtime.preflight.runner import (
    ProductPreflightRequest,
    run_product_preflight,
)
from harnessix.product_ui.activation import activation_arguments
from harnessix.product_ui.approval_automation import ApprovalAutomation
from harnessix.product_ui.approval_rules import CommandRules, rules_path
from harnessix.product_ui.contracts import workspace_identity_fingerprint
from harnessix.product_ui.controller import ProductController, StartRequest
from harnessix.product_ui.cost_estimate import chain_list_price, chain_model_name
from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.git_detection import detected_git_executable
from harnessix.product_ui.preflight_text import remediation_text, sandbox_status_line
from harnessix.product_ui.session import RecoverableAgentSession
from harnessix.product_ui.startup_failure import (
    data_delete_command,
    startup_failure_text,
    workspace_in_use_text,
)
from harnessix.product_ui.state_in_use import state_in_use
from harnessix.product_ui.state_store import ClientStateStore
from harnessix.product_ui.workspace_trust import confirm_workspace_trust
from harnessix.sdk import AgentSDKError, SubprocessAgentTransport

if TYPE_CHECKING:
    from harnessix.product_ui.app import ProductApp


def _start_parser() -> argparse.ArgumentParser:
    """构造打开终端界面（`harnessix code [WORKSPACE]`）的参数解析器。

    `--expected-active-*`是配置切换的比较前提，原样传给Agent Server；没有给出时由`activation`
    读出当前活动指针。

    Returns:
        新的解析器；参数不合法时它的`parse_args`以退出码2结束进程。
    """
    parser = argparse.ArgumentParser(
        prog="harnessix code",
        description="启动Harnessix Code全屏终端产品",
    )
    parser.add_argument("workspace", nargs="?", default=".")
    parser.add_argument("--config")
    parser.add_argument("--action-config")
    parser.add_argument("--profile")
    parser.add_argument("--state-directory")
    parser.add_argument("--resume", type=UUID, metavar="THREAD_ID")
    parser.add_argument("--git-executable")
    parser.add_argument("--expected-active-sha256")
    parser.add_argument("--expected-active-profile")
    parser.add_argument("--expected-active-action-sha256")
    return parser


def _doctor_parser() -> argparse.ArgumentParser:
    """构造`harnessix code doctor`的参数解析器。

    `--no-tui`表示不检查终端依赖；`--json`输出机器可读报告；`--probe-model`另做在线端点探测。

    Returns:
        新的解析器。
    """
    parser = argparse.ArgumentParser(
        prog="harnessix code doctor",
        description="离线检查Harnessix Code启动条件",
    )
    parser.add_argument("workspace", nargs="?", default=".")
    parser.add_argument("--config")
    parser.add_argument("--action-config")
    parser.add_argument("--profile")
    parser.add_argument("--state-directory")
    parser.add_argument("--git-executable")
    parser.add_argument("--no-tui", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--probe-model",
        action="store_true",
        help="额外在线探测活动Profile的端点：模型是否存在、工具调用参数能否解析",
    )
    return parser


def _workspace(value: str) -> Path:
    """把命令行给出的工作区解析成真实存在的目录路径。

    Args:
        value: 命令行给出的工作区路径，相对路径按当前目录解析。

    Returns:
        解析符号链接之后的绝对路径。

    Raises:
        ProductUIError: `product_workspace_invalid`——路径不存在、无法解析或不是目录。
    """
    try:
        path = Path(value).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise ProductUIError("product_workspace_invalid", "产品Workspace不可用") from None
    if not path.is_dir():
        raise ProductUIError("product_workspace_invalid", "产品Workspace不是目录")
    return path


def _default_config() -> Path:
    """给出产品配置文件的默认位置。

    Returns:
        环境变量`HARNESSIX_PRODUCT_CONFIG`的绝对路径；没有设置时为`~/.harnessix/config.json`。
        不检查文件是否存在。
    """
    configured = os.getenv("HARNESSIX_PRODUCT_CONFIG")
    return Path(configured).absolute() if configured else Path.home() / ".harnessix" / "config.json"


def _default_state_directory(workspace: Path) -> Path:
    """工作区状态目录的默认位置。

    环境变量HARNESSIX_PRODUCT_STATE_DIRECTORY优先；否则是`~/.harnessix/workspaces/<指纹>`，
    指纹由工作区的真实路径算出，目录名里不出现路径原文。

    Args:
        workspace: 工作区路径；调用方应传入解析后的真实路径，否则同一工作区会得到不同的指纹。

    Returns:
        状态目录的绝对路径；不创建目录。

    Raises:
        ValueError: 工作区路径为空、含NUL字符或超过16 KiB（见`workspace_identity_fingerprint`）。
    """
    configured = os.getenv("HARNESSIX_PRODUCT_STATE_DIRECTORY")
    if configured:
        return Path(configured).absolute()
    fingerprint = workspace_identity_fingerprint(str(workspace))
    return Path.home() / ".harnessix" / "workspaces" / fingerprint


def _chain_pricing(config: Path, profile: str | None) -> Literal["free", "unknown"]:
    """读取产品配置判断活动Profile链是否全为免费本地端点；读不到时按费用未知处理。

    Args:
        config: 产品配置文件。
        profile: `--profile`给出的Profile；None表示配置里的默认Profile。

    Returns:
        `free`表示活动Profile链全部是本地自托管端点（状态栏显示本地0元，Token上限放宽）；
        配置读不到、格式不对或Profile不存在时为`unknown`。
    """

    try:
        snapshot = load_product_config(config)
    except (OSError, ValueError, KernelError):
        return "unknown"
    try:
        return snapshot.config.chain_pricing(profile)
    except (KeyError, ValueError):
        return "unknown"


# 端点探测请求里用来关闭思考的请求体字段，按Provider的思考协议选取。
_PROBE_THINKING_OFF: dict[str, dict[str, object]] = {
    "vllm_chat_template": {"chat_template_kwargs": {"enable_thinking": False}},
    "dashscope_enable_thinking": {"enable_thinking": False},
    "deepseek_thinking_type": {"thinking": {"type": "disabled"}},
}


def _probe_model(arguments: argparse.Namespace) -> list[EndpointProbe]:
    """按产品配置探测活动Profile的OpenAI兼容端点；配置不可读时报告失败而不抛出。

    流程：
    1. 读配置，取活动Profile链的第一个Profile、它的Provider与API Key环境变量名；任何一步失败
       都返回一条`config`失败；
    2. Provider的协议不是Chat Completions（协议种类的`chat_completions`特征为假）时返回一条
       `endpoint`警告，不探测；
    3. 环境变量没有设置时返回一条`credential`失败；
    4. 关闭思考（按Provider的思考协议选请求体字段）后在线探测端点。

    Args:
        arguments: doctor的参数：`config`、`profile`。

    Returns:
        探测结果列表；任一项状态为`failed`时doctor以退出码2结束。
    """

    config_path = Path(arguments.config).absolute() if arguments.config else _default_config()
    try:
        snapshot = load_product_config(config_path)
        config = snapshot.config
        profile = config.profile_chain(arguments.profile)[0]
        provider = next(
            item for item in config.providers if item.provider_id == profile.provider_id
        )
        variable = next(
            source.environment_variable
            for source in config.secret_sources
            if source.secret == provider.credential
        )
    except (OSError, ValueError, KernelError, StopIteration, KeyError):
        return [EndpointProbe("config", "failed", "产品配置不可读或缺少活动Profile", 0.0)]
    if not provider_kind_traits(provider.kind).chat_completions:
        return [EndpointProbe("endpoint", "warning", "仅支持探测OpenAI兼容端点", 0.0)]
    api_key = os.environ.get(variable)
    if not api_key:
        return [EndpointProbe("credential", "failed", f"环境变量{variable}未设置", 0.0)]
    protocol = provider.thinking_protocol
    return probe_provider_endpoint(
        provider,
        profile.model,
        api_key,
        os.environ,
        extra_body=_PROBE_THINKING_OFF.get(protocol) if protocol else None,
    )


def _action_config(value: str | None) -> Path | None:
    """给出Action配置文件的路径：命令行优先，其次环境变量HARNESSIX_PRODUCT_ACTION_CONFIG。

    Args:
        value: `--action-config`的值；None表示没有给出。

    Returns:
        绝对路径；两处都没有时为None（此时可能启用零配置命令工具）。
    """
    configured = value or os.getenv("HARNESSIX_PRODUCT_ACTION_CONFIG")
    return Path(configured).absolute() if configured else None


def _server_command(
    *,
    config: Path,
    action_config: Path | None = None,
    profile: str | None,
    workspace: Path,
    runtime_state: Path,
    git_executable: str | None,
    expected_active_sha256: str | None = None,
    expected_active_profile: str | None = None,
    expected_active_action_sha256: str | None = None,
    unattended: bool = False,
) -> tuple[str, ...]:
    """拼出启动Agent Server子进程的命令行（用当前解释器运行`harnessix agent-server`）。

    没有Action配置而零配置条件满足时加`--zero-config-actions`，与预检用的是同一判定。末尾附上
    配置切换的前提参数（见`activation`）。

    `exec`与`data`也用它拼命令：启动参数必须与`harnessix code`一致，否则状态目录会因配置变化
    拒绝打开。

    Args:
        config: 产品配置文件的绝对路径。
        action_config: Action配置文件；None表示没有显式配置。
        profile: 活动Profile；None表示配置里的默认Profile。
        workspace: 工作区的真实路径。
        runtime_state: Agent Server的运行状态目录（状态目录下的`runtime`）。
        git_executable: 绑定的Git可执行文件；None表示不传`--git-executable`。
        expected_active_sha256: 用户显式给出的上一活动配置摘要；None表示由`activation`读出。
        expected_active_profile: 用户显式给出的上一活动Profile；None含义同上。
        expected_active_action_sha256: 用户显式给出的上一活动Action配置摘要；None含义同上。
        unattended: 为真时加`--unattended`（无人值守的`exec`）。

    Returns:
        子进程的argv，第一个元素是当前Python解释器，不依赖PATH里的另一个Harnessix。
    """
    command = [
        sys.executable,
        "-m",
        "harnessix",
        "agent-server",
        "--config",
        str(config),
        "--workspace",
        str(workspace),
        "--state-directory",
        str(runtime_state),
    ]
    if profile is not None:
        command.extend(("--profile", profile))
    if action_config is not None:
        command.extend(("--action-config", str(action_config)))
    elif zero_config_wanted(action_config, os.environ):
        # 与预检同一判定；App Server据此生成同一份零配置命令工具。
        command.append("--zero-config-actions")
    if git_executable is not None:
        command.extend(("--git-executable", git_executable))
    if unattended:
        command.append("--unattended")
    explicit = (expected_active_sha256, expected_active_profile, expected_active_action_sha256)
    command.extend(activation_arguments(runtime_state, explicit))
    return tuple(command)


def _product_app_type() -> type[ProductApp]:
    """导入并返回终端应用类；界面依赖在这里才导入，没有安装时给出可照做的说明。

    Returns:
        `ProductApp`类。

    Raises:
        ProductUIError: `tui_dependency_missing`——没有安装Textual。
        ModuleNotFoundError: 缺少的是Textual以外的模块，原样抛出。
    """
    try:
        from harnessix.product_ui.app import ProductApp
    except ModuleNotFoundError as error:
        if error.name == "textual" or (error.name or "").startswith("textual."):
            raise ProductUIError(
                "tui_dependency_missing",
                "缺少终端依赖 Textual，请重新安装 harnessix"
                "（例如 uv tool install --reinstall harnessix）",
            ) from None
        raise
    return ProductApp


def _emit_error(error: ProductUIError) -> None:
    """把错误以单行JSON（code、message、retryable）写到stderr。

    Args:
        error: 要报告的错误。stderr不是终端时非ASCII字符写成`\\uXXXX`（见`cli_json.print_json`）。
    """
    print_json(
        {"code": error.code, "message": error.message, "retryable": error.retryable},
        file=sys.stderr,
        sort_keys=True,
        allow_nan=False,
    )


def _report_json(report: ProductPreflightReport) -> str:
    """把预检报告序列化为按键排序的JSON文本。

    Args:
        report: 预检报告。

    Returns:
        JSON文本，保留非ASCII字符。
    """
    return json.dumps(
        report.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
    )


def _render_preflight(report: ProductPreflightReport) -> str:
    """生成预检报告的文字版：结论、模式与平台，然后每个检查项一行，带修复说明。

    报告可以启动时，失败项是不影响启动的检查，显示为“警告”；不可启动时显示为“失败”。

    Args:
        report: 预检报告。

    Returns:
        多行文字。
    """
    labels = {"passed": "通过", "failed": "警告" if report.ready else "失败", "skipped": "跳过"}
    lines = [
        f"Harnessix Code检查结论：{'可启动' if report.ready else '不可启动'}",
        f"模式：{report.mode}；平台：{report.platform}；报告摘要：{report.report_sha256}",
    ]
    for check in report.checks:
        remediation = _remediation_suffix(check.remediation_id)
        lines.append(
            f"[{labels[check.status]}] {check.category}/{check.check_id}: {check.code}{remediation}"
        )
    return "\n".join(lines)


def _preflight_request(
    arguments: argparse.Namespace,
    *,
    mode: PreflightMode,
    require_tui: bool,
) -> ProductPreflightRequest:
    """把命令行参数整理成预检请求；路径一律取绝对路径，状态目录按工作区的真实路径取默认值。

    Args:
        arguments: 解析后的参数：`workspace`、`config`、`action_config`、`profile`、
            `state_directory`、`git_executable`。
        mode: 预检模式：`startup`（打开界面前）或`doctor`。
        require_tui: 为真时检查终端依赖是否已安装。

    Returns:
        预检请求；工作区解析不了时用它的绝对路径计算默认状态目录，由预检报告工作区不可用。
        请求同时要求检查状态目录下`runtime`里已有数据的格式（ADR 0200）。
    """
    workspace = Path(arguments.workspace).absolute()
    try:
        workspace_identity = workspace.resolve(strict=True)
    except (OSError, RuntimeError):
        workspace_identity = workspace
    state_root = (
        Path(arguments.state_directory).absolute()
        if arguments.state_directory
        else _default_state_directory(workspace_identity)
    )
    action_config = _action_config(arguments.action_config)
    return ProductPreflightRequest(
        mode=mode,
        config_path=Path(arguments.config).absolute() if arguments.config else _default_config(),
        action_config_path=action_config,
        zero_config_actions=zero_config_wanted(action_config, os.environ),
        profile_id=arguments.profile,
        workspace=workspace,
        state_directory=state_root,
        git_executable=(
            Path(arguments.git_executable).absolute() if arguments.git_executable else None
        ),
        require_tui=require_tui,
        store_directory=state_root / "runtime",
    )


def _cleanup_command(arguments: argparse.Namespace, request: ProductPreflightRequest) -> str | None:
    """给出清理本工作区状态目录的`harnessix data delete`完整命令，供旧数据的启动说明使用。

    Args:
        arguments: 解析后的参数；只看用户是否显式给了`--state-directory`。
        request: `_preflight_request`构造的请求，提供工作区与Store目录（状态目录下的`runtime`）。

    Returns:
        命令文本；请求没有Store目录时为None。
    """
    if request.store_directory is None:
        return None
    return data_delete_command(
        request.workspace,
        request.store_directory.parent,
        explicit_state_directory=bool(arguments.state_directory),
    )


def _doctor(argv: Sequence[str]) -> None:
    """`harnessix code doctor`：离线运行预检并输出报告，`--probe-model`时再在线探测端点。

    不创建客户端状态、不启动Agent Server。配置错误与内部错误以单行JSON写到stderr。

    Args:
        argv: `doctor`之后的命令行参数。

    Raises:
        SystemExit: 退出码0——可以启动且探测没有失败；否则为2。
    """
    arguments = _doctor_parser().parse_args(argv)
    arguments.git_executable = detected_git_executable(
        arguments.git_executable, Path(arguments.workspace).absolute()
    )
    try:
        report = run_product_preflight(
            _preflight_request(
                arguments,
                mode="doctor",
                require_tui=not arguments.no_tui,
            )
        )
        probes = _probe_model(arguments) if arguments.probe_model else []
        _print_doctor_report(arguments, report, probes)
        is_healthy = all(item.status != "failed" for item in probes)
        raise SystemExit(0 if report.ready and is_healthy else 2)
    except SystemExit:
        raise
    except ProductConfigError as error:
        _emit_error(ProductUIError(error.code, error.message, retryable=error.retryable))
        raise SystemExit(2) from None
    except Exception:
        _emit_error(ProductUIError("product_internal_failure", "产品检查发生内部错误"))
        raise SystemExit(2) from None


def _print_doctor_report(
    arguments: argparse.Namespace, report: ProductPreflightReport, probes: Sequence[EndpointProbe]
) -> None:
    """把预检报告与端点探测结果写到stdout。

    `--json`时输出一份按键排序的JSON文档，带`--probe-model`时文档另有`model_probe`列表；否则输出
    预检的文字报告，每个端点探测一行，最后是MCP服务器的检查行。

    Args:
        arguments: doctor的参数，看`json`与`probe_model`。
        report: 预检报告。
        probes: 端点探测结果；没有探测时为空。
    """
    if arguments.json:
        document = json.loads(_report_json(report))
        if arguments.probe_model:
            document["model_probe"] = [asdict(item) for item in probes]
        print_json(document, sort_keys=True)
        return
    print(_render_preflight(report))
    for item in probes:
        print(f"- 端点探测 {item.check}：{item.status}（{item.detail}，{item.seconds:.1f}s）")
    sys.stdout.writelines(f"{line}\n" for line in mcp_doctor_lines(os.environ))


def _run_subcommand(values: list[str]) -> bool:
    """`values`以子命令`configure`、`doctor`或`approvals`开头时运行它并返回True，否则返回False。

    子命令的退出码由子命令自己以`SystemExit`给出；返回False时由调用方打开终端界面。

    子命令在导入Textual之前分派，所以配置与诊断不需要终端依赖。

    Args:
        values: `harnessix code`之后的全部命令行参数。

    Returns:
        运行了子命令时为True，否则为False。
    """
    if values and values[0] == "configure":
        from harnessix.product_ui.configure_cli import configure_main

        configure_main(values[1:])
        return True
    if values and values[0] == "doctor":
        _doctor(values[1:])
        return True
    if values and values[0] == "approvals":
        from harnessix.product_ui.approvals_cli import approvals_main

        approvals_main(values[1:])
        return True
    return False


def _open_interface(arguments: argparse.Namespace, config: Path) -> None:
    """运行启动预检，通过后打开全屏终端界面，直到界面关闭。

    步骤：

    1. 运行启动预检；未通过时把给用户的说明写到stderr，抛出`SystemExit(2)`。
    2. 确定工作区与状态目录，组装Agent Server子进程的启动命令；会话正被另一个Harnessix使用
       （服务端的状态宿主锁被占）时把说明写到stderr，抛出`SystemExit(2)`。
    3. 打开`ClientStateStore`（界面运行期间持有状态目录的排他锁；锁被另一个界面占着时同样说明并
       以2退出），创建可恢复的Session与Controller，运行界面；Agent Server子进程随界面关闭而回收。
    4. 界面报告没有安全关闭时抛出`SystemExit(2)`。

    其余异常原样上抛，由`code_main`转成单行JSON错误。

    Args:
        arguments: 打开界面的参数（`code_main`已填好`git_executable`）。
        config: 产品配置文件的绝对路径。

    Raises:
        SystemExit: 退出码2——预检未通过、工作区正被另一个Harnessix使用，或界面没有安全关闭。
        ProductUIError: `tui_dependency_missing`、`product_workspace_invalid`、客户端状态错误等。
        AgentSDKError: 连接失败且没有被界面处理。
    """
    # 1. 启动预检；未通过时给出可照做的说明。
    request = _preflight_request(arguments, mode="startup", require_tui=True)
    preflight = run_product_preflight(request)
    if not preflight.ready:
        cleanup = _cleanup_command(arguments, request)
        print(startup_failure_text(preflight, config, cleanup_command=cleanup), file=sys.stderr)
        raise SystemExit(2)
    # 2. 工作区、状态目录与Agent Server的启动命令；会话正被另一个Harnessix使用时先说明，
    #    否则服务端启动即退出，界面只显示“连接中断”。
    app_type = _product_app_type()
    workspace = _workspace(arguments.workspace)
    state_root = (
        Path(arguments.state_directory).absolute()
        if arguments.state_directory
        else _default_state_directory(workspace)
    )
    if state_in_use(state_root / "runtime"):
        _refuse_workspace_in_use()
    command = _server_command(
        config=config,
        action_config=_action_config(arguments.action_config),
        profile=arguments.profile,
        workspace=workspace,
        runtime_state=state_root / "runtime",
        git_executable=arguments.git_executable,
        expected_active_sha256=arguments.expected_active_sha256,
        expected_active_profile=arguments.expected_active_profile,
        expected_active_action_sha256=arguments.expected_active_action_sha256,
    )
    # 3. 持有状态目录的排他锁运行界面；锁被占说明另一个界面还开着（它的服务端可能已经退出）。
    try:
        opened = ClientStateStore(state_root, workspace_identity=str(workspace))
    except ProductUIError as error:
        if error.code != "client_state_busy":
            raise
        _refuse_workspace_in_use()
    with opened as store:
        session = RecoverableAgentSession(store, lambda: SubprocessAgentTransport(command))
        controller = ProductController(
            session,
            pricing=_chain_pricing(config, arguments.profile),
            list_price=chain_list_price(config, arguments.profile),
            sandbox=sandbox_status_line(preflight),
            model=chain_model_name(config, arguments.profile),
            automation=ApprovalAutomation(
                command_rules=CommandRules(workspace, rules_path(state_root))
            ),
        )
        report = app_type(
            controller,
            StartRequest(
                workspace=str(workspace),
                resume_thread_id=arguments.resume,
                # Agent Server子进程继承本进程的环境，这里算出的就是它要启动的那些Server。
                connecting_note=mcp_startup_line(trusted_mcp_servers(os.environ)),
            ),
        ).run()
    # 4. 界面没有安全关闭时以退出码2结束。
    if report is not None and not report.clean:
        raise SystemExit(2)


def _refuse_workspace_in_use() -> NoReturn:
    """把“工作区正被另一个Harnessix使用”的说明写到stderr，以退出码2结束。

    Raises:
        SystemExit: 总是抛出，退出码2（与预检未通过相同）。
    """
    print(workspace_in_use_text(), file=sys.stderr)
    raise SystemExit(2)


def _remediation_suffix(remediation_id: str | None) -> str:
    """生成修复动作的说明后缀：没有修复动作时为空串；有说明文字时附在动作标识之后的括号里。

    Args:
        remediation_id: 检查项给出的修复动作标识；None表示没有。

    Returns:
        “；修复动作：<标识>”，`remediation_text`有说明时再附“（<说明>）”。
    """
    if remediation_id is None:
        return ""
    text = remediation_text(remediation_id)
    return f"；修复动作：{remediation_id}" + (f"（{text}）" if text else "")


def code_main(argv: Sequence[str] | None = None) -> None:
    """`harnessix code`的入口：分派子命令，或打开全屏终端界面。

    打开界面之前依次：确认工作区信任、探测Git、运行启动预检。界面运行期间持有工作区状态目录的
    排他锁；Agent Server作为子进程启动，随界面关闭而回收。

    Args:
        argv: 命令行参数；省略时取`sys.argv[1:]`。

    Raises:
        SystemExit: 退出码2——用户没有信任工作区、启动预检未通过、工作区正被另一个Harnessix使用、
            界面没有安全关闭，或发生错误。前两种不能启动的情况stderr是给用户的说明文字，其余错误是
            单行JSON。
    """
    # 子命令优先。
    values = list(sys.argv[1:] if argv is None else argv)
    if _run_subcommand(values):
        return
    # 打开界面之前：工作区信任与Git探测。
    arguments = _start_parser().parse_args(values)
    if not confirm_workspace_trust(Path(arguments.workspace).absolute()):
        raise SystemExit(2)
    arguments.git_executable = detected_git_executable(
        arguments.git_executable, Path(arguments.workspace).absolute()
    )
    config = Path(arguments.config).absolute() if arguments.config else _default_config()
    # 预检与界面；异常一律转成单行JSON错误与退出码2。
    try:
        _open_interface(arguments, config)
    except SystemExit:
        raise
    except AgentSDKError as error:
        _emit_error(ProductUIError(error.code, error.message, retryable=error.retryable))
        raise SystemExit(2) from None
    except ProductUIError as error:
        _emit_error(error)
        raise SystemExit(2) from None
    except Exception:
        _emit_error(ProductUIError("product_internal_failure", "终端产品发生内部错误"))
        raise SystemExit(2) from None
