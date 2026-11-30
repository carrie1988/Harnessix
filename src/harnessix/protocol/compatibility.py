"""公共Agent Protocol：在明确版本窗口内读取旧协议通知。"""

from __future__ import annotations

from collections.abc import Mapping

from harnessix.protocol.contracts import JsonRpcNotification

# 本版本客户端认识的服务端通知方法名。当前App Server不发送通知（事件由客户端经`events/next`
# 拉取，握手结果的`notifications`为空）；集合之外的方法名一律按未知通知忽略。
SERVER_NOTIFICATION_METHODS = frozenset(
    {
        "item/cancelled",
        "item/completed",
        "item/failed",
        "item/started",
        "thread/updated",
        "turn/completed",
        "turn/started",
        "turn/stateChanged",
        "usage/updated",
    }
)


def decode_known_notification(value: Mapping[str, object]) -> JsonRpcNotification | None:
    """校验一条服务端通知的Envelope，只把方法名已知的通知交给调用方。

    Args:
        value: 已解析的JSON对象。

    Returns:
        方法名在`SERVER_NOTIFICATION_METHODS`内的通知；方法名未知时返回`None`，调用方应忽略它，
        而不是当作某个已知事件处理。

    Raises:
        pydantic.ValidationError: Envelope不符合`JsonRpcNotification`合同（例如带有`id`）。
    """

    notification = JsonRpcNotification.model_validate(value)
    if notification.method not in SERVER_NOTIFICATION_METHODS:
        return None
    return notification
