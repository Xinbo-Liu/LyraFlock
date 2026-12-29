"""公开结果读取在正文加载前核归属、原轮操作上限和当前权限，停用插件不参与历史读取。"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request, Response
from httpx2 import ASGITransport, AsyncClient
from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import PluginToolContribution
from agent_contracts.release_identity import APPLICATION_VERSION
from agent_contracts.runtime.model_configuration import TaskModelBinding, initial_model_generations
from agent_contracts.tasks.models import ResultPayload, TaskAskUser, TaskFinish, TaskObservation, TaskQuestionOption
from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.auth.catalog import AuthorizationCatalogState
from app.application.plugins.snapshots import RoundPluginCatalog
from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_identity_reference, task_owner
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskConflict,
    TaskContinuationNotAdmitted,
    TaskNotFound,
)
from app.application.tasks.models import TaskOwner, TaskRun, TaskState, TaskStep
from app.application.tasks.ports import TaskReadGuard
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tool_results import ResultPageTooLarge, ToolResultLocation
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.user import TaskUserUseCases
from app.http.middleware import HttpLifecycleFastAPI
from app.http.request_state import get_or_create_request_trace_id
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction
from app.infrastructure.task_store import store as task_store_module
from app.infrastructure.task_store.rows import round_payload
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.context import TrustedContext
from app.schemas.tasks import ToolResultPage, ToolResultRead
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountService, AccountSession, AccountStore
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.security import register_account_routes
from business_workbench.tasks import register_task_routes
from tests.general_plugin_support import records_context as _trusted_context
from tests.general_plugin_support import sample_tool_spec
from tests.integration.tasks.support import _run
from tests.unit.tasks.support import (
    Authorization,
    Clock,
    MemoryStore,
    ScriptModel,
    _UnusedTaskConversationAccess,
    source_binding,
    task_answer_turns,
    task_ask_user_turn,
)


class ResultStore(MemoryStore):
    """把定位元数据和正文读取分开计数，以证明拒绝发生在正文加载之前。"""

    def __init__(self, run: TaskRun, location: ToolResultLocation, payload: ResultPayload) -> None:
        super().__init__()
        self.run, self.location, self.payload = run, location, payload
        self.reads, self.adopted, self.visible = 0, True, True

    async def find_tool_result(self, owner: TaskOwner, conversation_id: str, result_ref: str) -> ToolResultLocation:
        if (not self.adopted or not self.visible or owner != self.run.owner or conversation_id != "conversation_one"
                or result_ref != self.payload.result_ref):
            raise TaskNotFound("tool_result_not_found")
        return self.location

    async def inspect_sources(
        self, owner: TaskOwner, task_ref: str, *, through_round: int | None = None,
    ) -> tuple[TaskRun, tuple[TaskSourceBinding, ...]]:
        return self.run, ()

    async def tool_result_authorized(self, guard: TaskReadGuard, step_ref: str) -> TaskStep:
        if not self.visible:
            raise TaskNotFound("conversation_deleted")
        self.reads += 1
        result = TaskObservation(tool_ref="records.lookup", status="success", text="已完成",
                                 observation_ref=step_ref, result_payload=self.payload)
        return TaskStep(task_ref=self.run.task_ref, round_number=1, sequence=1, step_ref=step_ref, kind="tool",
            state="completed", created_at=self.run.created_at, updated_at=self.run.updated_at,
            input_json="{}", result_json=TypeAdapter(TaskObservation).dump_json(result).decode())


def fixture() -> tuple[TrustedContext, ResultStore, TaskUserUseCases]:
    context = _trusted_context()
    spec = sample_tool_spec()
    contribution = PluginToolContribution(plugin_id="records", spec=spec,
        result_contract_ref="records.result.v1",
        result_schema_json=dumps_canonical_json({"type": "object"}), binding_identity="fixture_target")
    run = _run(owner=task_owner(context)).model_copy(update={"source_scope": (),
        "metadata": {"identity_ref": task_identity_reference(context), "conversation_id": "conversation_one",
                     "trace_id": "trace_test"}})
    run = run.model_copy(update={"round": run.round.model_copy(update={
        "tool_catalog_json": RoundPluginCatalog((spec,), (contribution,)).encode()})})
    payload = ResultPayload(result_ref="result_one", contract_ref="records.result.v1", operation_id="read",
                            value={"records": [{"amount": index} for index in range(7)]})
    location = ToolResultLocation(task_ref=run.task_ref, step_ref="step_one", round=run.round,
                                  tool_ref="records.lookup", operation_id="read")
    store = ResultStore(run, location, payload)
    authorization = Authorization()
    runner = TaskRunner(store, ScriptModel(), TaskToolBindings(()), authorization)
    service = TaskService(store, runner, authorization)
    use_cases = TaskUserUseCases(service, TaskKnowledgeAuthorization(None), _UnusedTaskConversationAccess())
    return context, store, use_cases


@pytest.mark.parametrize(("matches", "corruption"), [
    (0, None), (1, None), (2, None), (1, "missing_limits"), (1, "duplicate_keys"), (1, "duplicate_catalog"),
])
def test_historical_result_reads_beyond_preview_without_plugin_runtime(
    matches: int, corruption: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """历史定位与授权不编译原 Schema；唯一已采用步骤才能读取正文，格式和合同保持原值。"""
    context, store, cases = fixture()
    if matches == 1 and corruption is None:
        original = store.location.round.tool_catalog_json
        assert original is not None
        catalog = json.loads(original)
        for item in (catalog["tools"][0], catalog["plugins"][0]["spec"]):
            schema = json.loads(item["parameters_json"])
            schema["properties"]["historical_value"] = {"type": "string", "pattern": "^(a+)+$"}
            item["parameters_json"] = dumps_canonical_json(schema)
        catalog["plugins"][0]["result_schema_json"] = dumps_canonical_json({
            "type": "object", "properties": {"structuredContent": {"pattern": "^(a+)+$"}}})
        original = dumps_canonical_json(catalog)
        round_ = store.location.round.model_copy(update={"tool_catalog_json": original})
        store.run = store.run.model_copy(update={"round": round_})
        store.location = replace(store.location, round=round_)
        monkeypatch.setattr("app.application.tools.catalog._parameter_validator",
                            lambda _document: pytest.fail("历史结果读取不能编译参数 Schema"))
    rows = [{"task_ref": store.run.task_ref, "step_ref": f"step_{index}",
             "round_json": round_payload(store.location.round), "tool_ref": store.location.tool_ref,
             "operation_id": store.location.operation_id} for index in range(matches)]
    if corruption == "missing_limits":
        document = store.location.round.model_dump(mode="json")
        document.pop("limits")
        rows[0]["round_json"] = dumps_canonical_json(document)
    elif corruption == "duplicate_keys":
        rows[0]["round_json"] = rows[0]["round_json"][:-1] + ',"model_calls":1}'
    elif corruption == "duplicate_catalog":
        document = store.location.round.model_dump(mode="json")
        catalog = store.location.round.tool_catalog_json
        assert catalog is not None
        document["tool_catalog_json"] = catalog[:-1] + ',"schema_version":1}'
        rows[0]["round_json"] = dumps_canonical_json(document)
    connection = AsyncMock(spec=PostgresTransaction)
    connection.fetch_all.return_value = rows
    connection.fetch_one.return_value = rows[0] if rows else None

    @asynccontextmanager
    async def transaction(*, read_only: bool = False) -> AsyncIterator[PostgresTransaction]:
        assert read_only
        yield cast(PostgresTransaction, connection)

    backend = PostgresTaskStore(cast(PostgresDatabase, SimpleNamespace(transaction=transaction)))
    monkeypatch.setattr(store, "find_tool_result", backend.find_tool_result)
    if corruption is not None:
        reason = (
            "task_round_snapshot_incomplete" if corruption == "missing_limits" else
            "round_tool_catalog_invalid" if corruption == "duplicate_catalog" else "task_snapshot_invalid"
        )
        with pytest.raises(RuntimeError, match=reason):
            asyncio.run(cases.read_tool_result(context, "conversation_one", "result_one", ToolResultRead()))
        assert store.reads == 0
        return
    if matches != 1:
        with pytest.raises(TaskNotFound, match="tool_result_not_found"):
            asyncio.run(cases.read_tool_result(context, "conversation_one", "result_one", ToolResultRead()))
        assert store.reads == 0
        return
    store.payload = replace(store.payload, value={"records": [0] * 5 + [
        {"z": 9007199254740993, "a": 1.0, "flag": False, "empty": None}, {"huge": 10 ** 400},
    ]})
    page = asyncio.run(cases.read_tool_result(context, "conversation_one", "result_one",
        ToolResultRead(data_path=["records"], start=5, limit=2)))
    assert page.value_json == ('[{"z":9007199254740993,"a":1.0,"flag":false,"empty":null},'
                               '{"huge":1' + '0' * 400 + '}]')
    assert ToolResultPage.model_validate_json(page.model_dump_json()) == page
    assert page.total == 7 and not page.has_more and store.reads == 1
    assert store.location.round.tool_catalog_json == original


@pytest.mark.parametrize(("reader", "corruption"), [
    ("bindings", "duplicate"), ("bindings", "round_mismatch"), ("citations", "duplicate"),
    ("bindings", "missing_result"), ("bindings", "null_result"), ("bindings", "missing_error"),
    ("bindings", "duplicate_step"), ("bindings", "duplicate_result"), ("bindings", "pending"),
    ("bindings", "unknown"), ("bindings", "error"), ("bindings", "revoked"),
    ("bindings", "premature_result"), ("citations", "null_result"),
])
def test_persisted_source_projection_rejects_ambiguous_or_mismatched_identity(
    reader: str, corruption: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只替换已授权 guard 和 SQL 投影行，真实来源读取与正式错误边界保留原身份。"""
    run = _run()
    binding = source_binding("original_source")
    document = TypeAdapter(TaskSourceBinding).dump_json(binding).decode()
    row: dict[str, object] = {
        "step_ref": "step_one", "round_number": 1, "recorded_round": 1, "bindings": f"[{document}]",
        "kind": "tool", "state": "completed", "result_type": "string", "error_type": "null",
        "error_code": None, "step_valid": True, "result_valid": True,
    }
    connection = AsyncMock(spec=PostgresTransaction)
    connection.fetch_all.return_value = [row]

    @asynccontextmanager
    async def transaction(*, read_only: bool = False) -> AsyncIterator[PostgresTransaction]:
        assert read_only
        yield cast(PostgresTransaction, connection)

    backend = PostgresTaskStore(cast(PostgresDatabase, SimpleNamespace(transaction=transaction)))
    guard = TaskReadGuard.capture(run, ())
    monkeypatch.setattr(task_store_module, "_verify_read_guard", AsyncMock(return_value=run))

    async def read() -> object:
        if reader == "bindings":
            return await task_store_module._bindings(connection, run.owner, run.task_ref)
        return await backend.citation_bindings_authorized(guard, ("step_one",))

    assert asyncio.run(read()) == ((binding,) if reader == "bindings" else {"step_one": (binding,)})
    if corruption == "duplicate":
        changed = document[:-1] + ',"source_versions":[["private-altered-source","version1"]]}'
        row["bindings"] = f"[{changed}]"
    elif corruption == "round_mismatch":
        row["recorded_round"] = 2
    elif corruption in {"duplicate_step", "duplicate_result"}:
        row["step_valid" if corruption == "duplicate_step" else "result_valid"] = False
    elif corruption == "missing_error":
        row["error_type"] = None
    elif corruption == "premature_result":
        row["state"] = "dispatched"
    else:
        row.update(bindings=None, result_type=None if corruption == "missing_result" else "null", result_valid=None)
        if corruption in {"pending", "unknown", "error", "revoked"}:
            row["state"] = {"pending": "dispatched", "unknown": "unknown"}.get(corruption, "completed")
            if corruption != "pending":
                row.update(error_type="string", error_code="revoked" if corruption == "revoked" else "result_unknown")
            assert asyncio.run(read()) == (() if reader == "bindings" else {})
            return
    with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
        asyncio.run(read())
    connection.execute.assert_not_awaited()


@pytest.mark.parametrize("denied", [
    "current_tool", "current_scope", "original_tool", "original_scope", "no_catalog", "missing_catalog_tool",
])
def test_permissions_and_original_round_are_checked_before_body(denied: str) -> None:
    context, store, cases = fixture()
    if denied == "current_tool":
        context = context.model_copy(update={"visible_tool_refs": ()})
    if denied == "current_scope":
        context = context.model_copy(update={"effective_scope": context.effective_scope.model_copy(
            update={"scope_refs": ["ai.conversations.read"]})})
    if denied in {"original_tool", "original_scope"}:
        metadata = dict(store.run.metadata)
        original_identity = metadata["identity_ref"]
        assert isinstance(original_identity, dict)
        identity = dict(original_identity)
        identity["tool_refs" if denied == "original_tool" else "scope_refs"] = []
        store.run = store.run.model_copy(update={"metadata": {**metadata, "identity_ref": identity}})
    if denied == "no_catalog":
        store.location = replace(store.location,
            round=store.location.round.model_copy(update={"tool_catalog_json": None}))
    if denied == "missing_catalog_tool":
        store.location = replace(store.location, round=store.location.round.model_copy(update={
            "tool_catalog_json": RoundPluginCatalog((), ()).encode(),
        }))
    with pytest.raises(TaskAuthorizationDenied):
        asyncio.run(cases.read_tool_result(context, "conversation_one", "result_one", ToolResultRead()))
    assert store.reads == 0


def test_progress_cannot_replace_or_remove_the_admitted_result_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实进度入口保留受理模型快照与原轮合同；数据库只替换事务和已读取的当前记录。"""
    async def scenario() -> None:
        _, store, _ = fixture()
        generation = initial_model_generations()[2]
        binding = TaskModelBinding("test-model", "test_provider", "original_config", "test_resource",
            generation.timeout_seconds, generation.temperature, 1, generation)
        current = store.run.model_copy(update={"state": TaskState.RUNNING, "claim_ref": "claim_one",
            "lease_expires_at": store.run.round.deadline_at, "model_binding": binding})
        connection = AsyncMock(spec=PostgresTransaction)
        connection.fetch_one.return_value = None
        connection.execute.return_value = 1

        @asynccontextmanager
        async def transaction(*, read_only: bool = False) -> AsyncIterator[PostgresTransaction]:
            assert not read_only
            yield cast(PostgresTransaction, connection)

        backend = PostgresTaskStore(cast(PostgresDatabase, SimpleNamespace(transaction=transaction)),
                                    clock=lambda: current.updated_at)
        monkeypatch.setattr("app.infrastructure.task_store.store._get", AsyncMock(return_value=current))
        progress = current.model_copy(update={"updated_at": current.updated_at + timedelta(seconds=1),
            "round": current.round.model_copy(update={"model_calls": current.round.model_calls + 1})})
        replacement = TaskToolBindings(()).capture({})
        assert replacement != current.round.tool_catalog_json
        for catalog in (replacement, None):
            changed = progress.model_copy(update={"round": progress.round.model_copy(
                update={"tool_catalog_json": catalog})})
            with pytest.raises(TaskConflict, match="task_round_immutable"):
                await backend.save(changed, expected_revision=current.revision, claim_ref=current.claim_ref)
        replacement_binding = replace(binding, model_config_ref="replacement_config", temperature=0.5,
                                      generation=replace(generation, temperature=0.5))
        for model_binding in (replacement_binding, None):
            changed = progress.model_copy(update={"model_binding": model_binding})
            with pytest.raises(TaskConflict, match="task_admission_immutable"):
                await backend.save(changed, expected_revision=current.revision, claim_ref=current.claim_ref)
        connection.execute.assert_not_awaited()
        saved = await backend.save(progress, expected_revision=current.revision, claim_ref=current.claim_ref)
        assert saved.model_binding == binding
        assert saved.round.tool_catalog_json == current.round.tool_catalog_json
        assert saved.round.model_calls == current.round.model_calls + 1
        assert saved.revision == current.revision + 1

    asyncio.run(scenario())


def test_progress_persisted_binding_failure_is_not_a_request_error() -> None:
    """真实安全进度 reader 拒绝原绑定重复键；不读取步骤列表，也不误记为调用方参数错误。"""
    run = _run()
    generation = initial_model_generations()[2]
    binding = TaskModelBinding("test-model", "provider", "original_config", "resource",
        generation.timeout_seconds, generation.temperature, 1, generation)
    document = TypeAdapter(TaskModelBinding).dump_json(binding).decode()
    connection = AsyncMock(spec=PostgresTransaction)
    connection.fetch_one.return_value = {"model_binding_json": document[:-1] + ',"revision":2}'}

    @asynccontextmanager
    async def transaction(*, read_only: bool = False) -> AsyncIterator[PostgresTransaction]:
        assert read_only
        yield cast(PostgresTransaction, connection)

    backend = PostgresTaskStore(cast(PostgresDatabase, SimpleNamespace(transaction=transaction)))
    with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
        asyncio.run(backend.inspect_progress(run.owner, run.task_ref))
    connection.fetch_all.assert_not_awaited()
    connection.execute.assert_not_awaited()


@pytest.mark.parametrize("operation", ("wait", "recover", "renew"))
def test_unauthorized_task_updates_use_only_metadata(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    """暂停、租约回收与续租只读元数据，不通过完整 TaskRun 回写私有正文。"""
    async def scenario() -> None:
        current = _run()
        current = current.model_copy(update={"state": TaskState.RUNNING, "claim_ref": "claim_one",
            "lease_expires_at": current.updated_at + timedelta(seconds=60)})
        connection = AsyncMock(spec=PostgresTransaction)
        connection.fetch_all.return_value = []
        connection.execute.return_value = 1

        @asynccontextmanager
        async def transaction(*, read_only: bool = False) -> AsyncIterator[PostgresTransaction]:
            assert not read_only
            yield cast(PostgresTransaction, connection)

        async def metadata(
            _connection: PostgresTransaction, owner: TaskOwner, task_ref: str,
            *, metadata_only: bool = False, **_kwargs: object,
        ) -> TaskRun:
            assert metadata_only, "未核权的状态更新读取了完整任务正文"
            assert (owner, task_ref) == (current.owner, current.task_ref)
            return current

        reads = AsyncMock(side_effect=metadata)
        monkeypatch.setattr("app.infrastructure.task_store.store._get", reads)
        monkeypatch.setattr("app.infrastructure.task_store.store._replace", AsyncMock(
            side_effect=AssertionError("元数据状态更新不得重写完整任务正文")))
        # SQL 字段保留由真实 PostgreSQL 用例验证；此处仅隔离正文读取与全量回写端口。
        monkeypatch.setattr("app.infrastructure.task_store.store.settle_answer", AsyncMock())
        backend = PostgresTaskStore(cast(PostgresDatabase, SimpleNamespace(transaction=transaction)),
                                    clock=lambda: current.updated_at)
        if operation == "wait":
            await backend.control(current.owner, current.task_ref, expected_revision=current.revision,
                                  action="wait", now=current.updated_at, reason="authorization_timeout")
        elif operation == "recover":
            await backend.recover(current.owner, current.task_ref, now=current.updated_at + timedelta(seconds=61))
        else:
            await backend.renew_execution(current.owner, current.task_ref, expected_revision=current.revision,
                                          claim_ref="claim_one", now=current.updated_at, reason=None)
        reads.assert_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("denied", ["conversation", "result", "unadopted", "deleted"])
def test_cross_conversation_unknown_or_unadopted_results_are_not_readable(denied: str) -> None:
    context, store, cases = fixture()
    store.adopted = denied != "unadopted"
    store.visible = denied != "deleted"
    with pytest.raises(TaskNotFound):
        asyncio.run(cases.read_tool_result(context, "other" if denied == "conversation" else "conversation_one",
            "other" if denied == "result" else "result_one", ToolResultRead()))
    assert store.reads == 0


@pytest.mark.parametrize("action,error,status,code", [
    pytest.param("continue_task", TaskContinuationNotAdmitted("task_revision_conflict"),
                 409, "TASK_CONFLICT", id="continuation_not_admitted"),
    pytest.param("continue_task", TaskConflict("private_unknown_conflict"),
                 409, "TASK_CONFLICT", id="continuation_admission_unknown"),
    ("read_tool_result", TaskNotFound("tool_result_not_found"), 404, "TASK_NOT_FOUND"),
    ("read_tool_result", TaskAuthorizationDenied("revoked"), 403, "PERMISSION_DENIED"),
    ("read_tool_result", ResultPageTooLarge("result_page_too_large"), 400, "REQUEST_FIELD_INVALID"),
    ("read_tool_result", ValueError("invalid_location"), 400, "REQUEST_FIELD_INVALID"),
])
def test_task_http_boundary_preserves_registered_errors(
    action: str, error: Exception,
    status: int, code: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """任务受理与结果读取保留登记错误、原请求 Trace 和既有参数拒绝语义。"""
    async def scenario() -> None:
        @dataclass
        class Services:
            tasks: TaskUserUseCases

        identity, _, cases = fixture()
        rejected = AsyncMock(side_effect=error)
        monkeypatch.setattr(cases, action, rejected)
        app = HttpLifecycleFastAPI(lifecycle_application_version=APPLICATION_VERSION)
        register_task_routes(app, Services(cases), lambda _request: identity)

        @app.middleware("http")
        async def identity_fixture(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
            request.state.trace_id = get_or_create_request_trace_id(request.scope)
            return await call_next(request)

        async with AsyncClient(transport=ASGITransport(app), base_url="http://test.invalid") as client:
            if action == "continue_task":
                response = await client.post("/business-workbench-api/v1/tasks/task_one/continue", json={
                    "expected_revision": 3, "round_number": 1, "idempotency_key_ref": "request_one"})
            else:
                response = await client.post(
                    "/business-workbench-api/v1/conversations/conversation_one/tool-results/result_one/read", json={})
        rejected.assert_awaited_once()
        assert response.status_code == status
        assert response.json()["error"]["code"] == code
        assert response.json()["trace_id"] == response.headers["X-Trace-Id"]
        if action == "continue_task":
            assert response.json()["error"].get("details") == (
                {"submission_state": "not_written"} if isinstance(error, TaskContinuationNotAdmitted) else None)
        if isinstance(error, ResultPageTooLarge):
            assert "减少每页数量" in response.json()["error"]["message"]

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["expired", "result", "invalid_path"])
def test_workbench_result_preserves_session_and_paging_boundaries(outcome: str) -> None:
    """会话在上下文构造前到期时返回 401；合法分页与非法路径仍走原读取边界。"""
    async def scenario() -> None:
        context, store, cases = fixture()
        expired = AccountSession(session_ref="session_expired", account_ref="account_one", username="reader",
            authorization_space_ref="space_one", credential_revision=1, authorization_revision=1,
            organization_context_ref="org_one", department_ref="dept_one", role=AccountRole.MEMBER,
            csrf_token="synthetic", expires_at=1.0, idle_expires_at=1.0)
        provider = BusinessWorkbenchRequestContextProvider(
            cast(AccountStore, SimpleNamespace(clock=lambda: 2.0)), cast(AuthorizationCatalogState, object()))

        def current(request: Request) -> TrustedContext:
            return provider.contexts(expired, trace_id=request.state.trace_id) if outcome == "expired" else context

        app = FastAPI()
        register_account_routes(app, cast(AccountService, object()))
        register_task_routes(app, SimpleNamespace(tasks=cases), current)

        @app.middleware("http")
        async def trace(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
            request.state.trace_id = context.trace_id
            return await call_next(request)

        async with AsyncClient(transport=ASGITransport(app), base_url="http://test.invalid") as client:
            response = await client.post(
                "/business-workbench-api/v1/conversations/conversation_one/tool-results/result_one/read",
                json={"data_path": ["missing" if outcome == "invalid_path" else "records"], "start": 1, "limit": 2})
        if outcome == "expired":
            assert response.status_code == 401
            assert response.json() == {"reason": "login_required", "next_action": "sign_in"}
            assert store.reads == 0
        elif outcome == "invalid_path":
            assert response.status_code == 400
            assert response.json()["error"]["code"] == "REQUEST_FIELD_INVALID"
            assert store.reads == 1
        else:
            assert response.status_code == 200
            page = response.json()["data"]
            assert (page["start"], page["end_exclusive"], page["total"], page["has_more"]) == (1, 3, 7, True)
            assert page["value_json"] == '[{"amount":1},{"amount":2}]'
            assert store.reads == 1

    asyncio.run(scenario())


def test_workbench_round_keeps_accepted_clarification_with_source_projection() -> None:
    """工作台引用适配不得丢失原轮的已答记录，正式接口与工作台读取同一受理事实。"""
    async def scenario() -> None:
        context = _trusted_context()
        clock, store, authorization = Clock(), MemoryStore(), Authorization()
        question = TaskAskUser(question="希望写哪种文稿？",
            options=(TaskQuestionOption(option_id="brand", label="品牌故事"),))
        model = ScriptModel(task_ask_user_turn(question), task_ask_user_turn(TaskAskUser(question="请补充发布日期。")),
                            task_answer_turns(TaskFinish(answer="品牌故事正文。")))
        runner = TaskRunner(store, model, TaskToolBindings(()), authorization, clock=clock)
        service = TaskService(store, runner, authorization, clock=clock)
        cases = TaskUserUseCases(service, TaskKnowledgeAuthorization(None), _UnusedTaskConversationAccess())
        owner = task_owner(context)
        try:
            run = await service.submit(owner, request_key="question", goal="写一篇文稿",
                metadata={"conversation_id": "conversation_one"})
            waiting = await service.wait(owner, run.task_ref, timeout_seconds=1)
            assert waiting.question_step_ref is not None
            clock.now += timedelta(seconds=30)
            answered_at = clock.now
            await service.answer_input(owner, run.task_ref, expected_revision=waiting.revision,
                round_number=1, question_step_ref=waiting.question_step_ref, selected_option_id="brand",
                answer="面向新员工", request_key="answer")
            following = await service.wait(owner, run.task_ref, timeout_seconds=1)
            assert following.question_step_ref is not None
            clock.now += timedelta(minutes=2)
            await service.answer_input(owner, run.task_ref, expected_revision=following.revision,
                round_number=2, question_step_ref=following.question_step_ref,
                answer="下周一", request_key="publication_day")
            await service.wait(owner, run.task_ref, timeout_seconds=1)
            public = await cases.round(context, run.task_ref, 1)
            app = FastAPI()
            register_task_routes(app, SimpleNamespace(tasks=cases), lambda _request: context)

            @app.middleware("http")
            async def trace(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
                request.state.trace_id = context.trace_id
                return await call_next(request)

            async with AsyncClient(transport=ASGITransport(app), base_url="http://test.invalid") as client:
                response = await client.get(f"/business-workbench-api/v1/tasks/{run.task_ref}/rounds/1")
            assert response.status_code == 200
            data = response.json()["data"]
            assert public.question_answer is not None
            assert public.question_answer.answered_at == answered_at
            assert data["question_answer"] == public.model_dump(mode="json")["question_answer"] == {
                "answer": "品牌故事\n\n补充说明：面向新员工", "selected_option_id": "brand",
                "accepted_round_number": 2, "answered_at": answered_at.isoformat().replace("+00:00", "Z"),
                "user_message_id": None}
            assert data["question"] == question.question and data["question_options"][0]["option_id"] == "brand"
            assert data["is_current"] is False
            result, bindings = await cases.result_sources(context, run.task_ref)
            assert result.text == "品牌故事正文。" and bindings == {}
        finally:
            await service.aclose()
    asyncio.run(scenario())
