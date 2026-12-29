"""评阅 HTTP 边界验证原正文、账户、内容身份、重复请求及失败响应。"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, Request, Response
from httpx2 import ASGITransport, AsyncClient

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.tasks.models import SourceCitation, TaskAnswer
from agent_contracts.tasks.outputs import markdown_output
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import CSRF_HEADER, SESSION_COOKIE, AccountSession
from business_workbench.context import BusinessWorkbenchRequestContextProvider, workbench_scope_refs
from business_workbench.control.evaluation import EvaluationManagement
from business_workbench.evaluation import register_evaluation_routes
from business_workbench.knowledge import register_knowledge_routes
from business_workbench.ports import WorkbenchApplicationServices, WorkbenchControlServices
from knowledge_base.evaluation.axis_result import EvaluationAxisResultV1
from knowledge_base.evaluation.evidence import EvaluationEvidenceObservationV1
from knowledge_base.evaluation.records import EvaluationRecordedAxisV1
from knowledge_base.evaluation.review import (
    EvaluationReviewV1,
    EvaluationTaskEvidenceV1,
    form_task_evaluation_review_v1,
)
from knowledge_base.ports.evaluation_storage import (
    EvaluationAuthorizedAxisV1,
    EvaluationAuthorizedContentV1,
    EvaluationAxisAccessV1,
    EvaluationAxisSummaryV1,
    EvaluationRunRecordV1,
)
from lyraflock_server.workbench_http import create_business_workbench_application
from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _uuid
from tests.unit.knowledge_base.evaluation._evaluation_aggregation_test_support import _policy, _target
from tests.unit.knowledge_base.evaluation._evaluation_dataset_test_support import _load, _stored_definition
from tests.unit.knowledge_base.evaluation._evaluation_end_to_end_test_support import _GoldQuery
from tests.workbench_catalog_test_support import route_identity_access_fixtures


@pytest.mark.anyio
async def test_review_http_preserves_actual_content_and_operator_without_reexecution() -> None:
    """替代外部存储；真实 HTTP 投影、领域校验与账户回读仍执行，数据库竞争另作集成验证。"""
    dataset, definition, source = _load(), _stored_definition({}), _GoldQuery(deny=False).source
    visible_text = '{"cells": 业务字段示例，并非表格编码。'
    source.evidence = (source.evidence[0], replace(source.evidence[1], content=visible_text,
        content_digest="sha256:" + sha256(visible_text.encode()).hexdigest()))
    sample, axis = dataset.samples[0], "generation_with_gold_evidence"
    identities = tuple(
        EvaluationEvidenceObservationV1(
            _uuid(1),
            item.source_ref,
            item.source_version_ref,
            item.material_ref,
            item.locator,
            item.content_digest,
            item.business_time,
            acl.acl_policy.acl_policy_digest,
        )
        for item, acl in zip(source.evidence, source.materials[:2], strict=True)
    )
    evidence = tuple(EvaluationTaskEvidenceV1(f"source:{index}", identity, item.content)
        for index, (identity, item) in enumerate(zip(identities, source.evidence, strict=True)))
    selected = source.evidence[1]
    answer = TaskAnswer(outputs=(markdown_output(selected.content),), citations=(SourceCitation(
        citation_id="source:1", source_ref=selected.source_ref, source_version_ref=selected.source_version_ref,
        locator="原文第二页", quote=selected.content, content_digest=selected.content_digest),), limitations=())
    material = form_task_evaluation_review_v1(sample, axis, answer, evidence)
    target = material.target
    observation = EvaluationRecordedAxisV1(
        EvaluationAxisResultV1(
            sample.sample_ref, axis, "completed", None, None, None, None, (), None, None, None, None, True, (), ()
        ),
        material,
    )
    current = EvaluationAuthorizedAxisV1(observation, None, 0, 7, _NOW + timedelta(seconds=3))
    runs, definitions, sources = AsyncMock(), AsyncMock(), AsyncMock()
    sources.scope.return_value = KnowledgeScopeV1(
        KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"
    )
    runs.read_run.return_value = EvaluationRunRecordV1(
        _uuid(990),
        definition.dataset_ref,
        definition.identity_digest,
        _target(),
        _policy(),
        "workbench",
        "user_test",
        _NOW,
        _NOW,
        None,
        created_by_identity_source="workbench",
    )
    runs.read_axis.return_value = current
    runs.read_page.return_value = ((EvaluationAxisSummaryV1(sample.sample_ref, axis, True, 0, False),), None)
    runs.read_decision.return_value = None
    definitions.read_definition.return_value = definition
    definitions.read_content.return_value = EvaluationAuthorizedContentV1(
        sample.canonical_bytes, 8, _NOW + timedelta(seconds=30)
    )
    calls = 0
    role = AccountRole.PLATFORM_ADMIN
    snapshot = CurrentUserAccessSnapshotV1(
        "user_test", "org_test", (), (), tuple(sorted(workbench_scope_refs(role))),
        "session_test", _NOW, _NOW + timedelta(seconds=60),
        identity_source="workbench",
    )
    following_snapshot: CurrentUserAccessSnapshotV1 | None = None

    class Contexts:
        def contexts(self, _session: object) -> None:
            return None

        async def current_knowledge_access_snapshot(self, _context: object) -> CurrentUserAccessSnapshotV1:
            nonlocal calls, snapshot, following_snapshot
            calls += 1
            current = snapshot
            if following_snapshot is not None:
                snapshot, following_snapshot = following_snapshot, None
            return current

    saved: EvaluationReviewV1 | None = None

    async def save_review(
        *,
        run_ref: str,
        space_ref: str,
        request_ref: str,
        review: EvaluationReviewV1,
        expected_revision: int,
        actor: CurrentUserAccessSnapshotV1,
    ) -> tuple[EvaluationReviewV1, int]:
        nonlocal saved
        assert run_ref == _uuid(990)
        assert space_ref == _uuid(1)
        assert expected_revision == 0
        assert actor.user_account_ref == review.reviewer_ref
        assert request_ref == _uuid(991)
        saved = saved or review
        return saved, 1

    runs.save_review.side_effect = save_review
    app = FastAPI()
    register_knowledge_routes(app, management=None, **route_identity_access_fixtures())
    register_evaluation_routes(
        app,
        # 故障注入替身：最小上下文替身只实现当前路由所需行为，用于隔离 HTTP 评阅流程。
        contexts=cast(BusinessWorkbenchRequestContextProvider, Contexts()),
        management=EvaluationManagement(runs, definitions, sources, utc_now=lambda: _NOW, segments=AsyncMock()),
    )

    @app.middleware("http")
    async def authenticated(
        request: Request,
        next_handler: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request.state.workbench_session = AccountSession(
            'session',
            'user_test',
            'admin',
            'authority',
            1,
            1,
            'org_test',
            'fixture-dept',
            role,
            'csrf',
            1,
            1,
        )
        return await next_handler(request)

    path = f"/business-workbench-api/v1/knowledge/spaces/{_uuid(1)}/evaluations/{_uuid(990)}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        page = await client.get(path + "/axes")
        assert page.status_code == 200 and sample.query_text not in page.text
        detail_path = path + f"/samples/{sample.sample_ref}/axes/{axis}"
        response = await client.get(detail_path)
        assert response.status_code == 200, response.text
        detail = response.json()
        assert detail["query_text"] == sample.query_text
        assert [item["content"] for item in detail["evidence"]] == [
            item.content for item in source.evidence
        ]
        assert detail["access_revision"] == "7"
        assert detail["expires_at"] == (_NOW + timedelta(seconds=3)).isoformat().replace("+00:00", "Z")
        assert detail["answer_text"] == answer.text
        runs.authorize_axis.return_value = EvaluationAxisAccessV1(
            "sha256:" + sha256(observation.canonical_bytes()).hexdigest(), target.sample_digest,
            0, 99, _NOW + timedelta(seconds=30))
        reads = runs.read_run.call_count, runs.read_axis.call_count, definitions.read_content.call_count
        renewal = await client.get(detail_path + "/access")
        assert renewal.status_code == 200, renewal.text
        assert renewal.json()["content_binding_digest"] == detail["content_binding_digest"]
        assert renewal.json()["access_revision"] == "99" and "answer_text" not in renewal.text
        assert reads == (runs.read_run.call_count, runs.read_axis.call_count, definitions.read_content.call_count)
        assert calls >= 6
        body = {
            "review_method": "agent",
            "review_agent": "test_review_agent",
            "request_ref": _uuid(991),
            "expected_revision": 0,
            "target_digest": target.identity_digest,
            "claims": {
                "output_factual_count": target.declared_claim_count,
                "fully_supported_count": target.declared_claim_count,
                "unsupported_count": 0,
                "citation_required_count": target.required_claim_count,
                "correctly_cited_required_count": target.required_claim_count,
            },
            "numerics": {
                "evaluated_count": target.required_numeric_count,
                "correct_count": target.required_numeric_count,
            },
        }
        assert (await client.put(detail_path + "/review", json={**body, "reviewer_ref": "forged"})).status_code == 422
        assert (await client.put(detail_path + "/review", json={k: v for k, v in body.items()
            if k != "review_method"})).status_code == 422
        assert (await client.put(detail_path + "/review", json={**body, "review_agent": None})).status_code == 422
        assert (await client.put(detail_path + "/review", json={**body, "review_method": "human"})).status_code == 422
        assert (await client.put(
            detail_path + "/review", json={**body, "target_digest": "sha256:" + "f" * 64},
        )).status_code == 409
        runs.save_review.assert_not_called()
        first = await client.put(detail_path + "/review", json=body)
        second = await client.put(detail_path + "/review", json=body)
        assert first.status_code == second.status_code == 200, first.text
        assert first.json() == second.json()
        assert first.json()["review"]["reviewer_ref"] == snapshot.user_account_ref
        assert first.json()["review"]["review_method"] == "agent"
        assert first.json()["review"]["review_agent"] == "test_review_agent"
        from agent_contracts.knowledge.primitives import canonical_json_bytes_v1

        runs.read_decision.return_value = canonical_json_bytes_v1(
            {
                "decision": "reject",
                "release_decision": "reject",
                "result_digest": "sha256:" + "a" * 64,
                "coverage_gaps": [f"required_output_missing:{index}" for index in range(60)],
                "limitation_codes": ["workbench_identity"],
                "failure_code": None,
                "quality_threshold_results": [
                    {
                        "axis_code": None,
                        "cohort_code": None,
                        "metric_code": "retrieval_authorization_packing_p95_nanoseconds",
                        "comparison": "le",
                        "threshold": "1000",
                        "status": "fail",
                    },
                    {
                        "axis_code": axis,
                        "cohort_code": None,
                        "metric_code": "numeric_accuracy",
                        "comparison": "ge",
                        "threshold": "1",
                        "status": "not_applicable",
                    },
                ],
                "safety_hard_failures": [{"failure_code": "unsupported_claim", "sample_refs": [sample.sample_ref]}],
            }
        )
        rejected = await client.get(path + "/axes")
        assert rejected.status_code == 200, rejected.text
        decision = rejected.json()["decision"]
        assert decision["coverage_gap_count"] == 60 and len(decision["coverage_gaps"]) == 50
        assert decision["quality_failures"][0]["axis_code"] is None
        assert decision["quality_failure_count"] == len(decision["quality_failures"]) == 1
        assert decision["safety_failure_codes"] == ["unsupported_claim"]

        role = AccountRole.ORGANIZATION_ADMIN
        snapshot = replace(snapshot, effective_scope_refs=tuple(sorted(workbench_scope_refs(role))))
        assert (await client.get(detail_path)).json()["answer_text"] == answer.text
        writes = runs.save_review.call_count
        guarded_reads = runs.read_axis.call_count, runs.read_decision.call_count
        assert (await client.put(detail_path + "/review", json=body)).status_code == 403
        assert (await client.post(path + "/finalize")).status_code == 403
        assert guarded_reads == (runs.read_axis.call_count, runs.read_decision.call_count)
        assert runs.save_review.call_count == writes
        runs.adopt_decision.assert_not_called()

        sources.scope.return_value = KnowledgeScopeV1(
            KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org_test", use_context="general_assistance"
        )
        assert (await client.put(detail_path + "/review", json=body)).status_code == 200
        assert (await client.post(path + "/finalize")).json()["decision"] == decision
        sources.scope.return_value = KnowledgeScopeV1(
            KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"
        )
        role = AccountRole.PLATFORM_ADMIN
        snapshot = replace(snapshot, effective_scope_refs=tuple(sorted(workbench_scope_refs(role))))
        assert (await client.post(path + "/finalize")).json()["decision"] == decision

        # 原管理员在读取期间失去公共空间管理资格，不能继续写入或沿已采纳结论提前返回。
        initial = snapshot
        following_snapshot = replace(snapshot,
            effective_scope_refs=tuple(sorted(workbench_scope_refs(AccountRole.ORGANIZATION_ADMIN))))
        writes = runs.save_review.call_count
        assert (await client.put(detail_path + "/review", json=body)).status_code == 403
        assert runs.save_review.call_count == writes
        snapshot, following_snapshot = initial, snapshot
        assert (await client.post(path + "/finalize")).status_code == 403
        runs.adopt_decision.assert_not_called()
        snapshot = initial
        # 正文读取边界失败时不返回此前已经在内存中的内容，也不泄露内部异常。
        runs.read_axis.side_effect = KnowledgeContractError("private parser details must not escape")
        # 未知合同错误交上层诊断；同模块的正式应用用例验证脱敏 HTTP 响应体。
        with pytest.raises(KnowledgeContractError, match="private parser details must not escape"):
            await client.get(detail_path)
    runs.begin.assert_not_called()
    runs.finish.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "code, status",
    (
        ("evaluation_review_changed_during_read", 409),
        ("evaluation_development_case_role_invalid", 422),
        ("evaluation_execution_receipt_conflict", 500),
        ("evaluation_development_case_object_missing", 500),
        ("evaluation_development_case_private parser details must not escape", 500),
    ),
)
async def test_evaluation_contract_failures_keep_concurrency_and_internal_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, status: int,
) -> None:
    """使用会话替身验证评测接口能区分并发冲突、拒绝请求和内部错误。"""
    authority = route_identity_access_fixtures()
    expires_at = (datetime.now(UTC) + timedelta(minutes=1)).timestamp()
    session = AccountSession(
        session_ref="session_test", account_ref="user_test", username="admin",
        authorization_space_ref="authority_test", credential_revision=1, authorization_revision=1,
        organization_context_ref="org_test", department_ref="dept_test", role=AccountRole.PLATFORM_ADMIN,
        csrf_token="csrf_test", expires_at=expires_at, idle_expires_at=expires_at,
    )
    read_session = AsyncMock(return_value=session)
    monkeypatch.setattr(authority["accounts"], "read_session", read_session)
    error = KnowledgeContractError(code)
    runs, sources = AsyncMock(), AsyncMock()
    runs.read_decision.return_value = None
    runs.read_run.side_effect = error
    sources.scope.return_value = KnowledgeScopeV1(
        KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"
    )
    controls = Mock(spec=WorkbenchControlServices, evaluation=EvaluationManagement(
        runs, AsyncMock(), sources, segments=AsyncMock(),
    ))
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<!doctype html>", encoding="utf-8")
    origin = "https://workbench.example.internal"
    app = create_business_workbench_application(
        services=Mock(spec=WorkbenchApplicationServices), contexts=authority["contexts"],
        account_store=authority["accounts"], static_root=tmp_path, base_url=origin, controls=controls,
    )
    diagnostic = Mock()
    monkeypatch.setattr("business_workbench.diagnostic_events.emit_internal_failure", diagnostic)
    path = f"/business-workbench-api/v1/knowledge/spaces/{_uuid(1)}/evaluations/{_uuid(2)}"
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url=origin,
        cookies={SESSION_COOKIE: "synthetic-session-cookie"},
    ) as client:
        headers = {"Origin": origin, CSRF_HEADER: session.csrf_token}
        for method, suffix in (("GET", "/axes"), ("POST", "/finalize")):
            response = await client.request(method, path + suffix, headers=headers)
            assert response.status_code == status, response.text
            if status == 500:
                assert response.json()["error"]["code"] == "INTERNAL_ERROR"
                assert code not in response.text and "private parser" not in response.text
                assert diagnostic.call_args.args[0] is error
                assert diagnostic.call_args.kwargs["trace_id"] == response.json()["trace_id"]
            else:
                assert response.json()["reason"] == code and response.json()["next_action"] == "refresh"
                diagnostic.assert_not_called()
    assert runs.read_run.await_count == read_session.await_count == 2
    assert all(call.kwargs == {"token": "synthetic-session-cookie"} for call in read_session.await_args_list)
    runs.adopt_decision.assert_not_called()
