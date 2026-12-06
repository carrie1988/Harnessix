"""`harnessix code configure`：先选服务商和模型，再写入不含API Key值的产品配置。

国内用户不必自己查接口地址和模型名：交互模式先列出DeepSeek、阿里云百炼、智谱和“其他”，再列该家
推荐模型与人民币牌价；地址和Key变量名取自服务商预设，上下文窗口、思考方式与等待时间按已核对的
端点表填写。命令行给出的字段优先且不再询问，`--vendor`供脚本使用。成功后用中文说明下一步；
`--json`保留原有的JSON回执与错误格式。
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from pydantic import ValidationError

from harnessix.models.config import (
    PROVIDER_KIND_TRAITS,
    PROVIDER_KINDS,
    ProviderKind,
    is_private_network_host,
)
from harnessix.product_config.errors import ProductConfigError
from harnessix.product_config.product_contracts import ConfigurationDraft
from harnessix.product_config.vendors import (
    VENDOR_IDS,
    VENDOR_PROVIDER_KIND,
    VENDORS,
    Vendor,
    VendorModel,
    vendor_by_id,
)
from harnessix.product_config.wizard import (
    ConfigurationWriteRequest,
    auto_tool_choice_only,
    current_config_digest,
    effort_tiers_verified,
    known_context_window,
    thinking_preset,
    write_product_config,
)
from harnessix.product_ui.cli import _default_config, _emit_error
from harnessix.product_ui.cost_estimate import chain_model_name, list_price_for
from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.startup_failure import api_key_setup_text

# 手动填写接口时默认的API Key环境变量名。
_MANUAL_API_KEY_ENV = "MODEL_API_KEY"
# 服务商菜单的最后一项：选它即按OpenAI兼容接口手动填写地址与模型名。
_OTHER_VENDOR = "其他兼容 OpenAI 接口的服务（手动填写地址和模型名）"
# 模型菜单的最后一项：选它即手动输入模型名。
_OTHER_MODEL = "手动输入其他模型名"
# 写了`--thinking`、但端点没有任何已核对的思考协议时的拒绝说明（错误码
# `product_configure_invalid`）：给出去掉参数、指定协议、声明不思考三条出路。
_THINKING_WITHOUT_SWITCH = (
    "这个服务和模型没有已核对的思考开关，--thinking 的设置到不了模型。"
    "请去掉 --thinking；或用 --thinking-protocol 指定开关格式"
    "（dashscope_enable_thinking 或 deepseek_thinking_type）；"
    "确认模型本身不思考时，用 --thinking-protocol none"
)
# 写了`--thinking-effort`或`--thinking-budget`、但服务和模型没有核实过强度档位（或关闭了思考）
# 时的拒绝说明。
_EFFORT_NOT_VERIFIED = (
    "这个服务和模型没有核实过思考强度档位或思考上限，"
    "--thinking-effort、--thinking-budget 的设置到不了模型"
    "（目前核实过的是阿里云百炼的 qwen3.8-max、qwen3.8-flash，且没有关闭思考）。请去掉这两个参数"
)
# 同时写了思考强度与思考Token上限时的拒绝说明：两者只能取一。
_EFFORT_WITH_BUDGET = (
    "--thinking-effort 和 --thinking-budget 只能设置一个：设置上限后不再发送强度档位"
)


@dataclass(frozen=True, slots=True)
class _Endpoint:
    """选定的接口；手动填写时没有服务商。

    由`_endpoint`按命令行参数与交互选择得出，供`_draft`生成配置草案、`_success_text`说明下一步。

    Attributes:
        vendor: 选定的服务商预设；手动填写时为None。
        provider_kind: 接口协议，取值见`models.config.ProviderKind`；服务商预设一律是
            `VENDOR_PROVIDER_KIND`（OpenAI兼容接口）。交互输入的值未经校验，可能不是已登记的协议。
        base_url: 接口地址（Base URL）。
        model: 模型名。
        api_key_env: 存放API Key的环境变量名；配置里只写这个名字，不写Key的值。
    """

    vendor: Vendor | None
    provider_kind: ProviderKind
    base_url: str
    model: str
    api_key_env: str


@dataclass(frozen=True, slots=True)
class _Replacement:
    """是否替换已有配置，以及替换时期望的原文件摘要。

    Attributes:
        replace: 允许覆盖已有的配置文件。
        expected_source_sha256: 期望的原文件SHA-256；写入时文件已被改动则冲突。
    """

    replace: bool
    expected_source_sha256: str | None


class _KeepExisting(Exception):
    """用户在“是否替换已有配置”时回答了否；`configure_main`捕获它，打印“已保留原有配置”后正常结束。"""


def _build_parser() -> argparse.ArgumentParser:
    """构造`harnessix code configure`的参数解析器。

    参数分四组依次登记，`--help`按登记顺序列出：模型端点与密钥、思考与工具调用、上下文窗口与
    网络、写入与输出方式。

    Returns:
        新的解析器；参数不合法时它的`parse_args`以退出码2结束进程。
    """
    parser = argparse.ArgumentParser(
        prog="harnessix code configure",
        description="选择模型服务商和模型，生成不含API Key值的Harnessix Code配置",
    )
    _add_endpoint_arguments(parser)
    _add_thinking_arguments(parser)
    _add_network_arguments(parser)
    _add_output_arguments(parser)
    return parser


def _add_endpoint_arguments(parser: argparse.ArgumentParser) -> None:
    """登记模型端点与密钥的参数：配置文件、服务商、Provider、Profile、端点、模型与API Key来源。

    Args:
        parser: 要登记参数的解析器，原地修改。
    """
    parser.add_argument("--config")
    parser.add_argument(
        "--vendor",
        choices=VENDOR_IDS,
        help="模型服务商：deepseek（DeepSeek 官方）、bailian（阿里云百炼）、zhipu（智谱）",
    )
    parser.add_argument("--provider-kind", choices=PROVIDER_KINDS)
    parser.add_argument("--provider-id", default="primary")
    parser.add_argument("--profile-id", default="primary")
    parser.add_argument("--base-url")
    parser.add_argument("--model")
    parser.add_argument("--secret-name", default="model-api-key")
    parser.add_argument("--secret-version", default="environment-v1")
    parser.add_argument(
        "--api-key-env",
        help="存放API Key的环境变量名；默认按服务商（如DASHSCOPE_API_KEY），否则MODEL_API_KEY",
    )
    parser.add_argument(
        "--output-token-parameter",
        choices=("max_completion_tokens", "max_tokens"),
    )


def _add_thinking_arguments(parser: argparse.ArgumentParser) -> None:
    """登记思考与工具调用的参数：思考协议、思考时机、思考强度、思考Token上限与工具选择。

    Args:
        parser: 要登记参数的解析器，原地修改。
    """
    # auto：已求证端点与模型族默认开启思考（只在工具步骤）；none：不发送任何思考参数。
    parser.add_argument(
        "--thinking-protocol",
        choices=("auto", "none", "dashscope_enable_thinking", "deepseek_thinking_type"),
        default="auto",
    )
    parser.add_argument("--thinking", choices=("tool_steps", "every_step", "off"))
    parser.add_argument(
        "--thinking-effort",
        choices=("low", "medium", "high"),
        help="思考强度：low、medium（已核实模型的默认值）、high；只对核实过强度档位的服务和模型有效",
    )
    parser.add_argument(
        "--thinking-budget",
        type=int,
        help="思考Token上限（高级选项，256起）：到达后模型停止思考并作答；设置后不再发送思考强度",
    )
    parser.add_argument("--tool-choice", choices=("auto", "send", "omit"), default="auto")


def _add_network_arguments(parser: argparse.ArgumentParser) -> None:
    """登记上下文窗口与网络的参数：上下文窗口、自托管端点、HTTP代理与失败重试次数。

    Args:
        parser: 要登记参数的解析器，原地修改。
    """
    parser.add_argument(
        "--context-window-tokens",
        type=int,
        help="模型的上下文窗口（Token）；已知云模型自动填写，自托管模型建议手动指定",
    )
    parser.add_argument(
        "--self-hosted",
        action="store_true",
        help="声明这是你自己部署在内网的模型端点：允许明文HTTP，并按本地模型配置",
    )
    parser.add_argument(
        "--proxy-url",
        help="经本机HTTP代理访问云端点，如http://127.0.0.1:7890；优先于HTTPS_PROXY等环境变量",
    )
    parser.add_argument(
        "--service-failure-retries",
        type=int,
        help=(
            "模型请求因网络中断、限流、服务端错误失败后最多自动重试的次数，一次请求最多尝试N+1次"
            "（最多6次）；不设置时沿用配置里的尝试次数，0为不重试"
        ),
    )


def _add_output_arguments(parser: argparse.ArgumentParser) -> None:
    """登记写入与输出方式的参数：是否覆盖、期望的原文件摘要、非交互模式与JSON输出。

    Args:
        parser: 要登记参数的解析器，原地修改。
    """
    parser.add_argument("--replace", action="store_true")
    parser.add_argument("--expected-source-sha256")
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument("--json", action="store_true", help="输出JSON回执与JSON错误，供脚本使用")


def configure_main(argv: Sequence[str]) -> None:
    """`harnessix code configure`的入口：选定服务商与模型，写入不含API Key值的产品配置。

    命令行给出的字段优先且不再询问；交互模式下已有配置时先确认是否替换。成功后打印下一步说明，
    `--json`时打印JSON回执。

    流程：
    1. 解析参数，确定配置文件路径（`--config`或默认路径）；
    2. 决定是否替换已有配置（`_replacement`），用户选择保留时打印说明后正常返回；
    3. 确定接口（`_endpoint`）并合成配置草案（`_draft`）；
    4. 以比较并替换的方式写入配置（期望的原文件摘要不符时冲突）；
    5. 成功时打印JSON回执或中文的下一步说明；任何一步失败都经`_fail`报告并以退出码2结束。

    Args:
        argv: 子命令之后的命令行参数。

    Raises:
        SystemExit: 退出码2——参数不完整或不合法、配置无法写入，或用户中断。
    """
    # 1. 参数与配置文件路径。
    arguments = _build_parser().parse_args(argv)
    path = Path(arguments.config).absolute() if arguments.config else _default_config()
    try:
        # 2～4. 是否替换、接口、草案与写入。
        replacement = _replacement(arguments, path)
        endpoint = _endpoint(arguments)
        receipt = write_product_config(
            ConfigurationWriteRequest(
                path=path,
                draft=_draft(arguments, endpoint),
                expected_source_sha256=replacement.expected_source_sha256,
                replace=replacement.replace,
            )
        )
        # 5. 回执或下一步说明；以下各分支把失败统一成`ProductUIError`后报告。
        if arguments.json:
            print(
                json.dumps(
                    receipt.model_dump(mode="json"),
                    ensure_ascii=False,
                    sort_keys=True,
                    allow_nan=False,
                )
            )
        else:
            print(_success_text(path, endpoint))
    except _KeepExisting:
        print("已保留原有配置，没有修改。")
    except ProductConfigError as error:
        message = error.message
        if error.code == "product_config_permissions" and not arguments.json:
            message = _config_directory_problem(path) or message
        _fail(arguments, ProductUIError(error.code, message, retryable=error.retryable))
    except ValidationError:
        _fail(arguments, ProductUIError("product_configure_invalid", "配置向导参数不符合契约"))
    except ProductUIError as error:
        _fail(arguments, error)
    except Exception:
        _fail(arguments, ProductUIError("product_internal_failure", "配置向导发生内部错误"))


def _config_directory_problem(path: Path) -> str | None:
    """配置目录不合规时指出是哪个目录、差在哪里、怎样改；判断不出时返回None，沿用通用提示。

    只在写入报`product_config_permissions`且不是`--json`时调用。

    Args:
        path: 配置文件路径，检查它的父目录。

    Returns:
        目录不是真实目录（符号链接或文件）、不属于当前用户、或权限不是700时的一句中文说明与修正
        办法；目录读不到状态、非POSIX系统上已是真实目录、或检查全部通过时为None。
    """

    directory = path.parent
    try:
        info = directory.lstat()
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return f"配置目录 {directory} 不是普通目录（可能是符号链接或文件），请换一个目录"
    if os.name != "posix":
        return None
    if info.st_uid != os.getuid():
        return f"配置目录 {directory} 不属于当前用户，请换一个你自己的目录"
    mode = stat.S_IMODE(info.st_mode)
    if mode != 0o700:
        return (
            f"配置目录 {directory} 的权限是 {mode:o}，需要 700（只允许你自己访问）。"
            f"运行 chmod 700 {shlex.quote(str(directory))} 后重试"
        )
    return None


def _fail(arguments: argparse.Namespace, error: ProductUIError) -> None:
    """报告失败并以退出码2结束：`--json`时写JSON错误，否则写一行中文说明。

    Args:
        arguments: 解析后的参数，只看`json`。
        error: 要报告的错误；非`--json`时只显示它的说明，不显示错误码。

    Raises:
        SystemExit: 总是以退出码2抛出。
    """
    if arguments.json:
        _emit_error(error)
    else:
        print(f"配置没有完成：{error.message}", file=sys.stderr)
    raise SystemExit(2)


def _replacement(arguments: argparse.Namespace, path: Path) -> _Replacement:
    """交互模式下已有配置时先问是否替换；替换以此刻的文件摘要为期望值，期间被改写则冲突。

    Args:
        arguments: 解析后的参数。
        path: 配置文件路径。

    Returns:
        给了`--replace`、`--expected-source-sha256`或`--non-interactive`，或配置文件不存在时，
        原样取命令行的两个值；交互确认替换时为“替换，期望摘要为此刻文件的SHA-256”。

    Raises:
        _KeepExisting: 用户没有回答y或yes。
        ProductUIError: `product_configure_interrupted`——输入被中断（EOF或Ctrl+C）。
    """

    explicit = _Replacement(arguments.replace, arguments.expected_source_sha256)
    if arguments.replace or arguments.expected_source_sha256 or arguments.non_interactive:
        return explicit
    if not (path.exists() or path.is_symlink()):
        return explicit
    model = chain_model_name(path, None)
    current = f"（当前模型 {model}）" if model else ""
    answer = _ask(f"已有配置：{path}{current}。重新配置会替换它，继续吗？[y/N]: ")
    if answer.lower() not in {"y", "yes"}:
        raise _KeepExisting
    return _Replacement(True, current_config_digest(path))


def _endpoint(arguments: argparse.Namespace) -> _Endpoint:
    """确定要配置的接口。

    依次：`--vendor`指定的服务商；给了`--base-url`或`--provider-kind`时按手动填写；非交互模式下
    两者都没有则报缺少参数；否则交互选择服务商（选“其他”即手动填写）。

    Args:
        arguments: 解析后的参数。

    Returns:
        选定的接口。

    Raises:
        ProductUIError: `product_configure_arguments_required`——非交互模式下缺少服务商或手动
            字段；`product_configure_invalid`——`--vendor`与`--provider-kind anthropic`同用；
            `product_configure_interrupted`——交互输入被中断。
    """
    if arguments.vendor:
        return _vendor_endpoint(arguments, vendor_by_id(arguments.vendor))
    if arguments.base_url or arguments.provider_kind:
        return _manual_endpoint(arguments, arguments.provider_kind)
    if arguments.non_interactive:
        raise ProductUIError(
            "product_configure_arguments_required",
            "缺少服务商：用 --vendor 选择 deepseek、bailian 或 zhipu；"
            "其他服务用 --provider-kind、--base-url、--model 填写",
        )
    vendor = _choose_vendor()
    if vendor is None:
        return _manual_endpoint(arguments, VENDOR_PROVIDER_KIND)
    return _vendor_endpoint(arguments, vendor)


def _vendor_endpoint(arguments: argparse.Namespace, vendor: Vendor) -> _Endpoint:
    """服务商预设的接口：地址、模型与Key变量名取预设，命令行给出的值优先；交互模式下再选模型。

    Args:
        arguments: 解析后的参数。
        vendor: 选定的服务商。

    Returns:
        OpenAI兼容接口（协议种类为`VENDOR_PROVIDER_KIND`）；没有`--model`时非交互模式取该家默认模型，
        交互模式经菜单选择。

    Raises:
        ProductUIError: `product_configure_invalid`——同时给了另一种协议的`--provider-kind`
            （例如`--provider-kind anthropic`）。
    """
    if arguments.provider_kind not in (None, VENDOR_PROVIDER_KIND):
        other_protocol = PROVIDER_KIND_TRAITS[arguments.provider_kind].display_name
        raise ProductUIError(
            "product_configure_invalid",
            f"--vendor 使用 OpenAI 兼容接口，不能与 {other_protocol} 接口同用",
        )
    base_url = arguments.base_url or vendor.base_url
    model = arguments.model or (
        vendor.default_model.model if arguments.non_interactive else _choose_model(vendor, base_url)
    )
    api_key_env = arguments.api_key_env or vendor.api_key_env
    return _Endpoint(vendor, VENDOR_PROVIDER_KIND, base_url, model, api_key_env)


def _manual_endpoint(arguments: argparse.Namespace, provider_kind: str | None) -> _Endpoint:
    """手动填写的接口：缺少的字段在交互模式下询问，非交互模式下报缺少参数。

    Args:
        arguments: 解析后的参数。
        provider_kind: 已知的接口协议；None表示需要询问。交互输入的值不在这里校验，由配置草案
            的合同校验拒绝。

    Returns:
        没有服务商的接口，Key变量名默认`MODEL_API_KEY`。

    Raises:
        ProductUIError: `product_configure_arguments_required`——缺少必填字段。
    """
    quiet = arguments.non_interactive
    kind = provider_kind or _prompt(None, f"Provider类型({'/'.join(PROVIDER_KINDS)})", quiet)
    base_url = _prompt(arguments.base_url, "接口地址（Base URL）", quiet)
    model = _prompt(arguments.model, "模型名", quiet)
    api_key_env = arguments.api_key_env or _MANUAL_API_KEY_ENV
    return _Endpoint(None, cast(ProviderKind, kind), base_url, model, api_key_env)


def _choose_vendor() -> Vendor | None:
    """交互列出服务商菜单（最后一项为“其他”）并读取选择。

    Returns:
        选中的服务商；选“其他”时为None。

    Raises:
        ProductUIError: `product_configure_interrupted`——输入被中断。
    """
    index = _menu("选择模型服务商：", [item.label for item in VENDORS] + [_OTHER_VENDOR])
    return VENDORS[index] if index < len(VENDORS) else None


def _choose_model(vendor: Vendor, base_url: str) -> str:
    """交互列出该服务商的推荐模型与牌价（第一项标为推荐），最后一项为手动输入。

    Args:
        vendor: 选定的服务商。
        base_url: 实际使用的接口地址，用来查牌价。

    Returns:
        选中的模型名，或手动输入的模型名。

    Raises:
        ProductUIError: `product_configure_interrupted`——输入被中断；
            `product_configure_arguments_required`——手动输入为空。
    """
    options = [
        _model_option(base_url, item, recommended=index == 0)
        for index, item in enumerate(vendor.models)
    ]
    index = _menu(f"选择模型（{vendor.name}，价格为每百万 Token）：", [*options, _OTHER_MODEL])
    if index < len(vendor.models):
        return vendor.models[index].model
    return _prompt(None, "模型名", False)


def _model_option(base_url: str, item: VendorModel, *, recommended: bool) -> str:
    """生成模型菜单里的一项文字。

    Args:
        base_url: 接口地址，用来查牌价。
        item: 服务商预设里的模型。
        recommended: 为真时在说明后加“（推荐）”。

    Returns:
        “模型名  说明”，有已核对的牌价时再附“ · 输入 ¥x / 输出 ¥y”（元/百万 Token）。
    """
    text = f"{item.model}  {item.note}{'（推荐）' if recommended else ''}"
    price = list_price_for(base_url, item.model)
    if price is None:
        return text
    return f"{text} · 输入 ¥{price.input_per_million} / 输出 ¥{price.output_per_million}"


def _menu(title: str, options: Sequence[str]) -> int:
    """列出带序号的选项；直接回车选第一项，输错时重新询问。

    Args:
        title: 菜单标题。
        options: 各项文字，按显示顺序。

    Returns:
        选中项的下标，从0开始。

    Raises:
        ProductUIError: `product_configure_interrupted`——输入被中断。
    """

    print(title)
    for number, text in enumerate(options, start=1):
        print(f"  {number}) {text}")
    while True:
        answer = _ask("输入序号 [1]: ")
        if not answer:
            return 0
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer) - 1
        print(f"请输入 1～{len(options)} 之间的序号。")


def _ask(prompt: str) -> str:
    """在终端询问一行输入。

    Args:
        prompt: 提示文字。

    Returns:
        去掉首尾空白的输入。

    Raises:
        ProductUIError: `product_configure_interrupted`——收到EOF或Ctrl+C。
    """
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        raise ProductUIError("product_configure_interrupted", "配置向导已中断") from None


def _prompt(value: str | None, label: str, non_interactive: bool) -> str:
    """取一个必填字段：已有值直接用，否则询问。

    Args:
        value: 命令行给出的值；None或全是空白表示没有给出。
        label: 字段名，用于提问与错误说明。
        non_interactive: 为真时不询问，缺少即报错。

    Returns:
        命令行的值（原样）或输入的值（已去掉首尾空白）。

    Raises:
        ProductUIError: `product_configure_arguments_required`——非交互模式下缺少，或用户没有输入。
    """
    if value is not None and value.strip():
        return value
    if non_interactive:
        raise ProductUIError("product_configure_arguments_required", f"缺少配置字段：{label}")
    entered = _ask(f"{label}: ")
    if not entered:
        raise ProductUIError("product_configure_arguments_required", f"缺少配置字段：{label}")
    return entered


def _self_hosted_choice(arguments: argparse.Namespace, base_url: str) -> bool:
    """内网端点是否按自托管处理：命令行声明优先，交互模式询问，非交互默认否。

    Args:
        arguments: 解析后的参数。
        base_url: 接口地址。

    Returns:
        给了`--self-hosted`时为True；主机不是内网地址时为False；非交互模式下的内网HTTPS端点为
        False；交互模式下按回答（y或yes为True）。

    Raises:
        ProductUIError: `product_configure_self_hosted_required`——非交互模式下内网HTTP端点没有
            声明自托管；`product_configure_interrupted`——输入被中断。
    """

    url = urlsplit(base_url)
    if arguments.self_hosted:
        return True
    if not is_private_network_host(url.hostname):
        return False
    if arguments.non_interactive:
        if url.scheme == "http":
            raise ProductUIError(
                "product_configure_self_hosted_required",
                "内网HTTP端点需要显式声明自托管：加 --self-hosted",
            )
        return False
    answer = _ask("这是你自己部署的模型吗？选是才允许明文HTTP并按本地模型配置 [y/N]: ")
    return answer.lower() in {"y", "yes"}


def _draft(arguments: argparse.Namespace, endpoint: _Endpoint) -> ConfigurationDraft:
    """把选定的接口与命令行参数合成配置草案；已知云模型的上下文窗口在没有显式给出时自动填写。

    Args:
        arguments: 解析后的参数。
        endpoint: 选定的接口。

    Returns:
        通过合同校验的配置草案。

    Raises:
        ProductUIError: 自托管判断与思考参数解析的拒绝（见`_self_hosted_choice`、
            `_thinking_options`）。
        pydantic.ValidationError: 字段不符合合同；`configure_main`把它转为
            `product_configure_invalid`。
    """
    self_hosted = _self_hosted_choice(arguments, endpoint.base_url)
    chat_completions = _uses_chat_completions(endpoint.provider_kind)
    return ConfigurationDraft.model_validate(
        {
            "provider_kind": endpoint.provider_kind,
            "provider_id": arguments.provider_id,
            "profile_id": arguments.profile_id,
            "base_url": endpoint.base_url,
            "model": endpoint.model,
            "secret_name": arguments.secret_name,
            "secret_version": arguments.secret_version,
            "environment_variable": endpoint.api_key_env,
            "output_token_parameter": arguments.output_token_parameter,
            "self_hosted": self_hosted,
            "proxy_url": arguments.proxy_url,
            "service_failure_retries": arguments.service_failure_retries,
            "context_window_tokens": arguments.context_window_tokens
            or (
                known_context_window(endpoint.base_url, endpoint.model)
                if chat_completions
                else None
            ),
            **_thinking_options(arguments, endpoint, self_hosted=self_hosted),
        }
    )


def _uses_chat_completions(provider_kind: ProviderKind) -> bool:
    """判断接口协议是否为Chat Completions；没有登记的协议一律为否。

    交互模式下协议种类是用户输入的原文（`_manual_endpoint`只做了类型转换），此时还没有经过配置草案的
    合同校验，所以这里不能假定它已登记；未登记的值按“不是Chat Completions”处理，随后由配置草案的
    合同校验拒绝。

    Args:
        provider_kind: 接口协议；可能是未经校验的用户输入。

    Returns:
        协议已登记且`chat_completions`特征为真时为真，否则为假。
    """
    traits = PROVIDER_KIND_TRAITS.get(provider_kind)
    return traits is not None and traits.chat_completions


def _thinking_options(
    arguments: argparse.Namespace, endpoint: _Endpoint, *, self_hosted: bool
) -> dict[str, object]:
    """把思考相关参数解析为草案字段：auto只对已求证端点预设，显式值优先。

    用户写了--thinking而没有任何协议能把它送达模型时拒绝配置，不生成一份设置不生效的文件。

    规则：
    1. 只有Chat Completions协议的接口查思考预设；预设是（思考协议，是否省略`tool_choice`）；
    2. `--thinking-protocol auto`取预设的协议，没有预设而又写了`--thinking`时拒绝；`none`表示
       不发送任何思考参数；其余值原样使用；
    3. `--tool-choice omit`，或`auto`且预设或端点要求省略时，草案省略`tool_choice`；
    4. 思考强度与上限经`_thinking_bounds`判断。

    Args:
        arguments: 解析后的参数。
        endpoint: 选定的接口。
        self_hosted: 端点是否按自托管处理（影响预设）。

    Returns:
        草案的思考相关字段：`thinking_protocol`、`omit_tool_choice`、`thinking`，以及可能有的
        `thinking_effort`与`thinking_budget_tokens`。

    Raises:
        ProductUIError: `product_configure_invalid`——思考设置到不了模型。
    """

    preset = (
        thinking_preset(endpoint.base_url, endpoint.model, self_hosted=self_hosted)
        if _uses_chat_completions(endpoint.provider_kind)
        else None
    )
    protocol = arguments.thinking_protocol
    if protocol == "auto":
        protocol = preset[0] if preset is not None else None
        if protocol is None and arguments.thinking is not None:
            raise ProductUIError("product_configure_invalid", _THINKING_WITHOUT_SWITCH)
    elif protocol == "none":
        protocol = None
    endpoint_omits = (preset is not None and preset[1]) or auto_tool_choice_only(endpoint.base_url)
    omit = arguments.tool_choice == "omit" or (arguments.tool_choice == "auto" and endpoint_omits)
    return {
        "thinking_protocol": protocol,
        "omit_tool_choice": omit,
        "thinking": arguments.thinking,
        **_thinking_bounds(arguments, endpoint, protocol),
    }


def _thinking_bounds(
    arguments: argparse.Namespace, endpoint: _Endpoint, protocol: str | None
) -> dict[str, object]:
    """思考强度与思考Token上限只对核实过的服务和模型生效；到不了模型的设置直接拒绝。

    Args:
        arguments: 解析后的参数。
        endpoint: 选定的接口。
        protocol: 已确定的思考协议；None表示不发送思考参数。

    Returns:
        两者都没写时为空字典；否则为`thinking_effort`与`thinking_budget_tokens`（其中一个为None）。

    Raises:
        ProductUIError: `product_configure_invalid`——两者同时写了；或协议不是
            `dashscope_enable_thinking`、模型没有核实过档位、或`--thinking off`。
    """

    effort, budget = arguments.thinking_effort, arguments.thinking_budget
    if effort is None and budget is None:
        return {}
    if effort is not None and budget is not None:
        raise ProductUIError("product_configure_invalid", _EFFORT_WITH_BUDGET)
    verified = protocol == "dashscope_enable_thinking" and effort_tiers_verified(
        endpoint.base_url, endpoint.model
    )
    if not verified or arguments.thinking == "off":
        raise ProductUIError("product_configure_invalid", _EFFORT_NOT_VERIFIED)
    return {"thinking_effort": effort, "thinking_budget_tokens": budget}


def _success_text(path: Path, endpoint: _Endpoint) -> str:
    """配置成功后的下一步：未设置Key时给出设置命令，再说明怎样启动。

    Args:
        path: 已写入的配置文件。
        endpoint: 配置的接口。

    Returns:
        多行中文：保存位置、模型（附服务商与已核对的牌价）、下一步两项（设置或确认API Key、
        进入项目运行`harnessix code`）。不显示Key的值。
    """

    vendor = f"（{endpoint.vendor.name}）" if endpoint.vendor else ""
    price = list_price_for(endpoint.base_url, endpoint.model)
    cost = (
        f" · 每百万 Token 输入 ¥{price.input_per_million} / 输出 ¥{price.output_per_million}"
        if price
        else ""
    )
    if os.environ.get(endpoint.api_key_env):
        key_step = f"已检测到环境变量 {endpoint.api_key_env}，可以直接使用。"
    else:
        key_step = api_key_setup_text((endpoint.api_key_env,))
    first, *rest = key_step.splitlines()
    return "\n".join(
        [
            f"配置已保存：{path}",
            f"模型：{endpoint.model}{vendor}{cost}",
            "",
            "下一步：",
            f"  1. {first}",
            *(f"     {line}" for line in rest),
            "  2. 进入项目目录，运行 harnessix code",
        ]
    )
