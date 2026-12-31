"""验证会话创建准入及消息、独立任务的资料范围，不依赖 PostgreSQL 或模型。"""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.ports import KnowledgeQueryPort
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.selection import KnowledgeSpaceResolutionV1
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.context_flow import ConversationMessageContextService
from app.application.conversation.contracts import (
    AsyncConversationStorePort,
    StoredConversation,
    StoredConversationContext,
    StoredMessage,
)
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.finalization import AssistantResponseFinalizer
from app.application.conversation.idempotency import message_idempotency_request_hash
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.conversation.service import ConversationService
from app.application.conversation.task_context import ConversationTaskContextBuilder
from app.application.conversation.task_flow import ConversationTaskFlow
from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_owner
from app.application.tasks.errors import TaskConflict
from app.application.tasks.models import ExecutionRound, TaskAttachmentInput, TaskInputReceipt, TaskRun
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.service import TaskService
from app.schemas.attachments import MessageAttachment
from app.schemas.conversation import (
    ConversationMessageCreate,
    ConversationMessageDisplay,
    MessageFinishReason,
    MessageRole,
)
from app.schemas.message_knowledge import ConversationMessageKnowledge
from app.schemas.message_mcp import ConversationMessageMcp
from app.schemas.tasks import TaskCreate
from app.schemas.time_calibration import TimeCalibrationSnapshot
from app.schemas.window import ConversationCreateRequest
from tests.identity_access_test_support import build_test_trusted_context

pytestmark = pytest.mark.anyio
_NOW = datetime(2026, 11, 6, tzinfo=UTC)
_SPACE = "01940000-0000-7000-8000-000000000001"
_SCOPES = ("ai.conversations.read", "ai.conversations.write")


@pytest.fixture
def store() -> AsyncMock:
    """仅记录存储边界，失败用例必须证明没有会话或成功审计写入。"""
    return AsyncMock(spec=AsyncConversationStorePort)


@pytest.fixture
def runtime() -> KnowledgeConversationRuntime:
    """只提供空间解析与受控时钟，任何正文、索引或模型访问都不属于创建前提。"""
    return KnowledgeConversationRuntime(
        query=AsyncMock(spec=KnowledgeQueryPort), authenticator=None,
        clock=Mock(return_value=(_NOW, 0)), new_uuidv7=Mock(), as_of_label=Mock(),
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )


async def _create(store: AsyncMock, runtime: KnowledgeConversationRuntime | None, payload: dict[str, object]) -> str:
    """把经过严格输入校验的请求交给正式会话用例。"""
    service = ConversationService(store, UuidReferenceFactory(), knowledge_runtime=runtime)
    result = await service.create_conversation(
        ConversationCreateRequest.model_validate(payload),
        trusted_context=build_test_trusted_context(scope_refs=_SCOPES),
    )
    return result.conversation_id


@pytest.mark.parametrize("audience", tuple(KnowledgeAudienceKind))
@pytest.mark.parametrize("failure", (
    None, KnowledgeResultReason.SPACE_UNCONFIGURED, KnowledgeResultReason.SPACE_MAPPING_NOT_UNIQUE,
    KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE, KnowledgeResultReason.DEADLINE_EXHAUSTED,
    KnowledgeResultReason.INTEGRITY_FAILED,
))
async def test_create_checks_exact_space_before_writing(
    store: AsyncMock, runtime: KnowledgeConversationRuntime,
    audience: KnowledgeAudienceKind, failure: KnowledgeResultReason | None,
) -> None:
    """指定受众仅解析当前身份范围一次；成功保存，缺失、歧义和不可用均拒绝且不回退。"""
    scope = KnowledgeScopeV1(
        audience, "org_context_unit" if audience is KnowledgeAudienceKind.ORGANIZATION_PRIVATE else None,
        use_context="general_assistance",
    )
    query = runtime.query
    assert isinstance(query, AsyncMock)
    query.resolve_default_scope.return_value = (
        KnowledgeSpaceResolutionV1(scope, _SPACE) if failure is None
        else KnowledgeSpaceResolutionV1(None, None, failure)
    )
    payload: dict[str, object] = {
        "knowledge_audience_kind": audience.value,
        "requested_scope": {"scope_refs": ["ai.conversations.write"]},
    }
    created_id = None
    if failure is None:
        created_id = await _create(store, runtime, payload)
    else:
        with pytest.raises(ConversationServiceError) as rejected:
            await _create(store, runtime, payload)
        assert rejected.value.status_code == 503 and rejected.value.code.value == "SERVICE_NOT_READY"
    query.resolve_default_scope.assert_awaited_once()
    arguments = query.resolve_default_scope.call_args.kwargs
    assert arguments["organization_context_ref"] == "org_context_unit"
    assert arguments["preferred_scope"] == scope
    assert arguments["effective_scope_refs"] == ("ai.conversations.write",)
    assert arguments["deadline"].expires_at > _NOW
    assert arguments["deadline"].deadline_boottime_ns > 0
    assert [call[0] for call in query.mock_calls] == ["resolve_default_scope"]
    if failure is None:
        store.add_conversation.assert_awaited_once()
        conversation, audit = store.add_conversation.call_args.args
        assert conversation.knowledge_scope == scope
        assert conversation.scope_ceiling_refs == ("ai.conversations.write",)
        assert created_id == conversation.conversation_id
        assert audit.object_ref == conversation.conversation_id
        store.append_business_audit.assert_not_awaited()
    else:
        store.add_conversation.assert_not_awaited()
        store.append_business_audit.assert_awaited_once()


@pytest.mark.parametrize("failure", ("runtime_missing", "scope_changed", "late_utc", "late_boottime"))
async def test_create_rejects_missing_runtime_changed_scope_and_late_success(
    store: AsyncMock, runtime: KnowledgeConversationRuntime, failure: str,
) -> None:
    """成功形状不能覆盖缺失运行时、跨范围返回或超过任一原截止，且不生成会话。"""
    query = runtime.query
    clock = runtime.clock
    assert isinstance(query, AsyncMock) and isinstance(clock, Mock)
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    if failure == "scope_changed":
        scope = KnowledgeScopeV1(
            KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "other_org", use_context="general_assistance"
        )
    query.resolve_default_scope.return_value = KnowledgeSpaceResolutionV1(scope, _SPACE)
    if failure.startswith("late_"):
        clock.side_effect = [(_NOW, 0), (_NOW, 0), (
            _NOW + timedelta(seconds=4) if failure == "late_utc" else _NOW,
            4_000_000_000 if failure == "late_boottime" else 0,
        )]
    with pytest.raises(ConversationServiceError) as rejected:
        await _create(
            store, None if failure == "runtime_missing" else runtime, {"knowledge_audience_kind": "platform_public"}
        )
    assert rejected.value.status_code == 503 and rejected.value.code.value == "SERVICE_NOT_READY"
    store.add_conversation.assert_not_awaited()
    store.append_business_audit.assert_awaited_once()


@pytest.mark.parametrize("payload", ({}, {"knowledge_audience_kind": None}), ids=("omitted", "null"))
@pytest.mark.parametrize("runtime_present", (False, True), ids=("no_runtime", "unavailable_runtime"))
async def test_plain_chat_creation_does_not_access_knowledge(
    store: AsyncMock, runtime: KnowledgeConversationRuntime, payload: dict[str, None], runtime_present: bool,
) -> None:
    """普通聊天保持原创建响应和空范围；知识服务缺失或不可用都不影响它。"""
    query = runtime.query
    clock = runtime.clock
    assert isinstance(query, AsyncMock) and isinstance(clock, Mock)
    query.resolve_default_scope.side_effect = AssertionError("普通聊天不应解析知识空间")
    await _create(store, runtime if runtime_present else None, dict(payload))
    store.add_conversation.assert_awaited_once()
    assert store.add_conversation.call_args.args[0].knowledge_scope is None
    assert query.mock_calls == []
    clock.assert_not_called()


async def test_scope_denial_precedes_knowledge_lookup(store: AsyncMock, runtime: KnowledgeConversationRuntime) -> None:
    """扩权请求在访问知识目录前拒绝，保留已有拒绝审计且没有会话写入。"""
    with pytest.raises(ConversationServiceError) as rejected:
        await _create(store, runtime, {"knowledge_audience_kind": "platform_public",
                                      "requested_scope": {"scope_refs": ["ungranted_scope"]}})
    assert rejected.value.status_code == 403 and rejected.value.code.value == "SCOPE_DENIED"
    store.add_conversation.assert_not_awaited()
    store.append_business_audit.assert_awaited_once()
    assert isinstance(runtime.query, AsyncMock) and runtime.query.mock_calls == []


def test_scope_creation_rejects_client_supplied_space_and_organization() -> None:
    """创建请求只接受受众选择，空间与组织由服务端确定。"""
    for injected in ("space_ref", "knowledge_scope", "organization_context_ref"):
        with pytest.raises(ValidationError):
            ConversationCreateRequest.model_validate({"knowledge_audience_kind": "platform_public", injected: "other"})


@pytest.mark.parametrize("kind", ("answer_task", "amend_task"))
@pytest.mark.parametrize(("original", "selection", "conflict"), [
    ("auto", {"space_ref": _SPACE, "mode": "required"}, True),
    ("required", {"space_ref": _SPACE, "mode": "auto"}, True),
    ("required", {"space_ref": _SPACE, "mode": "required"}, False),
    ("required", {"space_ref": _SPACE}, False),
    ("required", None, False),
])
async def test_continuation_keeps_original_knowledge_mode(
    store: AsyncMock, runtime: KnowledgeConversationRuntime, kind: str, original: str,
    selection: dict[str, str] | None, conflict: bool,
) -> None:
    """补答和主动补充均沿用原任务模式。即使空间相同，也不能静默接受不同的显式模式。"""
    context = build_test_trusted_context(scope_refs=_SCOPES)
    conversation = StoredConversation("conv_scope", context.authorization_space_ref, "ctxs", "ctxh", "audit")
    store.get_conversation_context.return_value = StoredConversationContext(conversation)
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    assert isinstance(runtime.query, AsyncMock)
    runtime.query.resolve_message_scope.return_value = KnowledgeSpaceResolutionV1(scope, _SPACE)
    tasks = AsyncMock(spec=TaskService)
    tasks.get.return_value = TaskRun(
        task_ref="task_one", owner=task_owner(context), request_key="original", input_digest="digest",
        goal="请核对记录", created_at=_NOW, updated_at=_NOW,
        round=ExecutionRound(number=1, started_at=_NOW, deadline_at=_NOW + timedelta(seconds=600),
                             time_calibration=TimeCalibrationSnapshot()),
        metadata={"conversation_id": conversation.conversation_id,
                  "knowledge_scope": json.loads(scope.canonical_bytes()),
                  "space_ref": _SPACE, "knowledge_mode": original},
    )
    reply = kind == "answer_task"
    tasks.answer_input.return_value = TaskInputReceipt(
        task_ref="task_one", request_key="reply", input_digest="digest",
        question_step_ref="step_one" if reply else None, answered_round_number=1,
        accepted_round_number=2, accepted_revision=4)
    request = ConversationMessageCreate.model_validate({
        "interaction": {"kind": kind, "task_ref": "task_one", "round_number": 1,
                        **({"question_step_ref": "step_one", "expected_revision": 3,
                            "answer": {"text": "本月"}} if reply else {})},
        **({} if reply else {"message_text": "核对本月"}),
        **({"knowledge": selection} if selection else {}), "idempotency_key_ref": "reply",
    })
    flow = ConversationTaskFlow(
        ConversationMessageContextService(store, knowledge_runtime=runtime, tasks=tasks),
        AsyncMock(spec=AssistantResponseFinalizer), tasks, Mock(spec=TaskKnowledgeAuthorization),
        ConversationTaskContextBuilder(tasks), directory=None)
    submit = flow.execute(conversation.conversation_id, request, context.trace_id, trusted_context=context,
                          user_message_id="msg_reply", idempotency_key_ref="reply",
                          idempotency_request_hash=None, execution_ref="exec_reply")
    if conflict:
        with pytest.raises(TaskConflict, match="task_source_selection_changed"):
            await submit
        tasks.answer_input.assert_not_awaited()
    else:
        await submit
        tasks.answer_input.assert_awaited_once()
    runtime.query.resolve_default_scope.assert_not_awaited()


def test_continuation_digest_distinguishes_inherited_mode_from_explicit_auto() -> None:
    """续答省略模式表示继承，不能用同键重放跳过模式校验。新任务仍默认自动检索。"""
    def digest(continuation: bool, explicit: bool) -> str:
        request = ConversationMessageCreate.model_validate({
            "message_text": "继续核查", "idempotency_key_ref": "request",
            "knowledge": {"space_ref": _SPACE, **({"mode": "auto"} if explicit else {})},
            **({"interaction": {"kind": "amend_task", "task_ref": "task_one", "round_number": 1}}
               if continuation else {}),
        })
        return message_idempotency_request_hash(request)

    inherited = digest(True, False)
    assert inherited == "idemh_735c09f8d1d00edaae5418bcbe4331be"
    assert inherited != digest(True, True)
    assert digest(False, False) == digest(False, True)


@pytest.mark.parametrize("entry", ("message", "task"))
@pytest.mark.parametrize("standalone", ("none", "newer", "only", "older", "outside_window"))
@pytest.mark.parametrize("explicit_knowledge", (False, True), ids=("attachment_only", "selected_library"))
async def test_attachment_followups_keep_the_same_scope_across_entrypoints(
    store: AsyncMock, runtime: KnowledgeConversationRuntime, entry: str, explicit_knowledge: bool, standalone: str,
) -> None:
    """连续追问沿用最近附送文件；只有显式选库才联用该库，独立任务与消息保持一致。"""
    context = build_test_trusted_context(scope_refs=_SCOPES)
    conversation = StoredConversation(
        "conv_scope", context.authorization_space_ref, "ctxs_scope", "ctxh_scope", "aud_scope", messages=[
            StoredMessage("msg_attachment", MessageRole.USER, _NOW, MessageFinishReason.COMPLETED,
                          content_text="请读这份预算", display=ConversationMessageDisplay(attachments=[
                              MessageAttachment(attachment_ref="attachment_budget", filename="预算.pdf")])),
            *(StoredMessage(f"msg_followup_{i}", MessageRole.USER, _NOW, MessageFinishReason.COMPLETED,
                            content_text="再说明其中的费用") for i in range(2)),
        ],
    )
    store.get_conversation_context.return_value = StoredConversationContext(conversation)
    query = runtime.query
    assert isinstance(query, AsyncMock)
    query.resolve_default_scope.side_effect = AssertionError("附件追问不应读取默认库")
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    query.resolve_message_scope.return_value = KnowledgeSpaceResolutionV1(scope, _SPACE)
    source = "01940000-0000-7000-8000-000000000002"
    selection = ConversationMessageKnowledge(space_ref=_SPACE, source_refs=[source]) if explicit_knowledge else None
    request = TaskCreate(request_key="request_followup", conversation_id=conversation.conversation_id,
                         goal="请继续解释这份预算", knowledge=selection,
                         mcp=ConversationMessageMcp(plugin_ids=["budget_tools"]))
    tasks = AsyncMock(spec=TaskService)
    inputs = [] if standalone == "none" else [TaskAttachmentInput(
        task_ref="task_budget", attachment_refs=("attachment_B",),
        created_at=_NOW + timedelta(seconds=1 if standalone == "newer" else -1))]
    if standalone in {"only", "outside_window"}:
        conversation.messages.clear()
    if standalone == "outside_window":
        inputs = [TaskAttachmentInput(task_ref=f"task_{i}", created_at=_NOW + timedelta(seconds=i))
                  for i in range(TASK_POLICY.history_messages)] + inputs
        query.resolve_default_scope.side_effect = None
        query.resolve_default_scope.return_value = KnowledgeSpaceResolutionV1(
            None, None, KnowledgeResultReason.SPACE_UNCONFIGURED)
    tasks.recent_standalone_inputs.return_value = inputs
    tasks.history_candidates.return_value = []
    if entry == "task":
        tasks.replay_submission.return_value = None
        tasks.submit.return_value = TaskRun(
            task_ref="task_followup", owner=task_owner(context), request_key=request.request_key,
            input_digest="digest", goal=request.task_goal, created_at=_NOW, updated_at=_NOW,
            round=ExecutionRound(number=1, started_at=_NOW, deadline_at=_NOW + timedelta(seconds=600),
                                 time_calibration=TimeCalibrationSnapshot()),
            metadata={"conversation_id": conversation.conversation_id},
        )
        conversations = ConversationService(store, UuidReferenceFactory(), knowledge_runtime=runtime,
            task_service=tasks, task_authorization=Mock(spec=TaskKnowledgeAuthorization))
        await conversations.tasks.create(context, request)
        tasks.submit.assert_awaited_once()
        metadata = tasks.submit.call_args.kwargs["metadata"]
        assert tasks.submit.call_args.kwargs["source_scope"] == ((source,) if explicit_knowledge else ())
    else:
        flow = ConversationMessageContextService(store, knowledge_runtime=runtime, tasks=tasks)
        message_context = await flow.begin(conversation.conversation_id, ConversationMessageCreate(
            message_text=request.task_goal, knowledge=request.knowledge, mcp=request.mcp), context.trace_id,
            trusted_context=context, user_message_id=request.request_key, idempotency_key_ref=None,
            idempotency_request_hash=None, execution_ref=request.request_key)
        message_context = await flow.resolve_knowledge_selection(message_context)
        assert not message_context.knowledge_service_unavailable
        metadata = await ConversationTaskContextBuilder(tasks).build(message_context)
    latest = "attachment_B" if standalone in {"only", "newer"} else "attachment_budget"
    assert metadata.get("recent_attachment_refs") == (None if standalone == "outside_window" else [latest])
    assert "attachment_refs" not in metadata
    assert metadata["mcp_plugin_ids"] == ["budget_tools"]
    expected_mode = "auto" if explicit_knowledge or standalone == "outside_window" else "disabled"
    assert metadata["knowledge_mode"] == expected_mode
    assert metadata.get("space_ref") == (_SPACE if explicit_knowledge else None)
    assert query.resolve_message_scope.await_count == int(explicit_knowledge)
    if explicit_knowledge:
        assert query.resolve_message_scope.call_args.kwargs["space_ref"] == _SPACE
    assert query.resolve_default_scope.await_count == int(standalone == "outside_window" and not explicit_knowledge)
    # 归属检查只取会话头；选件与元数据来自同一次有界历史读取。
    assert [call.kwargs["history_limit"] for call in store.get_conversation_context.await_args_list
            if call.kwargs["history_limit"]] == [TASK_POLICY.history_messages]
