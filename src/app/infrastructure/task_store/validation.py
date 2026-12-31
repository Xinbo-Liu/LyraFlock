"""任务、执行轮、步骤和用户操作回执的持久一致性校验；损坏事实失败关闭，不改写、补齐或重新派发。"""

from __future__ import annotations

from datetime import datetime

from pydantic import TypeAdapter

from agent_contracts.runtime.native_model import ModelTurn
from agent_contracts.tasks.models import TASK_DELIVERY_GAPS, TaskAskUser, TaskObservation, validate_question_answer
from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.auth.task_identity_models import task_execution_source
from app.application.tasks.models import (
    QUESTION_OUTCOME,
    ExecutionRound,
    TaskRoundSnapshot,
    TaskRun,
    TaskState,
    TaskStep,
)
from app.application.tasks.observation_references import read_task_observation, validate_reread_step
from app.application.tasks.runtime_snapshot import read_runtime_snapshot
from app.infrastructure.postgres import PostgresTransaction, utc_microseconds
from app.infrastructure.postgres.values import required_record_integer, required_record_text
from app.infrastructure.task_store.answer_stream import validate_answer_streams
from app.infrastructure.task_store.plugin_sources import validate_plugin_sources
from app.infrastructure.task_store.rows import (
    load_task_json_object,
    outcome_from_json,
    receipt_from_json,
    round_from_json,
    step_from_row,
    task_from_row,
    validate_step_result_presence,
)
from app.infrastructure.task_store.web import validate_records as validate_web_records

_NATIVE_TURN = TypeAdapter(ModelTurn)


def _ordered_times(start: datetime, end: datetime) -> None:
    """按 UTC 微秒校验持久时间，拒绝无时区或逆序记录。"""
    if utc_microseconds(start) > utc_microseconds(end):
        raise ValueError("任务 durable 时间逆序")


def _validate_outcome(run: TaskRun | TaskRoundSnapshot) -> None:
    """完整、部分交付与追问分别核对。取消可保留原轮已核内容，撤权不能保留。"""
    partial = run.result.partial_reason if run.result else None
    if run.reason in TASK_DELIVERY_GAPS or partial:
        paused = run.state in {TaskState.WAITING_INPUT, TaskState.FAILED} and run.reason == partial
        ended = run.state is TaskState.CANCELLED and run.reason in {"user_cancelled", "task_superseded"}
        if (not partial or not (paused or ended) or run.question is not None
                or run.question_step_ref is not None or run.question_options):
            raise ValueError("任务状态与部分交付回执不一致")
        return
    if run.question is None:
        if run.question_step_ref is not None or run.question_options:
            raise ValueError("任务没有问题但保留原步骤或选项")
        if (run.state is TaskState.COMPLETED) != (run.result is not None):
            raise ValueError("任务状态与结果不一致")
    else:
        waiting = run.state is TaskState.WAITING_INPUT and run.reason == "user_input"
        ended = run.state is TaskState.CANCELLED and run.reason in {"user_cancelled", "task_superseded"}
        if not (waiting or ended) or not run.question_step_ref:
            raise ValueError("任务问题必须绑定待答或已结束的原步骤")
        TaskAskUser(question=run.question, options=run.question_options)


def validate_task_run(run: TaskRun) -> None:
    """状态与租约、结果和执行轮必须自洽，撤权后不允许遗留派生正文。"""
    _ordered_times(run.created_at, run.updated_at)
    _ordered_times(run.created_at, run.round.started_at)
    _ordered_times(run.round.started_at, run.updated_at)
    if run.state is TaskState.RUNNING:
        if not run.claim_ref or run.lease_expires_at is None:
            raise ValueError("运行任务缺少执行租约")
        _ordered_times(run.updated_at, run.lease_expires_at)
        if run.lease_expires_at > run.round.deadline_at:
            raise ValueError("任务租约超过原轮截止")
    elif run.claim_ref is not None or run.lease_expires_at is not None:
        raise ValueError("非运行任务保留执行租约")
    _validate_outcome(run)
    if run.state is TaskState.REVOKED and ("history" in run.metadata or run.user_inputs):
        raise ValueError("撤权任务残留继承的对话正文")
    if run.state is TaskState.REVOKED and run.runtime_state is not None:
        raise ValueError("撤权任务残留私有执行内容")
    if run.runtime_state is not None:
        snapshot = read_runtime_snapshot(run.runtime_state)
        if (
            snapshot.root_ref != run.task_ref
            or snapshot.deadline_unix != run.round.deadline_at.timestamp()
            or snapshot.limits != run.round.limits
            or (snapshot.model_calls != run.round.model_calls)
            or (snapshot.tool_calls != run.round.tool_calls)
            or (snapshot.delegations != run.round.delegation_tasks)
        ):
            raise ValueError("原生快照与原执行轮不一致")


def validate_task_step_result(step: TaskStep) -> TaskObservation | None:
    """写入和持久记录复核共用已采用结果合同，拒绝损坏的原生模型批次。"""
    validate_step_result_presence(state=step.state, has_result=step.result_json is not None, error_code=step.error_code)
    if step.result_json is None:
        return None
    if step.kind in {"tool", "delegation"}:
        return read_task_observation(step.result_json)
    load_task_json_object(step.result_json, field_name="task_step.result", canonical=False)
    if step.kind == "model":
        _NATIVE_TURN.validate_json(step.result_json, strict=True)
    return None


async def _validate_step(
    step: TaskStep,
    run: TaskRun,
    round: ExecutionRound,
    previous: dict[str, TaskStep],
    observations: dict[str, TaskObservation],
    observation: TaskObservation | None,
    inherited_bindings: tuple[TaskSourceBinding, ...],
    result_original: TaskStep | None = None,
) -> None:
    """核步骤时间、父子身份、撤权残留与已校验观察的回读关系。"""
    _ordered_times(round.started_at, step.created_at)
    _ordered_times(step.created_at, step.updated_at)
    _ordered_times(step.updated_at, run.updated_at)
    if step.parent_step_ref is not None:
        parent = previous.get(step.parent_step_ref)
        if parent is None or parent.kind != "delegation" or parent.round_number != step.round_number:
            raise ValueError("任务步骤父调用缺失或跨执行轮")
    if run.state is TaskState.REVOKED:
        if step.input_json != "{}" or step.result_json is not None or step.error_code != "revoked":
            raise ValueError("撤权任务残留步骤正文")
    elif step.state == "completed" and observation is not None:
        observations[step.step_ref] = observation
        await validate_reread_step(
            step,
            steps=previous,
            source_scope=run.source_scope,
            maximum_depth=round.limits.delegation_depth,
            observations=observations,
            inherited_bindings=inherited_bindings,
            result_original=result_original,
        )


async def validate_task_records(connection: PostgresTransaction) -> None:
    """逐任务验证执行轮、步骤日志和用户操作回执，供会话库离线复核只读调用。"""
    await validate_answer_streams(connection)
    orphan = await connection.fetch_one(
        "SELECT 1 FROM agent_task_rounds r LEFT JOIN agent_tasks t ON "
        "t.task_ref=r.task_ref WHERE t.task_ref IS NULL UNION ALL SELECT 1 FROM "
        "agent_task_steps s LEFT JOIN agent_task_rounds r ON r.task_ref=s.task_ref "
        "AND r.round_number=s.round_number WHERE r.task_ref IS NULL UNION ALL SELECT 1 FROM "
        "task_web_authorizations w LEFT JOIN agent_tasks t ON t.task_ref=w.task_ref "
        "WHERE t.task_ref IS NULL OR t.state='revoked' OR "
        "t.payload_json::json #>> '{metadata,web_selection_v1,grant_ref}' IS DISTINCT FROM w.grant_ref LIMIT 1"
    )
    if orphan is not None:
        raise ValueError("任务执行轮、步骤或网页授权缺少匹配的父记录")
    for row in await connection.fetch_all(
        "SELECT t.*,r.round_json FROM agent_tasks t LEFT JOIN agent_task_rounds r ON "
        "r.task_ref=t.task_ref AND r.round_number=t.current_round"
    ):
        if row["round_json"] is None:
            raise ValueError("任务缺少其当前执行轮")
        run = task_from_row(row)
        validate_task_run(run)
        inherited = run.inherited_bindings
        rounds: dict[int, ExecutionRound] = {}
        outcomes: dict[int, TaskRoundSnapshot] = {}
        for round_row in await connection.fetch_all(
            (
                "SELECT round_number,round_json,outcome_json FROM agent_task_rounds WHERE "
                "task_ref=%s ORDER BY round_number"
            ),
            (run.task_ref,),
        ):
            raw = required_record_text(round_row["round_json"], "agent_task_rounds.round_json")
            round = round_from_json(raw)
            grant = round.execution_identity
            if grant is not None and (
                run.owner.source != task_execution_source(grant)
                or grant.task_ref != run.task_ref
                or grant.authorization_space_ref != run.owner.namespace
                or (grant.principal_id != run.owner.principal_id)
            ):
                raise ValueError("历史执行轮委托与任务归属不一致")
            if round.number != required_record_integer(round_row["round_number"], "task_round.number"):
                raise ValueError("任务轮次索引与原快照不一致")
            if round.number != len(rounds) + 1 or round.number > run.round.number:
                raise ValueError("任务执行轮不连续或超过当前轮")
            _ordered_times(run.created_at if not rounds else rounds[len(rounds)].started_at, round.started_at)
            rounds[round.number] = round
            outcome_raw = required_record_text(round_row["outcome_json"], "agent_task_rounds.outcome_json")
            outcome = outcome_from_json(outcome_raw, task_ref=run.task_ref, round_number=round.number)
            _validate_outcome(outcome)
            if round.number == run.round.number and outcome != TaskRoundSnapshot.from_run(run):
                raise ValueError("当前任务与本轮结果快照不一致")
            if run.state is TaskState.REVOKED and (outcome.result is not None or outcome.question is not None):
                raise ValueError("撤权任务残留历史轮正文")
            outcomes[round.number] = outcome
        previous: dict[str, TaskStep] = {}
        observations: dict[str, TaskObservation] = {}
        dispatch_refs: set[str] = set()
        counts = {number: {"model": 0, "tool": 0} for number in rounds}
        for step_row in await connection.fetch_all(
            "SELECT * FROM agent_task_steps WHERE task_ref=%s ORDER BY sequence", (run.task_ref,)
        ):
            step = step_from_row(step_row)
            if step.sequence != len(previous) + 1 or step.round_number not in rounds:
                raise ValueError("任务步骤不连续或缺少原执行轮")
            observation = validate_task_step_result(step)
            result_original = await validate_plugin_sources(connection, run, step, observation,
                                                             rounds[step.round_number], inherited)
            await _validate_step(step, run, rounds[step.round_number], previous, observations, observation,
                                 inherited, result_original)
            for dispatch in step.dispatches:
                if dispatch.invocation_ref in dispatch_refs:
                    raise ValueError("任务外呼引用重复")
                dispatch_refs.add(dispatch.invocation_ref)
            previous[step.step_ref] = step
            if step.kind in {"model", "tool", "delegation"}:
                counts[step.round_number]["model" if step.kind == "model" else "tool"] += 1
        await validate_web_records(connection, run, previous, observations)
        for number, outcome in outcomes.items():
            if outcome.question is not None:
                question_step = previous.get(outcome.question_step_ref or "")
                decision = (
                    None
                    if question_step is None or question_step.result_json is None
                    else QUESTION_OUTCOME.validate_json(question_step.result_json, strict=True)
                )
                if (
                    question_step is None
                    or question_step.round_number != number
                    or question_step.parent_step_ref is not None
                    or (question_step.state != "completed")
                    or (decision is None)
                    or (decision.question != outcome.question)
                    or (decision.options != outcome.question_options)
                    or (decision.report != outcome.result)
                ):
                    raise ValueError("任务问题没有绑定原轮已采用的根问题步骤")
        for item in run.user_inputs:
            origin = outcomes.get(item.round_number)
            if (
                origin is None
                or origin.question_step_ref != item.question_step_ref
                or origin.question != item.question
                or (item.round_number >= run.round.number)
            ):
                raise ValueError("补答记录与原问题轮次不一致")
            if item.question_step_ref is not None:
                validate_question_answer(origin.question_options, item.selected_option_id, item.answer)
        for receipt_row in await connection.fetch_all(
            "SELECT request_key,receipt_json FROM agent_task_input_receipts WHERE task_ref=%s", (run.task_ref,)
        ):
            raw_receipt = required_record_text(receipt_row["receipt_json"], "agent_task_input_receipts.receipt_json")
            receipt = receipt_from_json(raw_receipt, task_ref=run.task_ref, request_key=receipt_row["request_key"])
            if receipt.accepted_round_number not in rounds:
                raise ValueError("用户操作回执没有绑定已受理的连续执行轮")
        for number, count in counts.items():
            if count["model"] > rounds[number].model_calls or count["tool"] > rounds[number].tool_calls:
                raise ValueError("任务实际外呼日志超过持久预算消耗")
