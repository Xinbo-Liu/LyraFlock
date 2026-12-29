"""子任务保留外呼记录；只有提供方已证明零生成的预检结论能闭合登记。"""

import asyncio
import hashlib
import json
from dataclasses import asdict
from typing import Literal

import pytest
from pydantic import TypeAdapter

from agent_contracts.runtime.execution_dispatch import (
    ExternalCallDispatch,
    ExternalCallKind,
    record_external_dispatch,
)
from agent_contracts.runtime.model import ModelInputCapacity
from agent_contracts.runtime.native_model import MessageRole, ModelRequest, ModelTurn
from agent_contracts.tasks.models import TaskFinish
from agent_runtime.errors import ModelInputPrecheckFailed, ModelInputTooLarge, ModelNotDispatched, ModelUnavailable
from agent_runtime.state import JobStatus, RuntimeSnapshot
from app.application.tasks.models import TaskState
from app.application.tasks.reasons import public_task_reason
from tests.unit.tasks.support import ScriptModel, native_assistant_turn, native_tool_turn, setup_run, task_answer_turn

# 只复用固定合同的编译结果，每次仍校验并解码当前独立载荷。
_SNAPSHOT = TypeAdapter(RuntimeSnapshot)


def test_token_capacity_failure_compacts_history_and_closes_original_dispatch() -> None:
    """真实容量反馈在原预算内继续，失败与折叠一并保存，原历史不会丢失。"""
    async def scenario() -> None:
        class CapacityModel(ScriptModel):
            """仅首次分词拒绝；下一次检查原目标和可回读历史后完成回答。"""

            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                self.requests.append(request)
                await record_external_dispatch(ExternalCallDispatch(
                    ExternalCallKind.MODEL, f"capacity_{len(self.requests)}", "a" * 64))
                if len(self.requests) == 1:
                    raise ModelInputTooLarge("model_context_capacity_exhausted",
                        capacity=ModelInputCapacity(43293, 24576, 65536))
                assert any('"stored_message":' in message.content_text for message in request.messages)
                assert any(message.content_text == "比较方案" for message in request.messages)
                return native_assistant_turn("当前可见范围已说明。")

        model = CapacityModel()
        runner, store, _, _, run = await setup_run(model)
        run = run.model_copy(update={"metadata": {**run.metadata,
            "history": [{"role": "assistant", "text": "历史材料" * 1000}]}})
        store.runs[run.task_ref] = run
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED
        assert result.round.model_calls == len(model.requests) == 2 and result.round.tool_calls == 0
        snapshot = _SNAPSHOT.validate_json(result.runtime_state or "null")
        job = snapshot.job(snapshot.root_ref)
        assert job.folded_message_indices and not job.model_inflight
        assert any(message.content_text == "历史材料" * 1000 for message in job.messages)
        steps = [step for step in store.journal[run.task_ref] if step.kind == "model"]
        assert [step.state for step in steps] == ["completed", "completed"]
        assert steps[0].error_code == "model_input_too_large"
        assert all(len(step.dispatches) == 1 for step in steps)
    asyncio.run(scenario())


@pytest.mark.parametrize("role", ("reader", "verifier"))
@pytest.mark.parametrize("failure_phase", (
    "before_dispatch", "after_dispatch", "dispatch_then_not_dispatched", "precheck_failed", "input_too_large",
))
def test_child_model_failure_preserves_actual_dispatch_phase(
    role: Literal["reader", "verifier"],
    failure_phase: str,
) -> None:
    """子模型失败只关闭对应子任务；父任务观察失败后可自行完成，外呼证据不能被改写。"""

    known_unstarted = failure_phase in {"before_dispatch", "precheck_failed", "input_too_large"}
    expected_reason = ("model_input_too_large" if failure_phase == "input_too_large" else
                       "model_not_dispatched" if known_unstarted else "model_result_unknown")

    async def scenario() -> None:
        class PhaseModel(ScriptModel):
            """驱动原生委派与观察，并在子模型外呼的指定耐久边界失败。"""

            def __init__(self) -> None:
                super().__init__()
                self.child_requests: list[ModelRequest] = []
                self.dispatches: list[ExternalCallDispatch] = []
                self.root_wait_status: str | None = None

            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                self.requests.append(request)
                if request.trace_id.startswith("child_"):
                    self.child_requests.append(request)
                    assert f"角色：{role}" in request.messages[-1].content_text
                    assert "目标：核对局部证据" in request.messages[-1].content_text
                    if failure_phase == "before_dispatch":
                        raise ModelNotDispatched("child_material_blocked")
                    await self._record_dispatch(request)
                    if failure_phase == "precheck_failed":
                        raise ModelInputPrecheckFailed("model_input_precheck_failed")
                    if failure_phase == "input_too_large":
                        raise ModelInputTooLarge("model_context_capacity_exhausted")
                    if failure_phase == "dispatch_then_not_dispatched":
                        raise ModelNotDispatched("exception_cannot_retract_dispatch")
                    raise ModelUnavailable("provider_response_unknown")

                await self._record_dispatch(request)
                completed_calls = {
                    message.tool_ref: message
                    for message in request.messages
                    if message.role is MessageRole.TOOL
                }
                delegate_result = completed_calls.get("agent.delegate")
                wait_result = completed_calls.get("agent.wait")
                if delegate_result is None:
                    return native_tool_turn(("agent.delegate", {"role": role, "goal": "核对局部证据"}))
                if wait_result is None:
                    delegated = json.loads(delegate_result.content_text)
                    assert set(delegated) == {"job_ref", "status"}
                    return native_tool_turn(("agent.wait", {"job_ref": delegated["job_ref"]}))

                waited = json.loads(wait_result.content_text)
                self.root_wait_status = waited["status"]
                assert waited["status"] == JobStatus.FAILED.value
                assert waited["reason"] == expected_reason
                return await task_answer_turn(request, TaskFinish(answer="子目标执行失败，根任务保留此局部缺口。"))

            async def _record_dispatch(self, request: ModelRequest) -> None:
                dispatch = ExternalCallDispatch(
                    kind=ExternalCallKind.MODEL,
                    invocation_ref=f"model_invocation_{len(self.requests):08d}",
                    request_digest=hashlib.sha256(
                        json.dumps(asdict(request), ensure_ascii=False, allow_nan=False,
                                   separators=(",", ":")).encode("utf-8")
                    ).hexdigest(),
                )
                await record_external_dispatch(dispatch)
                self.dispatches.append(dispatch)

        model = PhaseModel()
        runner, store, _, _, admitted = await setup_run(model)
        result = await runner.run(admitted)

        assert result.state is TaskState.WAITING_INPUT and result.reason == "evidence_incomplete"
        assert result.result is not None and result.result.partial_reason == result.reason
        assert result.question_step_ref is None
        assert model.root_wait_status == JobStatus.FAILED.value
        assert len(model.child_requests) == 1
        assert result.round.model_calls == len(model.requests) == 4
        assert len(model.dispatches) == 3 + (failure_phase != "before_dispatch")
        assert result.claim_ref is None

        snapshot = _SNAPSHOT.validate_json(result.runtime_state or "null")
        child = next(job for job in snapshot.jobs if job.parent_ref == snapshot.root_ref)
        assert child.status is JobStatus.FAILED
        assert child.model_inflight is (not known_unstarted)
        assert snapshot.model_calls == result.round.model_calls
        assert snapshot.tool_calls == result.round.tool_calls == 2
        assert snapshot.delegations == result.round.delegation_tasks == 1

        child_steps = tuple(step for step in store.journal[admitted.task_ref]
                            if step.kind == "model" and step.parent_step_ref is not None)
        assert len(child_steps) == 1
        child_step = child_steps[0]
        assert child_step.state == ("completed" if known_unstarted else "unknown")
        assert child_step.error_code == expected_reason
        assert len(child_step.dispatches) == (0 if failure_phase == "before_dispatch" else 1)
        if child_step.dispatches:
            assert child_step.dispatches[0].kind is ExternalCallKind.MODEL
            assert child_step.dispatches[0] in model.dispatches

    asyncio.run(scenario())


@pytest.mark.parametrize("error_type,detail,reason,inflight", (
    (ModelInputPrecheckFailed, "native_input_validation_unavailable", "model_not_dispatched", False),
    (ModelInputTooLarge, "model_context_capacity_exhausted", "model_input_too_large", False),
    (ModelInputTooLarge, "model_wire_context_capacity_exhausted", "model_input_too_large", False),
    (ModelUnavailable, "model_response_unavailable", "model_result_unknown", True),
))
def test_root_model_failure_preserves_dispatch_and_public_reason(
    error_type: type[Exception], detail: str, reason: str, inflight: bool,
) -> None:
    """稳定原因不取提供方文本；明确零生成闭合步骤，未知派发保留原记录。"""
    async def scenario() -> None:
        class BoundaryFailureModel(ScriptModel):
            """模拟已登记调用返回明确预检拒绝或无法确认的生成结果。"""

            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                """保留原调用身份，错误类型描述提供方能够确认的执行事实。"""
                self.requests.append(request)
                await record_external_dispatch(ExternalCallDispatch(ExternalCallKind.MODEL, "precheck", "a" * 64))
                raise error_type(detail)

        model = BoundaryFailureModel()
        runner, store, _, _, admitted = await setup_run(model)
        result = await runner.run(admitted)
        assert result.state is TaskState.WAITING_INPUT and result.reason == reason
        assert public_task_reason(result.reason) == reason
        snapshot = _SNAPSHOT.validate_json(result.runtime_state or "null")
        assert snapshot.job(snapshot.root_ref).model_inflight is inflight
        steps = tuple(step for step in store.journal[admitted.task_ref] if step.kind == "model")
        assert len(steps) == 1 and len(steps[0].dispatches) == 1
        assert steps[0].state == ("unknown" if inflight else "completed") and steps[0].error_code == reason
        assert len(model.requests) == result.round.model_calls == 1

    asyncio.run(scenario())
