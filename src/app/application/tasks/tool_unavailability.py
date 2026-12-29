"""按当前轮实际调用区分可选查证与必需依赖，恢复失败预算和可用操作。"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field, replace

from pydantic import TypeAdapter

from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.runtime.native_model import read_json_object
from agent_contracts.runtime.tool_catalog import ToolCatalogPort, ToolSpec
from agent_contracts.tasks.models import TaskObservation
from agent_runtime.state import JobStatus, RuntimeJob, ToolResult
from app.application.tasks.models import TaskStep
from app.application.tasks.observation_progress import observation_digest
from app.application.tasks.observation_projection import serialize_model_observation
from app.application.tasks.policy import TASK_POLICY

_OBSERVATION = TypeAdapter(TaskObservation)


def _exhausted(repeated: int, total: int) -> bool:
    return repeated >= TASK_POLICY.repeated_unavailable_limit or total >= TASK_POLICY.unrecovered_unavailable_limit


@dataclass(frozen=True, slots=True)
class _Failure:
    request: str
    cause: str
    optional_operation: tuple[str, str] | None
    missing_version: bool


@dataclass(slots=True)
class ToolFailures:
    """从实际成功和不可用回执恢复。拒绝、回读和新问法都不能证明依赖已恢复。"""

    unresolved: list[_Failure] = field(default_factory=list)

    @classmethod
    def read(cls, entries: Iterable[tuple[TaskStep, TaskObservation]], catalog: ToolCatalogPort, *,
             optional_knowledge: bool) -> "ToolFailures":
        result = cls()
        for step, saved in entries:
            if step.kind != "tool" or saved.reread_of or saved.status not in {"success", "unavailable"}:
                continue
            if not result.unresolved and saved.status == "success":
                continue
            arguments = read_json_object(step.input_json)["arguments"]
            assert isinstance(arguments, dict)
            request = observation_digest([saved.tool_ref, arguments])
            if saved.status == "success":
                recovered = {(item.optional_operation, item.cause) for item in result.unresolved
                             if item.request == request}
                if recovered:
                    result.unresolved = [item for item in result.unresolved
                                         if (item.optional_operation, item.cause) not in recovered]
            else:
                operation = None
                if optional_knowledge and step.knowledge_operation is True:
                    selected = catalog.get(saved.tool_ref).selected_operation(arguments)
                    if selected is not None:
                        operation = (saved.tool_ref, selected.operation_id)
                result.record(saved, request, operation)
        return result

    def record(self, observation: TaskObservation, request: str, operation: tuple[str, str] | None) -> _Failure:
        identity = observation.unavailable_identity
        cause = observation_digest([observation.tool_ref, "dependency", identity]) if identity else request
        missing = bool(identity and observation.data.get("reason") == KnowledgeResultReason.ACTIVE_VERSION_MISSING)
        failure = _Failure(request, cause, operation, missing)
        self.unresolved.append(failure)
        return failure

    def exhausted(self, current: _Failure) -> bool:
        # 可选查证不消耗必需依赖的重试额度。未知依赖只按实际请求和总成本收敛。
        peers = [f for f in self.unresolved if f.optional_operation == current.optional_operation]
        return _exhausted(sum(f.cause == current.cause for f in peers), len(peers))

    def unavailable_operations(self) -> frozenset[tuple[str, str]]:
        totals = Counter(f.optional_operation for f in self.unresolved)
        causes = Counter((f.optional_operation, f.cause) for f in self.unresolved)
        return frozenset(op for f in self.unresolved if (op := f.optional_operation) is not None
                         and (f.missing_version or _exhausted(causes[op, f.cause], totals[op])))


def redundant_lookups(job: RuntimeJob, observations: tuple[TaskObservation, ...], catalog: ToolCatalogPort,
                      available: tuple[ToolSpec, ...]) -> dict[int, tuple[str, str, str]]:
    """同一已撤下操作的一批查证只获得同一版本缺口时，下一次规划共用该事实。"""
    missing = {o.observation_ref: o for o in observations if o.status == "unavailable" and o.unavailable_identity
               and o.observation_ref and o.data.get("reason") == KnowledgeResultReason.ACTIVE_VERSION_MISSING}
    if not missing:
        return {}
    tools = {o.tool_ref for o in missing.values()}
    offered = {(s.tool_ref, op.operation_id) for s in available if s.tool_ref in tools for op in s.operations}
    rejected = {(o.tool_ref, o.text) for o in observations if o.status == "rejected" and not o.data}
    batches: dict[int, tuple[str, str, str]] = {}
    for index in range(job.initial_message_count, len(job.messages)):
        calls = job.messages[index].tool_calls
        if len(calls) < 2 or len({c.tool_ref for c in calls}) != 1:
            continue
        ref = calls[0].tool_ref
        if ref not in tools:
            continue
        spec = catalog.get(ref)
        operations = {spec.selected_operation(read_json_object(c.arguments_json)) for c in calls}
        if (len(operations) != 1 or (selected := operations.pop()) is None
                or selected.authorization != "knowledge" or (ref, selected.operation_id) in offered):
            continue
        receipts = {}
        for reply in job.messages[index + 1:index + 1 + len(calls)]:
            if (ref, reply.content_text) in rejected:
                continue
            try:
                receipt = read_json_object(reply.content_text)
            except (ValueError, RecursionError):
                break
            key = receipt.get("observation_ref")
            if receipt.get("status") != "unavailable" or not isinstance(key, str) or key not in missing:
                break
            if missing[key].tool_ref != ref:
                break
            receipts[missing[key].unavailable_identity] = key
        else:
            if len(receipts) == 1:
                batches[index] = ref, selected.operation_id, next(iter(receipts.values()))
    return batches


def completed_tool_result(
    observation: TaskObservation, *, failures: ToolFailures, arguments: dict[str, object],
    knowledge_operation: str | None, optional_knowledge: bool,
) -> ToolResult:
    """已派发但结果未知时立即阻断。其余服务不可用才按当前操作的安全重试预算处理。"""
    reason = None
    view = observation
    if ((observation.status == "unavailable" and observation.data.get("reason_code") == "plugin_call_outcome_unknown")
            or (observation.status == "rejected" and observation.data.get("code") == "mcp_outcome_unknown"
                and "mcp_outcome_unknown" in observation.limitations)):
        # 不把决定权交给模型。持久化本次失败回执、阻断理由和未执行的同批调用。
        reason = "tool_result_unknown"
    elif observation.status == "unavailable":
        optional = (observation.tool_ref, knowledge_operation) if optional_knowledge and knowledge_operation else None
        failure = failures.record(observation, observation_digest([observation.tool_ref, arguments]), optional)
        if optional:
            view = replace(observation, text=observation.text + " 可结合前文回答；需要新事实时说明缺少的依据。")
        elif failures.exhausted(failure):
            reason = ("knowledge_version_unavailable" if knowledge_operation and failure.missing_version
                      else "repeated_tool_unavailable")
    return ToolResult(serialize_model_observation(view), record_json=_OBSERVATION.dump_json(observation).decode(),
        outcome=JobStatus.BLOCKED if reason else None, outcome_json="{}" if reason else None, reason=reason)
