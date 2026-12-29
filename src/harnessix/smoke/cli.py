"""真实Provider受控验证：解析用户命令并调用对应应用服务，不承载领域规则。"""

from __future__ import annotations

import argparse
import logging
import os
import stat
from collections.abc import Sequence
from typing import NoReturn

from harnessix.host.postgres import run_host
from harnessix.product_config.codec import decode_bounded_config_json
from harnessix.smoke.contracts import SmokeConfig, SmokeReport
from harnessix.smoke.runner import run_smoke


class _SafeParser(argparse.ArgumentParser):
    """出错时不回显参数原文的ArgumentParser。"""

    def error(self, message: str) -> NoReturn:
        """覆盖argparse的出错路径：只输出固定提示并以退出码2结束。

        Args:
            message: argparse 生成的错误说明，可能含参数原文，因此不输出。

        Raises:
            SystemExit: 总是抛出，退出码 2。
        """
        # argparse 默认会回显错误参数，其中可能含凭据。
        self.exit(2, "model-smoke 参数无效；使用 --help 查看格式。\n")


def _read_config(path: str) -> SmokeConfig:
    """读取并校验配置文件：必须是不超过16384字节的普通文件，内容是严格的UTF-8 JSON。

    POSIX上以`O_NONBLOCK`打开，路径指向FIFO等特殊文件时不会阻塞，随后因不是普通文件被拒绝。
    多读 1 字节（16385）用来发现超限。

    Args:
        path: `--config` 给出的配置文件路径。

    Returns:
        通过合同校验的验收配置。

    Raises:
        OSError: 文件无法打开或读取。
        ValueError: 不是普通文件、超过 16384 字节、不是合法 UTF-8、JSON 不合法或配置不符合
            合同（pydantic 的校验错误也是 `ValueError`）。
        RecursionError: JSON 嵌套过深。
    """
    # Windows没有O_NONBLOCK（打开FIFO不阻塞只在POSIX有意义），要O_BINARY才不做换行转换。
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("配置必须是普通文件")
        raw = source.read(16385)
    if len(raw) > 16384:
        raise ValueError("配置超过上限")
    return SmokeConfig.model_validate(decode_bounded_config_json(raw)[1])


def main(argv: Sequence[str]) -> None:
    """`harnessix model-smoke`入口：向stdout输出一行`SmokeReport` JSON，然后以退出码结束。

    没有`--allow-network`时不读取配置文件，直接报告`network_not_enabled`。验收运行期间关闭
    全部日志输出，结束后恢复原设置。输出只含固定枚举与计数，不含配置内容或供应商返回的文本。

    退出码：0通过；1报告的结论不是`passed`（检查未通过、运行失败、缺少依赖、内部错误等）；
    2参数无效、未允许网络，或配置文件无法读取与校验；130被Ctrl+C中断。

    Args:
        argv: 命令行参数（不含程序名）。

    Raises:
        SystemExit: 总是抛出，携带上述退出码。
    """
    parser = _SafeParser(
        prog="harnessix model-smoke",
        description="固定场景模型验收；默认不读取凭据或调用 API",
        allow_abbrev=False,
    )
    parser.add_argument("--config", required=True, help="UTF-8 JSON 配置文件（仅凭据环境引用）")
    parser.add_argument("--allow-network", action="store_true", help="允许执行固定场景模型请求")
    arguments = parser.parse_args(argv)
    # 禁用时连配置文件都不读取，避免帮助/预检触发任何 Provider 行为。
    if not arguments.allow_network:
        print(
            SmokeReport(
                reason="network_not_enabled", attempts_started=0, tool_calls=0
            ).model_dump_json()
        )
        raise SystemExit(2)
    # 关闭日志前记下原来的禁用级别，finally 中恢复：防止 SDK、HTTP 库或宿主 Logger 把凭据或
    # 响应原文写到终端。
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    exit_code = 1
    try:
        try:
            config = _read_config(arguments.config)
        except OSError, ValueError, RecursionError:
            report = SmokeReport(reason="configuration_invalid")
            exit_code = 2
        else:
            report = run_host(run_smoke(config, allow_network=True))
            exit_code = 0 if report.reason == "passed" else 1
    except KeyboardInterrupt:
        report = SmokeReport(reason="cancelled")
        exit_code = 130
    except Exception:
        report = SmokeReport(reason="internal_error")
    finally:
        logging.disable(previous_logging)
    print(report.model_dump_json())
    raise SystemExit(exit_code)
