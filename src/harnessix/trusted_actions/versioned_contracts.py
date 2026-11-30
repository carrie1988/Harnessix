"""完整父目录历史的路由契约；复用原调用、资源与摘要校验。"""

from __future__ import annotations

from typing import Literal

from harnessix.execution.versioned_contracts import ExecutionPlanV3
from harnessix.trusted_actions.contracts import ActionRoutePlan, ActionRouteSnapshot


# Route计划的第2版：只把execution换成ExecutionPlanV3（其Workspace快照带完整父目录历史），
# 其余字段与全部校验沿用ActionRoutePlan。规划上下文提供了快照端口时由planning构造；
# Store按spec_version区分两版，保存与读取第2版时都要能完整读出父目录历史。
class ActionRoutePlanV2(ActionRoutePlan):
    spec_version: Literal["harnessix.action-route-plan/v2"] = "harnessix.action-route-plan/v2"  # type: ignore[assignment]
    execution: ExecutionPlanV3


# 第2版计划的Route投影：字段与ActionRouteSnapshot相同，只把plan收窄为ActionRoutePlanV2。
class ActionRouteSnapshotV2(ActionRouteSnapshot):
    spec_version: Literal["harnessix.action-route-snapshot/v2"] = (
        "harnessix.action-route-snapshot/v2"  # type: ignore[assignment]
    )
    plan: ActionRoutePlanV2
