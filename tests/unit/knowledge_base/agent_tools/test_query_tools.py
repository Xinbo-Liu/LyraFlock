"""知识能力返回观察后由同一模型继续补查，回归来源范围、重新授权和非枚举自然答复。"""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta

import pytest
from pydantic import JsonValue, TypeAdapter

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.evidence import KnowledgeConflictCandidateV1, KnowledgeSourceConflictV1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_request import KnowledgeQueryRequest
from agent_contracts.knowledge.query_result import (
    KnowledgeMissingActiveVersionV1,
    KnowledgeQueryEnvelopeV1,
    KnowledgeQueryResult,
    KnowledgeResultReason,
)
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeReauthorizationResultV1,
)
from agent_contracts.knowledge.tooling import KnowledgeToolAccessDenied, KnowledgeToolContext, KnowledgeToolRuntime
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, bind_dispatch_recorder
from agent_contracts.runtime.native_model import MessageRole, ModelRequest
from agent_contracts.tasks.models import TaskFinish, TaskObservation
from agent_contracts.tasks.sources import EvidenceSourceBinding
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.tasks.authorization import (
    TaskExecutionAuthorization,
    TaskKnowledgeAuthorization,
    task_identity_reference,
    task_owner,
)
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskAuthorizationUnavailable,
    TaskDependencyUnavailable,
)
from app.application.tasks.models import TaskOrigin, TaskState
from app.application.tasks.observation_projection import ModelObservation
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.composition.knowledge_tools import build_knowledge_task_tool
from app.schemas.context import TrustedContext, conversation_owner_partition_ref
from knowledge_base.application.agent_tools.evidence import search_disambiguation_observation
from knowledge_base.application.agent_tools.tools import KnowledgeAgentTool
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryCatalogRecordV1
from knowledge_base.ports.query import QueryPreflightV1
from tests.identity_access_test_support import build_test_trusted_context
from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _Auth, _Query, _uuid, _values
from tests.unit.knowledge_base.agent_tools.reading_support import (
    _ReaderIdentity,
    _ReadingWorld,
    _setup,
    _TwoSourceReadingWorld,
)
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _ref, _request, _World
from tests.unit.tasks.identity_support import CredentialReader, TaskAuthority, WorkbenchTaskAuthority, identity_service
from tests.unit.tasks.support import Clock, MemoryStore, ScriptModel, ScriptResult, native_tool_turn, task_answer_turns

_OBSERVATION = TypeAdapter(ModelObservation)


def _tool_reply(request: ModelRequest, tool_ref: str) -> str:
    """读取本轮完整消息中指定工具最近一次的原生返回。"""
    return next(
        message.content_text
        for message in reversed(request.messages)
        if message.role is MessageRole.TOOL and message.tool_ref == tool_ref
    )


def _observation_reply(request: ModelRequest, tool_ref: str) -> ModelObservation:
    """按工具返回的 JSON 校验模型投影，持久证据保留独立合同。"""
    return _OBSERVATION.validate_json(_tool_reply(request, tool_ref))


class _InsufficientFirstQuery(_Query):
    """保留真实查询返回对象校验，首次明确无证据，第二次提供原来源。"""

    def __init__(self) -> None:
        """查询替身没有生成或答案拼装能力。"""
        super().__init__(change_before_write=False)
        self.calls = 0

    async def query(self, request: KnowledgeQueryRequest) -> KnowledgeQueryEnvelopeV1:
        """用独立不足结果要求模型消费观察，不能由批次完成冒称任务完成。"""
        self.calls += 1
        envelope = await super().query(request)
        if self.calls > 1:
            return envelope
        reason = KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE
        return KnowledgeQueryEnvelopeV1(
            replace(
                envelope.result,
                reason=reason,
                evidence_bundle=None,
                generation_input=None,
                authorized_disambiguation_options=(),
            ),
            None,
        )

    async def reauthorize(
        self,
        request: FinalizationReauthorizationRequestV1
        | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
    ) -> KnowledgeReauthorizationResultV1:
        """新任务读端授权是独立短调用，测试返回必须遵守真实 caller_deadline 合同。"""
        result = await super().reauthorize(request)
        assert result.authorization_expiry is not None
        return replace(
            result,
            authorization_expiry=min(
                result.authorization_expiry, request.caller_deadline.expires_at, request.user_access_snapshot.expires_at
            ),
        )


@pytest.mark.parametrize(("conversation", "message"), [
    (None, "msg_read"), ("conv_read", None), (None, None),
    ("", "msg_read"), ("conv_read", "invalid message"),
])
def test_search_rejects_invalid_association_before_dispatch(
    conversation: str | None, message: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """会话或用户消息标识缺失、格式无效时，既不登记外部调用，也不执行知识查询。"""
    read, context, runtime = _setup(_ReadingWorld(nodes=1))
    tool = build_knowledge_task_tool("search", runtime, read.authorization)
    context = replace(context, conversation_id=conversation, user_message_id=message)
    calls: list[KnowledgeQueryRequest] = []
    dispatches: list[ExternalCallDispatch] = []
    query = runtime.query.query

    async def observe(request: KnowledgeQueryRequest) -> KnowledgeQueryEnvelopeV1:
        calls.append(request)
        return await query(request)

    async def record(dispatch: ExternalCallDispatch) -> None:
        dispatches.append(dispatch)

    monkeypatch.setattr(runtime.query, "query", observe)
    with bind_dispatch_recorder(record):
        result = asyncio.run(tool.execute({"query": "资料记载的事实"}, context))
    assert not calls and not dispatches
    assert result.status == "rejected" and result.data["reason"] == "invalid_query_correlation"
    assert not result.citations and not result.source_bindings


def test_search_preserves_original_association(monkeypatch: pytest.MonkeyPatch) -> None:
    """查询沿用原会话和用户消息标识，保留大小写与分隔符，并返回引文和来源绑定。"""
    read, context, runtime = _setup(_ReadingWorld(nodes=1))
    tool = build_knowledge_task_tool("search", runtime, read.authorization)
    context = replace(context, conversation_id="Conv-A_09", user_message_id="Msg-B_10")
    associations: list[tuple[str, str]] = []
    query = runtime.query.query

    async def observe(request: KnowledgeQueryRequest) -> KnowledgeQueryEnvelopeV1:
        associations.append((request.conversation_id, request.user_message_id))
        return await query(request)

    monkeypatch.setattr(runtime.query, "query", observe)
    result = asyncio.run(tool.execute({"query": "资料记载的事实"}, context))
    assert associations == [("Conv-A_09", "Msg-B_10")]
    assert result.status == "success" and result.citations and result.source_bindings


def test_unavailable_snapshot_does_not_invent_a_publication_or_service_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """快照拒绝可能来自身份或版本；观察保留真实原因，不能伪称尚未发布或服务故障。"""
    async def scenario() -> None:
        read, context, runtime = _setup(_ReadingWorld(nodes=1))
        original_query = runtime.query.query

        async def unavailable(request: KnowledgeQueryRequest) -> KnowledgeQueryEnvelopeV1:
            envelope = await original_query(request)
            return KnowledgeQueryEnvelopeV1(replace(
                envelope.result, reason=KnowledgeResultReason.SNAPSHOT_UNAVAILABLE,
                evidence_bundle=None, generation_input=None, authorized_disambiguation_options=(),
                required_relations_digest=None,
            ), None)

        monkeypatch.setattr(runtime.query, "query", unavailable)
        tool = build_knowledge_task_tool("search", runtime, read.authorization)
        result = await tool.execute({"query": "资料记载的事实"}, context)
        assert result.status == "unavailable" and result.data["reason"] == "snapshot_unavailable"
        assert "快照" in result.text and "未发布" not in result.text and "服务暂不可用" not in result.text
        assert not result.citations and not result.source_bindings
        assert result.unavailable_identity is None

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["refreshed", "revision", "space", "subject", "session", "scope", "permissions"])
def test_missing_active_version_identity_ignores_queries_and_fresh_snapshot_times(
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    """真实工具只以已核目录及稳定主体身份归并失败；查询、调用引用或快照刷新不是依赖变化。"""
    async def scenario() -> None:
        snapshot = _request().current_user_access_snapshot
        missing = KnowledgeMissingActiveVersionV1(_ref(1), 1)
        query = _Query(change_before_write=False)

        async def unavailable(request: KnowledgeQueryRequest) -> KnowledgeQueryEnvelopeV1:
            request.current_user_access_snapshot.verify_at(_NOW)
            return KnowledgeQueryEnvelopeV1(KnowledgeQueryResult(
                request.request_ref, None, KnowledgeResultReason.ACTIVE_VERSION_MISSING, (), None, None, None,
                missing_active_version=missing), None)

        async def current() -> CurrentUserAccessSnapshotV1:
            return snapshot

        monkeypatch.setattr(query, "query", unavailable)
        references = iter((_ref(90), _ref(91)))
        tool = KnowledgeAgentTool("search", KnowledgeToolRuntime(query, None, lambda: (_NOW, 1_000_000_000),
                                                                 lambda: next(references)))
        context = KnowledgeToolContext("call_first", (), _NOW + timedelta(seconds=30), {
            "knowledge_scope": json.loads(_request().knowledge_scope.canonical_bytes()), "space_ref": _ref(1),
            "conversation_id": "conv-one", "user_message_id": "msg-one",
        }, current)
        first = await tool.execute({"query": "第一种问题措辞"}, context)
        if change == "refreshed":
            snapshot = replace(snapshot, created_at=snapshot.created_at - timedelta(seconds=1),
                               expires_at=snapshot.expires_at - timedelta(seconds=1))
        elif change == "revision":
            missing = replace(missing, access_revision=2)
        elif change == "space":
            missing = replace(missing, space_ref=_ref(2))
        elif change == "subject":
            snapshot = replace(snapshot, user_account_ref="other-user")
        elif change == "session":
            snapshot = replace(snapshot, auth_session_ref="other-session")
        elif change == "permissions":
            snapshot = replace(snapshot, effective_scope_refs=("new-scope",))
        else:
            context.metadata["knowledge_scope"] = json.loads(
                KnowledgeScopeV1(
                    KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"
                ).canonical_bytes()
            )
        context = replace(context, step_ref="call_next", metadata=context.metadata | {"space_ref": missing.space_ref})
        second = await tool.execute({"query": "换一种措辞继续检索"}, context)
        assert first.unavailable_identity is not None and len(first.unavailable_identity) == 64
        assert (first.unavailable_identity == second.unavailable_identity) == (change == "refreshed")
        assert "没有已启用的知识版本" in first.text and "管理员" in first.text
        assert first.data == {"reason": "active_version_missing", "query_status": "unavailable"}
        assert not first.citations and not first.source_bindings and not first.required_disclosures

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ("missing", "snapshot", "recovery", "revoked"))
def test_query_unavailability_through_execution_identity_and_task_runner(
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """查询失败经真实知识工具与原轮身份收敛；恢复采用原文，当前撤权优先于失败计数。"""
    async def scenario() -> None:
        world, request = _World(), _request()
        snapshots: list[CurrentUserAccessSnapshotV1] = []
        revoked, preflight_calls = False, 0
        reason = (KnowledgeResultReason.SNAPSHOT_UNAVAILABLE if case == "snapshot"
                  else KnowledgeResultReason.ACTIVE_VERSION_MISSING)
        original_preflight = world.preflight

        async def preflight(scope: KnowledgeScopeV1) -> QueryPreflightV1:
            nonlocal preflight_calls, revoked
            preflight_calls += 1
            if case == "recovery" and preflight_calls > 2:
                return await original_preflight(scope)
            if case == "revoked" and preflight_calls == 3:
                revoked = True
            raise KnowledgeQueryFailure(reason, missing_active_version=(
                KnowledgeMissingActiveVersionV1(_ref(1), 1)
                if reason is KnowledgeResultReason.ACTIVE_VERSION_MISSING else None))

        class Reader:
            """同一主体会话每次取得新有效期；撤销在下一次实时身份读取立即生效。"""

            async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
                if revoked:
                    raise PermissionError("session_revoked")
                assert context.identity.principal_id == request.current_user_access_snapshot.user_account_ref
                snapshot = replace(
                    request.current_user_access_snapshot, auth_session_ref=context.auth_session_ref,
                    department_refs=(context.organization.department_id,),
                    expires_at=_NOW + timedelta(seconds=30, microseconds=len(snapshots)),
                )
                snapshots.append(snapshot)
                return snapshot

        def respond(model_request: ModelRequest) -> ScriptResult:
            searches = [message for message in model_request.messages
                        if message.role is MessageRole.TOOL and message.tool_ref == "knowledge.search"]
            if searches:
                latest = _OBSERVATION.validate_json(searches[-1].content_text)
                if latest.status == "success":
                    return task_answer_turns(TaskFinish(
                        answer="该设备的本期公开说明已在资料中记载。"
                               + "".join(f"[^{item.citation_id}]" for item in latest.citations),
                        citation_ids=tuple(item.citation_id for item in latest.citations)))
                assert latest.data["reason"] == reason.value and not latest.citations
            query = request.query_text if case == "snapshot" or len(searches) == 2 else (
                f"请检索{request.query_text}" if searches else f"{request.query_text}的公开资料")
            return native_tool_turn(("knowledge.search", {"query": query}))

        monkeypatch.setattr(world, "preflight", preflight)
        references = iter(_ref(index) for index in range(91, 95))
        reader = Reader()
        runtime = KnowledgeConversationRuntime(
            world.service(),
            reader,
            lambda: (_NOW, 1_000_000_000),
            lambda: next(references),
            lambda _: None,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        original = build_test_trusted_context(scope_refs=(), principal_id="user-one")
        trusted = TrustedContext.model_validate({
            **original.model_dump(), "identity_source": "workbench",
            "authorization_space_ref": conversation_owner_partition_ref("workbench", original.identity_partition_ref),
            "org_context_ref": request.current_user_access_snapshot.organization_context_ref,
            "identity": {"principal_id": "user-one", "principal_type": "user"},
            "organization": {"department_id": "department_unit", "position_ref": None},
        })
        store = MemoryStore()
        authority = TaskKnowledgeAuthorization(
            runtime, workbench_execution_identity=WorkbenchTaskAuthority(trusted, reader), task_store=store,
        )
        authority.bind(trusted)
        model = ScriptModel(*(respond for _ in range(4)))
        tools = TaskToolBindings((build_knowledge_task_tool("search", runtime, authority),))
        service = TaskService(store,
            TaskRunner(store, model, tools, TaskExecutionAuthorization(authority), clock=lambda: _NOW),
            authority, clock=lambda: _NOW, round_admission=authority)
        try:
            run = await service.submit(task_owner(trusted), request_key="knowledge_failure", goal="依据资料解释设备。",
                metadata={"identity_ref": task_identity_reference(trusted), "trace_id": trusted.trace_id,
                          "knowledge_mode": "required",
                          "knowledge_scope": json.loads(request.knowledge_scope.canonical_bytes()),
                          "space_ref": _ref(1), "conversation_id": "conv", "user_message_id": "msg"})
            assert run.round.execution_identity is not None
            if case == "revoked":
                with pytest.raises(TaskAuthorizationDenied, match="task_revoked"):
                    await service.wait(run.owner, run.task_ref)
                finished = await store.inspect(run.owner, run.task_ref)
                assert finished.state is TaskState.REVOKED and finished.reason == "authorization_revoked"
            else:
                finished = await service.wait(run.owner, run.task_ref)
                if case == "recovery":
                    assert finished.state is TaskState.COMPLETED and finished.result is not None
                    assert {item.source_ref for item in finished.result.citations} == {_ref(100)}
                    assert all(item.quote == "文档 DOC-123456 的本期公开说明。" for item in finished.result.citations)
                    assert "本次回答未采用知识库资料。" not in finished.result.limitations
                    assert "body" in world.calls and "reauthorization-metadata" in world.calls
                else:
                    assert finished.state is TaskState.WAITING_INPUT
                    assert finished.reason == ("knowledge_version_unavailable" if case == "missing"
                                               else "repeated_tool_unavailable")
            if case != "recovery":
                assert finished.result is None and finished.question is None and "body" not in world.calls
            steps = [step for step in store.journal[run.task_ref]
                     if step.kind == "tool" and json.loads(step.input_json)["tool_ref"] == "knowledge.search"]
            observations = [TypeAdapter(TaskObservation).validate_json(step.result_json)
                            for step in steps if step.result_json is not None]
            unavailable = [item for item in observations if item.status == "unavailable"]
            assert len(steps) == preflight_calls == 3
            assert finished.round.model_calls == len(model.requests) == (5 if case == "recovery" else 3)
            assert len(unavailable) == (2 if case in {"recovery", "revoked"} else 3)
            identities = {item.unavailable_identity for item in unavailable}
            assert len(identities) == 1 and (None in identities) is (case == "snapshot")
            assert all(not item.source_bindings and not item.citations for item in unavailable)
            assert len({json.loads(step.input_json)["arguments"]["query"] for step in steps}) == (
                1 if case == "snapshot" else 3)
            assert len({item.canonical_digest for item in snapshots}) == len(snapshots)
            assert all("unavailable_identity" not in message.content_text for item in model.requests
                       for message in item.messages)
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_search_observation_drives_supplement_and_source_authorization() -> None:
    """真实任务循环消费不足与新证据；答案、原引用和授权依赖保持可恢复。"""

    async def scenario() -> None:
        """固定时钟和只读查询替身不消耗模型或真实服务资源。"""
        query, auth = _InsufficientFirstQuery(), _Auth()

        def respond(request: ModelRequest) -> ScriptResult:
            """依据实际搜索 TOOL 回复补查，再用第二次观察中的原引用完成。"""
            searches = [
                message
                for message in request.messages
                if message.role is MessageRole.TOOL and message.tool_ref == "knowledge.search"
            ]
            if not searches:
                return native_tool_turn(("knowledge.search", {"query": "宽泛问题"}))
            if len(searches) == 1:
                first = _OBSERVATION.validate_json(searches[0].content_text)
                assert first.data["reason"] == "no_acceptable_evidence_bundle"
                return native_tool_turn(("knowledge.search", {"query": "具体事实"}))
            observation = _OBSERVATION.validate_json(searches[-1].content_text)
            return task_answer_turns(
                TaskFinish(
                    answer="两个来源共同说明了事实，现有资料没有提供原因解释。"
                           + "".join(f"[^{item.citation_id}]" for item in observation.citations),
                    citation_ids=tuple(item.citation_id for item in observation.citations),
                    limitations=("资料未给出因果解释。",),
                )
            )

        model = ScriptModel(*(respond for _ in range(3)))
        runtime = KnowledgeConversationRuntime(
            query,
            auth,
            lambda: (_NOW, 1_000_000_000),
            lambda: _uuid(91),
            lambda _material: None,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        clock = Clock()
        clock.now = _NOW
        reader = CredentialReader(clock, scopes=("chat",), tools=(), principal_id="user_test")
        source = TaskAuthority(clock)
        source.scopes, source.tools = ["chat"], []
        store = MemoryStore()
        authority = TaskKnowledgeAuthorization(
            runtime, workbench_execution_identity=identity_service(clock, reader, source), task_store=store,
        )
        trusted = reader.context
        authority.bind(trusted)
        tools = TaskToolBindings((build_knowledge_task_tool("search", runtime, authority),))
        service = TaskService(
            store, TaskRunner(store, model, tools, TaskExecutionAuthorization(authority), clock=lambda: _NOW),
            authority, clock=lambda: _NOW, round_admission=authority,
        )
        try:
            run = await service.submit(
                task_owner(trusted),
                request_key="knowledge_request",
                goal="解释事实与信息缺口。",
                metadata={
                    "identity_ref": task_identity_reference(trusted),
                    "trace_id": trusted.trace_id,
                    "knowledge_scope": _values()["knowledge_scope"],
                    "space_ref": _uuid(1),
                    "conversation_id": "conv_test",
                    "user_message_id": "msg_test",
                },
            )
            finished = await service.wait(run.owner, run.task_ref)
            assert finished.result is not None and len(finished.result.citations) == 2
            assert finished.result.text.startswith("两个来源共同说明")
            assert set(_observation_reply(model.requests[2], "knowledge.search").source_refs) == {
                _uuid(10),
                _uuid(11),
            }
            assert finished.round.model_calls == len(model.requests) == 4
            assert not model.requests[-1].tools
            assert finished.round.tool_calls == 3
            assert query.calls == 2 and len(query.checks) >= 2
            history = await service.history_entry(
                run.owner,
                run.task_ref,
                round_number=finished.round.number,
                scope=KnowledgeScopeV1.from_canonical_bytes(
                    json.dumps(_values()["knowledge_scope"], sort_keys=True, separators=(",", ":")).encode()
                ),
                space_ref=_uuid(1),
                source_refs=(),
            )
            assert history is not None and history.text == finished.result.text and history.source_bindings
            assert all(item.source_ref in {_uuid(10), _uuid(11)} for item in finished.result.citations)
            assert finished.round.deadline_at == _NOW + timedelta(seconds=3600)
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("reason", "expected"),
    (
        (KnowledgeResultReason.INTEGRITY_FAILED, "unavailable"),
        (KnowledgeResultReason.RESOURCE_SATURATED, "unavailable"),
        (KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE, "unavailable"),
        (KnowledgeResultReason.DEADLINE_EXHAUSTED, "unavailable"),
        (KnowledgeResultReason.KNOWLEDGE_VERSION_CHANGED, "unavailable"),
        (KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED, "rejected"),
        (KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED, "success"),
        (KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE, "success"),
    ),
)
def test_search_preserves_failed_rejected_and_insufficient_outcomes(
    reason: KnowledgeResultReason, expected: str
) -> None:
    """服务故障和使用规则限制不能被包装为成功无答案，冲突与不足也保留真实原因。"""

    class Query(_Query):
        """仅注入正式查询返回对象的实际查询原因，仍由原 DTO 验证状态及摘要。"""

        async def query(self, request: KnowledgeQueryRequest) -> KnowledgeQueryEnvelopeV1:
            """失败查询返回对象没有可采用正文、引用或来源绑定。"""
            envelope = await super().query(request)
            if reason is KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED:
                candidates = tuple(
                    sorted(
                        (
                            KnowledgeConflictCandidateV1(
                                item.source_ref,
                                item.source_version_ref,
                                item.material_ref,
                                item.evidence_unit_ref,
                                item.source_label,
                                item.version_label,
                                item.locator,
                            )
                            for item in self.evidence
                        ),
                        key=lambda item: item.source_version_ref,
                    )
                )
                return KnowledgeQueryEnvelopeV1(
                    replace(
                        envelope.result,
                        reason=reason,
                        source_conflict_groups=(KnowledgeSourceConflictV1(_uuid(93), candidates),),
                        evidence_bundle=None,
                        generation_input=None,
                    ),
                    envelope.finalization_basis,
                )
            relations = (
                envelope.result.required_relations_digest
                if reason
                in {
                    KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED,
                    KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE,
                }
                else None
            )
            return KnowledgeQueryEnvelopeV1(
                replace(
                    envelope.result,
                    reason=reason,
                    authorized_disambiguation_options=(),
                    evidence_bundle=None,
                    generation_input=None,
                    required_relations_digest=relations,
                ),
                None,
            )

    async def scenario() -> None:
        """固定环境检查真实工具投影，未形成原证据的响应不伪造引用。"""
        query, auth = Query(change_before_write=False), _Auth()
        runtime = KnowledgeConversationRuntime(
            query,
            auth,
            lambda: (_NOW, 1_000_000_000),
            lambda: _uuid(91),
            lambda _: None,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        trusted = build_test_trusted_context(scope_refs=("chat",), principal_id="user_test")

        async def current_access() -> CurrentUserAccessSnapshotV1:
            return await auth.current_knowledge_access_snapshot(trusted)

        authority = _ReaderIdentity(current_access)
        context = TaskToolContext(
            task_ref="task_search",
            step_ref="step_search",
            owner=task_owner(trusted),
            source_scope=(),
            deadline_at=_NOW + timedelta(seconds=600),
            origin=TaskOrigin(trusted.trace_id, None, task_identity_reference(trusted)),
            knowledge_scope=_values()["knowledge_scope"],
            space_ref=_uuid(1), conversation_id="conv", user_message_id="msg",
        )
        tool = build_knowledge_task_tool("search", runtime, authority)
        if expected == "unavailable":
            with pytest.raises(TaskDependencyUnavailable) as failed:
                await tool.execute({"query": "资料问题"}, context)
            assert type(failed.value) is (
                TaskAuthorizationUnavailable if reason is KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE
                else TaskDependencyUnavailable
            )
            assert failed.value.retryable is (reason not in {
                KnowledgeResultReason.INTEGRITY_FAILED, KnowledgeResultReason.KNOWLEDGE_VERSION_CHANGED,
            })
            assert not query.checks
            return
        observed = await tool.execute({"query": "资料问题"}, context)
        assert observed.status == expected and observed.data["reason"] == reason.value
        if reason is KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED:
            assert len(observed.citations) == 2 and observed.source_bindings and query.checks
            assert set(observed.source_refs) == {_uuid(10), _uuid(11)}
            assert all(item.quote is None for item in observed.citations)
            assert observed.data["source_conflict_groups"] and not observed.data["conflict_evidence_complete"]
        else:
            assert not observed.citations and not observed.source_bindings and not query.checks

    asyncio.run(scenario())


def test_authorized_disambiguation_is_observed_after_fresh_authorization() -> None:
    """真实检索的同名消歧选项按当前授权进入观察，原绑定用于后续任务读取和历史。"""

    async def scenario() -> None:
        """两个原同名来源不读正文，由真实查询与授权用例构造公开选项。"""
        world = _World(count=2)
        request = _request()

        async def current_access() -> CurrentUserAccessSnapshotV1:
            return request.current_user_access_snapshot

        tool = KnowledgeAgentTool("search", KnowledgeToolRuntime(
            world.service(), None, lambda: (_NOW, 1_000_000_000), lambda: _ref(91),
        ))
        context = KnowledgeToolContext(
            step_ref="step_query", source_scope=(), deadline_at=_NOW + timedelta(seconds=30),
            metadata={
                "knowledge_scope": json.loads(request.knowledge_scope.canonical_bytes()),
                "space_ref": _ref(1), "conversation_id": "conv", "user_message_id": "msg",
            }, current_access=current_access,
        )
        observed = await tool.execute(
            {"query": request.query_text}, context
        )
        options = observed.data["options"]
        assert observed.status == "success" and isinstance(options, list) and len(options) == 2
        assert observed.source_bindings and not observed.citations and "body" not in world.calls
        assert set(observed.source_refs) == {_ref(100), _ref(110)}
        assert "reauthorization-metadata" in world.calls
        assert isinstance(observed.source_bindings[0], EvidenceSourceBinding)
        bindings = observed.source_bindings[0].group().to_object()
        assert isinstance(bindings, dict)
        targets = bindings["targets"]
        assert isinstance(targets, list) and len(targets) == 2
        sources = set()
        for target in targets:
            assert isinstance(target, dict) and isinstance(target["source_ref"], str)
            sources.add(target["source_ref"])
        assert sources == {_ref(100), _ref(110)}
        for index, option in enumerate(options):
            assert isinstance(option, dict)
            assert option["display_ordinal"] == index + 1 and option["public_option_id"] == f"choice-{index + 1}"
            assert option["source_ref"] == _ref(100 + index * 10)
            assert option["source_version_ref"] == _ref(101 + index * 10)
            assert option["material_ref"] == _ref(102 + index * 10) and option["space_ref"] == _ref(1)
            assert option["version_label"] == "2026版"
            assert option["business_effective_at"] is None and option["business_timezone"] == "UTC"
            assert (
                not {"quote", "content", "acl_policy", "authorization_expiry", "identifier_alias_ref"} & option.keys()
            )
        assert observed.limitations and "不是原文或授权凭据" in observed.limitations[0]

    asyncio.run(scenario())


@pytest.mark.parametrize("mismatch", ("order", "count", "public_id"))
def test_disambiguation_projection_rejects_option_binding_mismatch(mismatch: str) -> None:
    """候选标签与当前材料身份必须同序完整对应，不能靠位置猜测另一选项的读取身份。"""

    async def scenario() -> None:
        world, request = _World(count=2), _request()
        service = world.service()
        envelope = await service.query(request)
        assert envelope.finalization_basis is not None
        verification = FinalizationReauthorizationRequestV1(
            request.knowledge_scope,
            request.current_user_access_snapshot,
            request.caller_deadline,
            envelope.finalization_basis,
        )
        allowed = await service.reauthorize(verification)
        allowed.verify_for(verification)
        options = envelope.result.authorized_disambiguation_options
        if mismatch == "order":
            options = tuple(reversed(options))
        elif mismatch == "count":
            options = options[:1]
        else:
            options = (replace(options[0], display_ordinal=3, public_option_id="choice-3"), options[1])
        with pytest.raises(ValueError, match="search_disambiguation_binding_mismatch"):
            search_disambiguation_observation(options, allowed, request.knowledge_scope)
        assert "body" not in world.calls

    asyncio.run(scenario())


def test_disambiguation_revocation_before_projection_exposes_no_candidates() -> None:
    """查询后真实 ACL 撤回任一候选时，整次采用拒绝，不能发布旧候选身份。"""

    async def scenario() -> None:
        class World(_World):
            """只在重新授权的目录读取时撤回第二份材料，正式服务负责判定拒绝。"""

            async def reauthorization_records(
                self, request: object, *, related: tuple[object, ...] = (),
            ) -> AsyncIterator[QueryCatalogRecordV1]:
                self.catalog = _World(count=2, denied=(1,)).catalog
                async for row in super().reauthorization_records(request, related=related):
                    yield row

        world, request = World(count=2), _request()

        async def current_access() -> CurrentUserAccessSnapshotV1:
            return request.current_user_access_snapshot

        tool = KnowledgeAgentTool("search", KnowledgeToolRuntime(
            world.service(), None, lambda: (_NOW, 1_000_000_000), lambda: _ref(91),
        ))
        context = KnowledgeToolContext(
            step_ref="step_query", source_scope=(), deadline_at=_NOW + timedelta(seconds=30),
            metadata={
                "knowledge_scope": json.loads(request.knowledge_scope.canonical_bytes()),
                "space_ref": _ref(1), "conversation_id": "conv", "user_message_id": "msg",
            }, current_access=current_access,
        )
        with pytest.raises(KnowledgeToolAccessDenied, match="search_source_not_readable"):
            await tool.execute(
                {"query": request.query_text}, context
            )
        assert "reauthorization-metadata" in world.calls and "body" not in world.calls

    asyncio.run(scenario())


@pytest.mark.parametrize("revoke_before_read", (False, True))
def test_authorized_candidates_can_be_read_together_without_user_selection(revoke_before_read: bool) -> None:
    """真实检索、全文和任务循环用候选身份继续双来源对比；候选本身不能绕过后续撤权。"""

    async def scenario() -> None:
        world, request = _TwoSourceReadingWorld(), _request()

        class Reader:
            """查询、原文和历史核验始终使用同一合法主体。"""

            async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
                return replace(
                    request.current_user_access_snapshot, auth_session_ref=context.auth_session_ref,
                    department_refs=(context.organization.department_id,),
                )

        def respond(model_request: ModelRequest) -> ScriptResult:
            """先真实搜索公开候选，再按候选身份读取原文或观察撤权拒绝。"""
            search_messages = [
                message
                for message in model_request.messages
                if message.role is MessageRole.TOOL and message.tool_ref == "knowledge.search"
            ]
            read_messages = [
                message
                for message in model_request.messages
                if message.role is MessageRole.TOOL and message.tool_ref == "knowledge.read"
            ]
            if not search_messages:
                return native_tool_turn(("knowledge.search", {"query": request.query_text}))
            if not read_messages:
                latest = _OBSERVATION.validate_json(search_messages[-1].content_text)
                assert latest.status == "success" and not latest.citations
                options = latest.data["options"]
                assert isinstance(options, list) and len(options) == 2
                sources: list[JsonValue] = []
                for option in options:
                    assert isinstance(option, dict) and isinstance(option["source_ref"], str)
                    sources.append(option["source_ref"])
                if revoke_before_read:
                    world.guard_status = "revoked"
                return native_tool_turn(("knowledge.read", {"source_refs": sources}))
            latest = _OBSERVATION.validate_json(read_messages[-1].content_text)
            assert latest.status == "success"
            assert {latest.sources[item.source_index].source_ref for item in latest.citations} == {_ref(100), _ref(110)}
            assert {item.quote for item in latest.citations} == {"星桥方案采用风电技术。", "北辰方案采用光伏技术。"}
            return task_answer_turns(
                TaskFinish(
                    answer="星桥采用风电，北辰采用光伏，两份资料描述的技术路线不同。"
                           + "".join(f"[^{item.citation_id}]" for item in latest.citations),
                    citation_ids=tuple(item.citation_id for item in latest.citations),
                )
            )

        reader = Reader()
        runtime = KnowledgeConversationRuntime(
            world.service(),
            reader,
            lambda: (_NOW, 1_000_000_000),
            lambda: _ref(91),
            lambda _: None,
            world.analysis_service(),
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        original = build_test_trusted_context(scope_refs=(), principal_id="user-one")
        trusted = TrustedContext.model_validate(
            {
                **original.model_dump(),
                "identity_source": "workbench",
                "authorization_space_ref": conversation_owner_partition_ref(
                    "workbench", original.identity_partition_ref
                ),
                "org_context_ref": request.current_user_access_snapshot.organization_context_ref,
                "identity": {"principal_id": "user-one", "principal_type": "user"},
                "organization": {"department_id": "department_unit", "position_ref": None},
            }
        )
        store = MemoryStore()
        authority = TaskKnowledgeAuthorization(
            runtime, workbench_execution_identity=WorkbenchTaskAuthority(trusted, reader), task_store=store,
        )
        authority.bind(trusted)
        tools = TaskToolBindings(
            (
                build_knowledge_task_tool("search", runtime, authority),
                build_knowledge_task_tool("read", runtime, authority),
            )
        )
        model = ScriptModel(*(respond for _ in range(3)))
        service = TaskService(
            store, TaskRunner(store, model, tools, TaskExecutionAuthorization(authority), clock=lambda: _NOW),
            authority, clock=lambda: _NOW, round_admission=authority,
        )
        try:
            run = await service.submit(
                task_owner(trusted),
                request_key="compare_ambiguous_sources",
                goal="对比同一标识的两份资料，说明各自技术路线。",
                source_scope=(_ref(100), _ref(110)),
                metadata={
                    "identity_ref": task_identity_reference(trusted),
                    "trace_id": trusted.trace_id,
                    "knowledge_scope": json.loads(request.knowledge_scope.canonical_bytes()),
                    "space_ref": _ref(1),
                    "conversation_id": "conv",
                    "user_message_id": "msg",
                },
            )
            if revoke_before_read:
                with pytest.raises(TaskAuthorizationDenied, match="task_revoked"):
                    await service.wait(run.owner, run.task_ref)
                finished = await store.inspect(run.owner, run.task_ref)
                assert finished.state is TaskState.REVOKED and finished.result is None
                assert "body" not in world.calls
                assert len(model.requests) == 2
                assert finished.round.model_calls == 2 and finished.round.tool_calls == 2
            else:
                finished = await service.wait(run.owner, run.task_ref)
                assert finished.state is TaskState.COMPLETED and finished.result is not None
                assert finished.question is None and len(finished.result.citations) == 2
                assert "两份资料" in finished.result.text and world.calls.count("body") == 2
                assert finished.round.model_calls == len(model.requests) == 4
                assert finished.round.tool_calls == 3
                history = await service.history_entry(
                    run.owner,
                    run.task_ref,
                    round_number=1,
                    scope=request.knowledge_scope,
                    space_ref=_ref(1),
                    source_refs=(),
                )
                assert history is not None and history.text == finished.result.text
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_ambiguous_observation_with_out_of_scope_source_cannot_be_delegated_narrowly() -> None:
    """含两个来源标签的真实消歧观察不能被选入只授权其中一个来源的子任务。"""

    async def scenario() -> None:
        """真实查询形成歧义绑定，根 runner 必须在启动子模型前拒绝越界观察。"""
        world = _TwoSourceReadingWorld()
        request = _request()

        class Reader:
            """当前账户快照与目录 ACL 使用同一主体。"""

            async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
                """返回真实请求使用的已授权主体快照。"""
                return replace(
                    request.current_user_access_snapshot, auth_session_ref=context.auth_session_ref,
                    department_refs=(context.organization.department_id,),
                )

        def respond(model_request: ModelRequest) -> ScriptResult:
            """以原生委派尝试注入父观察和越界范围，确认核心在创建子任务前拒绝。"""
            searches = [
                message
                for message in model_request.messages
                if message.role is MessageRole.TOOL and message.tool_ref == "knowledge.search"
            ]
            if not searches:
                return native_tool_turn(("knowledge.search", {"query": request.query_text}))
            if not any(
                message.role is MessageRole.TOOL and message.tool_ref == "agent.delegate"
                for message in model_request.messages
            ):
                ambiguous = _OBSERVATION.validate_json(searches[-1].content_text)
                assert ambiguous.status == "success" and not ambiguous.citations
                assert ambiguous.observation_ref is not None
                return native_tool_turn(
                    (
                        "agent.delegate",
                        {
                            "role": "reader",
                            "goal": "读取所选范围内的原文。",
                            "source_refs": [_ref(100)],
                            "observation_refs": [ambiguous.observation_ref],
                            "claims": [],
                        },
                    )
                )
            rejection = _tool_reply(model_request, "agent.delegate")
            assert "委派参数或深度不符合允许范围" in rejection
            return task_answer_turns(
                TaskFinish(
                    answer="委派请求不能注入来源范围或观察；需在根任务中重新确定可用资料。",
                )
            )

        reader = Reader()
        runtime = KnowledgeConversationRuntime(
            world.service(), reader, lambda: (_NOW, 1_000_000_000), lambda: _ref(91), lambda _: None,
            analysis=world.analysis_service(),
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        original = build_test_trusted_context(scope_refs=(), principal_id="user-one")
        trusted = TrustedContext.model_validate(
            {
                **original.model_dump(),
                "identity_source": "workbench",
                "authorization_space_ref": conversation_owner_partition_ref(
                    "workbench", original.identity_partition_ref
                ),
                "org_context_ref": request.current_user_access_snapshot.organization_context_ref,
                "identity": {"principal_id": "user-one", "principal_type": "user"},
                "organization": {"department_id": "department_unit", "position_ref": None},
            }
        )
        store = MemoryStore()
        authority = TaskKnowledgeAuthorization(
            runtime, workbench_execution_identity=WorkbenchTaskAuthority(trusted, reader), task_store=store,
        )
        authority.bind(trusted)
        model = ScriptModel(*(respond for _ in range(3)))
        tools = TaskToolBindings((build_knowledge_task_tool("search", runtime, authority),))
        service = TaskService(
            store, TaskRunner(store, model, tools, TaskExecutionAuthorization(authority), clock=lambda: _NOW),
            authority, clock=lambda: _NOW, round_admission=authority,
        )
        try:
            run = await service.submit(
                task_owner(trusted),
                request_key="narrow_ambiguous_delegation",
                goal="查明所指来源并读取原文。",
                metadata={
                    "identity_ref": task_identity_reference(trusted),
                    "trace_id": trusted.trace_id,
                    "knowledge_scope": json.loads(request.knowledge_scope.canonical_bytes()),
                    "space_ref": _ref(1),
                    "conversation_id": "conv",
                    "user_message_id": "msg",
                },
                source_scope=(_ref(100), _ref(110)),
            )
            finished = await service.wait(run.owner, run.task_ref)
            assert finished.result is not None
            assert finished.round.delegation_tasks == 0
            assert finished.round.model_calls == len(model.requests) == 4
            assert finished.round.tool_calls == 3
            assert all(request.trace_id == run.task_ref for request in model.requests)
            ambiguous = _observation_reply(model.requests[1], "knowledge.search")
            assert set(ambiguous.source_refs) == {_ref(100), _ref(110)}
            rejection = _tool_reply(model.requests[-1], "agent.delegate")
            assert "委派参数或深度不符合允许范围" in rejection
        finally:
            await service.aclose()

    asyncio.run(scenario())
