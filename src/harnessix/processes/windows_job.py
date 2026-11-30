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
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_SUSPEND_RESUME = 0x0800
STILL_ACTIVE = 259


class _IO_COUNTERS(ctypes.Structure):
    """Win32 `IO_COUNTERS`结构的ctypes映射；只为撑起扩展限制结构的内存布局。"""

    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _BASIC_LIMIT_INFORMATION(ctypes.Structure):
    """Win32 `JOBOBJECT_BASIC_LIMIT_INFORMATION`结构的ctypes映射；本模块只设置`LimitFlags`。"""

    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    """Win32 `JOBOBJECT_EXTENDED_LIMIT_INFORMATION`结构的ctypes映射。"""

    _fields_ = [
        ("BasicLimitInformation", _BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _kernel32() -> Any:
    """加载kernel32并开启last-error记录；非Windows平台抛出`process_platform_unsupported`。"""
    if os.name != "nt":
        raise KernelError("process_platform_unsupported", "Windows Job Object不可用")
    return ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]


def _contains_handle(job: int, process: int) -> bool:
    """用仍持有的目标Handle核验指定Job归属；不重新按数字PID获取启动证明。"""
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
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise KernelError("process_job_unavailable", "Windows Job Object创建失败")
        self._handle = int(handle)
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

        Raises:
            KernelError: `process_job_assignment_failed`，进程无法打开、无法加入、归属未得到
                确认或无法恢复。此时进程可能仍处于挂起状态，由调用方终止并回收。
        """
        kernel32 = _kernel32()
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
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
            kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
            kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            if not kernel32.AssignProcessToJobObject(self._handle, process):
                raise KernelError("process_job_assignment_failed", "Windows进程未加入Job Object")
            # 归属验真必须在恢复挂起进程之前；快速退出后重新按PID查询会误判启动失败。
            if not _contains_handle(self._handle, process):
                raise KernelError(
                    "process_job_assignment_failed", "Windows进程未确认Job Object归属"
                )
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

        Raises:
            KernelError: `process_job_query_failed`。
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

        Raises:
            KernelError: `process_cleanup_failed`。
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
        kernel32 = _kernel32()
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(handle)

    def __enter__(self) -> WindowsJobObject:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
