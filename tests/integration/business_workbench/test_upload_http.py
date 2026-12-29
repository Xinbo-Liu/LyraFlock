"""通过工作台 HTTP 入口核对上传重连、控制面受理、访问修订与来源隔离。"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from starlette.responses import Response

from app.infrastructure.postgres import PostgresDatabase
from business_workbench.account_contracts import AccountRole
from business_workbench.management_contracts import KnowledgeManagementError
from business_workbench.upload_contracts import UploadRequest, new_reference
from knowledge_base.ports.errors import (
    KnowledgeReadError,
    KnowledgeReadFailureV1,
)
from tests.workbench_catalog_test_support import route_identity_access_fixtures
from tests.workbench_postgres_test_support import create_upload_store
from tests.workbench_upload_test_support import _CONTENT, _request

pytestmark = pytest.mark.anyio


async def test_upload_handoff_reconciles_lost_response_and_reconfirms_revision(
    tmp_path: Path, workbench_upload_database: PostgresDatabase
) -> None:
    """真实 HTTP 暂存链复用原操作；固定控制边界模拟已提交后断线及明确的权限修订冲突。"""
    import httpx2 as httpx
    from fastapi import FastAPI, Request

    from business_workbench.accounts import AccountSession
    from business_workbench.knowledge import register_knowledge_routes
    from business_workbench.management_contracts import ManagementOperationOrigin
    from business_workbench.operation_contracts import OperationExecution
    from business_workbench.upload_routes import register_upload_routes
    from knowledge_base.domain.governance.control import (
        AdministrativeCommandRequestV1,
        OperationCommandTypeV1,
        OperationFollowUpV1,
        OperationStateV1,
        OperationStatusDetailV1,
        OperationStatusV1,
    )
    from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
    from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
    from knowledge_base.domain.governance.management_catalog import ManagementCatalogV1
    from tests.workbench_catalog_test_support import catalog_page

    instant = datetime(2026, 9, 12, tzinfo=UTC)
    store = await create_upload_store(
        tmp_path / "uploads", workbench_upload_database, clock=lambda: instant.timestamp()
    )
    space = new_reference()

    class Control:
        """只替代已有 PostgreSQL 控制端口，验证 HTTP 重连决策，不宣称真实解析通过。"""

        revision = "1"
        operations: dict[str, OperationStatusV1] = {}
        accepts = 0
        accepted_payloads: list[dict[str, object]] = []
        lose_response = True
        resumes = 0
        import_wait_reason = None
        execution_reads = 0
        accessible = True
        read_failure: KnowledgeReadFailureV1 | None = None
        audience = "organization_private"
        source: dict[str, object] | None = None
        content_match: dict[str, object] | None = None

        async def page(self, query: ManagementQueryV1) -> ManagementCatalogV1:
            """返回当前空间或同空间内容匹配事实。"""
            items: list[dict[str, object]] = []
            if self.accessible:
                if query.view is ManagementViewV1.SPACE:
                    items = [
                        {
                            "space_ref": space,
                            "access_revision": self.revision,
                            "state": "active",
                            "audience_kind": self.audience,
                        }
                    ]
                elif query.view is ManagementViewV1.SOURCE and self.source is not None:
                    items = [self.source]
                elif query.view is ManagementViewV1.CONTENT_MATCH and self.content_match is not None:
                    assert query.subject_ref == self.content_match["source_ref"]
                    items = [self.content_match]
            return catalog_page(query, {"items": items, "next_after_ref": None})

        async def status(self, operation_ref: str, *, authority: ManagementAccessContextV1) -> OperationStatusV1:
            """原操作状态读取负责当前授权；无权限和不存在统一拒绝，连接失败保持独立。"""
            if self.read_failure is not None:
                raise KnowledgeReadError(self.read_failure)
            if not self.accessible or operation_ref not in self.operations:
                raise KnowledgeReadError(KnowledgeReadFailureV1.NOT_FOUND)
            return self.operations[operation_ref]

        async def execution(self, status: OperationStatusV1) -> list[OperationExecution]:
            """进程观察边界模拟启动前故障，不改写已受理业务状态。"""
            self.execution_reads += 1
            return [
                OperationExecution(
                    scope="operation", state="failed", reason="background_execution_failed", can_resume=True
                )
            ]

        async def resume(self, status: OperationStatusV1, *, follow_up: OperationFollowUpV1 | None = None) -> None:
            """接续只引用已存在操作，不重新受理。"""
            assert follow_up is None
            assert status.operation_ref in self.operations
            self.resumes += 1

        async def accept(
            self, command: AdministrativeCommandRequestV1, *, origin: ManagementOperationOrigin,
        ) -> OperationStatusV1:
            """固定边界先提交，再模拟网络响应丢失。"""
            if str(command.expected_access_revision) != self.revision:
                raise KnowledgeManagementError("space_access_revision_conflict", 409)
            self.accepts += 1
            self.accepted_payloads.append(command.payload.to_canonical_object())
            operation = OperationStatusV1(
                command.operation_ref,
                space,
                OperationCommandTypeV1(command.command_type.value),
                OperationStateV1.ACCEPTED,
                None,
                None,
                instant,
                None,
                OperationStatusDetailV1(
                    {
                        "import_manifest_digest": command.payload.to_canonical_object()["manifest_digest"],
                        "progress": {
                            "phase": "queued",
                            "needs_refresh": True,
                            "next_action": "wait",
                            "next_attempt_at": None,
                            "reason_code": None,
                            "evaluation_run_ref": None,
                            "task_types": [],
                        },
                    }
                ),
                instant,
            )
            self.operations[command.operation_ref] = operation
            if self.lose_response:
                raise KnowledgeManagementError("knowledge_temporarily_unavailable", 503)
            return operation

    class Preparation:
        """交接边界核原清单，不运行任何扫描或解析替身。"""

        calls = 0

        async def prepare(self, upload_ref: str) -> str:
            """返回真实暂存清单摘要并记录实际交接次数。"""
            self.calls += 1
            return (await store.import_request(upload_ref, "internal-admin"))[1].manifest_digest

    app, control, preparation = FastAPI(), Control(), Preparation()

    async def identity(request: Request) -> None:
        """测试信任边界只注入已认证会话，账户及 CSRF 由已有账户集成场景覆盖。"""
        request.state.trace_id = "trace-upload-handoff"
        request.state.workbench_session = AccountSession(
            "session",
            "internal-admin",
            "admin",
            "authority",
            1,
            1,
            "internal-org",
            "fixture-dept",
            AccountRole.PLATFORM_ADMIN,
            "csrf",
            instant.timestamp() + 28800,
            instant.timestamp() + 1800,
        )

    @app.middleware("http")
    async def authenticated(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """为本边界场景提供固定已认证请求。"""
        await identity(request)
        return await call_next(request)

    identity_ports = route_identity_access_fixtures()
    register_knowledge_routes(app, management=control, **identity_ports)
    register_upload_routes(app, store=store, accounts=identity_ports["accounts"], management=control,
                           preparation=preparation, revalidate_session=identity)

    async def scenario() -> None:
        """先核断线对账，再核不重新上传的显式修订确认。"""
        root = "/business-workbench-api/v1/knowledge"
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://test.internal") as client:
            first = await client.post(f"{root}/spaces/{space}/uploads", json=_request().model_dump(mode="json"))
            assert first.status_code == 201
            ref = first.json()["upload_ref"]
            lookup = await client.get(f"{root}/uploads", params={"operation_ref": first.json()["operation_ref"]})
            assert lookup.status_code == 200
            assert [item["upload_ref"] for item in lookup.json()["items"]] == [ref]
            control.accessible = False
            lookup = await client.get(f"{root}/uploads", params={"operation_ref": first.json()["operation_ref"]})
            assert lookup.status_code == 404
            listing = await client.get(f"{root}/uploads")
            assert listing.status_code == 200 and listing.json()["items"] == []
            control.accessible = True
            listing = await client.get(f"{root}/uploads")
            assert listing.status_code == 200
            assert [item["upload_ref"] for item in listing.json()["items"]] == [ref]
            control.read_failure = KnowledgeReadFailureV1.UNAVAILABLE
            unavailable = await client.put(f"{root}/uploads/{ref}/content", content=_CONTENT)
            assert unavailable.status_code == 503 and unavailable.json()["next_action"] == "refresh"
            assert control.accepts == preparation.calls == 0
            control.read_failure = KnowledgeReadFailureV1.INTEGRITY_FAILED
            damaged = await client.post(f"{root}/uploads/{ref}/submit")
            assert damaged.status_code == 503 and damaged.json()["next_action"] == "refresh"
            assert control.accepts == preparation.calls == 0
            control.read_failure = None
            lost = await client.post(f"{root}/uploads/{ref}/submit")
            assert lost.status_code == 503
            replay = await client.post(f"{root}/uploads/{ref}/submit")
            assert replay.status_code == 202 and replay.json()["state"] == "accepted"
            assert control.accepts == 1 and preparation.calls == 1
            operation_ref = replay.json()["operation_ref"]
            observed = await client.get(f"{root}/operations/{operation_ref}")
            assert observed.status_code == 200 and observed.json()["state"] == "accepted"
            assert observed.json()["progress"]["phase"] == "queued"
            assert control.execution_reads == 0
            diagnostics = await client.get(f"{root}/operations/{operation_ref}/diagnostics")
            assert diagnostics.status_code == 200 and diagnostics.json()[0]["can_resume"]
            assert control.execution_reads == 1
            control.accessible = False
            assert (await client.get(f"{root}/operations/{operation_ref}/diagnostics")).status_code == 404
            assert control.execution_reads == 1
            control.accessible = True
            original = control.operations[operation_ref]
            for count, command in enumerate(
                (OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT, OperationCommandTypeV1.BUILD_ATTEMPT_CANCEL), start=1
            ):
                control.operations[operation_ref] = replace(
                    original,
                    command_type=command,
                    status_detail=OperationStatusDetailV1(
                        {"progress": original.status_detail.progress.to_json_object()}
                    ),
                )
                continued = await client.post(f"{root}/operations/{operation_ref}/continue")
                assert continued.status_code == 202 and continued.json()["operation_ref"] == operation_ref
                assert control.resumes == count and control.accepts == 1
                control.accessible = False
                assert (await client.post(f"{root}/operations/{operation_ref}/continue")).status_code == 404
                assert control.resumes == count
                control.accessible = True
            control.operations[operation_ref] = replace(
                original,
                command_type=OperationCommandTypeV1.SPACE_CLOSE,
                status_detail=OperationStatusDetailV1({"progress": original.status_detail.progress.to_json_object()}),
            )
            assert (await client.post(f"{root}/operations/{operation_ref}/continue")).status_code == 409
            assert control.resumes == 2
            control.operations[operation_ref] = original
            control.lose_response = False
            second = await client.post(f"{root}/spaces/{space}/uploads", json=_request().model_dump(mode="json"))
            ref = second.json()["upload_ref"]
            control.revision = "2"
            assert (await client.put(f"{root}/uploads/{ref}/content", content=_CONTENT)).status_code == 409
            received = (await client.get(f"{root}/uploads/{ref}")).json()
            original_digest = (await store.import_request(ref, "internal-admin"))[1].manifest_digest
            confirmed = await client.post(
                f"{root}/uploads/{ref}/confirm-revision",
                json={"expected_upload_revision": received["revision"], "expected_access_revision": "2"},
            )
            assert confirmed.status_code == 200 and confirmed.json()["expected_access_revision"] == "2"
            assert (await store.import_request(ref, "internal-admin"))[1].manifest_digest == original_digest
            accepted = await client.post(f"{root}/uploads/{ref}/submit")
            assert accepted.status_code == 202 and accepted.json()["operation_ref"] == received["operation_ref"]
            assert control.accepts == 2
            retry_ref = new_reference()
            retry_body = {"operation_ref": retry_ref, "expected_access_revision": "2"}
            retry_url = f"{root}/operations/{operation_ref}/retry-import"
            assert (await client.post(retry_url, json=retry_body)).status_code == 409
            control.operations[operation_ref] = replace(
                control.operations[operation_ref],
                state=OperationStateV1.FAILED_RETRYABLE,
                failure_code="import_processing_dependency_failed",
                result_digest=b"a" * 32,
                completed_at=instant,
            )
            control.accessible = False
            assert (await client.post(retry_url, json=retry_body)).status_code == 404
            assert control.accepts == 2
            control.accessible = True
            retried = await client.post(retry_url, json=retry_body)
            assert retried.status_code == 202 and retried.json()["operation_ref"] == retry_ref
            assert (
                control.operations[retry_ref].status_detail.to_json_object()["import_manifest_digest"]
                == (control.operations[operation_ref].status_detail.to_json_object()["import_manifest_digest"])
            )
            assert "status_detail" not in retried.json() and retried.json()["progress"]["needs_refresh"] is True
            assert control.accepts == 3 and control.operations[operation_ref].state is OperationStateV1.FAILED_RETRYABLE
            assert control.accepted_payloads[-1]["retry_previous_operation_ref"] == operation_ref
            # 原资料已包含相同内容时，待确认更新也不得重复受理或借此绕开旧权利。
            source_ref, previous_ref = new_reference(), new_reference()
            control.source = {
                "source_ref": source_ref,
                "source_label": "原资料",
                "classification": "internal",
                "current_source_version_ref": previous_ref,
            }
            control.content_match = control.source
            update = UploadRequest(
                operation_ref=new_reference(),
                expected_access_revision="2",
                filename="source.pdf",
                size_bytes=len(_CONTENT),
                source_ref=source_ref,
                previous_source_version_ref=previous_ref,
                relation_kind="replaces",
                source_label="原资料",
                source_classification="internal",
            )
            created = await client.post(f"{root}/spaces/{space}/uploads", json=update.model_dump(mode="json"))
            assert created.status_code == 201
            calls = preparation.calls
            duplicate = await client.put(f"{root}/uploads/{created.json()['upload_ref']}/content", content=_CONTENT)
            assert duplicate.status_code == 409 and duplicate.json()["existing_source_ref"] == source_ref
            assert control.accepts == 3 and preparation.calls == calls
            independent_request = _request().model_copy(update={"expected_access_revision": control.revision})
            independent = await client.post(
                f"{root}/spaces/{space}/uploads", json=independent_request.model_dump(mode="json"),
            )
            assert independent.status_code == 201
            received = await client.put(f"{root}/uploads/{independent.json()['upload_ref']}/content", content=_CONTENT)
            assert (
                received.status_code == 202
                and received.json()["operation_ref"] == independent.json()["operation_ref"]
            )
            assert received.json()["operation_ref"] != duplicate.json()["operation_ref"]
            control.source["current_source_version_ref"] = new_reference()
            replay = await client.post(f"{root}/spaces/{space}/uploads", json=update.model_dump(mode="json"))
            assert replay.status_code == 201 and replay.json()["upload_ref"] == created.json()["upload_ref"]
            stale_new = await client.post(
                f"{root}/spaces/{space}/uploads",
                json=update.model_copy(update={"operation_ref": new_reference()}).model_dump(mode="json"),
            )
            assert stale_new.status_code == 409 and stale_new.json()["reason"] == "source_update_revision_conflict"
            control.audience = "platform_public"
            public = await client.post(f"{root}/spaces/{space}/uploads", json=_request().model_dump(mode="json"))
            assert public.status_code == 422 and public.json()["reason"] == "upload_requires_private_space"

    await scenario()
