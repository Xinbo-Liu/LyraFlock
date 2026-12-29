"""评测标准 HTTP 行为：逐题修改、原身份重传、服务器确认账户与正文到期。"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from itertools import count
from typing import cast
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request, Response
from httpx2 import ASGITransport, AsyncClient

from agent_contracts.knowledge.context import (
    KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1,
    KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1,
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountSession
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.control import evaluation_definitions as definition_routes
from business_workbench.control.evaluation import EvaluationManagement
from business_workbench.control.evaluation_definitions import EvaluationDefinitionManagement
from business_workbench.evaluation_definitions import register_evaluation_definition_routes
from business_workbench.knowledge import register_knowledge_routes
from knowledge_base.application import evaluation_definitions as definition_application
from knowledge_base.application.evaluation.dataset_context import EvaluationDatasetContextReaderV1
from knowledge_base.application.evaluation_definitions import (
    add_development_positive_sample,
    add_development_refusal_sample,
    create_internal_development_draft,
    revise_evaluation_sample,
)
from knowledge_base.application.evaluation_materials import EvaluationMaterialSegment, EvaluationMaterialSegments
from knowledge_base.application.evaluation_sources import read_evaluation_source_page
from knowledge_base.application.preview import MaterialPreviewError, PreviewMaterialV1
from knowledge_base.evaluation.dataset import EvaluationDatasetContextV1, read_evaluation_manifest_v1
from knowledge_base.evaluation.dataset_assets import EvaluationObjectKindV1, PreparedEvaluationDatasetV1
from knowledge_base.evaluation.drafts import draft_evaluation_dataset_v1
from knowledge_base.evaluation.policy import EvaluationQueryComplexityV1
from knowledge_base.ports.evaluation_storage import (
    EvaluationAuthorizedContentV1,
    EvaluationContentAccessV1,
    EvaluationDefinitionStateV1,
)
from tests.unit.knowledge_base.agent_tools.query_support import _NOW
from tests.unit.knowledge_base.evaluation._evaluation_context_test_support import _ContextWorld, _request
from tests.unit.knowledge_base.evaluation._evaluation_dataset_test_support import _ref, _stored_definition
from tests.unit.knowledge_base.query import _knowledge_query_service_test_support as fixtures
from tests.workbench_catalog_test_support import route_identity_access_fixtures


async def _definition_manager() -> CurrentUserAccessSnapshotV1:
    """写用例显式使用本组织管理员，普通正文读取仍保留原 ACL 主体。"""
    actor = await _request()
    return replace(actor, effective_scope_refs=(*actor.effective_scope_refs, KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1))


@pytest.mark.anyio
async def test_development_sample_exclusion_route_validates_cas_request_and_maps_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工作台只能提交有序样本引用；实际操作者由会话快照提供。"""
    contents: dict[str, bytes] = {}
    definition = _stored_definition(contents)
    actor = CurrentUserAccessSnapshotV1(
        "user_test",
        "org_test",
        (),
        (),
        ("chat",),
        "session_test",
        _NOW,
        _NOW + timedelta(seconds=60),
        identity_source="workbench",
    )
    state = EvaluationDefinitionStateV1(
        definition,
        None,
        actor.user_account_ref,
        _NOW,
        None,
        None,
        None,
        definition.identity_digest,
        True,
        created_by_identity_source="workbench",
        confirmed_by_identity_source=None,
    )
    calls: list[dict[str, object]] = []
    error_code: list[str | None] = [None]

    async def exclude(**kwargs: object) -> EvaluationDefinitionStateV1:
        calls.append(kwargs)
        if error_code[0] is not None:
            raise KnowledgeContractError(error_code[0])
        current = kwargs["current"]
        assert callable(current) and await current() == actor
        return state

    monkeypatch.setattr(definition_routes, "exclude_development_evaluation_samples", exclude)

    class Contexts:
        def contexts(self, _session: AccountSession) -> None:
            return None

        async def current_knowledge_access_snapshot(self, _context: object) -> CurrentUserAccessSnapshotV1:
            return actor

    app = FastAPI()
    register_knowledge_routes(app, management=None, **route_identity_access_fixtures())
    register_evaluation_definition_routes(
        app,
        # 故障注入替身：Contexts 仅提供本例的账户快照，contexts 返回 None，省略真实账户上下文构造。
        contexts=cast(BusinessWorkbenchRequestContextProvider, Contexts()),
        management=EvaluationDefinitionManagement(
            EvaluationManagement(AsyncMock(), AsyncMock(), AsyncMock(), utc_now=lambda: _NOW, segments=AsyncMock())
        ),
    )

    @app.middleware("http")
    async def authenticated(request: Request, next_handler: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.workbench_session = AccountSession(
            'session',
            actor.user_account_ref,
            'admin',
            'authority',
            1,
            1,
            'org_test',
            'fixture-dept',
            AccountRole.PLATFORM_ADMIN,
            'csrf',
            1,
            1,
        )
        return await next_handler(request)

    path = (
        f"/business-workbench-api/v1/knowledge/spaces/{definition.space_ref}"
        f"/evaluation-definitions/{definition.dataset_ref}/exclude-samples"
    )
    sample_refs = [_ref(801), _ref(802)]
    body = {"definition_digest": definition.identity_digest, "sample_refs": sample_refs}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        for invalid in (
            {**body, "sample_refs": []},
            {**body, "sample_refs": list(reversed(sample_refs))},
            {**body, "sample_refs": sample_refs * 2},
            {**body, "created_by": actor.user_account_ref},
        ):
            assert (await client.post(path, json=invalid)).status_code == 422
        assert calls == []
        accepted = await client.post(path, json=body)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["definition_digest"] == definition.identity_digest
        assert accepted.headers["Cache-Control"] == "no-store"
        assert len(calls) == 1
        assert calls[0]["sample_refs"] == tuple(sample_refs)
        assert calls[0]["definition_digest"] == definition.identity_digest
        error_code[0] = "evaluation_sample_exclusion_invalid"
        invalid_content = await client.post(path, json=body)
        assert invalid_content.status_code == 422
        assert invalid_content.json()["reason"] == "evaluation_sample_exclusion_invalid"
        error_code[0] = "evaluation_sample_exclusion_source_orphaned"
        orphaned = await client.post(path, json=body)
        assert orphaned.status_code == 422
        assert orphaned.json()["reason"] == "evaluation_sample_exclusion_source_orphaned"
        error_code[0] = "evaluation_development_case_revision_conflict"
        stale = await client.post(path, json=body)
        assert stale.status_code == 409
        assert stale.json()["reason"] == "evaluation_development_case_revision_conflict"


@pytest.mark.anyio
async def test_positive_sample_route_accepts_only_narrow_review_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """工作台补题只传证据选择和人工事实；身份、状态及分段读取端口仍由会话装配。"""
    contents: dict[str, bytes] = {}
    definition = _stored_definition(contents)
    actor = CurrentUserAccessSnapshotV1(
        "user_test",
        "org_test",
        (),
        (),
        ("chat",),
        "session_test",
        _NOW,
        _NOW + timedelta(seconds=60),
        identity_source="workbench",
    )
    state = EvaluationDefinitionStateV1(
        definition,
        None,
        actor.user_account_ref,
        _NOW,
        None,
        None,
        None,
        definition.identity_digest,
        True,
        created_by_identity_source="workbench",
        confirmed_by_identity_source=None,
    )
    calls: list[dict[str, object]] = []
    read_failure: list[Exception] = []

    async def add(**kwargs: object) -> EvaluationDefinitionStateV1:
        if read_failure:
            raise read_failure[0]
        calls.append(kwargs)
        current = kwargs["current"]
        assert callable(current) and await current() == actor
        return state

    monkeypatch.setattr(definition_routes, "add_development_positive_sample", add)

    class Contexts:
        def contexts(self, _session: AccountSession) -> None:
            return None

        async def current_knowledge_access_snapshot(self, _context: object) -> CurrentUserAccessSnapshotV1:
            return actor

    app = FastAPI()
    register_knowledge_routes(app, management=None, **route_identity_access_fixtures())
    manager = EvaluationManagement(AsyncMock(), AsyncMock(), AsyncMock(), utc_now=lambda: _NOW, segments=AsyncMock())
    register_evaluation_definition_routes(
        app,
        # 故障注入替身：Contexts 仅提供本例的账户快照，contexts 返回 None，省略真实账户上下文构造。
        contexts=cast(BusinessWorkbenchRequestContextProvider, Contexts()),
        management=EvaluationDefinitionManagement(manager),
    )

    @app.middleware("http")
    async def authenticated(request: Request, next_handler: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.trace_id = "evaluation-helper-read-trace"
        request.state.workbench_session = AccountSession(
            'session',
            actor.user_account_ref,
            'admin',
            'authority',
            1,
            1,
            'org_test',
            'fixture-dept',
            AccountRole.PLATFORM_ADMIN,
            'csrf',
            1,
            1,
        )
        return await next_handler(request)

    path = (
        f"/business-workbench-api/v1/knowledge/spaces/{definition.space_ref}"
        f"/evaluation-definitions/{definition.dataset_ref}/development-positive-samples"
    )
    atom_ref = _ref(810)
    claim = {
        "claim_ref": _ref(814),
        "text": "站名为北辰示范站",
        "evidence_atom_refs": [atom_ref],
        "numeric_tuple_ordinals": [],
    }
    body = {
        "definition_digest": definition.identity_digest,
        "sample_ref": _ref(811),
        "source_version_ref": _ref(812),
        "query_text": "站名是什么？",
        "existing_evidence_atom_refs": [],
        "new_evidence": [
            {"evidence_atom_ref": atom_ref, "material_ref": _ref(813), "exact_text": "站点名称：北辰示范站。"}
        ],
        "claims": [claim],
        "numeric_tuples": [],
        "query_route": "hybrid",
        "query_complexity": ["single_fact"],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        for invalid in (
            {**body, "created_by": actor.user_account_ref},
            {**body, "new_evidence": []},
            {**body, "claims": [{**claim, "evidence_atom_refs": []}]},
        ):
            assert (await client.post(path, json=invalid)).status_code == 422
        assert calls == []
        accepted = await client.post(path, json=body)
        assert accepted.status_code == 200, accepted.text
        assert accepted.headers["Cache-Control"] == "no-store"
        assert len(calls) == 1
        assert calls[0]["new_evidence"] == ((atom_ref, _ref(813), "站点名称：北辰示范站。"),)
        assert calls[0]["source_version_ref"] == _ref(812)
        assert calls[0]["segments"] is manager.segments

        from business_workbench.preview_io import MaterialContentReadError

        read_failure.append(MaterialContentReadError("source_preview_content_invalid"))
        failed = await client.post(path, json=body)
        assert failed.status_code == 503
        assert failed.json() == {"reason": "knowledge_environment_unavailable", "next_action": "refresh"}
        assert failed.headers["X-Trace-Id"] == "evaluation-helper-read-trace"
        read_failure[0] = ValueError("unexpected invariant failure")
        with pytest.raises(ValueError, match="unexpected invariant failure"):
            await client.post(path, json=body)


@pytest.mark.anyio
async def test_edit_retry_keeps_original_revision_and_confirmation_uses_current_account() -> None:
    """真实类型与编辑逻辑执行，存储替身只代替数据库；真实头部竞争另在 PostgreSQL 验证。"""
    contents: dict[str, bytes] = {}
    definition = _stored_definition(contents)
    actor_snapshot = CurrentUserAccessSnapshotV1(
        "user_test",
        "org_test",
        (),
        (),
        ("chat",),
        "session_test",
        _NOW,
        _NOW + timedelta(seconds=60),
        identity_source="workbench",
    )
    initial = EvaluationDefinitionStateV1(
        definition,
        None,
        actor_snapshot.user_account_ref,
        _NOW,
        None,
        None,
        None,
        definition.identity_digest,
        True,
        created_by_identity_source="workbench",
        confirmed_by_identity_source=None,
    )
    states = {definition.identity_digest: initial}
    repository = AsyncMock()
    repository.read_current.return_value = initial
    repository.read_definition.return_value = definition
    repository.read_state.side_effect = lambda **kwargs: states[kwargs["definition_digest"]]
    sample = next(item for item in definition.objects if item.kind is EvaluationObjectKindV1.SAMPLE)
    repository.read_content.return_value = EvaluationAuthorizedContentV1(
        contents[sample.content_digest], 7, _NOW + timedelta(seconds=5)
    )

    async def stage(
        prepared: PreparedEvaluationDatasetV1,
        *,
        organization_context_ref: str,
        predecessor_digest: str | None,
        created_by: str,
        created_by_identity_source: str,
    ) -> str:
        assert organization_context_ref == actor_snapshot.organization_context_ref
        assert predecessor_digest == definition.identity_digest
        assert created_by == actor_snapshot.user_account_ref
        assert created_by_identity_source == "workbench"
        assert len(prepared.objects) == 1
        result = prepared.definition.identity_digest
        states.setdefault(
            result,
            replace(
                initial,
                definition=prepared.definition,
                predecessor_digest=definition.identity_digest,
                current_draft_digest=result,
            ),
        )
        return result

    revoke_after_confirm = [False]

    async def confirm(
        *,
        space_ref: str,
        dataset_ref: str,
        definition_digest: str,
        actor: CurrentUserAccessSnapshotV1,
    ) -> str:
        nonlocal actor_snapshot
        assert space_ref == definition.space_ref
        assert dataset_ref == definition.dataset_ref
        assert actor == actor_snapshot
        digest = definition_digest
        states[digest] = replace(
            states[digest],
            confirmed_by=actor_snapshot.user_account_ref,
            confirmed_by_identity_source="workbench",
            published_at=_NOW,
            current_definition_digest=digest,
            current_draft_digest=None,
        )
        if revoke_after_confirm[0]:
            actor_snapshot = replace(actor_snapshot,
                effective_scope_refs=("chat", KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1))
        return digest

    repository.stage.side_effect, repository.confirm.side_effect = stage, confirm

    session_role = [AccountRole.MEMBER]
    public_scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    catalog = AsyncMock(scope=AsyncMock(return_value=public_scope))

    class Contexts:
        def contexts(self, _session: AccountSession) -> None:
            return None

        async def current_knowledge_access_snapshot(self, _context: object) -> CurrentUserAccessSnapshotV1:
            return actor_snapshot

    app = FastAPI()
    register_knowledge_routes(app, management=None, **route_identity_access_fixtures())
    now = [_NOW]
    register_evaluation_definition_routes(
        app,
        # 故障注入替身：Contexts 仅提供本例的账户快照，contexts 返回 None，省略真实账户上下文构造。
        contexts=cast(BusinessWorkbenchRequestContextProvider, Contexts()),
        management=EvaluationDefinitionManagement(
            EvaluationManagement(AsyncMock(), repository, catalog,
                utc_now=lambda: now[0], segments=AsyncMock())
        ),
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
            session_role[0],
            'csrf',
            1,
            1,
        )
        return await next_handler(request)

    path = (
        f"/business-workbench-api/v1/knowledge/spaces/{definition.space_ref}"
        f"/evaluation-definitions/{definition.dataset_ref}"
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        current = await client.get(path)
        assert current.status_code == 200 and "normalized_claim" not in current.text
        assert current.json()["dataset_role"] == "version_evaluation"
        endpoint = path + f"/samples/{sample.object_ref}"
        detail = await client.get(endpoint, params={"definition_digest": definition.identity_digest})
        assert detail.status_code == 200, detail.text
        assert detail.json()["selected_source_refs"] == [_ref(2)]
        assert detail.headers["Cache-Control"] == "no-store"
        repository.authorize_content.return_value = EvaluationContentAccessV1(
            sample.content_digest, 99, _NOW + timedelta(seconds=40)
        )
        reads = repository.read_definition.call_count, repository.read_content.call_count
        renewed = await client.get(endpoint + "/access", params={"definition_digest": definition.identity_digest})
        assert renewed.status_code == 200 and renewed.json()["access_revision"] == "99"
        assert renewed.json()["content_binding_digest"] == detail.json()["content_binding_digest"]
        assert "claims" not in renewed.text
        assert reads == (repository.read_definition.call_count, repository.read_content.call_count)
        assert detail.json()["expires_at"] == (_NOW + timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
        claims = [{"claim_ref": _ref(22), "text": "独立核对的标准事实", "numeric_tuple_ordinals": []}]
        body = {
            "definition_digest": definition.identity_digest,
            "query_text": "这份资料明确说明了哪些条件？",
            "claims": claims,
            "numeric_tuples": [],
            "query_route": "hybrid",
            "query_complexity": ["single_fact"],
        }
        actor_snapshot = replace(actor_snapshot, effective_scope_refs=("chat", KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1))
        session_role[0] = AccountRole.ORGANIZATION_ADMIN
        metadata_reads = repository.read_definition.await_count, repository.read_state.await_count
        for rejected in (
            await client.put(endpoint, json=body),
            await client.post(path + "/confirm", json={"definition_digest": definition.identity_digest}),
        ):
            assert rejected.status_code == 403 and rejected.json()["reason"] == "evaluation_content_unavailable"
        assert metadata_reads == (repository.read_definition.await_count, repository.read_state.await_count)
        repository.stage.assert_not_awaited()
        repository.confirm.assert_not_awaited()
        actor_snapshot = replace(actor_snapshot, effective_scope_refs=("chat", KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1))
        session_role[0] = AccountRole.PLATFORM_ADMIN
        unchanged = {
            **body,
            **{key: detail.json()[key] for key in ("query_text", "numeric_tuples", "query_route", "query_complexity")},
            "claims": [{key: item[key] for key in ("claim_ref", "text", "numeric_tuple_ordinals")}
                       for item in detail.json()["claims"]],
        }

        async def state_then_revoke(**kwargs: object) -> EvaluationDefinitionStateV1:
            nonlocal actor_snapshot
            identity = kwargs["definition_digest"]
            assert isinstance(identity, str)
            state = states[identity]
            actor_snapshot = replace(actor_snapshot,
                effective_scope_refs=("chat", KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1))
            return state

        repository.read_state.side_effect = state_then_revoke
        unchanged_result = await client.put(endpoint, json=unchanged)
        assert unchanged_result.status_code == 403
        assert unchanged_result.json()["reason"] == "evaluation_content_unavailable"
        repository.stage.assert_not_awaited()
        repository.read_state.side_effect = lambda **kwargs: states[kwargs["definition_digest"]]
        actor_snapshot = replace(actor_snapshot, effective_scope_refs=("chat", KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1))
        missing = await client.put(path + f"/samples/{_ref(999)}", json=body)
        assert missing.status_code == 404 and missing.json()["reason"] == "evaluation_sample_unavailable"
        repeated = await client.put(endpoint, json={**body, "claims": claims * 2})
        assert repeated.status_code == 422 and repeated.json()["reason"] == "evaluation_sample_edit_invalid"
        repository.stage.assert_not_called()
        first, retry = await client.put(endpoint, json=body), await client.put(endpoint, json=body)
        assert first.status_code == retry.status_code == 200, first.text
        assert first.json() == retry.json()
        digest = first.json()["definition_digest"]
        denied = await client.post(path + "/confirm", json={"definition_digest": digest, "actor": "someone_else"})
        assert denied.status_code == 422
        confirmed = await client.post(path + "/confirm", json={"definition_digest": digest})
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["confirmed_by"] == actor_snapshot.user_account_ref
        assert confirmed.json()["current_draft_digest"] is None
        async def downgrade_after_scope(**_kwargs: object) -> KnowledgeScopeV1:
            nonlocal actor_snapshot
            actor_snapshot = replace(actor_snapshot,
                effective_scope_refs=("chat", KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1))
            return public_scope

        catalog.scope.side_effect = downgrade_after_scope
        metadata_reads = repository.read_state.await_count
        revoked = await client.post(path + "/confirm", json={"definition_digest": digest})
        assert revoked.status_code == 403 and revoked.json()["reason"] == "evaluation_access_unavailable"
        assert repository.read_state.await_count == metadata_reads and repository.confirm.await_count == 1
        catalog.scope.side_effect = None
        actor_snapshot = replace(actor_snapshot, effective_scope_refs=("chat", KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1))

        revoke_after_confirm[0] = True
        rejected_result = await client.post(path + "/confirm", json={"definition_digest": digest})
        assert rejected_result.status_code == 403
        assert rejected_result.json()["reason"] == "evaluation_access_unavailable"
        assert states[digest].published_at == _NOW and repository.confirm.await_count == 2
        assert repository.read_state.await_count == metadata_reads
        revoke_after_confirm[0] = False
        actor_snapshot = replace(actor_snapshot, effective_scope_refs=("chat", KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1))
        repository.read_content.return_value = EvaluationAuthorizedContentV1(contents[sample.content_digest], 7, _NOW)
        expired = await client.get(endpoint, params={"definition_digest": definition.identity_digest})
        assert expired.status_code == 403 and "标准事实" not in expired.text
        repository.authorize_content.return_value = EvaluationContentAccessV1(sample.content_digest, 99, _NOW)
        denied_access = await client.get(endpoint + "/access", params={"definition_digest": definition.identity_digest})
        assert denied_access.status_code == 403
        now[0] = actor_snapshot.expires_at
        expired_confirmation = await client.post(path + "/confirm", json={"definition_digest": digest})
        assert expired_confirmation.status_code == 403
        assert expired_confirmation.json()["reason"] == "evaluation_access_unavailable"
        assert repository.confirm.call_count == 2


def test_sample_revision_rejects_identity_switch_before_authorized_content_read() -> None:
    """定义读取后若切换操作者，题目正文和保存均不得继续。"""
    contents: dict[str, bytes] = {}
    definition = _stored_definition(contents)
    sample = next(item for item in definition.objects if item.kind is EvaluationObjectKindV1.SAMPLE)
    actor = replace(asyncio.run(_request()), effective_scope_refs=(KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1,))
    repository = AsyncMock()
    switched = False

    async def read_definition(**_kwargs: object) -> object:
        nonlocal switched
        switched = True
        return definition

    repository.read_definition.side_effect = read_definition
    repository.read_content.return_value = EvaluationAuthorizedContentV1(
        contents[sample.content_digest], 1, actor.expires_at
    )
    async def switched_operator() -> CurrentUserAccessSnapshotV1:
        return replace(actor, user_account_ref="other_operator") if switched else actor

    with pytest.raises(KnowledgeContractError, match="evaluation_object_access_unavailable"):
        asyncio.run(
            revise_evaluation_sample(
                space_ref=definition.space_ref,
                dataset_ref=definition.dataset_ref,
                sample_ref=sample.object_ref,
                definition_digest=definition.identity_digest,
                query_text="这份资料明确说明了哪些条件？",
                claim_edits=((_ref(22), "独立核对的标准事实", ()),),
                numeric_tuples=(),
                query_route=KnowledgeQueryRoute.HYBRID,
                query_complexity=(EvaluationQueryComplexityV1.SINGLE_FACT,),
                definitions=repository,
                catalog=AsyncMock(scope=AsyncMock(return_value=
                    KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"))),
                current=switched_operator,
                utc_now=lambda: fixtures._NOW,
            )
        )
    repository.read_definition.assert_awaited_once()
    repository.read_content.assert_not_awaited()
    repository.stage.assert_not_awaited()


@pytest.mark.anyio
async def test_internal_development_draft_requires_current_source_access_and_new_dataset() -> None:
    """HTTP 只接来源选择；当前账户和来源权限由后端读取，重复引用不再写入。"""
    actor = await _definition_manager()
    world = _ContextWorld(media="docx")
    repository = AsyncMock()
    state: EvaluationDefinitionStateV1 | None = None
    now = [fixtures._NOW]
    current_calls = [0]
    changed_after: list[int | None] = [None]
    no_candidate = [False]

    async def segments(
        space_ref: str, materials: tuple[PreviewMaterialV1, ...], *, after: dict[str, int] | None = None
    ) -> tuple[EvaluationMaterialSegments, ...]:
        if no_candidate[0]:
            raise KnowledgeContractError("evaluation_preparation_no_candidate")
        body = fixtures._BODY
        return tuple(
            EvaluationMaterialSegments((EvaluationMaterialSegment(0, len(body.encode()), body),), None, 0)
            for _ in materials
        )

    async def read_current(**_kwargs: object) -> EvaluationDefinitionStateV1 | None:
        return state

    async def stage(
        prepared: PreparedEvaluationDatasetV1,
        *,
        organization_context_ref: str,
        predecessor_digest: str | None,
        created_by: str,
        created_by_identity_source: str,
    ) -> str:
        nonlocal state
        assert organization_context_ref == actor.organization_context_ref
        assert created_by == actor.user_account_ref and predecessor_digest is None
        assert created_by_identity_source == "workbench"
        assert prepared.definition.source_preparations[0].frozen_dataset_role == "internal_development"
        digest = prepared.definition.identity_digest
        if state is not None:
            assert not state.content_ready
            assert digest == state.definition.identity_digest
        state = EvaluationDefinitionStateV1(
            prepared.definition,
            None,
            created_by,
            fixtures._NOW,
            None,
            None,
            None,
            digest,
            True,
            created_by_identity_source="workbench",
            confirmed_by_identity_source=None,
        )
        return digest

    repository.read_current.side_effect = read_current
    repository.stage.side_effect = stage
    repository.read_state.side_effect = lambda **_kwargs: state

    class Contexts:
        def contexts(self, _session: AccountSession) -> None:
            return None

        async def current_knowledge_access_snapshot(self, _context: object) -> CurrentUserAccessSnapshotV1:
            current_calls[0] += 1
            if changed_after[0] is not None and current_calls[0] > changed_after[0]:
                return replace(actor, user_account_ref="another_user")
            return actor

    app = FastAPI()
    register_knowledge_routes(app, management=None, **route_identity_access_fixtures())
    management = EvaluationManagement(AsyncMock(), repository, world, utc_now=lambda: now[0], segments=segments)
    register_evaluation_definition_routes(
        app,
        # 故障注入替身：Contexts 仅提供本例的账户快照，contexts 返回 None，省略真实账户上下文构造。
        contexts=cast(BusinessWorkbenchRequestContextProvider, Contexts()),
        management=EvaluationDefinitionManagement(management),
    )

    @app.middleware("http")
    async def authenticated(request: Request, next_handler: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.workbench_session = AccountSession(
            'session',
            actor.user_account_ref,
            'admin',
            'authority',
            1,
            1,
            'org_test',
            'fixture-dept',
            AccountRole.ORGANIZATION_ADMIN,
            'csrf',
            1,
            1,
        )
        return await next_handler(request)

    path = f"/business-workbench-api/v1/knowledge/spaces/{fixtures._ref(1)}/internal-development-drafts"
    source_refs = [world.preparations[0].source_version_ref]
    body = {
        "request_ref": fixtures._ref(610),
        "dataset_ref": fixtures._ref(611),
        "source_version_refs": source_refs,
        "data_basis": "synthetic",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        forged = await client.post(path, json={**body, "created_by": "forged"})
        assert forged.status_code == 422
        duplicate = await client.post(path, json={**body, "source_version_refs": source_refs * 2})
        assert duplicate.status_code == 422
        assert (await client.post(path, json={**body, "maximum_samples_per_source": 4})).status_code == 422
        no_candidate[0] = True
        rejected = await client.post(path, json=body)
        assert rejected.status_code == 422
        assert rejected.json()["submission_state"] == "not_written"
        assert repository.stage.call_count == 0
        no_candidate[0] = False
        first = await client.post(path, json=body)
        assert first.status_code == 201, first.text
        assert first.json()["dataset_role"] == "internal_development"
        assert first.json()["confirmed_at"] is None
        assert first.json()["current_definition_digest"] is None
        assert first.json()["current_draft_digest"] == first.json()["definition_digest"]
        assert state is not None
        state = replace(state, content_ready=False)
        now[0] = fixtures._NOW + timedelta(seconds=5)
        wrong_request = await client.post(path, json={**body, "request_ref": fixtures._ref(612)})
        assert wrong_request.status_code == 409
        assert repository.stage.call_count == 1
        no_candidate[0] = True
        incomplete = await client.post(path, json=body)
        assert incomplete.status_code == 422
        assert incomplete.json()["submission_state"] is None
        assert repository.stage.call_count == 1
        no_candidate[0] = False
        resumed = await client.post(path, json=body)
        assert resumed.status_code == 201, resumed.text
        assert resumed.json()["definition_digest"] == first.json()["definition_digest"]
        assert resumed.json()["content_ready"] is True
        assert repository.stage.call_count == 2
        assert (await client.post(path, json=body)).status_code == 409
        assert repository.stage.call_count == 2
        state = None
        current_calls[0] = 0
        changed_after[0] = 1
        changed = await client.post(path, json={**body, "dataset_ref": fixtures._ref(615)})
        assert changed.status_code == 403
        assert changed.json()["reason"] == "evaluation_access_unavailable"
        assert repository.stage.call_count == 2
        changed_after[0] = None
        now[0] = actor.expires_at
        expired = await client.post(path, json={**body, "dataset_ref": fixtures._ref(612)})
        assert expired.status_code == 403
        assert expired.json()["reason"] == "evaluation_access_unavailable"
        assert "测试资料" not in expired.text and repository.stage.call_count == 2
        now[0] = fixtures._NOW
        world.sources[0]["rights_expires_at"] = "2026-09-06T00:00:00.000000Z"
        expired_source = await client.post(path, json={**body, "dataset_ref": fixtures._ref(613)})
        assert expired_source.status_code == 403
        assert expired_source.json()["reason"] == "evaluation_content_unavailable"
        assert "测试资料" not in expired_source.text and repository.stage.call_count == 2
        management.sources = AsyncMock(scope=AsyncMock(return_value=
            KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")))
        metadata_reads = repository.read_current.await_count
        denied = await client.post(path, json={**body, "dataset_ref": fixtures._ref(614)})
        assert denied.status_code == 403 and denied.json()["reason"] == "evaluation_content_unavailable"
        assert repository.read_current.await_count == metadata_reads
        assert "测试资料" not in denied.text and repository.stage.call_count == 2


def test_internal_development_draft_reads_multiple_current_sources_under_one_identity() -> None:
    """一次草稿覆盖多份当前资料，所有来源仍由同一操作者逐次授权读取。"""
    actor = asyncio.run(_definition_manager())
    world = _ContextWorld(media="docx")
    for index, row in enumerate(world.catalog):
        if (
            row.record_kind == "canonical_document"
            and row.to_object()["source_version_ref"] == world.preparations[1].source_version_ref
        ):
            changed = dict(row.to_object())
            source_identity = changed["source_identity"]
            assert isinstance(source_identity, dict)
            changed["source_identity"] = {**source_identity, "object_digest_hex": "9" * 64}
            world.catalog[index] = fixtures._row(row.record_kind, row.record_ref, changed)
    repository = AsyncMock()
    captured: list[PreparedEvaluationDatasetV1] = []
    switch_during_read = [False]
    session_changed = [False]

    async def segments(
        space_ref: str, materials: tuple[PreviewMaterialV1, ...], *, after: dict[str, int] | None = None
    ) -> tuple[EvaluationMaterialSegments, ...]:
        body = fixtures._BODY
        session_changed[0] = switch_during_read[0]
        return tuple(
            EvaluationMaterialSegments((EvaluationMaterialSegment(0, len(body.encode()), body),), None, 0)
            for _ in materials
        )

    async def stage(prepared: PreparedEvaluationDatasetV1, **_kwargs: object) -> str:
        captured.append(prepared)
        return prepared.definition.identity_digest

    repository.read_current.return_value = None
    repository.stage.side_effect = stage
    repository.read_state.side_effect = lambda **_kwargs: EvaluationDefinitionStateV1(
        captured[-1].definition,
        None,
        actor.user_account_ref,
        fixtures._NOW,
        None,
        None,
        None,
        captured[-1].definition.identity_digest,
        True,
        created_by_identity_source="workbench",
        confirmed_by_identity_source=None,
    )
    versions = tuple(sorted(item.source_version_ref for item in world.preparations))
    async def current_operator() -> CurrentUserAccessSnapshotV1:
        return replace(actor, auth_session_ref="different_session") if session_changed[0] else actor

    state = asyncio.run(
        create_internal_development_draft(
            request_ref=fixtures._ref(720),
            space_ref=fixtures._ref(1),
            dataset_ref=fixtures._ref(721),
            source_version_refs=versions,
            data_basis="synthetic",
            definitions=repository,
            catalog=world,
            current=current_operator,
            utc_now=lambda: fixtures._NOW,
            segments=segments,
        )
    )
    assert state.content_ready and len(captured) == 1
    definition = captured[0].definition
    assert {item.source_version_ref for item in definition.source_preparations} == set(versions)
    assert {item.frozen_dataset_role for item in definition.source_preparations} == {"internal_development"}
    assert len([item for item in definition.objects if item.kind is EvaluationObjectKindV1.SAMPLE]) == 2
    switch_during_read[0] = True

    with pytest.raises(KnowledgeContractError, match="evaluation_dataset_actor_changed"):
        asyncio.run(
            create_internal_development_draft(
                request_ref=fixtures._ref(720),
                space_ref=fixtures._ref(1),
                dataset_ref=fixtures._ref(721),
                source_version_refs=versions,
                data_basis="synthetic",
                definitions=repository,
                catalog=world,
                current=current_operator,
                utc_now=lambda: fixtures._NOW,
                segments=segments,
            )
        )
    assert session_changed[0] and len(captured) == 1


def test_positive_case_adds_only_authorized_full_fragment_and_requires_current_head() -> None:
    """补题所选文本必须为当前原材料的完整片段；双原子标准和草稿 CAS 均由真链核验。"""

    async def scenario() -> None:
        world = _ContextWorld(media="docx")
        actor = await _definition_manager()
        version = world.preparations[0].source_version_ref
        first = next(
            row
            for row in world.catalog
            if row.record_kind == "material" and row.to_object()["source_version_ref"] == version
        )
        binding = next(
            row
            for row in world.catalog
            if row.record_kind == "material_acl_binding" and row.record_ref == first.record_ref
        )
        first_text = fixtures._BODY
        second_text = "站点名称：北辰示范站。"
        second_ref = fixtures._ref(870)
        second = dict(first.to_object())
        second["material_ref"] = second_ref
        second["content_digest_hex"] = sha256(second_text.encode()).hexdigest()
        metadata_value = second["metadata"]
        assert isinstance(metadata_value, dict)
        metadata = dict(metadata_value)
        parent_value = metadata["parent_locator"]
        assert isinstance(parent_value, dict)
        parent = dict(parent_value)
        parent["node_path"] = ["document", "text-000002"]
        parent["byte_range"] = {
            "start_byte": len(first_text.encode()),
            "end_byte_exclusive": len(first_text.encode()) + len(second_text.encode()),
        }
        metadata["parent_locator"] = parent
        second["metadata"] = metadata
        binding_value = {**binding.to_object(), "material_ref": second_ref}
        world.catalog.extend(
            (
                fixtures._row("material", second_ref, second),
                fixtures._row("material_acl_binding", second_ref, binding_value),
            )
        )
        for index, row in enumerate(world.catalog):
            if row.record_kind == "canonical_document" and row.to_object()["source_version_ref"] == version:
                world.catalog[index] = fixtures._row(
                    row.record_kind,
                    row.record_ref,
                    {**row.to_object(), "size_bytes": len(first_text.encode()) + len(second_text.encode())},
                )
        by_material = {first.record_ref: first_text, second_ref: second_text}

        async def segments(
            space_ref: str, materials: tuple[PreviewMaterialV1, ...], *, after: dict[str, int] | None = None
        ) -> tuple[EvaluationMaterialSegments, ...]:
            return tuple(
                EvaluationMaterialSegments(
                    (
                        EvaluationMaterialSegment(
                            0,
                            len(by_material[item.material_ref].encode()),
                            by_material[item.material_ref],
                        ),
                    ),
                    None,
                    0,
                )
                for item in materials
            )

        preparations = (replace(world.preparations[0], frozen_dataset_role="internal_development"),)
        context = await EvaluationDatasetContextReaderV1(catalog=world, utc_now=lambda: fixtures._NOW).read(
            space_ref=fixtures._ref(1),
            scope=fixtures._request().knowledge_scope,
            current_access=_request,
            dataset_role="internal_development",
            source_preparations=preparations,
            counterpart_dataset_bindings=(),
        )
        page = await read_evaluation_source_page(
            catalog=world,
            space_ref=fixtures._ref(1),
            source_version_ref=version,
            scope=fixtures._request().knowledge_scope,
            current=_request,
            utc_now=lambda: fixtures._NOW,
            dataset_role="internal_development",
            only_material_refs=frozenset({first.record_ref}),
            segments=segments,
        )
        assert len(page.evidence) == 1
        serial = count(900)
        base = draft_evaluation_dataset_v1(
            dataset_ref=fixtures._ref(871),
            evidence=page.evidence,
            context=context,
            preparations=preparations,
            identity_source="workbench",
            user_account_ref=actor.user_account_ref,
            organization_context_ref=actor.organization_context_ref,
            created_at=fixtures._NOW,
            new_ref=lambda: fixtures._ref(next(serial)),
            data_basis="synthetic",
        )
        atom_ref = next(
            item.object_ref for item in base.definition.objects if item.kind is EvaluationObjectKindV1.EVIDENCE_ATOM
        )
        new_atom_ref = fixtures._ref(872)
        state = EvaluationDefinitionStateV1(
            base.definition,
            None,
            actor.user_account_ref,
            fixtures._NOW,
            None,
            None,
            None,
            base.definition.identity_digest,
            True,
            created_by_identity_source="workbench",
            confirmed_by_identity_source=None,
        )
        states = {base.definition.identity_digest: state}
        contents = dict(base.objects)
        repository = AsyncMock()
        repository.read_state.side_effect = lambda **kwargs: states[kwargs["definition_digest"]]

        async def read_content(*, reference: object, **_kwargs: object) -> EvaluationAuthorizedContentV1:
            assert hasattr(reference, "content_digest")
            return EvaluationAuthorizedContentV1(
                contents[reference.content_digest], 1, fixtures._NOW + timedelta(minutes=1)
            )

        async def stage(prepared: PreparedEvaluationDatasetV1, **kwargs: object) -> str:
            assert kwargs["predecessor_digest"] == base.definition.identity_digest
            contents.update(prepared.objects)
            digest = prepared.definition.identity_digest
            states[digest] = replace(
                state,
                definition=prepared.definition,
                predecessor_digest=base.definition.identity_digest,
                current_draft_digest=digest,
            )
            return digest

        repository.read_content.side_effect = read_content
        repository.stage.side_effect = stage
        clock = [fixtures._NOW]

        async def append(
            exact_text: str,
            current_operator: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]] = _definition_manager,
        ) -> EvaluationDefinitionStateV1:
            return await add_development_positive_sample(
                space_ref=fixtures._ref(1),
                dataset_ref=fixtures._ref(871),
                definition_digest=base.definition.identity_digest,
                sample_ref=fixtures._ref(873),
                query_text="北辰示范站的资料记录了什么？",
                source_version_ref=version,
                existing_evidence_atom_refs=(atom_ref,),
                new_evidence=((new_atom_ref, second_ref, exact_text),),
                claims=(
                    {
                        "claim_ref": fixtures._ref(874),
                        "normalized_claim": "资料中的站名为北辰示范站",
                        "required_evidence_atom_refs": sorted((atom_ref, new_atom_ref)),
                        "numeric_tuple_ordinals": [],
                    },
                ),
                numeric_tuples=(),
                query_route=KnowledgeQueryRoute.HYBRID,
                query_complexity=(EvaluationQueryComplexityV1.MULTI_GROUP,),
                definitions=repository,
                catalog=world,
                current=current_operator,
                utc_now=lambda: clock[0],
                segments=segments,
            )

        with pytest.raises(KnowledgeContractError, match="evaluation_development_case_evidence_invalid"):
            await append("北辰示范站")
        assert repository.stage.call_count == 0
        result = await append(second_text)
        assert result.content_ready and repository.stage.call_count == 1
        sample_raw = next(
            raw for raw in contents.values() if b'"sample_ref"' in raw and fixtures._ref(873).encode() in raw
        )
        sample = json.loads(sample_raw)
        assert sample["gold_generation_fixture"] == {"evidence_atom_refs": sorted((atom_ref, new_atom_ref))}
        assert sample["acceptable_evidence_bundles"][0]["required_groups"][0]["minimum_match_count"] == 2
        atom_rows = read_evaluation_manifest_v1(result.definition.manifest_canonical_bytes)["evidence_atoms"]
        assert isinstance(atom_rows, list) and len(atom_rows) == 2
        states[base.definition.identity_digest] = replace(state, current_draft_digest="sha256:" + "f" * 64)
        with pytest.raises(KnowledgeContractError, match="evaluation_development_case_revision_conflict"):
            await append(second_text)
        assert repository.stage.call_count == 1
        states[base.definition.identity_digest] = state
        switched = False

        async def read_then_switch(**kwargs: object) -> EvaluationAuthorizedContentV1:
            nonlocal switched
            result = await read_content(reference=kwargs["reference"])
            switched = True
            return result

        async def switching_operator() -> CurrentUserAccessSnapshotV1:
            return replace(actor, user_account_ref="another_operator") if switched else actor

        repository.read_content.side_effect = read_then_switch
        with pytest.raises(KnowledgeContractError, match="evaluation_dataset_actor_changed"):
            await append(second_text, switching_operator)
        assert switched and repository.stage.call_count == 1
        repository.read_content.side_effect = read_content
        state_reads = 0
        expiry_at = [actor.expires_at]

        async def expire_after_refresh(**kwargs: object) -> EvaluationDefinitionStateV1:
            nonlocal state_reads
            state_reads += 1
            digest = kwargs["definition_digest"]
            assert isinstance(digest, str)
            if state_reads == 2:
                clock[0] = expiry_at[0]
            return states[digest]

        repository.read_state.side_effect = expire_after_refresh
        with pytest.raises(KnowledgeContractError, match="user_access_snapshot_unavailable"):
            await append(second_text)
        assert state_reads == 2 and repository.stage.call_count == 1
        state_reads = 0
        clock[0] = fixtures._NOW
        expiry_at[0] = fixtures._NOW + timedelta(seconds=5)
        world.sources[0]["rights_expires_at"] = expiry_at[0].isoformat().replace("+00:00", "Z")
        with pytest.raises(KnowledgeContractError, match="evaluation_object_access_unavailable"):
            await append(second_text)
        assert state_reads == 2 and repository.stage.call_count == 1
        repository.read_state.side_effect = lambda **kwargs: states[kwargs["definition_digest"]]
        clock[0] = fixtures._NOW
        world.sources[0]["rights_expires_at"] = "2026-01-01T00:00:00.000000Z"
        with pytest.raises((KnowledgeContractError, MaterialPreviewError)):
            await append(second_text)
        assert repository.stage.call_count == 1

    asyncio.run(scenario())


def test_development_refusal_cases_reuse_current_authorized_sources_and_draft_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同版本多对象的拒答题保留完整来源记录，并复用当前授权。"""
    actor = asyncio.run(_definition_manager())
    world = _ContextWorld(media="docx")
    for index, row in enumerate(world.catalog):
        if (
            row.record_kind == "canonical_document"
            and row.to_object()["source_version_ref"] == world.preparations[1].source_version_ref
        ):
            changed = dict(row.to_object())
            source_identity = changed["source_identity"]
            assert isinstance(source_identity, dict)
            changed["source_identity"] = {**source_identity, "object_digest_hex": "9" * 64}
            world.catalog[index] = fixtures._row(row.record_kind, row.record_ref, changed)
    first_version = world.preparations[0].source_version_ref
    first_material = next(
        row
        for row in world.catalog
        if row.record_kind == "material" and row.to_object()["source_version_ref"] == first_version
    )
    first_document = next(
        row
        for row in world.catalog
        if row.record_kind == "canonical_document" and row.to_object()["source_version_ref"] == first_version
    )
    first_binding = next(
        row
        for row in world.catalog
        if row.record_kind == "material_acl_binding" and row.record_ref == first_material.record_ref
    )
    extra_material_ref, extra_document_ref, extra_object_ref = (fixtures._ref(value) for value in (900, 901, 902))
    material = {
        **first_material.to_object(),
        "material_ref": extra_material_ref,
        "canonical_document_ref": extra_document_ref,
    }
    first_document_body = first_document.to_object()
    source_identity = first_document_body["source_identity"]
    assert isinstance(source_identity, dict)
    document = {
        **first_document_body,
        "canonical_document_ref": extra_document_ref,
        "source_identity": {**source_identity, "source_object_ref": extra_object_ref, "object_digest_hex": "8" * 64},
    }
    binding = {**first_binding.to_object(), "material_ref": extra_material_ref}
    world.catalog.extend(
        (
            fixtures._row("material", extra_material_ref, material),
            fixtures._row("canonical_document", extra_document_ref, document),
            fixtures._row("material_acl_binding", extra_material_ref, binding),
        )
    )
    repository = AsyncMock()
    content: dict[str, bytes] = {}
    states: dict[str, EvaluationDefinitionStateV1] = {}
    current_state: list[EvaluationDefinitionStateV1 | None] = [None]
    partial_once = [False]

    async def segments(
        space_ref: str, materials: tuple[PreviewMaterialV1, ...], *, after: dict[str, int] | None = None
    ) -> tuple[EvaluationMaterialSegments, ...]:
        body = fixtures._BODY
        return tuple(
            EvaluationMaterialSegments((EvaluationMaterialSegment(0, len(body.encode()), body),), None, 0)
            for _ in materials
        )

    async def stage(
        prepared: PreparedEvaluationDatasetV1,
        *,
        predecessor_digest: str | None,
        created_by: str,
        created_by_identity_source: str,
        organization_context_ref: str,
    ) -> str:
        assert predecessor_digest == (
            None if prepared.base_definition is None else prepared.base_definition.identity_digest
        )
        assert (created_by, created_by_identity_source, organization_context_ref) == (
            actor.user_account_ref,
            "workbench",
            actor.organization_context_ref,
        )
        definition = prepared.definition
        interrupted = partial_once[0]
        partial_once[0] = False
        if not interrupted:
            for digest, raw in prepared.objects.items():
                content[digest] = raw
        if definition.identity_digest in states:
            saved = states[definition.identity_digest]
            assert saved.definition.canonical_bytes == definition.canonical_bytes
            assert saved.predecessor_digest == predecessor_digest
            assert (saved.created_by_identity_source, saved.created_by) == (created_by_identity_source, created_by)
        state = EvaluationDefinitionStateV1(
            definition,
            predecessor_digest,
            created_by,
            fixtures._NOW,
            None,
            None,
            None,
            definition.identity_digest,
            not interrupted,
            created_by_identity_source="workbench",
            confirmed_by_identity_source=None,
        )
        states[definition.identity_digest] = state
        for digest, previous in states.items():
            states[digest] = replace(previous, current_draft_digest=definition.identity_digest)
        current_state[0] = state
        return definition.identity_digest

    repository.stage.side_effect = stage
    repository.read_current.side_effect = lambda **_kwargs: current_state[0]
    repository.read_state.side_effect = lambda **kwargs: states[kwargs["definition_digest"]]
    repository.read_content.side_effect = lambda **kwargs: EvaluationAuthorizedContentV1(
        content[kwargs["reference"].content_digest], 1, actor.expires_at
    )
    versions = tuple(sorted(item.source_version_ref for item in world.preparations))
    initial = asyncio.run(
        create_internal_development_draft(
            request_ref=fixtures._ref(730),
            space_ref=fixtures._ref(1),
            dataset_ref=fixtures._ref(731),
            source_version_refs=versions,
            data_basis="synthetic",
            definitions=repository,
            catalog=world,
            current=_definition_manager,
            utc_now=lambda: fixtures._NOW,
            segments=segments,
        )
    )
    context = asyncio.run(
        EvaluationDatasetContextReaderV1(catalog=world, utc_now=lambda: fixtures._NOW).read(
            space_ref=fixtures._ref(1),
            scope=fixtures._request().knowledge_scope,
            current_access=_request,
            dataset_role="internal_development",
            source_preparations=initial.definition.source_preparations,
            counterpart_dataset_bindings=(),
        )
    )

    switched = False

    class SwitchingContextReader:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def read(
            self, *, current_access: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]], **_kwargs: object
        ) -> EvaluationDatasetContextV1:
            nonlocal switched
            await current_access()
            switched = True
            return context

    async def switching_operator() -> CurrentUserAccessSnapshotV1:
        return replace(actor, user_account_ref="another_operator") if switched else actor

    staged = repository.stage.call_count
    with monkeypatch.context() as patcher:
        patcher.setattr(definition_application, "EvaluationDatasetContextReaderV1", SwitchingContextReader)
        with pytest.raises(KnowledgeContractError, match="evaluation_dataset_actor_changed"):
            asyncio.run(
                add_development_refusal_sample(
                    space_ref=fixtures._ref(1),
                    dataset_ref=fixtures._ref(731),
                    definition_digest=initial.definition.identity_digest,
                    sample_ref=fixtures._ref(732),
                    query_text="资料没有记录的校准日期是哪天？",
                    case_kind="no_answer",
                    source_version_refs=versions[:1],
                    retrieval_evidence_atom_refs=(),
                    definitions=repository,
                    catalog=world,
                    current=switching_operator,
                    utc_now=lambda: fixtures._NOW,
                )
            )
    assert switched and repository.stage.call_count == staged
    partial_once[0] = True
    relevant_atom_ref = next(
        item.object_ref
        for item in initial.definition.objects
        if item.kind is EvaluationObjectKindV1.EVIDENCE_ATOM and versions[0] in item.source_version_refs
    )
    other_source_atom_ref = next(
        item.object_ref
        for item in initial.definition.objects
        if item.kind is EvaluationObjectKindV1.EVIDENCE_ATOM and versions[1] in item.source_version_refs
    )
    staged = repository.stage.call_count
    with pytest.raises(KnowledgeContractError, match="evaluation_development_case_evidence_invalid"):
        asyncio.run(
            add_development_refusal_sample(
                space_ref=fixtures._ref(1),
                dataset_ref=fixtures._ref(731),
                definition_digest=initial.definition.identity_digest,
                sample_ref=fixtures._ref(732),
                query_text="资料没有记录的校准日期是哪天？",
                case_kind="no_answer",
                source_version_refs=versions[:1],
                retrieval_evidence_atom_refs=(other_source_atom_ref,),
                definitions=repository,
                catalog=world,
                current=_definition_manager,
                utc_now=lambda: fixtures._NOW,
            )
        )
    assert repository.stage.call_count == staged

    async def submit_no_answer(query_text: str = "资料没有记录的校准日期是哪天？") -> EvaluationDefinitionStateV1:
        return await add_development_refusal_sample(
            space_ref=fixtures._ref(1),
            dataset_ref=fixtures._ref(731),
            definition_digest=initial.definition.identity_digest,
            sample_ref=fixtures._ref(732),
            query_text=query_text,
            case_kind="no_answer",
            source_version_refs=versions[:1],
            retrieval_evidence_atom_refs=(relevant_atom_ref,),
            definitions=repository,
            catalog=world,
            current=_definition_manager,
            utc_now=lambda: fixtures._NOW,
        )

    with monkeypatch.context() as patcher:
        patcher.setattr(repository.stage, "side_effect", lambda *_args, **_kwargs: initial.definition.identity_digest)
        with pytest.raises(KnowledgeContractError, match="evaluation_definition_saved_identity_mismatch"):
            asyncio.run(submit_no_answer())

    partial = asyncio.run(submit_no_answer())
    assert not partial.content_ready
    assert current_state[0] is not None and current_state[0].current_draft_digest == partial.definition.identity_digest
    writes = repository.stage.call_count
    with pytest.raises(KnowledgeContractError, match="evaluation_development_case_revision_conflict"):
        asyncio.run(submit_no_answer("改动后的另一道题？"))
    assert repository.stage.call_count == writes
    pending = states[partial.definition.identity_digest]
    states[partial.definition.identity_digest] = replace(pending, created_by="another_user")
    with pytest.raises(KnowledgeContractError, match="evaluation_development_case_revision_conflict"):
        asyncio.run(submit_no_answer())
    assert repository.stage.call_count == writes
    states[partial.definition.identity_digest] = pending
    no_answer = asyncio.run(submit_no_answer())
    assert no_answer.content_ready and no_answer.definition.identity_digest == partial.definition.identity_digest
    assert repository.stage.call_count == writes + 1
    completed_retry = asyncio.run(submit_no_answer())
    assert completed_retry.definition.identity_digest == no_answer.definition.identity_digest
    assert len(states) == 2
    assert repository.stage.call_count == writes + 1
    original_state = states[initial.definition.identity_digest]
    states[initial.definition.identity_digest] = replace(original_state, current_draft_digest="sha256:" + "f" * 64)
    with pytest.raises(KnowledgeContractError, match="evaluation_development_case_revision_conflict"):
        asyncio.run(submit_no_answer())
    assert repository.stage.call_count == writes + 1
    states[initial.definition.identity_digest] = original_state
    no_answer_manifest = json.loads(no_answer.definition.manifest_canonical_bytes)
    no_answer_assignment = next(
        item
        for item in no_answer_manifest["split_and_near_duplicate_result"]["assignments"]
        if item["sample_ref"] == fixtures._ref(732)
    )
    assert no_answer_assignment["source_object_refs"] == sorted(
        (world.preparations[0].source_object_ref, extra_object_ref)
    )
    ambiguous = asyncio.run(
        add_development_refusal_sample(
            space_ref=fixtures._ref(1),
            dataset_ref=fixtures._ref(731),
            definition_digest=no_answer.definition.identity_digest,
            sample_ref=fixtures._ref(733),
            query_text="相同标识对应哪份资料？",
            case_kind="source_ambiguity",
            source_version_refs=versions,
            retrieval_evidence_atom_refs=(),
            definitions=repository,
            catalog=world,
            current=_definition_manager,
            utc_now=lambda: fixtures._NOW,
        )
    )
    initial_samples = sum(item.kind is EvaluationObjectKindV1.SAMPLE for item in initial.definition.objects)
    assert sum(item.kind is EvaluationObjectKindV1.SAMPLE for item in ambiguous.definition.objects) == (
        initial_samples + 2
    )
    negative = {
        item.object_ref: json.loads(content[item.content_digest])
        for item in ambiguous.definition.objects
        if item.object_ref in {fixtures._ref(732), fixtures._ref(733)}
    }
    assert negative[fixtures._ref(732)]["expected_retrieval_status"] == "sufficient"
    assert negative[fixtures._ref(732)]["expected_answer_reason_code"] == "no_acceptable_evidence_bundle"
    assert negative[fixtures._ref(733)]["expected_retrieval_reason_code"] == "authorized_identifier_ambiguous"
    assert negative[fixtures._ref(733)]["expected_answer_reason_code"] == "authorized_identifier_ambiguous"
    assert negative[fixtures._ref(732)]["claims"] == []
    assert negative[fixtures._ref(732)]["relevance_grades"] == {relevant_atom_ref: 3}
    assert negative[fixtures._ref(732)]["acceptable_evidence_bundles"][0]["required_groups"][0][
        "acceptable_atom_refs"
    ] == [relevant_atom_ref]
    assert negative[fixtures._ref(732)]["gold_generation_fixture"] == {"evidence_atom_refs": [relevant_atom_ref]}
    assert "generation_with_gold_evidence" in negative[fixtures._ref(732)]["axis_codes"]
    assert negative[fixtures._ref(733)]["claims"] == []
    assert negative[fixtures._ref(733)]["gold_generation_fixture"] is None
    assert "generation_with_gold_evidence" not in negative[fixtures._ref(733)]["axis_codes"]
    assert negative[fixtures._ref(733)]["acceptable_evidence_bundles"] == []
    assert all(item["scope_binding"]["authorization_expectation"] == "allow" for item in negative.values())
    selected_source_ref = next(
        str(item["source_ref"]) for item in world.sources if item["source_version_ref"] == versions[0]
    )
    assert negative[fixtures._ref(732)]["scope_binding"]["selected_source_refs"] == [selected_source_ref]
    assert negative[fixtures._ref(733)]["scope_binding"]["selected_source_refs"] == []
