"""受控真实Provider Suite的显式禁网CLI。"""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from harnessix.domain.errors import KernelError
from harnessix.evals.cli_config import read_private_eval_config
from harnessix.evals.provider_suite_contracts import (
    CodingEvalProviderSuiteRunConfig,
    CodingEvalProviderSuiteRunReport,
)
from harnessix.evals.provider_suite_execution import run_task_pack_provider_suite
from harnessix.evals.report import read_eval_suite_execution_state
from harnessix.evals.suite_execution import suite_execution_fingerprint
from harnessix.evals.suite_execution_contracts import (
    CodingEvalSuiteExecutionState,
    CodingEvalSuiteRunReport,
)

_MAX_CONFIG_BYTES = 2 * 1024 * 1024


class _SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        del message
        self.exit(2, "coding-eval-suite 参数无效；使用 --help 查看格式。\n")


def _read_config(path: str) -> CodingEvalProviderSuiteRunConfig:
    return read_private_eval_config(
        path,
        CodingEvalProviderSuiteRunConfig,
        max_bytes=_MAX_CONFIG_BYTES,
    )


def _public_report(result: CodingEvalSuiteRunReport) -> CodingEvalProviderSuiteRunReport:
    return CodingEvalProviderSuiteRunReport(
        reason=result.reason,
        suite_id=result.suite_id,
        scheduled_cases=result.scheduled_cases,
        completed_cases=result.completed_cases,
        current_case_id=result.current_case_id,
        report_published=result.report_published,
        known_cost_currency=result.known_cost_currency,
        known_cost_amount=result.known_cost_amount,
    )


def _identified_failure(
    config: CodingEvalProviderSuiteRunConfig,
    reason: str,
) -> CodingEvalProviderSuiteRunReport:
    state = _trusted_progress(config)
    return CodingEvalProviderSuiteRunReport.model_validate(
        {
            "reason": reason,
            "suite_id": config.suite.plan.suite_id,
            "scheduled_cases": len(config.suite.plan.cases),
            "completed_cases": len(state.completed_case_ids) if state is not None else 0,
            "current_case_id": state.current_case_id if state is not None else None,
            "known_cost_currency": (
                state.known_cost_currency if state is not None else config.suite.fee_stop_currency
            ),
            "known_cost_amount": state.known_cost_amount if state is not None else "0",
        }
    )


def _trusted_progress(
    config: CodingEvalProviderSuiteRunConfig,
) -> CodingEvalSuiteExecutionState | None:
    """只从与固定计划一致的状态账本恢复公开进度，不传播私有读取错误。"""

    try:
        state = read_eval_suite_execution_state(Path(config.suite.work_root) / "suite-state.json")
    except (KernelError, OSError, ValueError):
        return None
    case_ids = tuple(case.case_id for case in config.suite.plan.cases)
    completed = state.completed_case_ids
    next_case = case_ids[len(completed)] if len(completed) < len(case_ids) else None
    if (
        state.suite_id != config.suite.plan.suite_id
        or state.plan_fingerprint != config.suite.plan.fingerprint
        or state.execution_config_fingerprint
        != suite_execution_fingerprint(config.suite, config.fingerprint)
        or completed != case_ids[: len(completed)]
        or state.known_cost_currency != config.suite.fee_stop_currency
        or state.current_case_id not in {None, next_case}
    ):
        return None
    return state


def main(argv: Sequence[str]) -> None:
    parser = _SafeParser(
        prog="harnessix coding-eval-suite",
        description="固定Task Pack真实Provider Suite；默认不读取配置、凭据或访问网络",
        allow_abbrev=False,
    )
    parser.add_argument("--config", required=True, help="0600 UTF-8 JSON配置（仅凭据环境引用）")
    parser.add_argument("--allow-network", action="store_true", help="显式允许真实Provider请求")
    parser.add_argument("--resume", action="store_true", help="显式恢复已停止的同一Suite")
    arguments = parser.parse_args(argv)
    if not arguments.allow_network:
        print(CodingEvalProviderSuiteRunReport(reason="network_not_enabled").model_dump_json())
        raise SystemExit(2)
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    exit_code = 1
    try:
        try:
            config = _read_config(arguments.config)
        except (OSError, ValueError, RecursionError):
            report = CodingEvalProviderSuiteRunReport(reason="configuration_invalid")
            exit_code = 2
        else:
            try:
                result = asyncio.run(
                    run_task_pack_provider_suite(
                        config,
                        allow_network=True,
                        resume=arguments.resume,
                    )
                )
                report = _public_report(result)
                exit_code = 0 if result.reason == "completed" else 1
            except ImportError:
                report = CodingEvalProviderSuiteRunReport(reason="dependency_missing")
            except ValueError:
                report = CodingEvalProviderSuiteRunReport(reason="configuration_invalid")
                exit_code = 2
            except KeyboardInterrupt:
                report = _identified_failure(config, "cancelled")
                exit_code = 130
            except KernelError:
                report = _identified_failure(config, "runtime_failed")
            except Exception:
                report = CodingEvalProviderSuiteRunReport(reason="internal_error")
    finally:
        logging.disable(previous_logging)
    print(report.model_dump_json())
    raise SystemExit(exit_code)
