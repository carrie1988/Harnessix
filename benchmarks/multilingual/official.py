"""用官方的 `swebench eval` 判分，写成评测可以读取的判分文件。

全部任务运行完之后执行，可以重复执行：
    python -m benchmarks.multilingual.official 证据目录
"""

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

from agentweft_eval import Slot
from agentweft_eval.evidence import Evidence

from benchmarks.multilingual.settings import Settings

# 官方报告中有结论的分类。其他分类（出错、没有完成）不写判定，结论会是待验证。
# 有歧义的失败（如补丁使测试卡死而超时）官方同时列在出错中，按没有解决计。
_VERDICTS = {
    "resolved_ids": True,
    "unresolved_ids": False,
    "empty_patch_ids": False,
    "ambiguous_failure_ids": False,
}


def patches(evidence: Evidence, jobs: Path) -> dict[Slot, str]:
    """读取全部补丁。

    Args:
        evidence: 证据目录。
        jobs: 保存运行结果的目录。

    Returns:
        各次执行的补丁；没有补丁，或官方不能读取的不包括在内。

    Raises:
        ValueError: 补丁在运行之后被改动。
    """
    plan = evidence.plan()
    found = {}
    for slot in plan.slots():
        answer = evidence.answer(evidence.trial(plan, slot))
        if answer is None or not isinstance(answer.output, dict):
            continue
        body = (jobs / str(answer.output["patch"])).read_bytes()
        if hashlib.sha256(body).hexdigest() != answer.output["sha256"]:
            raise ValueError(f"第 {slot.slot} 次执行的补丁已被改动")
        try:
            found[slot] = body.decode("utf-8")
        except UnicodeDecodeError:
            print(f"第 {slot.slot} 次执行的补丁不是 UTF-8，官方不能判分")
    return found


def judge(work: Path, settings: Settings, batch: Iterable[tuple[str, str]]) -> dict[str, bool]:
    """运行一次官方判分。

    Args:
        work: 存放预测、日志与报告的空目录。
        settings: 评测机的设置。
        batch: 任务编号与补丁，任务不能重复。

    Returns:
        各任务是否解决；官方没有给出结论的不包括在内。

    Raises:
        RuntimeError: 官方判分没有生成报告。
    """
    rows = [
        {"instance_id": task, "model_name_or_path": work.name, "model_patch": patch}
        for task, patch in batch
    ]
    predictions = work / "predictions.jsonl"
    predictions.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    command = [str(settings.swebench), "eval", str(settings.dataset), "-p", str(predictions)]
    command += ["--run-id", work.name, "-j", str(settings.workers), "--report-dir", str(work)]
    for row in rows:
        command += ["-i", row["instance_id"]]
    with (work / "evaluate.log").open("wb") as log:
        # 不访问外网，数据集与镜像都已在本机。
        variables = {**os.environ, "HF_HUB_OFFLINE": "1"}
        subprocess.run(command, cwd=work, env=variables, stdout=log, stderr=log, check=False)
    reports = list(work.glob("*.json"))
    if len(reports) != 1:
        raise RuntimeError(f"官方判分没有生成报告，日志在 {work / 'evaluate.log'}")
    report = json.loads(reports[0].read_text(encoding="utf-8"))
    return {task: solved for name, solved in _VERDICTS.items() for task in report.get(name, [])}


def main() -> None:
    """为证据目录中的全部补丁判分。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="证据目录")
    evidence, settings = Evidence(parser.parse_args().directory), Settings.load()
    # 同一任务在一次官方判分中只能出现一次，因此按组别与重复次数分批。
    batches: dict[tuple[str, int], list[Slot]] = defaultdict(list)
    found = patches(evidence, settings.jobs)
    for slot in found:
        batches[slot.arm_id, slot.attempt].append(slot)
    marks = []
    for (arm, attempt), slots in sorted(batches.items()):
        prefix = f"official-{arm}-{attempt}-"
        work = Path(tempfile.mkdtemp(prefix=prefix, dir=settings.jobs))
        solved = judge(work, settings, [(slot.item_id, found[slot]) for slot in slots])
        marks += [
            {"slot": slot.slot, "passed": solved[slot.item_id], "by": "swebench"}
            for slot in slots
            if slot.item_id in solved
        ]
        print(f"{arm} 第 {attempt} 次：{sum(solved.values())}/{len(slots)} 解决")
    lines = "".join(json.dumps(mark) + "\n" for mark in marks)
    settings.marks.write_text(lines, encoding="utf-8")


if __name__ == "__main__":
    main()
