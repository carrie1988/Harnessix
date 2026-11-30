"""受监督进程：封装Windows ConPTY句柄、输入与尺寸控制。

`spawn_conpty`在一个新的伪控制台里启动目标进程，并让它从创建的那一刻起就属于一个Job Object；
返回的`WindowsConPtyProcess`集中持有与之相关的全部句柄，对外提供与`subprocess.Popen`同名的
`pid`、`poll`、`wait`，使Windows Owner能用同一段代码看管pipe与ConPTY两种目标。

本模块不读取输出、不写入输入（由Owner的读写线程完成），也不终止或关闭Job。
"""

from __future__ import annotations

import ctypes
import os
import subprocess
from ctypes import wintypes
from typing import Any

from harnessix.domain.errors import KernelError
from harnessix.processes.windows_job import WindowsJobObject

# 以下是Win32 API的常量值。
_PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000D
_PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_STARTF_USESTDHANDLES = 0x00000100
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_ERROR_INSUFFICIENT_BUFFER = 122
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_INFINITE = 0xFFFFFFFF
# Windows build号低于它时视为没有ConPTY。
_MIN_CONPTY_BUILD = 17763
_PSEUDOCONSOLE_RESIZE_QUIRK = 0x2
# Windows控制台的EOF按键：Ctrl-Z加回车。
_CONSOLE_EOF = b"\x1a\r"


class WindowsTtyInputNormalizer:
    """把写给目标进程的stdin字节改写成ConPTY输入端使用的按键字节。

    退格（0x08）改为0x7F；换行LF改为回车CR，而CRLF只产生一个CR。实例记住上一个字节是否为CR，
    所以CRLF被拆在两次调用里时结果相同。一路输入用一个实例。
    """

    def __init__(self) -> None:
        self._previous_was_cr = False

    def normalize(self, data: bytes) -> bytes:
        """返回改写后的字节；“上一个字节是否为CR”的状态保留到下一次调用。"""
        output = bytearray()
        for value in data:
            if value == 0x08:
                output.append(0x7F)
            elif value == 0x0A:
                if not self._previous_was_cr:
                    output.append(0x0D)
            else:
                output.append(value)
            self._previous_was_cr = value == 0x0D
        return bytes(output)


class _COORD(ctypes.Structure):
    """Win32 `COORD`结构的ctypes映射：伪控制台的列数（X）与行数（Y）。"""

    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class _OSVERSIONINFOW(ctypes.Structure):
    """`RtlGetVersion`填写的版本信息结构的ctypes映射；本模块只读取`dwBuildNumber`。"""

    _fields_ = [
        ("dwOSVersionInfoSize", wintypes.DWORD),
        ("dwMajorVersion", wintypes.DWORD),
        ("dwMinorVersion", wintypes.DWORD),
        ("dwBuildNumber", wintypes.DWORD),
        ("dwPlatformId", wintypes.DWORD),
        ("szCSDVersion", wintypes.WCHAR * 128),
    ]


class _STARTUPINFOW(ctypes.Structure):
    """Win32 `STARTUPINFOW`结构的ctypes映射。"""

    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    """Win32 `STARTUPINFOEXW`结构的ctypes映射：在启动信息之后附带进程创建属性列表。"""

    _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    """Win32 `PROCESS_INFORMATION`结构的ctypes映射：`CreateProcessW`返回的句柄与标识。"""

    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


def _kernel32() -> Any:
    """加载kernel32并开启last-error记录；非Windows平台抛出`process_platform_unsupported`。"""
    if os.name != "nt":
        raise KernelError("process_platform_unsupported", "Windows ConPTY不可用")
    return ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]


def conpty_available() -> bool:
    """判断本机能否使用ConPTY。

    条件是Windows build号不低于`_MIN_CONPTY_BUILD`，并且kernel32导出创建、调整、关闭伪控制台的
    三个函数。非Windows平台或探测出错时返回`False`，不抛异常。
    """
    if os.name != "nt":
        return False
    try:
        ntdll = ctypes.WinDLL("ntdll")  # type: ignore[attr-defined]
        info = _OSVERSIONINFOW()
        info.dwOSVersionInfoSize = ctypes.sizeof(info)
        ntdll.RtlGetVersion.argtypes = (ctypes.POINTER(_OSVERSIONINFOW),)
        ntdll.RtlGetVersion.restype = ctypes.c_long
        kernel32 = _kernel32()
        return (
            ntdll.RtlGetVersion(ctypes.byref(info)) >= 0
            and info.dwBuildNumber >= _MIN_CONPTY_BUILD
            and bool(kernel32.CreatePseudoConsole)
            and bool(kernel32.ResizePseudoConsole)
            and bool(kernel32.ClosePseudoConsole)
        )
    except (AttributeError, OSError):
        return False


def _close_handle(handle: int) -> None:
    if handle:
        kernel32 = _kernel32()
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(handle)


def _pipe() -> tuple[int, int]:
    """创建一条不可继承的匿名管道，返回（读端句柄，写端句柄）。

    Raises:
        KernelError: `process_pty_unavailable`。
    """
    kernel32 = _kernel32()
    read_handle = wintypes.HANDLE()
    write_handle = wintypes.HANDLE()
    kernel32.CreatePipe.argtypes = (
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    kernel32.CreatePipe.restype = wintypes.BOOL
    if not kernel32.CreatePipe(ctypes.byref(read_handle), ctypes.byref(write_handle), None, 0):
        raise KernelError("process_pty_unavailable", "Windows ConPTY管道创建失败")
    return int(read_handle.value or 0), int(write_handle.value or 0)


def _environment_block(environment: dict[str, str]) -> ctypes.Array[Any]:
    """把环境变量编码成`CreateProcessW`要求的Unicode环境块。

    各项按名称（不区分大小写）排序，以`NAME=value`加NUL的形式连接，末尾再加一个NUL。
    """
    values = "".join(
        f"{name}={value}\0"
        for name, value in sorted(environment.items(), key=lambda x: x[0].casefold())
    )
    return ctypes.create_unicode_buffer(values + "\0")


class WindowsConPtyProcess:
    """一个挂在伪控制台上的目标进程，以及与它相关的全部句柄。

    由`spawn_conpty`创建。实例拥有进程句柄、伪控制台、伪控制台一侧的两个管道端，以及调用方用来
    写输入（`input_fd`）和读输出（`output_fd`）的两个文件描述符，`close`把它们全部释放。`job`是
    约束这棵进程树的Job Object，由调用方负责终止与关闭，`close`不处理它。

    `pid`、`poll`、`wait`与`subprocess.Popen`同名同义。
    """

    def __init__(
        self,
        *,
        process_handle: int,
        pid: int,
        job: WindowsJobObject,
        pseudoconsole: int,
        con_input_read: int,
        con_output_write: int,
        input_fd: int,
        output_fd: int,
    ) -> None:
        self._process_handle = process_handle
        self.pid = pid
        self.job = job
        self._pseudoconsole = pseudoconsole
        self._con_input_read = con_input_read
        self._con_output_write = con_output_write
        self.input_fd: int | None = input_fd
        self.output_fd: int | None = output_fd

    def poll(self) -> int | None:
        """不阻塞地查询目标进程：仍在运行时返回`None`，已退出时返回退出码。

        Raises:
            KernelError: `process_wait_failed`。
        """
        kernel32 = _kernel32()
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        result = kernel32.WaitForSingleObject(self._process_handle, 0)
        if result == _WAIT_TIMEOUT:
            return None
        if result != _WAIT_OBJECT_0:
            raise KernelError("process_wait_failed", "Windows ConPTY进程等待失败")
        return self._exit_code()

    def wait(self) -> int:
        """阻塞到目标进程退出，返回退出码。

        Raises:
            KernelError: `process_wait_failed`。
        """
        kernel32 = _kernel32()
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        if kernel32.WaitForSingleObject(self._process_handle, _INFINITE) != _WAIT_OBJECT_0:
            raise KernelError("process_wait_failed", "Windows ConPTY进程等待失败")
        return self._exit_code()

    def _exit_code(self) -> int:
        kernel32 = _kernel32()
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        if not kernel32.GetExitCodeProcess(self._process_handle, ctypes.byref(code)):
            raise KernelError("process_wait_failed", "Windows ConPTY退出码不可用")
        return int(code.value)

    def resize(self, columns: int, rows: int) -> None:
        """调整伪控制台的尺寸；失败时抛出`process_terminal_invalid`。"""
        kernel32 = _kernel32()
        kernel32.ResizePseudoConsole.argtypes = (wintypes.HANDLE, _COORD)
        kernel32.ResizePseudoConsole.restype = ctypes.c_long
        if kernel32.ResizePseudoConsole(self._pseudoconsole, _COORD(columns, rows)) < 0:
            raise KernelError("process_terminal_invalid", "Windows ConPTY尺寸调整失败")

    def close_input(self) -> None:
        """关闭写输入的文件描述符；可重复调用。"""
        if self.input_fd is not None:
            os.close(self.input_fd)
            self.input_fd = None

    def signal_eof(self) -> None:
        """向终端发送Windows控制台EOF键，不提前关闭ConPTY传输管道。"""
        if self.input_fd is None:
            return
        view = memoryview(_CONSOLE_EOF)
        while view:
            written = os.write(self.input_fd, view)
            if written <= 0:
                raise OSError("short ConPTY EOF write")
            view = view[written:]

    def close_pseudoconsole(self) -> None:
        """关闭伪控制台及其一侧的两个管道端；可重复调用。

        Owner在目标进程退出后调用它来结束输出流。
        """
        if self._pseudoconsole:
            kernel32 = _kernel32()
            kernel32.ClosePseudoConsole.argtypes = (wintypes.HANDLE,)
            kernel32.ClosePseudoConsole(self._pseudoconsole)
            self._pseudoconsole = 0
            _close_handle(self._con_input_read)
            _close_handle(self._con_output_write)
            self._con_input_read = 0
            self._con_output_write = 0

    def close(self) -> None:
        """释放本实例拥有的全部句柄与文件描述符；不关闭`job`。"""
        self.close_input()
        self.close_pseudoconsole()
        if self.output_fd is not None:
            os.close(self.output_fd)
            self.output_fd = None
        _close_handle(self._process_handle)
        self._process_handle = 0


# 以下三个函数只为`spawn_conpty`要调用的kernel32函数声明参数与返回类型，不调用这些函数；
# `spawn_conpty`在第一次调用对应的kernel32函数之前执行它们。


def _declare_create_pseudoconsole(kernel32: Any) -> None:
    """声明`CreatePseudoConsole(尺寸, 输入读端, 输出写端, 标志, 输出句柄指针) -> HRESULT`。"""
    kernel32.CreatePseudoConsole.argtypes = (
        _COORD,
        wintypes.HANDLE,
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    )
    kernel32.CreatePseudoConsole.restype = ctypes.c_long


def _declare_attribute_list_functions(kernel32: Any) -> None:
    """声明进程创建属性列表的三个函数：初始化、设置单个属性与删除列表。"""
    kernel32.InitializeProcThreadAttributeList.argtypes = (
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    )
    kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    kernel32.UpdateProcThreadAttribute.argtypes = (
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    )
    kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
    kernel32.DeleteProcThreadAttributeList.argtypes = (ctypes.c_void_p,)
    kernel32.DeleteProcThreadAttributeList.restype = None


def _declare_create_process(kernel32: Any) -> None:
    """声明`CreateProcessW`的十个参数与`BOOL`返回值。"""
    kernel32.CreateProcessW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    )
    kernel32.CreateProcessW.restype = wintypes.BOOL


def _build_conpty_startup_info(attribute_pointer: ctypes.c_void_p) -> _STARTUPINFOEXW:
    """构造ConPTY目标进程的扩展启动信息。

    三个标准句柄都设为无效句柄并带`STARTF_USESTDHANDLES`：目标进程的输入输出只经伪控制台，
    不会继承调用方的标准句柄。属性列表携带伪控制台与Job两个创建属性。
    """
    startup = _STARTUPINFOEXW()
    startup.StartupInfo.cb = ctypes.sizeof(startup)
    startup.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
    startup.StartupInfo.hStdInput = _INVALID_HANDLE_VALUE
    startup.StartupInfo.hStdOutput = _INVALID_HANDLE_VALUE
    startup.StartupInfo.hStdError = _INVALID_HANDLE_VALUE
    startup.lpAttributeList = attribute_pointer
    return startup


def spawn_conpty(
    argv: tuple[str, ...],
    *,
    cwd: str,
    environment: dict[str, str],
    columns: int,
    rows: int,
) -> WindowsConPtyProcess:
    """在一个新的伪控制台里启动目标进程，并让它从创建时起就属于一个新的Job Object。

    Job通过进程创建属性指定，不存在“已创建但尚未加入Job”的窗口；创建后仍核对一次归属。目标进程
    不继承调用方的任何句柄，环境只含`environment`给出的变量。

    失败时终止并关闭已创建的Job，释放伪控制台、管道和全部句柄，然后原样抛出。

    Args:
        argv: 命令行各项，按`subprocess.list2cmdline`的规则拼成一条命令行。
        cwd: 目标进程的工作目录。
        environment: 目标进程的完整环境。
        columns: 伪控制台的初始列数。
        rows: 伪控制台的初始行数。

    Returns:
        目标进程对象。调用方负责`close`它，并负责终止、关闭它的`job`。

    Raises:
        KernelError: `process_pty_unavailable`（本机不支持ConPTY，或伪控制台、管道、创建属性
            任一步失败）、`process_job_unavailable`、`process_job_assignment_failed`、
            `process_launch_failed`（目标进程无法创建）。
    """
    if not conpty_available():
        raise KernelError("process_pty_unavailable", "当前Windows不支持ConPTY")
    import msvcrt

    input_read = input_write = output_read = output_write = 0
    pseudoconsole = process_handle = thread_handle = 0
    job: WindowsJobObject | None = None
    attributes: ctypes.Array[Any] | None = None
    input_fd = output_fd = -1
    try:
        input_read, input_write = _pipe()
        output_read, output_write = _pipe()
        kernel32 = _kernel32()
        pseudoconsole_handle = wintypes.HANDLE()
        _declare_create_pseudoconsole(kernel32)
        if (
            kernel32.CreatePseudoConsole(
                _COORD(columns, rows),
                input_read,
                output_write,
                _PSEUDOCONSOLE_RESIZE_QUIRK,
                ctypes.byref(pseudoconsole_handle),
            )
            < 0
        ):
            raise KernelError("process_pty_unavailable", "Windows ConPTY创建失败")
        pseudoconsole = int(pseudoconsole_handle.value or 0)
        job = WindowsJobObject()

        size = ctypes.c_size_t()
        _declare_attribute_list_functions(kernel32)
        ctypes.set_last_error(0)  # type: ignore[attr-defined]
        kernel32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
        if (
            ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER  # type: ignore[attr-defined]
            or size.value == 0
        ):
            raise KernelError("process_pty_unavailable", "Windows启动属性长度查询失败")
        attributes = ctypes.create_string_buffer(size.value)
        attribute_pointer = ctypes.cast(attributes, ctypes.c_void_p)
        if not kernel32.InitializeProcThreadAttributeList(
            attribute_pointer, 2, 0, ctypes.byref(size)
        ):
            raise KernelError("process_pty_unavailable", "Windows启动属性初始化失败")
        if not kernel32.UpdateProcThreadAttribute(
            attribute_pointer,
            0,
            _PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
            pseudoconsole,
            ctypes.sizeof(wintypes.HANDLE),
            None,
            None,
        ):
            raise KernelError("process_pty_unavailable", "Windows ConPTY启动属性设置失败")
        job_handles = (wintypes.HANDLE * 1)(job.handle)
        if not kernel32.UpdateProcThreadAttribute(
            attribute_pointer,
            0,
            _PROC_THREAD_ATTRIBUTE_JOB_LIST,
            ctypes.byref(job_handles),
            ctypes.sizeof(job_handles),
            None,
            None,
        ):
            raise KernelError("process_job_assignment_failed", "Windows Job启动属性设置失败")

        startup = _build_conpty_startup_info(attribute_pointer)
        process_information = _PROCESS_INFORMATION()
        command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
        environment_block = _environment_block(environment)
        _declare_create_process(kernel32)
        if not kernel32.CreateProcessW(
            None,
            command_line,
            None,
            None,
            False,
            _EXTENDED_STARTUPINFO_PRESENT | _CREATE_UNICODE_ENVIRONMENT,
            environment_block,
            cwd,
            ctypes.byref(startup.StartupInfo),
            ctypes.byref(process_information),
        ):
            raise KernelError("process_launch_failed", "Windows ConPTY目标启动失败")
        process_handle = int(process_information.hProcess)
        thread_handle = int(process_information.hThread)
        pid = int(process_information.dwProcessId)
        if not job.contains(pid):
            raise KernelError("process_job_assignment_failed", "Windows ConPTY未原子加入Job")
        input_fd = int(msvcrt.open_osfhandle(input_write, os.O_WRONLY))  # type: ignore[attr-defined]
        input_write = 0
        output_fd = int(msvcrt.open_osfhandle(output_read, os.O_RDONLY))  # type: ignore[attr-defined]
        output_read = 0
        _close_handle(thread_handle)
        thread_handle = 0
        return WindowsConPtyProcess(
            process_handle=process_handle,
            pid=pid,
            job=job,
            pseudoconsole=pseudoconsole,
            con_input_read=input_read,
            con_output_write=output_write,
            input_fd=input_fd,
            output_fd=output_fd,
        )
    except BaseException:
        if job is not None:
            try:
                job.terminate()
            except BaseException:
                pass
            job.close()
        if pseudoconsole:
            kernel32 = _kernel32()
            kernel32.ClosePseudoConsole(pseudoconsole)
        for handle in (
            input_read,
            input_write,
            output_read,
            output_write,
            thread_handle,
            process_handle,
        ):
            _close_handle(handle)
        for descriptor in (input_fd, output_fd):
            if descriptor >= 0:
                os.close(descriptor)
        raise
    finally:
        if attributes is not None:
            _kernel32().DeleteProcThreadAttributeList(ctypes.cast(attributes, ctypes.c_void_p))
