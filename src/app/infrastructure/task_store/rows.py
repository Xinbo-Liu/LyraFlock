"""任务行与应用 DTO 的规范 JSON 转换；索引列必须与原快照一致。"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.runtime.tool_catalog import ToolSpec
from app.application.plugins.snapshots import decode_round_catalog
from app.application.tasks.models import (
    ExecutionRound,
    TaskContinuationReceipt,
    TaskInputReceipt,
    TaskRoundSnapshot,
    TaskRun,
    TaskStep,
)
from app.infrastructure.postgres import PostgresRow, utc_microseconds
from app.infrastructure.postgres.values import (
    optional_record_text,
    required_record_integer,
    required_record_text,
)

_RECEIPT = TypeAdapter(TaskInputReceipt | TaskContinuationReceipt)
ROUND_SNAPSHOT_BODY_FIELDS = frozenset({"result", "question", "question_options", "question_step_ref", "reason"})
STEP_RESULT_METADATA_COLUMNS = (
    "((step_json)::json #>> '{kind}') AS kind,((step_json)::json #>> '{state}') AS state,"
    "json_typeof((step_json)::json -> 'result_json') AS result_type,"
    "json_typeof((step_json)::json -> 'error_code') AS error_type,"
    "((step_json)::json #>> '{error_code}') AS error_code,"
    "(step_json IS JSON OBJECT WITH UNIQUE KEYS) AS step_valid,"
    "CASE WHEN json_typeof((step_json)::json -> 'result_json')='string' THEN "
    "(((step_json)::json #>> '{result_json}') IS JSON OBJECT WITH UNIQUE KEYS) END AS result_valid"
)


def validate_step_result_presence(*, state: str, has_result: bool, error_code: str | None) -> None:
    """完成事实须有结果或明确错误；尚未采用的调用不能携带结果。"""
    if state not in {"dispatched", "completed", "unknown"}:
        raise ValueError("任务步骤状态非法")
    if has_result and state != "completed":
        raise ValueError("未完成调用不能携带采用结果")
    if not has_result and state == "completed" and not error_code:
        raise ValueError("完成步骤缺少结果或明确错误")


def step_result_presence(row: PostgresRow) -> bool:
    """核库内投影的原对象和结果类型；正文留在数据库，缺损记录不成为空来源。"""
    with task_snapshot_errors():
        kind = optional_record_text(row["kind"], "task_step.kind")
        result_type = optional_record_text(row["result_type"], "task_step.result_type")
        error_type = optional_record_text(row["error_type"], "task_step.error_type")
        if (row["step_valid"] is not True or kind not in {"model", "tool", "delegation", "validation"}
                or result_type not in {"string", "null"} or error_type not in {"string", "null"}):
            raise ValueError("任务步骤结果元数据不完整")
        error_code = optional_record_text(row["error_code"], "task_step.error_code")
        if (error_code is None) != (error_type == "null"):
            raise ValueError("任务步骤错误类型不一致")
        has_result = result_type == "string"
        if has_result and row["result_valid"] is not True:
            raise ValueError("任务步骤结果不是无歧义对象")
        validate_step_result_presence(state=required_record_text(row["state"], "task_step.state"),
                                      has_result=has_result, error_code=error_code)
    return has_result


def load_task_json_object(raw: str, *, field_name: str, canonical: bool = True) -> dict[str, object]:
    """通用任务 JSON 拒绝重复键、非有限数和非法 Unicode；持久外层还须匹配唯一稳定字节格式。"""
    value = loads_strict_json(raw)
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} 必须是 JSON 对象")
    if canonical or "\\u" in raw:
        encoded = dumps_canonical_json(value)
        if canonical and encoded != raw:
            raise ValueError(f"{field_name} 不符合任务持久 JSON 规范")
    elif not raw.isascii():
        # 没有 Unicode 转义时，字符串的非 ASCII 码点全部来自原文。
        raw.encode("utf-8")
    return value


@contextmanager
def task_snapshot_errors() -> Iterator[None]:
    """持久解码失败属于内部数据错误，不作为用户参数错误返回。"""
    try:
        yield
    except ValueError as error:
        raise RuntimeError("task_snapshot_invalid") from error


def require_complete_round(raw: str, round: ExecutionRound, *, metadata_only: bool = False) -> None:
    """核对原轮参数和消耗。字节不同的记录分别核验规范编码与字段完整性。"""
    fields = round.model_dump(mode="json", exclude={"execution_identity"} if metadata_only else None)
    if dumps_canonical_json(fields) == raw:
        return
    field_name = "task_round_budget" if metadata_only else "task_round"
    if load_task_json_object(raw, field_name=field_name) != fields:
        raise RuntimeError("task_round_snapshot_incomplete")


def round_from_json(raw: str) -> ExecutionRound:
    """解码完整持久轮；历史目录的受限投影在其读取入口单独核对。"""
    with task_snapshot_errors():
        round = ExecutionRound.model_validate_json(raw)
        require_complete_round(raw, round)
    return round


def task_payload(run: TaskRun) -> str:
    """任务快照不重复保存执行轮；历史轮由独立表保留。"""
    return dumps_canonical_json(run.model_dump(mode="json", exclude={"round"}))


def round_payload(round: ExecutionRound) -> str:
    """保存原执行轮截止与调用预约消耗，恢复不重置预算。"""
    return dumps_canonical_json(round.model_dump(mode="json"))


def outcome_payload(run: TaskRun) -> str:
    """当前轮的结果单独存储，下一轮受理只增加新记录。"""
    return dumps_canonical_json(TaskRoundSnapshot.from_run(run).model_dump(mode="json"))


def step_payload(step: TaskStep) -> str:
    """保存完整原生模型轮次及工具收据；公开进度由应用另做有限投影。"""
    return dumps_canonical_json(step.model_dump(mode="json"))


def receipt_from_json(raw: str, *, task_ref: str, request_key: str) -> TaskInputReceipt | TaskContinuationReceipt:
    """原补答或重试回执必须完整且绑定查询身份，不用默认值补齐原轮次。"""
    with task_snapshot_errors():
        receipt = _RECEIPT.validate_json(raw)
        if dumps_canonical_json(receipt.model_dump(mode="json")) != raw:
            raise ValueError("任务操作回执不完整或不符合持久 JSON 规范")
        if (receipt.task_ref, receipt.request_key) != (task_ref, request_key):
            raise ValueError("任务操作回执与原受理身份不一致")
        previous = (receipt.previous_round_number if isinstance(receipt, TaskContinuationReceipt)
                    else receipt.answered_round_number)
        if receipt.accepted_round_number != previous + 1:
            raise ValueError("任务操作回执的受理轮次与原轮次不连续")
    return receipt


def outcome_from_json(raw: str, *, task_ref: str, round_number: int, metadata_only: bool = False) -> TaskRoundSnapshot:
    """完整结果与 SQL 核权投影分别校验，不能补正文或改变原轮身份。"""
    with task_snapshot_errors():
        snapshot = TaskRoundSnapshot.model_validate_json(raw)
        document = snapshot.model_dump(mode="json", exclude=set(ROUND_SNAPSHOT_BODY_FIELDS) if metadata_only else None)
        if dumps_canonical_json(document) != raw:
            raise ValueError("任务历史结果不完整或不符合持久 JSON 规范")
        if (snapshot.task_ref, snapshot.round_number) != (task_ref, round_number):
            raise ValueError("任务历史结果与原任务轮次不一致")
    return snapshot


def task_from_row(row: PostgresRow, *, metadata_only: bool = False) -> TaskRun:
    """在暴露 DTO 前核对快照、当前轮及 SQL 查询使用的归属索引。"""
    with task_snapshot_errors():
        payload = load_task_json_object(
            required_record_text(row["payload_json"], "agent_tasks.payload_json"), field_name="task_payload"
        )
        round_document = load_task_json_object(
            required_record_text(row["round_json"], "agent_task_rounds.round_json"), field_name="task_round"
        )
        run = TaskRun.model_validate_json(dumps_canonical_json({**payload, "round": round_document}))
        excluded = {"result", "question", "question_options", "user_inputs", "runtime_state"} if metadata_only else None
        document = run.model_dump(mode="json", exclude=excluded)
        if round_document != document.pop("round"):
            raise RuntimeError("task_round_snapshot_incomplete")
        if payload != document:
            raise ValueError("任务持久快照字段与模型不一致")
        if run.runtime_state is not None:
            load_task_json_object(run.runtime_state, field_name="task_runtime", canonical=False)
        expected = (
            run.task_ref,
            run.owner.source,
            run.owner.namespace,
            run.owner.principal_id,
            run.request_key,
            run.input_digest,
            run.state.value,
            run.revision,
            run.round.number,
            run.claim_ref,
            None if run.lease_expires_at is None else utc_microseconds(run.lease_expires_at),
        )
        observed = tuple(
            row[name]
            for name in (
                "task_ref",
                "owner_source",
                "owner_namespace",
                "principal_id",
                "request_key",
                "input_digest",
                "state",
                "revision",
                "current_round",
                "claim_ref",
                "lease_expires_at",
            )
        )
        if observed != expected:
            raise ValueError("任务快照与当前归属或执行轮索引不一致")
    return run


def step_from_row(row: PostgresRow) -> TaskStep:
    """步骤身份与序号来自原日志；损坏数据不能转换成另一调用。"""
    with task_snapshot_errors():
        raw = required_record_text(row["step_json"], "agent_task_steps.step_json")
        step = TaskStep.model_validate_json(raw)
        if step_payload(step) != raw:
            raise ValueError("任务步骤快照不完整或不符合持久 JSON 规范")
        validate_step_result_presence(state=step.state, has_result=step.result_json is not None,
                                      error_code=step.error_code)
        load_task_json_object(step.input_json, field_name="task_step.input", canonical=False)
        if step.result_json is not None:
            load_task_json_object(step.result_json, field_name="task_step.result", canonical=False)
        if (step.task_ref, step.sequence, step.round_number, step.step_ref) != (
            required_record_text(row["task_ref"], "agent_task_steps.task_ref"),
            required_record_integer(row["sequence"], "agent_task_steps.sequence"),
            required_record_integer(row["round_number"], "agent_task_steps.round_number"),
            required_record_text(row["step_ref"], "agent_task_steps.step_ref"),
        ):
            raise ValueError("任务步骤快照与调用身份不一致")
    return step


def project_knowledge_operations(
    steps: tuple[TaskStep, ...], round_catalogs: Mapping[int, str | None],
) -> tuple[TaskStep, ...]:
    """按原轮合同投影实际调用的知识归属；每轮只解码一次，不写回持久日志。"""
    catalogs: dict[int, dict[str, ToolSpec]] = {}
    projected: list[TaskStep] = []
    for step in steps:
        if step.kind != "tool":
            projected.append(step)
            continue
        document = round_catalogs.get(step.round_number)
        knowledge_operation = None
        if document is not None:
            if step.round_number not in catalogs:
                catalogs[step.round_number] = {
                    spec.tool_ref: spec for spec in decode_round_catalog(document).tools
                }
            call = load_task_json_object(step.input_json, field_name="task_step.input", canonical=False)
            reference, arguments = call.get("tool_ref"), call.get("arguments")
            if not isinstance(reference, str) or not isinstance(arguments, dict):
                raise ValueError("工具步骤缺少原调用身份或参数")
            spec = catalogs[step.round_number].get(reference)
            operation = None if spec is None else spec.selected_operation(arguments)
            knowledge_operation = operation is not None and operation.authorization == "knowledge"
        projected.append(step.model_copy(update={"knowledge_operation": knowledge_operation}))
    return tuple(projected)
