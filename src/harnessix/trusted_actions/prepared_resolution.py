"""把Agent可信准备器返回的解析结果重建为严格副本，并核对竞态中已存在的Route与它一致。

准备器（`TrustedActionDefinition.agent_prepare`）是宿主代码，但它返回的对象可能是子类、带额外
字段或经`model_construct`构造的实例。本模块只接受固定的几种模型本身，逐成员检查后经严格校验
重建副本；准备结果只能提供资源、Workspace请求与预期快照，不能覆盖策略、执行器或规划上下文。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from pydantic import BaseModel, ValidationError

from harnessix.domain.errors import KernelError
from harnessix.trusted_actions.contracts import ActionRouteSnapshot, CanonicalActionResource
from harnessix.trusted_actions.planning import _canonical_resources
from harnessix.trusted_actions.router import ActionPlanningContext, ResolvedAction
from harnessix.trusted_actions.versioned_contracts import ActionRoutePlanV2
from harnessix.workspace.contracts import (
    ExternalRoot,
    WorkspaceResourceObservation,
    WorkspaceResourceRequest,
)
from harnessix.workspace.parent_closure_contracts import WorkspaceParentClosureReference
from harnessix.workspace.snapshot_capture import _prepare_requests
from harnessix.workspace.snapshot_contracts import WorkspaceSnapshotV2

# 准备结果里允许出现的模型类型；必须是这些类型本身，子类一律拒绝。
_MODELS = frozenset(
    {
        CanonicalActionResource,
        WorkspaceResourceRequest,
        WorkspaceSnapshotV2,
        ExternalRoot,
        WorkspaceResourceObservation,
        WorkspaceParentClosureReference,
    }
)


def _invalid() -> KernelError:
    """构造准备结果不合合同时统一抛出的错误。

    Returns:
        错误码为`action_preparation_invalid`、消息固定的`KernelError`。
    """
    return KernelError("action_preparation_invalid", "Action可信准备结果不符合契约")


def _inspect(value: object, checkpoint: Callable[[], None]) -> None:
    """递归检查准备结果里的一个值：只接受固定模型本身、元组与`str`、`int`、`None`。

    模型必须恰好是`_MODELS`里的类型（子类拒绝），实例字典的键集合等于模型字段集合，且没有额外
    字段；容器只接受`tuple`（列表、字典与自定义容器拒绝）。检查每个值之前先调用一次`checkpoint`。

    Args:
        value: 待检查的值。
        checkpoint: 取消与期限检查，抛出的异常原样传播。

    Raises:
        KernelError: `action_preparation_invalid`，值的类型或字段不合要求。
    """
    checkpoint()
    kind = type(value)
    if kind in _MODELS:
        model = cast(BaseModel, value)
        if (
            set(vars(model)) != set(type(model).model_fields)
            or model.__pydantic_extra__ is not None
        ):
            raise _invalid()
        for name in type(model).model_fields:
            _inspect(getattr(model, name), checkpoint)
    elif kind is tuple:
        for item in cast(tuple[object, ...], value):
            _inspect(item, checkpoint)
    elif kind not in {str, int, type(None)}:
        raise _invalid()


def _snapshot[T: BaseModel](value: T, kind: type[T], checkpoint: Callable[[], None]) -> T:
    """要求值是指定类型本身，逐成员检查后经严格校验重建一份副本。

    Args:
        value: 准备器返回的模型实例。
        kind: 期望的模型类型。
        checkpoint: 取消与期限检查。

    Returns:
        经`model_validate(strict=True)`重建、与原对象不共享可变状态的副本。

    Raises:
        KernelError: `action_preparation_invalid`，类型不符、成员不合要求或严格校验失败。
    """
    if type(value) is not kind:
        raise _invalid()
    _inspect(value, checkpoint)
    try:
        return kind.model_validate(value.model_dump(warnings="error"), strict=True)
    except (ValidationError, ValueError, TypeError, AttributeError):
        raise _invalid() from None


def snapshot_prepared_resolution(
    value: object, *, checkpoint: Callable[[], None]
) -> ResolvedAction:
    """把准备器返回的`ResolvedAction`重建为严格副本：只重建资源、Workspace请求与预期快照。

    预期快照只作为规划时的比对对象，规划仍会重新捕获真实快照，不把预期快照当作捕获结果。

    Args:
        value: 准备器返回的对象，必须恰好是`ResolvedAction`，两个资源字段必须是元组。
        checkpoint: 取消与期限检查，开始、每个成员与结束时调用。

    Returns:
        新的`ResolvedAction`，各成员都经严格校验重建。

    Raises:
        KernelError: `action_preparation_invalid`，任一部分不合要求。
    """
    checkpoint()
    if (
        type(value) is not ResolvedAction
        or type(value.resources) is not tuple
        or type(value.workspace_resources) is not tuple
    ):
        raise _invalid()
    resources = tuple(
        _snapshot(item, CanonicalActionResource, checkpoint) for item in value.resources
    )
    requests = tuple(
        _snapshot(item, WorkspaceResourceRequest, checkpoint) for item in value.workspace_resources
    )
    expected = value.expected_workspace
    if expected is not None:
        expected = _snapshot(expected, WorkspaceSnapshotV2, checkpoint)
    checkpoint()
    return ResolvedAction(resources, requests, expected)


def validate_prepared_route_resolution(
    route: ActionRouteSnapshot, prepared: ResolvedAction, context: ActionPlanningContext
) -> None:
    """核对同一调用ID已存在的Route与本次准备结果描述同一组资源与Workspace请求。

    并发规划时另一方可能先保存了计划；只有三项都一致才复用它：规范资源相同；计划快照里的
    Workspace请求等于本次请求按同一规则规范化后的结果（不以资源摘要代替请求比较）；本次给出预期
    快照时，已有计划必须是第2版且快照与预期相同。

    Args:
        route: 已存在的Route投影。
        prepared: 本次准备结果的严格副本。
        context: 规划上下文，提供规范化请求所需的cwd。

    Raises:
        KernelError: `action_invocation_conflict`，任一项不一致；资源无效或重复时见
            `_canonical_resources`。
    """
    workspace = route.plan.execution.workspace
    actual = tuple(
        WorkspaceResourceRequest(location=item.location, path=item.path, access=item.access)
        for item in workspace.resources
    )
    if (
        route.plan.resources != _canonical_resources(prepared.resources)
        or actual
        != _prepare_requests(prepared.workspace_resources, context.cwd, workspace.platform)
        or (
            prepared.expected_workspace is not None
            and (
                not isinstance(route.plan, ActionRoutePlanV2)
                or route.plan.execution.workspace != prepared.expected_workspace
            )
        )
    ):
        raise KernelError("action_invocation_conflict", "Action调用标识已经绑定其他计划")
