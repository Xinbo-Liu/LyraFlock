"""任务轮次与步骤的有界 SQL 投影；读取前由仓储核验账户归属与会话可见性。"""

from dataclasses import fields
from datetime import datetime

from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.native_model import ModelUsage
from agent_contracts.tasks.models import ReadingCoverage, TaskObservation
from app.application.answers.attachment_coverage import attachment_coverage, attachment_image_counts
from app.application.tasks.attachment_tool import attachment_tool_spec
from app.application.tasks.control_tool_specs import TASK_CONTROL_SPECS
from app.application.tasks.errors import TaskNotFound
from app.application.tasks.history_views import (
    TaskAttachmentReading,
    TaskHistoryEvent,
    TaskHistoryEvents,
    TaskHistoryPage,
    TaskHistoryRound,
    TaskRejectionIssue,
    task_activity,
)
from app.application.tasks.models import ExecutionRound, TaskConsumption, TaskRun, TaskTokenUsage
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.reasons import public_task_reason
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.task_store.rows import (
    ROUND_SNAPSHOT_BODY_FIELDS,
    STEP_RESULT_METADATA_COLUMNS,
    load_task_json_object,
    outcome_from_json,
    require_complete_round,
    step_result_presence,
    task_snapshot_errors,
)
from app.policies.assistant_output import PublicAssistantOutputError, validate_public_assistant_content_security
from app.schemas.attachments import AttachmentFilename

_COVERAGE = TypeAdapter(tuple[ReadingCoverage, ...])
_READ_RECEIPT = TypeAdapter(TaskObservation)
_ATTACHMENT_NUMBER = TypeAdapter(int)
_ATTACHMENT_FILENAME = TypeAdapter(AttachmentFilename)
_MODEL_USAGE_FIELDS = frozenset(field.name for field in fields(ModelUsage))
_EMPTY_USAGE = TaskTokenUsage()
_REJECTION_TOOLS = ("assistant.text", *(spec.tool_ref for spec in TASK_CONTROL_SPECS))


async def read_round_history(
    connection: PostgresTransaction, run: TaskRun, before_round: int | None
) -> TaskHistoryPage:
    """核对原轮预算与结果身份，仅返回安全元数据，不加载答案、执行身份或步骤账本。"""
    rows = await connection.fetch_all(
        (
            "SELECT round_number,app_core.project_json_fields(round_json,ARRAY['execution"
            "_identity']) AS budget,app_core.project_json_fields(outcome_json,%s::text[]) AS outcome,"
            "((outcome_json)::json #>> '{reason}') AS reason FROM "
            "agent_task_rounds WHERE task_ref=%s AND round_number<%s ORDER BY "
            "round_number DESC LIMIT %s"
        ),
        (sorted(ROUND_SNAPSHOT_BODY_FIELDS), run.task_ref, before_round or run.round.number + 1,
         TASK_POLICY.history_rounds + 1),
    )
    items = []
    for row in rows[: TASK_POLICY.history_rounds]:
        with task_snapshot_errors():
            budget = ExecutionRound.model_validate_json(row["budget"])
            if budget.number != row["round_number"]:
                raise ValueError("task_round_index_mismatch")
            require_complete_round(row["budget"], budget, metadata_only=True)
            outcome = outcome_from_json(
                row["outcome"], task_ref=run.task_ref, round_number=budget.number, metadata_only=True,
            )
            items.append(
                TaskHistoryRound(
                    round_number=budget.number,
                    state=outcome.state,
                    started_at=budget.started_at,
                    updated_at=outcome.updated_at,
                    deadline_at=budget.deadline_at,
                    timeout_seconds=budget.timeout_seconds,
                    limits=budget.limits,
                    usage=TaskConsumption(
                        model_calls=budget.model_calls,
                        tool_calls=budget.tool_calls,
                        delegation_tasks=budget.delegation_tasks,
                        token_usage=budget.token_usage,
                    ),
                    reason_code=public_task_reason(row["reason"]),
                )
            )
    return TaskHistoryPage(
        task_ref=run.task_ref,
        current_round=run.round.number,
        revision=run.revision,
        total_usage=run.total_usage,
        items=tuple(items),
        next_before_round=items[-1].round_number if len(rows) > TASK_POLICY.history_rounds else None,
    )


def _event_usage(raw: str) -> TaskTokenUsage:
    """核对步骤中每份原始计量回执，再按执行轮相同的规则累计。"""
    if raw == "{}":
        return _EMPTY_USAGE
    reports = []
    for record in load_task_json_object(raw, field_name="task_model_usage", canonical=False).values():
        if not isinstance(record, dict):
            raise ValueError("task_model_usage_invalid")
        if record.keys() != _MODEL_USAGE_FIELDS:
            raise ValueError("task_model_usage_incomplete")
        reports.append(ModelUsage(**record))
    return _EMPTY_USAGE.with_reports(reports)


def _visible_filename(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    name = _ATTACHMENT_FILENAME.validate_python(value, strict=True)
    try:
        validate_public_assistant_content_security(name, "attachment_filename")
    except PublicAssistantOutputError:
        return None
    return name


def _reading_receipt(raw: str) -> TaskObservation:
    """聚合和单条回执都要求完整的覆盖字段，缺失的边界不能默认成已读。"""
    with task_snapshot_errors():
        data = load_task_json_object(raw, field_name="attachment_reading", canonical=False)
        receipt = _READ_RECEIPT.validate_json(raw, strict=True)
        if data.get("reading_coverage") != _COVERAGE.dump_python(receipt.reading_coverage, mode="json"):
            raise ValueError("task_reading_coverage_incomplete")
        return receipt


async def _attachment_readings(
    connection: PostgresTransaction, task_ref: str, round_number: int,
) -> tuple[TaskAttachmentReading, ...]:
    """从完整原轮选取有版本绑定的阅读元数据。步骤翻页不改变累计范围，正文与模型结果留在仓储。"""
    rows = await connection.fetch_all("""
        SELECT json_build_object('tool_ref', o->>'tool_ref', 'status', o->>'status', 'text', '',
            'source_bindings', o->'source_bindings', 'reading_coverage', o->'reading_coverage',
            'data', json_strip_nulls(json_build_object('page', o#>'{data,page}', 'images', o#>'{data,images}',
                'attachment_number', o#>'{data,attachment_number}', 'filename', o#>'{data,filename}')))::text AS receipt
        FROM agent_task_steps s
        CROSS JOIN LATERAL (SELECT (s.step_json::json->>'result_json')::json AS o) r
        WHERE s.task_ref=%s AND s.round_number=%s AND s.step_json::json->>'kind'='tool'
            AND s.step_json::json->>'state'='completed' AND o->>'tool_ref'=%s
            AND (s.step_json::json->>'input_json')::json->>'tool_ref'=o->>'tool_ref'
            AND json_array_length(o->'source_bindings')=1 AND o#>>'{source_bindings,0,kind}'='attachment'
        ORDER BY s.sequence
        """, (task_ref, round_number, attachment_tool_spec().tool_ref))
    receipts = (_reading_receipt(row["receipt"]) for row in rows)
    summaries = []
    for file in attachment_coverage(receipts).values():
        data = file.observations[-1].data
        number = data.get("attachment_number")
        if type(number) is not int:
            continue
        read, total = attachment_image_counts(file.observations)
        summary = TaskAttachmentReading(attachment_number=number, filename=_visible_filename(data.get("filename")),
            text_state=("complete" if file.complete_text else "partial" if file.windows else
                        "unavailable" if not file.located else None),
            characters=file.unique_text_characters() if file.windows else None, images_read=read, images_total=total)
        summaries.append(summary)
    return tuple(sorted(summaries, key=lambda item: item.attachment_number))


async def read_event_history(
    connection: PostgresTransaction, run: TaskRun, round_number: int, before_sequence: int | None,
    after_sequence: int | None = None,
) -> TaskHistoryEvents:
    """复用任务、轮次及序号索引；页内正序，不取出任何原始模型输入或结果。"""
    if not 1 <= round_number <= run.round.number:
        raise TaskNotFound("task_round_not_found")
    forward = after_sequence is not None
    boundary = after_sequence if forward else before_sequence
    cursor = (" AND sequence>%s" if forward else " AND sequence<%s") if boundary is not None else ""
    arguments = (
        attachment_tool_spec().tool_ref,
        attachment_tool_spec().tool_ref,
        list(_REJECTION_TOOLS),
        run.task_ref,
        round_number,
        *((boundary,) if boundary is not None else ()),
        TASK_POLICY.history_events + 1,
    )
    rows = await connection.fetch_all(
        (
            "SELECT sequence,round_number,CASE WHEN (s.step_json::json ->> 'parent_step_ref') IS NOT NULL "
            "THEN (SELECT parent.sequence FROM agent_task_steps parent "
            "WHERE parent.task_ref=s.task_ref AND parent.round_number=s.round_number "
            "AND parent.step_ref=(s.step_json::json ->> 'parent_step_ref')) END AS parent_sequence,"
            + STEP_RESULT_METADATA_COLUMNS + ",((step_json)::json #>> "
            "'{created_at}') AS created_at,((step_json)::json #>> '{updated_at}') AS "
            "updated_at,(step_json::json -> 'model_usage')::text AS model_usage,"
            "CASE WHEN json_typeof(step_json::json -> 'dispatches')='array' THEN "
            "(SELECT COUNT(*) FROM json_array_elements(step_json::json -> 'dispatches') "
            "WHERE value ->> 'kind'='model') END AS "
            "model_calls,CASE WHEN ((step_json)::json #>> '{kind}')!='model' THEN "
            "((((step_json)::json #>> '{input_json}'))::json #>> '{tool_ref}') END AS "
            "tool_ref,CASE WHEN ((step_json)::json #>> '{kind}')!='model' THEN "
            "((((step_json)::json #>> '{result_json}'))::json #>> '{status}') END AS "
            "result_status,CASE WHEN ((step_json)::json #>> '{kind}')='tool' "
            "AND ((step_json)::json #>> '{result_json}') IS NOT NULL THEN "
            "COALESCE(((step_json::json ->> 'result_json')::json -> 'reading_coverage')::text,'null') "
            "END AS reading_coverage,CASE WHEN ((step_json)::json #>> '{kind}')='tool' "
            "AND (((step_json)::json #>> '{input_json}')::json #>> '{tool_ref}')=%s "
            "THEN (((step_json)::json #>> '{result_json}')::json #> '{data,attachment_number}')::text "
            "END AS attachment_number,CASE WHEN ((step_json)::json #>> '{kind}')='tool' "
            "AND (((step_json)::json #>> '{input_json}')::json #>> '{tool_ref}')=%s "
            "THEN (((step_json)::json #>> '{result_json}')::json #> '{data,filename}')::text "
            "END AS attachment_filename,CASE WHEN ((step_json)::json #>> '{kind}')!='model' "
            "AND ((((step_json)::json #>> '{result_json}'))::json #>> "
            "'{status}')='rejected' AND (CASE WHEN ((step_json)::json #>> "
            "'{kind}')='validation' THEN 'assistant.text' ELSE ((((step_json)::json #>> "
            "'{input_json}'))::json #>> '{tool_ref}') END)=ANY(%s) THEN "
            "NULLIF((((step_json)::json ->> 'result_json')::json #> '{data,output_rejection}')::text,'null') "
            "END AS rejection "
            "FROM agent_task_steps s WHERE task_ref=%s AND round_number=%s"
        )
        + cursor
        + (" ORDER BY sequence LIMIT %s" if forward else " ORDER BY sequence DESC LIMIT %s"),
        arguments,
    )
    events = []
    window = rows[: TASK_POLICY.history_events]
    for row in window if forward else reversed(window):
        with task_snapshot_errors():
            step_result_presence(row)
            if row["model_calls"] is None:
                raise ValueError("task_dispatches_invalid")
            owner = "assistant.text" if row["kind"] == "validation" else row["tool_ref"]
            rejection = (
                load_task_json_object(row["rejection"], field_name="task_rejection", canonical=False)
                if row["rejection"] is not None and row["kind"] != "model"
                and row["result_status"] == "rejected" and owner in _REJECTION_TOOLS
                else {}
            )
            category, issues = rejection.get("category"), rejection.get("issues", [])
            if (category is not None and not isinstance(category, str)) or not isinstance(issues, list):
                raise ValueError("task_rejection_invalid")
            rejection_count = None
            if rejection:
                count = rejection.get("consecutive_count")
                if type(count) is not int or count < 1:
                    raise ValueError("task_rejection_count_invalid")
                rejection_count = count
            coverage: tuple[ReadingCoverage, ...] = ()
            coverage_json = row["reading_coverage"]
            if coverage_json is not None:
                coverage = _COVERAGE.validate_json(coverage_json, strict=True)
                if loads_strict_json(coverage_json) != _COVERAGE.dump_python(coverage, mode="json"):
                    raise ValueError("task_reading_coverage_incomplete")
            attachment_number, attachment_filename = None, None
            if row["attachment_number"] is not None:
                attachment_number = _ATTACHMENT_NUMBER.validate_json(row["attachment_number"], strict=True)
                if row["attachment_filename"] is not None:
                    attachment_filename = _visible_filename(loads_strict_json(row["attachment_filename"]))
            events.append(
                TaskHistoryEvent(
                    sequence=row["sequence"],
                    parent_sequence=row["parent_sequence"],
                    activity=task_activity(row["kind"], row["tool_ref"], has_coverage=bool(coverage),
                                           interrupted=bool(row["error_code"]) or row["state"] == "unknown"
                                           or row["result_status"] in {"unavailable", "rejected", "needs_input"}),
                    round_number=round_number,
                    kind=row["kind"],
                    state=row["state"],
                    created_at=datetime.fromisoformat(row["created_at"]),
                    completed_at=None if row["state"] == "dispatched" else datetime.fromisoformat(row["updated_at"]),
                    tool_ref=row["tool_ref"]
                    or ("assistant.text" if category == "completion_protocol" else None),
                    result_status=row["result_status"],
                    reason_code=public_task_reason(row["error_code"]),
                    rejection_category=category,
                    rejection_count=rejection_count,
                    issues=tuple(TaskRejectionIssue.model_validate(issue, extra="ignore") for issue in issues),
                    model_calls=max(row["model_calls"], int(row["kind"] == "model")),
                    token_usage=_event_usage(row["model_usage"]),
                    reading_coverage=coverage,
                    attachment_number=attachment_number,
                    attachment_filename=attachment_filename,
                )
            )
    more = len(rows) > len(window)
    resume = None
    if before_sequence is None:
        resume = next((item.sequence - 1 for item in events if item.state == "dispatched"),
                      events[-1].sequence if events else after_sequence or 0)
        if not forward and more:
            # 最新页可能排在尚未闭合的委派之后，恢复点必须覆盖那个父项。
            earlier = await connection.fetch_one(
                "SELECT sequence FROM agent_task_steps WHERE task_ref=%s AND round_number=%s AND sequence<%s "
                "AND step_json::json ->> 'state'='dispatched' ORDER BY sequence LIMIT 1",
                (run.task_ref, round_number, events[0].sequence),
            )
            if earlier:
                resume = earlier["sequence"] - 1
    return TaskHistoryEvents(
        task_ref=run.task_ref,
        round_number=round_number,
        revision=run.revision,
        items=tuple(events),
        attachment_readings=await _attachment_readings(connection, run.task_ref, round_number),
        next_before_sequence=events[0].sequence if not forward and more else None,
        next_after_sequence=events[-1].sequence if forward and more else None,
        resume_after_sequence=resume,
    )
