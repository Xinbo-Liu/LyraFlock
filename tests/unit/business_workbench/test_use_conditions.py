"""验证使用条件确认的 HTTP 身份边界和规范命令；事务行为另在真实 PostgreSQL 核对。"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import cast

import httpx2 as httpx
from fastapi import FastAPI, Request, Response

from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountSession
from business_workbench.knowledge import register_knowledge_routes
from business_workbench.management_contracts import KnowledgeManagementPort, ManagementOperationOrigin
from business_workbench.upload_contracts import new_reference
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
from knowledge_base.ports.errors import KnowledgeCommandError, KnowledgeCommandFailureV1
from tests.workbench_catalog_test_support import route_identity_access_fixtures


def test_use_confirmation_binds_session_and_preserves_request_identity() -> None:
    """不允许客户端声明操作者；零号规则可初始化，重传保持同一冻结请求。"""
    space, version = new_reference(), new_reference()
    now = datetime(2026, 9, 13, tzinfo=UTC)
    accepted: list[AdministrativeCommandRequestV1] = []

    class Control:
        """替代数据库端口以观察真实 HTTP 生成的命令，不替代事务授权验证。"""

        async def page(self, query: ManagementQueryV1) -> ManagementCatalogV1:
            raise AssertionError("命令授权由实际提交端口核验，不依赖目录预读")

        async def accept(
            self, command: AdministrativeCommandRequestV1, *, origin: ManagementOperationOrigin,
        ) -> OperationStatusV1:
            assert parse_canonical_administrative_request_v1(command.canonical_bytes) == command
            assert origin.authority.actor.user_account_ref == "actual-uploader"
            if command.space_ref != space:
                raise KnowledgeCommandError(
                    KnowledgeCommandFailureV1.REJECTED, failure_code="management_access_denied",
                )
            accepted.append(command)
            return OperationStatusV1(
                command.operation_ref,
                space,
                OperationCommandTypeV1(command.command_type.value),
                OperationStateV1.SUCCEEDED,
                command.request_digest,
                None,
                now,
                now,
                OperationStatusDetailV1(
                    {
                        "progress": {
                            "phase": "completed",
                            "needs_refresh": False,
                            "next_action": "none",
                            "next_attempt_at": None,
                            "reason_code": None,
                            "evaluation_run_ref": None,
                            "task_types": [],
                        }
                    }
                ),
                now,
            )

    app = FastAPI()

    @app.middleware("http")
    async def authenticated_session(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """注入真实应用中间件提供的操作者与请求关联身份；账户和 CSRF 由账户场景验证。"""
        request.state.trace_id = "use-confirmation-http-fixture"
        request.state.workbench_session = AccountSession(
            'session',
            'actual-uploader',
            'admin',
            'authority',
            1,
            1,
            'org',
            'fixture-dept',
            AccountRole.PLATFORM_ADMIN,
            'csrf',
            now.timestamp() + 28800,
            now.timestamp() + 1800,
        )
        return await call_next(request)

    # 故障注入替身：最小控制面替身只实现使用条款场景消费的管理动作。
    register_knowledge_routes(
        app, management=cast(KnowledgeManagementPort, Control()), **route_identity_access_fixtures()
    )
    terms = {"title": "内部开发资料", "coverage": "本项目自行编写的说明", "basis_kind": "owner_permission",
             "evidence_text": "操作者确认有权在本空间使用这些内部资料。", "rights_holder": None,
             "valid_from": "2026-09-01T00:00:00.000000Z", "expires_at": "2026-12-31T00:00:00.000000Z"}

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://workbench.test",
        ) as client:
            url = f"/business-workbench-api/v1/knowledge/spaces/{space}"
            body = {"operation_ref": new_reference(), "expected_access_revision": "1",
                    "expected_rule_revision": "0", "terms": terms}
            forged = await client.post(url + "/usage-rule", json={**body, "operator_ref": "impersonated"})
            extra = await client.post(url + "/usage-rule", json={**body, "terms": {**terms, "grant_everyone": True}})
            assert forged.status_code == extra.status_code == 422
            assert not accepted
            assert (await client.post(url + "/usage-rule", json=body)).status_code == 202
            assert accepted[0].payload.to_canonical_object()["operator_ref"] == "actual-uploader"
            assert accepted[0].payload.to_canonical_object()["terms"] == terms
            confirmations = [{"source_version_ref": version}]
            confirmation = {
                "operation_ref": new_reference(),
                "expected_access_revision": "1",
                "expected_rule_revision": "1",
                "confirmations": confirmations,
            }
            assert (await client.post(url + "/confirm-use", json=confirmation)).status_code == 202
            original = accepted[-1].canonical_bytes
            assert (await client.post(url + "/confirm-use", json=confirmation)).status_code == 202
            assert accepted[-1].canonical_bytes == original
            count = len(accepted)
            duplicate = {
                **confirmation,
                "operation_ref": new_reference(),
                "confirmations": confirmations * 2,
            }
            assert (await client.post(url + "/confirm-use", json=duplicate)).status_code == 422
            other = f"/business-workbench-api/v1/knowledge/spaces/{new_reference()}/confirm-use"
            refused = await client.post(other, json=confirmation)
            assert refused.status_code == 403 and refused.json()["reason"] == "management_access_denied"
            assert refused.headers["Cache-Control"] == "no-store"
            assert refused.headers["X-Trace-Id"] == "use-confirmation-http-fixture"
            assert len(accepted) == count

    asyncio.run(scenario())
