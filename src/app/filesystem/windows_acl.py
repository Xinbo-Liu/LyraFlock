"""Windows 私密文件 DACL 读取与最小权限校验。

该低层模块只在 Windows 读取私密文件时调用原生安全 API，把文件安全描述符转换为 SID 和数值
权限快照；Python 侧只接受已关闭继承、由当前用户或受信任系统主体持有，且没有向其他主体授予任何
Allow 权限的 DACL。每次调用重新查询权限，不缓存裁决、不启动子进程，也不把路径、用户名、SID
或原始错误写入公开异常。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Final

_LOCAL_SYSTEM_SID: Final[str] = "S-1-5-18"
_BUILTIN_ADMINISTRATORS_SID: Final[str] = "S-1-5-32-544"


class WindowsAclValidationError(RuntimeError):
    """表示 Windows 文件 DACL 无法验证或不满足私密文件边界。"""


@dataclass(frozen=True, slots=True)
class WindowsAclRule:
    """单条 Windows DACL 规则的最小稳定投影。

    字段:
        sid（str）表示 trustee 的稳定安全标识符。
        access_type（str）表示 ``Allow`` 或 ``Deny``。
        rights（int）表示 ``FileSystemRights`` 数值掩码。
        inherited（bool）表示规则是否由父目录继承。
    """

    sid: str
    access_type: str
    rights: int
    inherited: bool


@dataclass(frozen=True, slots=True)
class WindowsAclSnapshot:
    """Windows 私密文件安全描述符的脱敏判定快照。

    字段:
        owner_sid（str）表示文件 owner SID。
        current_user_sid（str）表示当前线程有效令牌的用户 SID；无线程令牌时使用进程令牌。
        inheritance_protected（bool）表示 DACL 是否已关闭父目录继承。
        rules（tuple[WindowsAclRule, ...]）表示显式与继承访问规则。
    """

    owner_sid: str
    current_user_sid: str
    inheritance_protected: bool
    rules: tuple[WindowsAclRule, ...]


def validate_windows_private_file_acl(path: Path) -> None:
    """读取并验证 Windows 私密文件 DACL。

    参数:
        path（Path）表示已通过无链接、普通单链接文件检查的密钥路径。

    返回:
        None: DACL 只允许当前用户、LocalSystem 与内置管理员主体且当前用户拥有权限时返回。

    异常:
        WindowsAclValidationError: 原生接口不可用、查询失败、规则异常或 DACL 过宽时抛出。

    安全:
        每次读取实时权限；异常不回显路径、SID、用户名或原生错误信息。
    """

    snapshot = _query_windows_acl(path)
    validate_windows_private_acl_snapshot(snapshot)


def protect_windows_private_file(path: Path) -> None:
    """在写入秘密前收紧新建空文件的 DACL，只授权当前有效用户。

    调用方先以排他创建取得普通文件；本函数不递归改目录权限，也不放宽读取校验。
    """
    from pywintypes import error as PyWinError
    from win32con import GENERIC_ALL
    from win32security import (
        ACL,
        ACL_REVISION,
        DACL_SECURITY_INFORMATION,
        PROTECTED_DACL_SECURITY_INFORMATION,
        SE_FILE_OBJECT,
        ConvertStringSidToSid,
        SetNamedSecurityInfo,
    )

    try:
        current_sid = _query_windows_acl(path).current_user_sid
        permissions = ACL()
        permissions.AddAccessAllowedAce(ACL_REVISION, GENERIC_ALL, ConvertStringSidToSid(current_sid))
        SetNamedSecurityInfo(str(path), SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION, None, None, permissions, None)
        validate_windows_private_file_acl(path)
    except (PyWinError, TypeError, ValueError):
        raise WindowsAclValidationError("无法设置私密文件 Windows ACL") from None


def validate_windows_private_acl_snapshot(snapshot: WindowsAclSnapshot) -> None:
    """校验已经解析的 Windows 私密文件 ACL 快照。

    参数:
        snapshot（WindowsAclSnapshot）表示不含文件内容的 DACL 判定输入。

    返回:
        None: owner、继承与 Allow trustee 均符合最小权限策略时返回。

    异常:
        WindowsAclValidationError: 继承未关闭、owner 非受信任主体、存在额外 Allow trustee，或当前用户
            没有任何显式允许规则时抛出。
    """

    current_sid = snapshot.current_user_sid.strip()
    if not current_sid or not snapshot.owner_sid.strip():
        raise WindowsAclValidationError("备份密钥 Windows ACL 身份信息不完整")
    if not snapshot.inheritance_protected:
        raise WindowsAclValidationError("备份密钥 Windows ACL 必须关闭继承")
    trusted_sids = {current_sid, _LOCAL_SYSTEM_SID, _BUILTIN_ADMINISTRATORS_SID}
    if snapshot.owner_sid not in trusted_sids:
        raise WindowsAclValidationError("备份密钥 Windows ACL owner 不受信任")
    current_user_allowed = False
    for rule in snapshot.rules:
        if rule.access_type.casefold() != "allow" or rule.rights == 0:
            continue
        if rule.sid not in trusted_sids:
            raise WindowsAclValidationError("备份密钥 Windows ACL 向额外主体开放")
        if rule.sid == current_sid:
            current_user_allowed = True
    if not current_user_allowed:
        raise WindowsAclValidationError("备份密钥 Windows ACL 未向当前服务用户授权")


def _query_windows_acl(path: Path) -> WindowsAclSnapshot:
    """通过 Windows 原生安全 API 读取文件 owner、继承状态和完整 DACL。

    参数:
        path（Path）表示已通过文件类型与链接检查、等待读取安全描述符的私密文件路径。

    返回:
        WindowsAclSnapshot: 当前有效身份及本次查询取得的不可变权限快照。

    异常:
        WindowsAclValidationError: 依赖不可用、查询失败、空安全描述符或不支持的 ACE 时抛出。

    安全:
        只有 ERROR_NO_TOKEN 允许查询进程令牌；其他线程令牌错误直接阻断。令牌句柄总是关闭，
        不缓存身份或权限，不启动 shell，不把原生错误附加到公开异常链。
    """

    try:
        from pywintypes import error as PyWinError
        from win32api import CloseHandle, GetCurrentProcess, GetCurrentThread
        from win32con import TOKEN_QUERY
        from win32security import (
            DACL_SECURITY_INFORMATION,
            OWNER_SECURITY_INFORMATION,
            SE_DACL_PROTECTED,
            SE_FILE_OBJECT,
            ConvertSidToStringSid,
            GetNamedSecurityInfo,
            GetTokenInformation,
            OpenProcessToken,
            OpenThreadToken,
            TokenUser,
        )
        from winerror import ERROR_NO_TOKEN
    except ImportError:
        raise WindowsAclValidationError("无法读取备份密钥 Windows ACL") from None
    try:
        try:
            token = OpenThreadToken(GetCurrentThread(), TOKEN_QUERY, True)
        except PyWinError as error:
            if error.winerror != ERROR_NO_TOKEN:
                raise
            token = OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY)
        try:
            current_sid = ConvertSidToStringSid(GetTokenInformation(token, TokenUser)[0])
        finally:
            CloseHandle(token)
        descriptor = GetNamedSecurityInfo(
            str(path),
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
        )
        owner = descriptor.GetSecurityDescriptorOwner()
        dacl = descriptor.GetSecurityDescriptorDacl()
        if owner is None or dacl is None:
            raise ValueError("缺少 owner 或 DACL")
        rules = tuple(_parse_native_acl_rule(dacl.GetAce(index)) for index in range(dacl.GetAceCount()))
        return WindowsAclSnapshot(
            owner_sid=ConvertSidToStringSid(owner),
            current_user_sid=current_sid,
            inheritance_protected=bool(descriptor.GetSecurityDescriptorControl()[0] & SE_DACL_PROTECTED),
            rules=rules,
        )
    except (PyWinError, TypeError, ValueError):
        raise WindowsAclValidationError("无法读取备份密钥 Windows ACL") from None


def _parse_native_acl_rule(raw: object) -> WindowsAclRule:
    """解析文件 DACL 的基本 Allow/Deny ACE，拒绝无法完整理解的规则。

    参数:
        raw（object）表示 PyACL.GetAce 返回的原生规则投影。

    返回:
        WindowsAclRule: 基本访问类型、数值权限、SID 与继承标志的不可变投影。

    异常:
        ValueError: 不支持的对象或回调 ACE、结构错误、无效数值字段时抛出。
        pywintypes.error: 原生 SID 转换失败时抛出，由查询入口统一脱敏。

    安全:
        不忽略未知 ACE；bool 不作为权限掩码或标志整数通过。
    """

    from win32security import ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE, INHERITED_ACE, ConvertSidToStringSid

    if not isinstance(raw, tuple) or len(raw) != 3:
        raise ValueError("ACE 结构非法")
    header, rights, sid = raw
    if (
        not isinstance(header, tuple)
        or len(header) != 2
        or any(type(value) is not int for value in (*header, rights))
        or header[0] not in (ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE)
    ):
        raise ValueError("ACE 类型或字段非法")
    return WindowsAclRule(
        sid=ConvertSidToStringSid(sid),
        access_type="Allow" if header[0] == ACCESS_ALLOWED_ACE_TYPE else "Deny",
        rights=rights,
        inherited=bool(header[1] & INHERITED_ACE),
    )
