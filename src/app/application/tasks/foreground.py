"""会话前台归属与用户控制决定；执行进度不改变控制版本。"""

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from pydantic import JsonValue

from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json
from app.application.tasks.models import TaskControlDecision, TaskRun, TaskState

TERMINAL_STATES = frozenset({TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELLED, TaskState.REVOKED})


def is_chat_root(run: TaskRun) -> bool:
    """只有与原用户消息请求键绑定的根任务参与会话前台归属。"""
    conversation, message = run.conversation_id, run.user_message_id
    return (conversation is not None and message is not None
            and run.request_key == f"{conversation}:{message}")


def is_parallel_root(run: TaskRun) -> bool:
    """并行只属于工作台受理的消息根任务，原对外请求和无消息的独立作业沿用原约束。"""
    return run.owner.source == "workbench" and run.metadata.get("parallel") is True and is_chat_root(run)


def control_revision(run: TaskRun) -> int:
    """未发生用户控制的任务从零计数，拒绝损坏的控制记录。"""
    value = run.metadata.get("control_revision", 0)
    if type(value) is not int or value < 0:
        raise RuntimeError("task_control_revision_invalid")
    return value


def decision_metadata(run: TaskRun, kind: str, now: datetime, *,
                      successor: str | None = None) -> dict[str, JsonValue]:
    """只有归属会话前台的根任务记录控制版本、公开决定和原暂停原因。"""
    if not is_chat_root(run):
        return run.metadata
    return {**run.metadata, "control_revision": control_revision(run) + 1,
            "control_decision": {"kind": kind, "at": now.isoformat(), "round_number": run.round.number,
                                 "previous_reason": run.reason, "successor_task_ref": successor}}


def control_decision(run: TaskRun) -> TaskControlDecision | None:
    """控制记录不存在时保持未知，不从当前终态推测旧决定。"""
    raw = run.metadata.get("control_decision")
    return None if raw is None else TaskControlDecision.model_validate_json(dumps_canonical_json(raw))


def end_task(run: TaskRun, now: datetime, *, reason: str | None = None, successor: str | None = None) -> TaskRun:
    """撤销执行权；会话前台保留已发布的历史，独立任务按调用方原因关闭当前动作。"""
    if run.state in TERMINAL_STATES:
        return run
    now = max(now, run.updated_at)
    changes: dict[str, object] = {"state": TaskState.CANCELLED, "claim_ref": None, "lease_expires_at": None,
                                  "updated_at": now, "reason": reason}
    if is_chat_root(run):
        decision = "task_superseded" if successor is not None else "user_cancelled"
        changes.update(reason=decision, runtime_state=None,
                       metadata=decision_metadata(run, decision, now, successor=successor))
    else:
        changes.update(result=None, question=None, question_options=(), question_step_ref=None)
    return run.model_copy(update=changes)


@dataclass(frozen=True, slots=True)
class TaskForeground:
    """受理顺序的安全目录；归属不明时只提供可显式选定的候选。"""

    latest: TaskRun | None = None
    unresolved: tuple[TaskRun, ...] = ()

    @property
    def version(self) -> str:
        """版本只随前台身份或用户决定改变，完成和普通进度不使新题草稿过期。"""
        values = self.unresolved or (() if self.latest is None else (self.latest,))
        if not values:
            return "empty"
        identity = sorted((run.task_ref, control_revision(run)) for run in values)
        return sha256(canonical_json_bytes(identity)).hexdigest()

    @property
    def current(self) -> TaskRun | None:
        """最近受理者已经终结时，旧的开放任务不会重新成为当前目标。"""
        return (self.latest if self.latest is not None and self.latest.state not in TERMINAL_STATES else None)
