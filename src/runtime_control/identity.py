"""核对既有宿主账号的名称和数值身份，账号安装与业务配置由调用方管理。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pwd


class RuntimeAccountError(RuntimeError):
    """既有账号与受管运行身份冲突，调用方转换为对应业务错误。"""


@dataclass(frozen=True, slots=True)
class AccountIdentity:
    """调用方声明的受管账号身份，组号仍由主机账号记录提供。"""

    name: str
    uid: int
    home: str
    shell: str


def validate_account_identity(account: pwd.struct_passwd, expected: AccountIdentity) -> None:
    """检查账号的固定身份和有效主组，避免复用已被其他进程占用的 UID。"""
    if ((account.pw_name, account.pw_uid, account.pw_dir, account.pw_shell)
            != (expected.name, expected.uid, expected.home, expected.shell) or account.pw_gid <= 0):
        raise RuntimeAccountError("runtime_account_identity_conflict")


def preflight_account_identity(expected: AccountIdentity) -> None:
    """双向检查名称与 UID；首次安装允许二者同时尚未被占用。"""
    import pwd

    try:
        account = pwd.getpwnam(expected.name)
    except KeyError:
        try:
            pwd.getpwuid(expected.uid)
        except KeyError:
            return
        raise RuntimeAccountError("runtime_account_identity_conflict") from None
    validate_account_identity(account, expected)
    try:
        uid_owner = pwd.getpwuid(expected.uid)
    except KeyError as error:
        raise RuntimeAccountError("runtime_account_identity_conflict") from error
    if uid_owner.pw_name != expected.name or uid_owner.pw_uid != expected.uid:
        raise RuntimeAccountError("runtime_account_identity_conflict")
