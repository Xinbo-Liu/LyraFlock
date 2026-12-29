"""验证完整批次落库、结果复用、未知外呼安全及独立委派生命周期。"""

import asyncio
import json
from collections.abc import Callable
from dataclasses import asdict, replace
from time import monotonic, time
from types import CoroutineType
from typing import Any

import pytest
from pydantic import TypeAdapter

import agent_runtime.engine as engine_module
from agent_contracts.runtime.execution_budget import ExecutionBudget, bind_execution_budget
from agent_contracts.runtime.native_model import (
    MessageRole,
    ModelMessage,
    ModelRequest,
    ModelTurn,
    ToolCall,
)
from agent_runtime.catalog import FlatToolCatalog
from agent_runtime.context import ModelRequestContext
from agent_runtime.engine import RuntimeEngine
from agent_runtime.errors import ModelUnavailable, RuntimeBudgetExhausted
from agent_runtime.state import (
    CallRecord,
    JobStatus,
    RuntimeEvent,
    RuntimeJob,
    RuntimeLimits,
    RuntimeSnapshot,
    ToolResult,
)
from agent_runtime.tool_catalog import (
    ToolArgumentIssue,
    ToolBinding,
    ToolCatalogError,
    ToolOperation,
    ToolSpec,
    define_tool,
)
from agent_runtime.tool_specs import AGENT_TOOL_SPECS

pytestmark = pytest.mark.anyio
_SNAPSHOT = TypeAdapter(RuntimeSnapshot)


def call(reference: str, tool: str, arguments: dict[str, object] | None = None) -> ToolCall:
    """生成有唯一身份的测试调用。"""
    return ToolCall(call_ref=reference, tool_ref=tool, arguments_json=json.dumps(arguments or {}))


def turn(*calls: ToolCall, answer: str = "") -> ModelTurn:
    """构造原生 assistant 轮次，不使用动作 JSON。"""
    return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=answer, tool_calls=calls))


def snapshot() -> RuntimeSnapshot:
    """固定原受理截止及共享预算。"""
    root = RuntimeJob("task_test", "检索并回答", (ModelMessage(role=MessageRole.USER, content_text="检索并回答"),))
    return RuntimeSnapshot(root.job_ref, time() + 600, RuntimeLimits(), (root,))


class Journal:
    """每次提交序列化再读取，避免测试只证明内存对象能工作。"""

    def __init__(self, value: RuntimeSnapshot) -> None:
        self.value = value
        self.events: list[RuntimeEvent] = []

    async def save(self, value: RuntimeSnapshot, event: RuntimeEvent) -> None:
        self.value = _SNAPSHOT.validate_json(_SNAPSHOT.dump_json(value))
        self.events.append(event)


class Model:
    """根据真实请求历史返回下一轮，并保存请求以检查续接。"""

    def __init__(self, produce: Callable[[ModelRequest], ModelTurn]) -> None:
        self.produce = produce
        self.requests: list[ModelRequest] = []

    def validate_request(self, request: ModelRequest) -> None:
        """中立 DTO 已在构造时校验原生批次闭合。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        self.requests.append(request)
        return self.produce(request)


class Authorization:
    """记录授权检查，拒绝测试可以替换 check。"""

    async def check(self, job: RuntimeJob) -> None:
        """本测试没有业务权限变更。"""


class Tools:
    """工具行为由测试控制，终态由业务 finalize 生成。"""

    unavailable_result = ToolResult("所选工具当前不可调用。", rejected=True)

    def __init__(self, *, safe: bool = True, interrupt: str | None = None) -> None:
        self.safe, self.interrupt = safe, interrupt
        self.calls: list[str] = []
        declared = self.definitions(snapshot().jobs[0])
        self.catalog = FlatToolCatalog((*AGENT_TOOL_SPECS, *declared))
        self.bindings = tuple(ToolBinding(item.tool_ref, self.execute) for item in declared)

    def definitions(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
        operation = ToolOperation("execute", recovery="safe_retry" if self.safe else "block_unknown")
        return (define_tool(tool_ref="read", description="读取", parameters={"type": "object"},
            owner=__name__, category="local", operations=(operation,)),)

    def request_context(self, job: RuntimeJob, definitions: tuple[ToolSpec, ...]) -> ModelRequestContext:
        return ModelRequestContext()

    async def receive_content(self, job: RuntimeJob, text: str) -> None:
        """这些恢复场景不生成公开正文；出现正文回调说明阶段约束被破坏。"""
        raise AssertionError("unexpected_answer_content")

    def invalid_arguments(self, job: RuntimeJob, request: ToolCall,
                          issues: tuple[ToolArgumentIssue, ...]) -> ToolResult:
        return ToolResult("参数不符合能力合同。")

    def unavailable_call(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
        return self.unavailable_result

    def catalog_unavailable(self, job: RuntimeJob, request: ToolCall, error: ToolCatalogError) -> ToolResult:
        return ToolResult("工具合同当前不可用。")

    async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
        self.calls.append(request.call_ref)
        if request.call_ref == self.interrupt:
            raise asyncio.CancelledError
        return ToolResult("结果 " + request.call_ref)

    async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
        return ToolResult(message.content_text, outcome=JobStatus.COMPLETED,
                          outcome_json=json.dumps({"answer": message.content_text}))

    def child_messages(self, goal: str, role: str) -> tuple[ModelMessage, ...]:
        return (ModelMessage(role=MessageRole.USER, content_text=goal),)


def engine(journal: Journal, model: Model, tools: Tools) -> RuntimeEngine:
    """以耐久副本恢复，使用相同原截止。"""
    return RuntimeEngine(journal.value, model=model, journal=journal, tools=tools, authorization=Authorization())


@pytest.mark.parametrize("tool_timeout", (False, True))
async def test_tool_wait_obeys_root_monotonic_budget_without_reclassifying_its_own_timeout(tool_timeout: bool) -> None:
    """原 UTC 期限尚远时，工具仍受单调预算约束；工具自身超时保留原异常。"""
    failure = TimeoutError("tool_timeout")

    class WaitingTools(Tools):
        async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
            self.calls.append(request.call_ref)
            if tool_timeout:
                raise failure
            await asyncio.Event().wait()
            raise AssertionError("工具等待应由原轮截止取消")

    tools = WaitingTools()
    runtime = engine(Journal(snapshot()), Model(lambda request: turn(call("read-once", "read"))), tools)
    with bind_execution_budget(ExecutionBudget(monotonic() + 0.1)):
        expected = TimeoutError if tool_timeout else RuntimeBudgetExhausted
        with pytest.raises(expected) as caught:
            await asyncio.wait_for(runtime.run(), timeout=1)
    if tool_timeout:
        assert caught.value is failure
    else:
        assert str(caught.value) == "deadline_exhausted"
    assert tools.calls == ["read-once"]
    assert runtime.snapshot.job(runtime.snapshot.root_ref).calls[0].state == "running"


async def test_large_batch_can_be_read_from_durable_context_before_answering() -> None:
    """多页数据不会卡在同一超限快照；模型按原索引回读准确事实后继续完成。"""
    facts = "预算6200万元，原预算5000万元；差额1200万元，增幅24%，出处B.p3。"
    original = "完整原文。" * 12000 + facts
    journal = Journal(replace(snapshot(), limits=RuntimeLimits(input_bytes=32000)))

    class LargeTools(Tools):
        async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
            self.calls.append(request.call_ref)
            return ToolResult(original)

    def produce(request: ModelRequest) -> ModelTurn:
        assert len(json.dumps(asdict(request), ensure_ascii=False, separators=(",", ":")).encode()) <= 32000
        replies = [message for message in request.messages if message.role is MessageRole.TOOL]
        if not replies:
            assert "agent.read_context" not in {tool.tool_ref for tool in request.tools}
            return turn(call("large_one", "read"), call("large_two", "read"))
        page = next((message for message in replies if message.tool_ref == "agent.read_context"), None)
        if page is None:
            assert "agent.read_context" in {tool.tool_ref for tool in request.tools}
            index = json.loads(replies[0].content_text)["stored_message"]
            return turn(call("read_exact", "agent.read_context", {
                "message_index": index, "start": len(original) - len(facts), "limit": 128}))
        assert json.loads(page.content_text)["text"] == facts
        return turn(answer=facts)

    tools = LargeTools()
    result = await engine(journal, Model(produce), tools).run()
    root = result.job(result.root_ref)
    assert root.status is JobStatus.COMPLETED and root.outcome_json is not None
    assert json.loads(root.outcome_json)["answer"] == facts
    assert tools.calls == ["large_one", "large_two"] and result.model_calls == 3 and result.tool_calls == 3
    assert root.messages[2].content_text == root.messages[3].content_text == original


async def test_batch_saved_before_dispatch_and_completed_result_reused() -> None:
    """完成项不重发，续接保留执行身份，未派发项首次取得身份；重试仍消耗原账本。"""
    journal = Journal(snapshot())
    model = Model(lambda request: turn(call("one", "read"), call("two", "read"), call("three", "read"))
                  if not any(message.role is MessageRole.ASSISTANT for message in request.messages)
                  else turn(answer="完成"))
    first = Tools(interrupt="two")
    with pytest.raises(asyncio.CancelledError):
        await engine(journal, model, first).run()
    current = journal.value.job("task_test")
    assert [record.state for record in current.calls] == ["completed", "running", "pending"]
    references = [record.execution_ref for record in current.calls]
    assert references[0] is not None and references[1] is not None and references[0] != references[1]
    assert references[2] is None
    with pytest.raises(ValueError, match="runtime_call_execution_ref_invalid"):
        _ = current.calls[2].reference
    assert json.loads(next(event.payload_json for event in journal.events if event.kind == "model_completed"))[
        "message"]["tool_calls"][1]["call_ref"] == "two"
    assert [event.kind for event in journal.events][:2] == ["model_started", "model_completed"]
    payload = asdict(journal.value)
    payload["jobs"][0]["calls"][1].pop("execution_ref")
    with pytest.raises(ValueError, match="runtime_call_execution_ref_invalid"):
        _SNAPSHOT.validate_python(payload)

    class ResumedTools(Tools):
        async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
            record = next(item for item in job.calls if item.call.call_ref == request.call_ref)
            assert job.calls == journal.value.job(job.job_ref).calls
            if request.call_ref == "two":
                assert record.execution_ref == references[1]
                assert record.attempt_ref == str(references[1]) + "_2"
            else:
                assert request.call_ref == "three" and record.execution_ref is not None
                assert record.attempt_ref == record.execution_ref + "_1"
            return await super().execute(job, request)

    resumed = ResumedTools()
    result = await engine(journal, model, resumed).run()
    assert resumed.calls == ["two", "three"]
    assert result.model_calls == 2 and result.tool_calls == 4
    assert result.job("task_test").status is JobStatus.COMPLETED
    replies = [item.tool_call_ref for item in model.requests[-1].messages if item.role is MessageRole.TOOL]
    assert replies == ["one", "two", "three"]


async def test_durable_model_body_is_finalized_without_another_model_call() -> None:
    """正文已提交而最终采用前退出时，恢复继续校验，已耗尽的调用额度不阻止交付。"""
    class InterruptedJournal(Journal):
        async def save(self, value: RuntimeSnapshot, event: RuntimeEvent) -> None:
            await super().save(value, event)
            if event.kind == "model_completed":
                raise asyncio.CancelledError

    journal = InterruptedJournal(replace(snapshot(), limits=RuntimeLimits(model_calls=1)))
    model = Model(lambda request: turn(answer="已持久化的完整正文。"))
    with pytest.raises(asyncio.CancelledError):
        await engine(journal, model, Tools()).run()
    assert not journal.value.jobs[0].model_inflight
    assert journal.value.jobs[0].status is JobStatus.RUNNING

    result = await engine(journal, model, Tools()).run()
    root = result.job(result.root_ref)
    assert root.status is JobStatus.COMPLETED
    assert json.loads(root.outcome_json or "{}")["answer"] == "已持久化的完整正文。"
    assert result.model_calls == len(model.requests) == 1


@pytest.mark.parametrize("interrupt_after", (None, "model_completed", "tool_completed"))
async def test_prepared_same_turn_body_is_validated_without_a_closing_model_turn(
    interrupt_after: str | None,
) -> None:
    """正文与准备收据按原身份恢复；交付完整候选，不额外生成可能丢失正文的收尾。"""
    class InterruptedJournal(Journal):
        interrupted = False

        async def save(self, value: RuntimeSnapshot, event: RuntimeEvent) -> None:
            await super().save(value, event)
            if event.kind == interrupt_after and not self.interrupted:
                self.interrupted = True
                raise asyncio.CancelledError

    class PreparingTools(Tools):
        async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
            self.calls.append(request.call_ref)
            return ToolResult("依据已确认。", response_context_json='{"frozen":true}')

    body = "资料记载项目预算为6200万元，计划分两期实施。"
    model = Model(lambda request: turn(call("prepare", "read"), answer=body)
                  if not any(message.role is MessageRole.ASSISTANT for message in request.messages)
                  else turn(answer="以上就是完整概述。"))
    journal, tools = InterruptedJournal(snapshot()), PreparingTools()
    if interrupt_after is not None:
        with pytest.raises(asyncio.CancelledError):
            await engine(journal, model, tools).run()
    result = await engine(journal, model, tools).run()
    root = result.job(result.root_ref)
    assert root.status is JobStatus.COMPLETED
    assert json.loads(root.outcome_json or "{}")["answer"] == body
    assert result.model_calls == len(model.requests) == 1
    assert tools.calls == ["prepare"] and result.tool_calls == 1
    assert root.messages[-2].content_text == body


async def test_invalid_prepared_body_returns_feedback_before_adopting_a_complete_replacement() -> None:
    """准备成功不能绕过正文校验；失败候选不交付，修正仍沿原预算重新准备。"""
    finalized: list[str] = []

    class PreparingTools(Tools):
        async def execute(self, job: RuntimeJob, request: ToolCall) -> ToolResult:
            self.calls.append(request.call_ref)
            return ToolResult("依据已确认。", response_context_json='{"frozen":true}')

        async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
            finalized.append(message.content_text)
            if message.content_text == "未经核对的正文。":
                return ToolResult("正文未交付，请核对并完整重写。")
            return await super().finalize(job, message)

    def produce(request: ModelRequest) -> ModelTurn:
        if not any(message.role is MessageRole.ASSISTANT for message in request.messages):
            return turn(call("first", "read"), answer="未经核对的正文。")
        exchange, feedback = request.messages[-2:]
        assert feedback.role is MessageRole.TOOL and feedback.tool_ref == "answer_feedback"
        assert exchange.tool_calls[0].call_ref == feedback.tool_call_ref
        assert feedback.content_text == "正文未交付，请核对并完整重写。"
        assert request.tools
        return turn(call("corrected", "read"), answer="核对后的完整正文。")

    journal, tools, model = Journal(snapshot()), PreparingTools(), Model(produce)
    result = await engine(journal, model, tools).run()
    root = result.job(result.root_ref)
    assert root.status is JobStatus.COMPLETED
    assert json.loads(root.outcome_json or "{}")["answer"] == "核对后的完整正文。"
    assert finalized == ["未经核对的正文。", "核对后的完整正文。"]
    assert tools.calls == ["first", "corrected"] and result.model_calls == len(model.requests) == 2
    assert [event.kind for event in journal.events].count("answer_feedback") == 1


@pytest.mark.parametrize("restart", (False, True))
@pytest.mark.parametrize("prepared", (False, True))
async def test_truncated_body_still_requires_another_complete_turn(restart: bool, prepared: bool) -> None:
    """截断只重写完整回答，正常与恢复路径均保留已有声明，不交付半答或仅续写尾部。"""
    class InterruptedJournal(Journal):
        interrupted = False

        async def save(self, value: RuntimeSnapshot, event: RuntimeEvent) -> None:
            await super().save(value, event)
            if restart and event.kind == "model_completed" and not self.interrupted:
                self.interrupted = True
                raise asyncio.CancelledError

    finalized: list[str] = []

    class RecordingTools(Tools):
        async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
            finalized.append(message.content_text)
            return await super().finalize(job, message)

    initial = snapshot()
    declaration = '{"frozen":true}' if prepared else None
    initial = replace(initial, jobs=(replace(initial.jobs[0], response_context_json=declaration),))
    journal = InterruptedJournal(replace(initial, limits=RuntimeLimits(model_calls=2)))

    def produce(request: ModelRequest) -> ModelTurn:
        if not any(message.role is MessageRole.ASSISTANT for message in request.messages):
            return replace(turn(answer="尚未生成完整的片段。"), finish_reason="length_limit")
        assert request.messages[-1].role is MessageRole.TOOL and request.messages[-1].tool_ref == "model_incomplete"
        assert request.messages[-1].tool_call_ref == request.messages[-2].tool_calls[0].call_ref
        assert "按当前正文生成上下文" in request.messages[-1].content_text
        assert "不要续写或引用刚才被截断的片段" in request.messages[-1].content_text
        assert bool(request.tools) is not prepared
        return turn(answer="补全后的完整正文。")

    model = Model(produce)
    tools = RecordingTools()
    if restart:
        with pytest.raises(asyncio.CancelledError):
            await engine(journal, model, tools).run()
    result = await engine(journal, model, tools).run()
    assert result.job(result.root_ref).status is JobStatus.COMPLETED
    assert result.job(result.root_ref).response_context_json == declaration
    assert finalized == ["补全后的完整正文。"]
    assert result.model_calls == len(model.requests) == 2


async def test_truncated_tool_batch_is_not_adopted_or_dispatched_after_recovery() -> None:
    """截断批次不能进入执行快照；已派发模型沿原账本暂停，恢复不得补派工具或重发模型。"""
    initial = replace(snapshot(), limits=RuntimeLimits(model_calls=1))
    journal, tools = Journal(initial), Tools()
    model = Model(lambda request: replace(turn(call("one", "read"), call("two", "read")),
                                          finish_reason="length_limit"))

    with pytest.raises(ModelUnavailable, match="model_result_unknown"):
        await engine(journal, model, tools).run()
    current = journal.value.job(initial.root_ref)
    assert current.model_inflight and not current.calls
    assert current.messages == initial.jobs[0].messages
    assert [event.kind for event in journal.events] == ["model_started", "model_failed"]
    assert json.loads(journal.events[-1].payload_json) == {"dispatched": True, "reason": "model_result_unknown"}
    assert tools.calls == [] and journal.value.tool_calls == 0
    assert journal.value.model_calls == len(model.requests) == 1

    result = await engine(journal, model, tools).run()
    assert result.job(initial.root_ref).status is JobStatus.BLOCKED
    assert result.job(initial.root_ref).reason == "model_result_unknown"
    assert tools.calls == [] and result.tool_calls == 0
    assert result.model_calls == len(model.requests) == 1


async def test_unknown_non_idempotent_call_is_blocked() -> None:
    """结果不明的外呼没有幂等或查询承诺时不能自动重试。"""
    journal = Journal(snapshot())
    model = Model(lambda request: turn(call("external", "read")))
    with pytest.raises(asyncio.CancelledError):
        await engine(journal, model, Tools(interrupt="external", safe=False)).run()
    resumed = Tools(safe=False)
    result = await engine(journal, model, resumed).run()
    assert resumed.calls == [] and len(model.requests) == 1
    assert result.job("task_test").reason == "tool_result_unknown"


async def test_unavailable_tool_is_not_dispatched_even_if_model_returns_it() -> None:
    """模型忽略能力目录时核心仍拒绝派发，完整调用及反馈保留原身份。"""
    journal, tools = Journal(snapshot()), Tools()
    model = Model(lambda request: turn(call("forbidden", "write"))
                  if not any(message.role is MessageRole.ASSISTANT for message in request.messages)
                  else turn(answer="完成"))
    result = await engine(journal, model, tools).run()
    assert tools.calls == [] and result.tool_calls == 1
    reply, = (message for message in model.requests[-1].messages if message.role is MessageRole.TOOL)
    assert reply.tool_call_ref == "forbidden" and reply.content_text == tools.unavailable_result.content_text


async def test_child_cannot_execute_root_only_tool() -> None:
    """独立子任务的能力上限在服务端执行，不能由伪造工具名绕过。"""
    journal = Journal(snapshot())

    class ScopedTools(Tools):
        def definitions(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
            base = super().definitions(job)
            return base if job.parent_ref else (*base, replace(base[0], tool_ref="root.only",
                                                               description="仅根任务可用"))

    def produce(request: ModelRequest) -> ModelTurn:
        replies = [message for message in request.messages if message.role is MessageRole.TOOL]
        if request.trace_id.startswith("child_"):
            return turn(call("forged", "root.only")) if not replies else turn(answer="子任务结束")
        if not replies:
            return turn(call("create", "agent.delegate", {"goal": "读取", "role": "reader"}))
        if len(replies) == 1:
            return turn(call("wait", "agent.wait", {"job_ref": json.loads(replies[0].content_text)["job_ref"]}))
        return turn(answer="根任务结束")

    tools = ScopedTools()
    result = await engine(journal, Model(produce), tools).run()
    child, = (job for job in result.jobs if job.parent_ref is not None)
    assert tools.calls == [] and child.status is JobStatus.COMPLETED
    tool_reply = next(message.content_text for message in child.messages if message.role is MessageRole.TOOL)
    assert tool_reply == tools.unavailable_result.content_text


async def test_delegate_returns_reference_and_child_runs_independently() -> None:
    """委派落库后中断仍复用原子任务与父引用，不重发已耗尽的委派额度。"""
    class InterruptedJournal(Journal):
        async def save(self, value: RuntimeSnapshot, event: RuntimeEvent) -> None:
            await super().save(value, event)
            if event.kind == "job_created":
                raise asyncio.CancelledError

    journal = InterruptedJournal(replace(snapshot(), limits=RuntimeLimits(delegations=1)))
    def produce(request: ModelRequest) -> ModelTurn:
        if request.trace_id.startswith("child_"):
            assert next(message.content_text for message in request.messages
                        if message.role is MessageRole.USER) == "核对第二份资料"
            return turn(answer="第二份资料核对完成")
        replies = [item for item in request.messages if item.role is MessageRole.TOOL]
        if not replies:
            assert {tool.tool_ref for tool in request.tools}.isdisjoint({"agent.read", "agent.wait"})
            return turn(call("delegate", "agent.delegate", {"goal": "核对第二份资料", "role": "verifier"}))
        if len(replies) == 1:
            assert {"agent.read", "agent.wait"} <= {tool.tool_ref for tool in request.tools}
            reference = json.loads(replies[0].content_text)["job_ref"]
            return turn(call("wait", "agent.wait", {"job_ref": reference}))
        assert "第二份资料核对完成" in replies[-1].content_text
        return turn(answer="综合完成")
    model = Model(produce)
    with pytest.raises(asyncio.CancelledError):
        await engine(journal, model, Tools()).run()
    before = next(job for job in journal.value.jobs if job.parent_ref is not None)
    result = await engine(journal, model, Tools()).run()
    child = next(job for job in result.jobs if job.parent_ref is not None)
    assert child.job_ref == before.job_ref and len(result.jobs) == 2
    assert child.created_by_call_ref == before.created_by_call_ref
    assert child.status is JobStatus.COMPLETED and child.role == "verifier"
    assert child.messages[0].content_text != result.job(result.root_ref).messages[0].content_text
    assert result.delegations == 1 and result.tool_calls == 3 and result.model_calls == 4


async def test_agent_wait_can_finish_after_twenty_logical_seconds_without_parent_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成员用受控逻辑时钟耗时较久时，agent.wait 沿原截止等待并交回一次结果。"""
    class LogicalClock:
        now = 1000.0

        def __call__(self) -> float:
            return self.now

    clock = LogicalClock()
    base = snapshot()
    deadline = clock.now + 600
    initial = replace(base, deadline_unix=deadline)
    journal = Journal(initial)
    child_started, release_child = asyncio.Event(), asyncio.Event()
    wait_statuses: list[str] = []
    parent_tool_batches: list[tuple[str, ...]] = []

    def produce(request: ModelRequest) -> ModelTurn:
        replies = [message for message in request.messages if message.role is MessageRole.TOOL]
        delegated = next((item for item in replies if item.tool_ref == "agent.delegate"), None)
        waited = next((item for item in replies if item.tool_ref == "agent.wait"), None)
        if delegated is None:
            return turn(call("delegate", "agent.delegate", {"goal": "核对资料", "role": "verifier"}))
        if waited is None:
            reference = json.loads(delegated.content_text)["job_ref"]
            return turn(call("wait", "agent.wait", {"job_ref": reference}))
        wait_statuses.append(json.loads(waited.content_text)["status"])
        return turn(answer="已收集子任务结果")

    class DelayedModel(Model):
        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            self.requests.append(request)
            if request.trace_id != initial.root_ref:
                child_started.set()
                await release_child.wait()
                return turn(answer="独立核对完成")
            replies = [message for message in request.messages if message.role is MessageRole.TOOL]
            if any(message.tool_ref == "agent.delegate" for message in replies) and not any(
                message.tool_ref == "agent.wait" for message in replies
            ):
                await child_started.wait()
            response = produce(request)
            parent_tool_batches.append(tuple(call.tool_ref for call in response.message.tool_calls))
            return response

    async def logical_wait_for(awaitable: asyncio.Future[object], *, timeout: float | None) -> object:
        await child_started.wait()
        logical_duration = 25.0
        assert timeout is not None
        if timeout < logical_duration:
            clock.now += timeout
            awaitable.cancel()
            raise TimeoutError
        clock.now += logical_duration
        release_child.set()
        return await awaitable

    monkeypatch.setattr(engine_module, "wait_for", logical_wait_for)
    model = DelayedModel(produce)
    runtime = RuntimeEngine(initial, model=model, journal=journal, tools=Tools(),
                            authorization=Authorization(), clock=clock)
    result = await runtime.run()

    child, = (job for job in result.jobs if job.parent_ref is not None)
    assert result.job(result.root_ref).status is JobStatus.COMPLETED
    assert child.status is JobStatus.COMPLETED
    assert wait_statuses == ["completed"]
    assert sum(batch.count("agent.wait") for batch in parent_tool_batches) == 1
    assert len(parent_tool_batches) == 3
    assert result.model_calls == len(model.requests) == 4
    assert result.tool_calls == 2 and result.delegations == 1
    assert clock.now == 1025.0 and runtime.snapshot.deadline_unix == deadline
    assert runtime._remaining() == 575.0


async def test_agent_read_is_immediate_and_cancelled_wait_keeps_the_shared_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """read 立即返回 running；取消 wait 不取消成员，也不会重置根截止。"""
    class LogicalClock:
        now = 1000.0

        def __call__(self) -> float:
            return self.now

    clock = LogicalClock()
    base = snapshot()
    deadline = clock.now + 600
    child = RuntimeJob(
        "child_wait_test", "独立成员", (ModelMessage(role=MessageRole.USER, content_text="独立成员"),),
        parent_ref=base.root_ref, created_by_call_ref="delegate", depth=1,
    )
    initial = replace(base, deadline_unix=deadline, jobs=(*base.jobs, child), delegations=1)
    journal = Journal(initial)
    release_child, first_wait_started, never = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def child_worker() -> None:
        await release_child.wait()

    worker = asyncio.create_task(child_worker())
    runtime = RuntimeEngine(initial, model=Model(lambda request: turn()), journal=journal,
                            tools=Tools(), authorization=Authorization(), clock=clock)
    runtime._workers[child.job_ref] = worker
    wait_timeouts: list[float] = []

    async def logical_wait_for(awaitable: asyncio.Future[object], *, timeout: float | None) -> object:
        assert timeout is not None
        wait_timeouts.append(timeout)
        if len(wait_timeouts) == 1:
            clock.now += 30.0
            first_wait_started.set()
            try:
                await never.wait()
            except asyncio.CancelledError:
                awaitable.cancel()
                raise
        clock.now += timeout
        awaitable.cancel()
        raise TimeoutError

    monkeypatch.setattr(engine_module, "wait_for", logical_wait_for)
    parent = initial.job(initial.root_ref)
    requests = tuple(call(reference, tool_ref, {"job_ref": child.job_ref}) for reference, tool_ref in (
        ("read", "agent.read"), ("wait_one", "agent.wait"), ("wait_two", "agent.wait")))
    def reading(request: ToolCall) -> RuntimeJob:
        record = CallRecord(request, operation_id="execute", retry_safe=True, attempts=1,
                            execution_ref="execution_" + request.call_ref)
        return replace(parent, messages=(*parent.messages, turn(request).message), calls=(record,))

    read_result = await runtime._read_child(reading(requests[0]), requests[0])
    assert json.loads(read_result.content_text)["status"] == "running"
    assert json.loads(read_result.content_text)["call_attempt_ref"] == "execution_read_1"
    assert wait_timeouts == [] and not worker.done()

    first_wait = asyncio.create_task(
        runtime._read_child(reading(requests[1]), requests[1])
    )
    await first_wait_started.wait()
    first_wait.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_wait
    remaining_after_cancel = runtime._remaining()
    assert remaining_after_cancel < 600.0 and runtime.snapshot.deadline_unix == deadline
    assert not worker.done()

    timed_out_result = await runtime._read_child(
        reading(requests[2]), requests[2]
    )
    assert json.loads(timed_out_result.content_text)["status"] == "running"
    assert len(wait_timeouts) == 2 and wait_timeouts[1] < wait_timeouts[0]
    assert clock.now == deadline and runtime.snapshot.deadline_unix == deadline
    with pytest.raises(RuntimeBudgetExhausted):
        runtime._remaining()
    assert not worker.done()

    release_child.set()
    await worker


@pytest.mark.parametrize("failure_type", (RuntimeError, asyncio.CancelledError))
async def test_restored_child_scheduling_failure_reclaims_owned_workers(
    monkeypatch: pytest.MonkeyPatch, failure_type: type[BaseException],
) -> None:
    """后续恢复调度失败仍回收已创建成员，并关闭未交付协程，原异常不被清理替换。"""
    base = snapshot()
    children = tuple(RuntimeJob(
        f"child_{index}", "独立成员", (ModelMessage(role=MessageRole.USER, content_text="独立成员"),),
        parent_ref=base.root_ref, created_by_call_ref=f"create_{index}", depth=1,
    ) for index in range(2))
    journal = Journal(replace(base, jobs=(*base.jobs, *children), delegations=2))
    model = Model(lambda request: turn(answer="完成"))
    runtime = engine(journal, model, Tools())
    scheduled: list[asyncio.Task[None]] = []
    operations: list[CoroutineType[Any, Any, None]] = []
    original_create_task = asyncio.create_task
    failure = failure_type("synthetic_child_schedule_failure")

    def fail_second(operation: "CoroutineType[Any, Any, None]", *, name: str) -> asyncio.Task[None]:
        """让真实的根执行器启动，只在第二个子成员入队时报错。"""
        if name == "agent-" + base.root_ref:
            return original_create_task(operation, name=name)
        operations.append(operation)
        if len(operations) == 2:
            raise failure
        task = original_create_task(operation, name=name)
        scheduled.append(task)
        return task

    try:
        with monkeypatch.context() as scheduling:
            scheduling.setattr(asyncio, "create_task", fail_second)
            with pytest.raises(failure_type) as caught:
                await runtime.run()
        assert caught.value is failure
        assert len(scheduled) == 1 and scheduled[0].cancelled()
        assert len(operations) == 2 and all(operation.cr_frame is None for operation in operations)
        assert journal.events == [] and model.requests == []
    finally:
        for worker in scheduled:
            worker.cancel()
        await asyncio.gather(*scheduled, return_exceptions=True)
        for operation in operations:
            operation.close()


async def test_parent_exit_cancels_independent_children() -> None:
    """根答案采用时将尚在执行的子任务一并取消，避免迟到结果继续写入。"""
    journal = Journal(snapshot())
    model = Model(lambda request: turn(call("delegate", "agent.delegate", {"goal": "读取", "role": "reader"}))
                  if request.trace_id == "task_test"
                  and not any(message.role is MessageRole.ASSISTANT for message in request.messages)
                  else turn(answer="完成"))
    result = await engine(journal, model, Tools()).run()
    assert result.job(result.root_ref).status is JobStatus.COMPLETED
    assert all(job.status is not JobStatus.RUNNING for job in result.jobs)


@pytest.mark.parametrize("status", (JobStatus.COMPLETED, JobStatus.WAITING_INPUT, JobStatus.FAILED, JobStatus.BLOCKED))
async def test_intermediate_parent_exit_cancels_grandchild_and_rejects_late_result(status: JobStatus) -> None:
    """任意子任务终止都关闭其后代；外呼抑制取消后返回也不能重新写入模型结果。"""
    grandchild_started, parent_closed, late_result = asyncio.Event(), asyncio.Event(), asyncio.Event()
    base = snapshot()
    child = RuntimeJob("child_A", "子目标", (ModelMessage(role=MessageRole.USER, content_text="子目标"),),
                       parent_ref=base.root_ref, created_by_call_ref="create_A", depth=1)
    grandchild = RuntimeJob("child_G", "孙目标", (ModelMessage(role=MessageRole.USER, content_text="孙目标"),),
                            parent_ref=child.job_ref, created_by_call_ref="create_G", depth=2)

    class ObservedJournal(Journal):
        async def save(self, value: RuntimeSnapshot, event: RuntimeEvent) -> None:
            await super().save(value, event)
            if event.job_ref == child.job_ref and event.kind in {"job_finished", "job_failed", "job_blocked"}:
                parent_closed.set()

    class IndependentModel(Model):
        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            if request.trace_id == grandchild.job_ref:
                grandchild_started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    late_result.set()
                    return turn(answer="取消后到达的孙任务结果")
            if request.trace_id == child.job_ref:
                await grandchild_started.wait()
                if status is JobStatus.FAILED:
                    raise RuntimeError("controlled_child_failure")
                return turn(answer="子结果")
            await parent_closed.wait()
            await late_result.wait()
            return turn(answer="根完成")

    class ChildTools(Tools):
        async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
            if job.job_ref == child.job_ref and status is JobStatus.BLOCKED:
                return ToolResult("受阻", outcome=JobStatus.BLOCKED, outcome_json="{}", reason="runtime_blocked")
            if job.job_ref == child.job_ref and status is JobStatus.WAITING_INPUT:
                return ToolResult("需要补充", outcome=JobStatus.WAITING_INPUT, outcome_json='{"question":"补充？"}')
            return await super().finalize(job, message)

    journal = ObservedJournal(RuntimeSnapshot(base.root_ref, base.deadline_unix, base.limits,
                                             (*base.jobs, child, grandchild), delegations=2))
    runtime = RuntimeEngine(journal.value, model=IndependentModel(lambda request: turn()), journal=journal,
                            tools=ChildTools(safe=False), authorization=Authorization())
    result = await runtime.run()
    assert result.job(child.job_ref).status is status
    assert result.job(grandchild.job_ref).status is JobStatus.CANCELLED
    assert result.job(grandchild.job_ref).outcome_json is None
    assert not any(event.job_ref == grandchild.job_ref and event.kind == "model_completed" for event in journal.events)


async def test_unknown_child_tool_blocks_before_starting_grandchild() -> None:
    """恢复时先判断父成员是否可继续，结果未知的非幂等操作不得带起孙任务。"""
    base = snapshot()
    pending = call("unknown_call", "read")
    child = RuntimeJob("child_A", "子目标", (
        ModelMessage(role=MessageRole.USER, content_text="子目标"), turn(pending).message,
    ), parent_ref=base.root_ref, created_by_call_ref="create_A", depth=1, initial_message_count=1,
        calls=(CallRecord(pending, operation_id="execute", attempts=1, execution_ref="execution_unknown"),))
    grandchild = RuntimeJob("child_G", "孙目标", (ModelMessage(role=MessageRole.USER, content_text="孙目标"),),
                            parent_ref=child.job_ref, created_by_call_ref="create_G", depth=2)
    journal = Journal(replace(base, jobs=(*base.jobs, child, grandchild), delegations=2, tool_calls=1))
    tools = Tools(safe=False)
    model = Model(lambda request: turn(answer="完成") if any(m.role is MessageRole.TOOL for m in request.messages)
                  else turn(call("wait", "agent.wait", {"job_ref": child.job_ref})))
    result = await engine(journal, model, tools).run()
    assert result.job(child.job_ref).status is JobStatus.BLOCKED
    assert result.job(child.job_ref).reason == "tool_result_unknown"
    assert result.job(grandchild.job_ref).status is JobStatus.CANCELLED
    assert not tools.calls and [req.trace_id for req in model.requests] == [base.root_ref, base.root_ref]
