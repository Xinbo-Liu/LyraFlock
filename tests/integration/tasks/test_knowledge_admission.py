"""消息和任务的默认空间、显式缩小、关闭检索及重传在真实 PostgreSQL 中冻结。"""

import json
import time
from datetime import UTC, datetime

import pytest
from pydantic import JsonValue

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeCallerDeadlineV1, KnowledgeScopeV1
from agent_contracts.knowledge.ports import KnowledgeQueryPort
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_request import KnowledgeQueryRequest
from agent_contracts.knowledge.query_result import KnowledgeQueryEnvelopeV1, KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeReauthorizationResultV1,
)
from agent_contracts.knowledge.selection import KnowledgeScopeResolutionV1, KnowledgeSpaceResolutionV1
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_contracts.runtime.tool_catalog import ToolOperation, define_tool
from agent_contracts.tasks.models import TaskObservation
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.conversation.service import ConversationService
from app.application.tasks.authorization import task_owner
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.domain.message_knowledge import MessageKnowledgeMode
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.conversation import AnswerTaskInteraction, ConversationMessageCreate, TaskQuestionAnswerInput
from app.schemas.message_knowledge import ConversationMessageKnowledge
from app.schemas.tasks import TaskCreate
from app.schemas.window import ConversationCreateRequest
from tests.integration.tasks.message_projection_support import Authorization, context
from tests.integration.tasks.support import AnswerModel

pytestmark = pytest.mark.anyio
_SPACE = "01940000-0000-7000-8000-000000000001"
_OTHER = "01940000-0000-7000-8000-000000000002"
_SOURCE = "01940000-0000-7000-8000-000000000003"


class Query(KnowledgeQueryPort):
    """固定空间目录替身，不提供内容查询、ACL 或版本授权能力。"""

    def __init__(self) -> None:
        self.default = _SPACE
        self.calls = 0
        self.unavailable = False

    async def resolve_default_scope(
        self,
        *,
        organization_context_ref: str,
        deadline: KnowledgeCallerDeadlineV1,
        preferred_scope: KnowledgeScopeV1 | None = None,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> KnowledgeSpaceResolutionV1:
        self.calls += 1
        if self.unavailable:
            return KnowledgeSpaceResolutionV1(None, None, KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE)
        scope = preferred_scope or KnowledgeScopeV1(
            KnowledgeAudienceKind.ORGANIZATION_PRIVATE, organization_context_ref,
            use_context="general_assistance",
        )
        return KnowledgeSpaceResolutionV1(scope, self.default)

    async def resolve_message_scope(
        self,
        *,
        space_ref: str,
        organization_context_ref: str,
        deadline: KnowledgeCallerDeadlineV1,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> KnowledgeScopeResolutionV1:
        self.calls += 1
        return KnowledgeScopeResolutionV1(
            KnowledgeScopeV1(
                KnowledgeAudienceKind.ORGANIZATION_PRIVATE, organization_context_ref, use_context="general_assistance"
            )
        )

    async def query(self, request: KnowledgeQueryRequest) -> KnowledgeQueryEnvelopeV1:
        raise AssertionError("knowledge admission fixture must not execute a content query")

    async def reauthorize(
        self,
        request: FinalizationReauthorizationRequestV1
        | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
    ) -> KnowledgeReauthorizationResultV1:
        raise AssertionError("knowledge admission fixture must not reauthorize content")


class Probe:
    """只记录执行边界收到的范围，未配置资料时即使模型伪造调用也不能进入。"""

    definition = define_tool(
        tool_ref="scope.inspect",
        description="核对当前任务范围。",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        owner=__name__,
        category="knowledge",
        operations=(
            ToolOperation(
                "execute", effect="external_read", authorization="knowledge", recovery="safe_retry", delegatable=True
            ),
        ),
    )

    def __init__(self) -> None:
        self.contexts: list[TaskToolContext] = []

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        self.contexts.append(context)
        return TaskObservation(tool_ref=self.definition.tool_ref, status="success", text="当前受理范围已核对。")


class Model(AnswerModel):
    """伪造未开放工具与正常调用共用同一持久原生执行路径。"""

    def __init__(self, *, ask: bool = False) -> None:
        super().__init__()
        self.requests: list[ModelRequest] = []
        self.ask, self.asked = (ask, False)

    def validate_request(self, request: ModelRequest) -> None:
        pass

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        self.requests.append(request)
        if not request.tools:
            return await self.generate_answer(request)
        if any(message.role is MessageRole.TOOL and message.tool_ref == "scope.inspect"
               for message in request.messages):
            if self.ask and (not self.asked):
                self.asked = True
                call = ToolCall(
                    call_ref=f"ask_{len(self.requests)}",
                    tool_ref="task.ask_user",
                    arguments_json='{"question":"是否按原资料继续？"}',
                )
            else:
                return await self.answer_turn(request, "范围验证结束。", call_ref=f"finish_{len(self.requests)}")
        else:
            call = ToolCall(call_ref=f"scope_{len(self.requests)}", tool_ref="scope.inspect", arguments_json="{}")
        return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)))


@pytest.mark.parametrize("entry", ["message", "task", "answer"])
async def test_both_admissions_freeze_scope_and_disabled_tool_cannot_execute(
    entry: str, factory: PostgresDatabase, subtests: pytest.Subtests
) -> None:
    """四种资料选择分别创建会话，重传和追问均沿用首次受理的范围。"""
    for mode, selection in (
        ("default", None),
        ("auto", ConversationMessageKnowledge()),
        ("selected", ConversationMessageKnowledge(space_ref=_SPACE, source_refs=[_SOURCE])),
        ("disabled", ConversationMessageKnowledge(mode=MessageKnowledgeMode.DISABLED)),
    ):
        with subtests.test(mode=mode):
            await _check_admission(factory, entry, mode, selection)


async def _check_admission(
    factory: PostgresDatabase, entry: str, mode: str, selection: ConversationMessageKnowledge | None,
) -> None:
    """用独立请求键核对持久范围、模型可见工具及重传回执。"""
    query, model, probe, authorization = (Query(), Model(ask=entry == "answer"), Probe(), Authorization())

    def clock() -> tuple[datetime, int]:
        return (datetime.now(UTC), time.monotonic_ns())

    runtime = KnowledgeConversationRuntime(
        query, None, clock, lambda: _SPACE, lambda _item: None, use_policy=GENERAL_KNOWLEDGE_POLICY_V1
    )
    store = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
    task_store = PostgresTaskStore(factory, message_writer=store.commit_task_message)
    runner = TaskRunner(task_store, model, TaskToolBindings((probe,)), authorization)
    tasks = TaskService(task_store, runner, authorization)
    service = ConversationService(
        store, UuidReferenceFactory(), knowledge_runtime=runtime, task_service=tasks, task_authorization=authorization
    )
    trusted = context()
    created = await service.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
    request_key = f"request_admission_{mode}"
    try:
        if entry in {"message", "answer"}:
            request = ConversationMessageCreate(
                message_text="核对资料范围。", idempotency_key_ref=request_key, knowledge=selection
            )
            original_message = await service.send_message(
                created.conversation_id,
                request,
                trusted.trace_id,
                trusted_context=trusted,
                execution_ref="execution_admission",
            )
        else:
            task_request = TaskCreate(
                conversation_id=created.conversation_id,
                request_key=request_key,
                goal="核对资料范围。",
                knowledge=selection,
            )
            original_task = await service.tasks.create(trusted, task_request)
        runs = await tasks.list(task_owner(trusted), conversation_id=created.conversation_id)
        assert len(runs) == 1
        run = await tasks.wait(task_owner(trusted), runs[0].task_ref, timeout_seconds=5)
        query.default = _OTHER
        if entry == "answer":
            query.unavailable = True
            question_step_ref = run.question_step_ref
            assert question_step_ref is not None
            answer_request = ConversationMessageCreate(
                idempotency_key_ref=f"request_answer_{mode}",
                interaction=AnswerTaskInteraction(
                    answer=TaskQuestionAnswerInput(text="继续。"),
                    kind="answer_task",
                    task_ref=run.task_ref,
                    expected_revision=run.revision,
                    round_number=run.round.number,
                    question_step_ref=question_step_ref,
                ),
            )
            original_message = await service.send_message(
                created.conversation_id,
                answer_request,
                trusted.trace_id,
                trusted_context=trusted,
                execution_ref="execution_admission",
            )
            run = await tasks.get(task_owner(trusted), run.task_ref)
            replay_message = await service.send_message(
                created.conversation_id,
                answer_request,
                trusted.trace_id,
                trusted_context=trusted,
                execution_ref="execution_admission",
            )
            assert replay_message == original_message
            # 重传只返回原受理回执；显式等待新轮后，再核对范围与模型结果。
            run = await tasks.wait(task_owner(trusted), run.task_ref, timeout_seconds=5)
        elif entry == "message":
            replay_message = await service.send_message(
                created.conversation_id,
                request,
                trusted.trace_id,
                trusted_context=trusted,
                execution_ref="execution_admission",
            )
            assert replay_message == original_message
        else:
            replay_task = await service.tasks.create(trusted, task_request)
            assert replay_task.task_ref == original_task.task_ref
        assert query.calls == (0 if mode == "disabled" else 1)
        assert run.source_scope == ((_SOURCE,) if mode == "selected" else ())
        assert run.metadata.get("space_ref") == (None if mode == "disabled" else _SPACE)
        assert len(probe.contexts) == (0 if mode == "disabled" else 2 if entry == "answer" else 1)
        assert all(item.space_ref == _SPACE for item in probe.contexts)
        initial = model.requests[0]
        assert any(tool.tool_ref == "scope.inspect" for tool in initial.tools) is (mode != "disabled")
        assert len(model.requests) == (5 if entry == "answer" else 2)
        assert run.result is not None and run.result.text == "范围验证结束。"
        if mode == "disabled":
            feedback = next(
                message.content_text for message in model.requests[-1].messages
                if message.role is MessageRole.TOOL and message.tool_ref == "scope.inspect"
            )
            steps = await task_store.steps(run.owner, run.task_ref, expected_revision=run.revision)
            rejected, = (json.loads(step.result_json) for step in steps
                         if step.round_number == run.round.number and step.kind == "tool" and step.result_json
                         and json.loads(step.input_json)["tool_ref"] == "scope.inspect")
            assert rejected["status"] == "rejected" and feedback and feedback == rejected["text"]
    finally:
        await tasks.aclose()
