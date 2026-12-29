"""真实 PostgreSQL 历史读取在选件、当前权限与同版本正文之间保持一致，不运行模型。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from pydantic import TypeAdapter

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.dependencies import KnowledgeDependencyGroupV1
from agent_contracts.knowledge.primitives import new_uuidv7_v1
from agent_contracts.knowledge.reauthorization import (
    KnowledgeAclPolicyIdentityV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
)
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from agent_contracts.tasks.models import TaskAnswer, TaskAskUser, TaskCallTool, TaskObservation
from agent_contracts.tasks.outputs import OutputAddress, markdown_output
from agent_contracts.tasks.sources import (
    AttachmentSourceBinding,
    CatalogSourceBinding,
    EvidenceSourceBinding,
    TaskSourceBinding,
)
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskAuthorizationUnavailable,
    TaskConflict,
    TaskNotFound,
)
from app.application.tasks.history import TaskHistoryEntry
from app.application.tasks.models import ExecutionRound, TaskRoundSnapshot, TaskRun, TaskState, TaskStep
from app.application.tasks.ports import TaskReadGuard
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.user import task_result
from app.infrastructure.postgres import PostgresDatabase, PostgresError, PostgresTransaction
from app.infrastructure.task_store.store import PostgresTaskStore
from app.infrastructure.task_store.validation import validate_task_records, validate_task_run
from app.schemas.time_calibration import TimeCalibrationSnapshot
from tests.integration.tasks.support import _NOW, _OWNER, _run, _store
from tests.unit.tasks.support import task_ask_user_turn

pytestmark = pytest.mark.anyio
_SCOPE = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
_SPACE = "01940000-0000-7000-8000-000000000001"
_KNOWLEDGE_VERSION = "01940000-0000-7000-8000-000000000002"
_SOURCE_A = "01940000-0000-7000-8000-000000000010"
_SOURCE_B = "01940000-0000-7000-8000-000000000011"
_QUESTION: TypeAdapter[TaskAskUser] = TypeAdapter(TaskAskUser)
_BINDING: TypeAdapter[TaskSourceBinding] = TypeAdapter(TaskSourceBinding)
_OBSERVATION = TypeAdapter(TaskObservation)
_MODEL_TURN = TypeAdapter(ModelTurn)


def _binding(source: str, *, kind: str = "catalog") -> TaskSourceBinding:
    """构造具有真实形状的目录或历史依赖；权限结论由本次独立授权端口给出。"""
    if kind == "dependency":
        material = KnowledgeHistoricalMaterialBindingV1(
            source,
            "01940000-0000-7000-8000-000000000020",
            "01940000-0000-7000-8000-000000000030",
            KnowledgeAclPolicyIdentityV1("01940000-0000-7000-8000-000000000040", 1, "sha256:" + "a" * 64),
        )
        target = KnowledgeHistoricalEvidenceBindingV1(
            material, 1, "CIT-01", "01940000-0000-7000-8000-000000000050", "sha256:" + "b" * 64
        )
        group = KnowledgeDependencyGroupV1(_SCOPE, _SPACE, _KNOWLEDGE_VERSION, 1, (target,))
        return EvidenceSourceBinding.from_group(group)
    return CatalogSourceBinding(
        scope_json=_SCOPE.canonical_bytes().decode("utf-8"),
        space_ref=_SPACE,
        source_versions=((source, "01940000-0000-7000-8000-000000000021"),),
        material_refs=None,
        access_revision=None,
    )


async def _observe(store: PostgresTaskStore, run: TaskRun, source: str) -> TaskRun:
    """通过原 save 事务追加已完成来源，不能直接改 SQL 绕过版本或步骤规则。"""
    moment = run.updated_at + timedelta(seconds=1)
    sequence = len(await store.steps(_OWNER, run.task_ref)) + 1
    step = TaskStep(
        task_ref=run.task_ref,
        round_number=run.round.number,
        sequence=sequence,
        step_ref=f"step_{sequence}",
        kind="tool",
        state="dispatched",
        created_at=moment,
        updated_at=moment,
        input_json=TypeAdapter(TaskCallTool).dump_json(TaskCallTool(tool_ref="knowledge.catalog")).decode(),
    )
    changed = await store.save(
        run.model_copy(
            update={
                "updated_at": moment,
                "round": run.round.model_copy(update={"tool_calls": run.round.tool_calls + 1}),
            }
        ),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
        step=step,
    )
    result = _OBSERVATION.dump_json(
        TaskObservation(
            tool_ref="knowledge.catalog",
            status="success",
            text="资料目录派生事实",
            source_bindings=(_binding(source),),
        )
    ).decode("utf-8")
    moment += timedelta(seconds=1)
    return await store.save(
        changed.model_copy(update={"updated_at": moment}),
        expected_revision=changed.revision,
        claim_ref=changed.claim_ref,
        step=step.model_copy(update={"state": "completed", "updated_at": moment, "result_json": result}),
    )


async def _wait_for_question(store: PostgresTaskStore, run: TaskRun) -> TaskRun:
    """以原生模型调用和校验结果构造已采用追问，再提交真实等待态。"""
    question = TaskAskUser(question="请确认资料结论。")
    moment = run.updated_at + timedelta(seconds=1)
    steps = await store.steps(_OWNER, run.task_ref)
    model_step_ref = "step_model_question"
    model_step = TaskStep(
        task_ref=run.task_ref,
        round_number=run.round.number,
        sequence=len(steps) + 1,
        step_ref=model_step_ref,
        kind="model",
        state="dispatched",
        created_at=moment,
        updated_at=moment,
        input_json="{}",
    )
    dispatched = await store.save(
        run.model_copy(
            update={
                "updated_at": moment,
                "round": run.round.model_copy(update={"model_calls": run.round.model_calls + 1}),
            }
        ),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
        step=model_step,
    )
    decided_at = moment + timedelta(seconds=1)
    completed_model_step = model_step.model_copy(
        update={
            "state": "completed",
            "updated_at": decided_at,
            "result_json": _MODEL_TURN.dump_json(task_ask_user_turn(question)).decode(),
        }
    )
    decided = await store.save(
        dispatched.model_copy(update={"updated_at": decided_at}),
        expected_revision=dispatched.revision,
        claim_ref=dispatched.claim_ref,
        step=completed_model_step,
    )
    validated_at = decided_at + timedelta(seconds=1)
    validation_ref = "step_question_validation"
    validation_step = TaskStep(
        task_ref=run.task_ref,
        round_number=run.round.number,
        sequence=len(steps) + 2,
        step_ref=validation_ref,
        kind="validation",
        state="completed",
        created_at=validated_at,
        updated_at=validated_at,
        input_json="{}",
        result_json=_QUESTION.dump_json(question).decode(),
    )
    validated = await store.save(
        decided.model_copy(update={"updated_at": validated_at}),
        expected_revision=decided.revision,
        claim_ref=decided.claim_ref,
        step=validation_step,
    )
    return await store.save(
        validated.model_copy(
            update={
                "state": TaskState.WAITING_INPUT,
                "question": question.question,
                "question_step_ref": validation_ref,
                "reason": "user_input",
                "claim_ref": None,
                "lease_expires_at": None,
                "updated_at": validated_at + timedelta(seconds=1),
            }
        ),
        expected_revision=validated.revision,
        claim_ref=validated.claim_ref,
    )


async def _history(
    store: PostgresTaskStore,
    *,
    inherited: tuple[TaskSourceBinding, ...] = (),
    running: bool = False,
    waiting: bool = False,
    partial: bool = False,
) -> TaskRun:
    """受理、派发、完成真实 journal；活动任务的问题用于验证后续新增来源的并发窗口。"""
    run = await store.admit(
        _run().model_copy(
            update={
                "metadata": {
                    "inherited_bindings": [_BINDING.dump_python(item, mode="json") for item in inherited],
                    "history": [{"role": "assistant", "text": "更早的派生正文"}],
                }
            }
        )
    )
    run = await store.claim(
        _OWNER,
        run.task_ref,
        expected_revision=run.revision,
        claim_ref="claim_history",
        now=_NOW + timedelta(seconds=1),
        lease_expires_at=_NOW + timedelta(seconds=60),
    )
    run = await _observe(store, run, _SOURCE_A)
    if waiting:
        return await _wait_for_question(store, run)
    if running:
        waiting_run = await _wait_for_question(store, run)
        assert waiting_run.question_step_ref is not None
        accepted_at = waiting_run.updated_at + timedelta(seconds=1)
        receipt = await store.answer_input(
            _OWNER,
            waiting_run.task_ref,
            request_key="history_input",
            input_digest="b" * 64,
            expected_revision=waiting_run.revision,
            round_number=waiting_run.round.number,
            question_step_ref=waiting_run.question_step_ref,
            answer="历史任务补答",
            now=accepted_at,
            new_round=ExecutionRound(
                time_calibration=TimeCalibrationSnapshot(),
                number=2, started_at=accepted_at, deadline_at=accepted_at + timedelta(seconds=600)
            ),
        )
        claimed = await store.claim(
            _OWNER,
            waiting_run.task_ref,
            expected_revision=receipt.accepted_revision,
            claim_ref="claim_history_followup",
            now=accepted_at + timedelta(seconds=1),
            lease_expires_at=accepted_at + timedelta(seconds=46),
        )
        return claimed
    changed = {"updated_at": run.updated_at + timedelta(seconds=1)}
    return await store.save(
        run.model_copy(
            update={
                **changed,
                "state": TaskState.WAITING_INPUT if partial else TaskState.COMPLETED,
                "reason": "evidence_incomplete" if partial else None,
                "claim_ref": None,
                "lease_expires_at": None,
                "result": TaskAnswer(outputs=(markdown_output("已核片段" if partial else "原资料的完整历史结论。"),),
                                     partial_reason="evidence_incomplete" if partial else None),
            }
        ),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
    )


class _NoModel:
    """历史读取没有执行模型的职责，任何误调必须直接失败。"""

    def validate_request(self, request: ModelRequest) -> None:
        """只读历史服务不得准备新的模型请求。"""
        raise AssertionError("历史读取不能调用模型")

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """只读历史服务不得生成新的模型轮次。"""
        raise AssertionError("历史读取不能调用模型")


class _Access:
    """用可控当前权限与异步闸门测试读边界，不缓存此前的允许结论。"""

    def __init__(self, *, hold: bool = False) -> None:
        """闸门只暂停权限查询，不影响产品 PostgreSQL 连接和 CAS。"""
        self.entered, self.release = (asyncio.Event(), asyncio.Event())
        self.hold = hold
        self.failure: type[TaskAuthorizationDenied] | type[TaskAuthorizationUnavailable] | None = None
        self.windows: list[tuple[TaskRun, tuple[TaskSourceBinding, ...]]] = []

    async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
        """元数据不得含历史正文；调用期间允许另一个真实 PostgreSQL 连接更新任务。"""
        assert run.result is None and run.question is None
        assert "history" not in run.metadata
        self.windows.append((run, source_bindings))
        self.entered.set()
        if self.hold:
            await asyncio.wait_for(self.release.wait(), 2)
        if self.failure is not None:
            raise self.failure("current_source_unavailable")


class _Reads(PostgresTaskStore):
    """记录 guard 成功后读取的指定轮次，证明正文仍在重新授权之后读取。"""

    def __init__(self, backend: PostgresTaskStore) -> None:
        """沿用真实异步仓储，只额外记录返回的历史版本。"""
        super().__init__(backend._database, clock=backend._clock, message_writer=backend._message_writer)
        self.snapshots: list[tuple[int, TaskRoundSnapshot]] = []

    async def round_snapshot_authorized(self, guard: TaskReadGuard, round_number: int) -> TaskRoundSnapshot:
        """只记录通过来源与轮次边界复核后实际读到的历史正文。"""
        snapshot = await super().round_snapshot_authorized(guard, round_number)
        self.snapshots.append((guard.inspected.revision, snapshot))
        return snapshot


def _service(store: _Reads, access: _Access) -> TaskService:
    """构造真实服务及空模型脚本，意外调模型即失败。"""
    runner = TaskRunner(store, _NoModel(), TaskToolBindings(()), access, clock=lambda: _NOW)
    return TaskService(store, runner, access, clock=lambda: _NOW)


async def test_partial_delivery_stays_in_its_authorized_round(factory: PostgresDatabase) -> None:
    """已核片段可按原身份回看，不能伪装成终稿、下载、作为历史依据或带到新轮。"""
    backend = _store(factory)
    paused = await _history(backend, partial=True)
    store, access = _Reads(backend), _Access()
    service = _service(store, access)
    try:
        assert paused.result and paused.result.partial_reason == paused.reason
        assert not task_result(paused).available_formats
        with pytest.raises(ValueError, match="部分交付"):
            validate_task_run(paused.model_copy(update={"state": TaskState.COMPLETED, "reason": None}))
        address = OutputAddress(task_ref=paused.task_ref, round_number=1,
                                output_ref=paused.result.outputs[0].output_ref)
        with pytest.raises(TaskConflict, match="output_unpublished"):
            await service.read_output(_OWNER, address)
        entry = await service.history_entry(_OWNER, paused.task_ref, scope=_SCOPE, space_ref=_SPACE,
                                            source_refs=(_SOURCE_A,), round_number=1)
        assert entry and entry.state_only and paused.result.text not in entry.text and not entry.documents
        accepted = paused.updated_at + timedelta(seconds=1)
        following = await store.control(_OWNER, paused.task_ref, action="continue", now=accepted,
            expected_revision=paused.revision, new_round=ExecutionRound(time_calibration=TimeCalibrationSnapshot(),
                number=2, started_at=accepted, deadline_at=accepted + timedelta(seconds=600)))
        assert following.state is TaskState.QUEUED and following.reason is None and following.result is None
        original = (await service.read_round(_OWNER, paused.task_ref, 1)).snapshot
        assert original.state is TaskState.WAITING_INPUT and original.result == paused.result
        async with factory.transaction() as connection:
            await validate_task_records(connection)
        access.failure = TaskAuthorizationDenied
        with pytest.raises(TaskAuthorizationDenied):
            await service.read_round(_OWNER, paused.task_ref, 1)
    finally:
        await service.aclose()


async def test_task_detail_read_survives_progress_after_authorization(factory: PostgresDatabase) -> None:
    """实时授权期间的心跳/模型计数变化不使 detail 读取持续失配。"""

    async def scenario() -> None:
        backend = _store(factory)
        original = await _history(backend, running=True)
        store, access = (_Reads(backend), _Access(hold=True))
        service = _service(store, access)
        pending = asyncio.create_task(service.get(_OWNER, original.task_ref))
        try:
            await asyncio.wait_for(access.entered.wait(), 2)
            changed = await backend.save(
                original.model_copy(
                    update={
                        "updated_at": original.updated_at + timedelta(seconds=1),
                        "round": original.round.model_copy(update={"model_calls": original.round.model_calls + 1}),
                    }
                ),
                expected_revision=original.revision,
                claim_ref=original.claim_ref,
            )
            access.release.set()
            current = await pending
            assert current == changed
            assert len(access.windows) == 1
        finally:
            access.release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await service.aclose()

    await scenario()


async def _assert_closed(connection: PostgresTransaction) -> None:
    """权限外呼期间事务已归还池，旧事务对象不能继续查询。"""
    assert not connection.in_transaction
    with pytest.raises(PostgresError, match="postgres_transaction_closed"):
        await connection.execute("SELECT 1")


async def test_history_returns_same_version_text_and_all_inherited_sources(factory: PostgresDatabase) -> None:
    """成功窗口完整保留观察与继承依赖；再次读取必须重新核当前权限。"""

    async def scenario() -> None:
        backend = _store(factory)
        attachment = AttachmentSourceBinding(conversation_id="conversation", attachment_ref=new_uuidv7_v1(),
                                             content_digest="a" * 64)
        inherited = (_binding(_SOURCE_B, kind="dependency"), attachment)
        original = await _history(backend, inherited=inherited)
        store, access = (_Reads(backend), _Access())
        service = _service(store, access)
        try:
            assert await service.history_entry(_OWNER, original.task_ref, round_number=original.round.number,
                scope=_SCOPE, space_ref=_SPACE, source_refs=(_SOURCE_A, _SOURCE_B),
                attachment_refs=frozenset({new_uuidv7_v1()})) is None
            assert not store.snapshots and not access.windows
            entry = await service.history_entry(
                _OWNER,
                original.task_ref,
                round_number=original.round.number,
                scope=_SCOPE,
                space_ref=_SPACE,
                source_refs=(_SOURCE_A, _SOURCE_B),
                attachment_refs=frozenset({attachment.attachment_ref}),
            )
            assert original.result is not None
            assert entry == TaskHistoryEntry(
                original.result.text,
                (_binding(_SOURCE_A), *inherited),
                original.updated_at,
            )
            assert store.snapshots[-1][0] == access.windows[-1][0].revision == original.revision
            assert store.snapshots[-1][1].revision == original.revision
            assert access.windows[-1][1] == entry.source_bindings
            access.failure = TaskAuthorizationDenied
            with pytest.raises(TaskAuthorizationDenied):
                await service.history_entry(
                    _OWNER,
                    original.task_ref,
                    round_number=original.round.number,
                    scope=_SCOPE,
                    space_ref=_SPACE,
                    source_refs=(_SOURCE_A, _SOURCE_B),
                )
            assert len(store.snapshots) == 1
        finally:
            await service.aclose()

    await scenario()


@pytest.mark.parametrize("excluded", ["observed", "inherited", "space", "scope"])
async def test_history_selection_excludes_body_before_authorization(factory: PostgresDatabase, excluded: str) -> None:
    """原观察或继承资料超出本次选件时，当前 ACL 即使允许也不能读取历史正文。"""

    async def scenario() -> None:
        backend = _store(factory)
        original = await _history(backend, inherited=(_binding(_SOURCE_B, kind="dependency"),))
        store, access = (_Reads(backend), _Access())
        service = _service(store, access)
        try:
            sources = (
                (_SOURCE_B,)
                if excluded == "observed"
                else (_SOURCE_A,)
                if excluded == "inherited"
                else (_SOURCE_A, _SOURCE_B)
            )
            entry = await service.history_entry(
                _OWNER,
                original.task_ref,
                round_number=original.round.number,
                scope=None if excluded == "scope" else _SCOPE,
                space_ref="other_space" if excluded == "space" else _SPACE,
                source_refs=sources,
            )
            assert entry is None and (not store.snapshots) and (not access.windows)
        finally:
            await service.aclose()

    await scenario()


@pytest.mark.parametrize("failure", [TaskAuthorizationDenied, TaskAuthorizationUnavailable])
async def test_history_current_permission_failure_and_wrong_owner_never_read_body(
    factory: PostgresDatabase, failure: type[TaskAuthorizationDenied] | type[TaskAuthorizationUnavailable]
) -> None:
    """owner 隔离和当前权限故障分别失败关闭，不能沿用第一次成功结论或加载正文后过滤。"""

    async def scenario() -> None:
        backend = _store(factory)
        original = await _history(backend)
        store, access = (_Reads(backend), _Access())
        access.failure = failure
        service = _service(store, access)
        try:
            with pytest.raises(TaskNotFound):
                await service.history_entry(
                    _OWNER.model_copy(update={"namespace": "other"}),
                    original.task_ref,
                    round_number=original.round.number,
                    scope=_SCOPE,
                    space_ref=_SPACE,
                    source_refs=(),
                )
            assert not access.windows
            with pytest.raises(failure):
                await service.history_entry(
                    _OWNER,
                    original.task_ref,
                    round_number=original.round.number,
                    scope=_SCOPE,
                    space_ref=_SPACE,
                    source_refs=(),
                )
            assert not store.snapshots
        finally:
            await service.aclose()

    await scenario()


@pytest.mark.parametrize(
    "change",
    [
        "progress",
        "finish",
        "new_selected_source",
        "new_unselected_source",
        "later_round_source",
        "round_boundary",
        "revoke",
        "delete",
    ],
)
async def test_history_concurrent_change_never_reuses_old_authorized_revision(
    factory: PostgresDatabase, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实权限 await 期间另一连接写入成功；旧版本不能公开正文，新版本须重新核选件和权限。"""

    async def scenario() -> None:
        backend = _store(factory)
        original = await _history(
            backend,
            running=change.startswith("new_") or change in {"progress", "finish", "later_round_source"},
            waiting=change == "round_boundary",
        )
        requested_round = original.round.number if change == "finish" or change.startswith("new_") else 1
        original_snapshot = await backend.round_snapshot_authorized(
            TaskReadGuard.capture(*await backend.inspect_sources(_OWNER, original.task_ref)), requested_round
        )
        connections: list[PostgresTransaction] = []
        transaction = factory.transaction

        @asynccontextmanager
        async def tracked_transaction(
            *, deadline: float | None = None, read_only: bool = False
        ) -> AsyncIterator[PostgresTransaction]:
            """保存真实事务句柄，验证权限等待时事务已经退出且连接已归还。"""
            async with transaction(deadline=deadline, read_only=read_only) as connection:
                connections.append(connection)
                yield connection

        monkeypatch.setattr(factory, "transaction", tracked_transaction)
        store, access = (_Reads(_store(factory)), _Access(hold=True))
        service = _service(store, access)
        sources = (_SOURCE_A, _SOURCE_B) if change == "new_selected_source" else (_SOURCE_A,)
        pending = asyncio.create_task(
            service.history_entry(
                _OWNER,
                original.task_ref,
                round_number=requested_round,
                scope=_SCOPE,
                space_ref=_SPACE,
                source_refs=sources,
            )
        )
        try:
            await asyncio.wait_for(access.entered.wait(), 2)
            assert not store.snapshots and connections
            for connection in connections:
                await _assert_closed(connection)
            if change.startswith("new_") or change == "later_round_source":
                changed = await _observe(_store(factory), original, _SOURCE_B)
                if change.startswith("new_"):
                    changed = await backend.save(
                        changed.model_copy(
                            update={
                                "updated_at": changed.updated_at + timedelta(seconds=1),
                                "state": TaskState.COMPLETED,
                                "result": TaskAnswer(outputs=(markdown_output("同轮新增资料后的结论。"),)),
                                "claim_ref": None,
                                "lease_expires_at": None,
                            }
                        ),
                        expected_revision=changed.revision,
                        claim_ref=changed.claim_ref,
                    )
            elif change == "progress":
                changed = await backend.save(
                    original.model_copy(
                        update={
                            "updated_at": original.updated_at + timedelta(seconds=1),
                            "round": original.round.model_copy(update={"model_calls": original.round.model_calls + 1}),
                        }
                    ),
                    expected_revision=original.revision,
                    claim_ref=original.claim_ref,
                )
            elif change == "finish":
                changed = await backend.save(
                    original.model_copy(
                        update={
                            "updated_at": original.updated_at + timedelta(seconds=1),
                            "state": TaskState.COMPLETED,
                            "result": TaskAnswer(outputs=(markdown_output("权限等待期间完成的新结论。"),)),
                            "claim_ref": None,
                            "lease_expires_at": None,
                        }
                    ),
                    expected_revision=original.revision,
                    claim_ref=original.claim_ref,
                )
            elif change == "round_boundary":
                assert original.question_step_ref is not None
                accepted_at = original.updated_at + timedelta(seconds=1)
                receipt = await backend.answer_input(
                    _OWNER,
                    original.task_ref,
                    request_key="history_boundary_input",
                    input_digest="c" * 64,
                    expected_revision=original.revision,
                    round_number=original.round.number,
                    question_step_ref=original.question_step_ref,
                    answer="新一轮补充",
                    now=accepted_at,
                    new_round=ExecutionRound(
                        time_calibration=TimeCalibrationSnapshot(),
                        number=original.round.number + 1,
                        started_at=accepted_at,
                        deadline_at=accepted_at + timedelta(seconds=600),
                    ),
                )
                changed = await backend.get(_OWNER, original.task_ref, expected_revision=receipt.accepted_revision)
            elif change == "revoke":
                changed = await backend.control(
                    _OWNER,
                    original.task_ref,
                    expected_revision=original.revision,
                    action="revoke",
                    now=_NOW + timedelta(seconds=8),
                )
            else:
                await backend.delete(_OWNER, original.task_ref)
                changed = None
            access.release.set()
            if change == "delete":
                with pytest.raises(TaskNotFound):
                    await pending
            elif change == "revoke":
                entry = await pending
                assert entry is None
                assert not store.snapshots
                assert all((run.result is None and run.question is None for run, _ in access.windows))
            else:
                entry = await pending
                if change in {"progress", "later_round_source"}:
                    assert changed is not None and changed.revision > original.revision
                    assert entry == TaskHistoryEntry(
                        "请确认资料结论。", (_binding(_SOURCE_A),), original_snapshot.updated_at
                    )
                    assert len(store.snapshots) == 1
                    assert store.snapshots[0][0] == original.revision
                    assert len(access.windows) == 1
                elif change == "round_boundary":
                    assert changed is not None and changed.round.number == 2
                    assert entry == TaskHistoryEntry(
                        "请确认资料结论。", (_binding(_SOURCE_A),), original_snapshot.updated_at
                    )
                    assert len(store.snapshots) == 1 and store.snapshots[0][1].round_number == 1
                    assert store.snapshots[0][0] == changed.revision
                    assert [window[0].round.number for window in access.windows] == [1, 2]
                elif change == "new_selected_source":
                    assert changed is not None and changed.result is not None
                    assert entry == TaskHistoryEntry(
                        changed.result.text, (_binding(_SOURCE_A), _binding(_SOURCE_B)), changed.updated_at
                    )
                    assert len(store.snapshots) == 1
                    assert store.snapshots[0][0] == changed.revision
                    assert access.windows[-1][0].revision == changed.revision
                    assert access.windows[-1][1] == entry.source_bindings
                elif change == "finish":
                    assert changed is not None and changed.result is not None
                    assert entry == TaskHistoryEntry(changed.result.text, (_binding(_SOURCE_A),), changed.updated_at)
                    assert entry.updated_at > original_snapshot.updated_at
                    assert len(access.windows) == len(store.snapshots) == 1
                else:
                    assert entry is None
                    assert not store.snapshots
                    assert all((run.result is None and run.question is None for run, _ in access.windows))
            if change not in {"progress", "finish", "revoke", "delete", "later_round_source"}:
                assert all((read_revision != original.revision for read_revision, _ in store.snapshots))
        finally:
            access.release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await service.aclose()

    await scenario()
