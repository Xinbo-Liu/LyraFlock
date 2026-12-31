"""任务测试的可控时钟、CAS 存储和脚本模型；所有外部等待由测试显式释放。"""

import itertools
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from pydantic import JsonValue, TypeAdapter

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.runtime.model_output import emit_model_content
from agent_contracts.runtime.native_model import (
    MessageRole,
    ModelMessage,
    ModelRequest,
    ModelTurn,
    ModelUsage,
    ToolCall,
)
from agent_contracts.runtime.tool_catalog import ToolOperation, ToolSpec, define_tool
from agent_contracts.tasks.models import (
    SourceCitation,
    TaskAskUser,
    TaskCallTool,
    TaskFinish,
    TaskObservation,
    TaskQuestionResponse,
    TaskUserInput,
    validate_question_answer,
)
from agent_contracts.tasks.sources import CatalogSourceBinding, TaskSourceBinding
from agent_runtime.ports import ModelPort
from agent_runtime.state import RuntimeLimits
from app.application.auth.task_identity_models import TaskWorkbenchUploadGrant
from app.application.tasks.answer_stream import AnswerStreamHead, AnswerStreamPage
from app.application.tasks.attachment_access import reset_reading
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskConflict,
    TaskContinuationNotAdmitted,
    TaskLeaseLost,
    TaskNotFound,
)
from app.application.tasks.foreground import TaskForeground, decision_metadata, end_task, is_chat_root
from app.application.tasks.history_views import TaskHistoryEvents, TaskHistoryPage
from app.application.tasks.inputs import input_materials, require_input_target
from app.application.tasks.models import (
    ExecutionRound,
    TaskAttachmentInput,
    TaskContinuationReceipt,
    TaskControlAction,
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
from app.application.tasks.observation_projection import ModelObservation
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.ports import TaskReadGuard, TaskToolAccess, TaskToolContext
from app.application.tasks.runner import TaskRunner
from app.application.tasks.runtime_snapshot import close_runtime_snapshot
from app.application.tasks.tool_results import ToolResultLocation
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.upload_questions import UPLOAD_WAIT_REASONS, UploadQuestionState
from app.infrastructure.task_store.rows import project_knowledge_operations
from app.schemas.context import TrustedContext
from app.schemas.feedback import FeedbackReference
from app.schemas.model_configuration import ModelProfileSelection
from app.schemas.tasks import TaskCreate
from app.schemas.time_calibration import TimeCalibrationSnapshot
from tests.unit.tasks.memory_answer_stream import MemoryAnswerStream

# 复用已编译观察合同；来源投影按每个步骤的完整原始 JSON 校验和复用。
_OBSERVATION = TypeAdapter(TaskObservation)
_ASK_USER = TypeAdapter(TaskAskUser)
_FINISH = TypeAdapter(TaskFinish)
_CALL = TypeAdapter(TaskCallTool)
_MODEL_OBSERVATION = TypeAdapter(ModelObservation)
_ARGUMENTS: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_TOOL_CALL_SEQUENCE = itertools.count(1)


class _UnusedTaskConversationAccess:
    """只读任务用例的会话端口；意外受理或额外查询立即失败。"""

    async def message_feedback(
        self, conversation_id: str, message_id: str, *, trusted_context: TrustedContext
    ) -> FeedbackReference:
        """任务读取不触发独立反馈引用查询。"""
        raise AssertionError("任务读取不查询消息反馈引用")

    async def latest_task_message(
        self, conversation_id: str, task_ref: str, *, trusted_context: TrustedContext
    ) -> str | None:
        """任务读取不应额外查询工作台卡片锚点。"""
        raise AssertionError("任务读取不查询会话卡片锚点")

    async def prepare_message_execution(
        self,
        conversation_id: str,
        *,
        trusted_context: TrustedContext,
    ) -> TrustedContext:
        """任务读取测试不应触发会话执行身份准备。"""
        _ = conversation_id, trusted_context
        raise AssertionError("任务读取用例不应读取会话执行上下文")

    async def prepare_task_metadata(
        self,
        request: TaskCreate,
        *,
        trusted_context: TrustedContext,
    ) -> tuple[dict[str, JsonValue], tuple[str, ...]]:
        """任务读取测试不应准备消息任务的受理元数据。"""
        _ = request, trusted_context
        raise AssertionError("任务读取用例不应构造会话任务元数据")


def native_tool_turn(*calls: tuple[str, dict[str, JsonValue]]) -> ModelTurn:
    """构造完整的原生 assistant 工具批次，参数与调用身份一次冻结。"""
    if not calls:
        raise ValueError("原生工具轮次至少需要一项调用")
    tool_calls = tuple(
        ToolCall(
            call_ref=f"scripted_call_{next(_TOOL_CALL_SEQUENCE)}",
            tool_ref=tool_ref,
            arguments_json=json.dumps(arguments, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
        )
        for tool_ref, arguments in calls
    )
    return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, tool_calls=tool_calls))


def native_assistant_turn(content_text: str) -> ModelTurn:
    """构造不含工具调用的原生 assistant 消息。"""
    return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=content_text))


@dataclass(frozen=True)
class AnswerBody:
    """依据声明通过后的预定正文；空依据回答可在同一次调用直接采用。"""

    turn: ModelTurn


def task_answer_turns(decision: TaskFinish, *, usage: ModelUsage | None = None) -> tuple[ModelTurn, AnswerBody]:
    """组合依据声明与待答正文，由当前工具阶段决定消费方式。"""
    arguments = _FINISH.dump_python(decision, mode="json", exclude={"action", "answer", "document"})
    body = native_assistant_turn(decision.answer)
    if usage is not None:
        body = replace(body, usage=usage)
    return native_tool_turn(("task.prepare_answer", arguments)), AnswerBody(body)


async def task_answer_turn(request: ModelRequest, decision: TaskFinish) -> ModelTurn:
    """根据实际开放的准备工具响应依据声明或直接正文。"""
    declaration, body = task_answer_turns(decision)
    if any(tool.tool_ref == "task.prepare_answer" for tool in request.tools):
        return declaration
    await emit_model_content(body.turn.message.content_text)
    return body.turn


def task_ask_user_turn(decision: TaskAskUser) -> ModelTurn:
    """按 task.ask_user 的业务字段合同生成原生工具轮次。"""
    arguments = _ASK_USER.dump_python(decision, mode="json", exclude={"action"})
    return native_tool_turn(("task.ask_user", arguments))


class Clock:
    """测试直接移动 UTC 时点，不等待真实时间经过。"""

    def __init__(self) -> None:
        """固定受理时点，避免机器时区或日期影响预算断言。"""
        self.now = datetime(2026, 10, 8, tzinfo=UTC)

    def __call__(self) -> datetime:
        """返回测试当前明确设置的时点。"""
        return self.now


class MemoryStore:
    """实现端口所需 CAS 行为；真实 PostgreSQL 争用由独立集成测试负责。"""

    def __init__(self) -> None:
        """每个测试隔离任务及步骤，不使用全局状态。"""
        self.stream = MemoryAnswerStream()
        self.runs: dict[str, TaskRun] = {}
        self.journal: dict[str, list[TaskStep]] = {}
        self.rounds: dict[tuple[str, int], TaskRoundSnapshot] = {}
        self.execution_rounds: dict[tuple[str, int], ExecutionRound] = {}
        self.input_receipts: dict[tuple[TaskOwner, str, str], TaskInputReceipt | TaskContinuationReceipt] = {}
        self.message_order: dict[str, int] = {}
        self._binding_projections: dict[tuple[str, str], tuple[str, tuple[TaskSourceBinding, ...]]] = {}

    def _observation_bindings(self, step: TaskStep) -> tuple[TaskSourceBinding, ...]:
        """按任务、步骤和完整观察正文复用不可变来源绑定；正文变化时重新执行观察合同校验。"""
        payload = step.result_json
        if payload is None:
            raise ValueError("来源投影缺少观察正文")
        key = (step.task_ref, step.step_ref)
        cached = self._binding_projections.get(key)
        if cached is not None and cached[0] == payload:
            return cached[1]
        bindings = _OBSERVATION.validate_json(payload).source_bindings
        self._binding_projections[key] = (payload, bindings)
        return bindings

    def _save_run(self, run: TaskRun) -> TaskRun:
        """保存当前任务及其所属轮次快照。"""
        run = close_runtime_snapshot(run)
        self.stream.settle(run)
        self.runs[run.task_ref] = run
        self.rounds[(run.task_ref, run.round.number)] = TaskRoundSnapshot.from_run(run)
        self.execution_rounds[(run.task_ref, run.round.number)] = run.round
        return run

    binds_model_on_admission = False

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
        """执行替身复用真实流记录原语；租约竞争由真实 PostgreSQL 集成覆盖。"""
        run = await self.get(owner, task_ref)
        if run.state is not TaskState.RUNNING or run.claim_ref != claim_ref or run.round.number != round_number:
            raise TaskConflict("claim_changed")
        self.stream.write(run, draft_ref, action, text)

    async def probe_answer_stream(self, owner: TaskOwner, task_ref: str, round_number: int,
                                  cursor: str | None) -> AnswerStreamHead:
        """内存用例核归属和已存在轮次，再探测正文流头。"""
        run = await self.inspect(owner, task_ref)
        if not 1 <= round_number <= run.round.number:
            raise TaskNotFound("task_round_not_found")
        return self.stream.probe(task_ref, round_number, cursor)

    async def read_answer_stream(
        self,
        guard: TaskReadGuard,
        round_number: int,
        cursor: str | None,
    ) -> AnswerStreamPage:
        """只读已核账户及轮次，返回原持久帧。"""
        await self._guarded_read(guard, round_number=round_number)
        return self.stream.read(guard.inspected.task_ref, round_number, cursor)

    async def history_rounds(
        self, owner: TaskOwner, task_ref: str, *, before_round: int | None = None
    ) -> TaskHistoryPage:
        """历史分页由真实 PostgreSQL 集成用例覆盖，执行测试不使用该读取能力。"""
        raise AssertionError("执行测试不读取历史目录")

    async def history_events(
        self, owner: TaskOwner, task_ref: str, round_number: int, *,
        before_sequence: int | None = None, after_sequence: int | None = None,
    ) -> TaskHistoryEvents:
        """历史分页由真实 PostgreSQL 集成用例覆盖，执行测试不使用该读取能力。"""
        raise AssertionError("执行测试不读取历史步骤")

    async def find_request(self, owner: TaskOwner, request_key: str) -> TaskRun | None:
        """按归属和请求键找到原任务，并只返回不含正文的元数据。"""

        for run in self.runs.values():
            if run.owner == owner and run.request_key == request_key:
                return await self.inspect(owner, run.task_ref)
        return None

    async def message_binding(
        self,
        owner: TaskOwner,
        conversation_id: str,
        user_message_id: str,
        request_digest: str,
        idempotency_key_ref: str,
    ) -> tuple[str, int] | None:
        """由原任务请求键或补答回执还原消息受理轮，不采用当前任务轮。"""
        matches = [
            (run.task_ref, 1, run.input_digest == request_digest)
            for run in self.runs.values()
            if run.owner == owner
            and run.metadata.get("conversation_id") == conversation_id
            and run.request_key == f"{conversation_id}:{user_message_id}"
        ]
        matches.extend(
            (receipt.task_ref, receipt.accepted_round_number, receipt.request_key == idempotency_key_ref)
            for (receipt_owner, task_ref, _request_key), receipt in self.input_receipts.items()
            if isinstance(receipt, TaskInputReceipt) and receipt_owner == owner
            and receipt.user_message_id == user_message_id
            and receipt.request_key == idempotency_key_ref
            and self.runs[task_ref].metadata.get("conversation_id") == conversation_id
        )
        if len(matches) > 1:
            raise TaskConflict("task_message_binding_ambiguous")
        if not matches:
            return None
        task_ref, round_number, matches_request = matches[0]
        if not matches_request:
            raise TaskConflict("task_request_conflict")
        return task_ref, round_number

    async def admit(self, run: TaskRun, *, message: TaskMessageCommit | None = None,
                    expected_control_version: str | None = None,
                    model_profile: ModelProfileSelection | None = None,
                    selected_task_ref: str | None = None) -> TaskRun:
        """同 owner/key 复用原任务，拒绝键下目标漂移。"""
        for current in self.runs.values():
            if (current.owner, current.request_key) == (run.owner, run.request_key):
                if current.input_digest != run.input_digest:
                    raise TaskConflict("task_request_conflict")
                return await self.inspect(current.owner, current.task_ref)
        if (
            run.state is not TaskState.QUEUED
            or run.revision != 1
            or run.round.number != 1
            or run.claim_ref is not None
            or run.lease_expires_at is not None
        ):
            raise TaskConflict("task_initial_state_invalid")
        if run.task_ref in self.runs:
            raise TaskConflict("task_reference_conflict")
        if message is not None and (
            message.conversation_id != run.metadata.get("conversation_id") or message.text != run.goal
        ):
            raise TaskConflict("task_message_binding_invalid")
        if message is not None:
            foreground = await self.foreground(run.owner, message.conversation_id)
            if ((expected_control_version is None and foreground.current is not None)
                    or (expected_control_version is not None and expected_control_version != foreground.version)):
                raise TaskConflict("task_foreground_changed")
            previous = foreground.latest
            if foreground.unresolved:
                previous = next((item for item in foreground.unresolved if item.task_ref == selected_task_ref), None)
                if previous is None:
                    raise TaskConflict("task_foreground_unresolved")
            if foreground.current and selected_task_ref != foreground.current.task_ref:
                raise TaskConflict("task_foreground_changed")
            if previous is not None:
                run = run.model_copy(update={"metadata": {**run.metadata, "previous_task_ref": previous.task_ref}})
            for old in tuple(self.runs.values()):
                if (old.owner == run.owner and is_chat_root(old)
                        and old.metadata.get("conversation_id") == message.conversation_id):
                    closed = end_task(old, run.created_at, successor=run.task_ref)
                    if closed is not old:
                        self._save_run(closed.model_copy(update={"revision": old.revision + 1}))
            self.message_order[run.task_ref] = len(self.message_order)
        self.journal[run.task_ref] = []
        self._save_run(run)
        return run

    async def foreground(self, owner: TaskOwner, conversation_id: str) -> TaskForeground:
        """只使用受理消息登记的顺序，直接植入的无消息记录保持归属不明。"""
        runs = []
        for run in self.runs.values():
            if (run.owner != owner or not is_chat_root(run)
                    or run.metadata.get("conversation_id") != conversation_id):
                continue
            decision = run.metadata.get("control_decision")
            if (run.state is TaskState.CANCELLED and run.reason == "task_superseded"
                    and isinstance(decision, dict) and decision.get("successor_task_ref") is not None):
                continue
            runs.append(run)
        runs.sort(key=lambda run: (run.task_ref not in self.message_order,
                                   self.message_order.get(run.task_ref, 0)), reverse=True)
        runs = [await self.inspect(owner, run.task_ref) for run in runs]
        if any(run.task_ref not in self.message_order for run in runs):
            return TaskForeground(unresolved=tuple(
                run for index, run in enumerate(runs)
                if index == 0 or run.state in {TaskState.QUEUED, TaskState.RUNNING, TaskState.WAITING_INPUT}
            ))
        return TaskForeground(latest=runs[0] if runs else None)

    async def _require_foreground(self, run: TaskRun) -> None:
        """会话补答和继续只接受可证明的当前目标，独立作业保持自身身份。"""
        if not is_chat_root(run):
            return
        foreground = await self.foreground(run.owner, str(run.metadata["conversation_id"]))
        if foreground.unresolved or foreground.current is None or foreground.current.task_ref != run.task_ref:
            raise TaskConflict("task_foreground_changed")

    async def get(self, owner: TaskOwner, task_ref: str, *, expected_revision: int | None = None) -> TaskRun:
        """在返回正文前校验 owner 及已授权 revision。"""
        run = self.runs[task_ref]
        if run.owner != owner or (expected_revision is not None and run.revision != expected_revision):
            raise TaskConflict("task_revision_conflict")
        return run

    async def inspect(self, owner: TaskOwner, task_ref: str) -> TaskRun:
        """元数据读取不暴露结果、问题正文或私有 runtime 快照。"""
        run = await self.get(owner, task_ref)
        return run.model_copy(
            update={
                "result": None,
                "question": None,
                "question_options": (),
                "user_inputs": (),
                "runtime_state": None,
                "metadata": {key: value for key, value in run.metadata.items() if key != "history"},
            },
        )

    async def inspect_progress(
        self,
        owner: TaskOwner,
        task_ref: str,
        *,
        include_events: bool = True,
    ) -> tuple[TaskProgressSnapshot, tuple[TaskProgressEvent, ...]]:
        """返回与 持久端口一致的当前轮有限进度投影。"""
        run = await self.get(owner, task_ref)
        current_round_steps = (
            sorted(
                (step for step in self.journal[task_ref] if step.round_number == run.round.number),
                key=lambda step: step.sequence,
            )
        )
        events_truncated = include_events and len(current_round_steps) > TASK_POLICY.progress_events
        visible_steps = current_round_steps[-TASK_POLICY.progress_events :]
        conversation_id = run.metadata["conversation_id"]
        if not isinstance(conversation_id, str):
            raise ValueError("任务进度的会话引用必须为文本，不能通过类型转换伪装")
        snapshot = TaskProgressSnapshot(
            task_ref=run.task_ref,
            conversation_id=conversation_id,
            goal=run.goal,
            state=run.state,
            revision=run.revision,
            created_at=run.created_at,
            updated_at=run.updated_at,
            round_number=run.round.number,
            model_calls=run.round.model_calls,
            tool_calls=run.round.tool_calls,
            requires_input=run.state is TaskState.WAITING_INPUT and run.reason == "user_input",
            events_truncated=events_truncated,
            model_binding=run.model_binding,
        )
        events = tuple(
            TaskProgressEvent(
                sequence=step.sequence,
                round_number=step.round_number,
                kind=step.kind,
                state=step.state,
                created_at=step.created_at,
                completed_at=step.updated_at if step.state == "completed" else None,
            )
            for step in visible_steps
        )
        snapshot = snapshot.model_copy(update={"latest_event": events[-1] if events else None})
        return snapshot, events if include_events else ()

    async def input_receipt(
        self,
        owner: TaskOwner,
        task_ref: str,
        request_key: str,
    ) -> TaskInputReceipt | TaskContinuationReceipt | None:
        """核对任务归属后读取不含补答正文的稳定回执。"""

        await self.get(owner, task_ref)
        return self.input_receipts.get((owner, task_ref, request_key))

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
        """记录指向原问题的补答，并分别保存旧轮结果与新轮初始快照。"""

        current = await self.get(owner, task_ref)
        receipt_key = (owner, task_ref, request_key)
        original = self.input_receipts.get(receipt_key)
        if original is not None:
            if not isinstance(original, TaskInputReceipt) or original.input_digest != input_digest:
                raise TaskConflict("task_request_conflict")
            return original
        await self._require_foreground(current)
        require_input_target(current, round_number=round_number, revision=expected_revision,
                             question_step_ref=question_step_ref)
        if (
            not answer.strip()
            or len(answer) > 16000
            or new_round.number != round_number + 1
            or new_round.started_at != now
            or new_round.deadline_at <= now
            or any((new_round.model_calls, new_round.tool_calls, new_round.delegation_tasks))
        ):
            raise TaskConflict("task_continuation_invalid")
        if message is not None and (
            message.conversation_id != current.metadata.get("conversation_id") or message.text != answer
        ):
            raise TaskConflict("task_message_binding_invalid")

        try:
            validate_question_answer(current.question_options, selected_option_id, answer)
        except ValueError as error:
            raise TaskConflict("task_answer_option_invalid") from error
        if question_step_ref is None and current.state in {TaskState.QUEUED, TaskState.RUNNING}:
            self._save_run(current.model_copy(update={"state": TaskState.WAITING_INPUT, "reason": "round_amended",
                "runtime_state": None, "claim_ref": None, "lease_expires_at": None, "updated_at": now}))
        else:
            self.rounds.setdefault((task_ref, round_number), TaskRoundSnapshot.from_run(current))
        user_input = TaskUserInput(
            round_number=round_number,
            question_step_ref=question_step_ref,
            question=current.question,
            answer=answer,
            selected_option_id=selected_option_id,
        )
        updated = current.model_copy(
            update={
                "state": TaskState.QUEUED,
                "round": new_round,
                "runtime_state": None,
                "result": None,
                "question": None,
                "question_options": (),
                "question_step_ref": None,
                "reason": None,
                "claim_ref": None,
                "lease_expires_at": None,
                "updated_at": now,
                "revision": current.revision + 1,
                "user_inputs": (*current.user_inputs, user_input),
                "metadata": input_materials(decision_metadata(current,
                    "answer_task" if question_step_ref else "amend_task", now), attachment_refs,
                    run=current, selected=selected_option_id, answer=answer, now=now),
            }
        )
        self._save_run(updated)
        receipt = TaskInputReceipt(
            task_ref=task_ref,
            request_key=request_key,
            input_digest=input_digest,
            question_step_ref=question_step_ref,
            answered_round_number=round_number,
            accepted_round_number=new_round.number,
            accepted_revision=updated.revision,
            user_message_id=None if message is None else message.message_id,
        )
        self.input_receipts[receipt_key] = receipt
        return receipt

    async def _guarded_read(
        self,
        guard: TaskReadGuard,
        *,
        allow_revoked_metadata: bool = False,
        round_number: int | None = None,
    ) -> TaskRun:
        """测试内存 store 同样复核来源/轮次；撤权详情只返回无正文投影。"""
        if not guard.permits(round_number):
            raise TaskConflict("task_read_scope_mismatch")
        current = await self.get(guard.inspected.owner, guard.inspected.task_ref)
        inspected = await self.inspect(guard.inspected.owner, guard.inspected.task_ref)
        source_bindings = await self.bindings(
            guard.inspected.owner,
            guard.inspected.task_ref,
            through_round=guard.through_round,
        )
        if current.state is TaskState.REVOKED:
            if allow_revoked_metadata:
                return inspected
            raise TaskConflict("task_revoked")
        if not guard.matches(inspected, source_bindings):
            raise TaskConflict("task_read_authorization_changed")
        return current

    async def read_authorized(self, guard: TaskReadGuard) -> TaskRun:
        """来源边界匹配时读任务；撤权只返回无正文元数据投影。"""
        return await self._guarded_read(guard, allow_revoked_metadata=True)

    async def find_tool_result(self, owner: TaskOwner, conversation_id: str,
                               result_ref: str) -> ToolResultLocation:
        """完整结果定位由真实 PostgreSQL 集成覆盖，执行状态测试不得借用此替身读取。"""
        raise AssertionError("执行测试不定位完整工具结果")

    async def tool_result_authorized(self, guard: TaskReadGuard, step_ref: str) -> TaskStep:
        """完整载荷及撤权后短读由真实 PostgreSQL 覆盖；意外调用时明确失败。"""
        raise AssertionError("执行测试不读取完整工具结果")

    async def result_card_metadata_authorized(
        self, guard: TaskReadGuard, result_refs: tuple[str, ...],
    ) -> dict[str, dict[str, JsonValue]]:
        """内存执行用例只产生带来源的卡片，不模拟持久化卡片的授权补读。"""
        raise AssertionError("执行测试不补读持久化卡片元数据")

    async def round_snapshot_authorized(
        self,
        guard: TaskReadGuard,
        round_number: int,
    ) -> TaskRoundSnapshot:
        """只返回请求轮次对应的历史快照。"""
        await self._guarded_read(guard, round_number=round_number)
        snapshot = self.rounds.get((guard.inspected.task_ref, round_number))
        if snapshot is None:
            raise TaskNotFound("task_round_not_found")
        if snapshot.task_ref != guard.inspected.task_ref or snapshot.round_number != round_number:
            raise ValueError("任务历史结果与原任务轮次不一致")
        return snapshot

    async def read_round_authorized(
        self,
        guard: TaskReadGuard,
        round_number: int,
    ) -> tuple[TaskRun, TaskRoundSnapshot, TaskQuestionResponse | None]:
        """同一无 I/O 事件循环片段内返回当前任务和指定历史轮。"""
        await self._guarded_read(guard, round_number=round_number)
        current = await self.inspect(guard.inspected.owner, guard.inspected.task_ref)
        snapshot = self.rounds.get((guard.inspected.task_ref, round_number))
        if snapshot is None:
            raise TaskNotFound("task_round_not_found")
        if snapshot.task_ref != guard.inspected.task_ref or snapshot.round_number != round_number:
            raise ValueError("任务历史结果与原任务轮次不一致")
        source = self.runs[current.task_ref]
        answer = next((item for item in source.user_inputs if item.round_number == round_number), None)
        response = None if answer is None else TaskQuestionResponse(
            answer=answer.answer, selected_option_id=answer.selected_option_id,
            answered_at=self.execution_rounds[(current.task_ref, round_number + 1)].started_at,
            accepted_round_number=round_number + 1)
        return current, snapshot, response

    async def round_metadata_authorized(self, guard: TaskReadGuard, round_number: int) -> TaskRun:
        """测试内核原轮及来源，再交付安全元数据；SQL 不加载正文由真实集成测试验证。"""
        await self.round_snapshot_authorized(guard, round_number)
        return await self.inspect(guard.inspected.owner, guard.inspected.task_ref)

    async def inspect_sources(
        self,
        owner: TaskOwner,
        task_ref: str,
        *,
        through_round: int | None = None,
    ) -> tuple[TaskRun, tuple[TaskSourceBinding, ...]]:
        """内存操作不让出事件循环；真实短读事务与并发更新由 PostgreSQL 集成测试验证。"""
        inspected = await self.inspect(owner, task_ref)
        if through_round is not None and (task_ref, through_round) not in self.rounds:
            raise TaskNotFound("task_round_not_found")
        return inspected, await self.bindings(owner, task_ref, through_round=through_round)

    async def list(
        self,
        owner: TaskOwner,
        limit: int = 50,
        *,
        conversation_id: str | None = None,
        before_task_ref: str | None = None,
        active_only: bool = False,
    ) -> tuple[TaskRun, ...]:
        """测试替身与真实任务仓储共用 owner、活跃状态和稳定游标查询语义。"""
        runs = [
            run
            for run in self.runs.values()
            if run.owner == owner
            and (conversation_id is None or run.metadata.get("conversation_id") == conversation_id)
        ]
        runs.sort(key=lambda run: (run.created_at, run.task_ref), reverse=True)
        if before_task_ref is not None:
            cursor = next((run for run in runs if run.task_ref == before_task_ref), None)
            if cursor is None:
                raise TaskNotFound("task_list_cursor_not_found")
            runs = [run for run in runs if (run.created_at, run.task_ref) < (cursor.created_at, cursor.task_ref)]
        if active_only:
            runs = [run for run in runs if run.state in (TaskState.QUEUED, TaskState.RUNNING, TaskState.WAITING_INPUT)]
        return tuple([await self.inspect(owner, run.task_ref) for run in runs[:limit]])

    async def conversation_candidates(self, owner: TaskOwner, conversation_id: str) -> tuple[TaskRun, ...]:
        """返回当前 owner 原会话的关联元数据，不让删除影响其他会话任务。"""
        return tuple(
            [
                await self.inspect(owner, run.task_ref)
                for run in self.runs.values()
                if run.owner == owner and run.metadata.get("conversation_id") == conversation_id
            ]
        )

    async def recent_standalone_inputs(
        self, owner: TaskOwner, conversation_id: str, *, limit: int,
    ) -> tuple[TaskAttachmentInput, ...]:
        runs = sorted((run for run in self.runs.values() if run.owner == owner
                       and run.metadata.get("conversation_id") == conversation_id),
                      key=lambda run: (run.created_at, run.task_ref), reverse=True)
        refs = TypeAdapter(tuple[str, ...])
        return tuple(TaskAttachmentInput(task_ref=run.task_ref, created_at=run.created_at,
                                         attachment_refs=refs.validate_python(run.metadata.get("attachment_refs", [])))
                     for run in runs[:limit] if run.request_key == run.metadata.get("user_message_id"))

    async def history_candidates(
        self,
        owner: TaskOwner,
        conversation_id: str,
        *,
        limit: int,
        excluded_rounds: tuple[tuple[str, int], ...] = (),
    ) -> tuple[TaskRun, ...]:
        """测试替身按当前轮内容更新时间排序，消息代表轮次在限额前排除。"""
        runs = [
            run
            for run in self.runs.values()
            if run.owner == owner
            and run.metadata.get("conversation_id") == conversation_id
            and (run.task_ref, run.round.number) not in excluded_rounds
            and ((run.result.text if run.result is not None else run.question or "").strip()
                 or run.state in {TaskState.WAITING_INPUT, TaskState.CANCELLED, TaskState.FAILED})
        ]
        runs.sort(
            key=lambda run: (self.rounds[(run.task_ref, run.round.number)].updated_at, run.task_ref), reverse=True
        )
        return tuple([await self.inspect(owner, run.task_ref) for run in runs[:limit]])

    async def bindings(
        self,
        owner: TaskOwner,
        task_ref: str,
        *,
        through_round: int | None = None,
    ) -> tuple[TaskSourceBinding, ...]:
        """只提取工具结果的授权依赖，供观察正文读取前核验。"""
        await self.get(owner, task_ref)
        result: list[TaskSourceBinding] = []
        for step in self.journal[task_ref]:
            if through_round is not None and step.round_number > through_round:
                continue
            if step.kind in {"tool", "delegation"} and step.result_json:
                result.extend(self._observation_bindings(step))
        return tuple(result)

    async def steps(
        self,
        owner: TaskOwner,
        task_ref: str,
        *,
        expected_revision: int | None = None,
    ) -> tuple[TaskStep, ...]:
        """步骤正文与授权版本使用同一次检查。"""
        await self.get(owner, task_ref, expected_revision=expected_revision)
        return project_knowledge_operations(tuple(self.journal[task_ref]), {
            number: round.tool_catalog_json for (reference, number), round in self.execution_rounds.items()
            if reference == task_ref
        })

    async def steps_authorized(self, guard: TaskReadGuard) -> tuple[TaskStep, ...]:
        """检查 guard 后读取步骤正文。"""
        await self._guarded_read(guard)
        return tuple(self.journal[guard.inspected.task_ref])

    async def citation_bindings_authorized(
        self,
        guard: TaskReadGuard,
        step_refs: tuple[str, ...],
    ) -> dict[str, tuple[TaskSourceBinding, ...]]:
        """测试替身核对授权依赖与轮次边界后，按所选原观察交付来源身份。"""
        await self._guarded_read(guard, round_number=guard.through_round)
        return {
            step.step_ref: self._observation_bindings(step)
            for step in self.journal[guard.inspected.task_ref]
            if step.step_ref in step_refs
            and step.state == "completed"
            and step.result_json is not None
            and guard.permits(step.round_number)
        }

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
        """内存替身保持真实恢复事件的 CAS、状态和原正文保留语义。"""
        run = await self.get(owner, task_ref, expected_revision=expected_revision)
        if run.state not in {TaskState.QUEUED, TaskState.RUNNING} or run.claim_ref != claim_ref:
            raise TaskConflict("task_recovery_state_changed")
        changed = self._save_run(
            run.model_copy(
                update={
                    "revision": run.revision + 1,
                    "updated_at": now,
                    "reason": "transient_recovery",
                }
            )
        )
        step = TaskStep.dependency_retry(run, len(self.journal[task_ref]) + 1, now=now,
                                         reason=reason, attempt=attempt, parent_step_ref=parent_step_ref)
        self.journal[task_ref].append(step)
        return changed, step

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
        """只有 queued 的当前版本才能获得执行权。"""
        run = await self.get(owner, task_ref, expected_revision=expected_revision)
        if run.state is not TaskState.QUEUED:
            raise TaskConflict("claimed")
        await self._require_foreground(run)
        changed = run.model_copy(
            update={
                "claim_ref": claim_ref,
                "lease_expires_at": lease_expires_at,
                "state": TaskState.RUNNING,
                "updated_at": now,
                "revision": run.revision + 1,
                "reason": None,
            }
        )
        changed = self._save_run(changed)
        return changed

    async def renew_execution(
        self, owner: TaskOwner, task_ref: str, *, expected_revision: int, claim_ref: str,
        now: datetime, reason: str | None,
    ) -> TaskRun:
        """以可控时钟核原 claim 和租约，仅更新执行标量并返回元数据。"""
        if reason not in {None, "transient_recovery"}:
            raise ValueError("task_execution_renewal_reason_invalid")
        current = await self.get(owner, task_ref, expected_revision=expected_revision)
        observed = max(now, current.updated_at)
        if (current.state is not TaskState.RUNNING or not claim_ref or current.claim_ref != claim_ref
                or current.lease_expires_at is None
                or observed >= min(current.lease_expires_at, current.round.deadline_at)):
            raise TaskLeaseLost("task_execution_claim_lost")
        self._save_run(current.model_copy(update={
            "revision": current.revision + 1, "updated_at": observed, "reason": reason,
            "lease_expires_at": min(observed + timedelta(seconds=TASK_POLICY.lease_seconds),
                                    current.round.deadline_at),
        }))
        return await self.inspect(owner, task_ref)

    async def save(
        self,
        run: TaskRun,
        *,
        expected_revision: int,
        claim_ref: str | None,
        step: TaskStep | None = None,
    ) -> TaskRun:
        """取消后的旧 claim 不能再发布，步骤和账本一起更新。"""
        current = await self.get(run.owner, run.task_ref, expected_revision=expected_revision)
        if current.claim_ref != claim_ref or claim_ref is None or current.state is not TaskState.RUNNING:
            raise TaskLeaseLost("lease_lost")
        changed = run.model_copy(update={"revision": expected_revision + 1})
        changed = self._save_run(changed)
        if step is not None:
            if step.knowledge_operation is not None:
                step = step.model_copy(update={"knowledge_operation": None})
            records = self.journal[run.task_ref].copy()
            for position, saved in enumerate(records):
                if saved.sequence == step.sequence:
                    records[position] = step
                    break
            else:
                records.append(step)
            self.journal[run.task_ref] = records
        return changed

    async def advance_upload_question(
        self, owner: TaskOwner, task_ref: str, *, expected_revision: int, now: datetime, outcome: UploadQuestionState,
    ) -> TaskRun:
        """内存轮次沿同一原始授权边界派发，已提交的结果不能再次领取。"""
        if outcome == "access_revoked":
            return await self.control(owner, task_ref, expected_revision=expected_revision, action="revoke",
                                      now=now, reason="upload_access_revoked")
        run = await self.get(owner, task_ref, expected_revision=expected_revision)
        budget = run.round
        grant = budget.execution_identity
        if (run.state is not TaskState.QUEUED or run.reason not in UPLOAD_WAIT_REASONS or budget.number != 1
                or not isinstance(grant, TaskWorkbenchUploadGrant) or grant.kind != "waiting_for_uploads"
                or run.claim_ref is not None or run.runtime_state is not None
                or any((budget.model_calls, budget.tool_calls, budget.delegation_tasks))):
            raise TaskConflict("upload_question_state_changed")
        changes: dict[str, object] = {"revision": expected_revision + 1, "updated_at": now}
        if outcome in UPLOAD_WAIT_REASONS:
            changes.update(reason=outcome)
        elif outcome == "ready":
            deadline = now + (budget.deadline_at - budget.started_at)
            active = grant.model_copy(update={"kind": "active_uploads", "admitted_at": now, "deadline_at": deadline})
            changes.update(round=budget.model_copy(update={"execution_identity": active, "started_at": now,
                                                           "deadline_at": deadline}), reason=None)
        elif outcome in {"superseded", "import_failed"}:
            changes.update(state=TaskState.FAILED, reason="upload_" + outcome)
        else:
            raise TaskConflict("upload_question_outcome_invalid")
        return self._save_run(run.model_copy(update=changes))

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
        """显式控制先使原 claim 失效；带问题的等待任务必须通过补答入口续轮。"""
        if web_local_only is not None:
            raise TaskConflict("web_selection_missing")
        if action not in {"cancel", "revoke", "continue", "wait"}:
            raise TaskConflict("task_control_invalid")
        run = await self.get(owner, task_ref)
        if continuation_receipt is not None:
            original = self.input_receipts.get((owner, task_ref, continuation_receipt.request_key))
            if original is not None:
                if original != continuation_receipt:
                    raise TaskConflict("task_request_conflict")
                return run
            if (action != "continue" or continuation_receipt.task_ref != task_ref
                    or continuation_receipt.accepted_round_number != continuation_receipt.previous_round_number + 1
                    or continuation_receipt.accepted_revision != expected_revision + 1):
                raise TaskConflict("task_continuation_invalid")
            if (continuation_receipt.previous_round_number != run.round.number
                    or run.revision != expected_revision or run.state is not TaskState.WAITING_INPUT
                    or run.reason == "user_input" or run.question is not None):
                raise TaskContinuationNotAdmitted("task_revision_conflict")
        if run.revision != expected_revision:
            raise TaskConflict("task_revision_conflict")
        if action == "continue":
            try:
                await self._require_foreground(run)
            except TaskConflict as error:
                if continuation_receipt is not None:
                    raise TaskContinuationNotAdmitted("task_foreground_changed") from error
                raise
        changes: dict[str, object] = {
            "claim_ref": None,
            "lease_expires_at": None,
            "updated_at": now,
            "revision": run.revision + 1,
            "reason": reason,
        }
        if action == "wait":
            if run.state not in {TaskState.QUEUED, TaskState.RUNNING}:
                raise TaskConflict("task_wait_requires_active")
            changes.update(state=TaskState.WAITING_INPUT)
        elif action in {"cancel", "revoke"}:
            if action == "cancel":
                closed = end_task(run, now, reason=reason)
                if closed is run:
                    raise TaskConflict("task_already_terminal")
                return self._save_run(closed.model_copy(update={"revision": run.revision + 1}))
            changes.update(
                state=TaskState.REVOKED,
                result=None,
                question=None,
                question_options=(),
                question_step_ref=None,
            )
            if action == "revoke":
                changes.update(
                    runtime_state=None,
                    user_inputs=(),
                    metadata={key: value for key, value in run.metadata.items() if key != "history"},
                )
        else:
            if (run.state is not TaskState.WAITING_INPUT or run.claim_ref is not None
                    or run.reason == "user_input" or run.question is not None or new_round is None
                    or new_round.number != run.round.number + 1 or new_round.started_at != now
                    or new_round.deadline_at <= now
                    or any((new_round.model_calls, new_round.tool_calls, new_round.delegation_tasks))):
                raise TaskConflict("task_continuation_invalid")
            self.rounds.setdefault(
                (task_ref, run.round.number),
                TaskRoundSnapshot.from_run(run),
            )
            changes.update(
                state=TaskState.QUEUED, round=new_round, result=None, question=None, question_options=(),
                question_step_ref=None, runtime_state=None,
                metadata=reset_reading(run, decision_metadata(run, "continue_task", now)),
            )
        changed = run.model_copy(update=changes)
        if continuation_receipt is not None:
            self.input_receipts[(owner, task_ref, continuation_receipt.request_key)] = continuation_receipt
        return self._save_run(changed)

    async def recover(self, owner: TaskOwner, task_ref: str, *, now: datetime) -> TaskRun:
        """前台归属不明时暂停；只恢复当前目标的原轮预算与派发事实。"""
        run = await self.get(owner, task_ref)
        if run.state not in {TaskState.QUEUED, TaskState.RUNNING}:
            return await self.inspect(owner, task_ref)
        now = max(now, run.updated_at)
        changed = None
        if is_chat_root(run):
            foreground = await self.foreground(owner, str(run.metadata["conversation_id"]))
            if foreground.unresolved:
                changed = run.model_copy(update={
                    "state": TaskState.WAITING_INPUT, "reason": "task_foreground_unresolved",
                    "claim_ref": None, "lease_expires_at": None, "updated_at": now,
                })
            elif foreground.latest is not None and foreground.latest.task_ref != task_ref:
                changed = end_task(run, now, successor=foreground.latest.task_ref)
        if changed is not None:
            self.journal[task_ref] = [step.interrupted(now) for step in self.journal[task_ref]]
            self._save_run(changed.model_copy(update={"revision": run.revision + 1}))
            return await self.inspect(owner, task_ref)
        grant = run.round.execution_identity
        if isinstance(grant, TaskWorkbenchUploadGrant) and grant.kind == "waiting_for_uploads":
            return await self.inspect(owner, task_ref)
        expired = now >= run.round.deadline_at
        if not expired and (run.lease_expires_at is None or now < run.lease_expires_at):
            return await self.inspect(owner, task_ref)
        self.journal[task_ref] = [
            step.interrupted(now) for step in self.journal[task_ref]
        ]
        changed = run.model_copy(
            update={
                "state": TaskState.WAITING_INPUT if expired else TaskState.QUEUED,
                "reason": "deadline_exhausted" if expired else None,
                "claim_ref": None,
                "lease_expires_at": None,
                "revision": run.revision + 1,
                "updated_at": now,
            }
        )
        self._save_run(changed)
        return await self.inspect(owner, task_ref)

    async def recovery_candidates(
        self, *, now: datetime, limit: int = 100, after_ref: str | None = None,
    ) -> tuple[TaskRun, ...]:
        """仅列 queued 或过期 claim，不调度仍有效的其他执行者。"""
        return tuple(
            run
            for run in sorted(self.runs.values(), key=lambda item: item.task_ref)
            if (after_ref is None or run.task_ref > after_ref) and (run.state is TaskState.QUEUED
            or (run.state is TaskState.RUNNING and run.lease_expires_at is not None and run.lease_expires_at <= now))
        )[:limit]


class Authorization:
    """测试可在工具返回后撤销权限，验证结果不被发布。"""

    def __init__(self, access: TaskToolAccess | None = None) -> None:
        """默认只核来源，需要受限工具的用例显式提供实时授权。"""
        self.allowed = True
        self.access = access
        self.calls: list[tuple[TaskSourceBinding, ...]] = []

    async def authorize(self, run: TaskRun, *,
                        source_bindings: tuple[TaskSourceBinding, ...] = ()) -> TaskToolAccess | None:
        """撤销后不再允许读或采用正文。"""
        self.calls.append(source_bindings)
        if not self.allowed:
            raise TaskAuthorizationDenied("revoked")
        return self.access


type AnswerTurns = tuple[ModelTurn, AnswerBody]
type ScriptResult = ModelTurn | AnswerTurns
type ScriptStep = ModelTurn | AnswerBody | Callable[[ModelRequest], ScriptResult]


def model_calls(request: ModelRequest, tool_ref: str | None = None) -> list[ToolCall]:
    """读取实际助手轮次中的冻结工具调用，按需保留指定工具。"""
    calls = [call for message in request.messages for call in message.tool_calls]
    return calls if tool_ref is None else [call for call in calls if call.tool_ref == tool_ref]


def call_arguments(call: ToolCall) -> dict[str, JsonValue]:
    """从原生工具调用独立解码模型输出的 JSON 参数对象。"""
    return _ARGUMENTS.validate_json(call.arguments_json)


def model_observations(request: ModelRequest, tool_ref: str | None = None) -> list[ModelObservation]:
    """从实际请求的工具返回及已选依据帧解码材料，保留原资料工具名。"""
    values = []
    for message in request.provider_messages():
        if message.role is not MessageRole.TOOL:
            continue
        evidence = message.tool_ref == "answer_evidence"
        if tool_ref is not None and message.tool_ref != tool_ref and not evidence:
            continue
        try:
            payload = json.loads(message.content_text)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        for item in payload["observations"] if evidence else (payload,):
            if not isinstance(item, dict) or not isinstance(item.get("observation_ref"), str):
                continue
            if evidence and tool_ref is not None and item.get("tool_ref") != tool_ref:
                continue
            values.append(_MODEL_OBSERVATION.validate_python(item))
    return values


def saved_calls(steps: Sequence[TaskStep]) -> list[tuple[TaskStep, TaskCallTool]]:
    """按耐久任务日志合同独立还原已登记的工具调用参数。"""
    return [(step, _CALL.validate_json(step.input_json)) for step in steps if step.kind in {"tool", "delegation"}]


class ScriptModel:
    """按脚本或完整请求回调返回原生模型轮次，并记录实际请求。"""

    def __init__(
        self,
        *turns: ScriptResult | Callable[[ModelRequest], ScriptResult],
        request_validator: Callable[[ModelRequest], None] | None = None,
    ) -> None:
        """只接受有限 ModelTurn 脚本或 ModelRequest 回调，脚本耗尽即失败。"""
        self.turns: list[ScriptStep] = [
            turn for script in turns for turn in (script if isinstance(script, tuple) else (script,))
        ]
        self.requests: list[ModelRequest] = []
        self.validated_requests: list[ModelRequest] = []
        self.request_validator = request_validator

    def validate_request(self, request: ModelRequest) -> None:
        """记录原生路由校验；可选回调检查完整消息和工具合同。"""
        self.validated_requests.append(request)
        if self.request_validator is not None:
            self.request_validator(request)

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """记录每次请求，按工具阶段消费脚本并返回一个原生模型轮次。"""
        self.requests.append(request)
        while self.turns and isinstance(self.turns[0], AnswerBody) and request.tools:
            self.turns.pop(0)
        scripted = self.turns.pop(0)
        if isinstance(scripted, AnswerBody):
            scripted = scripted.turn
        turn = scripted(request) if callable(scripted) else scripted
        if isinstance(turn, tuple):
            self.turns[0:0] = turn[1:]
            turn = turn[0]
        if (turn.message.tool_calls and len(turn.message.tool_calls) == 1
                and turn.message.tool_calls[0].tool_ref == "task.prepare_answer"
                and not any(tool.tool_ref == "task.prepare_answer" for tool in request.tools)
                and self.turns and isinstance(self.turns[0], AnswerBody)
                and not any(json.loads(turn.message.tool_calls[0].arguments_json).values())):
            # 未开放准备工具且声明为空时，直接输出紧邻的待答正文。
            body = self.turns.pop(0)
            assert isinstance(body, AnswerBody)
            turn = body.turn
        if type(turn) is not ModelTurn:
            raise TypeError("测试模型脚本必须返回 ModelTurn")
        await emit_model_content(turn.message.content_text)
        return turn


class Tool:
    """返回测试定义的实际观察，可注入受控异步等待。"""

    def __init__(self, callback: Callable[[TaskToolContext], Awaitable[TaskObservation]]) -> None:
        """统一注册一个知识搜索能力，参数允许 query 字段。"""
        self.callback = callback
        self.calls = 0

    @property
    def definition(self) -> ToolSpec:
        """能力目录与测试工具参数保持一致。"""
        return define_tool(
            tool_ref="knowledge.search",
            description="搜索授权知识。",
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "additionalProperties": False,
            },
            owner=__name__,
            category="knowledge",
            operations=(
                ToolOperation(
                    "execute",
                    effect="external_read",
                    authorization="task",
                    recovery="block_unknown",
                    delegatable=True,
                ),
            ),
        )

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        """统计真实能力调用后执行测试回调。"""
        self.calls += 1
        return await self.callback(context)


OWNER = TaskOwner(source="workbench", namespace="test", principal_id="owner")
CITATION = SourceCitation(citation_id="C1", source_ref="source1", source_version_ref="version1", locator="第 1 页")


async def source_result(context: TaskToolContext) -> TaskObservation:
    """模拟真实资料结果，后续模型必须能看到其原引用。"""
    return TaskObservation(
        tool_ref="knowledge.search",
        status="success",
        text="甲方案有前置条件。",
        citations=(CITATION,),
        source_bindings=(source_binding("source1"),),
    )


def source_binding(source_ref: str = "source1") -> CatalogSourceBinding:
    """创建无需外部授权的闭集目录身份，供纯 runner/计算行为测试传播。"""
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    return CatalogSourceBinding(
        scope_json=scope.canonical_bytes().decode("utf-8"),
        space_ref="01940000-0000-7000-8000-000000000001",
        source_versions=((source_ref, "version1"),),
        # Generic runner fixtures do not model the directory material page.
        material_refs=None,
        access_revision=None,
    )


def tool_reply(request: ModelRequest, tool_ref: str) -> str | None:
    """返回当前原生消息中指定工具最近一次的 TOOL 正文。"""
    return next((message.content_text for message in reversed(request.messages)
                 if message.role is MessageRole.TOOL and message.tool_ref == tool_ref), None)


def tool_object(request: ModelRequest, tool_ref: str) -> dict[str, object]:
    """解析带结构的核心工具返回，避免测试替身构造旧观察对象。"""
    result = json.loads(tool_reply(request, tool_ref) or "null")
    assert isinstance(result, dict)
    return result


async def setup_run(
    model: ModelPort,
    *,
    tool: Tool | None = None,
    limits: RuntimeLimits | None = None,
) -> tuple[TaskRunner, MemoryStore, Authorization, Clock, TaskRun]:
    """直接受理一个未开始任务，便于测试精确控制执行与取消时机。"""
    clock, store, authorization = Clock(), MemoryStore(), Authorization()
    tools = TaskToolBindings((tool,) if tool else ())
    runner = TaskRunner(store, model, tools, authorization, clock=clock)
    run = TaskRun(
        task_ref="task_test",
        owner=OWNER,
        request_key="key",
        input_digest="digest",
        goal="比较方案",
        created_at=clock(),
        updated_at=clock(),
        round=ExecutionRound(
            time_calibration=TimeCalibrationSnapshot(),
            number=1, started_at=clock(), deadline_at=clock() + timedelta(seconds=600), limits=limits or RuntimeLimits()
        ),
        metadata={"trace_id": "trace_test"},
    )
    return runner, store, authorization, clock, await store.admit(run)
