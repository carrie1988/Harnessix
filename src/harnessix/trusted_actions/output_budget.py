"""Action返回值与Owner投影的序列化前预算；不替代回调内部工作量限制。"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from time import monotonic
from typing import Literal, cast

from pydantic import Field, JsonValue

from harnessix.domain.cancellation import CancelToken, parent_cancel_checkpointer
from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import ExecutionContract


class ActionOutputBudget(ExecutionContract):
    """宿主持有的终态返回/投影预算，不能由模型参数或回调返回值修改。"""

    spec_version: Literal["harnessix.action-output-budget/v1"] = "harnessix.action-output-budget/v1"
    max_bytes: int = Field(default=1024 * 1024, ge=1, le=1024 * 1024)
    max_depth: int = Field(default=64, ge=1, le=64)
    max_nodes: int = Field(default=10256, ge=1, le=10256)
    timeout_seconds: float = Field(default=10.0, ge=0.001, le=30.0)


# 本包唯一使用的预算实例：执行器返回值的校验与网关的输出投影都以它为限。
DEFAULT_OUTPUT_BUDGET = ActionOutputBudget()


def projection_checkpoint(cancel: CancelToken, deadline: float) -> None:
    """同步有界处理也检查取消和时限，不依赖事件循环及时运行超时回调。"""

    cancel.checkpoint()
    if monotonic() >= deadline:
        raise KernelError("trusted_action_output_timeout", "Action输出投影超时")


def projection_checkpointer(cancel: CancelToken, deadline: float) -> Callable[[], None]:
    """只识别本次公开处理新增的父Task取消；已处理计数不污染后续对账。"""

    return parent_cancel_checkpointer(lambda: projection_checkpoint(cancel, deadline))


def _string_bytes(value: str, remaining: int) -> int:
    """先限制字符数，再计算转义后的UTF-8长度，避免先分配无界字符串。"""

    if len(value) > remaining:
        raise KernelError("trusted_action_output_limit", "Action输出投影超过资源上限")
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _scalar_bytes(value: object, remaining: int) -> int:
    """只处理精确原生标量，不调用扩展对象的字符串化或序列化方法。"""

    if type(value) is str:
        return _string_bytes(value, remaining)
    if value is None:
        return 4
    if type(value) is bool:
        return 4 if value else 5
    if type(value) is int:
        if value.bit_length() > 128:
            raise KernelError("trusted_action_output_limit", "Action输出投影超过资源上限")
        return len(str(value))
    if type(value) is float and math.isfinite(value):
        return len(json.dumps(value, allow_nan=False))
    raise KernelError("trusted_action_output_mismatch", "Action输出与审计终态不匹配")


def _inspect_projection(
    value: object, budget: ActionOutputBudget, cancel: CancelToken, deadline: float
) -> None:
    """迭代预检；在扩展栈前检查节点预算，退出标记区分环与合法共享子树。

    预检不递归、不序列化，只按预算累计紧凑JSON编码的字节数：深度、节点数或字节数在哪一步
    超限，就在哪一步抛错，超限的对象不会先被完整遍历或编码。

    算法（显式栈上的深度优先遍历）：
    1. 栈里每项是(节点, 深度, 是否为退出标记)，从(value, 1)开始；每弹出一项先调用
       `projection_checkpoint`检查取消与时限。
    2. 弹出退出标记：该容器的子树已处理完，把它移出“正在展开”的集合。
    3. 弹出普通节点：深度超过`max_depth`即拒绝；容器交给`_enter_container`压入退出标记与子节点，
       标量按`_scalar_bytes`计入编码字节数。
    4. 每处理一个节点后，累计字节数超过`max_bytes`即拒绝。

    不变量：“正在展开”的集合正好是当前路径上的容器，所以同一容器在其中再次出现就是环；
    已经退出的容器再次出现只是合法的共享子树，照常再计一次。

    Raises:
        KernelError: `trusted_action_output_limit`超过深度、节点数或字节数预算；
            `trusted_action_output_mismatch`出现环、非字符串键或非原生JSON值。
    """

    stack: list[tuple[object, int, bool]] = [(value, 1, False)]
    open_container_ids: set[int] = set()
    scheduled_node_count, encoded_bytes = 1, 0
    while stack:
        projection_checkpoint(cancel, deadline)
        item, depth, is_exit_marker = stack.pop()
        if is_exit_marker:
            open_container_ids.remove(id(item))
            continue
        if depth > budget.max_depth:
            raise KernelError("trusted_action_output_limit", "Action输出投影超过资源上限")
        if type(item) is dict or type(item) is list:
            scheduled_node_count, container_bytes = _enter_container(
                item, depth, stack, open_container_ids, scheduled_node_count, budget
            )
            encoded_bytes += container_bytes
        else:
            encoded_bytes += _scalar_bytes(item, budget.max_bytes - encoded_bytes)
        if encoded_bytes > budget.max_bytes:
            raise KernelError("trusted_action_output_limit", "Action输出投影超过资源上限")


def _enter_container(
    item: object,
    depth: int,
    stack: list[tuple[object, int, bool]],
    open_container_ids: set[int],
    scheduled_node_count: int,
    budget: ActionOutputBudget,
) -> tuple[int, int]:
    """展开一个dict或list：压入它的退出标记与全部子节点，返回(新的已排程节点数, 它自身的字节数)。

    节点预算在压栈之前检查：成员数超出节点预算的容器在压入任何子节点之前就被拒绝。自身字节数
    = 2（一对括号）+ 成员数−1（逗号）+ 对象的成员数（冒号）；子节点的字节数在弹出时再计。

    Raises:
        KernelError: `trusted_action_output_mismatch`容器在自己内部再次出现（环）或对象有非字符串
            键；`trusted_action_output_limit`排程的节点数超过预算。
    """
    container = cast(dict[str, object] | list[object], item)
    if id(item) in open_container_ids:
        raise KernelError("trusted_action_output_mismatch", "Action输出与审计终态不匹配")
    is_object = type(item) is dict
    member_count = len(container)
    # 对象的每个成员排程键和值两个节点，数组的每个元素一个节点。
    scheduled_node_count += member_count * (2 if is_object else 1)
    if scheduled_node_count > budget.max_nodes:
        raise KernelError("trusted_action_output_limit", "Action输出投影超过资源上限")
    container_own_bytes = 2 + max(0, member_count - 1) + (member_count if is_object else 0)
    open_container_ids.add(id(item))
    stack.append((item, depth, True))
    if is_object:
        for key, child in cast(dict[object, object], item).items():
            if type(key) is not str:
                raise KernelError("trusted_action_output_mismatch", "Action输出与审计终态不匹配")
            stack.extend(((key, depth + 1, False), (child, depth + 1, False)))
    else:
        stack.extend((child, depth + 1, False) for child in cast(list[object], item))
    return scheduled_node_count, container_own_bytes


def bounded_projection(
    value: object, *, budget: ActionOutputBudget, cancel: CancelToken, deadline: float
) -> JsonValue:
    """预检后复制原生JSON；仅有界数据进入Pydantic、摘要及Tool Result构造。"""

    try:
        _inspect_projection(value, budget, cancel, deadline)
        projection_checkpoint(cancel, deadline)
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        # 独立核对计数；不依赖预检算法作为唯一大小证明。
        if len(encoded.encode("utf-8")) > budget.max_bytes:
            raise KernelError("trusted_action_output_limit", "Action输出投影超过资源上限")
        cloned = cast(JsonValue, json.loads(encoded))
        projection_checkpoint(cancel, deadline)
        return cloned
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise KernelError("trusted_action_output_mismatch", "Action输出与审计终态不匹配") from None
