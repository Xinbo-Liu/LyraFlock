"""网页授权与逐词派发账本。所有写操作均在原任务锁内，不在数据库事务中访问网络。"""

from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Literal
from uuid import uuid4

from pydantic import Field, TypeAdapter, model_validator

from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from agent_contracts.plugins.source_result import SOURCE_RESULT_CONTRACT
from agent_contracts.plugins.web import (
    WEB_MAX_PAGES,
    WEB_MAX_REQUESTS,
    WEB_PLUGIN_ID,
    WEB_PROVIDER,
    WEB_TOOL_REF,
    normalize_web_proposal,
    validate_queries,
    validate_web_result,
    web_page_fingerprint,
    web_preview,
    web_request_digest,
    web_site_conflicts,
)
from agent_contracts.runtime.execution_dispatch import ExternalCallKind
from agent_contracts.runtime.native_model import ModelTurn
from agent_contracts.tasks.models import TaskObservation
from agent_runtime.state import JobStatus, RuntimeSnapshot
from app.application.auth.task_identity_models import TaskWorkbenchExecutionGrant
from app.application.plugins.snapshots import decode_round_catalog
from app.application.tasks.attachment_access import ATTACHMENT_DECISION
from app.application.tasks.errors import TaskConflict, TaskContinuationNotAdmitted, TaskLeaseLost
from app.application.tasks.foreground import control_revision, is_chat_root, is_parallel_root
from app.application.tasks.models import TaskModel, TaskRun, TaskState, TaskStep
from app.application.tasks.observation_projection import serialize_model_observation
from app.application.tasks.runtime_snapshot import read_runtime_snapshot, write_runtime_snapshot
from app.application.tasks.runtime_web import WebGrantClosed, valid_web_plan
from app.application.tasks.web import WebPolicy
from app.application.tasks.web_authorization import (
    WebBatch,
    WebGrant,
    WebOutcome,
    WebPhase,
    WebSelection,
    web_selection,
)
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.task_store.rows import step_from_row

REVIEW = "web_review_required"
_TURN = TypeAdapter(ModelTurn)


class Slot(TaskModel):
    """只追加已获准派发的词。未结算不同于确认未发送，二者都占用名额。"""

    step_ref: str
    invocation_ref: str
    query: str
    outcome: WebOutcome | None = None
    status: Literal["ok", "failed", "invalid", "rate_limited", "unauthorized"] | None = None
    success: bool = False
    pages: tuple[str, ...] = ()
    elapsed_ms: int = Field(default=0, ge=0)
    credits: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    response_bytes: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def valid(self) -> "Slot":
        """仅业务正常的完整响应能增加正文或放行下一个词。"""
        if (self.success and self.outcome != "responded" or self.pages and not self.success
                or self.status is not None and self.success != (self.status == "ok")
                or any(len(page) != 64 or page.strip("0123456789abcdef") for page in self.pages)):
            raise ValueError("web_settlement_invalid")
        return self


class Ledger(TaskModel):
    """每个任务至多三个槽，只有一个活跃批次。选择只读取原任务的不可变元数据。"""

    phase: WebPhase = "ready"
    web_revision: int = Field(default=1, ge=1)
    review_ref: str | None = None
    expires_at: datetime | None = None
    round_number: int | None = None
    call_ref: str | None = None
    queries: tuple[str, ...] = ()
    decision_key: str | None = None
    decision_digest: str | None = None
    stop_key: str | None = None
    reason: str | None = None
    step_ref: str | None = None
    slots: tuple[Slot, ...] = Field(default=(), max_length=WEB_MAX_REQUESTS)

    @property
    def seen(self) -> frozenset[str]:
        """已结算指纹跨批次去重，不能按返回条目数估计。"""
        return frozenset(page for slot in self.slots for page in slot.pages)

    @property
    def remaining_ms(self) -> int:
        """同一根任务按所有批次的实耗共用时间上限。"""
        return 30_000 - sum(slot.elapsed_ms for slot in self.slots)

    @model_validator(mode="after")
    def valid(self) -> "Ledger":
        """持久化和还原均拒绝扩大额度、缺失批次身份或回执错位。"""
        if (sum(len(slot.pages) for slot in self.slots) != len(self.seen)
                or len(self.seen) > WEB_MAX_PAGES
                or len({slot.invocation_ref for slot in self.slots}) != len(self.slots)
                or any(not slot.success for slot in self.slots[:-1])
                or (self.decision_key is None) != (self.decision_digest is None)
                or self.phase in {"review", "approved"} and not (self.expires_at and self.review_ref)
                or self.phase == "claimed" and not self.step_ref
                or self.phase in {"review", "approved", "claimed"} and not (
                    self.queries and self.call_ref and self.round_number)
                or self.phase != "closed" and (self.stop_key or self.reason)):
            raise ValueError("web_ledger_invalid")
        if self.queries:
            validate_queries(self.queries)
        if self.slots:
            validate_queries(tuple(item.query for item in self.slots))
        return self

    def changed(self, **fields: object) -> "Ledger":
        """对独立授权修订做一次推进，不改变正在心跳的任务版本。"""
        return Ledger.model_validate({**dict(self), **fields, "web_revision": self.web_revision + 1})

    def closed(self, reason: str, *, interrupted: bool = False) -> "Ledger":
        """停止时保留在途槽供原租约结算。失去租约或还原备份时才封为未知。"""
        slots = self.slots
        if interrupted and slots and slots[-1].outcome is None:
            slots = (*slots[:-1], slots[-1].model_copy(update={"outcome": "unknown"}))
        if self.phase == "closed" and self.slots == slots:
            return self
        return self.changed(phase="closed", slots=slots, reason=self.reason or reason)

    def projection(self, selection: WebSelection, run: TaskRun, invalid: str | None = None) -> WebGrant:
        """过期可由读时计算；保留真实修订，供显式本地继续在锁内复核。"""
        return WebGrant(
            round_number=run.round.number, revision=run.revision,
            selection=selection, phase="closed" if invalid else self.phase, web_revision=self.web_revision,
            review_ref=self.review_ref, queries=self.queries, expires_at=self.expires_at,
            # 当前批次直到采用才清除 step_ref。停止或失效后结算的页只占预算，不计入可读正文。
            requests=len(self.slots), pages=sum(len(s.pages) for s in self.slots if s.step_ref != self.step_ref),
            sent_queries=tuple(slot.query for slot in self.slots),
            reason=self.reason or invalid, decision_key=self.decision_key, stop_key=self.stop_key,
        )


async def lock_policy(tx: PostgresTransaction) -> None:
    """先锁插件修订，再取得知识与任务锁。停止及负向结算不依赖插件就绪。"""
    await tx.lock("plugin-configuration", "lyra_web", shared=True)


async def _enabled(tx: PostgresTransaction, selection: WebSelection) -> bool:
    """停用再启用也产生新修订，不能复活旧授权。"""
    row = await tx.fetch_one(
        "SELECT revision,configuration_json FROM app_core.plugin_configuration_revisions "
        "WHERE plugin_id='lyra_web' ORDER BY revision DESC LIMIT 1"
    )
    if row is None or row["revision"] != selection.plugin_revision:
        return False
    policy = loads_strict_json(row["configuration_json"])
    return isinstance(policy, dict) and policy.get("kind") == "activation" and policy.get("enabled") is True


async def invalid_reason(tx: PostgresTransaction, run: TaskRun, selection: WebSelection,
                         ledger: Ledger, now: datetime) -> str | None:
    """在读侧和写侧复用时间及修订判定，禁止因旧状态投影而绕过截止时间。"""
    if ledger.phase == "closed":
        return ledger.reason or "web_finished"
    if ledger.expires_at is not None and now >= ledger.expires_at:
        return "web_review_expired" if ledger.phase == "review" else "web_approval_expired"
    if now >= run.round.deadline_at:
        return "deadline_exhausted"
    if web_site_conflicts(run.goal, selection.host):
        return "web_input_changed"
    if not await _enabled(tx, selection):
        return "web_policy_changed"
    return None


async def admit(tx: PostgresTransaction, run: TaskRun, selection: WebSelection) -> None:
    """新建提交前复核入口、身份、委派上限和激活修订，失败与前台替代一起回滚。"""
    catalog = decode_round_catalog(run.round.tool_catalog_json) if run.round.tool_catalog_json else None
    plugin = next((item for item in catalog.plugins if item.plugin_id == WEB_PLUGIN_ID
                   and item.spec.tool_ref == WEB_TOOL_REF), None) if catalog else None
    if (not is_chat_root(run) or is_parallel_root(run) or run.receipt or run.plugin_ids
            or type(run.round.execution_identity) is not TaskWorkbenchExecutionGrant
            or plugin is None or selection.provider != WEB_PROVIDER
            or selection.policy_ref != WebPolicy.reference_for(selection.plugin_revision, plugin.binding_identity)
            or run.round.limits.delegations or not await _enabled(tx, selection)):
        raise TaskConflict("web_selection_invalid")
    await tx.execute(
        "INSERT INTO task_web_authorizations(task_ref,grant_ref,ledger_json) VALUES(%s,%s,%s)",
        (run.task_ref, selection.grant_ref, Ledger().model_dump_json()),
    )


async def load(tx: PostgresTransaction, run: TaskRun) -> tuple[WebSelection, Ledger]:
    """只读已经绑定主体和会话的任务授权，残缺授权不能补建。"""
    selection = web_selection(run)
    if selection is None:
        raise TaskConflict("web_grant_missing")
    row = await tx.fetch_one("SELECT grant_ref,ledger_json FROM task_web_authorizations WHERE task_ref=%s",
                             (run.task_ref,))
    if row is None or row["grant_ref"] != selection.grant_ref:
        raise TaskConflict("web_grant_missing")
    return selection, Ledger.model_validate_json(row["ledger_json"])


async def save(tx: PostgresTransaction, run: TaskRun, ledger: Ledger) -> None:
    """调用者已持有任务锁；同一授权下所有批次共用一行。"""
    if await tx.execute("UPDATE task_web_authorizations SET ledger_json=%s WHERE task_ref=%s",
                        (ledger.model_dump_json(), run.task_ref)) != 1:
        raise TaskConflict("web_grant_missing")


async def close(tx: PostgresTransaction, run: TaskRun, reason: str = "web_finished",
                *, recovering: bool = False) -> None:
    """终止、换轮和中断都不退还名额。重新排队保留尚未尝试的原计划。"""
    if web_selection(run) is None or run.state is TaskState.REVOKED:
        return
    _, ledger = await load(tx, run)
    if recovering and ledger.phase not in {"claimed", "closed"}:
        return
    closed = ledger.closed(reason, interrupted=True)
    if closed != ledger:
        await save(tx, run, closed)


async def change_round(tx: PostgresTransaction, run: TaskRun, *, now: datetime, additions: bool,
                       choice: str | None, answer: str, identity: object) -> None:
    """普通追问只延续尚未用过的确认机会。自主仅允许原附件的原选项和标签原样补答。"""
    selection = web_selection(run)
    if selection is None:
        return
    original = run.round.execution_identity
    same_scope = (type(identity) is TaskWorkbenchExecutionGrant and type(original) is TaskWorkbenchExecutionGrant
                  and original.identity_reference == identity.identity_reference)
    file_choice = (choice is not None and choice.startswith(ATTACHMENT_DECISION) and any(
        option.option_id == choice and option.label == answer for option in run.question_options))
    if (additions or not same_scope or now >= run.round.deadline_at or not run.question_step_ref
            or selection.mode == "auto" and not file_choice or web_site_conflicts(answer, selection.host)):
        await close(tx, run, "web_input_changed")


async def continue_local(tx: PostgresTransaction, run: TaskRun, target: tuple[str, int] | None,
                         now: datetime) -> None:
    """只在过期、停用或失效的原卡上受理显式本地新轮。一般重试也收回原许可。"""
    if run.reason == REVIEW:
        selection, ledger = await load(tx, run)
        if (target != (selection.grant_ref, ledger.web_revision)
                or not await invalid_reason(tx, run, selection, ledger, now)):
            raise TaskConflict("web_review_changed")
        await save(tx, run, ledger.changed(phase="closed", reason="web_local_only"))
        return
    if target is not None:
        raise TaskConflict("web_review_changed")
    await close(tx, run, "web_retry")


def _plan(run: TaskRun, grant: WebGrant,
          step_ref: str | None = None) -> tuple[RuntimeSnapshot, str, tuple[str, ...]]:
    """待审只接受零尝试的单根计划。领取只接受同一模型计划的首次工具尝试。"""
    if run.runtime_state is None:
        raise TaskConflict("web_plan_missing")
    snapshot = read_runtime_snapshot(run.runtime_state)
    root = snapshot.job(snapshot.root_ref)
    if (len(snapshot.jobs) != 1 or snapshot.root_ref != run.task_ref or root.outcome_json is not None
            or not valid_web_plan(run, replace(root, status=JobStatus.RUNNING, reason=None), grant)):
        raise TaskConflict("web_plan_invalid")
    record = root.calls[0]
    if ((step_ref is None and (root.status != JobStatus.BLOCKED or root.reason != REVIEW
                               or record.attempts or record.execution_ref))
            or (step_ref is not None and (root.status != JobStatus.RUNNING or record.attempts != 1
                                          or record.attempt_ref != step_ref))):
        raise TaskConflict("web_plan_invalid")
    arguments = loads_strict_json(record.call.arguments_json)
    if not isinstance(arguments, dict) or set(arguments) != {"queries"}:
        raise TaskConflict("web_plan_invalid")
    return snapshot, record.call.call_ref, normalize_web_proposal(arguments["queries"],
                                                               auto=grant.selection.mode == "auto")


async def _last_step(tx: PostgresTransaction, run: TaskRun) -> TaskStep:
    """只跨过原任务的依赖重试事实，遇到其他业务步骤不得回溯旧计划。"""
    before: int | None = None
    while True:
        row = await tx.fetch_one(
            "SELECT * FROM agent_task_steps WHERE task_ref=%s AND round_number=%s "
            "AND (%s::bigint IS NULL OR sequence < %s) ORDER BY sequence DESC LIMIT 1",
            (run.task_ref, run.round.number, before, before),
        )
        if row is None:
            raise TaskConflict("web_plan_missing")
        step = step_from_row(row)
        if not step.is_dependency_retry or step.parent_step_ref is not None:
            return step
        before = step.sequence


async def _review_plan(tx: PostgresTransaction, run: TaskRun,
                       grant: WebGrant) -> tuple[RuntimeSnapshot, str, tuple[str, ...]]:
    """从原模型请求核实菜单和原始回执，原词单可编辑但不得替换模型步骤。"""
    snapshot, call_ref, queries = _plan(run, grant)
    step = await _last_step(tx, run)
    payload = loads_strict_json(step.input_json)
    tools = payload.get("tools") if isinstance(payload, dict) else None
    if (step.kind != "model" or step.state != "completed" or step.parent_step_ref or step.result_json is None
            or not isinstance(tools, list)
            or not any(isinstance(item, dict) and item.get("tool_ref") == "web.search" for item in tools)
            or _TURN.validate_json(step.result_json, strict=True).message != snapshot.jobs[0].messages[-1]):
        raise TaskConflict("web_plan_invalid")
    return snapshot, call_ref, queries


async def pause(tx: PostgresTransaction, run: TaskRun, now: datetime) -> None:
    """W2 释放租约与写入待审卡同事务，未消耗工具尝试与外发名额。"""
    selection, ledger = await load(tx, run)
    if (selection.mode != "review" or ledger.phase not in {"ready", "closed"} or ledger.slots or run.question
            or ledger.decision_key or run.state is not TaskState.WAITING_INPUT):
        raise TaskConflict("web_review_changed")
    _, call_ref, queries = await _review_plan(tx, run, ledger.projection(selection, run))
    if reason := await invalid_reason(tx, run, selection, ledger, now):
        # 提案核权与释放租约之间发生停止或停用，只允许明确转本地，不能再出审批卡。
        if ledger.phase != "closed":
            await save(tx, run, ledger.closed(reason))
        return
    await save(tx, run, ledger.changed(
        phase="review", round_number=run.round.number, review_ref="wr_" + uuid4().hex,
        expires_at=min(now + timedelta(minutes=15), run.round.deadline_at), call_ref=call_ref, queries=queries,
    ))


async def decide(
    tx: PostgresTransaction, run: TaskRun, now: datetime, *, request_key: str, grant_ref: str,
    review_ref: str, expected_web_revision: int, round_number: int, policy_ref: str,
    site_ref: str | None, queries: tuple[str, ...] | None, approval_available: bool, expected_revision: int | None,
) -> TaskRun | None:
    """W3 只恢复原根。重放返回空值，调用方不再改任务、预约或写流。"""
    selection, ledger = await load(tx, run)
    digest = sha256(canonical_json_bytes([
        grant_ref, review_ref, expected_web_revision, round_number, policy_ref, site_ref, queries, expected_revision,
    ])).hexdigest()
    if ledger.decision_key == request_key and ledger.decision_digest == digest:
        return None
    if request_key in {ledger.stop_key, ledger.decision_key}:
        raise TaskConflict("task_request_conflict")
    # 只有锁内核对原键之后才能明确告知界面未写入。失效只阻止新批准，不阻止原键核账和跳过。
    if queries is not None and not approval_available:
        raise TaskContinuationNotAdmitted("web_policy_changed")
    if (ledger.phase != "review" or selection.mode != "review" or ledger.review_ref != review_ref
            or ledger.web_revision != expected_web_revision or ledger.round_number != round_number
            or selection.grant_ref != grant_ref or selection.policy_ref != policy_ref or selection.site_ref != site_ref
            or run.state is not TaskState.WAITING_INPUT or run.reason != REVIEW or run.question is not None
            or run.round.number != round_number or run.claim_ref is not None or run.lease_expires_at is not None
            or expected_revision is not None and run.revision != expected_revision
            or ledger.expires_at is None or await invalid_reason(tx, run, selection, ledger, now)):
        raise TaskConflict("web_review_changed")
    snapshot, call_ref, original = await _review_plan(tx, run, ledger.projection(selection, run))
    if ledger.call_ref != call_ref or ledger.queries != original:
        raise TaskConflict("web_review_changed")
    if queries is not None:
        if len(validate_queries(queries)) > len(original):
            raise TaskConflict("web_review_changed")
        ledger = ledger.changed(
            phase="approved", queries=queries, expires_at=min(now + timedelta(seconds=60), run.round.deadline_at),
            decision_key=request_key, decision_digest=digest,
        )
    else:
        ledger = ledger.changed(phase="closed", reason="web_skipped", decision_key=request_key, decision_digest=digest)
    await save(tx, run, ledger)
    root = replace(snapshot.jobs[0], status=JobStatus.RUNNING, reason=None)
    metadata = {**run.metadata, "control_revision": control_revision(run) + 1}
    metadata.pop("control_decision", None)
    return run.model_copy(update={
        "state": TaskState.QUEUED, "runtime_state": write_runtime_snapshot(replace(snapshot, jobs=(root,))),
        "reason": None, "updated_at": now, "metadata": metadata,
    })


async def stop(tx: PostgresTransaction, run: TaskRun, request_key: str, grant_ref: str) -> WebGrant:
    """W8 只收窄外发和采用。不改原任务和租约，不依赖搜索服务或资料读权。"""
    selection, ledger = await load(tx, run)
    if selection.grant_ref != grant_ref or ledger.decision_key == request_key:
        raise TaskConflict("task_request_conflict")
    if ledger.stop_key == request_key:
        return ledger.projection(selection, run)
    if ledger.phase == "closed":
        raise TaskConflict("web_grant_closed")
    ledger = ledger.changed(phase="closed", reason="web_stopped", stop_key=request_key)
    await save(tx, run, ledger)
    return ledger.projection(selection, run)


def check_lease(current: TaskRun, run: TaskRun, now: datetime) -> None:
    """心跳可更新任务修订，不能改变轮次、领取者及原许可。"""
    if (current.state is not TaskState.RUNNING or not run.claim_ref or current.claim_ref != run.claim_ref
            or current.round.number != run.round.number or current.lease_expires_at is None
            or now >= min(current.lease_expires_at, current.round.deadline_at)
            or web_selection(current) != web_selection(run)):
        raise TaskLeaseLost("task_claim_lost")


async def claim(tx: PostgresTransaction, run: TaskRun, step_ref: str, now: datetime) -> WebBatch | None:
    """W4 一个已登记的首次尝试只能领取一次。领取不等于放行。"""
    selection, ledger = await load(tx, run)
    if ledger.phase == "closed":
        return None
    if ledger.phase != ("ready" if selection.mode == "auto" else "approved"):
        raise TaskConflict("web_batch_unavailable")
    if reason := await invalid_reason(tx, run, selection, ledger, now):
        await save(tx, run, ledger.closed(reason))
        return None
    snapshot, call_ref, queries = _plan(run, ledger.projection(selection, run), step_ref)
    step = await _last_step(tx, run)
    payload = loads_strict_json(step.input_json)
    if (step.step_ref != step_ref or step.state != "dispatched" or step.dispatches or step.kind != "tool"
            or step.parent_step_ref or not isinstance(payload, dict) or payload.get("tool_ref") != "web.search"
            or payload.get("arguments") != loads_strict_json(snapshot.jobs[0].calls[0].call.arguments_json)):
        raise TaskConflict("web_plan_invalid")
    if selection.mode == "review":
        if ledger.call_ref != call_ref or ledger.round_number != run.round.number:
            raise TaskConflict("web_review_changed")
        queries = ledger.queries
    remaining_pages = WEB_MAX_PAGES - len(ledger.seen)
    remaining_requests = min(WEB_MAX_REQUESTS - len(ledger.slots), remaining_pages)
    if len(queries) > remaining_requests or ledger.remaining_ms <= 0:
        return None
    batch = WebBatch(queries=queries, remaining_requests=remaining_requests, remaining_pages=remaining_pages,
                     seen=ledger.seen, remaining_ms=ledger.remaining_ms)
    await save(tx, run, ledger.changed(
        phase="claimed", queries=queries, step_ref=step_ref, round_number=run.round.number, call_ref=call_ref,
        expires_at=None,
    ))
    return batch


async def settle(tx: PostgresTransaction, run: TaskRun, *, step_ref: str, invocation_ref: str,
                 outcome: WebOutcome, success: bool, pages: tuple[str, ...], elapsed_ms: int,
                 credits: float | None, status: str | None, response_bytes: int | None) -> None:
    """W6 结算原槽。停止后可登记已经发生的事实，不得以此重开授权。"""
    selection, ledger = await load(tx, run)
    slot = next((item for item in ledger.slots if item.invocation_ref == invocation_ref), None)
    if slot is None or slot.step_ref != step_ref or ledger.round_number != run.round.number:
        raise TaskConflict("web_dispatch_missing")
    settled = Slot.model_validate({
        **dict(slot), "outcome": outcome, "success": success, "pages": pages, "elapsed_ms": elapsed_ms,
        "credits": credits, "status": status, "response_bytes": response_bytes,
    })
    if settled == slot:
        return
    if slot != ledger.slots[-1] or slot.outcome is not None or ledger.step_ref != step_ref:
        raise TaskConflict("web_settlement_conflict")
    pending = ((WEB_MAX_REQUESTS - len(ledger.slots)) if selection.mode == "auto" else
               (len(ledger.queries) - len(ledger.slots)))
    if len(ledger.seen) + len(pages) + pending > WEB_MAX_PAGES:
        raise TaskConflict("web_page_budget_exceeded")
    await save(tx, run, ledger.changed(slots=(*ledger.slots[:-1], settled)))


async def _release(tx: PostgresTransaction, run: TaskRun, step: TaskStep, selection: WebSelection,
                   ledger: Ledger, slots: tuple[Slot, ...], now: datetime) -> None:
    """W5 按原请求和词序独立重算摘要，追加步骤派发与占用额度在同一事务提交。"""
    index = len(slots)
    dispatch = step.dispatches[-1]
    if await invalid_reason(tx, run, selection, ledger, now):
        raise WebGrantClosed("web_dispatch_denied")
    if (ledger.phase != "claimed" or ledger.step_ref != step.step_ref or ledger.round_number != run.round.number
            or len(step.dispatches) != index + 1 or index >= len(ledger.queries)
            or len(ledger.slots) >= WEB_MAX_REQUESTS or len(ledger.seen) >= WEB_MAX_PAGES
            or ledger.remaining_ms <= 0 or any(not slot.success for slot in ledger.slots)
            or dispatch.kind is not ExternalCallKind.PLUGIN
            or dispatch.request_digest != web_request_digest(ledger.queries[index], selection.host)):
        raise TaskConflict("web_dispatch_denied")
    slot = Slot(step_ref=step.step_ref, invocation_ref=dispatch.invocation_ref, query=ledger.queries[index])
    await save(tx, run, ledger.changed(slots=(*ledger.slots, slot)))


def _verify_result(observation: TaskObservation, slots: tuple[Slot, ...], host: str | None) -> None:
    """逐项绑定已响应槽、站点、正文指纹和来源路径。候选也不得来自站外或失败词。"""
    payload = observation.result_payload
    if (payload is None or not isinstance(payload.value, dict) or not any(slot.success for slot in slots)
            or any(slot.outcome is None or slot.status in {"invalid", "unauthorized"} for slot in slots)):
        raise TaskConflict("web_result_unsettled")
    try:
        pages, candidates = validate_web_result(payload.value, host)
    except ValueError as error:
        raise TaskConflict("web_result_invalid") from error
    fingerprints: list[list[str]] = [[] for _ in slots]
    for item in (*pages, *candidates):
        index = item["query_index"]
        if index >= len(slots) or not slots[index].success:
            raise TaskConflict("web_result_invalid")
        if "text" in item:
            fingerprints[index].append(web_page_fingerprint(item["url"], item["text"]))
    if any(tuple(fingerprints[i]) != slot.pages for i, slot in enumerate(slots)):
        raise TaskConflict("web_result_mismatch")
    preview = web_preview(pages)
    rows = tuple(preview.pop("rows", []))
    status = observation.data.get("result_status")
    if (payload.contract_ref != SOURCE_RESULT_CONTRACT or payload.operation_id != "search"
            or status not in ("empty", "success", "degraded") or len(observation.artifacts) != 1
            or observation.source_refs != (payload.result_ref,)
            or observation.data != {**preview, "plugin_id": WEB_PLUGIN_ID, "result_status": status,
                                    "result_ref": payload.result_ref, "result_contract_ref": payload.contract_ref}):
        raise TaskConflict("web_result_preview_invalid")
    artifact = observation.artifacts[0]
    if (artifact.rows != rows or artifact.result_ref != payload.result_ref or artifact.actions
            or artifact.result_path != tuple(preview.get("result_path", []))):
        raise TaskConflict("web_result_preview_invalid")


async def save_step(tx: PostgresTransaction, run: TaskRun, step: TaskStep, original: TaskStep,
                    observation: TaskObservation | None, now: datetime) -> None:
    """W5 或 W7。无授权时只允许本地失败回执，无法注入成功观察或新增派发。"""
    success = observation is not None and observation.status == "success"
    if observation is not None and (observation.tool_ref != "web.search" or not success and observation.result_payload):
        raise TaskConflict("web_result_invalid")
    if web_selection(run) is None and not success and not step.dispatches:
        return
    selection, ledger = await load(tx, run)
    slots = tuple(slot for slot in ledger.slots if slot.step_ref == step.step_ref)
    if len(step.dispatches) != len(original.dispatches):
        if step.state != "dispatched" or not step.dispatches:
            raise TaskConflict("web_dispatch_invalid")
        await _release(tx, run, step, selection, ledger, slots, now)
        return
    if step.state == "dispatched":
        raise TaskConflict("web_dispatch_invalid")
    if observation is not None and (success or slots):
        # 失败回执也必须替换私有快照中的原结果，避免未采用正文进入下一轮模型输入。
        if (not run.runtime_state or tuple(slot.invocation_ref for slot in slots)
                != tuple(d.invocation_ref for d in step.dispatches)):
            raise TaskConflict("web_adoption_denied")
        snapshot = read_runtime_snapshot(run.runtime_state)
        root = snapshot.job(run.task_ref)
        if len(snapshot.jobs) != 1 or len(root.calls) != 1:
            raise TaskConflict("web_adoption_denied")
        record = root.calls[0]
        if (record.call.call_ref != ledger.call_ref or record.attempts != 1 or record.attempt_ref != step.step_ref
                or record.result is None or record.result.record_json != step.result_json
                or record.result.content_text != serialize_model_observation(observation)):
            raise TaskConflict("web_adoption_denied")
    if success and observation is not None:
        if await invalid_reason(tx, run, selection, ledger, now):
            raise WebGrantClosed("web_adoption_denied")
        if ledger.phase != "claimed" or ledger.step_ref != step.step_ref or ledger.round_number != run.round.number:
            raise TaskConflict("web_adoption_denied")
        _verify_result(observation, slots, selection.host)
    if ledger.phase == "claimed" and ledger.step_ref == step.step_ref:
        if (success and selection.mode == "auto" and len(slots) == len(ledger.queries)
                and all(slot.success for slot in slots) and ledger.remaining_ms > 0
                and len(ledger.slots) < WEB_MAX_REQUESTS and len(ledger.seen) < WEB_MAX_PAGES):
            changed = ledger.changed(phase="ready", step_ref=None, queries=(), call_ref=None)
        else:
            changed = (ledger.changed(phase="closed", reason="web_finished", step_ref=None)
                       if success else ledger.closed("web_interrupted", interrupted=True))
        await save(tx, run, changed)


async def seal_restored(tx: PostgresTransaction) -> None:
    """W9 仅在隔离还原事务内封闭旧许可，未结算的派发一律保守记为未知。"""
    for row in await tx.fetch_all("SELECT task_ref,ledger_json FROM app_core.task_web_authorizations"):
        ledger = Ledger.model_validate_json(row["ledger_json"])
        closed = ledger.closed("web_restored", interrupted=True)
        if closed != ledger:
            await tx.execute("UPDATE app_core.task_web_authorizations SET ledger_json=%s WHERE task_ref=%s",
                             (closed.model_dump_json(), row["task_ref"]))


async def validate_records(tx: PostgresTransaction, run: TaskRun, steps: dict[str, TaskStep],
                           observations: dict[str, TaskObservation]) -> None:
    """恢复审计从原步骤复核每个登记槽；不得据费用、计数或旧许可重建证据。"""
    if web_selection(run) is None or run.state is TaskState.REVOKED:
        return
    selection, ledger = await load(tx, run)
    if (ledger.phase == "review" and (
            run.state is not TaskState.WAITING_INPUT or run.reason != REVIEW or selection.mode != "review")
            or ledger.phase == "claimed" and run.state is not TaskState.RUNNING
            or ledger.phase in {"review", "approved", "claimed"} and ledger.round_number != run.round.number
            or ledger.phase != "closed" and run.state in {TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELLED}):
        raise ValueError("web_ledger_state_invalid")
    dispatches: list[tuple[str, str, ExternalCallKind, str]] = []
    for step in steps.values():
        if step.kind != "tool":
            continue
        body = loads_strict_json(step.input_json)
        if not isinstance(body, dict) or body.get("tool_ref") != "web.search":
            continue
        dispatches.extend((step.step_ref, d.invocation_ref, d.kind, d.request_digest) for d in step.dispatches)
        observation = observations.get(step.step_ref)
        if observation is not None and observation.status == "success":
            _verify_result(observation, tuple(s for s in ledger.slots if s.step_ref == step.step_ref), selection.host)
    if dispatches != [(s.step_ref, s.invocation_ref, ExternalCallKind.PLUGIN,
                       web_request_digest(s.query, selection.host)) for s in ledger.slots]:
        raise ValueError("web_ledger_mismatch")
