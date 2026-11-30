"""Windows私有对象的原生安全描述符；密钥保持精确非继承合同，状态使用私有继承。"""

from __future__ import annotations

import ctypes
from collections.abc import Callable
from typing import Any

from harnessix.domain.errors import KernelError


class SecurityAttributes(ctypes.Structure):
    """Win32的`SECURITY_ATTRIBUTES`，创建对象时用来指定安全描述符。

    由`PrivateWindowsSecurity`构造，作为`attributes`交给创建文件或目录的Win32调用；
    描述符的内存由`PrivateWindowsSecurity.close`释放，之后本结构不能再使用。
    """

    # `length`：结构的字节数；`descriptor`：安全描述符指针；`inherit`：
    # 新建句柄是否可被子进程继承，本模块总是 0（不可继承）。
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("descriptor", ctypes.c_void_p),
        ("inherit", ctypes.c_int),
    ]


class _AclSize(ctypes.Structure):
    """Win32的`ACL_SIZE_INFORMATION`。"""

    # `count`：ACL中的ACE个数；`used`：已用字节数；`free`：剩余字节数。
    _fields_ = [("count", ctypes.c_uint32), ("used", ctypes.c_uint32), ("free", ctypes.c_uint32)]


class _AllowedAce(ctypes.Structure):
    """Win32的`ACCESS_ALLOWED_ACE`；`sid`只标出SID的起始位置，SID本身变长。"""

    # `kind`：ACE类型（0 为`ACCESS_ALLOWED_ACE_TYPE`）；`flags`：继承标志；`size`：整条ACE
    # 的字节数；`mask`：访问掩码；`sid`：SID的首个 4 字节，只用来取得SID在ACE中的偏移。
    _fields_ = [
        ("kind", ctypes.c_ubyte),
        ("flags", ctypes.c_ubyte),
        ("size", ctypes.c_uint16),
        ("mask", ctypes.c_uint32),
        ("sid", ctypes.c_uint32),
    ]


def _configure(api: Any, kernel: Any) -> None:
    """声明所用advapi32与kernel32函数的参数与返回类型；不声明时ctypes按int处理，会截断句柄与指针。

    Args:
        api: 已加载的advapi32库对象，原地修改函数签名。
        kernel: 已加载的kernel32库对象，原地修改函数签名。
    """
    # `p`是指针，`u`是`DWORD`，`b`是`BOOL`。
    p, u, b = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    signatures = {
        "OpenProcessToken": ([p, u, ctypes.POINTER(p)], b),
        "GetTokenInformation": ([p, b, p, u, ctypes.POINTER(u)], b),
        "ConvertSidToStringSidW": ([p, ctypes.POINTER(p)], b),
        "ConvertStringSecurityDescriptorToSecurityDescriptorW": (
            [ctypes.c_wchar_p, u, ctypes.POINTER(p), ctypes.POINTER(u)],
            b,
        ),
        "GetSecurityInfo": (
            [p, b, u, ctypes.POINTER(p), p, ctypes.POINTER(p), p, ctypes.POINTER(p)],
            u,
        ),
        "GetSecurityDescriptorControl": (
            [p, ctypes.POINTER(ctypes.c_uint16), ctypes.POINTER(u)],
            b,
        ),
        "GetAclInformation": ([p, p, u, b], b),
        "GetAce": ([p, u, ctypes.POINTER(p)], b),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(api, name)
        function.argtypes, function.restype = arguments, result
    kernel.GetCurrentProcess.argtypes, kernel.GetCurrentProcess.restype = [], p
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [p], b
    kernel.LocalFree.argtypes, kernel.LocalFree.restype = [p], p


class PrivateWindowsSecurity:
    """Windows私有对象（密钥文件）的安全描述符：创建时只授予当前用户与SYSTEM，验证时只读核对。

    由产品配置的会话密钥等需要私有文件的组件创建；持有一份短期的安全描述符，用完须`close`。
    防的是同一台机器上的其他用户（或继承了宽松父目录ACL的访问）读取密钥：受保护（protected）的DACL
    不继承父目录的ACE，只有两条显式ACE；验证时要求ACE恰好是这两条，任何多出的授权都拒绝。

    Attributes:
        api: 已声明签名的advapi32。
        kernel: 已声明签名的kernel32。
        descriptor: 本对象分配的安全描述符指针；`close`之后值为`None`。
        sid: 当前进程用户的SID字符串（`S-1-…`）。
        attributes: 指向`descriptor`的`SECURITY_ATTRIBUTES`，交给创建对象的调用。
    """

    def __init__(self, api: Any, kernel: Any, *, error: Callable[[], KernelError]) -> None:
        """读取当前进程用户的SID，并构造只授予该用户与SYSTEM的私有安全描述符。

        构造出的`attributes`可以直接传给创建对象的Win32调用；用完须`close`释放描述符。

        Args:
            api: 已加载的advapi32。
            kernel: 已加载的kernel32。
            error: 任何一步失败时用来构造错误的工厂；错误里不带SID或路径。

        Raises:
            KernelError: `error()`构造的错误，读取SID或转换SDDL失败。
        """
        self.api, self.kernel, self._error = api, kernel, error
        self.descriptor = ctypes.c_void_p()
        _configure(api, kernel)
        self.sid = self._current_sid()
        if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            self._sddl(),
            1,
            ctypes.byref(self.descriptor),
            None,
        ):
            raise self._error()
        self.attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), self.descriptor, 0)

    def _sid_text(self, sid: int | ctypes.c_void_p) -> str:
        """把SID转成字符串形式（S-1-…）。

        Args:
            sid: 指向二进制SID的指针（整数地址或`c_void_p`）。

        Returns:
            SID字符串；系统分配的缓冲区在返回前释放。

        Raises:
            KernelError: `error()`构造的错误，转换失败。
        """
        result = ctypes.c_void_p()
        if not self.api.ConvertSidToStringSidW(sid, ctypes.byref(result)):
            raise self._error()
        try:
            if result.value is None:
                raise self._error()
            return ctypes.wstring_at(result.value)
        finally:
            self.kernel.LocalFree(result)

    def _current_sid(self) -> str:
        """返回当前进程用户的SID字符串（Token信息类`TokenUser`）。

        Returns:
            SID字符串。

        Raises:
            KernelError: `error()`构造的错误。
        """
        return self._token_sid(1)

    def _token_sid(self, information_class: int) -> str:
        """读取当前进程Token里的一个SID：信息类1是用户（TokenUser），4是默认Owner（TokenOwner）。

        流程：以`TOKEN_QUERY`（0x8）打开进程Token；先查询所需缓冲区大小（必须在 1 到
        65536 字节之间），再读取信息；结构的第一个字段是SID指针，转成字符串后关闭Token句柄。

        Args:
            information_class: Token信息类，1 或 4。

        Returns:
            SID字符串。

        Raises:
            KernelError: `error()`构造的错误，任一步失败或大小异常。
        """
        token = ctypes.c_void_p()
        if not self.api.OpenProcessToken(self.kernel.GetCurrentProcess(), 0x8, ctypes.byref(token)):
            raise self._error()
        try:
            size = ctypes.c_uint32()
            self.api.GetTokenInformation(token, information_class, None, 0, ctypes.byref(size))
            if not 1 <= size.value <= 65536:
                raise self._error()
            buffer = ctypes.create_string_buffer(size.value)
            if not self.api.GetTokenInformation(
                token, information_class, buffer, size.value, ctypes.byref(size)
            ):
                raise self._error()
            sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p)).contents
            return self._sid_text(sid)
        finally:
            self.kernel.CloseHandle(token)

    def _sddl(self) -> str:
        """返回新建对象所用的SDDL：Owner是当前用户，受保护的DACL只授予当前用户与SYSTEM完全控制、
        不继承。

        Returns:
            `O:<用户SID>D:P(A;;FA;;;<用户SID>)(A;;FA;;;SY)`：`P`表示DACL受保护
            （不继承父目录的ACE），`FA`是完全控制，`SY`是LocalSystem。
        """
        return f"O:{self.sid}D:P(A;;FA;;;{self.sid})(A;;FA;;;SY)"

    def verify(self, handle: int) -> None:
        """核对密钥对象的安全设置：Owner是当前用户，DACL受保护，恰有两条不继承的完全控制ACE。

        Args:
            handle: 已打开的对象句柄（需要`READ_CONTROL`权限）。

        Raises:
            KernelError: `error()`构造的错误，任何一项不符。
        """
        _verify_private(self, handle, owners={self.sid}, forms={(True, 0)})

    def close(self) -> None:
        """释放安全描述符；可重复调用。"""
        if self.descriptor.value:
            self.kernel.LocalFree(self.descriptor)
            self.descriptor.value = None


class PrivateStateSecurity(PrivateWindowsSecurity):
    """非密钥状态（状态目录及其中的文件）的安全描述符：只有当前用户与SYSTEM可访问。

    受管目录由本对象显式创建，ACE向子对象继承；目录下新建的文件沿用私有ACL。文件的Owner允许是Token
    的默认Owner（以管理员身份运行时是Administrators组，`S-1-5-32-544`），因为新建文件的Owner由
    Token决定；但ACE仍只能授予当前用户与SYSTEM，不接受授予Administrators的ACE。

    Attributes:
        default_owner: Token的默认Owner SID，必须是当前用户或Administrators组。
    """

    def __init__(self, api: Any, kernel: Any) -> None:
        """在基类之外另读取Token的默认Owner；它必须是当前用户或Administrators组，否则拒绝。

        Args:
            api: 已加载的advapi32。
            kernel: 已加载的kernel32。

        Raises:
            KernelError: `private_state_invalid`，读取失败或默认Owner不被接受；此时描述符已释放。
        """
        super().__init__(api, kernel, error=private_state_error)
        try:
            self.default_owner = self._token_sid(4)
            if self.default_owner not in {self.sid, "S-1-5-32-544"}:
                raise self._error()
        except BaseException:
            self.close()
            raise

    def _sddl(self) -> str:
        """返回状态目录所用的SDDL：与基类相同，但两条ACE向子对象与子容器继承（`OICI`）。

        Returns:
            `O:<用户SID>D:P(A;OICI;FA;;;<用户SID>)(A;OICI;FA;;;SY)`。
        """
        return f"O:{self.sid}D:P(A;OICI;FA;;;{self.sid})(A;OICI;FA;;;SY)"

    def verify(self, handle: int) -> None:
        """核对状态对象：允许精确的私有显式形态或继承形态；不接受Administrators授权ACE或未知Owner。

        接受的（DACL是否受保护，ACE继承标志）组合：（是，0）显式不继承；（是，3）本模块创建、
        向下继承的目录；（否，16）从私有父目录继承来的文件ACE；（否，19）
        从私有父目录继承来的子目录ACE。

        Args:
            handle: 已打开的对象句柄。

        Raises:
            KernelError: `private_state_invalid`，任何一项不符。
        """
        _verify_private(
            self,
            handle,
            owners={self.sid, self.default_owner},
            forms={(True, 0), (True, 3), (False, 16), (False, 19)},
        )

    def verify_root(self, handle: int, *, inheritable: bool = False) -> None:
        """核对状态根目录：Owner必须是当前用户且DACL受保护；运行根还必须向子对象继承私有ACL。

        Args:
            handle: 已打开的根目录句柄。
            inheritable: 为真时只接受向下继承的形态（标志 3）；为假时也接受不继承的显式形态
                （标志 0）。

        Raises:
            KernelError: `private_state_invalid`，任何一项不符。
        """
        forms = {(True, 3)} if inheritable else {(True, 0), (True, 3)}
        _verify_private(self, handle, owners={self.sid}, forms=forms)


def private_state_error() -> KernelError:
    """构造私有状态校验失败的固定错误；不暴露Owner、SID、ACL或实际状态地址。

    Returns:
        `KernelError("private_state_invalid", ...)`。
    """
    return KernelError("private_state_invalid", "Windows私有状态权限或身份无效")


def _verify_private(
    security: PrivateWindowsSecurity,
    handle: int,
    *,
    owners: set[str],
    forms: set[tuple[bool, int]],
) -> None:
    """核对句柄所指对象的Owner在`owners`之内、带有DACL，并按`forms`核对其中的ACE。

    只读取，不修改对象的安全设置；任何不符都按`security`的固定错误失败。

    流程：
    1. 以`GetSecurityInfo`读取Owner与DACL（对象类型 1 为文件，信息位 5 为Owner加DACL）；
    2. Owner的SID必须在`owners`之内，且DACL存在（没有DACL的对象对所有人开放）；
    3. 读取描述符控制位，`SE_DACL_PROTECTED`（0x1000）表示DACL受保护；
    4. 交给`_verify_aces`核对ACE；无论结果如何都释放系统分配的描述符。

    Args:
        security: 提供API、当前用户SID与错误工厂的对象。
        handle: 已打开的对象句柄。
        owners: 接受的Owner SID集合。
        forms: 接受的（DACL是否受保护，ACE继承标志）组合。

    Raises:
        KernelError: `security`的固定错误。
    """
    owner, acl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    api = security.api
    if api.GetSecurityInfo(
        handle, 1, 5, ctypes.byref(owner), None, ctypes.byref(acl), None, ctypes.byref(descriptor)
    ):
        raise security._error()
    try:
        if security._sid_text(owner) not in owners or not acl:
            raise security._error()
        control, revision = ctypes.c_uint16(), ctypes.c_uint32()
        if not api.GetSecurityDescriptorControl(
            descriptor, ctypes.byref(control), ctypes.byref(revision)
        ):
            raise security._error()
        protected = bool(control.value & 0x1000)
        _verify_aces(security, acl, protected=protected, forms=forms)
    finally:
        security.kernel.LocalFree(descriptor)


def _verify_aces(
    security: PrivateWindowsSecurity,
    acl: ctypes.c_void_p,
    *,
    protected: bool,
    forms: set[tuple[bool, int]],
) -> None:
    """DACL必须恰好是两条完全控制的允许ACE，分别授予当前用户与SYSTEM。

    两条ACE的继承标志必须相同，且（DACL是否受保护，继承标志）这一组合在`forms`之内。每条ACE
    的类型必须是允许（0），访问掩码必须是`FILE_ALL_ACCESS`（0x1F01FF），大小至少 12 字节；SID
    集合必须恰好是当前用户与`S-1-5-18`（SYSTEM）。多一条或少一条ACE、任何拒绝或审计ACE都会被拒绝。

    Args:
        security: 提供API、当前用户SID与错误工厂的对象。
        acl: DACL指针。
        protected: DACL是否受保护。
        forms: 接受的（DACL是否受保护，ACE继承标志）组合。

    Raises:
        KernelError: `security`的固定错误。
    """
    info, api = _AclSize(), security.api
    if not api.GetAclInformation(acl, ctypes.byref(info), ctypes.sizeof(info), 2):
        raise security._error()
    # 恰好两条ACE，多出的任何授权都拒绝。
    if info.count != 2:
        raise security._error()
    # 两条ACE授予的SID与各自的继承标志，循环后核对。
    identities, flags = set(), set()
    for index in range(info.count):
        pointer = ctypes.c_void_p()
        if not api.GetAce(acl, index, ctypes.byref(pointer)):
            raise security._error()
        ace = ctypes.cast(pointer, ctypes.POINTER(_AllowedAce)).contents
        if (
            ace.kind != 0
            or (protected, ace.flags) not in forms
            or ace.mask != 0x1F01FF
            or ace.size < 12
        ):
            raise security._error()
        identities.add(security._sid_text(ctypes.addressof(ace) + _AllowedAce.sid.offset))
        flags.add(ace.flags)
    # SID恰好是当前用户与SYSTEM，两条ACE的继承标志相同。
    if identities != {security.sid, "S-1-5-18"} or len(flags) != 1:
        raise security._error()
