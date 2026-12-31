"""真实 PostgreSQL 覆盖待审、逐词外发、采用和停止。所有请求及结果均为本地合成。"""

import asyncio
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from typing import Literal

import pytest
from pydantic import JsonValue, TypeAdapter

from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json
from agent_contracts.plugins.models import PluginToolContribution
from agent_contracts.plugins.source_result import SOURCE_RESULT_CONTRACT, SOURCE_RESULT_SCHEMA
from agent_contracts.plugins.web import WEB_PROVIDER, web_page_fingerprint, web_request_digest
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelTurn, ToolCall
from agent_contracts.tasks.models import DisplayArtifact, ResultPayload, TaskObservation
from agent_contracts.tasks.sources import PluginResultSourceBinding
from agent_runtime.state import CallRecord, JobStatus, RuntimeJob, RuntimeLimits, RuntimeSnapshot, ToolResult
from agent_runtime.transitions import replace_call
from app.application.auth.task_identity_models import TaskWorkbenchExecutionGrant, TaskWorkbenchIdentityReference
from app.application.plugins.snapshots import RoundPluginCatalog
from app.application.tasks.authorization import task_owner
from app.application.tasks.errors import TaskAuthorizationDenied, TaskConflict, TaskLeaseLost
from app.application.tasks.inputs import can_amend
from app.application.tasks.models import TaskMessageCommit, TaskOwner, TaskRun, TaskState, TaskStep
from app.application.tasks.observation_projection import serialize_model_observation
from app.application.tasks.runtime_snapshot import read_runtime_snapshot, write_runtime_snapshot
from app.application.tasks.web import WebControl, WebPolicy
from app.application.tasks.web_authorization import WebGrant, WebSelection
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.plugins.policies import PostgresPluginPolicyStore
from app.infrastructure.postgres import PostgresDatabase, utc_microseconds
from app.infrastructure.task_store.store import PostgresTaskStore
from app.infrastructure.task_store.validation import validate_task_records
from app.infrastructure.task_store.web import change_round, invalid_reason, load, seal_restored
from app.schemas.plugin_configuration import PluginActivationConfiguration
from app.schemas.web import WebDecision, WebStop
from internal_plugins.lyra_web.provider import web_tool_spec
from tests.identity_access_test_support import build_test_trusted_context
from tests.integration.tasks.support import _NOW, _run, collect_answer_stream

pytestmark = pytest.mark.anyio
_CONTEXT = build_test_trusted_context(scope_refs=["workbench.web.search", "workbench.web.auto"],
                                      visible_tool_refs=["web.search"])
_OWNER = task_owner(_CONTEXT)
_PROPOSED = ("公开资料", "公开标准")
_EDITED = ("公开资料修订日期",)
_URL, _TEXT = "https://example.org/search", "正文示例"
_HASH = web_page_fingerprint(_URL, _TEXT)
_HOST = "example.org"


def _initial(mode: Literal["review", "auto"]) -> TaskRun:
    """使用真实工作台执行身份和官方工具冻结合同，禁用委派。"""
    run = _run(owner=_OWNER, key="conversation_web:message_web")
    grant = TaskWorkbenchExecutionGrant(
        delegation_ref="delegation_test", task_ref=run.task_ref, round_number=1, admitted_at=_NOW,
        deadline_at=run.round.deadline_at, authorization_space_ref=_OWNER.namespace,
        principal_id=_OWNER.principal_id, identity_reference=TaskWorkbenchIdentityReference(
            partition=_OWNER.namespace, organization_ref="org_test", department_ref="dept_test",
            position_ref=None, scope_refs=list(_CONTEXT.effective_scope.scope_refs), tool_refs=["web.search"],
            catalog_version="test", catalog_hash="a" * 64,
        ),
    )
    selection = WebSelection(grant_ref="grant_test", mode=mode, policy_ref=WebPolicy.reference_for(1, "binding_web"),
                             plugin_revision=1, provider=WEB_PROVIDER, site_ref="site_example", host=_HOST)
    plugin = PluginToolContribution("lyra_web", web_tool_spec(), SOURCE_RESULT_CONTRACT,
                                    SOURCE_RESULT_SCHEMA, "binding_web", selection_required=True)
    catalog = RoundPluginCatalog((plugin.spec,), (plugin,)).encode()
    return run.model_copy(update={
        "round": run.round.model_copy(update={"execution_identity": grant, "limits": RuntimeLimits(delegations=0),
                                               "tool_catalog_json": catalog}),
        "metadata": {"conversation_id": "conversation_web", "user_message_id": "message_web",
                     "web_selection_v1": selection.model_dump(mode="json")},
        "source_scope": (),
    })


async def _lease(store: PostgresTaskStore, run: TaskRun) -> TaskRun:
    return await store.claim(_OWNER, run.task_ref, expected_revision=run.revision, now=_NOW,
                             claim_ref=f"claim_{run.revision}", lease_expires_at=_NOW + timedelta(seconds=120))


async def _save(store: PostgresTaskStore, run: TaskRun, step: TaskStep) -> TaskRun:
    return await store.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=step)


def _plan(run: TaskRun) -> tuple[TaskRun, TaskStep]:
    """原模型回执与持久快照配对，尚未尝试工具。"""
    call = ToolCall(call_ref="call_search", tool_ref="web.search",
                    arguments_json=dumps_canonical_json({"queries": _PROPOSED}))
    assistant = ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,))
    user = ModelMessage(role=MessageRole.USER, content_text=run.goal)
    job = RuntimeJob(run.task_ref, run.goal, (user, assistant), initial_message_count=1,
                     calls=(CallRecord(call, operation_id="search"),))
    snapshot = RuntimeSnapshot(run.task_ref, run.round.deadline_at.timestamp(), run.round.limits, (job,), model_calls=1)
    run = run.model_copy(update={"runtime_state": write_runtime_snapshot(snapshot),
                                 "round": run.round.model_copy(update={"model_calls": 1})})
    model = TaskStep(
        task_ref=run.task_ref, round_number=1, sequence=1, step_ref="step_model", kind="model",
        state="completed", created_at=_NOW, updated_at=_NOW,
        input_json=dumps_canonical_json({"tools": [{"tool_ref": "web.search"}]}),
        result_json=TypeAdapter(ModelTurn).dump_json(ModelTurn(message=assistant)).decode(),
    )
    return run, model


async def _start(database: PostgresDatabase, mode: Literal["review", "auto"] = "review",
                 *, before_pause: Literal["retry", "stop"] | None = None) -> tuple[PostgresTaskStore, TaskRun]:
    """W1 提交用户消息后登记一轮模型计划，确认模式进入 W2。"""
    await PostgresPluginPolicyStore(database).append("lyra_web", PluginActivationConfiguration(enabled=True),
                                                     expected_revision=0, modified_by="test")
    async with database.transaction() as tx:
        await tx.execute(
            "INSERT INTO conversations(authorization_space_ref,conversation_id,context_snapshot_ref,"
            "context_snapshot_hash,audit_ref,created_at,updated_at,deleted_at,next_sequence) "
            "VALUES (%s,'conversation_web','context_web','hash_web','audit_web',%s,%s,NULL,0)",
            (_OWNER.namespace, utc_microseconds(_NOW), utc_microseconds(_NOW)),
        )
    conversations = PostgresConversationStore(database, storage_generation=database.profile.storage_generation)
    store = PostgresTaskStore(database, clock=lambda: _NOW, message_writer=conversations.commit_task_message)
    initial = _initial(mode)
    message = TaskMessageCommit(conversation_id="conversation_web", message_id="message_web", text=initial.goal,
                                created_at=_NOW, execution_ref="execution_web")
    run = await store.admit(initial, message=message, expected_control_version="empty")
    assert (await store.admit(initial, message=message)).task_ref == run.task_ref
    run = await _lease(store, run)
    planned, model = _plan(run)
    run = await _save(store, planned, model.model_copy(update={"state": "dispatched", "result_json": None}))
    run = await _save(store, run, model)
    if mode == "review":
        if before_pause == "retry":
            await store.record_recovery(
                _OWNER, run.task_ref, expected_revision=run.revision, claim_ref=run.claim_ref, now=_NOW,
                reason="reauthorization_unavailable", attempt=1,
            )
            run = await store.get(_OWNER, run.task_ref)
        elif before_pause == "stop":
            await store.web_stop(_OWNER, run.task_ref, request_key="before_pause", grant_ref="grant_test")
        assert run.claim_ref
        await store.write_answer_stream(_OWNER, run.task_ref, round_number=1, claim_ref=run.claim_ref,
                                        draft_ref="draft_web", action="begin", text="待撤回的草稿")
        paused = run.model_copy(update={"state": TaskState.WAITING_INPUT, "claim_ref": None,
                                        "lease_expires_at": None, "reason": "web_review_required"})
        run = await store.save(paused, expected_revision=run.revision, claim_ref=run.claim_ref)
    return store, run


async def _status(store: PostgresTaskStore, run: TaskRun) -> WebGrant:
    grant = await store.web_status(_OWNER, run.task_ref)
    assert grant is not None
    return grant


async def _decide(store: PostgresTaskStore, run: TaskRun, grant: WebGrant,
                  queries: tuple[str, ...] | None = _EDITED) -> TaskRun | None:
    assert grant.review_ref
    return await store.web_decide(
        _OWNER, run.task_ref, request_key="decision_test", grant_ref=grant.selection.grant_ref,
        review_ref=grant.review_ref, expected_web_revision=grant.web_revision, round_number=run.round.number,
        policy_ref=grant.selection.policy_ref, site_ref=grant.selection.site_ref, queries=queries,
        approval_available=True, expected_revision=run.revision,
    )


def _attempt(run: TaskRun) -> tuple[TaskRun, TaskStep]:
    assert run.runtime_state
    snapshot = read_runtime_snapshot(run.runtime_state)
    root = snapshot.jobs[0]
    record = replace(root.calls[0], attempts=1, execution_ref="tool_call")
    snapshot = replace(snapshot, jobs=(replace(root, calls=(record,)),), tool_calls=1)
    step = TaskStep(
        task_ref=run.task_ref, round_number=1, sequence=2, step_ref=record.attempt_ref, kind="tool",
        state="dispatched", created_at=_NOW, updated_at=_NOW,
        input_json=dumps_canonical_json({"tool_ref": "web.search", "action": "call_tool",
                                         "arguments": {"queries": _PROPOSED}}),
    )
    return run.model_copy(update={"runtime_state": write_runtime_snapshot(snapshot),
                                  "round": run.round.model_copy(update={"tool_calls": 1})}), step


def _permit(step: TaskStep, query: str) -> TaskStep:
    dispatch = ExternalCallDispatch(ExternalCallKind.PLUGIN, f"request_{len(step.dispatches)}",
                                    web_request_digest(query, _HOST))
    return step.model_copy(update={"dispatches": (*step.dispatches, dispatch)})


def _result(run: TaskRun, step: TaskStep, text: str = _TEXT) -> tuple[TaskRun, TaskStep]:
    """观察、私有调用回执和原轮来源指向同一快照。"""
    data: JsonValue = {
        "data": {"pages": [{"text": text, "title": "标题", "url": _URL, "query_index": 0,
                             "truncated": False, "queried_at": _NOW.isoformat(), "extraction": "tavily_raw_content"}],
                 "candidates": []},
        "sources": [{"title": "标题", "source_url": _URL, "path": ["data", "pages", 0, "text"],
                     "segments": [[0, len(text), "original"]]}],
    }
    binding = PluginResultSourceBinding(
        result_ref="result_web", task_ref=run.task_ref, step_ref=step.step_ref, plugin_id="lyra_web",
        tool_ref="web.search", operation_id="search", contract_ref=SOURCE_RESULT_CONTRACT,
        binding_identity="binding_web", content_digest=sha256(canonical_json_bytes(data)).hexdigest(),
        queried_at=_NOW.isoformat(),
    )
    payload = ResultPayload(result_ref=binding.result_ref, contract_ref=binding.contract_ref,
                            operation_id=binding.operation_id, value=data)
    card = DisplayArtifact(card_ref="card_test", title="公开网页检索", text="已取得正文",
                           rows=({"序号": 0, "标题": "标题", "查询时间": _NOW.isoformat()},),
                           result_ref=binding.result_ref, result_path=("data", "pages"))
    observation = TaskObservation(tool_ref="web.search", status="success", text="已取得正文", artifacts=(card,),
                                  data={"result_path": ["data", "pages"], "source_label": "公开网页检索",
                                        "source_paths": [["data", "pages", 0, "text"]],
                                        "plugin_id": "lyra_web", "result_status": "success",
                                        "result_ref": binding.result_ref, "result_contract_ref": binding.contract_ref},
                                  observation_ref=step.step_ref, result_payload=payload,
                                  source_bindings=(binding,), source_refs=(binding.result_ref,))
    return _observed(run, step, observation)


def _observed(run: TaskRun, step: TaskStep, observation: TaskObservation) -> tuple[TaskRun, TaskStep]:
    """私有结果和正式步骤来自同一观察。"""
    encoded = TypeAdapter(TaskObservation).dump_json(observation).decode()
    assert run.runtime_state
    snapshot = read_runtime_snapshot(run.runtime_state)
    original = snapshot.jobs[0].calls[0]
    updated = replace(original, result=ToolResult(serialize_model_observation(observation), record_json=encoded))
    root = replace_call(snapshot.jobs[0], previous=original, updated=updated)
    next_run = run.model_copy(update={"runtime_state": write_runtime_snapshot(replace(snapshot, jobs=(root,)))})
    return next_run, step.model_copy(update={"state": "completed", "result_json": encoded})


async def test_review_replay_and_atomic_adoption(factory: PostgresDatabase) -> None:
    """W1–W7。并发同键只恢复一次，批准能删改词，不能以原提案或伪造正文替代。"""
    store, run = await _start(factory)
    grant = await _status(store, run)
    assert grant.phase == "review" and grant.queries == _PROPOSED and not grant.requests
    assert not can_amend(run) and run.claim_ref is None
    async with factory.transaction(read_only=True) as tx:
        stream = await collect_answer_stream(tx, run.task_ref, 1, None)
        assert not stream.terminal and stream.events[-1].event_type == "answer.reset"
    assert run.runtime_state
    root = read_runtime_snapshot(run.runtime_state).jobs[0]
    assert root.status == JobStatus.BLOCKED and not root.calls[0].attempts
    decisions = await asyncio.gather(_decide(store, run, grant), _decide(store, run, grant))
    assert decisions.count(None) == 1
    resumed = next(item for item in decisions if item is not None)
    assert resumed.state == TaskState.QUEUED and resumed.runtime_state and resumed.round == run.round
    assert read_runtime_snapshot(resumed.runtime_state).jobs == (replace(root, status=JobStatus.RUNNING, reason=None),)
    with pytest.raises(TaskConflict, match="task_request_conflict"):
        await _decide(store, run, grant, None)
    run, step = _attempt(await _lease(store, resumed))
    run = await _save(store, run, step)
    batch = await store.web_claim(run, step.step_ref)
    assert batch and batch.queries == _EDITED and batch.remaining_requests == 3
    with pytest.raises(TaskConflict, match="web_batch_unavailable"):
        await store.web_claim(run, step.step_ref)
    with pytest.raises(TaskConflict, match="web_dispatch_denied"):
        await _save(store, run, _permit(step, _PROPOSED[0]))
    assert not (await _status(store, run)).requests
    step = _permit(step, _EDITED[0])
    run = await _save(store, run, step)
    with pytest.raises(TaskConflict, match="web_result_unsettled"):
        await _save(store, *_result(run, step))
    for _ in range(2):
        await store.web_settle(run, step.step_ref, invocation_ref="request_0", outcome="responded",
                               success=True, status="ok", pages=(_HASH,), elapsed_ms=250, credits=1)
    with pytest.raises(TaskConflict, match="web_result_mismatch"):
        await _save(store, *_result(run, step, text="被替换的内容"))
    run = await _save(store, *_result(run, step))
    status = await _status(store, run)
    assert status.phase == "closed" and status.requests == status.pages == 1 and status.sent_queries == _EDITED
    async with factory.transaction(read_only=True) as tx:
        await validate_task_records(tx)


async def test_authorization_retry_does_not_hide_original_plan(factory: PostgresDatabase) -> None:
    """模型及工具步骤后的核权重试均保留原计划，不得重做模型或丢掉批准。"""
    store, run = await _start(factory, before_pause="retry")
    grant = await _status(store, run)
    assert grant.phase == "review" and grant.queries == _PROPOSED
    resumed = await _decide(store, run, grant)
    assert resumed
    run, step = _attempt(await _lease(store, resumed))
    run = await _save(store, run, step.model_copy(update={"sequence": 3}))
    await store.record_recovery(
        _OWNER, run.task_ref, expected_revision=run.revision, claim_ref=run.claim_ref, now=_NOW,
        reason="reauthorization_unavailable", attempt=1,
    )
    batch = await store.web_claim(run, step.step_ref)
    assert batch and batch.queries == _EDITED and not (await _status(store, run)).requests


async def test_site_conflict_closes_old_goal_or_followup(factory: PostgresDatabase) -> None:
    """存量任务与新补答都不能把既有限站扩大到别站。"""
    store, run = await _start(factory)
    conflict = "请只在 other.example.org 查找"
    async with factory.transaction() as tx:
        selection, ledger = await load(tx, run)
        old = run.model_copy(update={"goal": conflict})
        assert await invalid_reason(tx, old, selection, ledger, _NOW) == "web_input_changed"
        pending = run.model_copy(update={"question_step_ref": "question_test"})
        for answer in ("请只在 example.org 查找", conflict):
            await change_round(tx, pending, now=_NOW, additions=False, choice=None, answer=answer,
                               identity=run.round.execution_identity)
            if answer != conflict:
                assert (await load(tx, run))[1] == ledger
    assert (await _status(store, run)).reason == "web_input_changed"


async def test_stop_wins_before_pause_releases_lease(factory: PostgresDatabase) -> None:
    """停止先提交后，待审事务仍归还执行权，不再允许批准或自动唤醒。"""
    store, run = await _start(factory, before_pause="stop")
    assert run.state is TaskState.WAITING_INPUT and run.claim_ref is None
    card = await WebControl(store, None, store.inspect, lambda _: None).command(_OWNER, run.task_ref, _CONTEXT)
    assert card.reason == "web_stopped" and card.can_continue_local
    assert not card.can_approve and not card.can_skip and not card.requests


async def test_skip_resumes_but_never_releases(factory: PostgresDatabase) -> None:
    store, run = await _start(factory)
    scheduled: list[TaskRun] = []

    async def offline() -> WebPolicy:
        raise AssertionError("跳过检索不应访问搜索服务策略")

    grant = await _status(store, run)
    assert grant.review_ref
    control = WebControl(store, offline, store.inspect, scheduled.append)
    skip = WebDecision(
        grant_ref=grant.selection.grant_ref, approval_ref=grant.review_ref, idempotency_key_ref="skip_test",
        expected_revision=run.revision, round_number=run.round.number, expected_web_revision=grant.web_revision,
        policy_ref=grant.selection.policy_ref, site_ref=grant.selection.site_ref, action="skip",
    )
    receipt = await control.command(_OWNER, run.task_ref, _CONTEXT, skip)
    assert receipt.reason == "web_skipped" and await control.command(_OWNER, run.task_ref, _CONTEXT, skip) == receipt
    resumed, = scheduled
    run, step = _attempt(await _lease(store, resumed))
    run = await _save(store, run, step)
    assert await store.web_claim(run, step.step_ref) is None
    with pytest.raises(TaskConflict, match="web_dispatch_denied"):
        await _save(store, run, _permit(step, _PROPOSED[0]))
    assert (await _status(store, run)).reason == "web_skipped"


async def test_approval_timeout_and_revocation(factory: PostgresDatabase) -> None:
    """60 秒未领取则不给任何词。撤权同时清除授权、提案及原步骤的派生内容。"""
    store, run = await _start(factory)
    decision = await _decide(store, run, await _status(store, run))
    assert decision
    run, step = _attempt(await _lease(store, decision))
    run = await _save(store, run, step)
    now = _NOW + timedelta(seconds=60)
    expired = PostgresTaskStore(factory, clock=lambda: now)
    status = await _status(expired, run)
    assert status.phase == "closed" and status.reason == "web_approval_expired"
    assert await expired.web_claim(run, step.step_ref) is None
    await expired.control(_OWNER, run.task_ref, action="revoke", expected_revision=run.revision,
                          now=now, reason="authorization_revoked")
    assert await expired.web_status(_OWNER, run.task_ref) is None
    async with factory.transaction(read_only=True) as tx:
        assert not await tx.fetch_one("SELECT 1 FROM task_web_authorizations WHERE task_ref=%s", (run.task_ref,))
        await validate_task_records(tx)


@pytest.mark.parametrize("interrupted", [False, True])
async def test_auto_reserves_pages_and_only_adopts_settled_slots(factory: PostgresDatabase, interrupted: bool) -> None:
    """自主首词必须为余下两次预留名额。第二词失败仍可取第一词，但不得重新开启外发。"""
    store, run = await _start(factory, "auto")
    run, step = _attempt(run)
    run = await _save(store, run, step)
    assert await store.web_claim(run, step.step_ref)
    step = _permit(step, _PROPOSED[0])
    run = await _save(store, run, step)
    with pytest.raises(TaskConflict, match="web_page_budget_exceeded"):
        await store.web_settle(run, step.step_ref, invocation_ref="request_0", outcome="responded",
                               success=True, pages=tuple(str(i) * 64 for i in range(4)), elapsed_ms=50)
    await store.web_settle(run, step.step_ref, invocation_ref="request_0", outcome="responded",
                           success=True, pages=(_HASH,), elapsed_ms=50)
    step = _permit(step, _PROPOSED[1])
    run = await _save(store, run, step)
    await store.web_settle(run, step.step_ref, invocation_ref="request_1",
                           outcome="unknown" if interrupted else "responded",
                           success=not interrupted, pages=(), elapsed_ms=50)
    run = await _save(store, *_result(run, step))
    status = await _status(store, run)
    assert status.phase == ("closed" if interrupted else "ready")
    assert status.pages == 1 and status.requests == 2 and status.sent_queries == _PROPOSED
    async with factory.transaction(read_only=True) as tx:
        await validate_task_records(tx)


async def test_stop_and_explicit_local_round(factory: PostgresDatabase) -> None:
    """有效待审不可用普通重试绕过；停止后必须带停止后的授权版本转本地。"""
    store, run = await _start(factory)
    before = await _status(store, run)
    local = _run().round.model_copy(update={"number": 2})
    with pytest.raises(TaskConflict, match="web_review_changed"):
        await store.control(_OWNER, run.task_ref, action="continue", expected_revision=run.revision,
                            now=_NOW, new_round=local, web_local_only=("grant_test", before.web_revision))
    stopped = await store.web_stop(_OWNER, run.task_ref, request_key="stop_test", grant_ref="grant_test")
    assert stopped == await store.web_stop(_OWNER, run.task_ref, request_key="stop_test", grant_ref="grant_test")
    assert stopped.revision == run.revision and stopped.stop_key and stopped.phase == "closed"
    for target in (None, ("grant_test", before.web_revision)):
        with pytest.raises(TaskConflict, match="web_review_changed"):
            await store.control(_OWNER, run.task_ref, action="continue", expected_revision=run.revision,
                                now=_NOW, new_round=local, web_local_only=target)
    run = await store.control(_OWNER, run.task_ref, action="continue", expected_revision=run.revision,
                              now=_NOW, new_round=local, web_local_only=("grant_test", stopped.web_revision))
    assert run.round.number == 2 and not run.runtime_state and (await _status(store, run)).phase == "closed"
    async with factory.transaction(read_only=True) as tx:
        assert (await collect_answer_stream(tx, run.task_ref, 1, None)).terminal


async def test_lost_read_access_still_allows_narrowing(factory: PostgresDatabase) -> None:
    """失去资料读权只能停止，不暴露待审词、范围、历史键或本地继续资格。"""
    store, run = await _start(factory)
    scheduled: list[TaskRun] = []

    async def denied(owner: TaskOwner, task_ref: str) -> TaskRun:
        raise TaskAuthorizationDenied("attachment_unavailable")

    control = WebControl(store, None, denied, scheduled.append)
    card = await control.command(_OWNER, run.task_ref, _CONTEXT)
    assert card.can_stop and not card.queries and not card.host and not card.approval_ref and not card.provider
    assert not card.can_approve and not card.can_skip and not card.can_continue_local
    receipt = await control.command(_OWNER, run.task_ref, _CONTEXT, WebStop(
        grant_ref=card.grant_ref, idempotency_key_ref="control_only_stop",
    ))
    assert receipt.phase == "closed" and not receipt.can_stop and not receipt.queries and receipt.stop_key is None
    assert not receipt.can_continue_local and not scheduled


@pytest.mark.parametrize("expired", [True, False])
async def test_expired_or_changed_policy_only_allows_local_continuation(
    factory: PostgresDatabase, expired: bool,
) -> None:
    """读取不改授权修订，过期或激活修订不符后显示的本地继续在原锁内重验。"""
    store, run = await _start(factory)
    original = await _status(store, run)
    now = run.round.deadline_at if expired else _NOW
    if not expired:
        await PostgresPluginPolicyStore(factory).append(
            "lyra_web", PluginActivationConfiguration(enabled=False), expected_revision=1, modified_by="test",
        )
    store = PostgresTaskStore(factory, clock=lambda: now)
    card = await WebControl(store, None, store.inspect, lambda _: None).command(_OWNER, run.task_ref, _CONTEXT)
    assert card.reason == ("web_review_expired" if expired else "web_policy_changed")
    assert card.can_continue_local and not card.can_approve and not card.can_skip and not card.can_stop
    assert card.web_revision == original.web_revision and card.revision == run.revision
    with pytest.raises(TaskConflict):
        await _decide(store, run, original)
    with pytest.raises(TaskConflict):
        await _decide(store, run, original, None)
    local = _run().round.model_copy(update={"number": 2, "started_at": now, "deadline_at": now + timedelta(minutes=5)})
    run = await store.control(_OWNER, run.task_ref, action="continue", expected_revision=run.revision,
                              now=now, new_round=local, web_local_only=(card.grant_ref, card.web_revision))
    assert run.round.number == 2 and (await _status(store, run)).phase == "closed"


@pytest.mark.parametrize("closure", ["stop", "disable", "lease", "restore"])
async def test_auto_interruption_seals_the_original_dispatch(factory: PostgresDatabase, closure: str) -> None:
    """W8–W9。停止、停用或还原不允许下一词和迟到采用。过期租约丢失结算权。"""
    store, run = await _start(factory, "auto")
    run, step = _attempt(run)
    run = await _save(store, run, step)
    assert await store.web_claim(run, step.step_ref)
    step = _permit(step, _PROPOSED[0])
    run = await _save(store, run, step)
    with pytest.raises(TaskConflict, match="web_dispatch_denied"):
        await _save(store, run, _permit(step, _PROPOSED[1]))
    if closure == "lease":
        await store.recover(_OWNER, run.task_ref, now=_NOW + timedelta(seconds=121))
        with pytest.raises(TaskLeaseLost):
            await store.web_settle(run, step.step_ref, invocation_ref="request_0", outcome="responded",
                                   success=True, pages=(_HASH,), elapsed_ms=250)
    else:
        if closure == "stop":
            await store.web_stop(_OWNER, run.task_ref, request_key="stop_test", grant_ref="grant_test")
        elif closure == "disable":
            policies = PostgresPluginPolicyStore(factory)
            for revision, enabled in ((1, False), (2, True)):
                await policies.append("lyra_web", PluginActivationConfiguration(enabled=enabled),
                                      expected_revision=revision, modified_by="test")
        if closure == "restore":
            async with factory.transaction() as tx:
                await seal_restored(tx)
        else:
            await store.web_settle(run, step.step_ref, invocation_ref="request_0", outcome="responded",
                                   success=True, pages=(_HASH,), elapsed_ms=250)
        with pytest.raises(TaskConflict, match="web_dispatch_denied"):
            await _save(store, run, _permit(step, _PROPOSED[1]))
        success, adopted = _result(run, step)
        with pytest.raises(TaskConflict, match="web_adoption_denied"):
            await _save(store, success, adopted)
        failed, rejected = _observed(run, step, TaskObservation(
            tool_ref="web.search", status="rejected", text="检索结果未采用。", observation_ref=step.step_ref,
        ))
        with pytest.raises(TaskConflict, match="web_adoption_denied"):
            await _save(store, success, rejected)
        run = await _save(store, failed, rejected)
        assert run.runtime_state and _TEXT not in run.runtime_state
        assert await store.web_claim(run, step.step_ref) is None
    status = await _status(store, run)
    assert status.phase == "closed" and status.requests == 1 and status.pages == 0
    async with factory.transaction(read_only=True) as tx:
        await validate_task_records(tx)
