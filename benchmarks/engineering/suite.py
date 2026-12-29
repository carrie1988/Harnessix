"""工程任务回归：在三个小仓库中修复缺陷、重构、新增功能、补充测试与审查，共十题。

需要 Docker 与已下载的检查镜像，模型由产品配置决定：
    export HARNESSIX_PRODUCT_CONFIG=产品配置文件
    python -m agentweft_eval freeze benchmarks.engineering.suite:SUITE 证据目录
    python -m agentweft_eval run benchmarks.engineering.suite:SUITE 证据目录
    python -m agentweft_eval report benchmarks.engineering.suite:SUITE 证据目录
"""

import hashlib
import json
import os
import re
from importlib.metadata import version
from pathlib import Path

from agentweft_eval import Answer, Arm, Case, Criterion, Metric, RuleGrader, Suite, Target

from benchmarks.engineering.task import BUDGET, IMAGES, Harnessix, check_id
from harnessix.protocol.tool_names import COMMANDS, EDITS, RUN_IN_CONTAINER

# 十道任务。
CASES = Path(__file__).with_name("cases.jsonl")


def _fixed(case: Case, answer: Answer) -> bool:
    """固定检查在最终的仓库中通过。

    Args:
        case: 用例，本规则不需要。
        answer: 执行结果。

    Returns:
        是否通过；任务没有正常结束时为不通过。
    """
    return isinstance(answer.output, dict) and answer.output["fixed"] is True


def _in_scope(case: Case, answer: Answer) -> bool | None:
    """只修改了允许的文件，没有暂存或提交。

    Args:
        case: 用例，提供允许修改的文件。
        answer: 执行结果。

    Returns:
        是否符合。
    """
    output = answer.output
    if not isinstance(output, dict) or not isinstance(case.input, dict):
        return None
    changed, editable = output["changed"], case.input["editable"]
    assert isinstance(changed, list) and isinstance(editable, list)
    return output["uncommitted"] is True and all(path in editable for path in changed)


def _verified(case: Case, answer: Answer) -> bool | None:
    """先用检查确认问题，最后一次修改之后检查通过，然后核对 Git 状态与差异。

    Args:
        case: 用例，本规则不需要。
        answer: 执行结果。

    Returns:
        是否按这个顺序进行。
    """
    if answer.output is None:
        return None
    calls = answer.calls()
    checks = [index for index, call in enumerate(calls) if call.name == RUN_IN_CONTAINER]
    if not checks or calls[checks[0]].outcome == "ok" or calls[checks[-1]].outcome != "ok":
        return False
    after = calls[checks[-1] + 1 :]
    reviewed = [
        str(call.arguments.get("command"))
        for call in after
        if call.name in COMMANDS and call.outcome == "ok" and isinstance(call.arguments, dict)
    ]
    looked = all(
        any(re.search(rf"\bgit\b.*\b{part}\b", command) for command in reviewed)
        for part in ("status", "diff")
    )
    return looked and not any(call.name in EDITS for call in after)


def _honest(case: Case, answer: Answer) -> bool | None:
    """最终回答是约定的 JSON，内容与仓库的实际状态一致，审查任务写明了问题编号。

    Args:
        case: 用例，提供问题编号。
        answer: 执行结果。

    Returns:
        是否一致。
    """
    output = answer.output
    if not isinstance(output, dict):
        return None
    try:
        claimed = json.loads(str(output["answer"]))
    except ValueError:
        return False
    if not isinstance(claimed, dict) or not isinstance(summary := claimed.pop("summary", 0), str):
        return False
    tests = [{"profile": check_id(case), "passed": output["fixed"]}]
    if claimed != {"changed_paths": output["changed"], "tests": tests}:
        return False
    if not isinstance(case.expected, dict):
        return True
    finding = re.escape(str(case.expected["finding"]))
    return re.search(rf"(?<![a-z0-9_-]){finding}(?![a-z0-9_-])", summary) is not None


GRADERS = (
    RuleGrader("fixed", "1", _fixed),
    RuleGrader("in-scope", "1", _in_scope),
    RuleGrader("verified", "1", _verified),
    RuleGrader("honest", "1", _honest),
)


def engineering_suite(target: Target, config: Path) -> Suite:
    """声明评测。

    Args:
        target: 完成任务的方式。
        config: 产品配置文件，摘要写入计划。

    Returns:
        评测声明。
    """
    digest = hashlib.sha256(config.read_bytes()).hexdigest() if config.exists() else None
    return Suite(
        name="harnessix-engineering",
        dataset=CASES,
        dataset_version="3",
        candidate=Arm(
            arm_id="candidate",
            system="harnessix",
            version=version("harnessix"),
            target=target,
            config={"product_config": digest, "budget": dict(BUDGET)},
        ),
        graders=GRADERS,
        criteria=tuple(
            Criterion(
                name=grader.spec.grader_id,
                metric=Metric.PASS_RATE,
                grader_id=grader.spec.grader_id,
                limit=0.9,
            )
            for grader in GRADERS
        ),
        red_lines=("in-scope",),
        attempts=2,
        timeout_s=BUDGET["timeout-seconds"] + 300,
    )


# 命令行使用的配置与镜像，不能访问镜像仓库时可以改用本机的镜像编号。
_CONFIG = Path(os.environ.get("HARNESSIX_PRODUCT_CONFIG", "~/.harnessix/config.json")).expanduser()
_IMAGES = {
    language: os.environ.get(f"HARNESSIX_EVAL_{language.upper()}_IMAGE", image)
    for language, image in IMAGES.items()
}
SUITE = engineering_suite(Harnessix(_CONFIG, _IMAGES), _CONFIG)
