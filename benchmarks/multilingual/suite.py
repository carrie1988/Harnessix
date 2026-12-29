"""SWE-bench Multilingual 对比：新旧两个版本在相同环境中完成同一批任务。

默认使用开发集 `dev.jsonl`，用于发现退步；结论不代表没有见过的任务。各命令都要先指定设置文件：
    export HARNESSIX_BENCHMARK=设置文件
    python -m agentweft_eval freeze benchmarks.multilingual.suite:SUITE 证据目录
    python -m agentweft_eval run benchmarks.multilingual.suite:SUITE 证据目录
    python -m benchmarks.multilingual.official 证据目录
    python -m agentweft_eval report benchmarks.multilingual.suite:SUITE 证据目录
"""

import hashlib
from pathlib import Path
from typing import Any

from agentweft_eval import (
    Answer,
    Arm,
    Case,
    Criterion,
    Metric,
    RecordedGrader,
    RuleGrader,
    Suite,
)

from benchmarks.multilingual.harbor import Harbor, HarborTarget
from benchmarks.multilingual.settings import Settings, Version

# 每道任务的预算，与历次评测相同。
_BUDGET = {"max_steps": 100, "max_tokens": 10_000_000, "timeout_seconds": 3600}
# 预算之外，用于收尾、启动任务容器与安装的时间，单位秒。
_FINISHING_S, _PREPARING_S = 300, 1500
# 交给 Agent 的说明模板，相对各版本的仓库目录。
_PROMPT = "benchmarks/harbor/harnessix/swebench-task-v5.j2"


def _finished(case: Case, answer: Answer) -> bool:
    """任务正常结束，没有用完预算或出错。

    Args:
        case: 用例，本规则不需要。
        answer: 执行结果。

    Returns:
        是否正常结束。
    """
    return answer.error is None


def comparison(settings: Settings) -> Suite:
    """声明一次新旧对比。

    Args:
        settings: 评测机的设置。

    Returns:
        评测声明。
    """
    return Suite(
        name="harnessix-multilingual",
        dataset=settings.cases,
        dataset_version="round2-dev",
        candidate=_arm("candidate", settings.candidate, settings),
        baseline=_arm("baseline", settings.baseline, settings),
        graders=(
            RecordedGrader("resolved", "swebench-5.0.2", settings.marks),
            RuleGrader("finished", "1", _finished),
        ),
        criteria=(
            Criterion(name="resolved", metric=Metric.PASS_RATE, grader_id="resolved", margin=0.1),
            Criterion(name="duration", metric=Metric.LATENCY_MS, quantile=0.5, margin=120_000),
        ),
        attempts=3,
        concurrency=settings.concurrency,
        timeout_s=_BUDGET["timeout_seconds"] + _FINISHING_S + _PREPARING_S,
    )


def _arm(arm_id: str, version: Version, settings: Settings) -> Arm:
    """声明一个版本。

    Args:
        arm_id: 组别编号。
        version: 版本。
        settings: 评测机的设置。

    Returns:
        组别；安装包、任务与模型配置的内容都计入计划。
    """
    harbor = Harbor(
        program=settings.harbor,
        tasks=settings.tasks,
        jobs=settings.jobs,
        compose=settings.compose,
        variables=settings.variables,
    )
    agent = _agent(version, settings)
    contents = (version.bundle, settings.product_config, settings.tasks / "prepare-receipt.json")
    return Arm(
        arm_id=arm_id,
        system="harnessix",
        version=version.version,
        target=HarborTarget(harbor, agent, version.code),
        config={
            "agent": agent,
            "contents": [_digest(path) for path in contents],
            "variables": dict(settings.variables),
        },
    )


def _agent(version: Version, settings: Settings) -> dict[str, Any]:
    """生成 Harbor 的 Agent 配置。

    Args:
        version: 版本。
        settings: 评测机的设置。

    Returns:
        配置。任务容器断网，命令直接在容器中执行。
    """
    return {
        "import_path": "integrations.harbor.harnessix_agent:HarnessixAgent",
        # 自托管的模型服务不检查密钥，但产品要求至少有 16 个字符，才能在公开输出中识别它。
        "env": {"MODEL_API_KEY": "local-replica-no-key"},
        "override_timeout_sec": _BUDGET["timeout_seconds"] + _FINISHING_S,
        "kwargs": {
            **_BUDGET,
            "install_bundle": str(version.bundle),
            "server_config_template": str(settings.product_config),
            "server_config": "/etc/harnessix-eval/product.json",
            "action_config": "/etc/harnessix-eval/actions.json",
            "workspace": "/testbed",
            "prompt_template_path": str(version.code / _PROMPT),
            "model_relays": settings.model_relay,
            "approval_mode": "auto",
            "task_command_environment": True,
            "external_boundary": True,
            "network_isolation": True,
            "git_read_tools": True,
        },
    }


def _digest(path: Path) -> str:
    """计算文件的摘要。

    Args:
        path: 文件。

    Returns:
        SHA-256。
    """
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def __getattr__(name: str) -> Suite:
    """命令行读取 `SUITE` 时才读取设置文件，导入本模块不需要评测机。

    Args:
        name: 要读取的名称。

    Returns:
        评测声明。

    Raises:
        AttributeError: 名称不是 `SUITE`。
    """
    if name != "SUITE":
        raise AttributeError(name)
    return comparison(Settings.load())
