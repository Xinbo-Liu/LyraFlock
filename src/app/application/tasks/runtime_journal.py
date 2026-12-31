"""把中立 runtime 快照和私有事件原子投影到应用任务存储，保留原租约及版本校验。"""

import asyncio
import json
from bisect import bisect_left
from collections.abc import Callable, Iterator, Sequence
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Literal, Protocol
from uuid import uuid4

from pydantic import TypeAdapter

from agent_contracts.observability.diagnostics import DiagnosticEvent, DiagnosticEventName
from agent_contracts.observability.execution_context import ExecutionCorrelation
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch
from agent_contracts.runtime.native_model import ModelTurn, ModelUsage
from agent_contracts.runtime.tool_catalog import ToolCatalogPort
from agent_contracts.tasks.models import OBSERVATION_TEXT_MAX_CHARS, TaskAnswer, TaskCallTool, TaskObservation
from agent_runtime.errors import ModelResponseInvalid
from agent_runtime.state import CallRecord, JobStatus, RuntimeEvent, RuntimeJob, RuntimeSnapshot
from app.application.tasks.answer_stream import AnswerStreamObservation
from app.application.tasks.control_tool_specs import TASK_CONTROL_SPECS
from app.application.tasks.delegation import delegation_anchor_ref
from app.application.tasks.models import QUESTION_OUTCOME, TaskConsumption, TaskRun, TaskStep
from app.application.tasks.observation_references import read_task_observation
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.ports import TaskStorePort
from app.application.tasks.runtime_snapshot import read_runtime_snapshot, write_runtime_snapshot
from app.application.tasks.web_delivery import verify_stored_web_outcome
from app.observability.diagnostics import emit_diagnostic
from app.observability.events import try_monotonic_start_ns

_ANSWER = TypeAdapter(TaskAnswer)
_OBSERVATION = TypeAdapter(TaskObservation)
_MODEL_TURN = TypeAdapter(ModelTurn)
_DRAFT_END_REASONS = {
    "model_failed": "failed", "model_interrupted": "interrupted",
    "model_incomplete": "truncated", "answer_feedback": "rejected",
}


class RuntimeRecord(Protocol):
    """同一执行领取期间的只读事实。续租和步骤提交可替换快照，读取方不能保留陈旧副本。"""

    @property
    def run(self) -> TaskRun: ...

    @property
    def steps(self) -> Sequence[TaskStep]: ...

    def clock(self) -> datetime: ...

    def observations(self, job: RuntimeJob | None = None) -> tuple[TaskObservation, ...]: ...

    def member_observations(self, parent: str | None) -> Iterator[tuple[TaskStep, TaskObservation]]: ...

    def step_observation(self, step: TaskStep) -> TaskObservation: ...


class ApplicationRuntimeJournal:
    """一个根 claim 的应用事务适配器；私有续接内容不进入公开进度。"""

    def correlation(self, step_ref: str) -> ExecutionCorrelation | None:
        """仅绑定持久任务中的原请求 Trace；缺失时不推断执行关联。"""
        trace = self.run.origin.trace_id
        return (ExecutionCorrelation(trace, self.run.task_ref, self.run.round.number, step_ref)
                if isinstance(trace, str) else None)

    def __init__(
        self, store: TaskStorePort, run: TaskRun, steps: tuple[TaskStep, ...], clock: Callable[[], datetime],
        *, catalog: ToolCatalogPort,
    ) -> None:
        """恢复已授权日志，所有后续采用仍核当前数据库 revision 与 claim。"""
        self.store, self.run, self.steps, self.clock = store, run, list(steps), clock
        self.catalog = catalog
        self.claim = run.claim_ref
        self.lock = asyncio.Lock()
        self.active_models: dict[str, str] = {}
        # 仅当本 claim 能确认指定尝试没有持久草稿时，撤回才可跳过查库。
        self._unpublished_model_step: str | None = None
        self._recovering = 0
        self._observations: dict[str, tuple[str, TaskObservation]] = {}
        self.answer_observation: AnswerStreamObservation | None = None
        self.question_step: TaskStep | None = None
        for step in steps:
            if step.round_number != run.round.number:
                continue
            if step.kind == "model":
                job_ref = json.loads(step.input_json).get("trace_id")
                if isinstance(job_ref, str):
                    self.active_models[job_ref] = step.step_ref
            elif (step.kind == "validation" and step.state == "completed" and step.parent_step_ref is None
                  and step.result_json is not None and json.loads(step.result_json).get("action") == "ask_user"):
                self.question_step = step

    async def update(
        self, *, step: TaskStep | None = None, recovery: tuple[str | None, str, int] | None = None,
        recovery_finished: bool = False, **updates: object,
    ) -> None:
        """串行处理执行进展、恢复计数与续租，取消后的迟到业务结果由存储拒绝。"""
        async with self.lock:
            await self._update_locked(
                step=step, recovery=recovery, recovery_finished=recovery_finished, **updates
            )

    async def _update_locked(
        self, *, step: TaskStep | None = None, recovery: tuple[str | None, str, int] | None = None,
        recovery_finished: bool = False, **updates: object,
    ) -> None:
        """调用方持有日志锁；按操作更新安全标量或业务进展，恢复结束只结算同根恢复计数。"""
        if recovery_finished:
            self._recovering -= 1
            if self._recovering < 0:
                raise ValueError("task_recovery_not_started")
            self.run = self.run.model_copy(update={
                "reason": "transient_recovery" if self._recovering else None,
            })
            return
        now = self.clock()
        if recovery is not None:
            parent_step_ref, reason, attempt = recovery
            metadata, step = await self.store.record_recovery(
                self.run.owner, self.run.task_ref, expected_revision=self.run.revision, claim_ref=self.claim,
                now=now, reason=reason, attempt=attempt,
                parent_step_ref=parent_step_ref,
            )
            if attempt == 1:
                self._recovering += 1
            self.run = self.run.model_copy(update={
                "revision": metadata.revision, "updated_at": metadata.updated_at, "reason": metadata.reason,
            })
            self.steps.append(step)
            return
        if step is None and not updates:
            if self.claim is None:
                raise ValueError("task_execution_claim_required")
            metadata = await self.store.renew_execution(
                self.run.owner, self.run.task_ref, expected_revision=self.run.revision,
                claim_ref=self.claim, now=now, reason=self.run.reason,
            )
            self.run = self.run.model_copy(update={
                "revision": metadata.revision, "updated_at": metadata.updated_at,
                "lease_expires_at": metadata.lease_expires_at, "reason": metadata.reason,
            })
            return
        changed = self.run.model_copy(
            update={
                "updated_at": now,
                "lease_expires_at": min(
                    now + timedelta(seconds=TASK_POLICY.lease_seconds), self.run.round.deadline_at
                ),
                **updates,
            }
        )
        previous_round = self.run.round
        reports: list[ModelUsage] = []
        position = None
        if step is not None:
            index = bisect_left(self.steps, step.sequence, key=lambda saved: saved.sequence)
            if index < len(self.steps) and self.steps[index].step_ref == step.step_ref:
                position = index
            previous = self.steps[position] if position is not None else None
            old_usage = {} if previous is None else previous.model_usage
            if any(key in step.model_usage and step.model_usage[key] != value for key, value in old_usage.items()):
                raise ValueError("task_model_usage_receipt_changed")
            reports = [report for key, report in step.model_usage.items() if key not in old_usage]
            step = step.model_copy(update={
                "dispatches": previous.dispatches if previous is not None else step.dispatches,
                "model_usage": old_usage | step.model_usage,
            })
        usage = previous_round.token_usage.with_reports(reports)
        if changed.round.token_usage is not usage:
            changed = changed.model_copy(update={"round": changed.round.model_copy(update={"token_usage": usage})})
        total = self.run.total_usage
        if total is None and previous_round.number == 1:
            total = TaskConsumption.model_validate(changed.round, from_attributes=True)
        elif total is not None and changed.round is not previous_round:
            counts = {name: getattr(total, name) + getattr(changed.round, name) - getattr(previous_round, name)
                      for name in ("model_calls", "tool_calls", "delegation_tasks")}
            total = TaskConsumption(**counts, token_usage=total.token_usage.with_reports(reports))
        if total is not None and total is not changed.total_usage:
            changed = changed.model_copy(update={"total_usage": total})
        self.run = await self.store.save(
            changed, expected_revision=self.run.revision, claim_ref=self.claim, step=step
        )
        if step is not None:
            if position is None:
                self.steps.append(step)
            else:
                self.steps[position] = step
        if self.run.runtime_state is not None and any(
            item.round_number == self.run.round.number and item.state == "dispatched" for item in self.steps
        ):
            snapshot = read_runtime_snapshot(self.run.runtime_state)
            closed_members = {
                delegation_anchor_ref(job)
                for job in snapshot.jobs
                if job.status.value != "running"
            }
            self.steps = [
                item.interrupted(now)
                if item.round_number == self.run.round.number
                and (self.run.state.value != "running" or item.parent_step_ref in closed_members)
                else item
                for item in self.steps
            ]

    async def write_answer_stream(self, draft_ref: str, action: str, text: str = "", *,
                                  end_reason: str = "rejected") -> None:
        """流写入与心跳共享原 claim 锁，但不重写完整私有执行快照。"""
        waiting = try_monotonic_start_ns()
        async with self.lock:
            await self._write_answer_stream_locked(draft_ref, action, text, end_reason, waiting)

    async def _write_answer_stream_locked(self, draft_ref: str, action: str, text: str,
                                          end_reason: str, waiting: int | None) -> None:
        """调用方持有 claim 锁，已确定没有持久草稿的尝试只结束观测。"""
        if "web_selection_v1" in self.run.metadata:
            return
        if self.claim is None:
            raise ValueError("answer_stream_claim_required")
        if action == "reset" and self._unpublished_model_step == draft_ref:
            self._observe_answer_stream(draft_ref, action, end_reason=end_reason)
            return
        if action in {"begin", "append"}:
            # 写入可能成功而回执丢失，调用存储前即撤销“没有草稿”的判断。
            self._unpublished_model_step = None
        started = try_monotonic_start_ns()
        observed = self.answer_observation
        if observed is not None and observed.draft_ref == draft_ref:
            observed.duration("journal_wait_ms", waiting, started)
        try:
            await self.store.write_answer_stream(self.run.owner, self.run.task_ref,
                round_number=self.run.round.number, claim_ref=self.claim, draft_ref=draft_ref, action=action, text=text)
        finally:
            if observed is not None and observed.draft_ref == draft_ref:
                observed.duration("commit_ms", started, try_monotonic_start_ns())
        if action == "reset":
            self._unpublished_model_step = draft_ref
        if observed is not None and observed.draft_ref == draft_ref and text and action in {"begin", "append"}:
            observed.published(len(text), try_monotonic_start_ns())
        self._observe_answer_stream(draft_ref, action, end_reason=end_reason)

    def _observe_answer_stream(self, draft_ref: str, action: str, *, end_reason: str = "completed") -> None:
        """首批及尝试结束各记一次安全聚合；观测失败不能影响正文发布。"""
        try:
            observed = self.answer_observation
            if observed is None or observed.draft_ref != draft_ref:
                return
            first = action in {"begin", "append"} and observed.publish_count == 1
            if not first and action not in {"reset", "complete"}:
                return
            if not first:
                self.answer_observation = None
                if end_reason == "tool_turn" and not observed.content_chunk_count:
                    return
            trace = self.run.origin.trace_id
            if not isinstance(trace, str):
                return
            emit_diagnostic(DiagnosticEvent(
                event_name=DiagnosticEventName.TASK_ANSWER_STREAM, trace_id=trace,
                operation_id="task.answer.stream",
                status=("running" if first else "completed" if end_reason in {"completed", "tool_turn"}
                        else "cancelled" if end_reason == "cancelled" else "failed"),
                context={"component": "task.answer.stream",
                         "phase": "first_publish" if first else "summary",
                         "agent_task_ref": self.run.task_ref, "step_ref": draft_ref,
                         "round_number": self.run.round.number,
                         **observed.context(try_monotonic_start_ns()),
                         **({} if first else {"end_reason": end_reason}),
                         "model_call_count": self.run.round.model_calls},
            ))
        except BaseException:
            return

    def finish_answer_observation(self, reason: str) -> None:
        """结束未获正常终态事件的尝试；不写正文或改变任务、取消与异常结果。"""
        observed = self.answer_observation
        if observed is not None:
            self._observe_answer_stream(observed.draft_ref, "complete", end_reason=reason)

    def _step_by_ref(self, step_ref: str) -> TaskStep:
        """当前尝试多在日志末尾，按引用回找可跳过较早轮次的步骤。"""
        return next(step for step in reversed(self.steps) if step.step_ref == step_ref)

    async def record_dispatch(self, step_ref: str, dispatch: ExternalCallDispatch) -> None:
        """实际外呼登记不能覆盖其他子任务的心跳或步骤追加。"""
        async with self.lock:
            position = next(i for i in reversed(range(len(self.steps))) if self.steps[i].step_ref == step_ref)
            step = self.steps[position]
            if step.state != "dispatched":
                raise ValueError("runtime_dispatch_step_closed")
            changed = step.model_copy(update={"dispatches": (*step.dispatches, dispatch), "updated_at": self.clock()})
            now = self.clock()
            run = self.run.model_copy(
                update={
                    "updated_at": now,
                    "lease_expires_at": min(
                        now + timedelta(seconds=TASK_POLICY.lease_seconds), self.run.round.deadline_at
                    ),
                }
            )
            self.run = await self.store.save(
                run, expected_revision=self.run.revision, claim_ref=self.claim, step=changed
            )
            self.steps[position] = changed

    async def record_model_usage(self, step_ref: str, invocation_ref: str, usage: ModelUsage) -> None:
        """回执按原 invocation 去重，并与轮次汇总同一 CAS 事务采用。"""
        async with self.lock:
            step = self._step_by_ref(step_ref)
            if not any(value.invocation_ref == invocation_ref for value in step.dispatches):
                raise ValueError("task_model_usage_dispatch_missing")
            existing = step.model_usage.get(invocation_ref)
            if existing is not None:
                if existing != usage:
                    raise ValueError("task_model_usage_receipt_changed")
                return
            changed = step.model_copy(update={"model_usage": {**step.model_usage, invocation_ref: usage}})
            await self._update_locked(step=changed)

    def _new_step(
        self,
        job: RuntimeJob,
        *,
        kind: Literal["model", "tool", "delegation", "validation"],
        reference: str,
        payload: str,
    ) -> TaskStep:
        """子任务步骤关联原委派调用；整批模型调用保存在私有快照，不作为业务动作 JSON。"""
        now = self.clock()
        return TaskStep(
            task_ref=self.run.task_ref,
            round_number=self.run.round.number,
            sequence=self.steps[-1].sequence + 1 if self.steps else 1,
            step_ref=reference,
            kind=kind,
            state="dispatched",
            created_at=now,
            updated_at=now,
            parent_step_ref=delegation_anchor_ref(job),
            input_json=payload,
        )

    def _active_validation(self, job: RuntimeJob) -> TaskStep | None:
        return next((step for step in reversed(self.steps) if step.round_number == self.run.round.number
                     and step.kind == "validation" and step.state == "dispatched"
                     and step.parent_step_ref == delegation_anchor_ref(job)), None)

    async def begin_answer_validation(self, job: RuntimeJob, *, evidence: str = "{}") -> None:
        """最终核验保存采用的依据，恢复时继续同一核验步骤。"""
        async with self.lock:
            if active := self._active_validation(job):
                if active.input_json != evidence:
                    raise ValueError("task_validation_evidence_changed")
                return
            step = self._new_step(job, kind="validation", reference="step_" + uuid4().hex, payload=evidence)
            await self._update_locked(step=step)

    async def ensure_tool_outcome(self, root: RuntimeJob) -> None:
        """控制工具回执已包含终态。恢复时按同轮末次回执补齐唯一的交付核验。"""
        if root.status not in {JobStatus.COMPLETED, JobStatus.WAITING_INPUT}:
            return
        if not any(item.result and item.result.outcome is root.status for item in root.calls):
            return
        async with self.lock:
            step = next((item for item in reversed(self.steps) if item.round_number == self.run.round.number
                         and item.parent_step_ref is None), None)
            if step is None or step.kind != "validation" or step.result_json != root.outcome_json:
                step = await self._completed_validation(root, root.outcome_json)
                await self._update_locked(step=step)
            if root.status is JobStatus.WAITING_INPUT:
                self.question_step = step

    async def _completed_validation(self, job: RuntimeJob, payload: str | None) -> TaskStep:
        """闭合当前任务成员的核验；没有开始阶段的控制结果直接保存完成事实。"""
        if "web_selection_v1" in self.run.metadata and payload is not None and payload == job.outcome_json:
            if job.status == JobStatus.WAITING_INPUT:
                question = QUESTION_OUTCOME.validate_json(payload, strict=True)
                await verify_stored_web_outcome(self.store, self.run, question.report, (), question=True)
            elif job.status in {JobStatus.COMPLETED, JobStatus.BLOCKED}:
                await verify_stored_web_outcome(
                    self.store, self.run, _ANSWER.validate_json(payload, strict=True), self.observations(),
                )
        step = self._active_validation(job)
        if step is None:
            step = self._new_step(job, kind="validation", reference="step_" + uuid4().hex, payload="{}")
        return step.model_copy(update={"state": "completed", "result_json": payload, "updated_at": self.clock()})

    @staticmethod
    def tool_step_ref(job: RuntimeJob, call_ref: str) -> str:
        """步骤引用由当前任务已采用的调用身份和派发次数确定。"""
        record = next(item for item in job.calls if item.call.call_ref == call_ref)
        return record.attempt_ref

    def step_observation(self, step: TaskStep) -> TaskObservation:
        """复用同一步骤中原始字节仍一致的观察。"""
        if step.result_json is None:
            raise ValueError("task_observation_missing")
        cached = self._observations.get(step.step_ref)
        if cached is None or cached[0] != step.result_json:
            cached = (step.result_json, read_task_observation(step.result_json))
            self._observations[step.step_ref] = cached
        return cached[1]

    def member_observations(self, parent: str | None) -> Iterator[tuple[TaskStep, TaskObservation]]:
        """按原委派锚点读取完成观察，只复用该 claim 内相同原始字节的解码结果。"""
        # 用户修订后，旧原件的摘录、回读与派生计算也必须退出模型上下文。
        earliest = self.run.attachments.reset_round
        for step in self.steps:
            if step.round_number < earliest:
                continue
            if (step.kind not in {"tool", "delegation"} or step.parent_step_ref != parent
                    or step.state != "completed" or step.result_json is None):
                continue
            observation = self.step_observation(step)
            # 只保留发起确认的审计记录。未派发的请求不能算作本轮的一次内容读取。
            if (observation.tool_ref == "attachment.read" and observation.status == "rejected"
                    and observation.data.get("reason_code") == "attachment_confirmation_required"):
                continue
            yield step, observation

    def observations(self, job: RuntimeJob | None = None) -> tuple[TaskObservation, ...]:
        """按原步骤序号返回已采用的观察；省略成员时读取根任务，子结果须先经父任务采用。"""
        parent = None if job is None else delegation_anchor_ref(job)
        values: list[TaskObservation] = []
        for step, observation in self.member_observations(parent):
            # 私有任务锚点和拒绝计数身份不进入业务观察，其他工具的同名字段保持原义。
            data = deepcopy(observation.data)
            if observation.tool_ref in {"agent.read", "agent.wait"}:
                data.pop("adopted_child_step_ref", None)
                if (step.round_number != self.run.round.number
                        or data.get("adopted_child_status") not in {
                            JobStatus.WAITING_INPUT.value, JobStatus.BLOCKED.value, JobStatus.FAILED.value,
                        }):
                    data.pop("adopted_child_status", None)
            rejection = data.get("output_rejection")
            if (observation.status == "rejected" and isinstance(rejection, dict)
                    and any(spec.tool_ref == observation.tool_ref for spec in TASK_CONTROL_SPECS)):
                data["output_rejection"] = {key: value for key, value in rejection.items()
                    if key in {"category", "issues", "consecutive_count"}}
            values.append(replace(observation, data=data))
        originals = {value.observation_ref: value for value in values if value.reread_of is None}
        # 来源页是已复验的有界数值事实；相同页回读去重，普通回读仍只引用原观察。
        pages = {json.dumps(value.data["result_page"], sort_keys=True): value for value in values
                 if value.reread_of is not None and "result_page" in value.data}
        originals.update({value.observation_ref: value for value in pages.values()})
        return tuple(originals.values())

    def _completed_observation(
        self, snapshot: RuntimeSnapshot, job: RuntimeJob, record: CallRecord, payload: str,
    ) -> TaskObservation:
        """只从本轮实际结果提取业务观察，采用子任务前核对父子关系与完成状态。"""
        if record.result is None:
            raise ValueError("runtime_tool_result_missing")
        if payload != "{}":
            observation = read_task_observation(payload)
        else:
            text = record.result.content_text
            if len(text) > OBSERVATION_TEXT_MAX_CHARS:
                text = "结果较大，完整内容保存在本任务原始工具交换中。"
            observation = TaskObservation(tool_ref=record.call.tool_ref,
                status="rejected" if record.result.rejected else "success", text=text)
            if not record.result.rejected and record.call.tool_ref in {"agent.read", "agent.wait"}:
                # 观察可能只保留超长结果的提示。子任务的采用身份从本次完整的原生返回中读取。
                try:
                    data = json.loads(record.result.content_text)
                except json.JSONDecodeError:
                    data = None
                    observation = replace(observation, status="rejected")
                child = None
                if isinstance(data, dict) and data.get("status") != JobStatus.RUNNING.value:
                    child = snapshot.job(data["job_ref"])
                    if (child.status.value != data.get("status") or child.parent_ref != job.job_ref
                            or child.created_by_call_ref is None):
                        raise ValueError("runtime_child_result_mismatch")
                    observation = replace(observation,
                        data={"adopted_child_step_ref": delegation_anchor_ref(child),
                              "adopted_child_status": child.status.value})
                child_result = data.get("result") if isinstance(data, dict) else None
                if (child is not None and child.status is JobStatus.COMPLETED
                        and isinstance(child_result, dict) and isinstance(child_result.get("outputs"), list)):
                    answer = _ANSWER.validate_python(child_result)
                    child_observations = self.observations(child)
                    selected = {value.calculation_ref for value in answer.calculations}
                    observation = replace(
                        observation,
                        citations=answer.citations,
                        # 合并完全相同的原计算；同一引用的不同记录仍由观察合同拒绝。
                        calculations=tuple(dict.fromkeys(
                            value
                            for item in child_observations
                            for value in item.calculations
                            if value.calculation_ref in selected
                        )),
                        limitations=answer.limitations,
                        required_disclosures=tuple(dict.fromkeys(
                            value for item in child_observations for value in item.required_disclosures
                        )),
                        source_bindings=tuple(
                            binding for item in child_observations for binding in item.source_bindings
                        ),
                        artifacts=tuple({artifact.card_ref: artifact
                            for item in child_observations if item.status == "success"
                            for artifact in item.artifacts}.values()),
                    )
        return observation

    async def _project_step(self, snapshot: RuntimeSnapshot, job: RuntimeJob, event: RuntimeEvent) -> TaskStep | None:
        """在日志锁内把执行事件投影为单个业务步骤。这里不执行数据库写入。"""
        step: TaskStep | None = None
        if event.kind == "model_started":
            reference = "step_" + uuid4().hex
            step = self._new_step(job, kind="model", reference=reference, payload=event.payload_json)
            self.active_models[job.job_ref] = reference
            if job.parent_ref is None:
                self.finish_answer_observation("interrupted")
                self.answer_observation = AnswerStreamObservation(reference, try_monotonic_start_ns())
        elif event.kind == "model_completed":
            step = self._step_by_ref(self.active_models[job.job_ref])
            step = step.model_copy(
                update={"state": "completed", "result_json": event.payload_json, "updated_at": self.clock(),
                        "model_usage": step.model_usage or {
                            step.step_ref: _MODEL_TURN.validate_json(event.payload_json).usage}}
            )
        elif event.kind in {"model_failed", "model_interrupted"}:
            step = self._step_by_ref(self.active_models[job.job_ref])
            failure = {} if event.kind == "model_interrupted" else json.loads(event.payload_json)
            dispatched = event.kind == "model_interrupted" or bool(failure["dispatched"])
            unknown = dispatched and failure.get("reason") != ModelResponseInvalid.reason
            reason = "model_result_unknown" if unknown else failure["reason"]
            if step.state == "dispatched":
                step = step.model_copy(
                    update={
                        "state": "unknown" if unknown else "completed",
                        "updated_at": self.clock(),
                        "error_code": reason,
                    }
                )
            else:
                # 恢复事务已经闭合该事实；只采用任务阻断，不能改写旧步骤的终态。
                step = None
        elif event.kind in {"job_failed", "job_blocked"}:
            parent_ref = delegation_anchor_ref(job)
            active = [
                item
                for item in self.steps
                if item.round_number == self.run.round.number
                and item.parent_step_ref == parent_ref
                and item.state == "dispatched"
            ]
            if len(active) > 1:
                raise ValueError("runtime_member_multiple_active_steps")
            if active:
                step = active[0]
                step = step.interrupted(self.clock())
        elif event.kind == "tool_started":
            record = next(item for item in job.calls if item.call.call_ref == event.call_ref)
            call = TaskCallTool(tool_ref=record.call.tool_ref, arguments=json.loads(record.call.arguments_json))
            # 原生调用已核验有限 JSON；日志沿用其编码边界，不由模型序列化器额外收窄参数深度。
            payload = json.dumps(
                {"tool_ref": call.tool_ref, "arguments": call.arguments, "action": call.action},
                ensure_ascii=False, allow_nan=False, separators=(",", ":"),
            )
            step = self._new_step(
                job,
                kind="delegation" if call.tool_ref == "agent.delegate" else "tool",
                reference=record.attempt_ref,
                payload=payload,
            )
            if step.kind == "tool":
                # 尚未登记的工具仍交由原派发器拒绝，不因采集知识归属改变执行结果。
                spec = next((item for item in self.catalog.specs if item.tool_ref == call.tool_ref), None)
                operation = None if spec is None else spec.selected_operation(call.arguments)
                step = step.model_copy(update={
                    "knowledge_operation": operation is not None and operation.authorization == "knowledge",
                })
        elif event.kind == "tool_completed":
            record = next(item for item in job.calls if item.call.call_ref == event.call_ref)
            step = self._step_by_ref(record.attempt_ref)
            observation = self._completed_observation(snapshot, job, record, event.payload_json)
            observation = replace(observation, observation_ref=step.step_ref)
            step = step.model_copy(
                update={
                    "state": "completed",
                    "result_json": _OBSERVATION.dump_json(observation).decode(),
                    "updated_at": self.clock(),
                }
            )
        elif (event.kind == "answer_feedback" or (event.kind == "job_finished" and job.status is JobStatus.BLOCKED)
              ) and event.payload_json != "{}":
            step = await self._completed_validation(job, event.payload_json)
        elif event.kind == "job_finished" and job.job_ref == snapshot.root_ref:
            step = await self._completed_validation(job, job.outcome_json)
            if job.status is JobStatus.WAITING_INPUT:
                self.question_step = step
        return step

    async def save(self, snapshot: RuntimeSnapshot, event: RuntimeEvent) -> None:
        """持有日志锁分配步骤序号，再将快照、完整模型轮次或单调用结果同事务采用。"""
        waiting = try_monotonic_start_ns()
        async with self.lock:
            job = snapshot.job(event.job_ref)
            active_model = self.active_models.get(job.job_ref) if job.parent_ref is None else None
            if active_model is not None:
                end_reason = ("tool_turn" if event.kind == "model_completed" and job.calls
                              else _DRAFT_END_REASONS.get(event.kind))
                if end_reason is not None:
                    # 先撤回旧稿，再持久保存使其作废的进展。中途重启仍可恢复原步骤。
                    await self._write_answer_stream_locked(active_model, "reset", "", end_reason, waiting)
            step = await self._project_step(snapshot, job, event)
            await self._update_locked(
                step=step,
                runtime_state=write_runtime_snapshot(snapshot),
                round=self.run.round.model_copy(
                    update={
                        "model_calls": snapshot.model_calls,
                        "tool_calls": snapshot.tool_calls,
                        "delegation_tasks": snapshot.delegations,
                    }
                ),
            )
            if event.kind == "model_started" and job.parent_ref is None and step is not None:
                self._unpublished_model_step = step.step_ref
            if active_model is not None and event.kind == "job_finished":
                self._observe_answer_stream(active_model, "complete")
