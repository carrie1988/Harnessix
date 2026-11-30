"""完整父目录历史的执行契约；保留旧执行代际及其字节合同。"""

from __future__ import annotations

from typing import Literal

from harnessix.execution.contracts import ExecutionPlanV2
from harnessix.workspace.snapshot_contracts import WorkspaceSnapshotV2


# v3执行计划：与v2的区别只在`workspace`必须是带完整父目录历史引用的WorkspaceSnapshotV2；v1、
# v2的全部校验照常生效。由`planner.build_execution_plan_v3`构建；`store`在保存和读取时还会读回并验真
# 它引用的父目录历史。
class ExecutionPlanV3(ExecutionPlanV2):
    spec_version: Literal["harnessix.execution-plan/v3"] = "harnessix.execution-plan/v3"  # type: ignore[assignment]
    workspace: WorkspaceSnapshotV2  # type: ignore[assignment]
