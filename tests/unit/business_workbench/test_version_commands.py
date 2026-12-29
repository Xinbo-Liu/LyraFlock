"""通过真实 HTTP 路由与规范解析器验证版本修订编码；不替代数据库的版本状态与授权检查。"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import cast

import httpx2 as httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeScopeV1
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.sources import ActiveSourceSnapshotV1, SourceDirectorySummaryV1, VisibleSourceVersionV1
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountSession
from business_workbench.knowledge import register_knowledge_routes
from business_workbench.management_contracts import (
    KnowledgeManagementError,
    KnowledgeManagementPort,
    ManagementOperationOrigin,
    OperationView,
)
from business_workbench.upload_contracts import new_reference
from knowledge_base.adapters.postgres.contract import PostgresConnectionError, PostgresCredentialError
from knowledge_base.domain.governance.control import (
    AdministrativeCommandRequestV1,
    OperationCommandTypeV1,
    OperationStateV1,
    OperationStatusDetailV1,
    OperationStatusV1,
    parse_canonical_administrative_request_v1,
)
from knowledge_base.domain.governance.management import ManagementQueryV1
from knowledge_base.domain.governance.management_catalog import ManagementCatalogV1
from knowledge_base.domain.query.models import KnowledgeQueryFailure
from knowledge_base.ports.errors import (
    KnowledgeCommandError,
    KnowledgeCommandFailureV1,
    KnowledgeReadError,
    KnowledgeReadFailureV1,
)
from tests.workbench_catalog_test_support import catalog_page, route_identity_access_fixtures


@pytest.mark.parametrize(
    "stage", (
        "missing", "integrity", "unavailable", "rejected", "selected_source_changed", "access_denied",
        "command", "execution",
    )
)
def test_control_failure_http_action_follows_operation_stage(stage: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """读取失败只能刷新；提交未知结果沿原操作查询，明确拒绝保留业务码。"""
    from knowledge_base.ports.errors import (
        KnowledgeCommandError,
        KnowledgeCommandFailureV1,
        KnowledgeReadError,
        KnowledgeReadFailureV1,
    )

    monkeypatch.setattr("business_workbench.diagnostic_events.emit_internal_failure", lambda *_args, **_kwargs: None)
    space, version = new_reference(), new_reference()
    accepted: list[str] = []

    class Control:
        """只替换应用 Port 的失败事实，不替换真实路由或命令解析。"""

        async def page(self, _query: ManagementQueryV1) -> ManagementCatalogV1:
            """独立目录 GET 的失败不扩展为命令提交的前置条件。"""
            if stage in {"missing", "integrity", "unavailable"}:
                raise KnowledgeReadError({
                    "missing": KnowledgeReadFailureV1.NOT_FOUND, "integrity": KnowledgeReadFailureV1.INTEGRITY_FAILED,
                    "unavailable": KnowledgeReadFailureV1.UNAVAILABLE,
                }[stage])
            return catalog_page(_query, {"items": [{"space_ref": space}], "next_after_ref": None})

        async def accept(
            self, command: AdministrativeCommandRequestV1, *, origin: ManagementOperationOrigin,
        ) -> OperationStatusV1:
            """仅提交到该边界后，失败动作才允许查询原操作。"""
            accepted.append(command.operation_ref)
            kind = {
                "rejected": KnowledgeCommandFailureV1.REJECTED,
                "selected_source_changed": KnowledgeCommandFailureV1.REJECTED,
                "access_denied": KnowledgeCommandFailureV1.REJECTED,
                "command": KnowledgeCommandFailureV1.UNAVAILABLE,
                "execution": KnowledgeCommandFailureV1.EXECUTION_FAILED,
            }[stage]
            failure_code = {
                "rejected": "knowledge_version_state_conflict",
                "selected_source_changed": "build_selected_source_changed",
                "access_denied": "management_access_denied",
            }.get(stage)
            raise KnowledgeCommandError(kind, failure_code=failure_code)

    app = FastAPI()

    @app.middleware("http")
    async def authenticated(request: Request, next_handler: Callable[[Request], Awaitable[Response]]) -> Response:
        """注入已有认证事实和 Trace，真实失败处理器仍独立运行。"""
        request.state.trace_id = "trc_1234567890abcdef1234567890abcdef"
        request.state.workbench_session = AccountSession(
            'session',
            'account',
            'admin',
            'authority',
            1,
            1,
            'org',
            'fixture-dept',
            AccountRole.PLATFORM_ADMIN,
            'csrf',
            1,
            1,
        )
        return await next_handler(request)

    # 故障注入替身：仅实现目录读取和命令提交，逐阶段注入应用 Port 的失败合同。
    register_knowledge_routes(
        app, management=cast(KnowledgeManagementPort, Control()), **route_identity_access_fixtures()
    )

    async def scenario() -> None:
        """分别通过实际目录 GET 和命令 POST 核对各自的 HTTP 失败合同。"""
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://workbench.test"
        ) as client:
            if stage in {"missing", "integrity", "unavailable"}:
                response = await client.get("/business-workbench-api/v1/knowledge/catalog/spaces")
            else:
                action = "activate" if stage == "selected_source_changed" else "deactivate"
                payload: dict[str, object] = {
                    "operation_ref": new_reference(),
                    "expected_access_revision": "1",
                    "expected_version_revision": "1",
                }
                if action == "activate":
                    payload["expected_active_knowledge_version_ref"] = None
                response = await client.post(
                    f"/business-workbench-api/v1/knowledge/spaces/{space}/versions/{version}/{action}",
                    json=payload,
                )
            assert response.status_code == {
                "missing": 404, "rejected": 409, "selected_source_changed": 409, "access_denied": 403, "execution": 500,
            }.get(stage, 503)
            assert response.json()["next_action"] == (
                "read_operation" if stage in {"command", "execution"} else "refresh"
            )
            assert bool(accepted) is (stage in {
                "rejected", "selected_source_changed", "access_denied", "command", "execution",
            })
            if stage in {"rejected", "selected_source_changed", "access_denied"}:
                assert response.json()["reason"] == {
                    "rejected": "knowledge_version_state_conflict",
                    "selected_source_changed": "build_selected_source_changed",
                    "access_denied": "management_access_denied",
                }[stage]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error",
    (PostgresConnectionError("private-driver-detail"), PostgresCredentialError("private-secret-detail")),
)
def test_knowledge_port_failure_keeps_trace_and_stage_specific_recovery(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    """读写连接失败保留同 Trace 诊断；写入结果未知时须核对原操作。"""
    captured: list[tuple[str, str, dict[str, object]]] = []

    def record(_error: BaseException, *, trace_id: str, operation_id: str,
               context: dict[str, object]) -> None:
        captured.append((trace_id, operation_id, context))

    monkeypatch.setattr("business_workbench.diagnostic_events.emit_internal_failure", record)

    class UnavailableControl:
        async def page(self, _query: ManagementQueryV1) -> ManagementCatalogV1:
            raise KnowledgeReadError(KnowledgeReadFailureV1.UNAVAILABLE) from error

        async def accept(
            self, _command: AdministrativeCommandRequestV1, *, origin: ManagementOperationOrigin,
        ) -> OperationStatusV1:
            raise KnowledgeCommandError(KnowledgeCommandFailureV1.UNAVAILABLE) from error

    app = FastAPI()

    @app.middleware("http")
    async def authenticated(request: Request, next_handler: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.trace_id = "trc_1234567890abcdef1234567890abcdef"
        request.state.workbench_session = AccountSession(
            'session',
            'actual-account',
            'admin',
            'authority',
            1,
            1,
            'org',
            'fixture-dept',
            AccountRole.PLATFORM_ADMIN,
            'csrf',
            1,
            1,
        )
        return await next_handler(request)

    # 故障注入替身：仅实现本用例所需的目录查询和命令提交。
    register_knowledge_routes(app, management=cast(KnowledgeManagementPort, UnavailableControl()),
                              **route_identity_access_fixtures())

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://workbench.test",
        ) as client:
            response = await client.get("/business-workbench-api/v1/knowledge/catalog/spaces")
            assert response.status_code == 503
            assert response.headers["X-Trace-Id"] == "trc_1234567890abcdef1234567890abcdef"
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == {
                "reason": "knowledge_environment_unavailable", "next_action": "refresh",
            }
            assert "private-driver-detail" not in response.text
            assert "private-secret-detail" not in response.text
            submitted = await client.post(
                "/business-workbench-api/v1/knowledge/spaces", json={"operation_ref": new_reference()},
            )
            assert submitted.status_code == 503
            assert submitted.headers["X-Trace-Id"] == "trc_1234567890abcdef1234567890abcdef"
            assert submitted.headers["Cache-Control"] == "no-store"
            assert submitted.json() == {
                "reason": "knowledge_environment_unavailable", "next_action": "read_operation",
            }
            assert "private-driver-detail" not in submitted.text
            assert "private-secret-detail" not in submitted.text

    asyncio.run(scenario())
    assert captured == [
        ("trc_1234567890abcdef1234567890abcdef", "business_workbench.knowledge", {"failure_stage": stage})
        for stage in ("knowledge_read", "knowledge_command")
    ]


@pytest.mark.parametrize("action", ("activate", "deactivate", "evaluate"))
@pytest.mark.parametrize("revision", ("1", "9007199254740993"))
def test_version_route_preserves_canonical_revision_and_replay(action: str, revision: str) -> None:
    """普通及超过 JSON 安全整数范围的修订均保持十进制字符串；数字输入拒绝，重传身份不变。"""
    space, version = new_reference(), new_reference()
    now = datetime(2026, 9, 21, tzinfo=UTC)
    accepted: list[AdministrativeCommandRequestV1] = []

    class Control:
        """只替代数据库端口，观察真实路由、规范 JSON 与领域解析共同生成的命令。"""

        async def page(self, query: ManagementQueryV1) -> ManagementCatalogV1:
            """返回测试账户所属空间，其他空间保持不可见。"""
            return catalog_page(query, {"items": [{"space_ref": space}] if query.space_ref == space else [],
                                        "next_after_ref": None})

        async def accept(
            self, command: AdministrativeCommandRequestV1, *, origin: ManagementOperationOrigin,
        ) -> OperationStatusV1:
            """记录传入命令及服务端账户；仅模拟已受理状态，不伪造数据库版本启用。"""
            assert origin.authority.actor.user_account_ref == "actual-account"
            assert parse_canonical_administrative_request_v1(command.canonical_bytes) == command
            accepted.append(command)
            return OperationStatusV1(
                command.operation_ref, space, OperationCommandTypeV1(command.command_type.value),
                OperationStateV1.ACCEPTED, None, None, now, None,
                OperationStatusDetailV1({"progress": {
                    "phase": "queued", "needs_refresh": True, "next_action": "wait", "next_attempt_at": None,
                    "reason_code": None, "evaluation_run_ref": None, "task_types": [],
                }}), now,
            )

    app = FastAPI()

    @app.middleware("http")
    async def authenticated(request: Request, next_handler: Callable[[Request], Awaitable[Response]]) -> Response:
        """注入已认证账户，仅隔离独立账户与 CSRF 测试负责的登录过程。"""
        request.state.workbench_session = AccountSession(
            'session',
            'actual-account',
            'admin',
            'authority',
            1,
            1,
            'org',
            'fixture-dept',
            AccountRole.PLATFORM_ADMIN,
            'csrf',
            1,
            1,
        )
        return await next_handler(request)

    @app.exception_handler(KnowledgeManagementError)
    async def management_error(_request: Request, error: KnowledgeManagementError) -> JSONResponse:
        """保留工作台错误状态，确保规范转换故障表现为请求失败。"""
        return JSONResponse({"reason": error.reason}, status_code=error.status)

    # 故障注入替身：最小管理端口仅替代目录读取和受理，不替换路由内的规范请求解析。
    management = cast(KnowledgeManagementPort, Control())
    register_knowledge_routes(app, management=management, **route_identity_access_fixtures())

    async def scenario() -> None:
        """通过 HTTP 验证错误输入、正常传递和同一操作重传，观察受理端真实规范对象。"""
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://workbench.test",
        ) as client:
            path = f"/business-workbench-api/v1/knowledge/spaces/{space}/versions/{version}/{action}"
            body: dict[str, object] = {"operation_ref": new_reference(), "expected_access_revision": "1",
                                      "expected_version_revision": revision}
            if action == "activate":
                body["expected_active_knowledge_version_ref"] = None
            if action == "evaluate":
                body["evaluation_dataset_ref"] = new_reference()
                body["evaluation_definition_digest"] = "sha256:" + "ab" * 32
            invalid = await client.post(path, json={**body, "expected_version_revision": int(revision)})
            assert invalid.status_code == 422
            assert not accepted
            assert (await client.post(path, json=body)).status_code == 202
            payload = accepted[-1].payload.to_canonical_object()
            assert payload["expected_version_revision"] == revision
            assert payload["knowledge_version_ref"] == version
            assert accepted[-1].command_type.value == f"knowledge_version.{action}.v1"
            original = accepted[-1].canonical_bytes
            assert (await client.post(path, json=body)).status_code == 202
            assert accepted[-1].canonical_bytes == original and len(accepted) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("rights_valid", [True, False])
def test_active_sources_route_returns_only_sealed_members_for_authorized_space(rights_valid: bool) -> None:
    """实际路由保留可见成员及逐版本权利事实，不把无效成员从已收录集合中丢掉。"""
    space, other, version, source, source_version = (new_reference() for _ in range(5))
    observed = datetime(2026, 9, 21, tzinfo=UTC)
    active_ref: list[str | None] = [version]
    inspected: list[tuple[str, ...]] = []

    class Control:
        async def page(self, query: ManagementQueryV1) -> ManagementCatalogV1:
            return catalog_page(query, {"items": [{
                "space_ref": space, "audience_kind": "organization_private",
                "active_knowledge_version_ref": active_ref[0],
            }] if query.space_ref == space and query.organization_context_ref == "org" else [],
                "next_after_ref": None})

    async def inspect(
        scope: KnowledgeScopeV1, selected_refs: tuple[str, ...] = (), *, snapshot: CurrentUserAccessSnapshotV1
    ) -> ActiveSourceSnapshotV1:
        inspected.append(selected_refs)
        assert scope.organization_context_ref == "org"
        return ActiveSourceSnapshotV1(space, active_ref[0], observed,
                                      (VisibleSourceVersionV1(source, source_version, "confirmed", rights_valid),)
                                      if active_ref[0] else (),
                                      (SourceDirectorySummaryV1(source, "完整的业务需求文档.docx",
                                                                source_version, "readable", "confirmed",
                                                                "confirmed" if active_ref[0] else None,
                                                                bool(active_ref[0]) and rights_valid),)
                                      if selected_refs == (source,) else ())

    app = FastAPI()

    @app.middleware("http")
    async def authenticated(request: Request, next_handler: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.workbench_session = AccountSession(
            'session',
            'actual-account',
            'admin',
            'authority',
            1,
            1,
            'org',
            'fixture-dept',
            AccountRole.PLATFORM_ADMIN,
            'csrf',
            1,
            1,
        )
        return await next_handler(request)

    @app.exception_handler(KnowledgeManagementError)
    async def management_error(_request: Request, error: KnowledgeManagementError) -> JSONResponse:
        return JSONResponse({"reason": error.reason}, status_code=error.status)

    # 故障注入替身：只读路由只调用目录接口，不需要真实命令执行端口。
    management = cast(KnowledgeManagementPort, Control())
    register_knowledge_routes(app, management=management,
                              **route_identity_access_fixtures(), inspect_active_sources=inspect)

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://workbench.test",
        ) as client:
            prefix = "/business-workbench-api/v1/knowledge/spaces"
            duplicate = await client.get(f"{prefix}/{space}/active-sources",
                                         params=[("source_refs", source), ("source_refs", source)])
            assert duplicate.status_code == 422 and duplicate.json()["reason"] == "knowledge_source_selection_invalid"
            assert inspected == []
            response = await client.get(f"{prefix}/{space}/active-sources")
            assert response.status_code == 200, response.text
            assert response.json() == {
                "space_ref": space, "active_knowledge_version_ref": version,
                "observed_at": observed.isoformat(),
                "sources": [{"source_ref": source, "source_version_ref": source_version,
                             "rights_valid": rights_valid}],
                "selected_sources": [],
            }
            selected = await client.get(f"{prefix}/{space}/active-sources", params={"source_refs": source})
            assert selected.status_code == 200, selected.text
            assert selected.json()["selected_sources"] == [{
                "source_ref": source, "source_label": "完整的业务需求文档.docx",
                "current_source_version_ref": source_version, "state": "readable", "rights_state": "confirmed",
                "active_rights_state": "confirmed", "active_rights_valid": rights_valid,
            }]
            active_ref[0] = None
            pending = await client.get(f"{prefix}/{space}/active-sources", params={"source_refs": source})
            assert pending.status_code == 200, pending.text
            assert pending.json()["active_knowledge_version_ref"] is None
            assert pending.json()["sources"] == []
            assert pending.json()["selected_sources"][0]["source_label"] == "完整的业务需求文档.docx"
            assert (await client.get(f"{prefix}/{other}/active-sources")).status_code == 404

    asyncio.run(scenario())


def test_development_evaluation_result_is_observable_without_becoming_activation_proof() -> None:
    """开发评测拒绝结果仍可查看；同一安全摘要不能伪装成启用操作的状态依据。"""
    ref, space, run = new_reference(), new_reference(), new_reference()
    now = datetime(2026, 9, 24, tzinfo=UTC)
    progress = {"phase": "completed", "needs_refresh": False, "next_action": "none",
                "next_attempt_at": None, "reason_code": None, "evaluation_run_ref": run, "task_types": []}
    detail = OperationStatusDetailV1({"progress": progress, "development_evaluation": {
        "run_ref": run, "result_kind": "completed", "decision": "reject",
    }})
    status = OperationStatusV1(ref, space, OperationCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE,
                               OperationStateV1.SUCCEEDED, bytes(32), None, now, now, detail, now)
    view = OperationView.from_status(status)
    assert view.development_evaluation == {"run_ref": run, "result_kind": "completed", "decision": "reject"}
    assert "status_detail" not in view.model_dump()
    with pytest.raises(ValueError, match="status_detail"):
        OperationStatusV1(ref, space, OperationCommandTypeV1.KNOWLEDGE_VERSION_ACTIVATE,
                          OperationStateV1.SUCCEEDED, bytes(32), None, now, now, detail, now)


def test_import_diagnostic_projection_preserves_location_and_safe_reason() -> None:
    """页面消费原操作诊断并从共享解释产生建议，不回显任意内部 payload。"""
    now = datetime(2026, 9, 24, tzinfo=UTC)
    diagnostic = {
        "stage": "parsing", "file": "document.docx", "part": "attachments/budget.xlsx",
        "object_type": "embedded_workbook", "reason_code": "workbook_structure_invalid",
    }
    progress = {"phase": "completed", "needs_refresh": False, "next_action": "none",
                "next_attempt_at": None, "reason_code": None, "evaluation_run_ref": None, "task_types": []}
    detail = OperationStatusDetailV1({"progress": progress, "import_diagnostics": [diagnostic]})
    status = OperationStatusV1(new_reference(), new_reference(), OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT,
                               OperationStateV1.FAILED_TERMINAL, bytes(32), "workbook_structure_invalid",
                               now, now, detail, now)
    view = OperationView.from_status(status)
    assert len(view.import_diagnostics) == 1
    projected = view.import_diagnostics[0].model_dump()
    assert all(projected[key] == value for key, value in diagnostic.items())
    assert projected["category"] == "damaged_structure"
    assert projected["reason"] and projected["advice"]
    with pytest.raises(ValueError, match="import_diagnostic_location_invalid"):
        OperationStatusDetailV1({"import_diagnostics": [diagnostic | {"part": "/private/host/file"}]})

@pytest.mark.parametrize(("reason", "status", "code"), [
    (KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE, 503, "knowledge_active_sources_unavailable"),
    (KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED, 403, "management_access_denied"),
    (KnowledgeResultReason.KNOWLEDGE_VERSION_CHANGED, 409, "knowledge_version_changed"),
])
def test_active_sources_failure_keeps_reason_and_trace_without_exposing_exception(
    monkeypatch: pytest.MonkeyPatch, reason: KnowledgeResultReason, status: int, code: str,
) -> None:
    """活动来源失败保留固定原因和 Trace；响应不回显异常正文。"""
    space, version = new_reference(), new_reference()
    trace_id = "trc_" + "c" * 32
    captured: list[tuple[str, str, dict[str, object]]] = []

    def record(_error: BaseException, *, trace_id: str, operation_id: str,
               context: dict[str, object]) -> None:
        captured.append((trace_id, operation_id, context))

    monkeypatch.setattr("business_workbench.diagnostic_events.emit_internal_failure", record)

    class Control:
        async def page(self, query: ManagementQueryV1) -> ManagementCatalogV1:
            return catalog_page(query, {"items": [{
                "space_ref": space, "audience_kind": "organization_private",
                "active_knowledge_version_ref": version,
            }] if query.space_ref == space and query.organization_context_ref == "org" else [],
                "next_after_ref": None})

    async def inspect(
        scope: KnowledgeScopeV1, selected_refs: tuple[str, ...] = (),
        *, snapshot: CurrentUserAccessSnapshotV1,
    ) -> ActiveSourceSnapshotV1:
        raise KnowledgeQueryFailure(reason)

    app = FastAPI()

    @app.middleware("http")
    async def authenticated(request: Request, next_handler: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.trace_id = trace_id
        request.state.workbench_session = AccountSession(
            "session", "actual-account", "admin", "authority", 1, 1, "org", "fixture-dept",
            AccountRole.PLATFORM_ADMIN, "csrf", 1, 1,
        )
        return await next_handler(request)

    register_knowledge_routes(
        app, management=cast(KnowledgeManagementPort, Control()),
        **route_identity_access_fixtures(), inspect_active_sources=inspect,
    )

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://workbench.test",
        ) as client:
            response = await client.get(f"/business-workbench-api/v1/knowledge/spaces/{space}/active-sources")
            assert response.status_code == status
            assert response.json()["reason"] == code
            assert response.headers["X-Trace-Id"] == trace_id
            assert reason.name not in response.text
            assert captured == [(
                trace_id, "business_workbench.knowledge",
                {"failure_stage": "knowledge_read", "error_code": reason.value},
            )]

    asyncio.run(scenario())
