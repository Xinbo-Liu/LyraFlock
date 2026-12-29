"""具名文件目录沿真实任务执行、PostgreSQL 保存和结果读取保持原文件授权边界。"""

import json
from dataclasses import replace

import pytest
from pydantic import TypeAdapter

from agent_contracts.knowledge.documents import DocumentSourceChoice
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_contracts.tasks.models import TaskObservation
from agent_contracts.tasks.sources import CatalogSourceBinding
from app.application.tasks.authorization import (
    TaskExecutionAuthorization,
    TaskKnowledgeAuthorization,
    restore_task_identity,
)
from app.application.tasks.errors import TaskAuthorizationDenied, TaskDependencyUnavailable
from app.application.tasks.knowledge_adapter import KnowledgeTaskAdapter
from app.application.tasks.models import TaskState
from app.application.tasks.observation_projection import ModelObservation
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.composition.knowledge_tools import build_knowledge_task_tool
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_store.store import PostgresTaskStore
from tests.integration.tasks.support import AnswerModel
from tests.unit.knowledge_base.agent_tools.reading_support import _MixedCatalogWorld, _NamedReadingWorld, _setup
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _NOW, _ref
from tests.unit.tasks.identity_support import WorkbenchTaskAuthority

_OBSERVATION = TypeAdapter(TaskObservation)
_MODEL_OBSERVATION = TypeAdapter(ModelObservation)


class _CatalogModel(AnswerModel):
    """只按实际目录工具结果作答，不生成权限或模拟授权结论。"""

    def __init__(self, *, mixed: bool = False) -> None:
        """选择是否核对同名未解析来源在观察中仍可展示。"""
        super().__init__()
        self.mixed = mixed
        self.requests: list[ModelRequest] = []

    def validate_request(self, request: ModelRequest) -> None:
        """ModelRequest 已检查工具调用和返回之间的原生批次身份。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """先定位具名原文件，再只消费本轮采用的目录返回。"""
        self.requests.append(request)
        if not request.tools:
            return await self.generate_answer(request)
        reply = next(
            (
                message.content_text
                for message in request.messages
                if message.role is MessageRole.TOOL and message.tool_call_ref == "catalog"
            ),
            None,
        )
        if reply is None:
            call = ToolCall(
                call_ref="catalog",
                tool_ref="knowledge.catalog",
                arguments_json=json.dumps({"name": "Première.docx"}, ensure_ascii=False),
            )
            return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)))
        observed = _MODEL_OBSERVATION.validate_json(reply)
        assert observed.status == "success" and "source_bindings" not in json.loads(reply)
        documents = observed.data["documents"]
        assert isinstance(documents, list)
        assert all(
            isinstance(document, dict)
            and "material_refs" not in document
            and "access_revision" not in document
            and "knowledge_version_ref" not in document
            and "source_version_ref" not in document
            and "canonical_document_refs" not in document
            and "readable" not in document
            and "published" not in document
            for document in documents
        )
        assert all(_ref(i) not in reply for i in (2, 101, 103, 121, 1000, 1001))
        assert {item["source_ref"] for item in documents if isinstance(item, dict)} == (
            {_ref(100), _ref(120)} if self.mixed else {_ref(100)}
        )
        if self.mixed:
            assert len(documents) == 2
            unparsed = next(item for item in documents if isinstance(item, dict) and item["source_ref"] == _ref(120))
            assert unparsed["content_status"] == "not_published"
        else:
            assert len(documents) == 1
        call = ToolCall(
            call_ref="finish",
            tool_ref="task.prepare_answer",
            arguments_json=json.dumps(self.declare_answer(request, "已定位 Première.docx。"), ensure_ascii=False),
        )
        return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)))


@pytest.mark.parametrize(
    ("mixed", "change"),
    [(mixed, change) for mixed in (False, True) for change in ("permission", "version", "removed", "source")]
    + [(False, "publication")],
)
async def test_named_catalog_survives_other_file_denial_and_rechecks_persisted_identity(
    change: str, mixed: bool, monkeypatch: pytest.MonkeyPatch, factory: PostgresDatabase
) -> None:
    """同源无权文件不能阻断合法文件；重开任务读端后仍重核原件、来源、版本和权限。"""

    async def scenario() -> None:
        world = _MixedCatalogWorld() if mixed else _NamedReadingWorld()
        if not mixed:
            world.deny_document(_ref(900))
        _read, context, runtime = _setup(world)
        if mixed:
            context = replace(context, source_scope=(_ref(100), _ref(120)))
        database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
        store = PostgresTaskStore(database.database, clock=lambda: _NOW)
        trusted = restore_task_identity(context.owner, context.origin.authorization_input())
        assert runtime.authenticator is not None
        authorization = TaskKnowledgeAuthorization(
            runtime, task_store=store,
            workbench_execution_identity=WorkbenchTaskAuthority(trusted, runtime.authenticator),
        )
        authorization.bind(trusted)
        knowledge_tool = build_knowledge_task_tool("catalog", runtime, authorization)
        assert isinstance(knowledge_tool, KnowledgeTaskAdapter)
        tools = TaskToolBindings((knowledge_tool,))
        runner = TaskRunner(
            store, _CatalogModel(mixed=mixed), tools, TaskExecutionAuthorization(authorization), clock=lambda: _NOW
        )
        service = TaskService(store, runner, authorization, clock=lambda: _NOW, round_admission=authorization)
        reopened: TaskService | None = None
        try:
            metadata = context.origin.authorization_input()
            metadata.update(knowledge_scope=context.knowledge_scope, space_ref=context.space_ref)
            run = await service.submit(
                context.owner,
                request_key="named_catalog",
                goal="定位 Première.docx。",
                metadata=metadata,
                source_scope=context.source_scope if mixed else (),
            )
            completed = await service.wait(run.owner, run.task_ref)
            assert completed.state is TaskState.COMPLETED and completed.result is not None
            assert completed.result.text == "已定位 Première.docx。"
            assert completed.round.tool_calls == 2 and completed.round.model_calls == 3
            steps = await store.steps(run.owner, run.task_ref)
            saved_tool = next(step for step in steps if step.kind == "tool")
            assert saved_tool.result_json is not None
            saved = _OBSERVATION.validate_json(saved_tool.result_json)
            if mixed:
                assert len(saved.source_bindings) == 2
                original, metadata_binding = saved.source_bindings
                assert isinstance(original, CatalogSourceBinding)
                assert isinstance(metadata_binding, CatalogSourceBinding)
                assert original.source_versions == ((_ref(100), _ref(101)),)
                assert original.documents == ((_ref(100), _ref(101), _ref(103)),)
                assert original.material_refs == (_ref(1000), _ref(1001)) and original.access_revision == 1
                assert original.knowledge_version_ref == _ref(2)
                assert metadata_binding.source_versions == ((_ref(120), _ref(121)),)
                assert metadata_binding.documents == ()
                assert metadata_binding.material_refs == () and metadata_binding.access_revision == 1
                assert metadata_binding.knowledge_version_ref == _ref(2)
            else:
                (original,) = saved.source_bindings
                assert isinstance(original, CatalogSourceBinding)
                assert original.source_versions == ((_ref(100), _ref(101)),)
                assert original.documents == ((_ref(100), _ref(101), _ref(103)),)
                assert original.material_refs == (_ref(1000), _ref(1001)) and original.access_revision == 1
                assert original.knowledge_version_ref == _ref(2)
            await service.aclose()
            fresh_authorization = TaskKnowledgeAuthorization(runtime, task_store=store)
            fresh_authorization.bind(trusted)
            fresh_runner = TaskRunner(
                store,
                _CatalogModel(mixed=mixed),
                tools,
                TaskExecutionAuthorization(fresh_authorization),
                clock=lambda: _NOW,
            )
            reopened = TaskService(store, fresh_runner, fresh_authorization, clock=lambda: _NOW)
            restored = await reopened.get(run.owner, run.task_ref)
            assert restored.result == completed.result
            if change == "publication":
                original_candidates = world.document_candidates

                async def candidates(
                    *,
                    source_version_refs: tuple[str, ...] = (),
                    name: str | None = None,
                    source_refs: tuple[str, ...] = (),
                    **kwargs: object,
                ) -> tuple[DocumentSourceChoice, ...]:
                    """发布只替换默认目录；原版本保留并继续使用其真实材料权限。"""
                    choices = await original_candidates(name=name, source_refs=source_refs, **kwargs)
                    return tuple(
                        item
                        if item.source_version_ref in source_version_refs
                        else replace(item, source_version_ref=_ref(999))
                        for item in choices
                    )

                monkeypatch.setattr(world, "document_candidates", candidates)
                assert (await reopened.get(run.owner, run.task_ref)).result == completed.result
                world.deny_document(_ref(103))
            if change == "permission":
                world.deny_document(_ref(103))
            elif change == "version":
                world.candidate_version_ref = _ref(999)
            elif change == "removed":
                world.candidate_document_refs = (_ref(902), _ref(900))
            elif change == "source":
                world.candidate_source_refs = (_ref(110), _ref(100))
            if change in {"version", "removed", "source"}:
                with pytest.raises(TaskDependencyUnavailable) as failure:
                    await reopened.get(run.owner, run.task_ref)
                assert failure.value.reason_code == (
                    "knowledge_integrity_failed" if change == "version" else "knowledge_read_unavailable"
                )
                assert failure.value.retryable is (change != "version")
            else:
                with pytest.raises(TaskAuthorizationDenied):
                    await reopened.get(run.owner, run.task_ref)
            assert not {"material-page", "body", "active-header"}.intersection(world.calls)
        finally:
            if reopened is not None:
                await reopened.aclose()
            await service.aclose()

    await scenario()


pytestmark = pytest.mark.anyio
