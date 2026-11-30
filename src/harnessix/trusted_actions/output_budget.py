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


# 执行器返回值与网关输出投影的预算；由宿主持有，模型参数与回调都不能修改。本包只使用默认值
# 实例`DEFAULT_OUTPUT_BUDGET`。
class ActionOutputBudget(ExecutionContract):
    """宿主持有的终态返回/投影预算，不能由模型参数或回调返回值修改。"""

    # 合同版本标识，固定值。
    spec_version: Literal["harnessix.action-output-budget/v1"] = "harnessix.action-output-budget/v1"
    # 紧凑JSON编码后的UTF-8字节数上限，默认与最大值都是1 MiB。
    max_bytes: int = Field(default=1024 * 1024, ge=1, le=1024 * 1024)
    # 嵌套深度上限（顶层值的深度为1），默认与最大值都是64层。
    max_depth: int = Field(default=64, ge=1, le=64)
    # 排程的节点数上限（对象的每个成员计键与值两个节点，数组每个元素一个节点，另加顶层值），
    # 默认与最大值都是10256。
    max_nodes: int = Field(default=10256, ge=1, le=10256)
    # 一次投影或返回值处理的时限（秒），默认10秒，允许0.001～30秒。
    timeout_seconds: float = Field(default=10.0, ge=0.001, le=30.0)


# 本包唯一使用的预算实例：执行器返回值的校验与网关的输出投影都以它为限。
DEFAULT_OUTPUT_BUDGET = ActionOutputBudget()


def projection_checkpoint(cancel: CancelToken, deadline: float) -> None:
    """同步有界处理也检查取消和时限，不依赖事件循环及时运行超时回调。

    Args:
        cancel: 本次处理的取消令牌；已请求取消时`checkpoint()`抛出`TurnCancelled`。
        deadline: 处理期限，`time.monotonic()`时钟上的秒数。

    Raises:
        TurnCancelled: `cancel`已请求取消。
        KernelError: `trusted_action_output_timeout`，当前单调时钟已到达或超过期限。
    """

    cancel.checkpoint()
    if monotonic() >= deadline:
        raise KernelError("trusted_action_output_timeout", "Action输出投影超时")


def projection_checkpointer(cancel: CancelToken, deadline: float) -> Callable[[], None]:
    """构造供同步投影反复调用的检查函数：先查父Task的新取消请求，再查取消令牌与时限。

    只识别本次公开处理开始之后父Task新收到的取消请求；此前已处理过的取消计数不影响后续对账。

    Args:
        cancel: 本次处理的取消令牌。
        deadline: 处理期限，`time.monotonic()`时钟上的秒数。

    Returns:
        无参检查函数；取消或超时时抛出异常。
    """

    return parent_cancel_checkpointer(lambda: projection_checkpoint(cancel, deadline))


def _string_bytes(value: str, remaining: int) -> int:
    """先限制字符数，再计算转义后的UTF-8长度，避免先分配无界字符串。

    字符数超过剩余字节预算的字符串，编码后一定也超过预算（每个字符至少1个字节），所以先比较
    Unicode字符数即可提前拒绝。

    Args:
        value: 原生字符串。
        remaining: 剩余的字节预算（UTF-8字节数）。

    Returns:
        该字符串编码为JSON（含两侧引号与转义，不转义非ASCII）后的UTF-8字节数。

    Raises:
        KernelError: `trusted_action_output_limit`，Unicode字符数超过`remaining`。
    """

    if len(value) > remaining:
        raise KernelError("trusted_action_output_limit", "Action输出投影超过资源上限")
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _scalar_bytes(value: object, remaining: int) -> int:
    """计算一个原生JSON标量的紧凑编码字节数；只处理精确原生类型，不调用扩展对象的方法。

    Args:
        value: 标量：`str`、`None`、`bool`、`int`或有限`float`，类型必须恰好是这些内置类型。
        remaining: 剩余的字节预算（UTF-8字节数），只用于字符串的提前拒绝。

    Returns:
        编码字节数：`null`为4，`true`为4，`false`为5，整数与浮点数为其JSON文本长度。

    Raises:
        KernelError: `trusted_action_output_limit`字符串超长或整数超过128位；
            `trusted_action_output_mismatch`其他类型（含子类、NaN与无穷大）。
    """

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

    Args:
        value: 待预检的值。
        budget: 深度、节点数与字节数预算。
        cancel: 本次处理的取消令牌。
        deadline: 处理期限，`time.monotonic()`时钟上的秒数。

    Raises:
        KernelError: `trusted_action_output_limit`超过深度、节点数或字节数预算；
            `trusted_action_output_mismatch`出现环、非字符串键或非原生JSON值；
            `trusted_action_output_timeout`超过期限。
    """

    stack: list[tuple[object, int, bool]] = [(value, 1, False)]
    # 当前路径上正在展开的容器的`id`；用来区分环与共享子树。
    open_container_ids: set[int] = set()
    # 已排程的节点数（含顶层值）与累计的紧凑JSON编码字节数。
    scheduled_node_count, size = 1, 0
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
            size += container_bytes
        else:
            size += _scalar_bytes(item, budget.max_bytes - size)
        if size > budget.max_bytes:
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

    Args:
        item: 要展开的容器，类型恰好是`dict`或`list`。
        depth: 容器自身的深度；子节点的深度是它加1。
        stack: 遍历栈，本函数向其压入退出标记与子节点。
        open_container_ids: 当前路径上正在展开的容器`id`集合，本函数加入`item`。
        scheduled_node_count: 展开前已排程的节点数。
        budget: 节点数预算的来源。

    Returns:
        (新的已排程节点数, 容器自身的编码字节数)。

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
    """预检后复制原生JSON；仅有界数据进入Pydantic、摘要及Tool Result构造。

    流程：
    1. `_inspect_projection`按预算预检，不编码；
    2. 编码为紧凑JSON，再独立核对UTF-8字节数不超过`max_bytes`；
    3. 解码得到与输入不共享对象的副本；每一步之间检查取消与时限。

    Args:
        value: 待复制的值，来自执行器或输出Provider，尚未信任。
        budget: 预算，本包传入`DEFAULT_OUTPUT_BUDGET`。
        cancel: 本次处理的取消令牌。
        deadline: 处理期限，`time.monotonic()`时钟上的秒数。

    Returns:
        原生JSON值的副本。

    Raises:
        KernelError: `trusted_action_output_limit`超出预算；`trusted_action_output_timeout`超时；
            `trusted_action_output_mismatch`含环、非字符串键、非原生JSON值，或编码失败。
    """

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
