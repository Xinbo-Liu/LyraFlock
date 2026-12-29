"""按同一合同保存、恢复并关闭任务执行快照，保留已经结算的回执。"""

from dataclasses import replace

from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_runtime.state import JobStatus, RuntimeSnapshot
from app.application.tasks.control_tool_specs import read_task_answer_declaration
from app.application.tasks.models import TaskRun, TaskState

RUNTIME_SNAPSHOT = TypeAdapter(RuntimeSnapshot)


def write_runtime_snapshot(snapshot: RuntimeSnapshot) -> str:
    """保存完整执行状态和原始声明，读取时逐字段核对。"""
    return RUNTIME_SNAPSHOT.dump_json(snapshot).decode()


def read_runtime_snapshot(raw: str) -> RuntimeSnapshot:
    """完整恢复执行状态、投影索引及答案声明；允许键序变化，缺字段或重复键均拒绝。"""
    try:
        document = loads_strict_json(raw)
        snapshot = RUNTIME_SNAPSHOT.validate_json(raw, strict=True)
        if document != RUNTIME_SNAPSHOT.dump_python(snapshot, mode="json"):
            raise ValueError("runtime_snapshot_incomplete")
        declarations = {job.response_context_json for job in snapshot.jobs}
        declarations.update(record.result.response_context_json for job in snapshot.jobs for record in job.calls
                            if record.result is not None)
        for declaration in declarations:
            if declaration is not None:
                read_task_answer_declaration(declaration)
        return snapshot
    except ValueError as error:
        raise RuntimeError("task_runtime_snapshot_invalid") from error


def close_runtime_snapshot(run: TaskRun) -> TaskRun:
    """应用暂停、取消或失败和活动任务终止一起采用；用户追问保留原私有问题结果。"""
    status = {
        TaskState.CANCELLED: JobStatus.CANCELLED,
        TaskState.FAILED: JobStatus.FAILED,
        TaskState.WAITING_INPUT: JobStatus.BLOCKED,
    }.get(run.state)
    if run.runtime_state is None or status is None:
        return run
    snapshot = read_runtime_snapshot(run.runtime_state)
    root = snapshot.job(snapshot.root_ref)
    question = run.state is TaskState.WAITING_INPUT and run.reason == "user_input" and (run.question is not None)
    # 任务控制可能覆盖已提交的工具终态。保留原始执行回执，只有活动成员需被关闭。
    changed = replace(
        snapshot,
        jobs=tuple(
            replace(job, status=status, outcome_json=None, reason=run.reason)
            if job.job_ref == root.job_ref and not question and job.status is JobStatus.RUNNING
            else replace(job, status=JobStatus.CANCELLED, outcome_json=None, reason="parent_closed")
            if job.job_ref != root.job_ref and job.status is JobStatus.RUNNING
            else job
            for job in snapshot.jobs
        ),
    )
    return run.model_copy(update={"runtime_state": write_runtime_snapshot(changed)})
