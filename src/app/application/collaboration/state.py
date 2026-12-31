"""协作图纯状态转换。分支只在其直接输入可用或明确允许缺项时就绪。"""

from app.application.agents.directory import AgentError
from app.application.collaboration.models import GroupRecord
from app.application.tasks.models import TaskRun, TaskState
from app.application.tasks.reasons import public_task_reason
from app.schemas.collaboration import (
    CollaborationControl,
    CollaborationNode,
    CollaborationPlan,
    CollaborationView,
    Decision,
)

UNKNOWN = frozenset({"tool_result_unknown", "result_unknown", "model_result_unknown", "operation_unknown"})
REQUIRES_REVISION = frozenset({
    "authorization_revoked", "upload_access_revoked", "collaboration_input_unavailable",
    "collaboration_input_changed", "agent_unavailable", "agent_version_changed", "collaboration_agent_denied",
    "agent_knowledge_denied", "agent_attachment_denied", "agent_mcp_denied", "membership_revoked",
    "grant_expired",
})
REQUIRES_DECISION = REQUIRES_REVISION | UNKNOWN | {"dependency_unavailable", "operation_checked"}
FINAL = frozenset({"completed", "partial", "cancelled"})


def observe(node: CollaborationNode, run: TaskRun) -> None:
    """轮询只向用户发布状态、轮次和终态版本。运行期内部进度由原任务事件流提供。"""
    if run.state in {TaskState.QUEUED, TaskState.RUNNING}:
        node.state, node.reason = "running", "queued" if run.state == TaskState.QUEUED else None
        node.round_number = run.round.number
        return
    node.round_number, node.task_revision = run.round.number, run.revision
    node.reason = public_task_reason(run.reason)
    match run.state:
        case TaskState.WAITING_INPUT:
            node.state = "waiting"
            if run.question and run.reason == "user_input":
                node.reason = "user_input"
            else:
                node.reason = node.reason or "runtime_blocked"
        case TaskState.COMPLETED:
            node.state, node.reason = "completed", None
        case TaskState.CANCELLED:
            node.state = "cancelled"
        case TaskState.REVOKED:
            node.state, node.reason = "failed", "authorization_revoked"
        case _:
            node.state = "failed"
            node.reason = node.reason or "execution_failed"


def affected_keys(view: CollaborationView, key: str) -> set[str]:
    """计算需要重算的严格下游闭包，保留独立分支。"""
    affected = {key}
    for _ in view.nodes:
        affected |= {step.key for step in view.plan.steps if affected.intersection(step.needs)}
    return affected


def _consumed(node: CollaborationNode) -> bool:
    """已实际受理、被明确终止或曾经失败的尝试都占用次数。"""
    return bool(node.task_ref) or node.state in {"failed", "skipped", "cancelled"}


def _actions(record: GroupRecord, node: CollaborationNode) -> list[Decision]:
    """按钮和服务端决定共用同一动作集合。未知外呼只能先核实，不能直接重新派发。"""
    view = record.view
    if view.interruption or node.key in record.stopping or view.state in {"stopping", "cancelled"}:
        return []
    if node.state in {"running", "waiting"}:
        return ["stop_step"]
    if node.state in {"pending", "ready", "blocked"}:
        return ["stop_step", "revise"]
    affected = affected_keys(view, node.key)
    if any(record.node(key).state in {"waiting", "running"} or key in record.stopping for key in affected):
        return []
    if node.reason in UNKNOWN:
        return ["resume"]
    if any(record.node(key).reason in UNKNOWN for key in affected):
        return []
    actions: list[Decision] = []
    if node.state in {"cancelled", "failed"} and len(affected) > 1:
        actions.append("skip")
    if all(item.attempt < 4 or not _consumed(item) for item in view.nodes if item.key in affected):
        if node.reason not in REQUIRES_REVISION:
            actions.append("retry")
        actions.append("revise")
    return actions


def evaluate(record: GroupRecord) -> None:
    """按依赖和显式关键性传播等待、就绪、缺项、结束状态，不在等待依赖时创建任务。"""
    view = record.view
    if view.interruption:
        # 已受理的分支可能在继续执行。保留身份与状态，只暂停观察和新增派发。
        if view.state != "stopping":
            view.state = "waiting"
        view.can_stop = view.state != "stopping"
        for node in view.nodes:
            node.actions = []
        return
    stopping = view.state in {"stopping", "cancelled"}
    for node in view.nodes:
        if (stopping or node.key in record.stopping) and node.state in {"pending", "ready", "blocked"}:
            node.state, node.reason = "cancelled", "user_cancelled"
        if (node.state == "failed" and not record.step(node.key).required and not stopping
                and node.reason not in REQUIRES_DECISION and node.key not in record.stopping
                and not record.requires_missing(node.missing)):
            node.state = "skipped"
    record.stopping = [key for key in record.stopping if record.node(key).state in {"running", "waiting"}]
    if not stopping:
        for _ in range(len(view.nodes)):
            for node in view.nodes:
                if node.state not in {"ready", "pending", "blocked"}:
                    continue
                parents = [record.node(key) for key in record.step(node.key).needs]
                if all(item.state in {"completed", "skipped"} for item in parents):
                    node.state = "ready"
                    if node.reason == "dependency_blocked":
                        node.reason = None
                elif any(item.state in {"failed", "cancelled", "blocked"} for item in parents):
                    node.state, node.reason = "blocked", "dependency_blocked"
                else:
                    node.state, node.reason = "pending", None
    view.missing = [node.key for node in view.nodes if node.state == "skipped"]
    states = {node.state for node in view.nodes}
    if stopping:
        view.state = "stopping" if states.intersection({"running", "waiting"}) else "cancelled"
    elif all(node.state in {"completed", "skipped"} or record.limited_delivery(node) for node in view.nodes):
        view.state = "partial" if view.missing or any(item.partial for item in view.nodes) else "completed"
    elif "ready" in states or "running" in states or record.stopping:
        view.state = "running"
    else:
        view.state = "waiting"
    view.can_stop = view.state in {"running", "waiting"}
    for node in view.nodes:
        node.actions = _actions(record, node)


def next_delay(record: GroupRecord) -> float | None:
    """需要用户明确决定的暂停图不空转，等待补答时仅观察原任务。"""
    if record.view.interruption or record.view.state in FINAL:
        return None
    if record.view.state == "waiting":
        return 1.0 if any(node.state == "waiting" for node in record.view.nodes) else None
    if record.stopping or any(node.state == "ready" for node in record.view.nodes):
        return 0
    return 0.45


def control(record: GroupRecord, decision: CollaborationControl) -> None:
    """处理用户决定，写入时还将比较数据库中的组修订。"""
    view = record.view
    if decision.expected_revision != view.revision:
        raise AgentError("collaboration_version_changed")
    if decision.action == "recheck" and view.interruption:
        view.interruption = None
        record.failures = 0
        evaluate(record)
        return
    if decision.action == "stop" and view.can_stop:
        view.interruption = None
        view.state = "stopping"
        evaluate(record)
        return
    if decision.step_key is None or decision.step_key not in {node.key for node in view.nodes}:
        raise AgentError("collaboration_action_invalid")
    node = record.node(decision.step_key)
    if decision.action not in _actions(record, node):
        raise AgentError("collaboration_action_invalid")
    if decision.action == "stop_step":
        record.stopping.append(node.key)
    elif decision.action == "skip":
        node.state, node.reason = "skipped", "confirmed_partial"
    elif decision.action == "resume":
        # 人工已经核实原调用是否生效。只解除锁定，绝不在这里发起第二次调用。
        if not decision.confirm_checked:
            raise AgentError("collaboration_check_required")
        node.reason = "operation_checked"
    else:
        if decision.replacement is not None:
            try:
                view.plan = CollaborationPlan(
                    goal=view.plan.goal, mode=view.plan.mode,
                    steps=[decision.replacement if s.key == node.key else s for s in view.plan.steps],
                )
            except ValueError as error:
                raise AgentError("collaboration_graph_invalid", 422) from error
        affected = affected_keys(view, node.key)
        for key in affected:
            old = record.node(key)
            attempt = old.attempt + int(_consumed(old))
            if attempt > 4 or old.state in {"waiting", "running"} or old.reason in UNKNOWN:
                raise AgentError("collaboration_branch_busy")
            view.nodes[view.nodes.index(old)] = CollaborationNode(key=key, agent=old.agent, attempt=attempt)
            record.retries.pop(key, None)
    evaluate(record)
