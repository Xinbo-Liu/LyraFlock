"""在线清理受资料撤权边界影响的任务、历史与步骤；原 claim 随任务修订失效。"""

from datetime import datetime

from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.application.tasks.models import TaskRun, TaskState
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.task_locks import lock_knowledge_projection
from app.infrastructure.task_store.knowledge_revocations import binding_is_revoked, revocation_scope
from app.infrastructure.task_store.rows import outcome_from_json, step_from_row, step_payload, task_from_row
from app.infrastructure.task_store.store import _bindings, _replace, _select, redact_round_outcomes, revocation_metadata


async def affected_task_refs(
    connection: PostgresTransaction, binding: ApplicationKnowledgeDeletionBindingV1
) -> tuple[str, ...]:
    """扫描包括已撤销任务的安全身份；任务撤销不代表消息副本已完成永久清理。"""
    if not connection.in_transaction:
        raise RuntimeError("任务资料维护需要写事务")
    affected: list[str] = []
    for row in await connection.fetch_all(_select(metadata_only=True) + "ORDER BY t.task_ref"):
        run = task_from_row(row, metadata_only=True)
        values = (*run.inherited_bindings,
                  *await _bindings(connection, run.owner, run.task_ref))
        if any(binding_is_revoked(value, revocation_scope(binding)) for value in values):
            affected.append(run.task_ref)
    return tuple(affected)


async def revoke_knowledge_tasks(
    connection: PostgresTransaction, binding: ApplicationKnowledgeDeletionBindingV1, *, observed_at: datetime
) -> list[str]:
    """擦除任务、历史及步骤正文，返回消息清理所需的任务引用；更新 revision 后原 claim 失效。"""
    await lock_knowledge_projection(connection)
    references = list(await affected_task_refs(connection, binding))
    for reference in references:
        row = await connection.fetch_one(_select() + "WHERE t.task_ref=%s", (reference,))
        assert row is not None
        run = task_from_row(row)
        moment = max(observed_at, run.updated_at)
        metadata = await revocation_metadata(connection, run)
        metadata["revocation_operation_ref"] = binding.governance_operation_ref
        changed: TaskRun = run.model_copy(
            update={
                "state": TaskState.REVOKED,
                "claim_ref": None,
                "lease_expires_at": None,
                "result": None,
                "question": None,
                "question_options": (),
                "question_step_ref": None,
                "user_inputs": (),
                "runtime_state": None,
                "reason": "authorization_revoked",
                "updated_at": moment,
                "metadata": metadata,
            }
        )
        await redact_round_outcomes(connection, reference, now=moment)
        for row in await connection.fetch_all("SELECT * FROM agent_task_steps WHERE task_ref=%s", (reference,)):
            step = step_from_row(row).model_copy(
                update={"input_json": "{}", "result_json": None, "error_code": "revoked", "updated_at": moment}
            )
            await connection.execute(
                "UPDATE agent_task_steps SET step_json=%s WHERE task_ref=%s AND sequence=%s",
                (step_payload(step), reference, step.sequence),
            )
        await _replace(connection, changed, run.revision)
    return references


async def verify_knowledge_tasks(
    connection: PostgresTransaction, binding: ApplicationKnowledgeDeletionBindingV1
) -> list[str]:
    """独立回读任务及步骤无残留，返回原任务引用以继续核对消息和回放副本。"""
    references = set(await affected_task_refs(connection, binding))
    references.update(
        tuple(row.values())[0]
        for row in await connection.fetch_all(
            (
                "SELECT t.task_ref FROM agent_tasks t WHERE ((t.payload_json)::json #>> "
                "'{metadata,revocation_operation_ref}')=%s"
            ),
            (binding.governance_operation_ref,),
        )
    )
    for reference in sorted(references):
        row = await connection.fetch_one(_select() + "WHERE t.task_ref=%s", (reference,))
        assert row is not None
        run = task_from_row(row)
        if (
            run.state is not TaskState.REVOKED
            or run.result is not None
            or run.question is not None
            or run.question_options
            or run.user_inputs
            or ("history" in run.metadata)
            or (run.runtime_state is not None)
        ):
            raise ValueError("任务治理安全状态不完整")
        for snapshot in await connection.fetch_all(
            "SELECT round_number,outcome_json FROM agent_task_rounds WHERE task_ref=%s", (run.task_ref,)
        ):
            value = outcome_from_json(snapshot["outcome_json"], task_ref=run.task_ref,
                                      round_number=snapshot["round_number"])
            if value.result is not None or value.question is not None or value.question_options:
                raise ValueError("任务治理历史轮次仍有正文")
        for row in await connection.fetch_all(
            "SELECT task_ref,round_number,sequence,step_ref,step_json FROM agent_task_steps WHERE task_ref=%s",
            (run.task_ref,),
        ):
            step = step_from_row(row)
            if step.input_json != "{}" or step.result_json is not None or step.error_code != "revoked":
                raise ValueError("任务治理步骤仍有正文")
    return sorted(references)
