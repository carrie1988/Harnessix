"""Session追加通知：提交成功后在进程内把追加后的Thread告知订阅者。"""

from __future__ import annotations

from collections.abc import Callable

from harnessix.thread.models import Thread


class AppendSignal:
    """追加提交后的进程内提示，只表示“现在重读能看到这次追加”。

    通知不是事实来源：订阅者必须仍从存储读取，并保留自己的定时重读。漏发（提交后进程内故障、
    不经本存储追加入口的同事务写入）只让订阅者晚一个重读周期，多发只多一次读取。
    """

    def __init__(self) -> None:
        """创建一个没有订阅者的通知。"""
        self._listeners: set[Callable[[Thread], None]] = set()

    def subscribe(self, listener: Callable[[Thread], None]) -> Callable[[], None]:
        """登记一个订阅者，返回取消订阅的函数。

        `listener`在提交追加的协程里被同步调用，参数是追加后的Thread；它只应做置位信号这类不阻塞的
        事。同一个可调用对象重复登记只算一次，取消订阅可以重复调用。

        Args:
            listener: 接收追加后Thread的回调；它抛出的异常被`notify`吞掉。

        Returns:
            无参数的取消订阅函数；调用后`listener`不再收到通知。
        """
        self._listeners.add(listener)

        def unsubscribe() -> None:
            self._listeners.discard(listener)

        return unsubscribe

    def notify(self, thread: Thread) -> None:
        """由存储在提交成功后调用：把追加后的Thread依次交给当前全部订阅者，
        吞掉它们抛出的`Exception`。

        遍历前先复制订阅者集合，订阅者在回调里取消订阅不影响本次遍历。

        Args:
            thread: 本次提交后的Thread投影。
        """
        for listener in tuple(self._listeners):
            try:
                listener(thread)
            except Exception:
                # 追加已经提交；订阅者的故障不能让调用方把它当作写入失败。
                continue
