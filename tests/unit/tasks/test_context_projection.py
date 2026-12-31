"""原生请求只投影模型可见事实；私有来源库存和界面产物不进入模型消息。"""

import asyncio
import json
from dataclasses import asdict, replace
from typing import Literal, get_args
from unittest.mock import AsyncMock, Mock, patch

import pytest
from jsonschema import Draft202012Validator
from pydantic import JsonValue, TypeAdapter

from agent_contracts.foundation.document_media import DocumentPassage
from agent_contracts.knowledge.primitives import new_uuidv7_v1
from agent_contracts.runtime.native_model import (
    HostToolObservation,
    MessageRole,
    ModelMessage,
    ModelRequest,
    StructuredModelRequest,
    ToolCall,
)
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import (
    PUBLIC_ANSWER_TEXT_MAX_CHARS,
    DisplayArtifact,
    ObservationView,
    TaskAnswer,
    TaskAnswerDeclaration,
    TaskAskUser,
    TaskDirectQuote,
    TaskFinish,
    TaskObservation,
    TaskQuestionOption,
    TaskValidationIssue,
)
from agent_contracts.tasks.outputs import DocumentReference, OutputAddress, markdown_output
from agent_contracts.tasks.sources import TaskSourceBinding
from agent_runtime.configuration import RuntimeConfiguration
from agent_runtime.context import ModelRequestContext, project_model_request
from agent_runtime.errors import ModelInputTooLarge
from agent_runtime.state import CallRecord, RuntimeJob, RuntimeLimits
from app.application.answers.inline_sources import (
    bind_answer_markers,
    inline_declaration,
    source_markers,
    sourced_statements,
    statement_schema,
    visual_statement_markers,
)
from app.application.conversation.attachments import AttachmentStore
from app.application.conversation.contracts import StoredConversation, StoredMessage
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.flow_state import MessageFlowContext
from app.application.conversation.task_context import ConversationTaskContextBuilder
from app.application.conversation.task_projection import TaskMessageProjectionAccess
from app.application.tasks.attachment_tool import AttachmentInterpreter, AttachmentReading, AttachmentTool
from app.application.tasks.authorization import task_owner
from app.application.tasks.calculator import CalculatorTool
from app.application.tasks.errors import TaskAuthorizationDenied, TaskNotFound
from app.application.tasks.materials import AttachmentSelection
from app.application.tasks.models import TaskRun, TaskState
from app.application.tasks.observation_paging import OBSERVATION_PAGE_LIMIT, ReadObservationArguments, page_observation
from app.application.tasks.observation_projection import (
    ModelObservation,
    declared_source_context,
    model_observation,
    serialize_model_observation,
    source_tool_texts,
    upload_statement_view,
)
from app.application.tasks.ports import TaskToolAccess, TaskToolContext
from app.application.tasks.runtime_tools import ApplicationRuntimeTools
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.upload_questions import (
    UploadedVersion,
    UploadQuestionSources,
    empty_answer_confirmation,
    selected_question_context,
)
from app.schemas.attachments import AttachmentData, AttachmentMediaType, AttachmentRefs, MessageAttachment
from app.schemas.conversation import (
    ConversationMessageCreate,
    ConversationMessageDisplay,
    DisplayCard,
    MessageFinishReason,
)
from app.schemas.conversation import MessageRole as ConversationRole
from app.schemas.response import ErrorCode
from knowledge_base.application.agent_tools.tools import SearchArguments, knowledge_tool_spec
from tests.identity_access_test_support import build_test_trusted_context
from tests.unit.tasks.support import (
    CITATION,
    OWNER,
    Clock,
    ScriptModel,
    ScriptResult,
    Tool,
    model_calls,
    model_observations,
    native_assistant_turn,
    native_tool_turn,
    setup_run,
    source_binding,
    task_answer_turns,
    task_ask_user_turn,
)

_OBSERVATION = TypeAdapter(TaskObservation)
_MODEL_OBSERVATION = TypeAdapter(ModelObservation)
_ATTACHMENT_MEDIA_TYPES = get_args(AttachmentMediaType)


@pytest.mark.anyio
async def test_paused_round_keeps_authorized_goal_and_host_status_without_draft() -> None:
    runner, store, auth, clock, run = await setup_run(ScriptModel())
    identity = build_test_trusted_context(scope_refs=())
    owner = task_owner(identity)
    goal = "依据记录汇总设备的传动效率。"
    run = store._save_run(run.model_copy(update={"owner": owner, "goal": goal,
        "metadata": {"conversation_id": "conversation", "user_message_id": "original"},
        "state": TaskState.WAITING_INPUT, "reason": "repeated_invalid_output"}))
    tasks = TaskService(store, runner, auth, clock=clock)
    card = DisplayCard(card_ref="receipt", title="任务", text="查看原轮", task_ref=run.task_ref, task_round_number=1)
    receipt = StoredMessage(message_id="receipt", role=ConversationRole.ASSISTANT, created_at=clock(),
        finish_reason=MessageFinishReason.TASK_HANDOFF, content_text="任务已受理。",
        display=ConversationMessageDisplay(cards=[card]))
    original = StoredMessage(message_id="original", role=ConversationRole.USER, created_at=clock(),
        finish_reason=MessageFinishReason.COMPLETED, content_text=goal)
    conversation = StoredConversation(conversation_id="conversation", authorization_space_ref=owner.namespace,
        context_snapshot_ref="context", context_snapshot_hash="digest", audit_ref="audit",
        messages=[original, receipt], task_inputs={"original": (run.task_ref, 1)})
    context = MessageFlowContext(authorization_space_ref=owner.namespace, conversation_id="conversation",
        request=ConversationMessageCreate(message_text="继续核对记录。"), trace_id="trace",
        trusted_context=identity, conversation=conversation, user_message_id="next", accepted_at=clock(),
        idempotency_key_ref=None, idempotency_request_hash=None, execution_ref="execution")
    message = await TaskMessageProjectionAccess(tasks).read_message(owner, "conversation", receipt)
    assert message.content_text is not None
    assert "已暂停" in message.content_text and "已受理" not in message.content_text
    metadata = await ConversationTaskContextBuilder(tasks).build(context)
    history = metadata["history"]
    assert isinstance(history, list)
    assert {"role": "user", "text": goal, "source_message_id": "original"} in history
    status, = [item for item in history if isinstance(item, dict) and item.get("role") == "history_status"]
    assert status["status"] == "task_state" and "repeated_invalid_output" in str(status["text"])
    host = ApplicationRuntimeTools(Mock(run=run.model_copy(update={"metadata": metadata}), steps=()),
                                   Mock(), Mock(), None)
    messages, _ = host.context.initial_context(context.request.task_goal)
    assert any(item.role is MessageRole.USER and item.content_text == goal for item in messages)
    assert any(item.role is MessageRole.SYSTEM and "repeated_invalid_output" in item.content_text for item in messages)
    store._save_run(run.model_copy(update={"state": TaskState.REVOKED, "reason": "authorization_revoked"}))
    denied = await ConversationTaskContextBuilder(tasks).build(context)
    denied_history = denied["history"]
    assert isinstance(denied_history, list)
    assert not any(isinstance(item, dict) and (item.get("text") == goal or item.get("status") == "task_state")
                   for item in denied_history)


@pytest.mark.parametrize("body", ("已核租金。[^1]", "甲" * PUBLIC_ANSWER_TEXT_MAX_CHARS, "所附编号：sk-"),
                         ids=("cited", "full-length", "filtered"))
@pytest.mark.anyio
async def test_waiting_round_report_in_message_and_history(body: str) -> None:
    """同一已授权等待轮为消息、后续历史及 SSE 提供报告或原轮定位，草稿留在执行轮。"""
    runner, store, auth, clock, run = await setup_run(ScriptModel())
    blocked = body.endswith("sk-")
    question = "abcdefghijklmnopqrstuvwxyz123456" if blocked else "请补交验收记录。"
    result = TaskAnswer(outputs=(markdown_output(body),), citations=(CITATION,),
                        limitations=() if blocked else ("资料未经审计。",))
    metadata = {"conversation_id": "conversation"}
    store._save_run(run.model_copy(update={"metadata": metadata,
        "state": TaskState.WAITING_INPUT, "result": result, "question": question, "question_step_ref": "step",
        "question_options": (TaskQuestionOption(option_id="supply", label="稍后补交"),)}))
    store._save_run(run.model_copy(update={"metadata": metadata, "state": TaskState.COMPLETED,
        "round": run.round.model_copy(update={"number": 2}),
        "result": TaskAnswer(outputs=(markdown_output("补件后已完成。"),))}))
    tasks = TaskService(store, runner, auth, clock=clock)
    card = DisplayCard(card_ref="original", title="任务", text="查看原轮", task_ref=run.task_ref, task_round_number=1)
    receipt = StoredMessage(message_id="receipt", role=ConversationRole.ASSISTANT, created_at=clock(),
        finish_reason=MessageFinishReason.TASK_HANDOFF, display=ConversationMessageDisplay(cards=[card]))
    message = await TaskMessageProjectionAccess(tasks).read_message(OWNER, "conversation", receipt)
    history = await tasks.history_entry(OWNER, run.task_ref, round_number=1, scope=None, source_refs=(), space_ref=None)
    if blocked:
        assert message.finish_reason is MessageFinishReason.CONTENT_FILTERED and message.citation_count == 0
        assert history is None
        return
    assert message.display.cards == [card] and message.citation_count == 1 and message.content_text
    assert message.content_text.endswith(question)
    assert history and body in history.text and question in history.text and "稍后补交" in history.text
    if len(body) == PUBLIC_ANSWER_TEXT_MAX_CHARS:
        assert "任务卡" in message.content_text and "甲" not in message.content_text
        assert (await tasks.read_round(OWNER, run.task_ref, 1)).snapshot.result == result
    else:
        assert message.content_text == f"{body}\n\n资料未经审计。\n\n{question}"
        frame, = (await tasks.read_answer_stream(OWNER, run.task_ref, 1, None)).events
        assert frame.event_type == "round.finished" and frame.state == "waiting_input" and frame.delta_text is None


@pytest.mark.anyio
async def test_document_reference_rechecks_origin_for_history_message_and_file() -> None:
    runner, store, auth, clock, run = await setup_run(ScriptModel())
    tasks = TaskService(store, runner, auth, clock=clock)
    document = markdown_output("# 报告", title="报告")
    metadata = {"conversation_id": "conversation"}
    original = store._save_run(run.model_copy(update={"metadata": metadata, "state": TaskState.COMPLETED,
                                                      "result": TaskAnswer(outputs=(document,))}))
    source = OutputAddress(task_ref=original.task_ref, round_number=1, output_ref=document.output_ref)
    reference = DocumentReference(kind="document_reference", output_ref="ref", title="报告", source=source)
    note = markdown_output("这是本轮独立说明。")
    reference_task = store._save_run(run.model_copy(update={
        "task_ref": "task_reference", "metadata": metadata, "state": TaskState.COMPLETED,
        "result": TaskAnswer(outputs=(reference, replace(reference, output_ref="another"), note)),
    }))
    store.journal[reference_task.task_ref] = []
    with patch.object(store, "round_snapshot_authorized", wraps=store.round_snapshot_authorized) as origin_read:
        await tasks.read_round(OWNER, original.task_ref, 1)
        origin_read.assert_not_awaited()
        read = await tasks.read_round(OWNER, reference_task.task_ref, 1)
        assert {key: doc for key, (_, doc) in read.documents.items()} == {"ref": document, "another": document}
        assert [call.args[1] for call in origin_read.await_args_list
                if call.args[0].inspected.task_ref == original.task_ref] == [source.round_number]
    address = OutputAddress(task_ref=reference_task.task_ref, round_number=1, output_ref=reference.output_ref)
    assert (await tasks.read_output(OWNER, address))[2] == document

    store._save_run(reference_task.model_copy(update={"metadata": {"conversation_id": "other"}}))
    with pytest.raises(TaskNotFound):
        await tasks.read_output(OWNER, address)
    store._save_run(reference_task)
    await tasks.revoke(OWNER, original.task_ref, expected_revision=original.revision)
    card = DisplayCard(card_ref="ref", title="任务", text="查看本轮",
                       task_ref=reference_task.task_ref, task_round_number=1)
    message = StoredMessage(message_id="reply", role=ConversationRole.ASSISTANT, created_at=clock(),
        finish_reason=MessageFinishReason.TASK_HANDOFF, display=ConversationMessageDisplay(cards=[card]))
    with pytest.raises(ConversationServiceError) as denied:
        await TaskMessageProjectionAccess(tasks).read_message(OWNER, "conversation", message)
    assert denied.value.code is ErrorCode.PERMISSION_DENIED
    with pytest.raises(TaskAuthorizationDenied):
        await tasks.history_entry(OWNER, reference_task.task_ref, round_number=1,
                                  scope=None, source_refs=(), space_ref=None)
    with pytest.raises(TaskAuthorizationDenied):
        await tasks.read_output(OWNER, address)
    assert (await tasks.read_output(OWNER, replace(address, output_ref=note.output_ref)))[2] == note


@pytest.mark.parametrize(("reader", "revoked_target"), (
    ("round", "requester"), ("latest", "requester"), ("sources", "requester"),
    ("history", "requester"), ("file", "requester"), ("round", "first_origin"),
))
@pytest.mark.anyio
async def test_document_reference_rechecks_guards_after_origin_authorization(
    reader: str, revoked_target: str,
) -> None:
    """等待原件核权期间撤销请求任务或已核原件，任何公开读取都不能交付旧正文。"""
    runner, store, auth, clock, run = await setup_run(ScriptModel())
    tasks = TaskService(store, runner, auth, clock=clock)
    document = markdown_output("# 原报告", title="报告")
    metadata = {"conversation_id": "conversation"}
    original = store._save_run(run.model_copy(update={"metadata": metadata, "state": TaskState.COMPLETED,
        "result": TaskAnswer(outputs=(document,))}))
    other = store._save_run(original.model_copy(update={"task_ref": "task_other"}))
    references = tuple(DocumentReference(kind="document_reference", output_ref=f"ref_{index}", title="报告",
        source=OutputAddress(task_ref=item.task_ref, round_number=1, output_ref=document.output_ref))
        for index, item in enumerate((original, other)))
    requested = store._save_run(original.model_copy(update={"task_ref": "task_reference",
        "result": TaskAnswer(outputs=(*references, markdown_output("本轮说明。")))}))
    for item in (other, requested):
        store.journal[item.task_ref] = []
    address = OutputAddress(task_ref=requested.task_ref, round_number=1, output_ref=references[0].output_ref)
    started, release = asyncio.Event(), asyncio.Event()
    blocked = other if revoked_target == "first_origin" else original
    authorize = auth.authorize

    async def delayed_authorize(
        current: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = (),
    ) -> TaskToolAccess | None:
        if current.task_ref == blocked.task_ref:
            started.set()
            await release.wait()
        return await authorize(current, source_bindings=source_bindings)

    async def read() -> object:
        if reader == "file":
            return await tasks.read_output(OWNER, address)
        if reader == "history":
            return await tasks.history_entry(OWNER, requested.task_ref, round_number=1,
                scope=None, space_ref=None, source_refs=())
        if reader == "sources":
            return await tasks.read_result_sources(OWNER, requested.task_ref, 1)
        return await tasks.read_round(OWNER, requested.task_ref, None if reader == "latest" else 1)

    with patch.object(auth, "authorize", side_effect=delayed_authorize):
        pending = asyncio.create_task(read())
        try:
            await started.wait()
            target = original if revoked_target == "first_origin" else requested
            await tasks.revoke(OWNER, target.task_ref, expected_revision=target.revision)
            release.set()
            if reader == "history":
                assert await pending is None
            else:
                with pytest.raises(TaskAuthorizationDenied):
                    await pending
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize(("first_type", "second_type"), (
    *zip(_ATTACHMENT_MEDIA_TYPES, _ATTACHMENT_MEDIA_TYPES[1:] + _ATTACHMENT_MEDIA_TYPES[:1], strict=True),
    (_ATTACHMENT_MEDIA_TYPES[0], _ATTACHMENT_MEDIA_TYPES[0]),
))
def test_current_attachment_catalog_preserves_format_and_identity(
    first_type: AttachmentMediaType, second_type: AttachmentMediaType,
) -> None:
    """同名换件、类型互换和无新件追问均采用本轮实际身份，旧编号不能选中另一个原件。"""
    async def scenario() -> None:
        _, _, _, clock, run = await setup_run(ScriptModel())
        identity = build_test_trusted_context(scope_refs=())
        old_ref, current_ref = new_uuidv7_v1(), new_uuidv7_v1()
        files = {ref: AttachmentData(attachment_ref=ref, conversation_id="conversation", filename="同名资料",
            media_type=kind, size_bytes=1, sha256=digest * 64, state="attached", expires_at=None)
            for ref, kind, digest in ((old_ref, first_type, "a"), (current_ref, second_type, "b"))}
        previous = StoredMessage(message_id="old_message", role=ConversationRole.USER, created_at=clock(),
            finish_reason=MessageFinishReason.COMPLETED, content_text="概述这份资料",
            display=ConversationMessageDisplay(attachments=[MessageAttachment(
                attachment_ref=old_ref, filename=files[old_ref].filename)]))
        conversation = StoredConversation(conversation_id="conversation",
            authorization_space_ref=identity.authorization_space_ref, context_snapshot_ref="context",
            context_snapshot_hash="digest", audit_ref="audit", messages=[previous])
        context = MessageFlowContext(authorization_space_ref=identity.authorization_space_ref,
            conversation_id="conversation", request=ConversationMessageCreate(
                message_text="这份资料讲了什么", attachment_refs=[current_ref]), trace_id="trace",
            trusted_context=identity, conversation=conversation, user_message_id="current_message",
            accepted_at=clock(), idempotency_key_ref=None, idempotency_request_hash=None, execution_ref="execution")
        store = Mock(spec=AttachmentStore)

        async def get_file(owner: object, conversation_id: str, reference: str) -> AttachmentData:
            assert owner == task_owner(identity) and conversation_id == "conversation"
            return files[reference]

        store.get = AsyncMock(side_effect=get_file)
        tasks = Mock(spec=TaskService)
        tasks.history_candidates = AsyncMock(return_value=())
        builder = ConversationTaskContextBuilder(tasks, store)
        metadata = await builder.build(context)
        expected = [{"attachment_ref": current_ref, "filename": "同名资料", "media_type": second_type,
                     "available": True}]
        assert metadata["attachment_catalog"] == expected and metadata["offered_attachment_refs"] == [current_ref]
        journal = Mock(run=run.model_copy(update={"metadata": metadata}), steps=())
        host = ApplicationRuntimeTools(journal, Mock(), Mock(), None)
        messages, required = host.context.initial_context(context.request.task_goal)
        assert messages[-1].role is MessageRole.USER and len(messages) - 1 in required
        assert messages[-1].content_text.startswith(context.request.task_goal)
        assert json.loads(messages[-1].content_text.split("：", 1)[1]) == expected
        assert all(old_ref not in item.content_text for item in messages)
        interpreter = Mock(spec=AttachmentInterpreter)
        interpreter.read = AsyncMock(return_value=AttachmentReading((DocumentPassage("乙资料的事实", {"page": 1}),)))
        tool_context = TaskToolContext(task_ref=run.task_ref, step_ref="attachment_step", owner=task_owner(identity),
            source_scope=(), deadline_at=run.round.deadline_at, conversation_id=context.conversation_id,
            attachments=AttachmentSelection.read(metadata))
        tool = AttachmentTool(store, interpreter)
        pending = await tool.execute({"attachment_ref": current_ref}, tool_context)
        assert pending.status == "rejected"
        interpreter.read.assert_not_called()
        tool_context = replace(tool_context, attachments=replace(tool_context.attachments, approved=(current_ref,)))
        rejected = await tool.execute({"attachment_ref": old_ref}, tool_context)
        assert rejected.status == "rejected" and rejected.data["available_attachments"] == expected
        assert "attachment_number" not in rejected.data and "filename" not in rejected.data
        interpreter.read.assert_not_called()
        observation = await tool.execute({"attachment_ref": current_ref}, tool_context)
        assert observation.status == "success" and observation.citations[0].source_ref == current_ref
        assert observation.data["attachment_number"] == 1 and observation.data["filename"] == "同名资料"
        assert observation.citations[0].quote == "乙资料的事实"
        assert interpreter.read.call_args.args[0] == files[current_ref]
        conversation.messages.append(replace(previous, message_id="current_message",
            display=ConversationMessageDisplay(attachments=[MessageAttachment(
                attachment_ref=current_ref, filename=files[current_ref].filename)])))
        followup = await builder.build(replace(context, user_message_id="followup_message",
            request=ConversationMessageCreate(message_text="刚才新上传的那份呢")))
        assert followup["recent_attachment_refs"] == [current_ref] and followup["attachment_catalog"] == expected
        assert "attachment_refs" not in followup
        recent = ApplicationRuntimeTools(Mock(run=run.model_copy(update={"metadata": followup}), steps=()),
                                         Mock(), Mock(), None)
        goal = "刚才新上传的那份呢"
        messages, required = recent.context.initial_context(goal)
        assert messages[-1].role is MessageRole.USER and messages[-1].content_text == goal
        assert required == tuple(range(len(messages) - 3, len(messages)))
        directory, = (m for m in messages if m.role is MessageRole.TOOL and m.tool_ref == "recent_attachments")
        assert json.loads(directory.content_text) == expected

    asyncio.run(scenario())


@pytest.mark.parametrize("reverse", (False, True))
def test_attachment_selection_at_contract_limit_keeps_order_and_reads_only_the_requested_file(reverse: bool) -> None:
    """上限选件置换顺序后仍按实际身份选择目标，不把未询问的其他文件强行加入依据。"""
    async def scenario() -> None:
        _, _, _, clock, run = await setup_run(ScriptModel())
        identity = build_test_trusted_context(scope_refs=())
        kinds = get_args(AttachmentMediaType)
        files = [AttachmentData(attachment_ref=new_uuidv7_v1(), conversation_id="conversation",
            filename=f"资料 {index}", media_type=kinds[index % len(kinds)], size_bytes=1,
            sha256="a" * 64, state="attached", expires_at=None)
            for index in range(TypeAdapter(AttachmentRefs).json_schema()["maxItems"])]
        target = files[len(files) // 2]
        selected = list(reversed(files)) if reverse else files
        refs = [file.attachment_ref for file in selected]
        context = MessageFlowContext(authorization_space_ref=identity.authorization_space_ref,
            conversation_id="conversation", request=ConversationMessageCreate(
                message_text=f"只概述{target.filename}", attachment_refs=refs), trace_id="trace",
            trusted_context=identity, conversation=StoredConversation(conversation_id="conversation",
                authorization_space_ref=identity.authorization_space_ref, context_snapshot_ref="context",
                context_snapshot_hash="digest", audit_ref="audit"),
            user_message_id="message", accepted_at=clock(), idempotency_key_ref=None, idempotency_request_hash=None,
            execution_ref="execution")
        by_ref = {file.attachment_ref: file for file in files}
        store = Mock(spec=AttachmentStore)
        store.get = AsyncMock(side_effect=lambda _owner, _conversation, ref: by_ref[ref])
        tasks = Mock(spec=TaskService)
        tasks.history_candidates = AsyncMock(return_value=())
        metadata = await ConversationTaskContextBuilder(tasks, store).build(context)
        catalog = metadata["attachment_catalog"]
        assert isinstance(catalog, list)
        assert [item["attachment_ref"] for item in catalog if isinstance(item, dict)] == refs
        interpreter = Mock(spec=AttachmentInterpreter)
        interpreter.read = AsyncMock(return_value=AttachmentReading((DocumentPassage("目标事实", {"page": 1}),)))
        observation = await AttachmentTool(store, interpreter).execute({"attachment_ref": target.attachment_ref},
            TaskToolContext(run.task_ref, "read", task_owner(identity), (), run.round.deadline_at,
                            conversation_id=context.conversation_id,
                            attachments=AttachmentSelection.read({**metadata, "attachment_refs": list(refs)})))
        assert interpreter.read.await_count == 1 and interpreter.read.call_args.args[0] == target
        assert {citation.source_ref for citation in observation.citations} == {target.attachment_ref}
        assert observation.data["attachment_number"] == refs.index(target.attachment_ref) + 1
        assert observation.data["filename"] == target.filename

    asyncio.run(scenario())


def test_model_observation_projection_excludes_private_bindings_and_display_artifacts() -> None:
    """原观察的授权库存与展示卡仍留应用侧，模型消息只含可用事实。"""
    observation = TaskObservation(
        tool_ref="knowledge.search", status="success", text='中文"引文"\n末尾😀',
        observation_ref="step_view", citations=(CITATION,),
        data={"numeric_facts": [{"fact_ref": "original_amount", "value": "1.25", "unit": "元",
                                 "citation_id": "C1"}], "states": [None, True, 1, 1.25, "😀"]},
        source_bindings=(source_binding("private_source"),),
        artifacts=(DisplayArtifact(card_ref="private_card", title="界面产物", text="不作为模型证据",
                                   rows=({"名称": "甲" * 3999},)),),
        view=ObservationView(original_observation_ref="step_original", component="data",
                             data_path=("numeric_facts",), start=0, end_exclusive=1, total=2000),
    )
    visible = model_observation(observation)
    content = serialize_model_observation(observation)
    user = ModelMessage(role=MessageRole.USER, content_text="核对原金额")
    call = ToolCall(call_ref="call_1", tool_ref="knowledge.search")
    job = RuntimeJob("root", user.content_text, (
        user,
        ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
        ModelMessage(role=MessageRole.TOOL, content_text=content, tool_call_ref=call.call_ref,
                     tool_ref=call.tool_ref),
    ))
    request = project_model_request(job, (), 32768).request
    serialized = json.dumps(asdict(request), ensure_ascii=False, separators=(",", ":"))
    assert len(serialized.encode()) < request.max_input_bytes
    assert "source_bindings" not in content and "artifacts" not in content
    assert visible.data == observation.data and visible.citations[0].citation_id == observation.citations[0].citation_id
    assert "private_source" not in serialized and "private_card" not in serialized and "界面产物" not in serialized
    assert "original_amount" in serialized and "1.25" in serialized


def test_grouped_sources_preserve_quotes_versions_and_explicit_citation_details() -> None:
    """同来源合并表达，版本不能混淆；技术定位仍可从原证据页精确回读。"""
    citations = (CITATION, replace(CITATION, citation_id="C2", quote="第二段原文"),
                 replace(CITATION, citation_id="C3", source_version_ref="version_other", quote=None,
                         interpretation="另一个版本的图像解读", content_digest="b" * 64))
    original = TaskObservation(tool_ref="knowledge.read", status="success", text="原文见引用",
                               observation_ref="step_original", citations=citations, data={"next": None})
    before = _OBSERVATION.dump_json(original)
    wire = serialize_model_observation(original)
    visible = _MODEL_OBSERVATION.validate_json(wire)
    assert len(visible.sources) == 2 and [item.source_index for item in visible.citations] == [0, 0, 1]
    assert [(item.citation_id, item.quote, item.interpretation) for item in visible.citations] == [
        (item.citation_id, item.quote, item.interpretation) for item in citations]
    assert visible.sources[1].source_version_ref == "version_other"
    assert "locator" not in wire and "content_digest" not in wire and visible.data["next"] is None
    page = page_observation(original, original_ref="step_original", component="citations",
                            data_path=(), start=1, limit=1)
    detail = model_observation(page).citations[0]
    assert (detail.citation_id, detail.locator, detail.content_digest) == (
        citations[1].citation_id, citations[1].locator, citations[1].content_digest)
    assert _OBSERVATION.dump_json(original) == before

    user = ModelMessage(role=MessageRole.USER, content_text="请对照原文件")
    call = ToolCall(call_ref="read_1", tool_ref="knowledge.read")
    job = RuntimeJob("root", user.content_text, (user, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
        ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=call.tool_ref, content_text=wire)),
        initial_message_count=1, response_context_json='{"citation_ids":["C3"]}')
    assert declared_source_context((original,), frozenset({"unknown"}), messages=job.messages,
        first=1, compacted=frozenset()) == ModelRequestContext()
    context = declared_source_context((original,), frozenset({"C3"}), messages=job.messages,
        first=1, compacted=frozenset())
    messages = project_model_request(job, (), 32768, context=context).request.messages
    assert messages[:2] == job.messages[:2] and messages[2].tool_call_ref == call.call_ref
    selected = _MODEL_OBSERVATION.validate_json(messages[2].content_text)
    assert [(item.citation_id, item.quote, item.interpretation, item.source_index) for item in selected.citations] == [
        ("C3", None, "另一个版本的图像解读", 0)]
    assert (selected.citations[0].locator, selected.citations[0].content_digest) == (
        citations[2].locator, citations[2].content_digest)
    assert selected.sources[0].source_version_ref == "version_other" and job.messages[2].content_text == wire


@pytest.mark.parametrize("reader", ("attachment.read", "task.observe"))
@pytest.mark.parametrize("compaction", ("folded", "omitted"))
def test_declared_attachment_originals_survive_final_context_compaction(reader: str, compaction: str) -> None:
    """最终写作恢复已声明版本的附件片段；回读包装、既有折叠和整批移出不丢失原文。"""
    selected = replace(CITATION, citation_id="selected", source_ref="attachment", source_version_ref="version_2",
                       quote="当前版本的目标原文。", locator="正文第 98 段")
    original = TaskObservation(tool_ref="attachment.read", status="success", text="原文",
        observation_ref="read_attachment",
        citations=(replace(selected, citation_id="unselected", source_version_ref="version_1", quote="其他版本原文。"),
                   selected), data={"unused_detail": "原始附加数据"}, limitations=("正文尚有后续片段。",),
        required_disclosures=("图片尚未核验。",))
    user = ModelMessage(role=MessageRole.USER, content_text="分析总结文档。")
    call = ToolCall(call_ref="read", tool_ref=reader)
    wire = serialize_model_observation(original)
    job = RuntimeJob("root", user.content_text, (user, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
        ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=reader, content_text=wire)),
        initial_message_count=1, response_context_json='{"citation_ids":["selected"]}',
        folded_message_indices=(2,) if compaction == "folded" else (),
        omitted_message_indices=(1, 2) if compaction == "omitted" else ())
    context = declared_source_context((original,), frozenset({"selected"}), messages=job.messages,
        first=1, compacted=frozenset((*job.folded_message_indices, *job.omitted_message_indices)))
    projection = project_model_request(job, (), 32768, context=context)
    assert projection.folded_message_indices == job.folded_message_indices
    assert projection.omitted_message_indices == job.omitted_message_indices
    assert projection.request.tools == ()
    source, = model_observations(projection.request, "attachment.read")
    assert [(item.citation_id, item.quote, item.locator) for item in source.citations] == [
        (selected.citation_id, selected.quote, selected.locator)]
    assert source.sources[0].source_version_ref == selected.source_version_ref
    assert source.limitations == original.limitations and source.required_disclosures == original.required_disclosures
    assert source.data == {} and job.messages[2].content_text == wire


@pytest.mark.parametrize("separate_excerpt", (False, True))
def test_declared_mixed_sources_restore_attachment_and_plugin_facts(separate_excerpt: bool) -> None:
    """外部来源与附件混选不互相取消；来源无独立摘录时保留承载事实的原观察正文及数据。"""
    observations = (
        TaskObservation(tool_ref="attachment.read", status="success", text="附件读取完成",
            observation_ref="attachment_result", citations=(CITATION,)),
        TaskObservation(tool_ref="plugin.example", status="success", text="外部来源的事实正文。",
            observation_ref="plugin_result", data={"fact": "外部来源的事实数据"}, citations=(replace(CITATION,
                citation_id="plugin", source_ref="external",
                quote="外部来源的独立摘录。" if separate_excerpt else None),)),
    )
    user = ModelMessage(role=MessageRole.USER, content_text="结合附件和外部资料总结。")
    messages = [user]
    for index, observation in enumerate(observations):
        call = ToolCall(call_ref=f"read_{index}", tool_ref=observation.tool_ref)
        messages.extend((ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
            ModelMessage(role=MessageRole.TOOL, tool_ref=call.tool_ref, tool_call_ref=call.call_ref,
                         content_text=serialize_model_observation(observation))))
    job = RuntimeJob("root", user.content_text, tuple(messages), initial_message_count=1,
                     response_context_json='{"citation_ids":["C1","plugin"]}', folded_message_indices=(2, 4))
    context = declared_source_context(observations, frozenset({"C1", "plugin"}), messages=job.messages,
        first=1, compacted=frozenset(job.folded_message_indices))
    projection = project_model_request(job, (), 32768, context=context)
    assert projection.folded_message_indices == job.folded_message_indices
    restored = model_observations(projection.request)
    assert [item.citation_id for observation in restored for item in observation.citations] == ["C1", "plugin"]
    assert restored[0].citations[0].quote == CITATION.quote
    assert restored[1].text == ("" if separate_excerpt else observations[1].text)
    assert restored[1].data == ({} if separate_excerpt else observations[1].data)


@pytest.mark.parametrize("folded", (False, True))
@pytest.mark.parametrize("separate_excerpt", (False, True))
def test_declared_source_projection_restores_repeated_snapshot_once(folded: bool, separate_excerpt: bool) -> None:
    """模型消息的导航与回读页不能替代原观察；同一已选引用只恢复一份完整材料。"""
    payload = "已读事实" * 5000
    fact = "已核对的关键结论。"
    source = replace(CITATION, quote=fact if separate_excerpt else None, interpretation=None)
    original = TaskObservation(tool_ref="plugin.example", status="success", text="业务结果",
        observation_ref="original_result", citations=(source,), data={"result": payload},
        limitations=("仅覆盖当前来源。",), required_disclosures=("数据口径以原材料为准。",))
    page = page_observation(original, original_ref="original_result", component="citations",
                            data_path=(), start=0, limit=1)
    user = ModelMessage(role=MessageRole.USER, content_text="总结已读取的结果。")
    messages = [user]
    for index, value in enumerate((original, page, original)):
        call = ToolCall(call_ref=f"read_{index}", tool_ref="task.observe" if index else original.tool_ref)
        messages.extend((ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
            ModelMessage(role=MessageRole.TOOL, tool_ref=call.tool_ref, tool_call_ref=call.call_ref,
                content_text=serialize_model_observation(value, include_numeric_facts=True))))
    job = RuntimeJob("root", user.content_text, tuple(messages), initial_message_count=1,
        response_context_json='{"citation_ids":["C1"]}', folded_message_indices=(2, 4, 6) if folded else ())
    context = declared_source_context((original,), frozenset({"C1"}), messages=job.messages,
        first=1, compacted=frozenset(job.folded_message_indices))
    projection = project_model_request(job, (), 32768 if separate_excerpt else 262144, context=context)
    restored, = (item for item in model_observations(projection.request, "plugin.example") if item.citations)
    assert [item.citation_id for item in restored.citations] == ["C1"]
    assert restored.data == ({} if separate_excerpt else original.data)
    assert (restored.limitations, restored.required_disclosures) == (
        original.limitations, original.required_disclosures)
    assert projection.folded_message_indices == job.folded_message_indices
    wire = json.dumps([asdict(message) for message in projection.request.provider_messages()], ensure_ascii=False)
    assert wire.count(fact if separate_excerpt else payload) == 1
    assert (payload in wire) is not separate_excerpt
    assert len(wire.encode()) < projection.request.max_input_bytes
    assert job.messages == tuple(messages)


@pytest.mark.anyio
@pytest.mark.parametrize(("location", "sourced"), (
    pytest.param("visible", True, id="visible"),
    pytest.param("folded", True, id="folded"),
    pytest.param("previous_round", True, id="previous_round"),
    pytest.param("previous_round", False, id="constant_without_sources"),
))
async def test_declared_calculations_keep_original_records_and_operands(location: str, sourced: bool) -> None:
    """声明后的计算保留真实记录和操作数；共用原引用不等于重复观察，常数计算无需来源。"""
    _, _, authorization, clock, run = await setup_run(ScriptModel())
    original = TaskObservation(tool_ref="attachment.read", status="success", text="金额已读取。",
        observation_ref="read_amounts", citations=(replace(CITATION, quote="登记金额为10元与20元。"),),
        data={"numeric_facts": [
            {"fact_ref": "amount_a", "citation_id": "C1", "value": "10", "unit": "元"},
            {"fact_ref": "amount_b", "citation_id": "C1", "value": "20", "unit": "元"},
        ]}, limitations=("仅包含本次登记金额。",), source_bindings=(source_binding(),))
    context = TaskToolContext(run.task_ref, "calculate_total", OWNER, (), run.round.deadline_at,
                              observations=(original,) if sourced else ())
    operands: list[JsonValue] = ([{"fact_ref": "amount_a"}, {"fact_ref": "amount_b"}] if sourced
                                else [{"constant": "10"}, {"constant": "20"}])
    calculated = await CalculatorTool().execute({"operation": "add", "operands": operands,
                                                 "decimal_places": 0}, context)
    assert calculated.status == "success"
    calculated = replace(calculated, observation_ref=context.step_ref)
    record, = calculated.calculations
    observations = (original, calculated) if sourced else (calculated,)
    question = ModelMessage(role=MessageRole.USER, content_text="说明这次加总的结果和依据。")
    messages = [question]
    if location != "previous_round":
        for index, observation in enumerate(observations):
            call = ToolCall(call_ref=f"read_{index}", tool_ref=observation.tool_ref)
            messages.extend((ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
                ModelMessage(role=MessageRole.TOOL, tool_ref=call.tool_ref, tool_call_ref=call.call_ref,
                    content_text=serialize_model_observation(observation, include_numeric_facts=True))))
    folded = tuple(index for index, message in enumerate(messages)
                   if message.role is MessageRole.TOOL) if location == "folded" else ()
    prepare = ToolCall(call_ref="prepare", tool_ref="task.prepare_answer", arguments_json=json.dumps({
        "calculations": [{
            "calculation_ref": record.calculation_ref, "value": record.value, "unit": record.unit,
        }],
    }))
    messages.append(ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(prepare,)))
    pending = CallRecord(prepare, attempts=1, execution_ref="prepare_execution")
    job = RuntimeJob("root", question.content_text, tuple(messages), initial_message_count=1,
                     folded_message_indices=folded, calls=(pending,))
    journal = Mock(run=run.model_copy(update={"goal": question.content_text}), clock=clock, steps=(),
                   member_observations=Mock(return_value=()), observations=Mock(return_value=observations))
    host = ApplicationRuntimeTools(journal, TaskToolBindings(()), authorization, None)
    prepared = await host.execute(job, prepare)
    assert not prepared.rejected and prepared.response_context_json is not None
    job = replace(job, response_context_json=prepared.response_context_json,
        calls=(replace(pending, result=prepared),),
        messages=(*job.messages, ModelMessage(role=MessageRole.TOOL, tool_ref=prepare.tool_ref,
            tool_call_ref=prepare.call_ref, content_text=prepared.content_text)))
    projection = project_model_request(job, (), 32768, context=host.request_context(job, ()))
    restored = model_observations(projection.request)
    calculation, = (item for item in restored if item.calculations)
    assert calculation.observation_ref == calculated.observation_ref
    assert calculation.calculations == calculated.calculations
    assert calculation.text == calculated.text and calculation.data == calculated.data
    assert [item.citation_id for value in restored for item in value.citations] == list(record.citation_ids)
    if sourced:
        source, = (item for item in restored if item.citations)
        assert source.citations[0].quote == original.citations[0].quote
        assert source.limitations == original.limitations
    assert projection.folded_message_indices == folded and not projection.request.tools


def test_declared_source_does_not_restore_omitted_query_arguments() -> None:
    """短依据经独立观测送达；已移出的大查询参数和私有续接不占用正文容量。"""
    query = SearchArguments(query="查询上下文" * 3000)
    fact = "选中的短原文。"
    original = TaskObservation(tool_ref="knowledge.search", status="success", text="读取完成",
        observation_ref="large_query_result", citations=(replace(CITATION, quote=fact),))
    goal = ModelMessage(role=MessageRole.USER, content_text="总结已选中的原文。")
    call = ToolCall(call_ref="host_observation_0", tool_ref=original.tool_ref, arguments_json=query.model_dump_json())
    messages = (goal, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,),
                                  continuation_state='{"private":"provider-only"}'),
        ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=call.tool_ref,
                     content_text=serialize_model_observation(original)))
    job = RuntimeJob("root", goal.content_text, messages, initial_message_count=1,
        response_context_json='{"citation_ids":["C1"]}', omitted_message_indices=(1, 2))
    context = declared_source_context((original,), frozenset({"C1"}), messages=messages,
        first=1, compacted=frozenset(job.omitted_message_indices))
    context = replace(context, host_observation=HostToolObservation("time_calibration", '{"current_time":"now"}'))
    projection = project_model_request(job, (), 32768, context=context)
    request = projection.request
    assert projection.omitted_message_indices == (1, 2) and not request.tools
    restored, = model_observations(request, "knowledge.search")
    assert restored.citations[0].quote == fact
    provider = tuple(request.provider_messages())
    calls = [item for message in provider for item in message.tool_calls]
    replies = [message for message in provider if message.role is MessageRole.TOOL]
    assert len(calls) == len(replies) == len({item.call_ref for item in calls}) == 2
    assert {item.call_ref for item in calls} == {message.tool_call_ref for message in replies}
    assert all(item.arguments_json == "{}" for item in calls)
    payload = json.dumps(asdict(request), ensure_ascii=False, separators=(",", ":"))
    assert len(payload.encode()) < request.max_input_bytes and payload.count(fact) == 1
    assert query.query not in payload and "provider-only" not in payload
    assert job.messages == messages


def test_upload_search_keeps_remaining_citations_available_from_the_original_observation() -> None:
    """首屏缩短后，排在第四的原文可按同一观察和原位置精确回读。"""
    citations = tuple(replace(CITATION, citation_id=f"C{i}", quote=f"第{i}项原文" * 40) for i in range(6))
    original = TaskObservation(tool_ref="knowledge.search", status="success", observation_ref="step_search",
                               citations=citations, text="按相关度排列")
    message = ModelMessage(role=MessageRole.TOOL, tool_call_ref="initial-search", tool_ref=original.tool_ref,
                           content_text=serialize_model_observation(original))
    question = ModelMessage(role=MessageRole.USER, content_text="核对指定文件")
    call = ToolCall(call_ref="initial-search", tool_ref=original.tool_ref)
    job = RuntimeJob("root", question.content_text, (question, ModelMessage(role=MessageRole.ASSISTANT,
                     tool_calls=(call,)), message), initial_message_count=1)
    context = ModelRequestContext(tool_texts=source_tool_texts(job.messages, job.initial_message_count))
    projected = project_model_request(job, (), 32768, context=context).request.messages
    assert projected[:2] == job.messages[:2] and projected[2].tool_call_ref == call.call_ref
    assert job.messages[2].content_text == serialize_model_observation(original)
    view = json.loads(projected[2].content_text)
    assert [item["citation_id"] for item in view["citations"]] == ["C0", "C1", "C2"]
    args = view["data"]["remaining_citations"]["arguments"]
    page = page_observation(original, original_ref=args["observation_ref"], component=args["component"],
                            start=args["start"], data_path=(), limit=3)
    assert page.citations == original.citations[3:]
    assert source_tool_texts((*job.messages[:2], replace(message, tool_call_ref="upload_later")), 1) == ()

    # 跨文件命中可能落在已折叠的条目之后，页游标仍指向原排名中的首个缺口。
    others = list(citations)
    others[3] = replace(others[3], source_ref="other", requires_context=True)
    others[4] = replace(others[4], source_ref="other", source_version_ref="v2")
    multi = replace(original, citations=tuple(others))
    marked = replace(message, content_text=serialize_model_observation(multi))
    history = (*job.messages[:2], marked)
    projected_text = source_tool_texts(history, 1, answer_markers={"C4": "s1.5"})[0][1]
    view = json.loads(projected_text)
    assert [item["citation_id"] for item in view["citations"]] == ["C0", "C1", "C2", "C4"]
    assert view["citations"][-1]["answer_marker"] == "[^s1.5]"
    assert view["sources"][view["citations"][-1]["source_index"]]["source_version_ref"] == "v2"
    remaining = view["data"]["remaining_citations"]
    assert (remaining["count"], remaining["arguments"]["start"]) == (2, 3)
    page = page_observation(multi, original_ref=remaining["arguments"]["observation_ref"],
                            component="citations", start=3, data_path=(), limit=3)
    assert page.citations == multi.citations[3:]
    focused = json.loads(source_tool_texts(history, 1, answer_markers={"C0": "s1.1"},
                         leading_hits=frozenset({str(multi.observation_ref)}))[0][1])
    assert [(c["citation_id"], c["answer_marker"]) for c in focused["citations"]] == [("C0", "[^s1.1]")]
    assert focused["data"]["remaining_citations"]["arguments"]["start"] == 1

    cited = original.citations[0]
    pointer = replace(original, citations=(replace(cited, requires_context=True),))
    read = replace(original, tool_ref="knowledge.read", observation_ref="read", citations=(cited,))
    markers = source_markers((pointer, read), {cited.citation_id: (cited.source_ref, cited.source_version_ref)})
    assert markers == {cited.citation_id: "s1.1"}
    read_call = ToolCall(call_ref="read", tool_ref=read.tool_ref)
    history = (*job.messages[:2], replace(message, content_text=serialize_model_observation(pointer)),
               ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(read_call,)),
               replace(message, tool_ref=read.tool_ref, tool_call_ref=read_call.call_ref,
                       content_text=serialize_model_observation(read)))
    texts = dict(source_tool_texts(history, 1, answer_markers=markers))
    assert "answer_marker" not in json.loads(texts.get(2, history[2].content_text))["citations"][0]
    assert json.loads(texts[4])["citations"][0]["answer_marker"] == "[^s1.1]"


def test_uploaded_scope_bounds_search_results_without_scheduling_a_lookup() -> None:
    """已选范围限制可见片段，不替模型发起检索。"""
    files = tuple(UploadedVersion(operation_ref=new_uuidv7_v1(), source_ref=new_uuidv7_v1(),
                                  source_version_ref=new_uuidv7_v1(),
                                  filename=f"资料{index}.pdf") for index in range(3))
    scope = UploadQuestionSources(space_ref=new_uuidv7_v1(), versions=tuple(reversed(files)))
    refs = scope.source_refs
    expected = tuple((topic, refs) for topic in ("预算", "投产日期", "保修期限"))
    observations = tuple(TaskObservation(tool_ref="knowledge.search", status="success", text="", observation_ref=str(i),
        citations=(replace(CITATION, citation_id=f"C{i}", space_ref=scope.space_ref, source_ref=f.source_ref,
                           source_version_ref=f.source_version_ref, quote="有效原文"),)) for i, f in enumerate(files))
    listed = "核对附件，列出预算、投产日期和保修期限，并附出处。"
    calls = tuple(ToolCall(tool_ref="knowledge.search", call_ref=str(i),
                  arguments_json=json.dumps({"query": query, "source_refs": sources, "per_source_limit": 1}))
                  for i, (query, sources) in enumerate(expected))
    originals = scope.original_citations(observations)
    markers = source_markers(observations, originals)
    view = upload_statement_view(calls, observations, originals, markers)
    assert view and view.leading_hits == frozenset({"0", "1", "2"})
    schema = statement_schema(view.markers)
    allowed = json.loads(schema)["properties"]["statements"]["items"]["properties"]["source"]["enum"]
    assert allowed == ["[^s1.1]", "[^s2.1]", "[^s3.1]"]
    assert upload_statement_view(calls, observations, originals, {"C0": "s1.1"}) is None
    # 回执与别名碰巧共用片段号时，仍须核对原件版本。
    changed = replace(observations[0].citations[0], source_version_ref=new_uuidv7_v1())
    mismatched = (replace(observations[0], citations=(changed,)), *observations[1:])
    assert upload_statement_view(calls, mismatched, originals, markers) is None
    job = RuntimeJob("root", listed, (ModelMessage(role=MessageRole.USER, content_text=listed),))
    formatted = project_model_request(job, (), 32768, context=ModelRequestContext(response_schema_json=schema)).request
    assert isinstance(formatted, StructuredModelRequest) and formatted.response_schema_json == schema
    assert not isinstance(project_model_request(job, (), 32768).request, StructuredModelRequest)
    _, _, _, _, original = asyncio.run(setup_run(ScriptModel()))
    journal = Mock(run=original.model_copy(update={"goal": listed, "metadata": {}, "model_binding": Mock()}), steps=())
    journal.active_models = {job.job_ref: "model"}
    journal.observations.return_value = observations
    journal.clock = Clock()
    journal.run = journal.run.model_copy(update={"task_ref": job.job_ref, "source_scope": ()})
    host = ApplicationRuntimeTools(journal, TaskToolBindings((Tool(AsyncMock()),)), Mock(), None)
    combined = replace(observations[0], citations=tuple(o.citations[0] for o in observations))
    recovered = scope.original_citations((combined,))
    aliases = source_markers((combined,), recovered)
    with patch.object(host.evidence, "_active_uploads", return_value=scope):
        for goal in (listed, "逐项核对\n1. 预算\n2. 投产日期\n3. 保修期限", "比较三个版本中的基准年。"):
            journal.run = journal.run.model_copy(update={"goal": goal})
            assert not host.initial_job().calls
            args = SearchArguments(query=goal, source_refs=list(refs))
            requested = replace(calls[0], arguments_json=args.model_dump_json(exclude_none=True))
            visible = upload_statement_view((requested,), (combined,), recovered, aliases)
            assert visible and not visible.leading_hits
            assert visible.markers == {"[^s1.1]": "C0", "[^s1.2]": "C1", "[^s1.3]": "C2"}
        incomplete = replace(combined, citations=combined.citations[:-1])
        assert not scope.original_citations((incomplete,))
        assert upload_statement_view((requested,), (incomplete,), recovered, aliases) is None
        initial = replace(job, messages=(*job.messages, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=calls)))
        journal.run.model_binding.structured_output = False
        basic = host.request_context(initial, host.definitions(initial))
        assert basic.response_schema_json is None
        assert all("statements 数组" not in m.content_text for m in basic.messages)
        journal.run.model_binding.structured_output = True
        assert "task.prepare_answer" in host.request_context(initial, host.definitions(initial)).deferred_tools
        empty = ModelMessage(role=MessageRole.ASSISTANT, content_text='{"statements":[]}')
        saved = replace(initial, messages=(*initial.messages, empty))
        feedback = asyncio.run(host.finalize(saved, empty))
        assert feedback.record_json == "{}" and not feedback.rejected and feedback.outcome is None
        exchange = HostToolObservation("answer_feedback", feedback.content_text).exchange(saved.messages)
        resumed = replace(saved, messages=(*saved.messages, *exchange))
        assert "task.prepare_answer" not in host.request_context(resumed, host.definitions(resumed)).deferred_tools
        repeated = asyncio.run(host.finalize(replace(resumed, messages=(*resumed.messages, empty)), empty))
        assert "source_statement_invalid" in repeated.record_json
    wrong_scope = (replace(calls[0], arguments_json="{}"), *calls[1:])
    assert upload_statement_view(wrong_scope, observations, originals, markers) is None
    no_query = replace(calls[0], arguments_json='{"per_source_limit":1}')
    assert upload_statement_view((no_query, *calls[1:]), observations, originals, markers,
                                 source_scope=refs) is None
    unscoped = replace(calls[0], arguments_json='{"query":"预算","per_source_limit":1}')
    assert upload_statement_view((unscoped, *calls[1:]), observations, originals, markers) is None
    assert upload_statement_view((unscoped, *calls[1:]), observations, originals, markers,
                                 source_scope=refs) == view
    for invalid in ([refs[0]], [*refs, new_uuidv7_v1()], None, [list(refs)]):
        filtered_call = replace(calls[0], arguments_json=json.dumps({
            "query": "预算", "source_refs": invalid, "per_source_limit": 1,
        }))
        assert upload_statement_view((filtered_call, *calls[1:]), observations, originals, markers,
                                     source_scope=refs) is None
    assert upload_statement_view(calls, observations, originals, markers, source_scope=refs[:1]) is None
    journal.run = journal.run.model_copy(update={"metadata": {"space_ref": scope.space_ref},
                                                 "source_scope": scope.source_refs})
    assert not host.initial_job().calls
    journal.run = journal.run.model_copy(update={"metadata": {
        **journal.run.metadata, "explicit_source_selection": True}})
    assert not host.initial_job().calls
    selection = host.evidence.selected_documents()
    assert selection and selection.original_citations((combined,)) == recovered
    other = replace(combined.citations[0], source_version_ref=new_uuidv7_v1())
    assert not selection.original_citations((combined, replace(combined, citations=(other,))))
    assert not selection.original_citations((incomplete,))
    foreign = replace(combined.citations[0], space_ref=new_uuidv7_v1())
    assert not selection.original_citations((combined, replace(combined, citations=(foreign,))))
    for key, value in (("knowledge_mode", "disabled"), ("attachment_refs", ["a"]), ("mcp_plugin_ids", ["service"]),
                       ("upload_question", {})):
        journal.run = journal.run.model_copy(update={"metadata": {
            "space_ref": scope.space_ref, "explicit_source_selection": True, key: value}})
        assert host.evidence.selected_documents() is None
    journal.run = journal.run.model_copy(update={"metadata": {"space_ref": scope.space_ref}, "source_scope": ()})
    assert not host.initial_job().calls
    duplicate_pages = (observations[0], observations[0], observations[2])
    assert upload_statement_view(calls, duplicate_pages, originals, markers) is None
    unread = replace(observations[2], citations=(replace(observations[2].citations[0], requires_context=True),))
    assert upload_statement_view(calls, (*observations[:2], unread), originals, markers) is None


def test_single_upload_statement_can_select_the_supporting_passage_from_the_visible_results() -> None:
    """单文件首稿可选择排名靠后的可见原文，折叠片段与待披露观察不能直接采用。"""
    version = UploadedVersion(operation_ref=new_uuidv7_v1(), source_ref=new_uuidv7_v1(),
                              source_version_ref=new_uuidv7_v1(), filename="报告.pdf")
    scope = UploadQuestionSources(space_ref=new_uuidv7_v1(), versions=(version,))
    passages = ("设备清单", "合同容量为 41 MWh", "交付时间待定", "前期踏勘")
    citations = tuple(replace(CITATION, citation_id=f"C{i}", space_ref=scope.space_ref, source_ref=version.source_ref,
                              source_version_ref=version.source_version_ref, quote=text)
                      for i, text in enumerate(passages, 1))
    observation = TaskObservation(tool_ref="knowledge.search", status="success", text="",
                                  observation_ref="saved_search", citations=citations)
    query = {"query": "合同容量是多少？", "source_refs": list(scope.source_refs), "per_source_limit": 3}
    call = ToolCall(tool_ref="knowledge.search", call_ref="initial_search", arguments_json=json.dumps(query))
    originals = scope.original_citations((observation,))
    markers = source_markers((observation,), originals)
    view = upload_statement_view((call,), (observation,), originals, markers)
    assert view and not view.leading_hits
    assert list(view.markers) == ["[^s1.1]", "[^s1.2]", "[^s1.3]"]

    def statement(source: str) -> str:
        return json.dumps({"statements": [{"text": "合同容量为 41 MWh。", "source": source}]}, ensure_ascii=False)

    adopted = sourced_statements(statement("[^s1.2]"), view.markers, originals, (observation,))
    assert isinstance(adopted, tuple)
    assert adopted[0] == "- 合同容量为 41 MWh。 [^C2]" and adopted[1].citation_ids == ("C2",)
    assert sourced_statements(statement("[^s1.4]"), view.markers, originals, (observation,)) is None
    assert sourced_statements('{"statements":[]}', view.markers, originals, (observation,)) == "needs_evidence"
    limited = replace(observation, required_disclosures=("所引资料存在补充说明",))
    assert not scope.original_citations((limited,))
    unrelated = replace(call, arguments_json=json.dumps(dict(query, source_refs=[new_uuidv7_v1()])))
    assert upload_statement_view((unrelated,), (observation,), originals, markers) is None


def test_selected_knowledge_requires_a_consistent_coverage_decision_before_adopting_hits() -> None:
    """显式选定的资料可能只含邻近信息。核实不足时不返回摘抄，仍可请求补读。"""

    ref = CITATION.citation_id
    observed = TaskObservation(tool_ref="knowledge.search", status="success", text="",
                               citations=(replace(CITATION, quote="开放日为每周一。"),))
    originals = {ref: (CITATION.source_ref, CITATION.source_version_ref)}
    markers = {"[^s1.1]": ref}
    schema = json.loads(statement_schema(markers, assess_coverage=True))
    Draft202012Validator.check_schema(schema)
    contract = Draft202012Validator(schema)
    assert schema["required"] == ["result"]
    ordinary = json.loads(statement_schema(markers))
    assert ordinary["required"] == ["statements"]
    entry = {"subject": "开放日", "text": "开放日为每周一。", "source": "[^s1.1]"}

    def parse(fields: dict[str, object]) -> tuple[str, TaskAnswerDeclaration] | Literal["needs_evidence"] | None:
        return sourced_statements(json.dumps(fields), markers, originals, (observed,),
                                  selected_context=("开放日是什么时候？",))

    for answer in ("insufficient", "read_more", [entry]):
        assert contract.is_valid({"result": answer})
    absent = parse({"result": "insufficient"})
    assert isinstance(absent, tuple)
    assert "不足以核实" in absent[0] and "未找到" not in absent[0] and absent[1].limitations
    assert not absent[1].citation_ids and not absent[1].direct_quotes and "[^" not in absent[0]
    assert parse({"result": "read_more"}) == "needs_evidence"
    result = parse({"result": [entry]})
    assert isinstance(result, tuple) and result[1].citation_ids == (ref,)
    # 同一句原文可能同时回答多个问题。逐项校验后只展示一次，重复项也不得绕开对象核对。
    assert parse({"result": [entry, dict(entry, subject="")]}) == result
    assert parse({"result": [entry, dict(entry, subject="闭馆日")]}) is None
    # 合同与服务端解码共同拒绝互相矛盾的选择、无出处陈述和未授权的标记。
    invalid: list[dict[str, object]] = [
        {"coverage": "insufficient", "statements": [entry]}, {"statements": [entry]},
        {"result": "insufficient", "statements": [entry]},
        {"result": [entry], "coverage": "read_more"},
        {"result": [dict(entry, source="[^s2.1]")]},
        {"result": ["read_more", entry]},
        {"result": []},
        {"result": True},
        {"result": {}},
        {"result": None},
        {"result": "supported"},
        {"result": [dict(entry, field=True)]}, {"result": [dict(entry, field="")]},
        {"focus": "", "result": "insufficient"}, {"focus": False, "result": [entry]},
        {"result": [dict(entry, subject=True)]},
        {"result": [dict(entry, subject="x" * 129)]},
    ]
    for value in invalid:
        assert not contract.is_valid(value) and parse(value) is None
    for unsupported in ("开放日为每周二。", "开放日为每周一。下午闭馆。"):
        candidate: dict[str, object] = {"result": [dict(entry, text=unsupported)]}
        assert contract.is_valid(candidate) and parse(candidate) is None


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["document", "question", "plain"])
async def test_selected_file_keeps_delivery_and_clarification_available_after_search(action: str) -> None:
    """指定文件只限定检索。读完后可按任务交付文件或追问，未读时不得暗示已取证。"""
    class Search(Tool):
        @property
        def definition(self) -> ToolSpec:
            return knowledge_tool_spec("search")

    space, source, version = new_uuidv7_v1(), new_uuidv7_v1(), new_uuidv7_v1()
    quote = "档案室每周二开放。"

    async def read(_context: TaskToolContext) -> TaskObservation:
        item = replace(CITATION, citation_id="C1", quote=quote, source_ref=source, space_ref=space,
                       source_version_ref=version)
        return TaskObservation(tool_ref="knowledge.search", status="success", text=quote, citations=(item,))

    search = native_tool_turn(("knowledge.search", {"query": "档案室"}))
    if action == "document":
        model = ScriptModel(search, native_tool_turn(("task.prepare_document", {
            "document": {"title": "开放公告", "headings": [], "counts": []}, "citation_ids": ["C1"],
        })), native_assistant_turn(f"# 开放公告\n\n{quote}[^C1]"))
    elif action == "question":
        model = ScriptModel(search, task_ask_user_turn(TaskAskUser(question="公告需要哪一年的日期？")))
    else:
        model = ScriptModel(native_assistant_turn("请确认公告的收件人。"))
    runner, store, _, _, run = await setup_run(model, tool=Search(read))
    run = run.model_copy(update={
        "source_scope": (source,), "goal": "把档案室开放时间写成公告文件。",
        "metadata": {**run.metadata, "space_ref": space, "explicit_source_selection": True,
                     "knowledge_scope": json.loads(source_binding().scope_json)},
    })
    store.runs[run.task_ref] = run
    result = await runner.run(run)
    if action == "plain":
        assert result.result and "本轮正文未引用外部资料。" in result.result.limitations
        return
    choice = model.requests[1]
    assert not isinstance(choice, StructuredModelRequest)
    assert {"task.prepare_answer", "task.prepare_document", "task.ask_user"} <= {t.tool_ref for t in choice.tools}
    if action == "question":
        assert result.state is TaskState.WAITING_INPUT and result.question
    else:
        assert result.state is TaskState.COMPLETED and result.result
        assert result.result.outputs[0].kind == "document" and quote in result.result.text


@pytest.mark.anyio
@pytest.mark.parametrize("filters", [{}, {"source_refs": []}])
@pytest.mark.parametrize("supplement", [False, True])
async def test_selected_search_uses_the_task_scope_for_the_revised_cited_answer(
    filters: dict[str, JsonValue], supplement: bool,
) -> None:
    """未请求的陈述不能充当答复。修订沿用指定资料与已核对的原文标记，无需回填文件号。"""
    class Search(Tool):
        @property
        def definition(self) -> ToolSpec:
            return knowledge_tool_spec("search")

    space, source, version = new_uuidv7_v1(), new_uuidv7_v1(), new_uuidv7_v1()
    quote = "北馆服务台位于三层，每日开放时间为 09:30。"

    async def read(context: TaskToolContext) -> TaskObservation:
        assert context.source_scope == (source,)
        citation = replace(CITATION, citation_id=context.step_ref, quote=quote, source_ref=source,
                           space_ref=space, source_version_ref=version)
        return TaskObservation(tool_ref="knowledge.search", status="success", text=quote, citations=(citation,),
            data={"query_status": "sufficient", "numeric_facts": [
                {"citation_id": citation.citation_id, "value": "30",
                 "value_start_byte": quote.encode().index(b"30"), "value_end_byte": quote.encode().index(b"30") + 2}]})

    tool = Search(read)
    entry = {"text": quote, "source": "[^s2.1]" if supplement else "[^s1.1]"}
    answer = {"result": [dict(entry, subject="北馆服务台")]}
    extra = [native_tool_turn(("knowledge.search", {"query": "北馆楼层"}))] if supplement else []
    model = ScriptModel(native_tool_turn(("knowledge.search", {"query": "北馆服务台", **filters})),
                        *extra, native_assistant_turn(json.dumps({"statements": [entry]}, ensure_ascii=False)),
                        native_assistant_turn(json.dumps(answer, ensure_ascii=False)))
    runner, store, _, _, run = await setup_run(model, tool=tool)
    run = run.model_copy(update={
        "source_scope": (source,), "goal": "北馆服务台位于几层？",
        "metadata": {**run.metadata, "space_ref": space, "explicit_source_selection": True,
                     "knowledge_scope": json.loads(source_binding().scope_json)},
    })
    store.runs[run.task_ref] = run
    result = await runner.run(run)
    *choices, response = model.requests
    assert len(choices) == 2 + len(extra) and not any(isinstance(m, StructuredModelRequest) for m in choices)
    assert isinstance(response, StructuredModelRequest)
    guidance = "\n".join(m.content_text for m in response.messages if m.role is MessageRole.SYSTEM)
    assert '{"result":[{"source":' in guidance
    assert '{"result":"read_more"}' in guidance and '{"result":"insufficient"}' in guidance
    reads = model_observations(response, "knowledge.search")
    assert tool.calls == len(reads) == 1 + len(extra)
    visible = reads[-1]
    assert visible.citations[0].quote == quote
    assert visible.data == {"query_status": "sufficient"}
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert quote.rstrip("。") in result.result.text
    assert result.result.citations[0].citation_id == visible.citations[0].citation_id
    assert [(c.source_ref, c.source_version_ref) for c in result.result.citations] == [(source, version)]


def test_selected_statement_keeps_uncovered_facts_and_calculation_context() -> None:
    """只在核对原句时省略已展示数值的计算索引。工具调用和未展示项仍可按原标识读取。"""
    fact: dict[str, JsonValue] = {"fact_ref": "f1", "value": "15", "citation_id": "C1",
                                  "value_start_byte": 0, "value_end_byte": 2}
    original = TaskObservation(tool_ref="knowledge.search", status="success", observation_ref="page", text="摘录",
        citations=(replace(CITATION, citation_id="C1", quote="15 公里。"),),
        data={"numeric_facts": [fact]}, limitations=("仅东段",))

    def render(item: TaskObservation, *, statement: bool) -> dict[str, object]:
        message = ModelMessage(role=MessageRole.TOOL, tool_ref=item.tool_ref, tool_call_ref="search",
                               content_text=serialize_model_observation(item))
        text = source_tool_texts((message,), 0, answer_markers={"C1": "s1.1"}, selected_statement=statement)
        view: dict[str, object] = json.loads(text[0][1])
        assert view["limitations"] == ["仅东段"]
        return view

    assert "data" not in render(original, statement=True)
    assert render(original, statement=False)["data"] == original.data
    for change in ({"citation_id": "C2"}, {"value": "60"}, {"value_end_byte": 88}):
        other = replace(original, data={"numeric_facts": [{**fact, **change}]})
        assert render(other, statement=True)["data"] == other.data


@pytest.mark.anyio
@pytest.mark.parametrize(("first", "resolution"), [
    ("insufficient", "answer"), ("read_more", "insufficient"), ("supported", "answer"),
    ("insufficient", "repeat"), ("insufficient", "foreign"), ("insufficient", "revoked"),
    ("insufficient", "read_more"), ("insufficient", "other_subject"),
])
async def test_selected_knowledge_corrects_inconsistent_coverage_once_with_fresh_validation(
    first: str, resolution: str,
) -> None:
    """矛盾的判断和陈述都不采用。重提只用原检索结果，仍校验来源、权限与不足决定。"""
    class Search(Tool):
        @property
        def definition(self) -> ToolSpec:
            return knowledge_tool_spec("search")

    space, source, version = new_uuidv7_v1(), new_uuidv7_v1(), new_uuidv7_v1()
    quote = "现场参观券仅在签发当日有效。"

    async def read(_context: TaskToolContext) -> TaskObservation:
        citation = replace(CITATION, quote=quote, source_ref=source, space_ref=space, source_version_ref=version)
        return TaskObservation(tool_ref="knowledge.search", status="success", text=quote, citations=(citation,))

    entry = {"subject": "现场参观券", "text": quote, "source": "[^s1.1]"}
    draft = {"coverage": first, "statements": [] if first == "supported" else [entry]}
    answer = {"result": [entry]}
    corrections = {
        "insufficient": {"result": "insufficient"},
        "read_more": {"result": "read_more"},
        "repeat": draft,
        "foreign": {"result": [dict(entry, source="[^s1.2]")]},
        "other_subject": {"result": [dict(entry, subject="线上参观券")]},
    }

    def revise(_request: ModelRequest) -> ScriptResult:
        if resolution == "revoked":
            authorization.allowed = False
        return native_assistant_turn(json.dumps(corrections.get(resolution, answer), ensure_ascii=False))

    tool = Search(read)
    model = ScriptModel(native_tool_turn(("knowledge.search", {"query": "参观券", "source_refs": [source]})),
                        native_assistant_turn("尚未声明依据。"),
                        native_assistant_turn(json.dumps(draft, ensure_ascii=False)), revise,
                        task_ask_user_turn(TaskAskUser(question="请确认要核对的日期。")))
    runner, store, authorization, _, run = await setup_run(model, tool=tool)
    run = run.model_copy(update={
        "source_scope": (source,), "goal": "现场参观券次日还能使用吗？",
        "metadata": {**run.metadata, "space_ref": space, "explicit_source_selection": True,
                     "knowledge_scope": json.loads(source_binding().scope_json)},
    })
    store.runs[run.task_ref] = run
    result = await runner.run(run)
    search_request, choice, initial, retry, *more = model.requests
    assert not isinstance(choice, StructuredModelRequest)
    assert not isinstance(search_request, StructuredModelRequest)
    assert isinstance(initial, StructuredModelRequest) and isinstance(retry, StructuredModelRequest)
    assert initial.response_schema_json == retry.response_schema_json
    assert tool.calls == 1 and len(model_observations(retry, "knowledge.search")) == 1
    for request in (initial, retry):
        guidance = "\n".join(m.content_text for m in request.messages if m.role is MessageRole.SYSTEM)
        assert "read_more" in guidance and "insufficient" in guidance and "answer_marker" in guidance
        assert "calculator.compute" not in guidance and "task.prepare_document" not in guidance
    if resolution == "revoked":
        assert result.state is TaskState.REVOKED and not result.result and not more
    elif resolution == "read_more":
        assert len(more) == 1 and not isinstance(more[0], StructuredModelRequest)
        assert any(m.tool_ref == "answer_feedback" and m.content_text.startswith("请继续检索")
                   for m in more[0].messages)
        assert result.state is TaskState.WAITING_INPUT and not result.result
    elif resolution in ("repeat", "foreign", "other_subject"):
        assert result.state is TaskState.WAITING_INPUT and not result.result
        assert len(more) <= 1 and not any(isinstance(r, StructuredModelRequest) for r in more)
    else:
        assert result.result is not None and not more
        if resolution == "insufficient":
            assert result.state is TaskState.WAITING_INPUT and result.question is None
            assert result.reason == result.result.partial_reason == "evidence_incomplete"
            assert not result.result.citations and quote not in result.result.text
            assert not result.result.direct_quotes and result.result.limitations
        else:
            assert result.state is TaskState.COMPLETED and result.result.partial_reason is None
            assert [c.source_ref for c in result.result.citations] == [source]


@pytest.mark.parametrize(("question", "subject", "passage", "accepted"), [
    ("北馆的服务台位于几层？", "北馆", "北馆的服务台位于三层。", True),
    ("南馆的服务台位于几层？", "北馆", "北馆的服务台位于三层。", False),
    ("南馆的服务台位于几层？", "南馆", "北馆的服务台位于三层。", False),
    ("A-9 的承办人是谁？", "A-9", "A-90 由海桐负责。", False),
    ("A-9 的承办人是谁？", "", "A-90 由海桐负责。", False),
    ("A-90 的承办人是谁？", "A-9", "A-9 由海桐负责。", False),
    ("A-90 的承办人是谁？", "A-90", "柜台 A-90 由海桐负责。", True),
    ("编号 A-90 的柜台负责人？", "编号 A-90 的柜台", "柜台 A-90 由海桐负责。", True),
    ("编号 A-90 的柜台负责人？", "柜台 A-90", "柜台 A-90 由海桐负责。", True),
    ("编号 A-90 的柜台负责人？", "车位 A-90", "车位 A-90 由海桐负责。", False),
    ("A-90 和 A-91 的承办人是谁？", "", "A-90 由海桐负责。", False),
    ("A-90 的承办人是谁？", "A-90", "A-91 由海桐负责。", False),
    ("预约凭证可以延期吗？", "北馆预约凭证", "北馆预约凭证不可延期。", False),
    ("预约凭证可以延期吗？", "预约凭证", "北馆预约凭证不可延期。", True),
    ("南馆预约凭证可以延期吗？", "北馆预约凭证", "北馆预约凭证不可延期。", False),
    ("预约凭证可以延期吗？", "南馆预约凭证", "南馆预约凭证不可延期。", False),
    ("预约凭证可以延期吗？", "北馆预约凭证", "借阅凭证不可延期。", False),
    ("周末开馆吗？", "", "周末照常开放。", True),
])
def test_selected_answer_matches_subject_in_both_question_and_current_source(
    question: str, subject: str, passage: str, accepted: bool,
) -> None:
    """不能用同一属性、相似名称或编号前缀，替换问题里指定的对象。"""
    citation = replace(CITATION, quote=passage, source_label="北馆办事指南 A-90 登记表.pdf")
    observation = TaskObservation(tool_ref="knowledge.search", status="success", text="", citations=(citation,))
    entry = {"text": passage, "source": "[^s1.1]", "subject": subject}
    packet = json.dumps({"result": [entry]}, ensure_ascii=False)
    answer = sourced_statements(packet, {"[^s1.1]": citation.citation_id},
                                {citation.citation_id: (citation.source_ref, citation.source_version_ref)},
                                (observation,), selected_context=(question,))
    if accepted:
        assert isinstance(answer, tuple)
        text, declaration = answer
        assert passage in text and declaration.citation_ids == (citation.citation_id,)
    else:
        assert answer is None


@pytest.mark.parametrize(("question", "passage", "statement", "accepted"), [
    ("L-83 的宽度是多少米？", "L-83 宽度 2 米。", None, True),
    ("L-83 的宽度是多少米？", "L-83 长度 2 米。", None, False),
    ("L-83 的宽度是多少米？", "L-83 宽度上限 2 米。", "L-83 宽度 2 米。", False),
    ("L-83 的宽度是多少米？", "L-83 内框宽度 2 米。", "L-83 宽度 2 米。", False),
    ("L-83 的宽度是多少米？", "L-83 宽度 2 米，长度 5 米。", "L-83 宽度 5 米。", False),
    ("L-83 的宽度是多少米？", "L-83 宽度 2 米，长度 5 米。", "L-83 宽度 200 厘米。", True),
    ("L-83 的宽度是多少米？", "L-83 宽度 2 米。", "L-83 宽度 2 米，长度 2 米。", False),
    ("L-83 的宽度是多少米？", "L-83 宽度 2 米。", "L-83 宽度 2 秒。", False),
    ("L-83 的宽度是多少米？", "L-83 宽度 2 米。", "L-83 宽度 2 米。门已关闭。", False),
    ("L-83 的宽度是多少米？", "L-83 宽度 2 米以下。", "L-83 宽度 200 厘米。", False),
    ("L-83 的宽度是多少米？", "L-83 宽度为二十米。", None, True),
    ("L-83 的宽度是多少米？", "L-83 宽度为二十米。", "L-83 宽度为三十米。", False),
    ("L-83 的宽度是多少米？", "L-83 归入 M-28m 分类。", None, False),
    ("L-83 的宽度是多少米？", "L-83 宽度未记录，长度 2 米。", "L-83 的宽度为 2 米。", False),
    ("L-83 的单价是多少？", "L-83 运费 12 元。", None, False),
    ("L-83 的单价是多少美元？", "L-83 单价 48 元。", None, False),
    ("L-83 费用是多少？", "L-83 费用为 48 元。", "L-83 的费用为 48.00 元。", True),
    ("L-83 费用是多少？", "L-83 每次收取 48 元。", "L-83 的费用为 48.00 元。", False),
    ("L-83 静置时长是多少？", "L-83 开机需要 6 分钟。", None, False),
    ("L-83 的评价数量是多少？", "L-83 评价数量为 8 条。", None, True),
    ("L-83 免费样品有多少？", "L-83 免费样品有 12 件。", None, True),
    ("L-83 的尺寸是多少米？", "L-83 尺寸没有记录。", "L-83 尺寸 1 米。", False),
])
def test_selected_question_binds_requested_measure_to_current_statement_and_source(
    question: str, passage: str, statement: str | None, accepted: bool,
) -> None:
    """同一条读数同时证明字段和单位。不猜字段同义关系，也不把文字状态折算成数值。"""
    ref = CITATION.citation_id
    origin = replace(CITATION, quote=passage, source_label="L-83 租用须知 48 元.pdf")
    observation = TaskObservation(tool_ref="knowledge.search", status="success", text="", citations=(origin,))
    entry = {"text": statement or passage, "source": "[^s1.1]", "subject": "L-83"}
    packet = json.dumps({"result": [entry]})
    value = sourced_statements(packet, {"[^s1.1]": ref}, {ref: (origin.source_ref, origin.source_version_ref)},
                              (observation,), selected_context=(question, "L-83 每次收取 48 元。"))
    if accepted:
        assert isinstance(value, tuple)
        assert entry["text"] in value[0] and value[1].citation_ids == (ref,)
    else:
        assert value is None


def test_selected_measures_cannot_use_uncited_hits_or_exchange_sources() -> None:
    """两种单位可以由不同陈述证实，但不能交换出处或借用未引用的片段。"""
    first = replace(CITATION, quote="全程长 6 公里。")
    second = replace(CITATION, citation_id="C2", quote="全程用时 80 分钟。")
    refs = {"[^s1.1]": first.citation_id, "[^s1.2]": second.citation_id}
    observation = TaskObservation(tool_ref="knowledge.search", status="success", text="", citations=(first, second))
    originals = {c.citation_id: (c.source_ref, c.source_version_ref) for c in observation.citations}
    length = {"subject": "全程", "text": first.quote, "source": "[^s1.1]"}
    duration = {"subject": "全程", "text": second.quote, "source": "[^s1.2]"}
    for entries, allowed in (
        ([length], False), ([length, dict(duration, source="[^s1.1]")], False), ([duration, length], True),
    ):
        packet = json.dumps({"result": entries})
        reply = sourced_statements(packet, refs, originals, (observation,),
                                  selected_context=("全程长（公里）、用时（分钟）各是多少？",))
        assert isinstance(reply, tuple) is allowed
        if isinstance(reply, tuple):
            assert len(reply[1].citation_ids) == 2 and "[^" in reply[0]

    # 模拟同一标识的不同版本同时出现在观察中，不能按输入顺序让其中一个覆盖另一个。
    conflict = replace(first, source_version_ref="other-version", quote="全程长 8 公里。")
    other = replace(observation, citations=(conflict,))
    candidate = json.dumps({"result": [dict(length, text=conflict.quote)]})
    for records in ((observation, other), (other, observation)):
        rejected = sourced_statements(candidate, refs, originals, records, cover_all_sources=False,
                                      selected_context=("全程走多少公里？",))
        assert rejected is None


@pytest.mark.anyio
@pytest.mark.parametrize("question", ("月桥站的高度是多少米？", "月桥站的高度具体是多少米？"))
@pytest.mark.parametrize("matches", (False, True))
async def test_selected_answer_binds_the_origin_field_without_parsing_prompts(question: str, matches: bool) -> None:
    """同一有效引文不会因措辞变化而丢失。同值、同量纲的另一字段仍不能采用。"""
    class Search(Tool):
        @property
        def definition(self) -> ToolSpec:
            return knowledge_tool_spec("search")

    space, source, version = new_uuidv7_v1(), new_uuidv7_v1(), new_uuidv7_v1()
    excerpt = "月桥站的高度为 60 米。" if matches else "月桥站的宽度为 60 米。"

    async def read(_context: TaskToolContext) -> TaskObservation:
        item = replace(CITATION, quote=excerpt, source_ref=source, space_ref=space, source_version_ref=version)
        return TaskObservation(tool_ref="knowledge.search", status="success", text=excerpt, citations=(item,))

    tool = Search(read)
    entry = {"subject": "月桥站", "text": excerpt, "source": "[^s1.1]"}
    answer = {"result": [entry]}
    model = ScriptModel(native_tool_turn(("knowledge.search", {"query": question, "source_refs": [source]})),
                        native_assistant_turn(f"{excerpt}[^C1]"),
                        native_assistant_turn(json.dumps(answer, ensure_ascii=False)))
    runner, store, _, _, run = await setup_run(model, tool=tool)
    run = run.model_copy(update={
        "source_scope": (source,), "goal": question,
        "metadata": {**run.metadata, "space_ref": space, "explicit_source_selection": True,
                     "knowledge_scope": json.loads(source_binding().scope_json)},
    })
    store.runs[run.task_ref] = run
    result = await runner.run(run)
    assert tool.calls == 1
    if not matches:
        assert result.state is not TaskState.COMPLETED and result.result is None
        return
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert len(model.requests) == 3
    assert excerpt in result.result.text and [c.source_ref for c in result.result.citations] == [source]


def test_selection_uses_history_only_to_resolve_a_subject_never_as_evidence() -> None:
    """只用紧邻的合法回答解释指代，历史文本不能替代原文。"""
    question = "上一轮提到的证件第二天有效吗？"
    previous = "临时证当天有效。"
    history: list[JsonValue] = [{"role": "assistant", "text": previous}]
    assert selected_question_context(question, history) == (question, previous)
    assert selected_question_context(question, [{"role": "system", "text": previous}]) == (question,)
    assert selected_question_context("能再说明一下吗？", history) == ("能再说明一下吗？", previous)
    context = selected_question_context(question, history)
    claim = json.dumps({"result": [
        {"source": "[^s1.1]", "subject": "临时证", "text": previous},
    ]})
    for quote, valid in ((previous, True), ("其他证件另行办理。", False)):
        citation = replace(CITATION, quote=quote)
        observation = TaskObservation(tool_ref="knowledge.search", status="success", text="", citations=(citation,))
        result = sourced_statements(claim, {"[^s1.1]": citation.citation_id},
                                    {citation.citation_id: (citation.source_ref, citation.source_version_ref)},
                                    (observation,), selected_context=context)
        assert isinstance(result, tuple) is valid
        if isinstance(result, tuple):
            assert result[1].citation_ids and previous in result[0]


@pytest.mark.parametrize("repeats", [1, 2, 4])
def test_repeated_selected_followup_keeps_the_antecedent_but_rechecks_current_evidence(repeats: int) -> None:
    """连续追问的简答可能只剩指代，展开后的名称仍需要当前原文和来源版本。"""
    question = "刚才说的通行证下个月还有效吗？"
    original = "北港通行证有效期为本月。"
    answer = "此证限当月使用。"
    history: list[JsonValue] = [
        {"role": "user", "text": "入园要什么通行证？"}, {"role": "assistant", "text": original},
    ]
    for _ in range(repeats):
        history.extend([{"role": "user", "text": question}, {"role": "assistant", "text": answer}])
    context = selected_question_context(question, history)
    assert context[0] == question and original in context and answer in context
    packet = json.dumps({"result": [
        {"source": "[^s1.1]", "subject": "北港通行证", "text": answer},
    ]})
    current = replace(CITATION, quote=original + answer)
    markers = {"[^s1.1]": current.citation_id}
    originals = {current.citation_id: (current.source_ref, current.source_version_ref)}
    for citation, accepted in ((current, True), (replace(current, quote="南港通行证。" + answer), False)):
        obs = TaskObservation(tool_ref="knowledge.search", status="success", text="", citations=(citation,))
        value = sourced_statements(packet, markers, originals, (obs,), selected_context=context)
        assert isinstance(value, tuple) is accepted
        if isinstance(value, tuple):
            assert value[1].citation_ids and answer in value[0]
        assert sourced_statements(packet, markers, {}, (obs,), selected_context=context) is None
        stale = {current.citation_id: (current.source_ref, new_uuidv7_v1())}
        assert sourced_statements(packet, markers, stale, (obs,), selected_context=context) is None


@pytest.mark.parametrize(("role", "body"), [
    ("user", "刚才说的停车证下个月还有效吗？"),
    ("user", ""),
    ("assistant", "刚才说的通行证下个月还有效吗？"),
    ("history_status", "刚才说的通行证下个月还有效吗？"),
])
def test_repeated_followup_cannot_cross_a_topic_or_history_boundary(role: str, body: str) -> None:
    """遇到另一问题、缺失问句或不可用的会话记录时不向前匹配。"""
    question = "刚才说的通行证下个月还有效吗？"
    history: list[JsonValue] = [
        {"role": "assistant", "text": "先前的通行证由北港办理。"},
        {"role": role, "text": body},
        {"role": "assistant", "text": "只在当月有效。"},
    ]
    assert selected_question_context(question, history) == (question, "只在当月有效。")
    history[1] = {"role": "user", "text": question}
    history[0] = {"role": "history_status", "text": "先前材料已撤权。"}
    assert selected_question_context(question, history) == (question, "只在当月有效。")
    history.pop()
    assert selected_question_context(question, history) == (question,)


def test_upload_paraphrase_binds_every_selected_version_to_an_original_inline_citation() -> None:
    """行内脚注和逐项陈述须覆盖选定版本，直接引语须能逐字绑定到相应原文。"""
    files = tuple(UploadedVersion(operation_ref=new_uuidv7_v1(), source_ref=new_uuidv7_v1(),
                                  source_version_ref=new_uuidv7_v1(),
                                  filename=f"资料{index}.pdf") for index in range(2))
    scope = UploadQuestionSources(space_ref=new_uuidv7_v1(), versions=files)
    citations = tuple(replace(CITATION, citation_id=str(i), space_ref=scope.space_ref, source_ref=f.source_ref,
                              source_version_ref=f.source_version_ref, quote="每月复核") for i, f in enumerate(files))
    evidence = TaskObservation(tool_ref="knowledge.search", status="success", text="", citations=citations)
    text = "甲按月复核。[^0] 乙也按月复核。[^1]"
    def declare(body: str, observed: tuple[TaskObservation, ...]) -> TaskAnswerDeclaration | TaskValidationIssue:
        return inline_declaration(body, scope.original_citations(observed), observed)

    declaration = declare(text, (evidence,))
    assert isinstance(declaration, TaskAnswerDeclaration) and declaration.citation_ids == ("0", "1")
    for changed in (replace(citations[1], source_version_ref=new_uuidv7_v1()),
                    replace(citations[1], requires_context=True), replace(citations[1], quote=None)):
        assert not scope.original_citations((replace(evidence, citations=(citations[0], changed)),))
    assert isinstance(declare("两份都按月复核。[^0]", (evidence,)), TaskValidationIssue)
    assert isinstance(declare("“每月复核”" + text, (evidence,)), TaskValidationIssue)
    quoted = declare('甲要求“每月复核”[^0]，乙要求「每月复核」[^1]。', (evidence,))
    assert isinstance(quoted, TaskAnswerDeclaration)
    assert [(q.citation_id, q.text) for q in quoted.direct_quotes] == [("0", "每月复核"), ("1", "每月复核")]
    assert isinstance(declare('甲要求“每天复核”[^0]，乙按月复核。[^1]', (evidence,)), TaskValidationIssue)
    row = replace(citations[1], quote='单元格 A12 是电量，B12 是 12，C12 是 MWh')
    with_row = (replace(evidence, citations=(citations[0], row)),)
    cells = declare('甲按月复核。[^0] 乙表中“电量”为 12，单位是“MWh” [^1]。', with_row)
    assert isinstance(cells, TaskAnswerDeclaration)
    assert [(v.citation_id, v.text) for v in cells.direct_quotes] == [("1", "电量"), ("1", "MWh")]
    assert isinstance(declare('甲按月复核。[^0] 乙表中“电量”。另一个数字[^1]', with_row), TaskValidationIssue)
    single = scope.model_copy(update={"versions": (files[0],)})
    sole = (replace(evidence, citations=citations[:1]),)
    assert isinstance(inline_declaration('每月复核。[^0] 附注写作“每月复核”。', single.original_citations(sole), sole),
                      TaskAnswerDeclaration)
    short = '甲要求“每月复核” [^s1.1]，乙要求「每月复核」[^s1.2]。'
    markers = source_markers((evidence,), scope.original_citations((evidence,)))
    expanded = bind_answer_markers(short, markers)
    assert expanded == '甲要求“每月复核” [^0]，乙要求「每月复核」[^1]。'
    assert declare(expanded, (evidence,)) == quoted
    assert bind_answer_markers("`[^s1.2]`", markers) == "`[^s1.2]`"

    statements = [{"text": "甲原文为“每月复核”。", "source": "[^s1.1]"}, {"text": "乙每月复核。", "source": "[^s2.1]"}]
    observed = (replace(evidence, citations=(citations[0], replace(citations[0], citation_id="hidden"))),
                replace(evidence, citations=citations[1:]))
    originals = scope.original_citations(observed)
    shown = {"[^s1.1]": "0", "[^s2.1]": "1"}

    def stated(rows: list[dict[str, str]]) -> object:
        return sourced_statements(json.dumps({"statements": rows}, ensure_ascii=False), shown, originals, observed)

    resolved = stated(statements)
    assert isinstance(resolved, tuple)
    body, adopted = resolved
    assert body.splitlines() == ["- 甲原文为“每月复核”。 [^0]", "- 乙每月复核。 [^1]"]
    assert adopted.citation_ids == ("0", "1") and adopted.direct_quotes[0].citation_id == "0"
    assert stated(statements[:1]) is None
    assert stated([statements[0], dict(statements[1], source="[^other]")]) is None
    assert stated([dict(statements[0], text="“每周复核”"), statements[1]]) is None
    assert stated([dict(statements[0], text="甲[^s1.2]"), statements[1]]) is None
    assert stated([dict(statements[0], source="[^s1.2]"), statements[1]]) is None
    assert not scope.original_citations((replace(observed[0], limitations=("待复核",)), observed[1]))
    assert not scope.original_citations((evidence, replace(evidence, status="unavailable")))


def test_numeric_projection_preserves_fact_identity_and_explicit_original_reread() -> None:
    """计算元数据沿原数组按需读取；正文与引用保持完整，无引文的记录不能隐去解释。"""
    fact: dict[str, JsonValue] = {"fact_ref": "fact_1", "value": "2", "unit": "", "unit_status": "unspecified",
            "citation_id": CITATION.citation_id, "source_context": "原值 2，单位未确认",
            "value_start_byte": 9, "value_end_byte": 10}
    uncovered = {**fact, "fact_ref": "fact_2", "citation_id": "other"}
    original = TaskObservation(tool_ref="knowledge.read", status="success", text="原文见引用",
        observation_ref="step_original", citations=(replace(CITATION, quote="原值 2，单位未确认"),),
        data={"numeric_facts": [fact, fact]}, source_refs=("source_a",) * 30)
    visible = model_observation(original)
    assert visible.source_refs == ("source_a",)
    assert [(item.citation_id, item.quote) for item in visible.citations] == [
        (item.citation_id, item.quote) for item in original.citations]
    assert visible.sources[visible.citations[0].source_index].source_ref == CITATION.source_ref
    assert visible.data == original.data
    at_limit = replace(original, data={"numeric_facts": [fact] * 8})
    assert model_observation(at_limit).data == at_limit.data
    assert original.data["numeric_facts"] == [fact, fact]
    assert model_observation(original, include_numeric_facts=True).data == original.data
    unquoted = replace(original, data={"numeric_facts": [fact, uncovered, *([fact] * 7)]})
    assert model_observation(unquoted).data == unquoted.data
    grouped = replace(unquoted, citations=(*original.citations, replace(CITATION, citation_id="other", quote="2")))
    assert model_observation(grouped).data["numeric_fact_pages"] == [
        {"citation_id": CITATION.citation_id, "start": 0, "limit": 1},
        {"citation_id": "other", "start": 1, "limit": 1},
        {"citation_id": CITATION.citation_id, "start": 2, "limit": 7}]
    assert model_observation(replace(original, observation_ref=None)).data == original.data
    page = page_observation(original, original_ref="step_original", component="data",
                            data_path=("numeric_facts",), start=0, limit=1)
    assert model_observation(page).data == {"numeric_facts": [fact]}


def test_numeric_ranges_fit_the_declared_observation_contract() -> None:
    """同一引文超过一页时，目录中的每段都能直接通过读取合同且不漏项。"""
    observation = TaskObservation(tool_ref="knowledge.read", status="success", text="已读取。",
        observation_ref="procedure", citations=(replace(CITATION, quote="原件"),),
        data={"numeric_facts": [{"citation_id": CITATION.citation_id}] * (OBSERVATION_PAGE_LIMIT + 1)})
    directory = model_observation(observation).data
    assert isinstance(directory["numeric_fact_read"], dict)
    assert isinstance(directory["numeric_fact_pages"], list)
    actual = []
    for part in directory["numeric_fact_pages"]:
        assert isinstance(part, dict) and part["citation_id"] == CITATION.citation_id
        args = ReadObservationArguments.model_validate({
            **directory["numeric_fact_read"], "start": part["start"], "limit": part["limit"]})
        actual.append((args.start, args.limit))
    assert actual == [(0, OBSERVATION_PAGE_LIMIT), (OBSERVATION_PAGE_LIMIT, 1)]


def test_numeric_fact_directory_rereads_original_records_through_runtime() -> None:
    """真实工具回读支持按目录分页及完整读取，不重复执行资料工具或丢失计算身份。"""
    async def scenario() -> None:
        facts: list[JsonValue] = [{"fact_ref": f"original_{index}", "citation_id": "C1", "value": str(index),
                                  "source_context": f"原始数值 {index}"} for index in range(217)]
        original = TaskObservation(tool_ref="knowledge.search", status="success", text="原文见引用",
            citations=(replace(CITATION, quote="、".join(str(index) for index in range(217))),),
            data={"numeric_facts": facts})
        async def source(_context: TaskToolContext) -> TaskObservation:
            return original

        def respond(request: ModelRequest) -> ScriptResult:
            if not model_calls(request, "knowledge.search"):
                return native_tool_turn(("knowledge.search", {}))
            reads = model_calls(request, "task.observe")
            observed = model_observations(request, "knowledge.search")[-1]
            if not reads:
                assert observed.data["numeric_fact_pages"] == [{"citation_id": "C1", "start": 0, "limit": 217}]
                read = observed.data["numeric_fact_read"]
                assert isinstance(read, dict)
                return native_tool_turn(("task.observe", {**read, "start": 210, "limit": 7}))
            page = model_observations(request, "task.observe")[-1]
            if len(reads) == 1:
                assert page.data["numeric_facts"] == facts[210:]
                return native_tool_turn(("task.observe", {"observation_ref": observed.observation_ref}))
            assert page.data["numeric_facts"] == facts
            return task_answer_turns(TaskFinish(answer="原文及计算记录均可读取。[^C1]", citation_ids=("C1",)))

        model, real_tool = ScriptModel(*(respond for _ in range(4))), Tool(source)
        runner, store, _, _, run = await setup_run(model, tool=real_tool)
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and real_tool.calls == 1
        stored = next(step for step in store.journal[run.task_ref] if "original_216" in (step.result_json or ""))
        assert stored.result_json and _OBSERVATION.validate_json(stored.result_json).data == original.data
    asyncio.run(scenario())


def test_native_requests_advance_explicit_data_pages_without_recompiling_old_pages() -> None:
    """每轮只校验一次真实 ModelRequest；五个顺序页面保留原观察和末尾游标。"""
    async def scenario() -> None:
        limit = 64
        raw = TaskObservation(tool_ref="knowledge.search", status="success", text="原目录记录。",
            citations=(CITATION,), data={"records": [{"record_ref": f"record_{index}", "citation_id": "C1",
                                                    "payload": "甲" * 128} for index in range(1000)]})
        raw_records = raw.data["records"]
        assert isinstance(raw_records, list)

        async def source(_context: TaskToolContext) -> TaskObservation:
            return raw

        original_refs: list[str] = []
        page_requests: list[ModelRequest] = []
        page_starts: list[int] = []

        def fits(request: ModelRequest) -> None:
            payload = json.dumps(asdict(request), ensure_ascii=False, allow_nan=False,
                                 separators=(",", ":")).encode()
            assert len(payload) <= request.max_input_bytes

        def respond(request: ModelRequest) -> ScriptResult:
            searches, rereads = model_calls(request, "knowledge.search"), model_calls(request, "task.observe")
            if not searches:
                return native_tool_turn(("knowledge.search", {}))
            pages = model_observations(request, "task.observe")
            if not rereads:
                original, = model_observations(request, "knowledge.search")[-1:]
                assert original.data["records"] and original.observation_ref
                original_refs.append(original.observation_ref)
                return native_tool_turn(("task.observe", {"observation_ref": original.observation_ref,
                    "component": "data", "data_path": ["records"], "start": 0, "limit": limit}))

            page, = pages[-1:]
            assert page.view and page.view.component == "data" and page.view.total == 1000
            records = page.data["records"]
            assert isinstance(records, list) and records
            assert records == raw_records[page.view.start:page.view.end_exclusive]
            page_requests.append(request)
            page_starts.append(page.view.start)
            if len(page_requests) == 5:
                assert page.view.end_exclusive == 5 * limit
                return task_answer_turns(TaskFinish(answer="已核对五个明确记录窗口，其余记录仍有索引。[^C1]",
                                                   citation_ids=("C1",)))
            return native_tool_turn(("task.observe", {"observation_ref": page.view.original_observation_ref,
                "component": "data", "data_path": ["records"], "start": page.view.end_exclusive,
                "limit": limit}))

        model, real_tool = ScriptModel(*(respond for _ in range(9)), request_validator=fits), Tool(source)
        runner, store, _, _, run = await setup_run(model, tool=real_tool,
            limits=RuntimeLimits(input_bytes=1_000_000))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.round.model_calls == 8
        assert len(model.validated_requests) == len(model.requests) == 8
        assert len(page_requests) == 5 and page_starts == [0, 64, 128, 192, 256]
        assert real_tool.calls == 1 and original_refs
        original = next(step for step in store.journal[run.task_ref] if step.kind == "tool"
                        and "record_999" in (step.result_json or ""))
        assert original.result_json and "record_999" in original.result_json
    asyncio.run(scenario())


def test_linked_replies_keep_original_goal_and_all_answers_when_history_and_evidence_fold() -> None:
    """真实两次补答经新轮和工具批次进入模型，旧会话折叠不替换目标或任何原问答。"""
    async def scenario() -> None:
        goal = "核对项目成本、期间与实施条件。\n" * 60
        questions = ("核对哪个业务单元？\n" * 40, "采用哪个期间？\n" * 40)
        answers = ("甲业务单元，包含已批准项目。\n" * 80, "本年度，排除下年度规划。\n" * 80)
        history = [
            {"role": "user", "text": "旧会话中的用户背景。\n" * 3000},
            {"role": "assistant", "text": "旧会话中的助手答复。\n" * 3000},
        ]

        def fits(request: ModelRequest) -> None:
            """真实中立请求及工具定义共同受同一个 UTF-8 JSON 限额约束。"""
            payload = json.dumps(asdict(request), ensure_ascii=False, allow_nan=False,
                                 separators=(",", ":")).encode()
            assert len(payload) <= request.max_input_bytes

        async def evidence(_context: TaskToolContext) -> TaskObservation:
            """追加足以触发历史与工具正文折叠的完整证据。"""
            return TaskObservation(tool_ref="knowledge.search", status="success",
                text="本轮完整原文证据。\n" * 5000, citations=(replace(CITATION, quote="本轮完整原文证据。"),))

        model = ScriptModel(
            task_ask_user_turn(TaskAskUser(question=questions[0])),
            task_ask_user_turn(TaskAskUser(question=questions[1])),
            native_tool_turn(("knowledge.search", {"query": "成本"}),
                             ("knowledge.search", {"query": "实施条件"})),
            task_answer_turns(TaskFinish(answer="已结合两次补答及本轮资料完成核对。[^C1]", citation_ids=("C1",))),
            request_validator=fits,
        )
        runner, store, auth, clock, admitted = await setup_run(
            model, tool=Tool(evidence), limits=RuntimeLimits(input_bytes=32768))
        store._save_run(admitted.model_copy(update={"goal": goal, "metadata": {"history": history}}))
        waiting = await runner.run(admitted)
        service = TaskService(store, runner, auth, clock=clock,
                              runtime_configuration=RuntimeConfiguration(limits=admitted.round.limits))
        try:
            for index, answer in enumerate(answers):
                assert waiting.state is TaskState.WAITING_INPUT and waiting.question == questions[index]
                assert waiting.question_step_ref is not None
                await service.answer_input(OWNER, admitted.task_ref, expected_revision=waiting.revision,
                    answer=answer, request_key=f"reply_{index}", round_number=waiting.round.number,
                    question_step_ref=waiting.question_step_ref)
                waiting = await service.wait(OWNER, admitted.task_ref, timeout_seconds=1)
        finally:
            await service.aclose()

        assert waiting.state is TaskState.COMPLETED and waiting.round.number == 3
        assert len(model.requests) == len(model.validated_requests) == 5
        request = model.requests[-1]
        assert any(message.role is MessageRole.USER and message.content_text == goal for message in request.messages)
        question_calls = model_calls(request, "task.ask_user")
        question_replies = [message for message in request.messages
                            if message.role is MessageRole.TOOL and message.tool_ref == "task.ask_user"]
        assert [json.loads(call.arguments_json)["question"] for call in question_calls] == list(questions)
        assert [json.loads(reply.content_text)["answer"] for reply in question_replies] == list(answers)
        assert [reply.tool_call_ref for reply in question_replies] == [call.call_ref for call in question_calls]
        assert not any(message.content_text == item["text"] for item in history for message in request.messages)
        receipts = [json.loads(message.content_text) for message in request.messages
                    if message.role in {MessageRole.USER, MessageRole.ASSISTANT}
                    and message.content_text.startswith("{")]
        assert {receipt["stored_message"] for receipt in receipts} == {1, 2}
        calls = model_calls(request, "knowledge.search")
        replies = [message for message in request.messages
                   if message.role is MessageRole.TOOL and message.tool_ref == "knowledge.search"]
        assert len(calls) == len(replies) == 2
        assert {reply.tool_call_ref for reply in replies} == {call.call_ref for call in calls}
        restored, = model_observations(request, "knowledge.search")
        assert [(item.citation_id, item.quote) for item in restored.citations] == [("C1", "本轮完整原文证据。")]
        assert all(json.loads(reply.content_text).get("content_available") is False for reply in replies)
        stored = await store.get(OWNER, admitted.task_ref)
        assert stored.goal == goal and tuple(item.answer for item in stored.user_inputs) == answers
    asyncio.run(scenario())


def test_declared_source_without_excerpt_that_exceeds_capacity_cannot_complete() -> None:
    """无法精简的已选原观察超限时停止交付，不能再折叠为索引后继续完成。"""
    async def scenario() -> None:
        data: dict[str, JsonValue] = {"records": "原始记录" * 20000}

        async def evidence(_context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="该结果没有独立摘录。",
                                   citations=(replace(CITATION, quote=None, interpretation=None),), data=data)

        def validate_bytes(request: ModelRequest) -> None:
            payload = json.dumps(asdict(request), ensure_ascii=False, allow_nan=False,
                                 separators=(",", ":")).encode()
            if len(payload) > request.max_input_bytes:
                raise ModelInputTooLarge("model_input_too_large")

        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            task_answer_turns(TaskFinish(answer="已完成总结。[^C1]", citation_ids=("C1",))),
            request_validator=validate_bytes)
        tool = Tool(evidence)
        runner, store, _, _, run = await setup_run(model, tool=tool, limits=RuntimeLimits(input_bytes=32768))
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "model_input_too_large"
        assert result.result is None and store.rounds[(run.task_ref, 1)].result is None
        assert len(model.requests) == result.round.model_calls == 2 and len(model.validated_requests) == 3
        rejected = model.validated_requests[-1]
        restored, = model_observations(rejected, "knowledge.search")
        assert restored.data == data and not rejected.tools and tool.calls == 1

    asyncio.run(scenario())


def test_required_goal_and_reply_that_exceed_bytes_fail_before_model_dispatch() -> None:
    """必要正文自身超容时保持原文并停在派发前，不能折叠原目标来挤入补答。"""
    async def scenario() -> None:
        goal, answer = "核对原始项目条件。\n" * 500, "包含全部已批准业务单元。\n" * 500

        def validate_bytes(request: ModelRequest) -> None:
            """按完整 UTF-8 JSON 拒绝实际超限输入。"""
            payload = json.dumps(asdict(request), ensure_ascii=False, allow_nan=False,
                                 separators=(",", ":")).encode()
            if len(payload) > request.max_input_bytes:
                raise ModelInputTooLarge("model_input_too_large")

        model = ScriptModel(task_ask_user_turn(TaskAskUser(question="范围是什么？")),
                            request_validator=validate_bytes)
        runner, store, auth, clock, admitted = await setup_run(
            model, limits=RuntimeLimits(input_bytes=32768))
        store._save_run(admitted.model_copy(update={"goal": goal}))
        waiting = await runner.run(admitted)
        assert waiting.state is TaskState.WAITING_INPUT and waiting.question_step_ref is not None
        service = TaskService(store, runner, auth, clock=clock,
                              runtime_configuration=RuntimeConfiguration(limits=admitted.round.limits))
        try:
            await service.answer_input(OWNER, admitted.task_ref, expected_revision=waiting.revision,
                answer=answer, request_key="oversize_reply", round_number=waiting.round.number,
                question_step_ref=waiting.question_step_ref)
            result = await service.wait(OWNER, admitted.task_ref, timeout_seconds=1)
        finally:
            await service.aclose()

        assert result.state is TaskState.WAITING_INPUT and result.reason == "model_input_too_large"
        assert len(model.requests) == 1 and len(model.validated_requests) == 2
        rejected = model.validated_requests[-1]
        assert any(message.role is MessageRole.USER and message.content_text == goal for message in rejected.messages)
        assert any(message.role is MessageRole.TOOL and message.tool_ref == "task.ask_user"
                   and json.loads(message.content_text)["answer"] == answer
                   for message in rejected.messages)
        assert result.round.model_calls == 0 and rejected.max_input_bytes == 32768
    asyncio.run(scenario())


def test_roles_cannot_add_citations_to_a_tool_receipt() -> None:
    """不可从历史转述、失败调用或目录补造一条已读记录。"""
    from app.application.answers.table_evidence import read_rows

    row = replace(CITATION, sheet="原表", row=2, quote="A2 · 0071")
    receipt = TaskObservation(tool_ref="knowledge.search", text="", status="success", citations=(row,),
                              data={"evidence_views": [{"citation_id": row.citation_id, "row_cells": [["A2", 5, 9]]}]})
    for changed in (replace(receipt, status="rejected"), replace(receipt, tool_ref="knowledge.catalog"),
                    replace(receipt, tool_ref="task.prepare_answer"), replace(receipt, data={})):
        assert not any(read_rows((changed,)).values())


def test_markers_remain_bound_to_original_rows_and_visible_scope() -> None:
    """显式选择行号后仅向下游投影对应原件。"""
    cells = ("0012345", "001234", "001234")
    rows = tuple(replace(CITATION, citation_id=f"r{i}", space_ref="s", source_ref=f"f{i}", sheet="表",
                         row=2, quote=cell) for i, cell in enumerate(cells))
    result = TaskObservation(tool_ref="knowledge.search", text="", observation_ref="receipt", status="success",
        citations=rows, source_refs=tuple(r.source_ref for r in rows))
    catalog = TaskObservation(tool_ref="knowledge.catalog", text="", status="success")
    pair = (catalog, result)
    originals = {c.citation_id: (c.source_ref, c.source_version_ref) for c in rows[1:]}
    message = ModelMessage(role=MessageRole.TOOL, tool_ref=result.tool_ref, tool_call_ref="call",
                           content_text=serialize_model_observation(result))
    aliases = source_markers(pair, originals)
    visible = json.loads(source_tool_texts((message,), 0, answer_markers=aliases, focus_on_marked=True)[0][1])
    assert [c["citation_id"] for c in visible["citations"]] == ["r1", "r2"]
    assert visible["data"]["all_citations"]["observation_ref"] == "receipt"
    assert not source_tool_texts((message,), 0, answer_markers={"alien": "s1.7"}, focus_on_marked=True)
    markers = {f"[^{a}]": ref for ref, a in aliases.items()}
    partial = '{"statements":[{"text":"只取第二份","source":"[^s2.2]"}]}'
    assert not sourced_statements(partial, markers, originals, pair)
    accepted = sourced_statements(partial, markers, originals, pair, cover_all_sources=False)
    assert isinstance(accepted, tuple) and accepted[1].citation_ids == ("r1",)
    labels = ("其他.xlsx", "西区.xlsx", "东区.xlsx")
    named = replace(result, citations=tuple(replace(c, source_label=labels[i]) for i, c in enumerate(rows)))
    display = sourced_statements(partial, markers, originals, (catalog, named), cover_all_sources=False)
    assert isinstance(display, tuple) and "西区.xlsx" in display[0] and "东区.xlsx" not in display[0]
    hostile = replace(named, citations=(rows[0], replace(rows[1], source_label="引用`[^r2]"), rows[2]))
    safe = sourced_statements(partial, markers, originals, (catalog, hostile), cover_all_sources=False)
    assert isinstance(safe, tuple) and "[^r2]" not in safe[0]
    assert not sourced_statements(partial.replace("s2.2", "s2.1"), markers, originals, pair, cover_all_sources=False)


@pytest.mark.parametrize(("statement", "accept"), (
    ("录入表.xlsx 中登记的地点是柳园。", True),
    ("文件名为录入表.xlsx，签到地点是柳园。", True),
    ("请见`录入表.xlsx`第 7 行。", True),
    ("原件是《录入表.xlsx》。", True),
    ("地点是柳园，详见 .xlsx 文件。", True),
    ("表中备注为“参照说明.pdf办理”。", True),
    ("活动手册.docx 中未提到该编号。", False),
    ("其他录入表.xlsx 提到柳园。", False),
    ("文件名为领用表.xlsx。", False),
    ("录入表.xlsx 及另一份附件.jpg 均有记录。", False),
    ("见`文稿.PDF`。", False),
    ("见《副本.png》。", False),
    ("请查看 副本.JPEG。", False),
    ("参见说明.docx第七节。", False),
    ("文件名为**临时表.xlsx**。", False),
    ("请以 Final List.xlsx 为准。", False),
))
def test_table_source_name_matches_each_statement_before_display(statement: str, accept: bool) -> None:
    """逐条核对回答中的显式文件名。允许原文中的真实备注，自动添加文件名不能补救错引。"""
    row = replace(CITATION, source_label="录入表.xlsx", sheet="记录", row=7,
                  quote="地点 柳园，备注 参照说明.pdf办理。")
    tool = TaskObservation(tool_ref="knowledge.search", status="success", text="", citations=(row,))
    packet = json.dumps({"statements": [{"text": statement, "source": "[^s1.1]"}]})
    result = sourced_statements(packet, {"[^s1.1]": row.citation_id},
                               {row.citation_id: (row.source_ref, row.source_version_ref)},
                               (tool,), cover_all_sources=False)
    if accept:
        assert isinstance(result, tuple) and not result[1].limitations
        assert result[1].citation_ids == (row.citation_id,)
    else:
        assert result is None


@pytest.mark.parametrize("bad_first", (True, False))
def test_wrong_table_name_rejects_the_declaration_even_if_other_rows_match(bad_first: bool) -> None:
    """同一行还有独立且有效的陈述时，只保留已核对内容并说明限制。不能因此丢掉另一行。"""
    rows = tuple(replace(CITATION, citation_id=key, source_ref=key, sheet="清单", row=3,
                         source_label=f"{place}.xlsx", quote=f"编号 AX-55，地点 {place}")
                 for key, place in (("a", "西园"), ("b", "东园")))
    tool = TaskObservation(tool_ref="knowledge.search", status="success", text="", citations=rows)
    wrong = {"source": "[^s1.1]", "text": "报名说明.docx 未提到 AX-55。"}
    first = {"source": "[^s1.1]", "text": "西园.xlsx 登记了 AX-55。"}
    other = {"source": "[^s1.2]", "text": "东园登记了 AX-55。"}

    def parse(*claims: dict[str, str]) -> tuple[str, TaskAnswerDeclaration] | Literal["needs_evidence"] | None:
        return sourced_statements(json.dumps({"statements": claims}), {"[^s1.1]": "a", "[^s1.2]": "b"},
                                  {r.citation_id: (r.source_ref, r.source_version_ref) for r in rows},
                                  (tool,), cover_all_sources=False)

    assert (parse(wrong, first, other) if bad_first else parse(first, other, wrong)) is None
    accepted = parse(first, other)
    assert isinstance(accepted, tuple)
    text, declared = accepted
    assert "西园.xlsx" in text and "东园.xlsx" in text and declared.citation_ids == ("a", "b")
    assert not declared.limitations and not declared.direct_quotes
    assert parse(wrong, other) is None
    assert parse({**wrong, "source": "[^s1.2]"}, first) is None


@pytest.mark.parametrize(("names", "line", "match"), (
    (("归档.pdf.xlsx",), "文件名为归档.pdf.xlsx。", True),
    (("day 1.xlsx",), "记录见 day 1.xlsx。", True),
    (("day.xlsx",), "记录来自holiday.xlsx。", False),
    (("表.xlsx",), "资料见清单-表.xlsx。", False),
    (("汇总.xlsx",), "“联络.docx” 中列了明细，联络.docx 可查。", False),
    (("汇总.xlsx",), "表格内容为“联络.docx”。", True),
    (("工作簿.xlsx",), "另见 A.xlsx与工作簿.xlsx。", False),
    (("工作簿.xlsx",), "数据没有另附 .pdf 或 .xlsx 文件。", True),
))
def test_table_source_name_uses_whole_labels_and_scoped_quotes(
    names: tuple[str, ...], line: str, match: bool,
) -> None:
    """同名尾缀、带空格的原件和原文提到的文件分别核验。"""
    from app.application.answers.citations import cited_filenames_match

    assert cited_filenames_match(line, names, ("联络.docx",)) is match


def test_table_filenames_are_bound_to_the_selected_row_and_not_declared_as_cell_quotes() -> None:
    """文件名来自对应的知识库原件。同行引文、数量和脚注仍按实际选中的行核验。"""
    from app.application.answers.citations import answer_citations
    from app.application.answers.quantities import quantity_issue

    rows = tuple(replace(CITATION, citation_id=ref, source_ref=ref, sheet="签收清单", row=2, space_ref="s",
                         source_label=f"{side}签收表.xlsx", quote=f"编号 ZX-07，线路 {side}，地点 {place}")
                 for ref, side, place in (("a", "南线", "白杨厅"), ("b", "北线", "玉兰厅")))
    observed = TaskObservation(tool_ref="knowledge.search", text="", observation_ref="found", status="success",
                               citations=rows, source_refs=("a", "b"))
    originals = {c.citation_id: (c.source_ref, c.source_version_ref) for c in rows}
    markers = {"[^s1.1]": "a", "[^s1.2]": "b"}

    def parse(
        first: str, result: TaskObservation = observed,
    ) -> tuple[str, TaskAnswerDeclaration] | Literal["needs_evidence"] | None:
        return sourced_statements(json.dumps({"statements": [
            {"text": first, "source": "[^s1.1]"},
            {"text": '北线见"北线签收表.xlsx"的签收清单第2行，地点为玉兰厅。', "source": "[^s1.2]"},
        ]}), markers, originals, (result,), cover_all_sources=False)

    first = "编号 ZX-07 记录在「南线签收表.xlsx」的签收清单第2行，南线地点为“白杨厅”。"
    answer = parse(first)
    assert isinstance(answer, tuple)
    body, declaration = answer
    assert body.splitlines() == [
        "- 编号 ZX-07 记录在`南线签收表.xlsx`的签收清单第2行，南线地点为“白杨厅”。 [^a]",
        "- 北线见`北线签收表.xlsx`的签收清单第2行，地点为玉兰厅。 [^b]",
    ]
    assert declaration.citation_ids == ("a", "b")
    assert [(q.citation_id, q.text) for q in declaration.direct_quotes] == [("a", "白杨厅")]
    assert quantity_issue(body, tuple(answer_citations(body)), (observed,), (),
                          citations={c.citation_id: c for c in rows}, direct_quotes=declaration.direct_quotes) is None
    for invalid in ("北线签收表.xlsx", "南线.xlsx", "南线签收表.xlsx额外内容", "南线签收表.xlsx[^b]"):
        assert parse(first.replace("南线签收表.xlsx", invalid)) is None
    assert parse(first.replace("白杨厅", "玉兰厅")) is None
    assert parse(first.replace("」", "")) is None
    assert parse(first.replace("「", "\\「")) is None
    assert parse(first, replace(observed, tool_ref="attachment.read")) is None
    assert parse(first, replace(observed, tool_ref="mcp.call")) is None
    for altered in (replace(rows[0], source_version_ref="other"), replace(rows[0], requires_context=True),
                    replace(rows[0], sheet=None, row=None)):
        assert parse(first, replace(observed, citations=(altered, rows[1]))) is None
    assert rows[0].quote
    also_cell = replace(rows[0], quote=rows[0].quote + "，附注 南线签收表.xlsx")
    actual = parse(first, replace(observed, citations=(also_cell, rows[1])))
    assert isinstance(actual, tuple)
    assert [q.text for q in actual[1].direct_quotes] == ["南线签收表.xlsx", "白杨厅"]


def test_visual_statement_uses_only_the_complete_interpretation_and_never_a_verbatim_quote() -> None:
    """解读可逐项引用，不能伪造引文，续读和失败仍走普通工具流程。"""
    citation = replace(CITATION, quote=None, interpretation="右上角为绿色三角形。")
    result = TaskObservation(tool_ref="attachment.read", status="success", text="", citations=(citation,),
                             data={"visual_attempt": True})
    originals = {citation.citation_id: (citation.source_ref, citation.source_version_ref)}
    from app.application.answers.visual_evidence import visual_readings

    assert not visual_statement_markers((result,), originals)
    assert visual_readings((result,)) == {citation.citation_id: None}
    for changed in (replace(result, status="unavailable"), replace(result, data={}),
                    replace(result, data={"visual_attempt": True, "next_read": {"start": 1}}),
                    replace(result, limitations=("漏页",)), replace(result, citations=(CITATION,))):
        assert not visual_statement_markers((changed,), originals)
    assert not visual_statement_markers((result, result), originals)


def test_complete_ocr_image_uses_block_markers_and_can_request_more_evidence() -> None:
    """完整的单页识别可按位置引用，缺页、无坐标、混合解读或引用错版本均回到工具路径。"""
    loc = {"locator_kind": "attachment", "method": "ocr", "page": 1, "bbox": [7, 9, 40, 25]}
    block = replace(CITATION, quote="上限为 15 人", locator=json.dumps(loc))
    data: dict[str, JsonValue] = {"images": {"total": 1, "read": 1}, "offset": 0, "page": 1}
    result = TaskObservation(tool_ref="attachment.read", status="success", text="", citations=(block,), data=data)
    originals = {block.citation_id: (block.source_ref, block.source_version_ref)}
    markers = visual_statement_markers((result,), originals)
    assert markers == {"[^s1.1]": block.citation_id}
    assert sourced_statements('{"statements":[]}', markers, originals, (result,)) == "needs_evidence"
    accepted = sourced_statements('{"statements":[{"text":"上限为 15 人","source":"[^s1.1]"}]}',
                                  markers, originals, (result,))
    assert isinstance(accepted, tuple) and accepted[1].citation_ids == (block.citation_id,)
    assert not visual_statement_markers((result,), {block.citation_id: (block.source_ref, "other")})
    incomplete: list[dict[str, JsonValue]] = [
        {"offset": 12}, {"images": {"total": 2, "read": 1}}, {"next_read": {"start": 1}}, {"visual_attempt": 1},
    ]
    for update in incomplete:
        assert not visual_statement_markers((replace(result, data={**data, **update}),), originals)
    for invalid in ("{", "null", json.dumps({**loc, "bbox": []}), json.dumps({**loc, "page": 2}),
                    json.dumps({**loc, "bbox": [9, 10, 8, 20]}), json.dumps({**loc, "method": "text"})):
        changed = replace(result, citations=(replace(block, locator=invalid),))
        assert not visual_statement_markers((changed,), originals)


def test_table_selection_keeps_all_authorized_candidates_with_the_same_identifier() -> None:
    """字符重合不应预先移除有相同编号的候选。必须先核对全部所选资料范围。"""
    from app.application.tasks.upload_questions import SelectedKnowledgeSources

    cells = ("东区", "中区", "东区")
    rows = tuple(replace(CITATION, citation_id=f"r{i}", space_ref="s", source_ref=f"f{i}", sheet="表", row=2,
                         quote="ZX-07 " + cell) for i, cell in enumerate(cells))
    scope = SelectedKnowledgeSources("s", tuple(c.source_ref for c in rows))
    result = TaskObservation(tool_ref="knowledge.search", text="", observation_ref="receipt", status="success",
        citations=rows, source_refs=scope.source_refs)
    assert list(scope.original_citations((result,))) == ["r0", "r1", "r2"]
    for refs in (scope.source_refs[:2], (*scope.source_refs, "extra")):
        incomplete = SelectedKnowledgeSources("s", refs)
        assert not incomplete.original_citations((result,))


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["withdraw", "draft", "switch"])
async def test_unscoped_lookup_rebinds_an_unmarked_draft_only_to_current_sources(case: str) -> None:
    """只用当前授权依据修正草稿。工具和结构化回答切换时，拒绝原因保留，旧协议不再指挥修订。"""
    class Search(Tool):
        @property
        def definition(self) -> ToolSpec:
            return knowledge_tool_spec("search")

    space, source, version = new_uuidv7_v1(), new_uuidv7_v1(), new_uuidv7_v1()
    quote = "北馆的服务台位于三层。"

    async def read(_context: TaskToolContext) -> TaskObservation:
        citation = replace(CITATION, quote=quote, source_ref=source, space_ref=space, source_version_ref=version)
        return TaskObservation(tool_ref="knowledge.search", status="success", text=quote, citations=(citation,))

    def revise(request: ModelRequest) -> ScriptResult:
        assert isinstance(request, StructuredModelRequest)
        assert "answer_marker" in str(model_observations(request, "knowledge.search"))
        if case == "withdraw":
            authorization.allowed = False
        return native_assistant_turn(json.dumps({"result": [
            {"subject": "西馆" if case == "switch" else "北馆", "text": quote, "source": "[^s1.1]"},
        ]}, ensure_ascii=False))

    tool = Search(read)
    model = ScriptModel(native_tool_turn(("knowledge.search", {"query": "北馆服务台"})),
                        native_assistant_turn("一个未经核实的草稿。"), revise)
    if case == "switch":
        model.turns.append(native_tool_turn(("task.prepare_answer", {"citation_ids": ["C1"], "quotes_only": True})))
    runner, store, authorization, _, run = await setup_run(model, tool=tool)
    run = run.model_copy(update={
        "goal": "北馆的服务台位于几层？",
        "metadata": {**run.metadata, "space_ref": space, "knowledge_scope": json.loads(source_binding().scope_json)},
    })
    store.runs[run.task_ref] = run
    result = await runner.run(run)
    assert tool.calls == 1 and len(model.requests) == (4 if case == "switch" else 3)
    repair = model.requests[2]
    assert isinstance(repair, StructuredModelRequest) and not repair.tools
    feedback = repair.messages[-1].content_text
    receipt = json.loads(feedback)
    assert receipt["issues"] == [{"code": "prepare_required"}]
    assert "next_action" not in receipt
    assert not any(tool.tool_ref in feedback for tool in model.requests[1].tools)
    assert all(option in repair.response_schema_json for option in ("read_more", "insufficient"))
    if case == "switch":
        retry = model.requests[-1]
        assert "task.prepare_answer" in {tool.tool_ref for tool in retry.tools}
        reasons = [json.loads(m.content_text) for m in retry.messages if m.role is MessageRole.TOOL
                   and m.tool_ref in {"answer_feedback", "task.prepare_answer"}]
        # 连续正文反馈只投影最近一次，审计仍保留两次拒绝。
        assert [r["issues"] for r in reasons] == [[{"code": "source_statement_invalid"}]]
        assert all("next_action" not in r and "draft_ref" not in r for r in reasons)
        audit = [json.loads(step.result_json)["data"]["output_rejection"] for step in store.journal[run.task_ref]
                 if step.kind in {"tool", "validation"} and step.result_json
                 and json.loads(step.result_json).get("status") == "rejected"]
        assert [r["issues"][0]["field"] for r in audit] == ["answer", "result"]
        assert result.state is TaskState.COMPLETED and result.result and quote in result.result.text
        assert [c.source_ref for c in result.result.citations] == [source]
    elif case == "withdraw":
        assert result.state is not TaskState.COMPLETED and result.result is None
    else:
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert "三层" in result.result.text and "草稿" not in result.result.text
        assert [c.source_ref for c in result.result.citations] == [source]
        assert not result.result.direct_quotes


def test_empty_preparation_never_hides_a_binding_or_delivery_condition() -> None:
    """仅确认本身不提供交付事实。附带事实、来源和限制的观察必须保留。"""
    item = TaskObservation(tool_ref="task.prepare_answer", status="success", text="已确认")
    assert empty_answer_confirmation(item)
    for other in (
        replace(item, tool_ref="knowledge.search"), replace(item, status="unavailable"),
        replace(item, source_refs=("ref",)), replace(item, citations=(CITATION,)),
        replace(item, limitations=("仅一页",)), replace(item, required_disclosures=("节选",)),
        replace(item, data={"status": "rejected"}), replace(item, reread_of="origin"),
    ):
        assert not empty_answer_confirmation(other)


@pytest.mark.anyio
@pytest.mark.parametrize("case", [
    "unchanged", "quote", "paraphrase", "alien", "wrong_unit", "edited", "withdraw", "empty_read",
    "invalid_preparation", "redeclared", "redeclared_withdraw", "omitted", "silent",
])
async def test_repeated_quote_correction_requires_a_fresh_supported_statement(case: str) -> None:
    """纠正同一条错误引文时重新绑定原文和写法。异源、篡改或撤权均不能交付。"""
    class Search(Tool):
        @property
        def definition(self) -> ToolSpec:
            return knowledge_tool_spec("search")

    space, source, version = new_uuidv7_v1(), new_uuidv7_v1(), new_uuidv7_v1()
    quote = "北馆展厅的门高为 4 米。"
    paraphrase = "北馆展厅的门高是 4 米。"

    async def read(_context: TaskToolContext) -> TaskObservation:
        citation = replace(CITATION, quote=quote, source_ref=source, space_ref=space, source_version_ref=version)
        return TaskObservation(tool_ref="knowledge.search", status="success", text=quote, citations=(citation,))

    def revise(request: ModelRequest) -> ScriptResult:
        assert not isinstance(request, StructuredModelRequest)
        assert any(t.tool_ref == "task.prepare_answer" for t in request.tools)
        if case in {"withdraw", "redeclared_withdraw"}:
            authorization.allowed = False
        if case in {"omitted", "silent"}:
            args: dict[str, JsonValue] = {"citation_ids": ["C1"]}
            if case == "silent":
                args["direct_quotes"] = []
            else:
                args["limitations"] = ["有部分限制。"]
            return native_tool_turn(("task.prepare_answer", args))
        target = "other" if case == "alien" else "C1"
        if case in {"paraphrase", "wrong_unit"}:
            text = paraphrase if case == "paraphrase" else "北馆展厅的门高是 4 厘米。"
            return task_answer_turns(TaskFinish(answer=text + "[^C1]", citation_ids=("C1",),
                                                limitations=("本次仅转述测量结果。",)))
        selected = paraphrase if case == "edited" else quote
        return task_answer_turns(TaskFinish(answer=f"“{selected}”[^{target}]", citation_ids=(target,),
            direct_quotes=(TaskDirectQuote(citation_id=target, text=selected),)))

    class Read(Tool):
        @property
        def definition(self) -> ToolSpec:
            return knowledge_tool_spec("read")

    async def missing(_context: TaskToolContext) -> TaskObservation:
        return TaskObservation(tool_ref="knowledge.read", status="rejected", text="尚未取得该引用",
                               data={"reason_code": "invalid_tool_arguments", "reason": "document_citation_unknown"})

    tool = Search(read)
    miss = case == "empty_read"
    draft = TaskFinish(answer=paraphrase + "[^C1]", citation_ids=("C1",),
                       direct_quotes=(TaskDirectQuote(citation_id="C1", text=quote),))
    # 空参数错误与再次声明都不是新的取材步骤，脚注仍应指向最初的原文。
    invalid = native_tool_turn(("task.prepare_answer", {
        "citation_ids": ["C1"], "direct_quotes": [], "calculations": [{"calculation_ref": ""}],
    }))
    retry = case in {"redeclared", "redeclared_withdraw"}
    model = ScriptModel(
        *([native_tool_turn(("knowledge.read", {"citation_id": "missing"}))] if miss else []),
        native_tool_turn(("knowledge.search", {"query": "北馆展厅门高"})),
        *([invalid] if case == "invalid_preparation" else []),
        task_answer_turns(draft),
        task_answer_turns(replace(draft, answer="摘录：" + draft.answer)) if retry
        else native_assistant_turn(draft.answer if case == "unchanged" else "原始记录：" + draft.answer),
        revise,
    )
    runner, store, authorization, _, run = await setup_run(model, tool=tool)
    if miss:
        runner.tools = TaskToolBindings((Read(missing), tool))
    run = run.model_copy(update={
        "goal": "北馆展厅的门高是多少米？",
        "metadata": {**run.metadata, "space_ref": space, "knowledge_scope": json.loads(source_binding().scope_json)},
    })
    store.runs[run.task_ref] = run
    result = await runner.run(run)
    assert tool.calls == 1
    if case == "unchanged":
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.result is None and len(model.requests) == 4
        return
    assert len(model.requests) >= 5
    retried = model.requests[4 + int(miss or retry or case == "invalid_preparation")]
    assert any(t.tool_ref == "task.prepare_answer" for t in retried.tools)
    if miss:
        for index in range(3):
            spec = next(t for t in model.requests[index].tools if t.tool_ref == "knowledge.read")
            schema = json.loads(spec.parameters_json)
            assert ("citation_id" in schema["properties"]) == (index == 2)
            assert ("if" in schema) == ("then" in schema) == (index == 2)
    if case in {"quote", "paraphrase", "empty_read", "invalid_preparation", "redeclared"}:
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert [c.source_version_ref for c in result.result.citations] == [version]
        quoted = case != "paraphrase"
        assert [q.text for q in result.result.direct_quotes] == ([quote] if quoted else [])
        assert (quote if quoted else paraphrase) in result.result.text
        assert bool(result.result.limitations) == (case == "paraphrase")
    else:
        assert result.state is not TaskState.COMPLETED or (
            result.result is not None and result.result.limitations and not result.result.citations
        )


@pytest.mark.anyio
@pytest.mark.parametrize("resend", [False, True])
async def test_source_quote_rejection_needs_new_exact_evidence_after_catalog(resend: bool) -> None:
    """目录没有正文。模型合并原文换行的旧引文必须退回，重选时也不能冒用。"""
    class Catalog(Tool):
        @property
        def definition(self) -> ToolSpec:
            return knowledge_tool_spec("catalog")

    class Search(Tool):
        @property
        def definition(self) -> ToolSpec:
            return knowledge_tool_spec("search")

    space, source, version = new_uuidv7_v1(), new_uuidv7_v1(), new_uuidv7_v1()
    document = new_uuidv7_v1()
    line = "北馆展厅的门高为 4 米。"
    raw = "入口记录\n" + line
    joined = raw.replace("\n", "")

    async def catalog(_context: TaskToolContext) -> TaskObservation:
        return TaskObservation(
            tool_ref="knowledge.catalog", status="success", text="找到目录项", source_refs=(source,),
            data={"documents": [{
                "source_ref": source, "source_version_ref": version, "version_label": "三月版",
                "canonical_document_refs": [document], "source_label": "入口记录",
            }]},
        )

    async def read(_context: TaskToolContext) -> TaskObservation:
        item = replace(CITATION, quote=raw, source_ref=source, space_ref=space, source_version_ref=version)
        return TaskObservation(tool_ref="knowledge.search", status="success", text=raw, citations=(item,))

    def revise(request: ModelRequest) -> ScriptResult:
        assert not isinstance(request, StructuredModelRequest)
        assert any(t.tool_ref == "task.prepare_answer" for t in request.tools)
        text = joined if resend else line
        return task_answer_turns(TaskFinish(answer=f"“{text}”[^C1]", citation_ids=("C1",),
                                           direct_quotes=(TaskDirectQuote(citation_id="C1", text=text),)))

    draft = TaskFinish(answer=joined + "[^C1]", citation_ids=("C1",),
                       direct_quotes=(TaskDirectQuote(citation_id="C1", text=joined),))
    model = ScriptModel(
        native_tool_turn(("knowledge.catalog", {"name": "入口记录"})),
        native_tool_turn(("knowledge.search", {"query": "北馆展厅门高"})),
        task_answer_turns(draft)[0], revise,
    )
    search = Search(read)
    runner, store, _, _, run = await setup_run(model, tool=search)
    runner.tools = TaskToolBindings((Catalog(catalog), search))
    run = run.model_copy(update={
        "goal": "请摘录北馆展厅的门高。",
        "metadata": {**run.metadata, "space_ref": space, "knowledge_scope": json.loads(source_binding().scope_json)},
    })
    store.runs[run.task_ref] = run
    result = await runner.run(run)
    request = model.requests[1]
    visible = next(m.content_text for m in request.messages if m.tool_ref == "knowledge.catalog")
    assert version not in visible and document not in visible and "三月版" in visible and source in visible
    lookup = [tool for tool in request.tools if tool.tool_ref in {"knowledge.search", "knowledge.catalog"}]
    assert len(lookup) == 2
    for tool in lookup:
        choices = json.loads(tool.parameters_json)["properties"]["source_refs"]["items"]
        assert choices["enum"] == [source]
    assert any(t.tool_ref == "task.prepare_answer" for t in model.requests[3].tools)
    if resend:
        assert result.state is not TaskState.COMPLETED or (
            result.result is not None and result.result.limitations and not result.result.citations
        )
    else:
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert [q.text for q in result.result.direct_quotes] == [line]
        assert [c.source_version_ref for c in result.result.citations] == [version]
