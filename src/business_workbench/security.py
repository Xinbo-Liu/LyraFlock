"""工作台 HTTPS 来源、服务端会话、管理能力、CSRF 及账户操作的 HTTP 边界。"""

from __future__ import annotations

import logging
import secrets
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response
from pydantic import Field, SecretStr
from starlette.responses import JSONResponse

from app.schemas.common import StrictSchema
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import (
    CSRF_HEADER,
    SESSION_COOKIE,
    SESSION_MAX_SECONDS,
    AccountError,
    AccountService,
    AccountSession,
)
from business_workbench.management_contracts import (
    KnowledgeManagementError,
    ManagementCapability,
    management_capabilities,
)
from business_workbench.transport import (
    BUSINESS_WORKBENCH_ACCOUNT_PATH,
    BUSINESS_WORKBENCH_ASSETS_PATH,
    BUSINESS_WORKBENCH_UI_PATH,
)


class LoginRequest(StrictSchema):
    """接收独立工作台凭据，密码字段不参与对象文本表示。"""

    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1, max_length=256)


class PasswordChangeRequest(StrictSchema):
    """修改密码必须同时提供当前密码及符合要求的新密码。"""

    old_password: SecretStr = Field(min_length=1, max_length=256)
    new_password: SecretStr = Field(min_length=15, max_length=256)


class SessionView(StrictSchema):
    """返回账户与会话截止，Cookie 凭据仅由浏览器保存。"""

    username: str
    account_ref: str
    organization_context_ref: str
    department_ref: str
    role: AccountRole
    authorization_revision: int
    capabilities: tuple[ManagementCapability, ...]
    csrf_header: str
    csrf_token: str
    expires_at: float
    idle_expires_at: float


def session_view(session: AccountSession) -> SessionView:
    """提取页面所需的会话信息，不暴露内部账户或授权空间记录。"""
    return SessionView(
        username=session.username,
        account_ref=session.account_ref,
        organization_context_ref=session.organization_context_ref,
        department_ref=session.department_ref,
        role=session.role,
        authorization_revision=session.authorization_revision,
        capabilities=tuple(sorted(management_capabilities(session.role))),
        csrf_header=CSRF_HEADER,
        csrf_token=session.csrf_token,
        expires_at=session.expires_at,
        idle_expires_at=session.idle_expires_at,
    )


def request_session(request: Request) -> AccountSession:
    """取得中间件本次重新验证的会话，不接受客户端声明身份。"""
    session = getattr(request.state, "workbench_session", None)
    if not isinstance(session, AccountSession):
        raise AccountError("login_required")
    return session


def require_management_capability(request: Request, capability: ManagementCapability) -> None:
    """拒绝成员调用组织治理入口；可进入不代表对任意资料具有操作或读取权限。"""
    actor = request_session(request)
    if capability not in management_capabilities(actor.role):
        raise KnowledgeManagementError("management_capability_denied", 403)


async def authorize_request(request: Request, accounts: AccountService, base_url: str) -> None:
    """核对唯一 Host、来源与当前会话；写请求只接受单个 ASCII CSRF 凭据。"""
    hosts = request.headers.getlist("host")
    origins = request.headers.getlist("origin")
    if len(hosts) != 1 or hosts[0].lower() != urlsplit(base_url).netloc or len(origins) > 1:
        raise AccountError("origin_rejected", 403)
    origin = origins[0] if origins else None
    writing = request.method not in {"GET", "HEAD", "OPTIONS"}
    if (origin is not None and origin != base_url) or writing and origin != base_url:
        raise AccountError("origin_rejected", 403)
    public = request.url.path == BUSINESS_WORKBENCH_UI_PATH or request.url.path.startswith(
        f"{BUSINESS_WORKBENCH_ASSETS_PATH}/"
    )
    login = request.url.path == f"{BUSINESS_WORKBENCH_ACCOUNT_PATH}/login" and request.method == "POST"
    if public or login:
        return
    session = await accounts.store.read_session(token=request.cookies.get(SESSION_COOKIE))
    if writing:
        csrf_values = request.headers.getlist(CSRF_HEADER)
        # 不从重复头中择优；先拒绝非法编码，避免恒时比较把外部输入升级为内部异常。
        if (len(csrf_values) != 1 or not csrf_values[0].isascii()
                or not secrets.compare_digest(csrf_values[0], session.csrf_token)):
            raise AccountError("csrf_rejected", 403)
    request.state.workbench_session = session


def account_error_response(error: AccountError) -> JSONResponse:
    """只返回固定原因及处理方向，不输出原始异常或请求载荷。"""
    return JSONResponse(
        {"reason": error.reason, "next_action": "retry_later" if error.status == 429 else "sign_in"},
        status_code=error.status,
        headers={"Retry-After": "60"} if error.status == 429 else None,
    )


def register_account_routes(app: FastAPI, accounts: AccountService) -> None:
    """登记登录、退出、活动续期、改密与全部会话撤销，不提供网页初始化。"""

    @app.exception_handler(AccountError)
    async def handle_account_error(_request: Request, error: AccountError) -> JSONResponse:
        """以同一固定失败格式处理账户用例拒绝。"""
        return account_error_response(error)

    @app.post(f"{BUSINESS_WORKBENCH_ACCOUNT_PATH}/login", response_model=SessionView,
              operation_id="businessWorkbenchLogin")
    async def login(payload: LoginRequest, response: Response) -> SessionView:
        """验证账号后签发全新随机会话，不复用请求中的旧 Cookie。"""
        try:
            token, session = await accounts.login(payload.username, payload.password.get_secret_value())
        except AccountError as error:
            logging.getLogger(__name__).info("workbench_login_denied reason=%s", error.reason)
            raise
        logging.getLogger(__name__).info("workbench_login account_ref=%s", session.account_ref)
        response.set_cookie(
            SESSION_COOKIE, token, max_age=SESSION_MAX_SECONDS, secure=True, httponly=True, samesite="strict", path="/"
        )
        return session_view(session)

    @app.get(f"{BUSINESS_WORKBENCH_ACCOUNT_PATH}/session", response_model=SessionView,
             operation_id="businessWorkbenchSession")
    async def current_session(request: Request) -> SessionView:
        """读取当前会话及 CSRF，不因被动读取续期。"""
        return session_view(request_session(request))

    @app.post(f"{BUSINESS_WORKBENCH_ACCOUNT_PATH}/activity", response_model=SessionView,
              operation_id="businessWorkbenchActivity")
    async def activity(request: Request) -> SessionView:
        """记录实际用户活动；页面后台轮询不得调用本入口。"""
        session = await accounts.store.read_session(ref=request_session(request).session_ref, touch=True)
        return session_view(session)

    @app.post(f"{BUSINESS_WORKBENCH_ACCOUNT_PATH}/logout", status_code=204,
              operation_id="businessWorkbenchLogout")
    async def logout(request: Request) -> None:
        """撤销当前服务端会话；响应不改写 Cookie，避免删除已更新的登录凭据。"""
        await accounts.store.revoke(request_session(request).session_ref)
        logging.getLogger(__name__).info("workbench_logout account_ref=%s", request_session(request).account_ref)

    @app.post(f"{BUSINESS_WORKBENCH_ACCOUNT_PATH}/revoke-sessions", status_code=204,
              operation_id="businessWorkbenchRevokeSessions")
    async def revoke_sessions(request: Request) -> None:
        """撤销账户全部服务端会话。"""
        await accounts.store.revoke(request_session(request).session_ref, all_sessions=True)
        logging.getLogger(__name__).info(
            "workbench_sessions_revoked account_ref=%s", request_session(request).account_ref)

    @app.post(f"{BUSINESS_WORKBENCH_ACCOUNT_PATH}/password", status_code=204,
              operation_id="businessWorkbenchChangePassword")
    async def change_password(payload: PasswordChangeRequest, request: Request) -> None:
        """修改密码后所有窗口重新登录。"""
        await accounts.change_password(
            request_session(request), payload.old_password.get_secret_value(), payload.new_password.get_secret_value(),
            trace_id=request.state.trace_id,
        )
        logging.getLogger(__name__).info(
            "workbench_password_changed account_ref=%s", request_session(request).account_ref)
