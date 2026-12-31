"""同一会话库内的任务事务；外呼登记、结果与状态在一个短事务内采用。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Literal

from pydantic import JsonValue, TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.runtime.model_configuration import TaskModelBinding
from agent_contracts.tasks.models import TaskQuestionResponse, TaskUserInput, validate_question_answer
from agent_contracts.tasks.sources import TaskSourceBinding, unique_task_source_bindings
from agent_runtime.state import JobStatus
from app.application.agents.directory import AgentError
from app.application.auth.task_identity_models import TaskWorkbenchUploadGrant
from app.application.conversation.limits import ConversationServiceLimits
from app.application.model_configuration.service import ModelConfigurationService
from app.application.tasks import runtime_snapshot
from app.application.tasks.answer_stream import AnswerStreamHead, AnswerStreamPage
from app.application.tasks.attachment_access import reset_reading
from app.application.tasks.delegation import delegation_anchor_ref
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskConflict,
    TaskContinuationNotAdmitted,
    TaskLeaseLost,
    TaskNotFound,
)
from app.application.tasks.foreground import TaskForeground, decision_metadata, end_task, is_chat_root, is_parallel_root
from app.application.tasks.history import SOURCE_BINDING as _BINDING
from app.application.tasks.history import decode_task_source_bindings
from app.application.tasks.history_views import TaskHistoryEvents, TaskHistoryPage
from app.application.tasks.inputs import input_materials, require_input_target
from app.application.tasks.materials import AttachmentSelection
from app.application.tasks.models import (
    ExecutionRound,
    TaskAttachmentInput,
    TaskContinuationReceipt,
    TaskControlAction,
    TaskControlDecision,
    TaskInputReceipt,
    TaskMessageCommit,
    TaskOwner,
    TaskProgressEvent,
    TaskProgressSnapshot,
    TaskRoundSnapshot,
    TaskRun,
    TaskState,
    TaskStep,
)
from app.application.tasks.observation_references import validate_reread_step
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.ports import TaskReadGuard
from app.application.tasks.reasons import TASK_RECOVERY_REASONS
from app.application.tasks.tool_results import ToolResultLocation
from app.application.tasks.upload_questions import UPLOAD_WAIT_REASONS, UploadQuestionState
from app.application.tasks.web_authorization import WebBatch, WebGrant, WebOutcome, web_selection
from app.infrastructure.agent_directory import admit_agent
from app.infrastructure.app_schema import validate_current_schema
from app.infrastructure.attachment_claims import claim_attachments
from app.infrastructure.collaboration_store import link_branch
from app.infrastructure.erasure_obligations import record_task_erasure
from app.infrastructure.model_configuration import resolve_admission
from app.infrastructure.postgres import PostgresDatabase, PostgresRow, PostgresTransaction, utc_microseconds
from app.infrastructure.postgres.values import required_record_integer, required_record_text
from app.infrastructure.task_locks import (
    lock_conversation,
    lock_knowledge_projection,
    lock_task_admission,
    lock_task_context,
)
from app.infrastructure.task_metadata_sql import (
    CONVERSATION_SQL,
    TASK_CONVERSATION_SQL,
    TASK_USER_MESSAGE_SQL,
    USER_MESSAGE_SQL,
)
from app.infrastructure.task_store import web
from app.infrastructure.task_store.answer_stream import (
    append_answer,
    begin_answer,
    read_answer,
    read_answer_head,
    reset_answer,
    settle_answer,
)
from app.infrastructure.task_store.history_reads import read_event_history, read_round_history
from app.infrastructure.task_store.knowledge_revocations import require_current_knowledge_bindings
from app.infrastructure.task_store.plugin_sources import validate_plugin_sources
from app.infrastructure.task_store.query_indexes import (
    TASK_TIMESTAMP_ORDER_FUNCTION,
    task_directory_order_expression,
)
from app.infrastructure.task_store.rows import (
    ROUND_SNAPSHOT_BODY_FIELDS,
    STEP_RESULT_METADATA_COLUMNS,
    load_task_json_object,
    outcome_from_json,
    outcome_payload,
    project_knowledge_operations,
    receipt_from_json,
    round_from_json,
    round_payload,
    step_from_row,
    step_payload,
    step_result_presence,
    task_from_row,
    task_payload,
    task_snapshot_errors,
)
from app.infrastructure.task_store.validation import validate_task_run, validate_task_step_result
from app.schemas.agents import AgentIdentity
from app.schemas.collaboration import BranchSummary
from app.schemas.model_configuration import ModelProfileSelection

type MessageWriter = Callable[[PostgresTransaction, TaskOwner, TaskMessageCommit], Awaitable[None]]
_TERMINAL = frozenset({TaskState.COMPLETED, TaskState.CANCELLED, TaskState.REVOKED, TaskState.FAILED})
_MODEL_BINDING = TypeAdapter(TaskModelBinding)
_USER_INPUT = TypeAdapter(TaskUserInput)
_SOURCE_BINDING_COLUMNS = (
    STEP_RESULT_METADATA_COLUMNS
    + ",CASE WHEN ((step_json)::json #>> '{kind}') IN ('tool','delegation') "
    "AND json_typeof((step_json)::json -> 'result_json')='string' THEN "
    "COALESCE(((step_json::json ->> 'result_json')::json -> 'source_bindings')::text,'null') END AS bindings"
)


async def close_unadopted_steps(
    connection: PostgresTransaction, run: TaskRun, now: datetime, *, parent_refs: set[str | None] | None = None
) -> None:
    """只读步骤元数据并闭合未采用状态，保留原输入与结果；只有模型零派发才是已知未执行。"""
    rows = await connection.fetch_all(
        (
            "SELECT task_ref,round_number,sequence,step_ref,app_core.patch_json_fields("
            "step_json,ARRAY['input_json','result_json'],ARRAY['\"{}\"','null']) AS step_json "
            "FROM agent_task_steps WHERE task_ref=%s AND round_number=%s AND "
            "((step_json)::json #>> '{state}')='dispatched'"
        ),
        (run.task_ref, run.round.number),
    )
    for row in rows:
        step = step_from_row(row)
        if step.round_number != run.round.number or step.state != "dispatched":
            continue
        if parent_refs is not None and step.parent_step_ref not in parent_refs:
            continue
        closed = step.interrupted(now)
        await connection.execute(
            "UPDATE agent_task_steps SET step_json=app_core.patch_json_fields(step_json,"
            "ARRAY['state','updated_at','error_code'],ARRAY[%s,%s,%s]) WHERE task_ref=%s AND sequence=%s",
            (dumps_canonical_json(closed.state),
             dumps_canonical_json(closed.model_dump(mode="json")["updated_at"]),
             dumps_canonical_json(closed.error_code), run.task_ref, step.sequence),
        )


_OWNER = "t.owner_source=%s AND t.owner_namespace=%s AND t.principal_id=%s"
_INPUT_REFS = TypeAdapter(tuple[str, ...])
_VISIBLE_CONVERSATION = (
    f"(({TASK_CONVERSATION_SQL}) IS NULL OR "
    "EXISTS (SELECT 1 FROM conversations c WHERE "
    "c.authorization_space_ref=t.owner_namespace AND "
    f"c.conversation_id=({TASK_CONVERSATION_SQL}) "
    "AND c.deleted_at IS NULL))"
)
_JOIN = " FROM agent_tasks t JOIN agent_task_rounds r ON r.task_ref=t.task_ref AND " "r.round_number=t.current_round "
_CHAT_ROOT = ("(t.payload_json::json #>> '{metadata,parallel}') IS DISTINCT FROM 'true' AND "
              f"t.request_key=({TASK_CONVERSATION_SQL}) || ':' || "
              f"({TASK_USER_MESSAGE_SQL})")


def _owner(owner: TaskOwner) -> tuple[str, str, str]:
    """来源、命名空间和主体共同限定任务访问，不能只凭主体标识定位。"""
    return (owner.source, owner.namespace, owner.principal_id)


def _select(*, metadata_only: bool = False) -> str:
    """元数据查询在 PostgreSQL 内移除派生正文，权限检查前不把正文读入进程。"""
    if not metadata_only:
        return "SELECT t.*,r.round_json" + _JOIN
    return (
        "SELECT t.task_ref,t.owner_source,t.owner_namespace,t.principal_id,t.request_"
        "key,t.input_digest,t.state,t.revision,t.current_round,t.claim_ref,t.lease_ex"
        "pires_at,app_core.task_metadata_projection(t.payload_json) AS "
        "payload_json,r.round_json"
    ) + _JOIN


async def _reserve_capacity(
    connection: PostgresTransaction, run: TaskRun, limits: ConversationServiceLimits,
) -> None:
    """同账号跨窗口、跨会话串行统计活动根任务。插入与既有任务收束同一事务，无独立扣减记录。"""
    conversation_id = run.conversation_id
    if not isinstance(conversation_id, str):
        return
    if not limits.workbench_conversation_active_tasks:
        if is_parallel_root(run):
            raise AgentError("parallel_unavailable", 409)
        return
    await connection.lock("workbench-task-capacity", run.owner.principal_id)
    row = await connection.fetch_one(
        "SELECT count(*) AS total,count(*) FILTER (WHERE owner_namespace=%s "
        f"AND {CONVERSATION_SQL}=%s) AS in_conversation "
        "FROM agent_tasks WHERE owner_source='workbench' AND principal_id=%s "
        "AND state IN ('queued','running','waiting_input')",
        (run.owner.namespace, conversation_id, run.owner.principal_id),
    )
    assert row is not None
    if row["in_conversation"] >= limits.workbench_conversation_active_tasks:
        raise AgentError("parallel_conversation_full", 409)
    if row["total"] >= limits.workbench_account_active_tasks:
        raise AgentError("parallel_account_full", 409)


async def _foreground(connection: PostgresTransaction, owner: TaskOwner, conversation_id: str) -> TaskForeground:
    """完整受理链先核消息身份，正常会话只载入最近一项的安全元数据。"""
    rows = await connection.fetch_all(
        "WITH ordered AS (SELECT t.task_ref,"
        "bool_and(m.message_sequence IS NOT NULL) OVER () AS proven,"
        "row_number() OVER (ORDER BY m.message_sequence DESC NULLS FIRST) AS position "
        "FROM agent_tasks t LEFT JOIN messages m ON m.authorization_space_ref=t.owner_namespace "
        f"AND m.conversation_id={TASK_CONVERSATION_SQL} "
        f"AND m.message_id={TASK_USER_MESSAGE_SQL} AND m.role='user' "
        "WHERE " + _OWNER + f" AND {TASK_CONVERSATION_SQL}=%s AND " + _CHAT_ROOT
        + " AND NOT (t.state='cancelled' AND t.payload_json::json #>> '{reason}'='task_superseded' "
        "AND t.payload_json::json #>> '{metadata,control_decision,successor_task_ref}' IS NOT NULL)) "
        + _select(metadata_only=True).replace("SELECT t.task_ref", "SELECT o.proven,t.task_ref", 1)
        + "JOIN ordered o ON o.task_ref=t.task_ref WHERE o.position=1 OR "
        "(NOT o.proven AND t.state IN ('queued','running','waiting_input')) ORDER BY o.position",
        (*_owner(owner), conversation_id),
    )
    if not rows:
        return TaskForeground()
    runs = tuple(task_from_row(row, metadata_only=True) for row in rows)
    return TaskForeground(latest=runs[0]) if rows[0]["proven"] else TaskForeground(unresolved=runs)


async def _require_foreground(connection: PostgresTransaction, run: TaskRun) -> None:
    """只有可证明的当前前台可以领取、继续或补答；独立作业沿用自身控制身份。"""
    if not is_chat_root(run):
        return
    if is_parallel_root(run):
        # 事务中仍要求任务与原用户消息真实关联。只解除对另一项最新任务的依赖。
        message = await connection.fetch_one(
            "SELECT 1 FROM messages WHERE authorization_space_ref=%s AND conversation_id=%s "
            "AND message_id=%s AND role='user'",
            (run.owner.namespace, run.require_conversation_id(), run.user_message_id),
        )
        if message is None:
            raise TaskConflict("task_message_binding_invalid")
        return
    current = await _foreground(connection, run.owner, run.require_conversation_id())
    if current.unresolved or current.current is None or current.current.task_ref != run.task_ref:
        raise TaskConflict("task_foreground_changed")


async def _get(
    connection: PostgresTransaction,
    owner: TaskOwner,
    task_ref: str,
    *,
    metadata_only: bool = False,
    expected_revision: int | None = None,
    visible_conversation_only: bool = False,
) -> TaskRun:
    """先在 SQL 中限定 owner；公开正文还必须在同一快照中核原会话可见。"""
    visibility = " AND " + _VISIBLE_CONVERSATION if visible_conversation_only else ""
    query = _select(metadata_only=metadata_only) + "WHERE t.task_ref=%s AND " + _OWNER + visibility
    parameters: tuple[str | int, ...] = (task_ref, *_owner(owner))
    if expected_revision is not None:
        query += " AND t.revision=%s"
        parameters += (expected_revision,)
    row = await connection.fetch_one(query, parameters)
    if row is None:
        if (
            expected_revision is not None
            and await connection.fetch_one(
                "SELECT 1 FROM agent_tasks t WHERE t.task_ref=%s AND " + _OWNER + visibility, (task_ref, *_owner(owner))
            )
            is not None
        ):
            raise TaskConflict("task_read_revision_changed")
        raise TaskNotFound("task_not_found")
    return task_from_row(row, metadata_only=metadata_only)


async def _bindings(
    connection: PostgresTransaction, owner: TaskOwner, task_ref: str, *, through_round: int | None = None
) -> tuple[TaskSourceBinding, ...]:
    """同一事务核原步骤结果元数据并提取完成观察的来源定位，不载入观察正文。"""
    scope = " AND s.round_number<=%s" if through_round is not None else ""
    parameters = (task_ref, *_owner(owner), *((through_round,) if through_round is not None else ()))
    rows = await connection.fetch_all(
        (
            "SELECT s.round_number,(((s.step_json)::json #>> '{round_number}'))::bigint "
            "AS recorded_round, " + _SOURCE_BINDING_COLUMNS + " FROM agent_task_steps s JOIN agent_tasks t "
            "ON t.task_ref=s.task_ref WHERE t.task_ref=%s AND "
        )
        + _OWNER
        + scope
        + " ORDER BY s.sequence",
        parameters,
    )
    decoded: dict[str, TaskSourceBinding] = {}
    bindings: list[TaskSourceBinding] = []
    with task_snapshot_errors():
        for row in rows:
            if row["recorded_round"] != row["round_number"]:
                raise ValueError("task_binding_round_mismatch")
            values = _source_bindings_from_row(row, decoded=decoded)
            if values is not None:
                bindings.extend(values)
    return tuple(bindings)


def _source_bindings_from_row(
    row: PostgresRow, *, decoded: dict[str, TaskSourceBinding] | None = None,
) -> tuple[TaskSourceBinding, ...] | None:
    """合法未采用、错误或撤权记录没有观察；完整空来源观察仍保留其步骤身份。"""
    if not step_result_presence(row) or row["kind"] not in {"tool", "delegation"}:
        return None
    return decode_task_source_bindings(
        loads_strict_json(required_record_text(row["bindings"], "task_step.source_bindings")), decoded=decoded,
    )


async def revocation_metadata(connection: PostgresTransaction, run: TaskRun) -> dict[str, JsonValue]:
    """擦除步骤前把规范来源身份并入既有继承绑定，保留后续治理定位而不保留观察正文。"""
    inherited = run.inherited_bindings
    bindings = unique_task_source_bindings((*inherited, *await _bindings(connection, run.owner, run.task_ref)))
    metadata = {key: value for key, value in run.metadata.items() if key not in {"history", "web_selection_v1"}}
    metadata["inherited_bindings"] = [_BINDING.dump_python(value, mode="json") for value in bindings]
    return metadata


async def require_current_task_projections(
    connection: PostgresTransaction, *, namespace: str, conversation_id: str, references: Iterable[tuple[str, int]]
) -> None:
    """消息冻结与提交共用写事务检查原任务轮；撤权后迟到的正文投影不能重新落库。"""
    if not connection.in_transaction:
        raise RuntimeError("任务投影核对必须属于正文写事务")
    for task_ref, number in set(references):
        row = await connection.fetch_one(
            _select(metadata_only=True)
            + (
                f"WHERE t.task_ref=%s AND t.owner_namespace=%s AND ({TASK_CONVERSATION_SQL})=%s"
            ),
            (task_ref, namespace, conversation_id),
        )
        if row is None:
            raise TaskAuthorizationDenied("task_projection_unavailable")
        run = task_from_row(row, metadata_only=True)
        if (
            run.state is TaskState.REVOKED
            or (await _read_round_snapshot(connection, task_ref, number, metadata_only=True)).state is TaskState.REVOKED
        ):
            raise TaskAuthorizationDenied("task_projection_revoked")


async def _verify_read_guard(
    connection: PostgresTransaction,
    guard: TaskReadGuard,
    *,
    allow_revoked_metadata: bool = False,
    round_number: int | None = None,
) -> TaskRun:
    """正文读取前核 owner、来源和轮次；详情可只返回已经擦除正文的撤权元数据。"""
    if not guard.permits(round_number):
        raise TaskConflict("task_read_scope_mismatch")
    inspected = guard.inspected
    current = await _get(
        connection, inspected.owner, inspected.task_ref, metadata_only=True, visible_conversation_only=True
    )
    if current.state is TaskState.REVOKED:
        if allow_revoked_metadata:
            return current
        raise TaskConflict("task_revoked")
    if not guard.matches(
        current, await _bindings(connection, inspected.owner, inspected.task_ref, through_round=guard.through_round)
    ):
        raise TaskConflict("task_read_authorization_changed")
    return current


async def _read_round_snapshot(
    connection: PostgresTransaction, task_ref: str, round_number: int, *, metadata_only: bool = False
) -> TaskRoundSnapshot:
    """核原轮次快照身份；投影授权只在 SQL 中取得安全元数据，正文读取仍校验完整结果。"""
    projection = "app_core.project_json_fields(outcome_json,%s::text[])" if metadata_only else "outcome_json"
    parameters = ((sorted(ROUND_SNAPSHOT_BODY_FIELDS), task_ref, round_number)
                  if metadata_only else (task_ref, round_number))
    row = await connection.fetch_one(
        f"SELECT {projection} AS outcome_json FROM agent_task_rounds WHERE task_ref=%s AND round_number=%s",
        parameters,
    )
    if row is None:
        raise TaskNotFound("task_round_not_found")
    return outcome_from_json(row["outcome_json"], task_ref=task_ref,
                             round_number=round_number, metadata_only=metadata_only)


async def _replace(connection: PostgresTransaction, run: TaskRun, expected_revision: int) -> TaskRun:
    """当前任务与本轮预算一起保存；任何后续步骤失败使整个事务回滚。"""
    run = runtime_snapshot.close_runtime_snapshot(run)
    updated = TaskRun.model_validate_json(
        dumps_canonical_json(run.model_copy(update={"revision": expected_revision + 1}).model_dump(mode="json"))
    )
    validate_task_run(updated)
    cursor = await connection.execute(
        (
            "UPDATE agent_tasks SET state=%s,revision=%s,current_round=%s,claim_ref=%s,le"
            "ase_expires_at=%s,payload_json=%s WHERE task_ref=%s AND owner_source=%s AND "
            "owner_namespace=%s AND principal_id=%s AND revision=%s"
        ),
        (
            updated.state.value,
            updated.revision,
            updated.round.number,
            updated.claim_ref,
            None if updated.lease_expires_at is None else utc_microseconds(updated.lease_expires_at),
            task_payload(updated),
            updated.task_ref,
            *_owner(updated.owner),
            expected_revision,
        ),
    )
    if cursor != 1:
        raise TaskConflict("task_revision_conflict")
    await connection.execute(
        (
            "INSERT INTO agent_task_rounds(task_ref,round_number,round_json,outcome_json)"
            " VALUES (%s,%s,%s,%s) ON CONFLICT(task_ref,round_number) DO UPDATE SET "
            "round_json=excluded.round_json,outcome_json=excluded.outcome_json"
        ),
        (updated.task_ref, updated.round.number, round_payload(updated.round), outcome_payload(updated)),
    )
    if updated.state in _TERMINAL or (
        updated.state is TaskState.WAITING_INPUT and updated.reason not in {"user_input", web.REVIEW}
    ):
        await web.close(connection, updated)
    await settle_answer(connection, updated)
    return updated


async def _patch_execution_metadata(
    connection: PostgresTransaction, current: TaskRun, *, now: datetime,
    reason: str | None, lease_expires_at: datetime | None,
) -> TaskRun:
    """已锁定任务只更新租约及恢复标量，原轮与全部正文留在数据库中。"""
    deadline = min(current.lease_expires_at or current.round.deadline_at, current.round.deadline_at)
    connection.limit_deadline(monotonic() + (deadline - now).total_seconds())
    updated = current.model_copy(update={
        "revision": current.revision + 1, "updated_at": now, "reason": reason,
        "lease_expires_at": lease_expires_at,
    })
    validate_task_run(updated)
    fields = updated.model_dump(mode="json", include={"revision", "updated_at", "reason", "lease_expires_at"})
    values = tuple(dumps_canonical_json(fields[name]) for name in ("revision", "updated_at", "reason"))
    affected = await connection.execute(
        "UPDATE agent_tasks SET revision=%s,lease_expires_at=%s,"
        "payload_json=app_core.patch_json_fields(payload_json,"
        "ARRAY['revision','updated_at','reason','lease_expires_at'],ARRAY[%s,%s,%s,%s]) "
        "WHERE task_ref=%s AND owner_source=%s AND owner_namespace=%s AND principal_id=%s "
        "AND revision=%s AND claim_ref IS NOT DISTINCT FROM %s",
        (updated.revision, None if lease_expires_at is None else utc_microseconds(lease_expires_at),
         *values, dumps_canonical_json(fields["lease_expires_at"]),
         current.task_ref, *_owner(current.owner), current.revision, current.claim_ref),
    )
    if affected != 1:
        raise TaskConflict("task_revision_conflict")
    affected = await connection.execute(
        "UPDATE agent_task_rounds SET outcome_json=app_core.patch_json_fields(outcome_json,"
        "ARRAY['revision','updated_at','reason'],ARRAY[%s,%s,%s]) WHERE task_ref=%s AND round_number=%s",
        (*values, current.task_ref, current.round.number),
    )
    if affected != 1:
        raise ValueError("task_round_snapshot_missing")
    return updated


async def _settle_execution_state(
    connection: PostgresTransaction, current: TaskRun, *,
    state: Literal[TaskState.QUEUED, TaskState.WAITING_INPUT, TaskState.CANCELLED], now: datetime,
    reason: str | None = None, successor: str | None = None,
) -> TaskRun:
    """未重新核权时只结算状态；正文留在数据库，执行快照与步骤、草稿一起收束。"""
    closing = state is TaskState.CANCELLED
    # 协作分支由图决定失败后的重做与缺项。只有真正的追问才保留待答名额。
    branch_failed = (state is TaskState.WAITING_INPUT and reason != "round_amended"
                     and current.receipt is not None)
    settled = end_task(current, now, successor=successor) if closing else current.model_copy(update={
        "state": TaskState.FAILED if branch_failed else state, "claim_ref": None,
        "lease_expires_at": None, "reason": reason, "updated_at": now,
    })
    updated = TaskRun.model_validate_json(dumps_canonical_json(
        settled.model_copy(update={"revision": current.revision + 1}).model_dump(mode="json")))
    instant_json = dumps_canonical_json(updated.model_dump(mode="json")["updated_at"])
    reason_json = dumps_canonical_json(updated.reason)
    await close_unadopted_steps(connection, current, now)
    # 与 close_runtime_snapshot 一致，仅收束运行中的成员。已结算的根任务保留原工具回执，
    # 即使应用仍需等待用户确认结果未知的操作，也不能改写私有终态或清掉与回执配对的结果。
    changed = await connection.execute(
        """
        UPDATE agent_tasks SET state=%s,revision=%s,claim_ref=NULL,lease_expires_at=NULL,
          payload_json=app_core.patch_json_fields(payload_json,
            ARRAY['state','revision','claim_ref','lease_expires_at','reason','updated_at','runtime_state','metadata'],
            ARRAY[%s,%s,'null','null',%s,%s,
              CASE WHEN %s THEN 'null' WHEN %s AND payload_json::json->>'runtime_state' IS NOT NULL THEN (
                SELECT to_json(app_core.patch_json_fields(payload_json::json->>'runtime_state',
                  ARRAY['jobs'],ARRAY['[' || string_agg(
                    CASE
                      WHEN job.value->>'status'='running'
                        AND job.value->>'job_ref'=(payload_json::json->>'runtime_state')::json->>'root_ref'
                      THEN app_core.patch_json_fields(job.value::text,
                        ARRAY['status','outcome_json','reason'],ARRAY['"blocked"','null',%s])
                      WHEN job.value->>'status'='running'
                      THEN app_core.patch_json_fields(job.value::text,
                        ARRAY['status','outcome_json','reason'],ARRAY['"cancelled"','null','"parent_closed"'])
                      ELSE job.value::text
                    END,',' ORDER BY job.ordinality) || ']']))::text
                FROM json_array_elements((payload_json::json->>'runtime_state')::json->'jobs')
                  WITH ORDINALITY AS job(value,ordinality)
              ) ELSE (payload_json::json->'runtime_state')::text END,
              CASE WHEN %s THEN (
                SELECT '{' || string_agg(to_json(field.key)::text || ':' || field.value::text,
                                        ',' ORDER BY field.key COLLATE "C") || '}' FROM (
                  SELECT * FROM json_each(payload_json::json->'metadata')
                  WHERE key NOT IN ('control_revision','control_decision')
                  UNION ALL SELECT * FROM json_each(%s::json)
                ) AS field
              )
              ELSE (payload_json::json->'metadata')::text END])
        WHERE task_ref=%s AND owner_source=%s AND owner_namespace=%s AND principal_id=%s AND revision=%s
          AND (payload_json::json->>'runtime_state' IS NULL OR (
            json_typeof(payload_json::json->'runtime_state')='string'
            AND json_typeof((payload_json::json->>'runtime_state')::json->'root_ref')='string'
            AND (payload_json::json->>'runtime_state')::json->>'root_ref'=task_ref
            AND (
              SELECT count(*) FILTER (WHERE job.value->>'job_ref'=task_ref
                                       AND job.value->>'parent_ref' IS NULL)=1
                AND count(*)=count(DISTINCT (job.value->>'job_ref') COLLATE "C")
                AND bool_and(json_typeof(job.value)='object'
                  AND json_typeof(job.value->'job_ref')='string' AND job.value->>'job_ref'<>'')
              FROM json_array_elements((payload_json::json->>'runtime_state')::json->'jobs') AS job
            )
          ))
        """,
        (updated.state.value, updated.revision, dumps_canonical_json(updated.state.value),
         dumps_canonical_json(updated.revision), reason_json, instant_json, closing or branch_failed,
         updated.state is TaskState.WAITING_INPUT, reason_json, closing, dumps_canonical_json({
             "control_revision": updated.metadata.get("control_revision"),
             "control_decision": updated.metadata.get("control_decision"),
         }),
         current.task_ref, *_owner(current.owner), current.revision),
    )
    if changed != 1:
        raise ValueError("task_runtime_identity_invalid")
    await connection.execute(
        "UPDATE agent_task_rounds SET outcome_json=app_core.patch_json_fields(outcome_json,"
        "ARRAY['state','revision','reason','updated_at'],ARRAY[%s,%s,%s,%s]) "
        "WHERE task_ref=%s AND round_number=%s",
        (dumps_canonical_json(updated.state.value), dumps_canonical_json(updated.revision),
         reason_json, instant_json, current.task_ref, current.round.number),
    )
    await web.close(connection, updated, "web_interrupted", recovering=updated.state is TaskState.QUEUED)
    await settle_answer(connection, updated)
    return await _get(connection, current.owner, current.task_ref, metadata_only=True)


def _check_same_round(current: TaskRun, changed: TaskRun) -> None:
    """普通保存只增加本轮消耗，不能改受理模型快照、原截止、额度、工具合同或请求。"""
    immutable = (
        "task_ref",
        "owner",
        "request_key",
        "input_digest",
        "goal",
        "created_at",
        "model_binding",
        "metadata",
        "source_scope",
        "user_inputs",
    )
    if any(getattr(current, name) != getattr(changed, name) for name in immutable):
        raise TaskConflict("task_admission_immutable")
    round_fields = (
        "number", "started_at", "deadline_at", "timeout_seconds", "limits", "execution_identity", "tool_catalog_json",
        "time_calibration",
    )
    if any(getattr(current.round, name) != getattr(changed.round, name) for name in round_fields):
        raise TaskConflict("task_round_immutable")
    if changed.updated_at < current.updated_at:
        raise TaskConflict("task_time_reversed")
    for name in ("model_calls", "tool_calls", "delegation_tasks"):
        if getattr(changed.round, name) < getattr(current.round, name):
            raise TaskConflict("task_budget_reduced")
    if changed.lease_expires_at is not None and changed.lease_expires_at > current.round.deadline_at:
        raise TaskConflict("task_lease_exceeds_deadline")


async def _save_step(connection: PostgresTransaction, run: TaskRun, step: TaskStep,
                     *, now: datetime | None = None) -> None:
    """执行步骤记录开始及结果，核验类控制结果可直接完成；原身份和终态不可改写。"""
    step = TaskStep.model_validate_json(dumps_canonical_json(step.model_dump(mode="json")))
    observation = validate_task_step_result(step)
    inherited = run.inherited_bindings
    result_original = await validate_plugin_sources(connection, run, step, observation, run.round, inherited)
    if observation is not None:
        await require_current_knowledge_bindings(connection, observation.source_bindings)
    payload = load_task_json_object(step.input_json, field_name="task_step.input", canonical=False)
    is_web = step.kind == "tool" and payload.get("tool_ref") == "web.search"
    if not is_web and observation is not None and observation.tool_ref == "web.search" and not observation.reread_of:
        raise TaskConflict("web_plan_invalid")
    if step.task_ref != run.task_ref or step.round_number != run.round.number:
        raise TaskConflict("task_step_scope_mismatch")
    known_steps: dict[str, TaskStep | None] = {}

    async def lookup(reference: str) -> TaskStep | None:
        """在本次事务内，每个原观察或父委派只读取一次。"""
        if reference not in known_steps:
            saved = await connection.fetch_one(
                "SELECT * FROM agent_task_steps WHERE task_ref=%s AND step_ref=%s", (run.task_ref, reference)
            )
            known_steps[reference] = None if saved is None else step_from_row(saved)
        return known_steps[reference]

    try:
        await validate_reread_step(
            step, steps=lookup, source_scope=run.source_scope, maximum_depth=run.round.limits.delegation_depth,
            observations={} if observation is None else {step.step_ref: observation},
            inherited_bindings=inherited, result_original=result_original,
        )
    except ValueError:
        raise TaskConflict("task_reread_invalid") from None
    previous = await connection.fetch_one(
        "SELECT * FROM agent_task_steps WHERE task_ref=%s AND sequence=%s", (run.task_ref, step.sequence)
    )
    if previous is None:
        last_row = await connection.fetch_one(
            ("SELECT COALESCE(pg_catalog.max(sequence),0) AS last FROM agent_task_steps " "WHERE task_ref=%s"),
            (run.task_ref,),
        )
        assert last_row is not None
        last = last_row["last"]
        initial_states = {"dispatched", "completed"} if step.kind == "validation" else {"dispatched"}
        if step.sequence != last + 1 or step.state not in initial_states or step.dispatches:
            raise TaskConflict("task_step_initial_record_invalid")
        if (
            step.parent_step_ref is not None
            and await connection.fetch_one(
                "SELECT 1 FROM agent_task_steps WHERE task_ref=%s AND step_ref=%s", (run.task_ref, step.parent_step_ref)
            )
            is None
        ):
            raise TaskConflict("task_step_parent_missing")
        await connection.execute(
            (
                "INSERT INTO agent_task_steps(task_ref,sequence,round_number,step_ref,step_js"
                "on) VALUES (%s,%s,%s,%s,%s)"
            ),
            (run.task_ref, step.sequence, step.round_number, step.step_ref, step_payload(step)),
        )
        return
    original = step_from_row(previous)
    if original == step:
        if is_web and step.state == "dispatched" and step.dispatches:
            raise TaskConflict("web_dispatch_duplicate")
        return
    fixed = ("task_ref", "round_number", "sequence", "step_ref", "kind", "created_at", "parent_step_ref", "input_json")
    if any(getattr(original, name) != getattr(step, name) for name in fixed):
        raise TaskConflict("task_step_identity_immutable")
    if step.dispatches[: len(original.dispatches)] != original.dispatches:
        raise TaskConflict("task_dispatch_identity_immutable")
    if any((step.model_usage.get(key) != value for key, value in original.model_usage.items())):
        raise TaskConflict("task_model_usage_receipt_immutable")
    if original.state != "dispatched" or step.state not in {"dispatched", "completed", "unknown"}:
        raise TaskConflict("task_step_result_immutable")
    if step.state == "dispatched" and (
        len(step.dispatches) <= len(original.dispatches)
        and len(step.model_usage) <= len(original.model_usage)
        or step.result_json != original.result_json
        or step.error_code != original.error_code
    ):
        raise TaskConflict("task_dispatch_append_required")
    refs = [dispatch.invocation_ref for dispatch in step.dispatches]
    if len(refs) != len(set(refs)):
        raise TaskConflict("task_dispatch_reference_duplicate")
    for dispatch in step.dispatches[len(original.dispatches) :]:
        duplicate = await connection.fetch_one(
            (
                "SELECT 1 FROM agent_task_steps s,json_array_elements((((s.step_json)::json "
                "#>> '{dispatches}'))::json) d WHERE s.task_ref=%s AND s.sequence!=%s AND "
                "((d.value)::json #>> '{invocation_ref}')=%s LIMIT 1"
            ),
            (step.task_ref, step.sequence, dispatch.invocation_ref),
        )
        if duplicate is not None:
            raise TaskConflict("task_dispatch_reference_duplicate")
    if step.updated_at < original.updated_at:
        raise TaskConflict("task_step_time_reversed")
    if is_web:
        await web.save_step(connection, run, step, original, observation, now or run.updated_at)
    await connection.execute(
        "UPDATE agent_task_steps SET step_json=%s WHERE task_ref=%s AND sequence=%s",
        (step_payload(step), run.task_ref, step.sequence),
    )


class PostgresTaskStore:
    """通过已配置的共享 PostgreSQL 数据库执行任务事务，不创建数据库或自行迁移结构。"""

    def __init__(
        self,
        database: PostgresDatabase,
        *,
        clock: Callable[[], datetime] | None = None,
        message_writer: MessageWriter | None = None,
        model_configuration: ModelConfigurationService | None = None,
        limits: ConversationServiceLimits | None = None,
    ) -> None:
        """共享连接退出时提交或回滚；可注入时钟用于取得写锁后的真实期限检查。"""
        self._database = database
        self._connect = database.transaction
        self._clock = clock or (lambda: datetime.now(UTC))
        self._message_writer = message_writer
        self._model_configuration = model_configuration
        self._limits = limits or ConversationServiceLimits()
        self.binds_model_on_admission = model_configuration is not None

    async def astart(self) -> None:
        """任务与会话共享一个结构版本，启动不扫描或改写业务记录。"""
        await validate_current_schema(self._database)

    async def aclose(self) -> None:
        """连接池归应用生命周期所有。"""

    async def admit(self, run: TaskRun, *, message: TaskMessageCommit | None = None,
                    expected_control_version: str | None = None,
                    model_profile: ModelProfileSelection | None = None,
                    selected_task_ref: str | None = None) -> TaskRun:
        """同一归属与请求键只受理一次；重传先核原输入身份，不重置执行期限。"""
        run = TaskRun.model_validate_json(dumps_canonical_json(run.model_dump(mode="json")))
        validate_task_run(run)
        selection = web_selection(run)
        async with self._connect() as connection:
            if selection:
                await web.lock_policy(connection)
            await lock_knowledge_projection(connection, shared=True)
            await lock_task_admission(connection, run)
            existing = await connection.fetch_one(
                _select(metadata_only=True) + "WHERE " + _OWNER + " AND t.request_key=%s",
                (*_owner(run.owner), run.request_key),
            )
            if existing is not None:
                original = task_from_row(existing, metadata_only=True)
                if original.input_digest != run.input_digest:
                    raise TaskConflict("task_request_conflict")
                return original
            policy = await admit_agent(connection, run)
            if self._model_configuration is not None:
                binding = await resolve_admission(
                    connection, self._model_configuration, model_profile,
                    preferred=None if policy is None else policy.preferred_mode,
                )
                run = run.model_copy(update={"model_binding": binding})
                run.require_model_capabilities()
            await require_current_knowledge_bindings(
                connection,
                run.inherited_bindings,
            )
            if (
                run.state is not TaskState.QUEUED
                or run.revision != 1
                or run.round.number != 1
                or (run.claim_ref is not None)
                or (run.lease_expires_at is not None)
            ):
                raise TaskConflict("task_initial_state_invalid")
            if await connection.fetch_one("SELECT 1 FROM agent_tasks WHERE task_ref=%s", (run.task_ref,)):
                raise TaskConflict("task_reference_conflict")
            conversation_id = run.conversation_id
            if isinstance(conversation_id, str):
                active = await connection.fetch_one(
                    (
                        "SELECT 1 FROM conversations WHERE authorization_space_ref=%s AND "
                        "conversation_id=%s AND deleted_at IS NULL"
                    ),
                    (run.owner.namespace, conversation_id),
                )
                if active is None:
                    raise TaskConflict("task_origin_conversation_unavailable")
            if message is not None and not is_chat_root(run):
                raise TaskConflict("task_message_binding_invalid")
            if run.metadata.get("parallel") is True and (
                not is_parallel_root(run) or message is None or selected_task_ref is not None
            ):
                raise TaskConflict("task_message_binding_invalid")
            if message is not None and not is_parallel_root(run):
                foreground = await _foreground(connection, run.owner, message.conversation_id)
                active_rows = await connection.fetch_all(
                    _select(metadata_only=True) + "WHERE " + _OWNER + " AND " + _CHAT_ROOT
                    + f" AND {TASK_CONVERSATION_SQL}=%s "
                    "AND t.state IN ('queued','running','waiting_input')",
                    (*_owner(run.owner), message.conversation_id),
                )
                if ((expected_control_version is None and active_rows)
                        or (expected_control_version is not None and expected_control_version != foreground.version)):
                    raise TaskConflict("task_foreground_changed")
                previous = foreground.latest
                if foreground.unresolved:
                    previous = next((item for item in foreground.unresolved
                                     if item.task_ref == selected_task_ref), None)
                    if previous is None:
                        raise TaskConflict("task_foreground_unresolved")
                elif selected_task_ref is not None and (previous is None or selected_task_ref != previous.task_ref):
                    raise TaskConflict("task_foreground_changed")
                if active_rows and selected_task_ref is None:
                    raise TaskConflict("task_foreground_changed")
                if previous is not None:
                    run = run.model_copy(update={"metadata": {**run.metadata, "previous_task_ref": previous.task_ref}})
                for row in active_rows:
                    old = await _get(connection, run.owner, row["task_ref"])
                    closed = end_task(old, run.created_at, successor=run.task_ref)
                    await close_unadopted_steps(connection, old, closed.updated_at)
                    await _replace(connection, closed, old.revision)
            await _reserve_capacity(connection, run, self._limits)
            files = run.attachments
            if files.offered:
                if conversation_id is None:
                    raise TaskConflict("attachment_selection_invalid")
                claim = await claim_attachments(connection, run.owner, conversation_id, files.offered)
                if dict(claim.versions) != dict(files.versions):
                    raise TaskConflict("attachment_unavailable")
                if message is not None:
                    message = message.model_copy(update={"attachments": claim.messages})
            run = await link_branch(connection, run)
            await self._commit_message(connection, run, message, text=run.goal)
            await connection.execute(
                (
                    "INSERT INTO agent_tasks(task_ref,owner_source,owner_namespace,principal_id,r"
                    "equest_key,input_digest,state,revision,current_round,claim_ref,lease_expires"
                    "_at,payload_json) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                ),
                (
                    run.task_ref,
                    *_owner(run.owner),
                    run.request_key,
                    run.input_digest,
                    run.state.value,
                    run.revision,
                    run.round.number,
                    None,
                    None,
                    task_payload(run),
                ),
            )
            await connection.execute(
                (
                    "INSERT INTO agent_task_rounds(task_ref,round_number,round_json,outcome_json)"
                    " VALUES (%s,%s,%s,%s)"
                ),
                (run.task_ref, run.round.number, round_payload(run.round), outcome_payload(run)),
            )
            if selection:
                if message is None:
                    raise TaskConflict("web_selection_invalid")
                await web.admit(connection, run, selection)
            return run

    async def web_status(self, owner: TaskOwner, task_ref: str) -> WebGrant | None:
        """读同一快照中的原选择和授权回执，不创建授权或刷新有效期。"""
        async with self._connect(read_only=True) as connection:
            run = await _get(connection, owner, task_ref, metadata_only=True, visible_conversation_only=True)
            if web_selection(run) is None or run.state is TaskState.REVOKED:
                return None
            selection, ledger = await web.load(connection, run)
            invalid = await web.invalid_reason(connection, run, selection, ledger, self._clock())
            return ledger.projection(selection, run, invalid)

    async def web_decide(
        self, owner: TaskOwner, task_ref: str, *, request_key: str, grant_ref: str,
        review_ref: str, expected_web_revision: int, round_number: int, policy_ref: str,
        site_ref: str | None, queries: tuple[str, ...] | None, approval_available: bool,
        expected_revision: int | None = None,
    ) -> TaskRun | None:
        """原键优先。新决定与前台复核、同轮恢复和控制版本变更一起提交。"""
        async with self._connect() as connection:
            await web.lock_policy(connection)
            await lock_knowledge_projection(connection, shared=True)
            await lock_task_context(connection, owner, task_ref)
            current = await _get(connection, owner, task_ref, visible_conversation_only=True)
            changed = await web.decide(
                connection, current, max(current.updated_at, self._clock()), request_key=request_key,
                grant_ref=grant_ref, review_ref=review_ref, expected_web_revision=expected_web_revision,
                round_number=round_number, policy_ref=policy_ref, site_ref=site_ref,
                queries=queries, approval_available=approval_available, expected_revision=expected_revision,
            )
            if changed is None:
                return None
            await _require_foreground(connection, current)
            await require_current_knowledge_bindings(connection, current.inherited_bindings)
            return await _replace(connection, changed, current.revision)

    async def web_stop(self, owner: TaskOwner, task_ref: str, *, request_key: str, grant_ref: str) -> WebGrant:
        """停止只核原归属和许可号，不读取任务正文，不与心跳争用任务修订。"""
        async with self._connect() as connection:
            await lock_task_context(connection, owner, task_ref)
            current = await _get(connection, owner, task_ref, metadata_only=True, visible_conversation_only=True)
            return await web.stop(connection, current, request_key, grant_ref)

    async def web_claim(self, run: TaskRun, step_ref: str) -> WebBatch | None:
        """核对已提交的首次尝试，冻结一批，尚未获得发送资格。"""
        async with self._connect() as connection:
            await web.lock_policy(connection)
            await lock_knowledge_projection(connection, shared=True)
            await lock_task_context(connection, run.owner, run.task_ref)
            current = await _get(connection, run.owner, run.task_ref, visible_conversation_only=True)
            await _require_foreground(connection, current)
            now = self._clock()
            web.check_lease(current, run, now)
            return await web.claim(connection, current, step_ref, now)

    async def web_settle(
        self, run: TaskRun, step_ref: str, *, invocation_ref: str, outcome: WebOutcome, success: bool,
        pages: tuple[str, ...], elapsed_ms: int, credits: float | None = None, status: str | None = None,
        response_bytes: int | None = None,
    ) -> None:
        """只记录指定外呼的事实，不传递正文、不采用结果。"""
        async with self._connect() as connection:
            await lock_task_context(connection, run.owner, run.task_ref)
            current = await _get(connection, run.owner, run.task_ref, metadata_only=True)
            web.check_lease(current, run, self._clock())
            await web.settle(connection, current, step_ref=step_ref, invocation_ref=invocation_ref, outcome=outcome,
                             success=success, pages=pages, elapsed_ms=elapsed_ms, credits=credits, status=status,
                             response_bytes=response_bytes)

    async def foreground(self, owner: TaskOwner, conversation_id: str) -> TaskForeground:
        """按原消息序号收束已被取代的旧待答；当前目标与未知顺序保持原状态。"""
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_conversation(connection, owner.namespace, conversation_id)
            foreground = await _foreground(connection, owner, conversation_id)
            if foreground.latest is not None:
                rows = await connection.fetch_all(
                    _select(metadata_only=True) + "WHERE " + _OWNER + " AND " + _CHAT_ROOT
                    + f" AND {TASK_CONVERSATION_SQL}=%s "
                    "AND t.state='waiting_input' AND t.task_ref<>%s",
                    (*_owner(owner), conversation_id, foreground.latest.task_ref),
                )
                for row in rows:
                    previous = task_from_row(row, metadata_only=True)
                    await _settle_execution_state(
                        connection, previous, state=TaskState.CANCELLED,
                        now=max(self._clock(), previous.updated_at), successor=foreground.latest.task_ref,
                    )
            return foreground

    async def _commit_message(
        self, connection: PostgresTransaction, run: TaskRun, message: TaskMessageCommit | None, *, text: str
    ) -> None:
        """会话仓储只在调用者已有写事务内写消息，不能另开连接或提交。"""
        if message is None:
            return None
        if (
            message.conversation_id != run.conversation_id
            or message.text != text
            or self._message_writer is None
        ):
            raise TaskConflict("task_message_binding_invalid")
        await self._message_writer(connection, run.owner, message)

    async def find_request(self, owner: TaskOwner, request_key: str) -> TaskRun | None:
        """返回原请求的安全受理元数据；历史与补答正文不会在此加载。"""
        async with self._connect(read_only=True) as connection:
            row = await connection.fetch_one(
                _select(metadata_only=True) + "WHERE " + _OWNER + " AND t.request_key=%s", (*_owner(owner), request_key)
            )
            return None if row is None else task_from_row(row, metadata_only=True)

    async def message_binding(
        self,
        owner: TaskOwner,
        conversation_id: str,
        user_message_id: str,
        request_digest: str,
        idempotency_key_ref: str,
    ) -> tuple[str, int] | None:
        """唯一受理关系来自任务请求键或补答回执；不按正文、时间或当前轮猜测。"""
        async with self._connect(read_only=True) as connection:
            new_tasks = await connection.fetch_all(
                "SELECT t.task_ref,t.input_digest FROM agent_tasks t WHERE "
                + _OWNER
                + (f" AND t.request_key=%s AND ({TASK_CONVERSATION_SQL})=%s"),
                (*_owner(owner), f"{conversation_id}:{user_message_id}", conversation_id),
            )
            inputs = await connection.fetch_all(
                (
                    "SELECT i.task_ref,i.receipt_json FROM agent_task_input_receipts i JOIN agent_tasks t "
                    "ON t.task_ref=i.task_ref WHERE "
                )
                + _OWNER
                + (
                    f" AND i.request_key=%s AND ({TASK_CONVERSATION_SQL})=%s AND ((i.receipt_json)::json #>> "
                    "'{user_message_id}')=%s"
                ),
                (*_owner(owner), idempotency_key_ref, conversation_id, user_message_id),
            )
            if len(new_tasks) + len(inputs) > 1:
                raise TaskConflict("task_message_binding_ambiguous")
            if new_tasks:
                row = new_tasks[0]
                if row["input_digest"] != request_digest:
                    raise TaskConflict("task_request_conflict")
                return (required_record_text(row["task_ref"], "agent_tasks.task_ref"), 1)
            if inputs:
                receipt = receipt_from_json(inputs[0]["receipt_json"],
                    task_ref=inputs[0]["task_ref"], request_key=idempotency_key_ref)
                return (receipt.task_ref, receipt.accepted_round_number)
            return None

    @staticmethod
    async def _input_receipt(
        connection: PostgresTransaction, task_ref: str, request_key: str
    ) -> TaskInputReceipt | TaskContinuationReceipt | None:
        """调用方已在同事务核对 owner，只读取不含正文的稳定受理结果。"""
        row = await connection.fetch_one(
            ("SELECT receipt_json FROM agent_task_input_receipts WHERE task_ref=%s AND " "request_key=%s"),
            (task_ref, request_key),
        )
        return (None if row is None
                else receipt_from_json(row["receipt_json"], task_ref=task_ref, request_key=request_key))

    async def input_receipt(self, owner: TaskOwner, task_ref: str,
                            request_key: str) -> TaskInputReceipt | TaskContinuationReceipt | None:
        """归属检查与回执读取共享一个快照。"""
        async with self._connect(read_only=True) as connection:
            await _get(connection, owner, task_ref, metadata_only=True)
            return await self._input_receipt(connection, task_ref, request_key)

    async def answer_input(
        self,
        owner: TaskOwner,
        task_ref: str,
        *,
        request_key: str,
        input_digest: str,
        expected_revision: int | None,
        round_number: int,
        question_step_ref: str | None,
        answer: str,
        now: datetime,
        new_round: ExecutionRound,
        message: TaskMessageCommit | None = None,
        selected_option_id: str | None = None,
        attachment_refs: tuple[str, ...] = (),
    ) -> TaskInputReceipt:
        """完整问题身份、消息和下一轮一起受理；并发重试先重放再判断 CAS。"""
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_task_context(connection, owner, task_ref)
            current = await _get(connection, owner, task_ref)
            conversation_id = current.conversation_id
            if (
                isinstance(conversation_id, str)
                and await connection.fetch_one(
                    (
                        "SELECT 1 FROM conversations WHERE authorization_space_ref=%s AND "
                        "conversation_id=%s AND deleted_at IS NULL"
                    ),
                    (owner.namespace, conversation_id),
                )
                is None
            ):
                raise TaskConflict("task_origin_conversation_unavailable")
            original = await self._input_receipt(connection, task_ref, request_key)
            if original is not None:
                if not isinstance(original, TaskInputReceipt) or original.input_digest != input_digest:
                    raise TaskConflict("task_request_conflict")
                return original
            await _require_foreground(connection, current)
            require_input_target(current, round_number=round_number, revision=expected_revision,
                                 question_step_ref=question_step_ref)
            if (
                not answer.strip()
                or len(answer) > 16000
                or new_round.number != round_number + 1
                or (new_round.started_at != now)
                or (new_round.deadline_at <= now)
                or any((new_round.model_calls, new_round.tool_calls, new_round.delegation_tasks))
            ):
                raise TaskConflict("task_continuation_invalid")
            try:
                validate_question_answer(current.question_options, selected_option_id, answer)
            except ValueError as error:
                raise TaskConflict("task_answer_option_invalid") from error
            accepted_at = max(current.updated_at, now)
            metadata = input_materials(decision_metadata(
                current, "answer_task" if question_step_ref else "amend_task", accepted_at), attachment_refs,
                run=current, selected=selected_option_id, answer=answer, now=now)
            await web.change_round(
                connection, current, now=max(self._clock(), accepted_at), additions=bool(attachment_refs),
                choice=selected_option_id, answer=answer, identity=new_round.execution_identity,
            )
            if attachment_refs:
                if message is None or message.conversation_id != conversation_id:
                    raise TaskConflict("attachment_selection_invalid")
                claim = await claim_attachments(connection, owner, message.conversation_id, attachment_refs)
                files = AttachmentSelection.read(metadata).with_additions(claim.messages, claim.versions)
                metadata = files.store(metadata)
                message = message.model_copy(update={"attachments": claim.messages})
            await self._commit_message(connection, current, message, text=answer)
            revision = current.revision
            if question_step_ref is None and current.state in {TaskState.QUEUED, TaskState.RUNNING}:
                # 先关闭原轮的步骤和草稿；只有整笔事务提交后执行者才失去旧租约。
                previous = await _settle_execution_state(connection, current, state=TaskState.WAITING_INPUT,
                                                         now=accepted_at, reason="round_amended")
                revision = previous.revision
            pair = TaskUserInput(
                round_number=round_number, question_step_ref=question_step_ref, question=current.question,
                answer=answer, selected_option_id=selected_option_id,
            )
            changed = current.model_copy(
                update={
                    "state": TaskState.QUEUED,
                    "round": new_round,
                    "runtime_state": None,
                    "result": None,
                    "question": None,
                    "question_options": (),
                    "question_step_ref": None,
                    "reason": None,
                    "updated_at": accepted_at,
                    "user_inputs": (*current.user_inputs, pair),
                    "metadata": metadata,
                    "claim_ref": None,
                    "lease_expires_at": None,
                }
            )
            updated = await _replace(connection, changed, revision)
            receipt = TaskInputReceipt(
                task_ref=task_ref,
                request_key=request_key,
                input_digest=input_digest,
                question_step_ref=question_step_ref,
                answered_round_number=round_number,
                accepted_round_number=updated.round.number,
                accepted_revision=updated.revision,
                user_message_id=None if message is None else message.message_id,
            )
            await connection.execute(
                ("INSERT INTO agent_task_input_receipts(task_ref,request_key,receipt_json) " "VALUES (%s,%s,%s)"),
                (task_ref, request_key, dumps_canonical_json(receipt.model_dump(mode="json"))),
            )
            return receipt

    async def round_snapshot_authorized(self, guard: TaskReadGuard, round_number: int) -> TaskRoundSnapshot:
        """边界稳定时读取指定历史轮；来源或当前轮改变要求服务重新授权。"""
        async with self._connect(read_only=True) as connection:
            await _verify_read_guard(connection, guard, round_number=round_number)
            return await _read_round_snapshot(connection, guard.inspected.task_ref, round_number)

    async def read_round_authorized(
        self, guard: TaskReadGuard, round_number: int,
    ) -> tuple[TaskRun, TaskRoundSnapshot, TaskQuestionResponse | None]:
        """同一短读事务返回当前安全元数据与被请求的固定历史轮次。"""
        async with self._connect(read_only=True) as connection:
            current = await _verify_read_guard(connection, guard, round_number=round_number)
            snapshot = await _read_round_snapshot(connection, guard.inspected.task_ref, round_number)
            response = None
            if snapshot.question_step_ref is not None and round_number < current.round.number:
                row = await connection.fetch_one(
                    "SELECT answer.value::text AS answer_json, r.request_key, r.receipt_json, "
                    "accepted.round_json::json->>'started_at' AS answered_at "
                    "FROM agent_tasks t CROSS JOIN LATERAL "
                    "json_array_elements(t.payload_json::json->'user_inputs') answer(value) "
                    "JOIN agent_task_input_receipts r ON r.task_ref=t.task_ref "
                    "AND r.receipt_json::json->>'question_step_ref'=answer.value->>'question_step_ref' "
                    "JOIN agent_task_rounds accepted ON accepted.task_ref=r.task_ref "
                    "AND accepted.round_number=(r.receipt_json::json->>'accepted_round_number')::integer "
                    "WHERE t.task_ref=%s AND answer.value->>'question_step_ref'=%s "
                    "AND (answer.value->>'round_number')::integer=%s",
                    (current.task_ref, snapshot.question_step_ref, round_number),
                )
                if row is not None:
                    with task_snapshot_errors():
                        answer = _USER_INPUT.validate_json(row["answer_json"])
                        receipt = receipt_from_json(row["receipt_json"], task_ref=current.task_ref,
                                                    request_key=row["request_key"])
                        if (not isinstance(receipt, TaskInputReceipt) or answer.question != snapshot.question
                                or receipt.answered_round_number != round_number):
                            raise ValueError("补答记录与原问题轮次不一致")
                        validate_question_answer(snapshot.question_options, answer.selected_option_id, answer.answer)
                        response = TaskQuestionResponse(
                            answer=answer.answer, selected_option_id=answer.selected_option_id,
                            accepted_round_number=receipt.accepted_round_number,
                            answered_at=datetime.fromisoformat(
                                required_record_text(row["answered_at"], "task.answered_at")),
                            user_message_id=receipt.user_message_id)
            return current, snapshot, response

    async def round_metadata_authorized(self, guard: TaskReadGuard, round_number: int) -> TaskRun:
        """同一短事务复核来源和原轮身份，仅返回当前安全元数据供持久消息投影核权。"""
        async with self._connect(read_only=True) as connection:
            current = await _verify_read_guard(connection, guard, round_number=round_number)
            await _read_round_snapshot(connection, guard.inspected.task_ref, round_number, metadata_only=True)
            return current

    async def get(self, owner: TaskOwner, task_ref: str, *, expected_revision: int | None = None) -> TaskRun:
        """授权后的读取绑定原元数据 revision；执行者持 claim 内部读取可不传版本。"""
        async with self._connect(read_only=True) as connection:
            return await _get(connection, owner, task_ref, expected_revision=expected_revision)

    async def read_authorized(self, guard: TaskReadGuard) -> TaskRun:
        """详情正文读取复核授权边界；撤权竞态只返回 SQL 已去正文的安全元数据。"""
        async with self._connect(read_only=True) as connection:
            current = await _verify_read_guard(connection, guard, allow_revoked_metadata=True)
            if current.state is TaskState.REVOKED:
                return current
            return await _get(connection, guard.inspected.owner, guard.inspected.task_ref)

    async def inspect(self, owner: TaskOwner, task_ref: str) -> TaskRun:
        """权限检查前只返回原归属、范围与安全状态，不读取答案、问题或模型动作正文。"""
        async with self._connect(read_only=True) as connection:
            return await _get(connection, owner, task_ref, metadata_only=True)

    async def history_rounds(
        self, owner: TaskOwner, task_ref: str, *, before_round: int | None = None
    ) -> TaskHistoryPage:
        """本人可见任务的轮次目录；预算、状态和计量不授予正文读取权。"""
        async with self._connect(read_only=True) as connection:
            run = await _get(connection, owner, task_ref, metadata_only=True, visible_conversation_only=True)
            return await read_round_history(connection, run, before_round)

    async def history_events(
        self, owner: TaskOwner, task_ref: str, round_number: int, *,
        before_sequence: int | None = None, after_sequence: int | None = None,
    ) -> TaskHistoryEvents:
        """返回本人可见任务的步骤元数据、拒绝及计量，来源正文和模型私有载荷不进入结果。"""
        async with self._connect(read_only=True) as connection:
            run = await _get(connection, owner, task_ref, metadata_only=True, visible_conversation_only=True)
            return await read_event_history(connection, run, round_number, before_sequence, after_sequence)

    async def inspect_progress(
        self, owner: TaskOwner, task_ref: str, *, include_events: bool = True
    ) -> tuple[TaskProgressSnapshot, tuple[TaskProgressEvent, ...]]:
        """同一快照读取本人安全元数据，按需读取当前轮有限步骤事件，不解析私有 JSON 对象。

        参数:
            owner（TaskOwner）表示认证入口确认的原账户与命名空间。
            task_ref（str）表示需要读取的唯一任务。
            include_events（bool）表示是否读取事件列表；为 False 时只读取最新一个安全事件。
        返回:
            tuple[TaskProgressSnapshot, tuple[TaskProgressEvent, ...]]: 窄状态与按需读取的当前轮有界安全事件。
        """
        async with self._connect(read_only=True) as connection:
            row = await connection.fetch_one(
                (
                    f"SELECT t.task_ref,t.state,t.revision,t.current_round,({TASK_CONVERSATION_SQL}) AS "
                    "conversation_id,((t.payload_json)::json #>> '{goal}') AS "
                    "goal,((t.payload_json)::json #>> '{created_at}') AS "
                    "created_at,((t.payload_json)::json #>> '{updated_at}') AS "
                    "updated_at,((t.payload_json)::json #>> '{reason}') AS "
                    "reason,((t.payload_json)::json #> '{metadata,web_selection_v1}') IS NOT NULL AS web_enabled,"
                    "((t.payload_json)::json #>> '{metadata,trace_id}') AS trace_id,CASE "
                    "WHEN t.state='waiting_input' AND ((t.payload_json)::json #>> "
                    "'{reason}')='user_input' AND json_typeof((t.payload_json)::json #> "
                    "'{question}')='string' AND length(((t.payload_json)::json #>> "
                    "'{question}'))>0 THEN 1 ELSE 0 END AS requires_input,(((r.round_json)::json "
                    "#>> '{model_calls}'))::bigint AS model_calls,(((r.round_json)::json #>> "
                    "'{tool_calls}'))::bigint AS tool_calls,((t.payload_json)::json #>> "
                    "'{model_binding}') AS model_binding_json,COALESCE((t.payload_json)::json #>> "
                    "'{metadata,mcp_plugin_ids}', '[]') AS mcp_plugin_ids,"
                    "t.payload_json::json #>> '{metadata,agent,identity}' AS agent_identity,"
                    "CASE WHEN t.payload_json::json #>> '{metadata,collaboration,branch,key}' IS NOT NULL THEN "
                    "json_build_object('group_ref',"
                    "t.payload_json::json #>> '{metadata,collaboration,branch,group_ref}',"
                    "'key',t.payload_json::json #>> '{metadata,collaboration,branch,key}',"
                    "'attempt',t.payload_json::json #> '{metadata,collaboration,branch,attempt}',"
                    "'omissions',COALESCE(t.payload_json::json #> '{metadata,collaboration,omissions}','[]'::json))"
                    "::text END AS branch_summary,"
                    "t.payload_json::json #>> '{metadata,parallel}' AS parallel,"
                    "t.payload_json::json #>> '{metadata,control_decision}' AS control_decision"
                )
                + _JOIN
                + "WHERE t.task_ref=%s AND "
                + _OWNER
                + (
                    " AND ((t.payload_json)::json #>> '{task_ref}')=t.task_ref AND "
                    "((t.payload_json)::json #>> '{owner,source}')=t.owner_source AND "
                    "((t.payload_json)::json #>> '{owner,namespace}')=t.owner_namespace AND "
                    "((t.payload_json)::json #>> '{owner,principal_id}')=t.principal_id AND "
                    "((t.payload_json)::json #>> '{state}')=t.state AND (((t.payload_json)::json "
                    "#>> '{revision}'))::bigint=t.revision AND (((r.round_json)::json #>> "
                    "'{number}'))::bigint=r.round_number AND "
                )
                + _VISIBLE_CONVERSATION,
                (task_ref, *_owner(owner)),
            )
            if row is None:
                raise TaskNotFound("task_not_found")
            with task_snapshot_errors():
                model_binding = None
                if row["model_binding_json"] is not None:
                    binding_json = required_record_text(row["model_binding_json"], "task.model_binding")
                    load_task_json_object(binding_json, field_name="task.model_binding", canonical=False)
                    model_binding = _MODEL_BINDING.validate_json(binding_json, strict=True, extra="forbid")
                current_round = required_record_integer(row["current_round"], "task.current_round")
                rows = (
                    await connection.fetch_all(
                        (
                            "SELECT sequence,round_number,((step_json)::json #>> '{kind}') AS "
                            "kind,((step_json)::json #>> '{state}') AS state,((step_json)::json #>> "
                            "'{created_at}') AS created_at,CASE WHEN ((step_json)::json #>> "
                            "'{state}')='completed' THEN ((step_json)::json #>> '{updated_at}') END AS "
                            "completed_at FROM agent_task_steps WHERE task_ref=%s AND round_number=%s "
                            "ORDER BY sequence DESC LIMIT %s"
                        ),
                        (task_ref, current_round, TASK_POLICY.progress_events + 1 if include_events else 1),
                    )
                )
                events = tuple(
                    TaskProgressEvent(
                        sequence=row["sequence"],
                        round_number=row["round_number"],
                        kind=row["kind"],
                        state=row["state"],
                        created_at=datetime.fromisoformat(required_record_text(row["created_at"], "step.created_at")),
                        completed_at=None
                        if row["completed_at"] is None
                        else datetime.fromisoformat(required_record_text(row["completed_at"], "step.completed_at")),
                    )
                    for row in reversed(rows[: TASK_POLICY.progress_events])
                )
                snapshot = TaskProgressSnapshot(
                    task_ref=required_record_text(row["task_ref"], "task.task_ref"),
                    conversation_id=required_record_text(row["conversation_id"], "task.conversation_id"),
                    goal=required_record_text(row["goal"], "task.goal"),
                    state=TaskState(required_record_text(row["state"], "task.state")),
                    revision=required_record_integer(row["revision"], "task.revision"),
                    created_at=datetime.fromisoformat(required_record_text(row["created_at"], "task.created_at")),
                    updated_at=datetime.fromisoformat(required_record_text(row["updated_at"], "task.updated_at")),
                    round_number=current_round,
                    model_calls=required_record_integer(row["model_calls"], "round.model_calls"),
                    tool_calls=required_record_integer(row["tool_calls"], "round.tool_calls"),
                    requires_input=row["requires_input"] == 1,
                    reason=row["reason"],
                    trace_id=row["trace_id"],
                    events_truncated=include_events and len(rows) > TASK_POLICY.progress_events,
                    latest_event=events[-1] if events else None,
                    model_binding=model_binding,
                    parallel=row["parallel"] == "true",
                    web_enabled=row["web_enabled"],
                    branch=None if row["branch_summary"] is None else BranchSummary.model_validate_json(
                        row["branch_summary"],
                    ),
                    agent=None if row["agent_identity"] is None else AgentIdentity.model_validate_json(
                        row["agent_identity"],
                    ),
                    mcp_plugin_ids=TypeAdapter(tuple[str, ...]).validate_json(row["mcp_plugin_ids"]),
                    control_decision=(None if row["control_decision"] is None
                                      else TaskControlDecision.model_validate_json(row["control_decision"])),
                )
                return (snapshot, events if include_events else ())

    async def inspect_sources(
        self, owner: TaskOwner, task_ref: str, *, through_round: int | None = None
    ) -> tuple[TaskRun, tuple[TaskSourceBinding, ...]]:
        """一次短读事务固定元数据和来源的共同版本；事务外才能查询当前权限。"""
        async with self._connect(read_only=True) as connection:
            run = await _get(connection, owner, task_ref, metadata_only=True, visible_conversation_only=True)
            if through_round is not None:
                await _read_round_snapshot(connection, task_ref, through_round, metadata_only=True)
            return (run, await _bindings(connection, owner, task_ref, through_round=through_round))

    async def list(
        self,
        owner: TaskOwner,
        limit: int = 50,
        *,
        conversation_id: str | None = None,
        before_task_ref: str | None = None,
        active_only: bool = False,
    ) -> tuple[TaskRun, ...]:
        """账户、会话任务共用 owner 限定的稳定创建时刻游标，仅返回有界安全元数据。"""
        if not 1 <= limit <= 101:
            raise ValueError("任务列表内部页大小必须在 1 到 101 之间")
        async with self._connect(read_only=True) as connection:
            created_order = task_directory_order_expression("t")
            where = _OWNER + " AND " + _VISIBLE_CONVERSATION
            parameters: list[object] = list(_owner(owner))
            if conversation_id is not None:
                where += f" AND ({TASK_CONVERSATION_SQL})=%s"
                parameters.append(conversation_id)
            if before_task_ref is not None:
                cursor = await connection.fetch_one(
                    f"SELECT {created_order} AS created_order FROM agent_tasks t WHERE {where} AND t.task_ref=%s",
                    (*parameters, before_task_ref),
                )
                if cursor is None:
                    raise TaskNotFound("task_list_cursor_not_found")
                where += f" AND {created_order}<%s"
                parameters.append(cursor["created_order"])
            if active_only:
                where += " AND t.state IN ('queued','running','waiting_input')"
            rows = await connection.fetch_all(
                _select(metadata_only=True) + f"WHERE {where} ORDER BY {created_order} DESC LIMIT %s",
                (*parameters, limit),
            )
            return tuple(task_from_row(row, metadata_only=True) for row in rows)

    async def conversation_candidates(self, owner: TaskOwner, conversation_id: str) -> tuple[TaskRun, ...]:
        """原会话来源匹配仍受三分量 owner 限制，结果不带观察或回答正文。"""
        async with self._connect(read_only=True) as connection:
            rows = await connection.fetch_all(
                _select(metadata_only=True)
                + "WHERE "
                + _OWNER
                + f" AND ({TASK_CONVERSATION_SQL})=%s ORDER BY t.task_ref",
                (*_owner(owner), conversation_id),
            )
            return tuple(task_from_row(row, metadata_only=True) for row in rows)

    async def recent_standalone_inputs(
        self, owner: TaskOwner, conversation_id: str, *, limit: int,
    ) -> tuple[TaskAttachmentInput, ...]:
        """独立提交用原请求键作为输入标识。聊天受理使用会话与消息组成的键，已由消息短窗代表。"""
        if not 1 <= limit <= TASK_POLICY.history_messages:
            raise ValueError("任务输入数量必须位于会话短窗以内")
        async with self._connect(read_only=True) as connection:
            rows = await connection.fetch_all(
                "SELECT task_ref, payload_json::json->>'created_at' AS created_at, "
                "COALESCE(payload_json::json #>> '{metadata,attachment_refs}', '[]') AS refs FROM ("
                "SELECT t.task_ref,t.request_key,t.payload_json FROM agent_tasks t "
                f"WHERE {_OWNER} AND {_VISIBLE_CONVERSATION} "
                f"AND ({TASK_CONVERSATION_SQL})=%s "
                f"ORDER BY {task_directory_order_expression('t')} DESC LIMIT %s) AS recent "
                f"WHERE request_key=({USER_MESSAGE_SQL}) "
                f"ORDER BY {task_directory_order_expression()} DESC",
                (*_owner(owner), conversation_id, limit),
            )
        return tuple(TaskAttachmentInput(
            task_ref=row["task_ref"], created_at=datetime.fromisoformat(row["created_at"]),
            attachment_refs=_INPUT_REFS.validate_json(row["refs"], strict=True),
        ) for row in rows)

    async def history_candidates(
        self, owner: TaskOwner, conversation_id: str, *, limit: int, excluded_rounds: tuple[tuple[str, int], ...] = ()
    ) -> tuple[TaskRun, ...]:
        """按当前轮内容或结束状态的更新时间选择有界历史候选，不加载回答或问题正文。"""
        if not 1 <= limit <= TASK_POLICY.history_messages:
            raise ValueError("任务历史候选数量必须位于上下文容量以内")
        async with self._connect(read_only=True) as connection:
            where = (
                _OWNER
                + " AND "
                + _VISIBLE_CONVERSATION
                + (
                    f" AND ({TASK_CONVERSATION_SQL})=%s AND "
                    "(((r.outcome_json)::json #>> '{result}') IS NOT NULL OR "
                    "length(trim((r.outcome_json)::json #>> '{question}'))>0 OR "
                    "t.state IN ('waiting_input','cancelled','failed'))"
                )
            )
            parameters: list[object] = [*_owner(owner), conversation_id]
            if excluded_rounds:
                where += (
                    " AND NOT (" + " OR ".join("(t.task_ref=%s AND t.current_round=%s)" for _ in excluded_rounds) + ")"
                )
                for task_ref, round_number in excluded_rounds:
                    parameters.extend((task_ref, round_number))
            updated_order = f"{TASK_TIMESTAMP_ORDER_FUNCTION}(((r.outcome_json)::json #>> '{{updated_at}}'))"
            rows = await connection.fetch_all(
                _select(metadata_only=True) + f"WHERE {where} ORDER BY {updated_order} DESC,t.task_ref DESC LIMIT %s",
                (*parameters, limit),
            )
            return tuple(task_from_row(row, metadata_only=True) for row in rows)

    async def bindings(self, owner: TaskOwner, task_ref: str) -> tuple[TaskSourceBinding, ...]:
        """仅提取完成观察中的授权定位，不在权限复核前装载工具观察正文。"""
        async with self._connect(read_only=True) as connection:
            await _get(connection, owner, task_ref, metadata_only=True)
            return await _bindings(connection, owner, task_ref)

    async def advance_upload_question(
        self, owner: TaskOwner, task_ref: str, *, expected_revision: int, now: datetime, outcome: UploadQuestionState,
    ) -> TaskRun:
        """按原任务修订更新等待原因。文件可用后只启动一次首轮预算。"""
        if outcome == "access_revoked":
            return await self.control(owner, task_ref, expected_revision=expected_revision,
                                      action="revoke", now=now, reason="upload_access_revoked")
        if outcome not in UPLOAD_WAIT_REASONS and outcome not in {"ready", "superseded", "import_failed"}:
            raise TaskConflict("upload_question_outcome_invalid")
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_task_context(connection, owner, task_ref)
            current = await _get(connection, owner, task_ref, expected_revision=expected_revision,
                                 visible_conversation_only=True)
            budget, grant = current.round, current.round.execution_identity
            if (current.state is not TaskState.QUEUED or current.reason not in UPLOAD_WAIT_REASONS or budget.number != 1
                    or not isinstance(grant, TaskWorkbenchUploadGrant) or grant.kind != "waiting_for_uploads"
                    or current.claim_ref is not None or current.runtime_state is not None
                    or any((budget.model_calls, budget.tool_calls, budget.delegation_tasks))):
                raise TaskConflict("upload_question_state_changed")
            now = max(now, self._clock(), current.updated_at)
            if outcome in UPLOAD_WAIT_REASONS:
                changed = current.model_copy(update={"reason": outcome, "updated_at": now})
            elif outcome == "ready":
                deadline = now + (budget.deadline_at - budget.started_at)
                grant = grant.model_copy(update={"kind": "active_uploads", "admitted_at": now, "deadline_at": deadline})
                budget = budget.model_copy(update={
                    "execution_identity": grant, "started_at": now, "deadline_at": deadline,
                })
                changed = current.model_copy(update={"round": budget, "reason": None, "updated_at": now})
            else:
                changed = current.model_copy(update={"state": TaskState.FAILED, "reason": "upload_" + outcome,
                                                     "updated_at": now})
            return await _replace(connection, changed, expected_revision)

    async def recovery_candidates(
        self, *, now: datetime, limit: int = 100, after_ref: str | None = None,
    ) -> tuple[TaskRun, ...]:
        """启动调度只枚举排队或租约过期的身份元数据，后续逐任务重新授权。"""
        if not 1 <= limit <= 100:
            raise ValueError("任务恢复批次数量必须在 1 到 100 之间")
        after = " AND task_ref>%s" if after_ref is not None else ""
        page = () if after_ref is None else (after_ref,)
        async with self._connect(read_only=True) as connection:
            rows = await connection.fetch_all(
                _select(metadata_only=True)
                + (
                    "WHERE t.task_ref IN (SELECT task_ref FROM (SELECT task_ref FROM agent_tasks "
                    f"WHERE state='queued'{after} ORDER BY task_ref LIMIT %s) queued UNION ALL SELECT "
                    "task_ref FROM (SELECT task_ref FROM agent_tasks WHERE state='running' AND "
                    f"lease_expires_at<=%s{after} ORDER BY task_ref LIMIT %s) expired) ORDER BY "
                    "t.task_ref LIMIT %s"
                ),
                (*page, limit, utc_microseconds(now), *page, limit, limit),
            )
            return tuple(task_from_row(row, metadata_only=True) for row in rows)

    async def record_recovery(
        self,
        owner: TaskOwner,
        task_ref: str,
        *,
        expected_revision: int,
        claim_ref: str | None,
        now: datetime,
        reason: str,
        attempt: int,
        parent_step_ref: str | None = None,
    ) -> tuple[TaskRun, TaskStep]:
        """仅投影元数据、按 CAS 追加恢复事实；既有正文留在 PostgreSQL 内，不经失败授权交付。"""
        if reason not in TASK_RECOVERY_REASONS or not 1 <= attempt <= len(
            TASK_POLICY.recovery_delays_seconds
        ):
            raise ValueError("task_recovery_invalid")
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_task_context(connection, owner, task_ref)
            current = await _get(connection, owner, task_ref, metadata_only=True, expected_revision=expected_revision)
            observed = max(now, self._clock(), current.updated_at)
            if current.state not in {TaskState.QUEUED, TaskState.RUNNING} or current.claim_ref != claim_ref:
                raise TaskConflict("task_recovery_state_changed")
            if observed >= current.round.deadline_at or (
                current.state is TaskState.RUNNING
                and (claim_ref is None or current.lease_expires_at is None or observed >= current.lease_expires_at)
            ):
                raise TaskLeaseLost("task_recovery_deadline")
            updated = await _patch_execution_metadata(
                connection, current, now=observed, reason="transient_recovery",
                lease_expires_at=current.lease_expires_at,
            )
            sequence_row = await connection.fetch_one(
                (
                    "SELECT COALESCE(pg_catalog.max(sequence),0)+1 AS next_sequence FROM "
                    "agent_task_steps WHERE task_ref=%s"
                ),
                (task_ref,),
            )
            assert sequence_row is not None
            step = TaskStep.dependency_retry(current, sequence_row["next_sequence"], now=observed,
                                             reason=reason, attempt=attempt, parent_step_ref=parent_step_ref)
            await _save_step(connection, updated, step)
            return (updated, step)

    async def renew_execution(
        self, owner: TaskOwner, task_ref: str, *, expected_revision: int, claim_ref: str,
        now: datetime, reason: str | None,
    ) -> TaskRun:
        """按原 claim 续租并采用安全原因，不读取或替换任务、轮次与步骤正文。"""
        if reason not in {None, "transient_recovery"}:
            raise ValueError("task_execution_renewal_reason_invalid")
        utc_microseconds(now)
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_task_context(connection, owner, task_ref)
            current = await _get(connection, owner, task_ref, metadata_only=True, expected_revision=expected_revision)
            observed = max(now, self._clock(), current.updated_at)
            if (
                current.state is not TaskState.RUNNING or not claim_ref or current.claim_ref != claim_ref
                or current.lease_expires_at is None
                or observed >= min(current.lease_expires_at, current.round.deadline_at)
            ):
                raise TaskLeaseLost("task_execution_claim_lost")
            return await _patch_execution_metadata(
                connection, current, now=observed, reason=reason,
                lease_expires_at=min(
                    observed + timedelta(seconds=TASK_POLICY.lease_seconds), current.round.deadline_at,
                ),
            )

    async def claim(
        self,
        owner: TaskOwner,
        task_ref: str,
        *,
        expected_revision: int,
        claim_ref: str,
        now: datetime,
        lease_expires_at: datetime,
    ) -> TaskRun:
        """领取前在会话锁内复核前台；任务行锁与 revision 保证跨连接只有一个执行者。"""
        utc_microseconds(now)
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_task_context(connection, owner, task_ref)
            current = await _get(connection, owner, task_ref)
            if current.revision != expected_revision or current.state is not TaskState.QUEUED:
                raise TaskConflict("task_claim_conflict")
            await _require_foreground(connection, current)
            grant = current.round.execution_identity
            if isinstance(grant, TaskWorkbenchUploadGrant) and grant.kind == "waiting_for_uploads":
                raise TaskConflict("upload_question_not_dispatched")
            observed_now = max(now, self._clock())
            if not claim_ref or not observed_now < lease_expires_at <= current.round.deadline_at:
                raise TaskConflict("task_claim_deadline_invalid")
            return await _replace(
                connection,
                current.model_copy(
                    update={
                        "state": TaskState.RUNNING,
                        "claim_ref": claim_ref,
                        "lease_expires_at": lease_expires_at,
                        "updated_at": now,
                        "reason": None,
                    }
                ),
                expected_revision,
            )

    async def write_answer_stream(
        self,
        owner: TaskOwner,
        task_ref: str,
        *,
        round_number: int,
        claim_ref: str,
        draft_ref: str,
        action: str,
        text: str = "",
    ) -> None:
        """核执行租约后在同一事务建立、追加或撤回匹配的草稿。建立时可同时写入首批正文。"""
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_task_context(connection, owner, task_ref)
            current = await _get(connection, owner, task_ref, metadata_only=True)
            now = self._clock()
            if (
                current.state is not TaskState.RUNNING
                or current.claim_ref != claim_ref
                or current.round.number != round_number
                or (current.lease_expires_at is None)
                or (now >= min(current.lease_expires_at, current.round.deadline_at))
            ):
                raise TaskLeaseLost("answer_execution_claim_lost")
            connection.limit_deadline(
                monotonic() + (min(current.lease_expires_at, current.round.deadline_at) - now).total_seconds()
            )
            if action == "begin":
                await begin_answer(connection, current, draft_ref, now)
                if text:
                    await append_answer(connection, current, draft_ref, text, now)
            elif action == "append":
                await append_answer(connection, current, draft_ref, text, now)
            elif action == "reset":
                head = await connection.fetch_one(
                    "SELECT draft_ref FROM agent_task_answer_streams WHERE task_ref=%s AND round_number=%s",
                    (task_ref, round_number),
                )
                if head is not None and head["draft_ref"] == draft_ref:
                    await reset_answer(connection, current, now)
            else:
                raise ValueError("answer_stream_write_action_invalid")

    async def probe_answer_stream(
        self, owner: TaskOwner, task_ref: str, round_number: int, cursor: str | None
    ) -> AnswerStreamHead:
        """短读事务核归属与可见轮次，不解析运行快照、观察正文或来源库存。"""
        async with self._connect(read_only=True) as connection:
            exists = await connection.fetch_one(
                "SELECT 1 FROM agent_tasks t JOIN agent_task_rounds r ON r.task_ref=t.task_ref "
                "WHERE t.task_ref=%s AND r.round_number=%s AND " + _OWNER + " AND " + _VISIBLE_CONVERSATION,
                (task_ref, round_number, *_owner(owner)),
            )
            if exists is None:
                raise TaskNotFound("task_round_not_found")
            return await read_answer_head(connection, task_ref, round_number, cursor)

    async def read_answer_stream(self, guard: TaskReadGuard, round_number: int, cursor: str | None) -> AnswerStreamPage:
        """授权检查之后，在同一短读事务复核来源与轮次再读取草稿正文。"""
        async with self._connect(read_only=True) as connection:
            await _verify_read_guard(connection, guard, round_number=round_number)
            return await read_answer(connection, guard.inspected.task_ref, round_number, cursor)

    async def save(
        self, run: TaskRun, *, expected_revision: int, claim_ref: str | None, step: TaskStep | None = None
    ) -> TaskRun:
        """采用一次执行进展及可选步骤；取消、租约过期或 CAS 失败都禁止迟到结果覆盖。"""
        return await self._save_progress(run, expected_revision=expected_revision, claim_ref=claim_ref, step=step)

    async def _save_progress(
        self, run: TaskRun, *, expected_revision: int, claim_ref: str | None, step: TaskStep | None = None
    ) -> TaskRun:
        """在 claim/CAS 事务中核对步骤来源的持久撤权边界并采用进度；外部授权与外呼在事务外。"""
        run = TaskRun.model_validate_json(dumps_canonical_json(run.model_dump(mode="json")))
        async with self._connect() as connection:
            if web_selection(run) and (run.reason == web.REVIEW or step is not None and step.kind == "tool"):
                await web.lock_policy(connection)
            await lock_knowledge_projection(connection, shared=True)
            await lock_task_context(connection, run.owner, run.task_ref)
            current = await _get(connection, run.owner, run.task_ref)
            if current.revision != expected_revision or run.revision != expected_revision:
                raise TaskConflict("task_revision_conflict")
            if current.state in _TERMINAL:
                raise TaskConflict("task_already_terminal")
            if current.state is not TaskState.RUNNING or claim_ref is None:
                raise TaskLeaseLost("task_execution_claim_required")
            observed_now = max(run.updated_at, self._clock())
            if current.claim_ref != claim_ref or (
                claim_ref is not None and (current.lease_expires_at is None or observed_now >= current.lease_expires_at)
            ):
                raise TaskLeaseLost("task_claim_lost")
            connection.limit_deadline(
                monotonic() + (min(current.lease_expires_at, current.round.deadline_at) - observed_now).total_seconds()
            )
            _check_same_round(current, run)
            if run.state is TaskState.QUEUED or run.state in {TaskState.CANCELLED, TaskState.REVOKED}:
                raise TaskConflict("task_control_required")
            if run.state is TaskState.RUNNING:
                if claim_ref is None or run.claim_ref != claim_ref or run.lease_expires_at is None:
                    raise TaskLeaseLost("task_claim_lost")
            elif run.claim_ref is not None or run.lease_expires_at is not None:
                raise TaskConflict("task_finished_claim_retained")
            updated = await _replace(connection, run, expected_revision)
            if step is not None:
                await _save_step(connection, updated, step, now=observed_now)
            if updated.state is TaskState.WAITING_INPUT and updated.reason == web.REVIEW:
                await web.pause(connection, updated, observed_now)
            if updated.state is not TaskState.RUNNING:
                await close_unadopted_steps(connection, updated, updated.updated_at)
            elif updated.runtime_state is not None:
                snapshot = runtime_snapshot.read_runtime_snapshot(updated.runtime_state)
                closed_members = {
                    delegation_anchor_ref(job)
                    for job in snapshot.jobs
                    if job.status is not JobStatus.RUNNING
                }
                if closed_members:
                    await close_unadopted_steps(connection, updated, updated.updated_at, parent_refs=closed_members)
            return updated

    async def steps(
        self, owner: TaskOwner, task_ref: str, *, expected_revision: int | None = None
    ) -> tuple[TaskStep, ...]:
        """同一快照内核归属并批量读取原轮合同，步骤按原顺序投影知识归属。"""
        async with self._connect(read_only=True) as connection:
            current = await _get(connection, owner, task_ref, metadata_only=True, expected_revision=expected_revision)
            if current.state is TaskState.REVOKED:
                raise TaskConflict("task_revoked")
            rows = await connection.fetch_all(
                "SELECT * FROM agent_task_steps WHERE task_ref=%s ORDER BY sequence", (task_ref,)
            )
            steps = tuple(step_from_row(row) for row in rows)
            tool_rounds = sorted({step.round_number for step in steps if step.kind == "tool"})
            if not tool_rounds:
                return steps
            catalogs = await connection.fetch_all(
                "SELECT round_number,(round_json)::json #>> '{tool_catalog_json}' AS tool_catalog_json "
                "FROM agent_task_rounds WHERE task_ref=%s AND round_number=ANY(%s)",
                (task_ref, tool_rounds),
            )
            return project_knowledge_operations(steps, {
                required_record_integer(row["round_number"], "agent_task_rounds.round_number"):
                    None if row["tool_catalog_json"] is None else required_record_text(
                        row["tool_catalog_json"], "agent_task_rounds.tool_catalog_json")
                for row in catalogs
            })

    async def steps_authorized(self, guard: TaskReadGuard) -> tuple[TaskStep, ...]:
        """来源身份与步骤正文在同一读快照中复核，避免进度更新触发 revision 饿死。"""
        async with self._connect(read_only=True) as connection:
            await _verify_read_guard(connection, guard)
            rows = await connection.fetch_all(
                "SELECT * FROM agent_task_steps WHERE task_ref=%s ORDER BY sequence", (guard.inspected.task_ref,)
            )
            return tuple(step_from_row(row) for row in rows)

    async def result_card_metadata_authorized(
        self, guard: TaskReadGuard, result_refs: tuple[str, ...],
    ) -> dict[str, dict[str, JsonValue]]:
        """按已授权的任务和原轮批取展示事实，只投影绑定引用和标量元数据。"""
        async with self._connect(read_only=True) as connection:
            await _verify_read_guard(connection, guard, round_number=guard.through_round)
            rows = await connection.fetch_all(
                "SELECT obs #>> '{result_payload,result_ref}' AS ref,obs->>'tool_ref' AS source_tool,"
                "obs #>> '{data,result_status}' AS result_status,obs #>> '{data,source_count}' AS count,"
                "obs #>> '{result_payload,contract_ref}' AS contract,obs #>> '{data,source_label}' AS label "
                "FROM agent_task_steps s "
                "CROSS JOIN LATERAL (SELECT (s.step_json::json->>'result_json')::json AS obs) q "
                "WHERE task_ref=%s AND round_number<=%s AND s.step_json::json->>'kind'='tool' "
                "AND s.step_json::json->>'state'='completed' AND obs #>> '{data,plugin_id}' IS NOT NULL "
                "AND obs #>> '{result_payload,result_ref}'=ANY(%s)",
                (guard.inspected.task_ref, guard.through_round or guard.inspected.round.number, list(result_refs)),
            )
            return {row["ref"]: {"source_tool": row["source_tool"], "result_status": row["result_status"],
                    "source_count": int(row["count"]) if row["count"] is not None else None,
                    "result_contract_ref": row["contract"], "title": row["label"]} for row in rows}

    async def find_tool_result(self, owner: TaskOwner, conversation_id: str,
                               result_ref: str) -> ToolResultLocation:
        """限定归属和会话可见性，仅采用唯一结果的原轮、工具与操作身份，不加载业务正文。"""
        async with self._connect(read_only=True) as connection:
            rows = await connection.fetch_all(
                "SELECT s.task_ref,s.step_ref,r.round_json,"
                "(((s.step_json)::json #>> '{result_json}')::json #>> '{tool_ref}') AS tool_ref,"
                "(((s.step_json)::json #>> '{result_json}')::json #>> "
                "'{result_payload,operation_id}') AS operation_id "
                "FROM agent_tasks t JOIN agent_task_steps s ON s.task_ref=t.task_ref "
                "JOIN agent_task_rounds r ON r.task_ref=s.task_ref AND r.round_number=s.round_number "
                "WHERE " + _OWNER + " AND " + _VISIBLE_CONVERSATION +
                f" AND ({TASK_CONVERSATION_SQL})=%s "
                "AND ((s.step_json)::json #>> '{kind}')='tool' "
                "AND ((s.step_json)::json #>> '{state}')='completed' "
                "AND (((s.step_json)::json #>> '{result_json}')::json #>> "
                "'{result_payload,result_ref}')=%s LIMIT 2",
                (*_owner(owner), conversation_id, result_ref),
            )
            if len(rows) != 1:
                raise TaskNotFound("tool_result_not_found")
            row = rows[0]
            return ToolResultLocation(task_ref=required_record_text(row["task_ref"], "task_ref"),
                step_ref=required_record_text(row["step_ref"], "step_ref"),
                round=round_from_json(required_record_text(row["round_json"], "round_json")),
                tool_ref=required_record_text(row["tool_ref"], "tool_ref"),
                operation_id=required_record_text(row["operation_id"], "operation_id"))

    async def tool_result_authorized(self, guard: TaskReadGuard, step_ref: str) -> TaskStep:
        """复核同一授权边界后读取单个原轮步骤，不加载其他步骤的正文或历史结果。"""
        async with self._connect(read_only=True) as connection:
            await _verify_read_guard(connection, guard, round_number=guard.through_round)
            row = await connection.fetch_one(
                "SELECT * FROM agent_task_steps WHERE task_ref=%s AND step_ref=%s AND round_number=%s "
                "AND ((step_json)::json #>> '{kind}')='tool' AND ((step_json)::json #>> '{state}')='completed'",
                (guard.inspected.task_ref, step_ref, guard.through_round),
            )
            if row is None:
                raise TaskNotFound("tool_result_not_found")
            return step_from_row(row)

    async def citation_bindings_authorized(
        self, guard: TaskReadGuard, step_refs: tuple[str, ...]
    ) -> dict[str, tuple[TaskSourceBinding, ...]]:
        """同一短读快照复核授权并提取所选步骤身份，历史缺失定位保持为空。"""
        async with self._connect(read_only=True) as connection:
            await _verify_read_guard(connection, guard, round_number=guard.through_round)
            if not step_refs:
                return {}
            marks = ",".join("%s" for _ in step_refs)
            scope = " AND round_number<=%s" if guard.through_round is not None else ""
            rows = await connection.fetch_all(
                (
                    "SELECT step_ref, " + _SOURCE_BINDING_COLUMNS + " FROM agent_task_steps WHERE task_ref=%s "
                    "AND step_ref IN ("
                    f"{marks}"
                    ")"
                )
                + scope,
                (
                    guard.inspected.task_ref,
                    *step_refs,
                    *((guard.through_round,) if guard.through_round is not None else ()),
                ),
            )
            with task_snapshot_errors():
                return {
                    required_record_text(row["step_ref"], "task.step_ref"):
                    values
                    for row in rows
                    if (values := _source_bindings_from_row(row)) is not None
                }

    async def control(
        self,
        owner: TaskOwner,
        task_ref: str,
        *,
        expected_revision: int,
        action: TaskControlAction,
        now: datetime,
        new_round: ExecutionRound | None = None,
        reason: str | None = None,
        continuation_receipt: TaskContinuationReceipt | None = None,
        web_local_only: tuple[str, int] | None = None,
    ) -> TaskRun:
        """用户取消与完成竞争同一 revision；明确继续才建立新轮，撤权还清理派生正文。"""
        utc_microseconds(now)
        if (action not in {"cancel", "revoke", "continue", "wait"}
                or web_local_only is not None and action != "continue"
                or action == "wait" and reason == web.REVIEW):
            raise TaskConflict("task_control_invalid")
        async with self._connect() as connection:
            if web_local_only is not None:
                await web.lock_policy(connection)
            await lock_knowledge_projection(connection, shared=True)
            await lock_task_context(connection, owner, task_ref)
            current = await _get(connection, owner, task_ref, metadata_only=action == "wait")
            if continuation_receipt is not None:
                original = await self._input_receipt(connection, task_ref, continuation_receipt.request_key)
                if original is not None:
                    if original != continuation_receipt:
                        raise TaskConflict("task_request_conflict")
                    return current
                if (action != "continue" or continuation_receipt.task_ref != task_ref
                        or continuation_receipt.accepted_round_number != continuation_receipt.previous_round_number + 1
                        or continuation_receipt.accepted_revision != expected_revision + 1):
                    raise TaskConflict("task_continuation_invalid")
                if (continuation_receipt.previous_round_number != current.round.number
                        or current.revision != expected_revision
                        or current.state is not TaskState.WAITING_INPUT
                        or current.reason == "user_input" or current.question is not None):
                    raise TaskContinuationNotAdmitted("task_revision_conflict")
            if current.revision != expected_revision:
                raise TaskConflict("task_revision_conflict")
            if action == "continue":
                try:
                    await _require_foreground(connection, current)
                except TaskConflict as error:
                    if continuation_receipt is not None:
                        raise TaskContinuationNotAdmitted("task_foreground_changed") from error
                    raise
                await web.continue_local(connection, current, web_local_only, max(now, self._clock()))
                if current.reason == web.REVIEW:
                    await settle_answer(connection, current, finish_review=True)
            if action == "cancel":
                if current.state in _TERMINAL:
                    raise TaskConflict("task_already_terminal")
                changed = end_task(current, now, reason=reason)
                await close_unadopted_steps(connection, current, changed.updated_at)
            elif action == "revoke":
                changed = current.model_copy(
                    update={
                        "state": TaskState.REVOKED,
                        "claim_ref": None,
                        "lease_expires_at": None,
                        "result": None,
                        "question": None,
                        "question_options": (),
                        "question_step_ref": None,
                        "reason": reason,
                        "updated_at": now,
                        "metadata": await revocation_metadata(connection, current),
                        "user_inputs": (),
                        "runtime_state": None,
                    }
                )
                await redact_round_outcomes(connection, current.task_ref, now=now)
                rows = await connection.fetch_all("SELECT * FROM agent_task_steps WHERE task_ref=%s", (task_ref,))
                for row in rows:
                    redacted = step_from_row(row).model_copy(
                        update={
                            "input_json": "{}", "result_json": None, "error_code": "revoked", "updated_at": now
                        }
                    )
                    await connection.execute(
                        "UPDATE agent_task_steps SET step_json=%s WHERE task_ref=%s AND sequence=%s",
                        (step_payload(redacted), task_ref, redacted.sequence),
                    )
            elif action == "wait":
                if current.state not in {TaskState.QUEUED, TaskState.RUNNING}:
                    raise TaskConflict("task_wait_requires_active")
                return await _settle_execution_state(
                    connection, current, state=TaskState.WAITING_INPUT,
                    now=max(now, self._clock(), current.updated_at), reason=reason,
                )
            else:
                if (
                    current.state is not TaskState.WAITING_INPUT
                    or current.claim_ref is not None
                    or current.reason == "user_input"
                    or (current.question is not None)
                    or (new_round is None)
                    or (new_round.number != current.round.number + 1)
                    or (new_round.started_at != now)
                    or (new_round.deadline_at <= now)
                    or any((new_round.model_calls, new_round.tool_calls, new_round.delegation_tasks))
                ):
                    raise TaskConflict("task_continuation_invalid")
                changed = current.model_copy(
                    update={
                        "state": TaskState.QUEUED,
                        "round": new_round,
                        "runtime_state": None,
                        "result": None,
                        "question": None,
                        "question_options": (),
                        "question_step_ref": None,
                        "reason": None,
                        "updated_at": now,
                        "metadata": reset_reading(current, decision_metadata(current, "continue_task", now)),
                    }
                )
            updated = await _replace(connection, changed, expected_revision)
            if continuation_receipt is not None:
                await connection.execute(
                    "INSERT INTO agent_task_input_receipts(task_ref,request_key,receipt_json) VALUES (%s,%s,%s)",
                    (task_ref, continuation_receipt.request_key,
                     dumps_canonical_json(continuation_receipt.model_dump(mode="json"))),
                )
            return updated

    async def recover(self, owner: TaskOwner, task_ref: str, *, now: datetime) -> TaskRun:
        """核前台归属并收回过期执行权；保留原轮事实，仅返回授权前元数据。"""
        utc_microseconds(now)
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_task_context(connection, owner, task_ref)
            current = await _get(connection, owner, task_ref, metadata_only=True)
            if current.state not in {TaskState.QUEUED, TaskState.RUNNING}:
                return current
            observed = max(now, self._clock(), current.updated_at)
            if is_chat_root(current) and not is_parallel_root(current):
                foreground = await _foreground(connection, owner, current.require_conversation_id())
                if foreground.unresolved:
                    return await _settle_execution_state(
                        connection, current, state=TaskState.WAITING_INPUT,
                        now=observed, reason="task_foreground_unresolved",
                    )
                if foreground.latest is not None and foreground.latest.task_ref != task_ref:
                    return await _settle_execution_state(
                        connection, current, state=TaskState.CANCELLED,
                        now=observed, successor=foreground.latest.task_ref,
                    )
            grant = current.round.execution_identity
            if isinstance(grant, TaskWorkbenchUploadGrant) and grant.kind == "waiting_for_uploads":
                return current
            expired = observed >= current.round.deadline_at
            queued_expired = current.state is TaskState.QUEUED and expired
            lease_expired = (
                current.state is TaskState.RUNNING
                and current.lease_expires_at is not None
                and (observed >= current.lease_expires_at)
            )
            if not (queued_expired or lease_expired):
                return current
            return await _settle_execution_state(
                connection, current, state=TaskState.WAITING_INPUT if expired else TaskState.QUEUED,
                now=observed, reason="deadline_exhausted" if expired else None,
            )

    async def delete(self, owner: TaskOwner, task_ref: str) -> None:
        """明确删除已停止任务及其轮次和日志；活跃执行必须先取消或撤权。"""
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_task_context(connection, owner, task_ref)
            current = await _get(connection, owner, task_ref, metadata_only=True)
            if current.claim_ref is not None or current.state not in _TERMINAL:
                raise TaskConflict("task_delete_requires_terminal")
            await record_task_erasure(
                connection,
                task_ref=task_ref,
                owner_source=owner.source,
                owner_namespace=owner.namespace,
                principal_id=owner.principal_id,
                created_at_us=utc_microseconds(current.created_at),
                revision=current.revision,
                observed_at=self._clock(),
            )
            await connection.execute(
                (
                    "DELETE FROM agent_tasks WHERE task_ref=%s AND owner_source=%s AND "
                    "owner_namespace=%s AND principal_id=%s"
                ),
                (task_ref, *_owner(owner)),
            )


async def redact_round_outcomes(connection: PostgresTransaction, task_ref: str, *, now: datetime) -> None:
    """撤权与资料永久清理共享历史轮正文擦除，不能只清理当前任务结果。"""
    await connection.execute("DELETE FROM task_web_authorizations WHERE task_ref=%s", (task_ref,))
    await connection.execute("DELETE FROM agent_task_answer_events WHERE task_ref=%s", (task_ref,))
    await connection.execute(
        (
            "UPDATE agent_task_answer_streams SET "
            "draft_ref=NULL,text_chars=0,closed=1,minimum_sequence=next_sequence WHERE "
            "task_ref=%s"
        ),
        (task_ref,),
    )
    for row in await connection.fetch_all(
        "SELECT round_number,outcome_json FROM agent_task_rounds WHERE task_ref=%s", (task_ref,)
    ):
        outcome = outcome_from_json(row["outcome_json"], task_ref=task_ref, round_number=row["round_number"])
        redacted = outcome.model_copy(
            update={
                "state": TaskState.REVOKED,
                "result": None,
                "question": None,
                "question_options": (),
                "question_step_ref": None,
                "reason": "authorization_revoked",
                "updated_at": max(now, outcome.updated_at),
            }
        )
        await connection.execute(
            "UPDATE agent_task_rounds SET outcome_json=%s WHERE task_ref=%s AND round_number=%s",
            (dumps_canonical_json(redacted.model_dump(mode="json")), task_ref, row["round_number"]),
        )
