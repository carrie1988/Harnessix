"""evalkit命令行：导入Harbor Job、汇入判分生成报告、比较双判分、导出到Langfuse并读回。

离线优先：只有显式--allow-network后才读取Langfuse凭据环境变量。失败只输出固定代码，
不回显参数、响应或异常正文。解析器与判分器以“模块:类”指定，由被测系统一侧提供。
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import math
import os
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

from evalkit.contracts import ArmTrials, EvalRunReport, RunPlan, TrialRecord
from evalkit.errors import EvalkitError
from evalkit.files import read_model, write_model
from evalkit.grading import Grader, build_report, consistency
from evalkit.harbor import HarborResultParser, import_harbor_job
from evalkit.langfuse import LangfuseExport, build_export, read_back, send
from evalkit.steps import StepTrace

# 运行计划文件的大小上限，单位是字节（8 MiB）；`import-harbor`与`report`读取计划时使用。
_MAX_PLAN_BYTES = 8 * 1024 * 1024
# 试次文件、运行报告、逐步记录、Langfuse投影与一致性报告的读写大小上限，单位是字节（256 MiB）。
_MAX_REPORT_BYTES = 256 * 1024 * 1024


class _Parser(argparse.ArgumentParser):
    """参数出错时只输出固定提示，不回显可能含凭据的输入。

    用于顶层解析器和全部子命令解析器；其余行为与`argparse.ArgumentParser`相同。
    """

    def error(self, message: str) -> NoReturn:
        """丢弃argparse生成的错误说明，向标准错误输出固定提示，并以退出码 2 结束进程。

        Args:
            message: argparse生成的错误说明；说明里会出现无效的参数值（例如
                `invalid float value: 'abc'`），因此不输出。

        Raises:
            SystemExit: 总是抛出，退出码 2（与argparse的参数错误退出码相同）。
        """
        del message
        self.exit(2, f"{self.prog} 参数无效；使用 --help 查看格式。\n")


def _load(reference: str) -> Any:
    """按“模块:属性”加载解析器或判分器类。

    导入模块会执行该模块的代码；引用来自操作者的命令行参数，由操作者负责其可信。

    Args:
        reference: 形如`integrations.harnessix_eval.harbor_parser:HarnessixResultParser`
            的引用，冒号前是可导入的模块名，冒号后是模块中的属性名，两段都不能为空。

    Returns:
        模块中的该属性；解析器与判分器的引用都指向类，由调用方实例化。

    Raises:
        EvalkitError: 引用缺少模块名或属性名时为`plugin_reference_invalid`；模块无法导入或
            属性不存在时为`plugin_unavailable`。
    """
    module, _, attribute = reference.partition(":")
    if not module or not attribute:
        raise EvalkitError("plugin_reference_invalid", "插件须写成“模块:类”")
    try:
        return getattr(importlib.import_module(module), attribute)
    except (ImportError, AttributeError):
        raise EvalkitError("plugin_unavailable", "无法加载指定的解析器或判分器") from None


def _outside(output: Path, *sources: Path) -> Path:
    """确认输出路径不会写入或覆盖任何源证据。

    比较前把输出与每个源都解析为真实路径（不要求存在）；输出等于某个源，或位于某个源目录
    之下时拒绝。

    Args:
        output: 准备写出的文件路径。
        *sources: 本命令读取的源证据路径（文件或目录）。

    Returns:
        原样返回`output`（不是解析后的路径）。

    Raises:
        EvalkitError: 输出与源冲突时抛出，错误码`output_conflicts_with_source`。
    """
    resolved = output.resolve()
    if any(resolved == s.resolve() or resolved.is_relative_to(s.resolve()) for s in sources):
        raise EvalkitError("output_conflicts_with_source", "输出不能写入或覆盖源证据")
    return output


def _import_harbor(args: argparse.Namespace) -> dict[str, Any]:
    """执行`import-harbor`子命令：把一个Harbor Job导入为一个组别的试次文件。

    流程：
    1. 读取运行计划；
    2. 加载并实例化每个`--parser`，按其`agent_name`建立映射（同名时后者覆盖前者）；
    3. 确认输出不在Job目录内、也不是计划文件；
    4. 调用`import_harbor_job`导入全部槽位（不判分）；
    5. 把`ArmTrials`以0600私有文件写到`--output`。
    第 1～4 步任一步失败时不会写出试次文件。

    Args:
        args: `_arguments`解析出的参数，使用`plan`、`parser`、`output`、`job_directory`、
            `arm`、`evidence_root`、`source_timezone`。

    Returns:
        `{"reason": "imported", "arm_id": 组别ID, "trials": 槽位总数, "missing": 缺失槽位数}`。

    Raises:
        EvalkitError: 计划不可读、插件无法加载、输出与源冲突、导入被拒绝或写出失败时抛出，
            错误码见各被调函数。
    """
    plan = read_model(args.plan, RunPlan, _MAX_PLAN_BYTES)
    parsers: dict[str, HarborResultParser] = {}
    for reference in args.parser:
        parser = _load(reference)()
        parsers[parser.agent_name] = parser
    output = _outside(args.output, args.job_directory, args.plan)
    trials = import_harbor_job(
        args.job_directory,
        plan,
        args.arm,
        parsers,
        args.evidence_root,
        source_timezone=args.source_timezone,
    )
    write_model(
        output,
        ArmTrials(plan_digest=plan.digest, arm_id=args.arm, trials=trials),
        _MAX_REPORT_BYTES,
    )
    return {
        "reason": "imported",
        "arm_id": args.arm,
        "trials": len(trials),
        "missing": sum(t.status == "missing" for t in trials),
    }


def _report(args: argparse.Namespace) -> dict[str, Any]:
    """执行`report`子命令：汇入判分，生成运行报告。

    流程：
    1. 读取运行计划，确认输出不是计划文件或任一试次文件；
    2. 读取每个`--trials`文件（必须是0600私有文件），其计划摘要必须等于本计划；
    3. 解析每个`--grader`（`判分器ID=模块:类`）：判分器ID必须在计划内，以计划中声明的
       `GraderSpec`为参数实例化；
    4. 以当前UTC时间为完成时间调用`build_report`；
    5. 把报告以0600私有文件写到`--output`。

    Args:
        args: `_arguments`解析出的参数，使用`plan`、`output`、`trials`、`grader`、
            `evidence_root`。

    Returns:
        `{"reason": "reported", "summary": 各组别汇总的字典列表}`。

    Raises:
        EvalkitError: 试次文件属于其他计划时为`trials_plan_mismatch`；判分器ID不在计划内时为
            `grader_not_in_plan`；其余错误码见各被调函数。
        pydantic.ValidationError: 生成报告时的合同校验失败，见`build_report`。
    """
    plan = read_model(args.plan, RunPlan, _MAX_PLAN_BYTES)
    output = _outside(args.output, args.plan, *args.trials)
    trials: list[TrialRecord] = []
    for path in args.trials:
        arm_trials = read_model(path, ArmTrials, _MAX_REPORT_BYTES, require_private=True)
        if arm_trials.plan_digest != plan.digest:
            raise EvalkitError("trials_plan_mismatch", "试次文件不属于该计划")
        trials.extend(arm_trials.trials)
    declared = {grader.grader_id: grader for grader in plan.graders}
    graders: list[Grader] = []
    for reference in args.grader:
        grader_id, _, target = reference.partition("=")
        if grader_id not in declared:
            raise EvalkitError("grader_not_in_plan", "判分器不在计划内")
        graders.append(_load(target)(declared[grader_id]))
    report = build_report(
        plan, tuple(trials), tuple(graders), args.evidence_root, datetime.now(UTC)
    )
    write_model(output, report, _MAX_REPORT_BYTES)
    return {"reason": "reported", "summary": [s.model_dump() for s in report.summary]}


def _consistency(args: argparse.Namespace) -> dict[str, Any]:
    """执行`consistency`子命令：比较报告中两个判分器的判定并写出一致性报告。

    Args:
        args: `_arguments`解析出的参数，使用`report`（必须是0600私有文件）、`output`、
            `first`、`second`。

    Returns:
        `{"reason": "compared", "compared": 双方都有判定的试次数, "agreed": 判定相同的试次数,
        "disagreements": 不一致的试次数}`。

    Raises:
        EvalkitError: 报告不可读、输出与报告冲突、判分器不在计划内或写出失败时抛出。
    """
    report = read_model(args.report, EvalRunReport, _MAX_REPORT_BYTES, require_private=True)
    output = _outside(args.output, args.report)
    result = consistency(report, args.first, args.second)
    write_model(output, result, _MAX_REPORT_BYTES)
    return {
        "reason": "compared",
        "compared": result.compared,
        "agreed": result.agreed,
        "disagreements": len(result.disagreements),
    }


def _submit(export: LangfuseExport, args: argparse.Namespace) -> dict[str, Any] | None:
    """把已写出的投影发送到Langfuse，按需读回核验并写出收据。

    只在显式`--allow-network`时由`_export`调用；这是本命令行唯一读取凭据环境变量的地方。

    流程：
    1. 必须显式给出`--langfuse-base-url`；
    2. 从`--public-key-env`与`--secret-key-env`指定名称的环境变量读取凭据，变量不存在时
       按空字符串处理，由传输层以`langfuse_credentials_invalid`拒绝；
    3. 发送Trace与评分（失败不重试）；
    4. 指定`--verify`时读回核验，并把收据以0600私有文件写到`--readback-report`，
       收据上限 64 KiB。

    Args:
        export: `_export`刚生成并写出的投影。
        args: `_arguments`解析出的`export`子命令参数。

    Returns:
        未指定`--verify`时返回`None`；否则返回读回收据的JSON字典。

    Raises:
        EvalkitError: 没有指定端点时为`langfuse_endpoint_missing`；发送或读回失败的错误码见
            `evalkit.langfuse.transport.send`与`evalkit.langfuse.readback.read_back`。
    """
    if not args.langfuse_base_url:
        raise EvalkitError("langfuse_endpoint_missing", "联网导出需要显式指定Langfuse端点")
    credentials = {
        "base_url": args.langfuse_base_url,
        "public_key": os.environ.get(args.public_key_env, ""),
        "secret_key": os.environ.get(args.secret_key_env, ""),
    }
    send(export, **credentials)
    if not args.verify:
        return None
    readback = read_back(export, timeout_seconds=args.verify_timeout_seconds, **credentials)
    write_model(args.readback_report, readback, 65_536)
    return readback.model_dump(mode="json")


def _export(args: argparse.Namespace) -> dict[str, Any]:
    """执行`export`子命令：生成Langfuse投影，按需发送并读回核验。

    流程：
    1. 校验参数组合：`--verify`必须同时有`--allow-network`与`--readback-report`；读回预算
       必须是有限数且在 0（不含）到 600 秒（含）之间；
    2. 确认投影输出不是报告文件，收据路径不是报告文件也不是投影输出；
    3. 读取运行报告（必须是0600私有文件）与全部`--steps`逐步记录，生成投影并写出；
       离线投影文件总是先于任何网络请求写出；
    4. 指定`--allow-network`时调用`_submit`发送（及读回）。

    Args:
        args: `_arguments`解析出的`export`子命令参数。

    Returns:
        `reason`为`verified`（读回核验通过）、`submitted`（已发送、未读回）或
        `prepared_offline`（只生成本地投影），另有`source_report_digest`与试次数`trials`；
        读回核验通过时还有`readback`收据。

    Raises:
        EvalkitError: 参数组合无效时为`langfuse_readback_arguments_invalid`；读回预算无效时为
            `langfuse_readback_budget_invalid`；其余错误码见各被调函数。
        ValueError: 逐步记录不属于报告的计划槽位时由`build_export`抛出。
    """
    if args.verify and not (args.allow_network and args.readback_report):
        raise EvalkitError(
            "langfuse_readback_arguments_invalid", "读回核验需要显式联网开关和收据路径"
        )
    if args.verify and (
        not math.isfinite(args.verify_timeout_seconds) or not 0 < args.verify_timeout_seconds <= 600
    ):
        raise EvalkitError("langfuse_readback_budget_invalid", "Langfuse读回预算必须在0到600秒之间")
    output = _outside(args.output, args.report)
    if args.readback_report:
        _outside(args.readback_report, args.report, args.output)
    report = read_model(args.report, EvalRunReport, _MAX_REPORT_BYTES, require_private=True)
    steps = tuple(read_model(path, StepTrace, _MAX_REPORT_BYTES) for path in args.steps)
    export = build_export(report, steps)
    write_model(output, export, _MAX_REPORT_BYTES)
    readback = _submit(export, args) if args.allow_network else None
    reason = "verified" if readback else "submitted" if args.allow_network else "prepared_offline"
    return {
        "reason": reason,
        "source_report_digest": export.source_report_digest,
        "trials": len(report.trials),
        **({"readback": readback} if readback else {}),
    }


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    """定义四个子命令并解析命令行参数。

    子命令与参数（禁止参数名缩写）：
    - `import-harbor`：`--plan`计划文件；`--arm`组别ID；`--job-directory`Harbor Job目录，
      必须位于证据库内；`--evidence-root`证据库根目录；`--parser`可重复，结果解析器
      “模块:类”；`--source-timezone`Harbor时间不带时区时使用的IANA时区名，例如`UTC`；
      `--output`试次文件。
    - `report`：`--plan`；`--trials`一个或多个试次文件；`--evidence-root`；`--grader`可重复，
      “判分器ID=模块:类”；`--output`运行报告。
    - `consistency`：`--report`运行报告；`--first`与`--second`两个判分器ID；`--output`
      一致性报告。
    - `export`：`--report`；`--output`投影文件；`--allow-network`允许联网（默认离线）；
      `--langfuse-base-url`Langfuse端点；`--public-key-env`与`--secret-key-env`存放凭据的
      环境变量名（默认`LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`）；`--verify`发送后读回
      核验；`--verify-timeout-seconds`读回预算，单位秒，默认 120；`--readback-report`收据
      文件；`--steps`零个或多个逐步记录文件。

    每个子命令把处理函数放在`run`属性里，供`main`调用。

    Args:
        argv: 不含程序名的参数列表；`None`表示读取`sys.argv[1:]`。

    Returns:
        解析结果，`run`属性是所选子命令的处理函数。

    Raises:
        SystemExit: 参数无效时由`_Parser.error`以退出码 2 抛出；`--help`时以退出码 0 抛出。
    """
    parser = _Parser(prog="python -m evalkit", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    # import-harbor：Harbor Job → 一个组别的试次文件。
    harbor = commands.add_parser("import-harbor", allow_abbrev=False)
    harbor.add_argument("--plan", type=Path, required=True)
    harbor.add_argument("--arm", required=True)
    harbor.add_argument("--job-directory", type=Path, required=True)
    harbor.add_argument("--evidence-root", type=Path, required=True)
    harbor.add_argument("--parser", action="append", default=[])
    harbor.add_argument("--source-timezone")
    harbor.add_argument("--output", type=Path, required=True)
    harbor.set_defaults(run=_import_harbor)

    # report：试次文件 + 判分器 → 运行报告。
    report = commands.add_parser("report", allow_abbrev=False)
    report.add_argument("--plan", type=Path, required=True)
    report.add_argument("--trials", type=Path, nargs="+", required=True)
    report.add_argument("--evidence-root", type=Path, required=True)
    report.add_argument("--grader", action="append", default=[], help="判分器ID=模块:类")
    report.add_argument("--output", type=Path, required=True)
    report.set_defaults(run=_report)

    # consistency：运行报告 → 两个判分器的一致性报告。
    compare = commands.add_parser("consistency", allow_abbrev=False)
    compare.add_argument("--report", type=Path, required=True)
    compare.add_argument("--first", required=True)
    compare.add_argument("--second", required=True)
    compare.add_argument("--output", type=Path, required=True)
    compare.set_defaults(run=_consistency)

    # export：运行报告（+ 逐步记录）→ Langfuse投影，可选发送与读回核验。
    export = commands.add_parser("export", allow_abbrev=False)
    export.add_argument("--report", type=Path, required=True)
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--allow-network", action="store_true")
    export.add_argument("--langfuse-base-url")
    export.add_argument("--public-key-env", default="LANGFUSE_PUBLIC_KEY")
    export.add_argument("--secret-key-env", default="LANGFUSE_SECRET_KEY")
    export.add_argument("--verify", action="store_true")
    export.add_argument("--verify-timeout-seconds", type=float, default=120.0)
    export.add_argument("--readback-report", type=Path)
    export.add_argument("--steps", type=Path, nargs="*", default=[], help="逐步记录文件")
    export.set_defaults(run=_export)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    """命令行入口（`python -m evalkit`）：执行一个子命令，标准输出只打印一行JSON。

    流程：
    1. 解析参数；参数无效时以退出码 2 结束，只输出固定提示；
    2. 在子命令运行期间关闭全部日志输出（包括httpx的请求日志），结束后恢复原设置；
    3. 成功时打印子命令返回的JSON（保留非ASCII字符），退出码 0；
    4. 失败时只打印`{"reason": <错误码>}`并以退出码 1 结束：`EvalkitError`输出它的错误码；
       `OSError`、`ValueError`（含pydantic校验失败）与`RecursionError`输出
       `evalkit_input_invalid`。不输出异常正文。

    Args:
        argv: 不含程序名的参数列表；`None`表示读取`sys.argv[1:]`。

    Raises:
        SystemExit: 参数无效时退出码 2；子命令失败时退出码 1。其他类型的异常原样传出。
    """
    args = _arguments(argv)
    run: Callable[[argparse.Namespace], dict[str, Any]] = args.run
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        print(json.dumps(run(args), ensure_ascii=False))
    except EvalkitError as error:
        print(json.dumps({"reason": error.code}))
        raise SystemExit(1) from None
    except (OSError, ValueError, RecursionError):
        print(json.dumps({"reason": "evalkit_input_invalid"}))
        raise SystemExit(1) from None
    finally:
        logging.disable(previous)
