"""受监督进程：封装Windows Job Object进程树所有权。

Windows Owner用一个Job Object作为目标进程树的边界：目标进程在执行任何指令之前就属于Job，它之后
创建的进程也都在Job里（这里没有设置允许脱离Job的限制）；终止时整个Job一次结束。Job带
`KILL_ON_JOB_CLOSE`限制：指向它的最后一个句柄关闭时，系统终止Job里的全部进程。

本模块只封装Job的创建、加入、查询、终止与关闭，不创建目标进程，也不决定何时终止。
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from typing import Any

from harnessix.domain.errors import KernelError

# 以下是Win32 API的常量值。
# `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`：指向Job的最后一个句柄关闭时终止Job里的全部进程。
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
# `JobObjectExtendedLimitInformation`：`SetInformationJobObject`的信息类别编号，
# 表示传入的是`JOBOBJECT_EXTENDED_LIMIT_INFORMATION`。
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
# `CREATE_SUSPENDED`：进程的主线程以挂起状态创建，直到被恢复才开始执行。
CREATE_SUSPENDED = 0x00000004
# `CREATE_NEW_PROCESS_GROUP`：新进程成为新控制台进程组的根，宿主控制台的Ctrl+C不会送达它。
CREATE_NEW_PROCESS_GROUP = 0x00000200
# `PROCESS_SET_QUOTA`：进程访问权限，`AssignProcessToJobObject`要求的权限之一。
PROCESS_SET_QUOTA = 0x0100
# `PROCESS_TERMINATE`：进程访问权限，`AssignProcessToJobObject`要求的权限之一。
PROCESS_TERMINATE = 0x0001
# `PROCESS_QUERY_LIMITED_INFORMATION`：进程访问权限，`IsProcessInJob`与查询退出码所需。
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
# `PROCESS_SUSPEND_RESUME`：进程访问权限，`NtResumeProcess`恢复挂起进程所需。
PROCESS_SUSPEND_RESUME = 0x0800
# `STILL_ACTIVE`（259）：`GetExitCodeProcess`对仍在运行的进程报告的“退出码”。
STILL_ACTIVE = 259


class _IO_COUNTERS(ctypes.Structure):
    """Win32 `IO_COUNTERS`结构的ctypes映射；只为撑起扩展限制结构的内存布局。"""

    # 六个计数器都是`ULONGLONG`，本模块不读也不写它们。
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),  # 读操作次数。
        ("WriteOperationCount", ctypes.c_ulonglong),  # 写操作次数。
        ("OtherOperationCount", ctypes.c_ulonglong),  # 读写以外的I/O操作次数。
        ("ReadTransferCount", ctypes.c_ulonglong),  # 读取的字节数。
        ("WriteTransferCount", ctypes.c_ulonglong),  # 写入的字节数。
        ("OtherTransferCount", ctypes.c_ulonglong),  # 其他I/O操作传输的字节数。
    ]


class _BASIC_LIMIT_INFORMATION(ctypes.Structure):
    """Win32 `JOBOBJECT_BASIC_LIMIT_INFORMATION`结构的ctypes映射；本模块只设置`LimitFlags`。"""

    # 字段顺序与类型必须与Win32定义一致；除`LimitFlags`外都保持 0（不启用对应限制）。
    _fields_ = [
        # 每个进程的用户态CPU时间上限，单位 100 纳秒；只有设置对应限制标志才生效。
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        # 整个Job的用户态CPU时间上限，单位 100 纳秒。
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        # 启用哪些限制的位掩码；本模块只设`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`。
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),  # 每个进程的最小工作集，单位字节。
        ("MaximumWorkingSetSize", ctypes.c_size_t),  # 每个进程的最大工作集，单位字节。
        ("ActiveProcessLimit", wintypes.DWORD),  # Job里同时存在的进程数上限。
        ("Affinity", ctypes.c_size_t),  # 处理器亲和性掩码。
        ("PriorityClass", wintypes.DWORD),  # 进程优先级类。
        ("SchedulingClass", wintypes.DWORD),  # 调度类，0～9。
    ]


class _EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    """Win32 `JOBOBJECT_EXTENDED_LIMIT_INFORMATION`结构的ctypes映射。"""

    # `SetInformationJobObject`按整个结构的大小读取；本模块只设置基本限制里的`LimitFlags`。
    _fields_ = [
        ("BasicLimitInformation", _BASIC_LIMIT_INFORMATION),  # 基本限制。
        ("IoInfo", _IO_COUNTERS),  # 保留字段，系统忽略。
        ("ProcessMemoryLimit", ctypes.c_size_t),  # 每个进程的提交内存上限，单位字节。
        ("JobMemoryLimit", ctypes.c_size_t),  # 整个Job的提交内存上限，单位字节。
        ("PeakProcessMemoryUsed", ctypes.c_size_t),  # 只读：单个进程曾用的最大提交内存。
        ("PeakJobMemoryUsed", ctypes.c_size_t),  # 只读：整个Job曾用的最大提交内存。
    ]


def _kernel32() -> Any:
    """加载kernel32并开启last-error记录；非Windows平台抛出`process_platform_unsupported`。

    Returns:
        `ctypes.WinDLL("kernel32", use_last_error=True)`；调用方按需设置函数原型。

    Raises:
        KernelError: `process_platform_unsupported`，不是Windows。
    """
    if os.name != "nt":
        raise KernelError("process_platform_unsupported", "Windows Job Object不可用")
    return ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]


def _contains_handle(job: int, process: int) -> bool:
    """用仍持有的目标Handle核验指定Job归属；不重新按数字PID获取启动证明。

    Args:
        job: Job句柄。
        process: 目标进程句柄，至少带`PROCESS_QUERY_LIMITED_INFORMATION`访问权限。

    Returns:
        `IsProcessInJob`报告进程属于该Job时为真，否则为假。

    Raises:
        KernelError: `process_job_query_failed`，`IsProcessInJob`调用失败。
    """
    kernel32 = _kernel32()
    result = wintypes.BOOL()
    kernel32.IsProcessInJob.argtypes = (
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.BOOL),
    )
    kernel32.IsProcessInJob.restype = wintypes.BOOL
    if not kernel32.IsProcessInJob(process, job, ctypes.byref(result)):
        raise KernelError("process_job_query_failed", "Windows Job Object查询失败")
    return bool(result.value)


class WindowsJobObject:
    """一个匿名Job Object：约束一棵进程树，并能把它整体终止。

    实例拥有Job句柄，用完必须`close`，也可以用作上下文管理器。由于`KILL_ON_JOB_CLOSE`，关闭句柄
    会终止仍在Job里的进程；持有者进程退出时句柄随之关闭，效果相同。
    """

    def __init__(self) -> None:
        """创建匿名Job并设置`KILL_ON_JOB_CLOSE`限制。

        Raises:
            KernelError: `process_job_unavailable`，Job无法创建或限制无法设置；
                `process_platform_unsupported`，不是Windows。
        """
        kernel32 = _kernel32()
        kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        # 1. 创建匿名Job（默认安全描述符、无名称），其他进程不能按名称打开它。
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise KernelError("process_job_unavailable", "Windows Job Object创建失败")
        # Job句柄的数值；0 表示已关闭。
        self._handle = int(handle)
        # 2. 只设`KILL_ON_JOB_CLOSE`；没有`BREAKAWAY_OK`，Job里的进程不能脱离Job。
        #    设置失败时先关闭Job句柄再抛错。
        information = _EXTENDED_LIMIT_INFORMATION()
        information.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        kernel32.SetInformationJobObject.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        )
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        if not kernel32.SetInformationJobObject(
            self._handle,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(information),
            ctypes.sizeof(information),
        ):
            self.close()
            raise KernelError("process_job_unavailable", "Windows Job Object策略设置失败")

    @property
    def handle(self) -> int:
        """Job句柄的数值，供需要句柄的Win32调用使用；所有权仍在本实例，关闭后为0。"""
        return self._handle

    def assign_suspended(self, pid: int) -> None:
        """把一个以挂起状态创建、尚未运行的进程加入Job，确认归属后恢复它运行。

        进程必须由调用方用`CREATE_SUSPENDED`创建并且还没有恢复：这样它在进入Job之前没有执行过
        任何指令，不可能先创建出Job之外的子进程。

        流程：
        1. 以加入Job、终止、查询与挂起/恢复所需的权限按PID打开进程；调用方仍持有`Popen`对象，
           挂起的进程不会退出，PID不会被复用；
        2. `AssignProcessToJobObject`加入Job；
        3. 用同一个句柄`IsProcessInJob`确认归属（必须在恢复之前：恢复后进程可能很快退出）；
        4. `NtResumeProcess`恢复进程的全部线程；
        5. 无论成败都在`finally`里关闭第1步打开的句柄。

        Args:
            pid: 以`CREATE_SUSPENDED`创建、尚未恢复的目标进程的PID。

        Raises:
            KernelError: `process_job_assignment_failed`，进程无法打开、无法加入、归属未得到
                确认或无法恢复。此时进程可能仍处于挂起状态，由调用方终止并回收。
        """
        kernel32 = _kernel32()
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        # 1. `AssignProcessToJobObject`要求`PROCESS_SET_QUOTA`与`PROCESS_TERMINATE`。
        access = (
            PROCESS_SET_QUOTA
            | PROCESS_TERMINATE
            | PROCESS_QUERY_LIMITED_INFORMATION
            | PROCESS_SUSPEND_RESUME
        )
        process = kernel32.OpenProcess(access, False, pid)
        if not process:
            raise KernelError("process_job_assignment_failed", "Windows目标进程句柄不可用")
        try:
            # 2. 加入Job。
            kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
            kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            if not kernel32.AssignProcessToJobObject(self._handle, process):
                raise KernelError("process_job_assignment_failed", "Windows进程未加入Job Object")
            # 归属验真必须在恢复挂起进程之前；快速退出后重新按PID查询会误判启动失败。
            if not _contains_handle(self._handle, process):
                raise KernelError(
                    "process_job_assignment_failed", "Windows进程未确认Job Object归属"
                )
            # 4. 恢复：`NtResumeProcess`返回NTSTATUS，负值表示失败。
            ntdll = ctypes.WinDLL("ntdll")  # type: ignore[attr-defined]
            ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)
            ntdll.NtResumeProcess.restype = ctypes.c_long
            if ntdll.NtResumeProcess(process) < 0:
                raise KernelError("process_job_assignment_failed", "Windows挂起进程恢复失败")
        finally:
            self._close_handle(process)

    def contains(self, pid: int) -> bool:
        """查询PID对应的进程当前是否属于本Job；进程无法打开时返回`False`。

        按PID重新打开进程，所以只在调用方仍持有该进程的句柄（PID不会被复用）时才可靠。

        Args:
            pid: 要查询的进程的PID。

        Returns:
            进程属于本Job时为真；不属于或无法以`PROCESS_QUERY_LIMITED_INFORMATION`打开时为假。

        Raises:
            KernelError: `process_job_query_failed`，`IsProcessInJob`调用失败。
        """
        kernel32 = _kernel32()
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not process:
            return False
        try:
            return _contains_handle(self._handle, process)
        finally:
            self._close_handle(process)

    def terminate(self, exit_code: int = 1) -> None:
        """终止Job里的全部进程，它们的退出码为`exit_code`；Job句柄保持打开。

        `TerminateJobObject`返回时终止已经发起，进程对象可能稍后才变为已退出。

        Args:
            exit_code: 被终止的每个进程的退出码，默认 1。

        Raises:
            KernelError: `process_cleanup_failed`，`TerminateJobObject`调用失败。
        """
        kernel32 = _kernel32()
        kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        if not kernel32.TerminateJobObject(self._handle, exit_code):
            raise KernelError("process_cleanup_failed", "Windows Job Object终止失败")

    def close(self) -> None:
        """关闭Job句柄；可重复调用，构造中途失败时也可以调用。仍在Job里的进程随之被系统终止。"""
        if getattr(self, "_handle", 0):
            self._close_handle(self._handle)
            self._handle = 0

    @staticmethod
    def _close_handle(handle: int) -> None:
        """调用`CloseHandle`关闭一个句柄，忽略返回值（关闭失败时不报错）。

        Args:
            handle: 要关闭的句柄。
        """
        kernel32 = _kernel32()
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(handle)

    def __enter__(self) -> WindowsJobObject:
        """返回Job本身；Job已在构造时创建。"""
        return self

    def __exit__(self, *_: object) -> None:
        """退出上下文时关闭Job句柄（仍在Job里的进程随之被终止）；不吞掉异常。"""
        self.close()
