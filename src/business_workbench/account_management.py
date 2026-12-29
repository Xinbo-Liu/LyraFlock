"""平台管理员账号管理入口；当前服务端会话决定身份，知识核心执行角色对应的资料权限。"""

from __future__ import annotations

from typing import Literal

from fastapi import FastAPI, Query, Request
from pydantic import Field, SecretStr

from app.schemas.common import StrictSchema
from app.schemas.common import WireSafeRef as SafeRef
from business_workbench.account_audit import AccountAuditEntry
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountError, AccountIdentity, AccountService, AccountSession
from business_workbench.security import request_session
from business_workbench.transport import BUSINESS_WORKBENCH_ACCOUNT_PATH


class AccountView(StrictSchema):
    """管理所需身份属性与并发修订；不暴露密码散列或会话授权分区。"""

    account_ref: str
    username: str
    organization_context_ref: str
    department_ref: str
    role: AccountRole
    enabled: bool
    authorization_revision: int

    @classmethod
    def from_identity(cls, value: AccountIdentity) -> AccountView:
        """显式投影允许管理页面读取的字段。"""
        return cls(account_ref=value.account_ref, username=value.username,
                   organization_context_ref=value.organization_context_ref, department_ref=value.department_ref,
                   role=value.role, enabled=value.enabled, authorization_revision=value.authorization_revision)


class AccountPage(StrictSchema):
    """最多五十个账号的身份投影及下一页游标。"""

    items: list[AccountView] = Field(max_length=50)
    next_after_ref: str | None


class AccountCreateRequest(StrictSchema):
    """管理员明确提供组织、部门和角色；密码不参与文本表示。"""

    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=15, max_length=256)
    organization_context_ref: SafeRef
    department_ref: SafeRef
    role: AccountRole


class AccountIdentityRequest(StrictSchema):
    """按所见授权修订调整身份或启停，防止覆盖其他管理员刚完成的变更。"""

    organization_context_ref: SafeRef
    department_ref: SafeRef
    role: AccountRole
    enabled: bool
    expected_authorization_revision: int = Field(ge=1)


class AccountPasswordRequest(StrictSchema):
    """重置目标账号凭据，不改变其业务权限。"""

    password: SecretStr = Field(min_length=15, max_length=256)


class SharingTarget(StrictSchema):
    """目标组织公开的分享对象名称与稳定引用。"""

    ref: SafeRef
    label: str


class SharingTargetPage(StrictSchema):
    """获准组织成员或部门的有界目录页，仅供选择显式分享目标。"""

    items: list[SharingTarget] = Field(max_length=50)
    next_after_ref: SafeRef | None


def register_account_management_routes(app: FastAPI, accounts: AccountService) -> None:
    """注册账号管理与组织分享目录；HTTP 入口先核角色，管理写入在事务内重验会话。"""
    path = BUSINESS_WORKBENCH_ACCOUNT_PATH + "/accounts"

    @app.get(BUSINESS_WORKBENCH_ACCOUNT_PATH + "/directory", response_model=SharingTargetPage,
             operation_id="businessWorkbenchSharingDirectory")
    async def directory(
        request: Request, kind: Literal["user", "department"], after_ref: SafeRef | None = None,
        organization_context_ref: SafeRef | None = None,
    ) -> SharingTargetPage:
        rows = await accounts.store.sharing_directory(
            request_session(request),
            kind,
            after_ref=after_ref,
            organization_context_ref=organization_context_ref,
        )
        return SharingTargetPage(items=[SharingTarget(ref=ref,label=label) for ref,label in rows[:50]],
                                 next_after_ref=rows[49][0] if len(rows)>50 else None)

    def administrator(request: Request) -> AccountSession:
        """仅以中间件核对的当前会话确定管理身份。"""
        session = request_session(request)
        if session.role is not AccountRole.PLATFORM_ADMIN:
            raise AccountError("account_management_forbidden", 403)
        return session

    @app.get(path, response_model=AccountPage, operation_id="businessWorkbenchAccounts")
    async def page(request: Request, after_ref: str | None = Query(default=None, max_length=64)) -> AccountPage:
        """按稳定账号引用分页读取身份属性，仅平台管理员可访问。"""
        rows = await accounts.store.list_accounts(administrator(request), after_ref=after_ref)
        return AccountPage(items=[AccountView.from_identity(row) for row in rows[:50]],
                           next_after_ref=rows[49].account_ref if len(rows) > 50 else None)

    @app.get(path + "/audit", response_model=list[AccountAuditEntry], operation_id="businessWorkbenchAccountAudit")
    async def history(request: Request, trace_id: str | None = Query(default=None, max_length=256),
                      account_ref: SafeRef | None = None) -> list[AccountAuditEntry]:
        """按反馈号或目标账号查阅最近七天的已提交变更，每次最多返回最新 100 条。"""
        return await accounts.store.management_history(
            administrator(request), trace_id=trace_id, account_ref=account_ref
        )

    @app.post(path, response_model=AccountView, status_code=201, operation_id="businessWorkbenchAccountCreate")
    async def create(request: Request, body: AccountCreateRequest) -> AccountView:
        """新增账号，初始密码只通过本次受保护请求传入。"""
        result = await accounts.create_account(
            administrator(request), username=body.username, password=body.password.get_secret_value(),
            organization_context_ref=body.organization_context_ref, department_ref=body.department_ref, role=body.role,
            trace_id=request.state.trace_id,
        )
        return AccountView.from_identity(result)

    @app.put(path + "/{account_ref}", response_model=AccountView, operation_id="businessWorkbenchAccountUpdate")
    async def update(request: Request, account_ref: SafeRef, body: AccountIdentityRequest) -> AccountView:
        """调整身份并使目标账号重新认证；最后一个有效平台管理员受事务保护。"""
        result = await accounts.store.update_identity(
            administrator(request),
            account_ref=account_ref,
            trace_id=request.state.trace_id,
            **body.model_dump(),
        )
        return AccountView.from_identity(result)

    @app.post(path + "/{account_ref}/password", status_code=204, operation_id="businessWorkbenchAccountResetPassword")
    async def reset_password(request: Request, account_ref: SafeRef, body: AccountPasswordRequest) -> None:
        """重置指定账号密码并撤销其全部会话。"""
        await accounts.reset_password(administrator(request), account_ref=account_ref,
                                      password=body.password.get_secret_value(), trace_id=request.state.trace_id)
