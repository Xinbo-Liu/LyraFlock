"""上传提交与已受理重放均核对当前空间；端口替身覆盖 HTTP 决策，不模拟 PostgreSQL 受理。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, Request
from starlette.responses import JSONResponse
from starlette.types import Message, Scope

from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountError, AccountSession, AccountStore
from business_workbench.management_contracts import (
    KnowledgeManagementError,
    KnowledgeManagementPort,
)
from business_workbench.management_identity import management_access_context
from business_workbench.transport import BUSINESS_WORKBENCH_KNOWLEDGE_PATH
from business_workbench.upload_contracts import UploadRequest, UploadView
from business_workbench.upload_files import (
    UploadError,
)
from business_workbench.upload_handoff import ImportPreparationPort
from business_workbench.upload_routes import register_upload_routes
from business_workbench.uploads import (
    UploadStore,
)
from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1
from tests.workbench_catalog_test_support import catalog_page, space_page

pytestmark = pytest.mark.security


@dataclass
class _Boundary:
    """保存明确的外部端口与可信会话；真实路由及 Schema 不替换为测试实现。"""

    app: FastAPI
    store: Mock
    management: Mock
    preparation: Mock
    identity: AsyncMock
    session: AccountSession
    view: UploadView

    @property
    def path(self) -> str:
        """使用生产管理命名空间，路径参数取既有上传而非外部空间输入。"""
        return f"{BUSINESS_WORKBENCH_KNOWLEDGE_PATH}/uploads/{self.view.upload_ref}/submit"


def _boundary(*, management_available: bool = True, storage_available: bool = True) -> _Boundary:
    """仅替代存储、目录与交接端口；不启动应用主服务、root 程序或真实知识处理器。"""
    view = UploadView(
        upload_ref="01a07ab7-4ae4-799a-bec1-000000000811",
        operation_ref="01a07ab7-4ae4-799a-bec1-000000000812",
        space_ref="01a07ab7-4ae4-799a-bec1-000000000813",
        filename="内部资料.pdf", size_bytes=128, state="accepted", content_digest="sha256:" + "a" * 64,
        expires_at="2026-09-17T00:00:00.000000Z", revision=4, expected_access_revision="7", failure_code=None,
    )
    session = AccountSession(
        'verified-session',
        'upload-owner',
        'admin',
        'authority',
        1,
        1,
        'org-one',
        'fixture-dept',
        AccountRole.PLATFORM_ADMIN,
        'csrf',
        1000,
        900,
    )
    store = Mock(spec=UploadStore)
    store.read.return_value = view
    management = Mock(spec=KnowledgeManagementPort)
    management.page.return_value = space_page(view.space_ref)
    preparation = Mock(spec=ImportPreparationPort)
    app = FastAPI()

    async def identity(request: Request) -> None:
        """该测试从可信会话边界开始；登录、Cookie 与 CSRF 不是此用例的验收范围。"""
        request.state.workbench_session = session

    revalidate = AsyncMock(side_effect=identity)

    @app.exception_handler(KnowledgeManagementError)
    async def knowledge_error(_request: Request, error: KnowledgeManagementError) -> JSONResponse:
        """异常传输仅保留固定原因和状态，避免其他管理路由成为本决策测试的依赖。"""
        return JSONResponse({"reason": error.reason}, status_code=error.status)

    @app.exception_handler(AccountError)
    async def account_error(_request: Request, error: AccountError) -> JSONResponse:
        """账户拒绝不被改写为上传已受理，也不进入知识读取。"""
        return JSONResponse({"reason": error.reason}, status_code=error.status)

    register_upload_routes(
        app, store=store if storage_available else None, accounts=Mock(spec=AccountStore),
        management=management if management_available else None, preparation=preparation,
         revalidate_session=revalidate,
    )
    return _Boundary(app, store, management, preparation, revalidate, session, view)


async def _post(app: FastAPI, path: str) -> tuple[int, bytes]:
    """通过真实 ASGI 请求入口执行路由、响应验证与异常响应，不依赖测试客户端附加包。"""
    statuses: list[int] = []
    parts: list[bytes] = []
    scope: Scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "https", "path": path, "raw_path": path.encode("ascii"), "root_path": "",
        "query_string": b"", "headers": [], "server": ("workbench.example", 443), "client": ("127.0.0.1", 1234),
    }

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])
        elif message["type"] == "http.response.body":
            parts.append(message.get("body", b""))

    await app(scope, receive, send)
    assert len(statuses) == 1
    return statuses[0], b"".join(parts)


def _assert_no_handoff(boundary: _Boundary) -> None:
    """重放拒绝或成功都不改写已受理资料，不再次构造、准备、受理或唤醒同一操作。"""
    boundary.store.import_request.assert_not_called()
    boundary.store.mark_accepted.assert_not_called()
    boundary.store.confirm_access_revision.assert_not_called()
    boundary.management.status.assert_not_called()
    boundary.management.accept.assert_not_called()
    boundary.management.resume.assert_not_called()
    boundary.preparation.prepare.assert_not_called()


@pytest.mark.parametrize("accepted", [False, True])
def test_upload_handoff_rejects_unsupported_space_use_before_preparation_or_replay(accepted: bool) -> None:
    """上传和已受理重放均核产品用途；合法的中立用途不能被改成平台默认值。"""
    boundary = _boundary()
    view = boundary.view.model_copy(update={"state": "accepted" if accepted else "ready_to_accept"})
    boundary.store.read.return_value = view
    boundary.store.import_request.return_value = (
        UploadRequest(operation_ref=view.operation_ref, expected_access_revision=view.expected_access_revision,
                      filename=view.filename, size_bytes=view.size_bytes),
        Mock(spec=ImmutableImportPackageV1, space_ref=view.space_ref, objects=()),
    )
    boundary.management.page.side_effect = lambda query: catalog_page(query, {
        "items": [{"space_ref": view.space_ref, "use_context": "synthetic_research"}],
    })
    original = view.model_dump_json()
    status, body = asyncio.run(_post(boundary.app, boundary.path))
    assert status == 503
    assert json.loads(body) == {"reason": "knowledge_use_context_unsupported"}
    assert view.model_dump_json() == original
    assert boundary.store.import_request.await_count == (0 if accepted else 1)
    boundary.store.begin_publication.assert_not_awaited()
    boundary.store.mark_accepted.assert_not_awaited()
    boundary.management.status.assert_not_awaited()
    boundary.management.accept.assert_not_awaited()
    boundary.preparation.prepare.assert_not_awaited()


@pytest.mark.parametrize("outcome", ["inaccessible", "uninstalled", "unavailable"])
def test_accepted_replay_requires_current_space_access(outcome: str) -> None:
    """本地 accepted 不能代替当前组织空间的可见性，依赖缺失和未知读取结果均不返回缓存摘要。"""
    boundary = _boundary(management_available=outcome != "uninstalled")
    if outcome == "inaccessible":
        boundary.management.page.return_value = space_page(boundary.view.space_ref, visible=False)
        expected = (404, "knowledge_space_unavailable")
    elif outcome == "uninstalled":
        expected = (409, "knowledge_not_configured")
    else:
        expected = (503, "knowledge_environment_unavailable")
        boundary.management.page.side_effect = KnowledgeManagementError(expected[1], expected[0])
    status, body = asyncio.run(_post(boundary.app, boundary.path))
    assert status == expected[0]
    assert json.loads(body) == {"reason": expected[1]}
    boundary.identity.assert_awaited_once()
    boundary.store.read.assert_called_once_with(boundary.view.upload_ref, boundary.session.account_ref)
    if outcome == "uninstalled":
        boundary.management.page.assert_not_called()
    else:
        boundary.management.page.assert_awaited_once_with(ManagementQueryV1(
            ManagementViewV1.SPACE, boundary.session.organization_context_ref, boundary.view.space_ref,
            limit=1, authority=management_access_context(boundary.session)))
    _assert_no_handoff(boundary)


@pytest.mark.parametrize("audience", ["organization_private", "platform_public"])
def test_authorized_accepted_replay_preserves_original_handoff(audience: str) -> None:
    """已受理重放核对当前空间准入，不重做仅首次接收需要的资料模板或空间受众条件。"""
    boundary = _boundary()
    boundary.management.page.return_value = space_page(boundary.view.space_ref, audience=audience)
    before = boundary.view.model_dump_json()
    status, body = asyncio.run(_post(boundary.app, boundary.path))
    assert status == 202
    assert UploadView.model_validate_json(body) == boundary.view
    assert boundary.view.model_dump_json() == before
    boundary.management.page.assert_awaited_once_with(ManagementQueryV1(
        ManagementViewV1.SPACE, boundary.session.organization_context_ref, boundary.view.space_ref,
        limit=1, authority=management_access_context(boundary.session)))
    _assert_no_handoff(boundary)


def test_each_accepted_replay_rechecks_authority_without_caching_allow() -> None:
    """前一次读取成功不成为后续请求授权；空间从当前组织不可见后拒绝原上传重放。"""
    boundary = _boundary()
    boundary.management.page.side_effect = [
        space_page(boundary.view.space_ref),
        space_page(boundary.view.space_ref, visible=False),
    ]

    async def scenario() -> None:
        assert (await _post(boundary.app, boundary.path))[0] == 202
        status, body = await _post(boundary.app, boundary.path)
        assert status == 404
        assert json.loads(body) == {"reason": "knowledge_space_unavailable"}

    asyncio.run(scenario())
    assert boundary.management.page.await_count == 2
    assert boundary.identity.await_count == 2
    _assert_no_handoff(boundary)


@pytest.mark.parametrize("reason,status", [("upload_not_found", 404), ("upload_expired", 410)])
def test_storage_ownership_and_expiry_rejection_precedes_space_lookup(reason: str, status: int) -> None:
    """存储端口拒绝非本人或到期上传后，不额外探测该资料所属空间。"""
    boundary = _boundary()
    boundary.store.read.side_effect = UploadError(reason)
    response_status, body = asyncio.run(_post(boundary.app, boundary.path))
    assert response_status == status
    assert json.loads(body) == {
        "reason": reason,
        "operation_ref": None,
        "existing_source_ref": None,
        "next_action": "refresh",
    }
    boundary.store.read.assert_called_once_with(boundary.view.upload_ref, boundary.session.account_ref)
    boundary.management.page.assert_not_called()
    _assert_no_handoff(boundary)


def test_session_rejection_never_uses_accepted_marker() -> None:
    """重新验证会话失败仍立即拒绝，不读取本地已受理标记或控制空间。"""
    boundary = _boundary()
    boundary.identity.side_effect = AccountError("login_required")
    status, body = asyncio.run(_post(boundary.app, boundary.path))
    assert status == 401
    assert json.loads(body) == {"reason": "login_required"}
    boundary.store.read.assert_not_called()
    boundary.management.page.assert_not_called()
    _assert_no_handoff(boundary)


def test_absent_upload_store_still_fails_closed() -> None:
    """知识暂存未安装时不创建替代存储、不越过原错误边界。"""
    boundary = _boundary(storage_available=False)
    status, body = asyncio.run(_post(boundary.app, boundary.path))
    assert status == 503
    assert json.loads(body) == {"reason": "knowledge_environment_unavailable"}
    boundary.store.read.assert_not_called()
    boundary.management.page.assert_not_called()
    _assert_no_handoff(boundary)


def test_cancelled_identity_access_read_does_not_return_cached_success() -> None:
    """目录读取取消不是允许访问；原取消传出且没有新的资料交接副作用。"""
    boundary = _boundary()
    boundary.management.page.side_effect = asyncio.CancelledError("authority-read-cancelled")
    with pytest.raises(asyncio.CancelledError, match="authority-read-cancelled"):
        asyncio.run(_post(boundary.app, boundary.path))
    boundary.management.page.assert_awaited_once()
    _assert_no_handoff(boundary)


def test_invalid_upload_reference_is_rejected_by_http_contract() -> None:
    """已有 UUIDv7 路径约束继续先于会话、存储和目录动作生效。"""
    boundary = _boundary()
    status, _ = asyncio.run(_post(
        boundary.app, f"{BUSINESS_WORKBENCH_KNOWLEDGE_PATH}/uploads/not-a-uuid/submit"
    ))
    assert status == 422
    boundary.identity.assert_not_called()
    boundary.store.read.assert_not_called()
    boundary.management.page.assert_not_called()
    _assert_no_handoff(boundary)


@pytest.mark.parametrize("state", ["awaiting_content", "receiving"])
def test_incomplete_upload_keeps_original_content_requirement(state: str) -> None:
    """非已受理分支仍交给存储检查完整内容，不因重放授权补充而提前变成成功或新受理。"""
    boundary = _boundary()
    boundary.store.read.return_value = boundary.view.model_copy(update={"state": state})
    boundary.store.import_request.side_effect = KnowledgeManagementError("upload_content_required", 409)
    status, body = asyncio.run(_post(boundary.app, boundary.path))
    assert status == 409
    assert json.loads(body) == {"reason": "upload_content_required"}
    boundary.store.import_request.assert_called_once_with(boundary.view.upload_ref, boundary.session.account_ref)
    boundary.management.page.assert_not_called()
    boundary.store.mark_accepted.assert_not_called()
    boundary.management.accept.assert_not_called()
    boundary.preparation.prepare.assert_not_called()
