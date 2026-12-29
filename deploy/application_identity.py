"""解析安装输入指定的应用身份，供知识资料 ACL 和模型投影共用。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from agent_contracts.deployment.runtime_layout import HOST_NOLOGIN_SHELL_PATH, RUNTIME_GID, RUNTIME_UID
from runtime_control.identity import AccountIdentity, RuntimeAccountError, preflight_account_identity


@dataclass(frozen=True, slots=True)
class ApplicationAccountPlan:
    """首次组合安装的数值身份；只读预检可以使用，持久安装仍要求真实账号。"""

    name: str
    uid: int
    gid: int

    @classmethod
    def from_object(cls, value: object) -> ApplicationAccountPlan:
        """只接受工作台资源声明导出的精确名称、UID/GID，不接受任意子进程身份配置。"""
        if not isinstance(value, dict) or set(value) != {"name", "uid", "gid"}:
            raise RuntimeAccountError("runtime_account_identity_conflict")
        validate_application_account_name(value["name"])
        if value["name"] is None or any(
            type(value[key]) is not int or not 1000 <= value[key] <= 2147483647 for key in ("uid", "gid")
        ):
            raise RuntimeAccountError("runtime_account_identity_conflict")
        return cls(value["name"], value["uid"], value["gid"])

    def preflight(self) -> tuple[int, int]:
        """名称和数值必须同时空闲或完整一致；缺失账号不借用现有同号用户或主组。"""
        import grp
        import pwd

        # 直接构造对象也必须经过相同字段合同。
        self.from_object({"name": self.name, "uid": self.uid, "gid": self.gid})
        preflight_account_identity(AccountIdentity(self.name, self.uid, "/nonexistent", str(HOST_NOLOGIN_SHELL_PATH)))
        try:
            group = grp.getgrnam(self.name)
        except KeyError:
            try:
                grp.getgrgid(self.gid)
            except KeyError:
                group = None
            else:
                raise RuntimeAccountError("runtime_account_identity_conflict") from None
        else:
            try:
                owner = grp.getgrgid(self.gid)
            except KeyError as error:
                raise RuntimeAccountError("runtime_account_identity_conflict") from error
            if group is None or group.gr_gid != self.gid or owner.gr_name != self.name or owner.gr_gid != self.gid:
                raise RuntimeAccountError("runtime_account_identity_conflict")
        try:
            account = pwd.getpwnam(self.name)
        except KeyError:
            return self.uid, self.gid
        if account.pw_gid != self.gid or group is None:
            raise RuntimeAccountError("runtime_account_identity_conflict")
        return self.uid, self.gid


def preflight_application_identity(
    account: str | None, plan: ApplicationAccountPlan | None = None,
) -> tuple[int, int]:
    """组合只读预检使用已绑定的计划身份，其他入口仍要求实际账号已经存在。"""
    if plan is None:
        return application_identity(account)
    if plan.name != account:
        raise RuntimeAccountError("runtime_account_identity_conflict")
    return plan.preflight()


def validate_application_account_name(account: object) -> None:
    """容器身份显式为空；原生身份只能是一个受管 POSIX 账号名。"""
    if account is not None and (not isinstance(account, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,31}", account)):
        raise RuntimeAccountError("runtime_account_identity_conflict")


def application_identity(account: str | None) -> tuple[int, int]:
    """原生账号由应用安装方创建并核验；知识安装方不占用另一个固定 UID。"""
    validate_application_account_name(account)
    if account is None:
        return RUNTIME_UID, RUNTIME_GID
    import pwd

    try:
        native = pwd.getpwnam(account)
    except KeyError as error:
        raise RuntimeAccountError("runtime_account_identity_conflict") from error
    if native.pw_uid < 1000:
        raise RuntimeAccountError("runtime_account_identity_conflict")
    preflight_account_identity(AccountIdentity(account, native.pw_uid, "/nonexistent", str(HOST_NOLOGIN_SHELL_PATH)))
    return native.pw_uid, native.pw_gid
