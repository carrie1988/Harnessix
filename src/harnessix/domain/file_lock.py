"""跨平台、随文件描述符关闭释放的进程互斥锁原语。"""

from __future__ import annotations

import os


def acquire_exclusive_file_lock(descriptor: int) -> None:
    """非阻塞取得一个字节的独占锁；占用统一归一化为BlockingIOError。

    POSIX上用`flock`锁整个文件；Windows上用`msvcrt.locking`锁文件偏移 0 处的 1 个字节，加锁前把
    文件位置移到开头，之后恢复原位置。锁属于描述符：描述符关闭时锁随之释放。

    Args:
        descriptor: 以可写方式打开的锁文件描述符。

    Raises:
        BlockingIOError: 锁已被其他描述符（本进程或其他进程）持有时抛出。
        OSError: 描述符无效等其他系统错误（POSIX）。
    """

    if os.name == "nt":
        import msvcrt

        position = os.lseek(descriptor, 0, os.SEEK_CUR)
        try:
            os.lseek(descriptor, 0, os.SEEK_SET)
            try:
                msvcrt.locking(  # type: ignore[attr-defined]
                    descriptor,
                    msvcrt.LK_NBLCK,  # type: ignore[attr-defined]
                    1,
                )
            except OSError as error:
                raise BlockingIOError(error.errno, "文件锁已被占用") from error
        finally:
            os.lseek(descriptor, position, os.SEEK_SET)
        return

    import fcntl

    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)


def release_exclusive_file_lock(descriptor: int) -> None:
    """立即放开acquire_exclusive_file_lock取得的锁。

    关闭描述符也会放开，但Windows说明这要等系统回收，时间不定；频繁争用的短锁应先显式放开再关闭。

    Args:
        descriptor: 之前由`acquire_exclusive_file_lock`加锁的描述符。Windows上本函数会把文件位置
            移到开头且不恢复。

    Raises:
        OSError: 解锁失败时由系统调用抛出（例如Windows上该字节并未加锁）。
    """

    if os.name == "nt":
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        return

    import fcntl

    fcntl.flock(descriptor, fcntl.LOCK_UN)
