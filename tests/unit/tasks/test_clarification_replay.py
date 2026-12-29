"""重放补答后重复追问、追问误完成的三轮记录，验证纠正、恢复和正常澄清边界。"""

import asyncio
import json
from dataclasses import asdict, replace
from datetime import timedelta
from typing import Literal, TypedDict
from unittest.mock import AsyncMock, Mock

import pytest

from agent_contracts.foundation.document_media import DocumentPassage
from agent_contracts.plugins.models import PluginResult
from agent_contracts.plugins.source_result import SOURCE_RESULT_CONTRACT, SOURCE_RESULT_SCHEMA
from agent_contracts.runtime.native_model import (
    MessageRole,
    ModelMessage,
    ModelRequest,
    ModelTurn,
    StructuredModelRequest,
)
from agent_contracts.tasks.models import (
    DisplayArtifact,
    ReadingCoverage,
    ResultPayload,
    TaskAnswer,
    TaskAskUser,
    TaskFinish,
    TaskObservation,
    TaskQuestionOption,
    TaskUserInput,
)
from agent_contracts.tasks.outputs import markdown_output
from agent_runtime.state import CallRecord, JobStatus, RuntimeJob
from app.application.plugins.task_bridge import PluginTaskTool
from app.application.tasks.attachment_tool import AttachmentReading, AttachmentTool
from app.application.tasks.clarification import replayed_question
from app.application.tasks.materials import AttachmentSelection
from app.application.tasks.models import TaskRun, TaskState, TaskStep
from app.application.tasks.observation_paging import page_observation
from app.application.tasks.observation_progress import observation_progress_key
from app.application.tasks.observation_projection import serialize_model_observation
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.runtime_journal import ApplicationRuntimeJournal
from app.application.tasks.runtime_tools import ApplicationRuntimeTools
from app.application.tasks.service import TaskService
from app.schemas.attachments import AttachmentData
from tests.plugin_test_support import Runtime, configuration
from tests.unit.tasks.support import (
    CITATION,
    OWNER,
    AnswerBody,
    MemoryStore,
    ScriptModel,
    Tool,
    native_assistant_turn,
    native_tool_turn,
    setup_run,
    task_answer_turns,
    task_ask_user_turn,
)

# 保留故障三轮中的业务文字与模型输出；身份改用测试引用，不复制账户、Trace 或私有运行快照。
_GOAL = "按此进行长篇内容撰写。先撰写5万字"
_QUESTION = (
    "你希望我按《感官残响》设定直接开始撰写约5万字的长篇正文。请确认："
    "1）是否采用我上一轮提出的主角、核心设定和冲突；2）主角性别与姓名是否有指定；"
    "3）希望偏文学性、悬疑感还是商业类型节奏；4）是否先给前5万字，还是先给章节大纲再逐章写。"
)
_REPLY = "1、采用；2、不指定；3、不限制；4、直接给出"
_CORRECTION = "已采用设定，由我确定人物与节奏。五万字需分段交付，以下开始正文第一部分。\n第一章：雨夜的忆晶。"


def test_new_question_after_two_selected_replies_must_wait_instead_of_completing() -> None:
    """重放文稿分类场景：新追问裸文本不能完成，纠正后问题与选项仍可继续作答。"""
    async def scenario() -> None:
        questions = (
            TaskAskUser(question="想写哪种文稿？", options=(TaskQuestionOption(option_id="other", label="其他类型"),)),
            TaskAskUser(question="具体是哪类？",
                        options=(TaskQuestionOption(option_id="brand", label="品牌/营销/演讲"),)),
            TaskAskUser(question="品牌方向下想写哪种？",
                        options=(TaskQuestionOption(option_id="story", label="品牌故事"),)),
        )
        model = ScriptModel(task_ask_user_turn(questions[0]), task_ask_user_turn(questions[1]),
            native_assistant_turn("好的，品牌/营销/演讲方向下，常见的长篇文稿包括以下几类，你想写哪种？"),
            task_ask_user_turn(questions[2]), task_answer_turns(TaskFinish(answer="品牌故事正文。")))
        runner, store, authorization, clock, run = await setup_run(model)
        waiting = await runner.run(run)
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            for index, option in enumerate(("other", "brand", "story"), start=1):
                assert waiting.state is TaskState.WAITING_INPUT and waiting.question == questions[index - 1].question
                assert waiting.question_options == questions[index - 1].options
                assert waiting.question_step_ref is not None
                await service.answer_input(OWNER, run.task_ref, expected_revision=waiting.revision,
                    round_number=index, question_step_ref=waiting.question_step_ref, selected_option_id=option,
                    answer="面向新员工" if index == 3 else "", request_key=f"reply_{index}")
                waiting = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
            assert waiting.state is TaskState.COMPLETED and waiting.round.number == 4
            assert len(waiting.user_inputs) == 3
            assert waiting.user_inputs[-1].answer == "品牌故事\n\n补充说明：面向新员工"
            exchanges = [json.loads(message.content_text) for message in model.requests[-1].messages
                         if message.role is MessageRole.TOOL and message.tool_ref == "task.ask_user"]
            assert [item["selected_option_id"] for item in exchanges] == ["other", "brand", "story"]
            assert exchanges[-1]["answer"] == waiting.user_inputs[-1].answer
            assert any(item["issues"][0]["code"] == "prepare_required"
                       for item in _rejections(store, run.task_ref))
        finally:
            await service.aclose()
    asyncio.run(scenario())


class _Issue(TypedDict):
    """本组断言消费的重复问题定位字段。"""

    field: str
    code: str
    question_step_ref: str


class _Rejection(TypedDict):
    """本组断言消费的持久拒绝计数与定位。"""

    consecutive_count: int
    issues: list[_Issue]


def _seed_answered(store: MemoryStore, run: TaskRun, count: int = 1) -> TaskRun:
    """装配已保存的补答与下一轮；历史问题直接来自任务输入。"""
    journal = store.journal.setdefault(run.task_ref, [])
    for number in range(1, count + 1):
        journal.append(TaskStep(task_ref=run.task_ref, round_number=number, sequence=len(journal) + 1,
            step_ref=f"question_{number}", kind="validation", state="completed", created_at=run.created_at,
            updated_at=run.updated_at, input_json="{}",
            result_json=json.dumps(asdict(TaskAskUser(question=_QUESTION)))))
    return store._save_run(run.model_copy(update={
        "goal": _GOAL, "round": run.round.model_copy(update={"number": count + 1}),
        "user_inputs": tuple(TaskUserInput(round_number=index, question_step_ref=f"question_{index}",
            question=_QUESTION, answer=_REPLY) for index in range(1, count + 1)),
    }))


def _rejections(store: MemoryStore, task_ref: str) -> list[_Rejection]:
    """只读取持久拒绝收据，避免把模型文字误当校验结论。"""
    records = [json.loads(step.result_json) for step in store.journal[task_ref]
               if step.kind != "model" and step.result_json is not None]
    return [record["data"]["output_rejection"] for record in records
            if record.get("status") == "rejected" and isinstance(record.get("data", {}).get("output_rejection"), dict)]


def test_recorded_three_turns_correct_in_original_answered_round() -> None:
    """原首问、重复 ask_user、重复正文依次到达时，只受理一次补答并在原轮纠正。"""
    async def scenario() -> None:
        model = ScriptModel(task_ask_user_turn(TaskAskUser(question=_QUESTION)),
            task_ask_user_turn(TaskAskUser(question=_QUESTION)), native_assistant_turn(_QUESTION),
            task_answer_turns(TaskFinish(answer=_CORRECTION)))
        runner, store, authorization, clock, run = await setup_run(model)
        store._save_run(run.model_copy(update={"goal": _GOAL}))
        waiting = await runner.run(run)
        assert waiting.state is TaskState.WAITING_INPUT and waiting.question_step_ref is not None
        first_round = store.rounds[(run.task_ref, 1)]
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            await service.answer_input(OWNER, run.task_ref, expected_revision=waiting.revision,
                round_number=1, question_step_ref=waiting.question_step_ref, answer=_REPLY, request_key="reply_once")
            result = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
        finally:
            await service.aclose()
        assert result.state is TaskState.COMPLETED and result.round.number == 2
        assert result.result is not None and result.result.text == _CORRECTION
        assert result.question is None and result.question_step_ref is None
        assert len(store.runs) == len(result.user_inputs) == len(store.input_receipts) == 1
        assert store.rounds[(run.task_ref, 1)] == first_round
        assert len(model.requests) == 5
        assert model.requests[1].messages[-1].role is MessageRole.TOOL
        assert json.loads(model.requests[1].messages[-1].content_text)["answer"] == _REPLY
        rejections = _rejections(store, run.task_ref)
        assert [item["consecutive_count"] for item in rejections] == [1, 2]
        assert [item["issues"][0]["field"] for item in rejections] == ["question", "answer"]
        assert all(item["issues"][0]["question_step_ref"] == waiting.question_step_ref for item in rejections)
    asyncio.run(scenario())


def test_third_round_withholds_unprepared_question_and_preserves_structured_answers() -> None:
    """前两轮补答保持不变；第三轮重复问题正文不发布，纠正提示留在当前模型上下文。"""
    async def scenario() -> None:
        def correct(request: ModelRequest) -> tuple[ModelTurn, AnswerBody]:
            """核对纠正发生前的任务和草稿状态，不只检查最终文本。"""
            current = store.runs[run.task_ref]
            assert current.state is TaskState.RUNNING and current.result is None and current.question is None
            page = store.stream.read(run.task_ref, current.round.number, None)
            assert not any(event.event_type == "answer.delta" for event in page.events)
            feedback = json.loads(request.messages[-1].content_text)
            assert feedback["issues"][0]["question_step_ref"] == "question_2"
            assert [json.loads(message.content_text)["answer"] for message in request.messages
                    if message.role is MessageRole.TOOL and message.tool_ref == "task.ask_user"] == [_REPLY, _REPLY]
            return task_answer_turns(TaskFinish(answer=_CORRECTION))

        model = ScriptModel(native_assistant_turn(_QUESTION), correct)
        runner, store, _, _, run = await setup_run(model)
        answered = _seed_answered(store, run, 2)
        result = await runner.run(answered)
        assert result.state is TaskState.COMPLETED and result.round.number == 3
        assert result.result is not None and result.result.text == _CORRECTION
        assert result.user_inputs == answered.user_inputs
        assert len(model.requests) == 3
    asyncio.run(scenario())


@pytest.mark.parametrize("outputs", ["question", "answer", "alternating"])
def test_repeated_question_cannot_escape_pause_by_switching_output_channels(outputs: str) -> None:
    """同一已答问题跨工具、正文与空白变体累计失败，三次后暂停而非完成或再问用户。"""
    async def scenario() -> None:
        turns = [task_ask_user_turn(TaskAskUser(question="\n" + _QUESTION + " \n"))
                 if outputs == "question" or (outputs == "alternating" and index % 2 == 0)
                 else native_assistant_turn(_QUESTION) for index in range(3)]
        model = ScriptModel(*turns)
        runner, store, _, _, run = await setup_run(model)
        answered = _seed_answered(store, run)
        result = await runner.run(answered)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.question is None and result.result is None and result.question_step_ref is None
        assert result.user_inputs == answered.user_inputs and result.round.number == 2
        assert len(model.requests) == 3
        assert [item["consecutive_count"] for item in _rejections(store, run.task_ref)] == [1, 2, 3]
    asyncio.run(scenario())


@pytest.mark.parametrize("goal", [
    "请核查项目资料。", "请核查设备交接单原件。", "核查主体为北岸实验室。请核查设备交接单原件。",
])
def test_example_alone_can_be_followed_by_confirmation_of_the_actual_value(goal: str) -> None:
    """用户只给了示例时，可继续询问实际选择；示例中的名称不成为已确认的答案。"""
    async def scenario() -> None:
        model = ScriptModel(task_ask_user_turn(TaskAskUser(question="请确认本次核查对象。")),
                            task_ask_user_turn(TaskAskUser(question="本轮实际选用哪个对象？")))
        runner, store, auth, clock, _ = await setup_run(model)
        service = TaskService(store, runner, auth, clock=clock)
        try:
            run = await service.submit(OWNER, request_key="example-request", goal=goal, metadata={})
            first = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
            assert first.question_step_ref
            await service.answer_input(OWNER, run.task_ref, expected_revision=first.revision,
                round_number=1, question_step_ref=first.question_step_ref, answer="示例：核查对象为甲公司。",
                request_key="example-only")
            second = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
            assert second.reason == "user_input" and second.round.number == 2
            assert second.question == "本轮实际选用哪个对象？" and len(model.requests) == 2
        finally:
            await service.aclose()
    asyncio.run(scenario())


def test_new_clarification_and_answer_quoting_old_question_remain_valid() -> None:
    """新缺口可以正常等待补答；最终正文可引用旧问题并给出实质回应。"""
    async def scenario() -> None:
        question = "已采用你确认的设定。交付格式影响排版，请选择纯文本或 Markdown。"
        answer = _QUESTION + "\n上述四项已经确认，采用 Markdown 分段交付。\n" + _CORRECTION
        model = ScriptModel(task_ask_user_turn(TaskAskUser(question=question)),
                            task_answer_turns(TaskFinish(answer=answer)))
        runner, store, authorization, clock, run = await setup_run(model)
        run = _seed_answered(store, run)
        waiting = await runner.run(run)
        assert waiting.reason == "user_input" and waiting.question == question and waiting.question_step_ref is not None
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            await service.answer_input(OWNER, run.task_ref, expected_revision=waiting.revision,
                round_number=2, question_step_ref=waiting.question_step_ref, answer="Markdown", request_key="format")
            result = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
        finally:
            await service.aclose()
        assert result.state is TaskState.COMPLETED and result.round.number == 3
        assert result.result is not None and result.result.text == answer
        assert len(result.user_inputs) == 2 and not _rejections(store, run.task_ref)
    asyncio.run(scenario())


def test_child_clarification_does_not_inherit_root_answered_questions() -> None:
    """子任务没有收到根补答，不能用根问题的匹配结果拒绝其独立澄清。"""
    async def scenario() -> None:
        runner, store, authorization, clock, run = await setup_run(ScriptModel())
        answered = _seed_answered(store, run)
        journal = ApplicationRuntimeJournal(store, answered, (), clock, catalog=runner.tools.catalog)
        tools = ApplicationRuntimeTools(journal, runner.tools, authorization, None)
        child = RuntimeJob("child_test", "核对所需信息",
            (ModelMessage(role=MessageRole.USER, content_text="核对所需信息"),),
            parent_ref=run.task_ref, created_by_call_ref="delegate_test", depth=1)
        call = native_tool_turn(("task.ask_user", {"question": _QUESTION})).message.tool_calls[0]
        child = replace(child, messages=(*child.messages, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,))),
                        calls=(CallRecord(call),))
        result = await tools.execute(child, call)
        assert result.outcome is JobStatus.WAITING_INPUT
        assert result.outcome_json is not None and json.loads(result.outcome_json)["question"] == _QUESTION
    asyncio.run(scenario())


def test_delegation_receipt_cannot_reopen_an_answered_question() -> None:
    """仅创建子任务不等于根任务取得新事实，第三次原问题仍沿已持久拒绝序列暂停。"""
    async def scenario() -> None:
        root_calls = 0

        def respond(request: ModelRequest) -> ModelTurn:
            """子任务正文没有经过父任务 read/wait 采用，不能解除原问题的回放保护。"""
            nonlocal root_calls
            if request.trace_id.startswith("child_"):
                return native_assistant_turn("没有取得新的业务资料。")
            root_calls += 1
            if root_calls == 3:
                return native_tool_turn(("agent.delegate", {"goal": "核对资料", "role": "reader"}))
            return task_ask_user_turn(TaskAskUser(question=_QUESTION))

        runner, store, _, _, run = await setup_run(ScriptModel(*(respond for _ in range(5))))
        run = _seed_answered(store, run)
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.question is None and result.result is None and root_calls == 4
        assert [item["consecutive_count"] for item in _rejections(store, run.task_ref)] == [1, 2, 3]
    asyncio.run(scenario())


def test_child_progress_compares_complete_results_without_scheduling_identity() -> None:
    """已持久 read/wait 信封只比较完整结果；更换子任务引用或读取方式不能制造新事实。"""
    answer = TaskAnswer(outputs=(markdown_output("已核对条件。[^1]"),), citations=(CITATION,),
                        limitations=("资料范围有限。",), cards=({"amount": 120},))

    def key(result: TaskAnswer, *, tool_ref: str = "agent.read", child_ref: str = "child_first") -> str | None:
        """构造应用实际保存的原生子结果信封，引用等证据继续来自已采用观察。"""
        observation = TaskObservation(tool_ref=tool_ref, status="success", observation_ref=child_ref + "_read",
            text=json.dumps({"job_ref": child_ref, "status": "completed", "result": asdict(result), "reason": None}),
            citations=result.citations, limitations=result.limitations)
        return observation_progress_key(json.loads(json.dumps(asdict(observation))))

    original = key(answer)
    assert original is not None
    assert original == key(answer, tool_ref="agent.wait", child_ref="child_other")
    assert original == key(replace(answer, citations=(replace(CITATION, citation_id="renewed_citation"),)))
    for changed in (replace(answer, outputs=(markdown_output("已核对新条件。[^1]"),)),
                    replace(answer, limitations=("全部范围已核对。",)),
                    replace(answer, cards=({"amount": 121},)),
                    replace(answer, citations=(replace(CITATION, source_version_ref="new_version"),))):
        assert original != key(changed)


@pytest.mark.parametrize("text", [
    json.dumps({"job_ref": "child_running", "status": "running", "result": None, "reason": None}),
    json.dumps({"job_ref": "child_waiting", "status": "waiting_input", "result": {"question": "需要哪个版本？"}}),
    json.dumps({"job_ref": "child_blocked", "status": "blocked", "result": {}, "reason": "context_capacity"}),
    # 超长结果的回读提示不包含完整业务结果。
    "结果较大，完整内容保存在本任务原始工具交换中。",
])
def test_child_control_status_and_large_result_receipt_are_not_business_progress(text: str) -> None:
    """没有可比较的完整业务结果时保持保守，调度状态或回读提示不能解除原问题保护。"""
    observation = TaskObservation(tool_ref="agent.wait", status="success", text=text)
    assert observation_progress_key(json.loads(json.dumps(asdict(observation)))) is None


def test_question_matching_preserves_internal_text_and_ignores_outer_whitespace() -> None:
    """不把相似措辞、包含旧问题的正文或另一语言的词界变成已答问题。"""
    prompt = "use A or B?"
    question = TaskUserInput(round_number=1, question_step_ref="question_1", question=prompt, answer="A")
    assert replayed_question(f" {prompt}\n", (question,)) == question
    for text in ("use A or C?", "useA or B?", "Use A or B?", "use A or B? 已选择 A", "use  A\nor\tB?"):
        assert replayed_question(text, (question,)) is None
    assert replayed_question(prompt, ()) is None


def test_internal_whitespace_is_not_assumed_to_be_display_formatting() -> None:
    """问题中的字符串和缩进可能是业务值，不能折叠后误判为同一个问题。"""
    question = TaskUserInput(round_number=1, question_step_ref="literal_question",
        question='要匹配的字面值是 "a  b" 吗？', answer="不是，只有一个空格。")
    assert replayed_question('要匹配的字面值是 "a b" 吗？', (question,)) is None


@pytest.mark.parametrize("change", ["same", "new", "failed", "empty"])
def test_question_can_be_reassessed_only_after_new_business_observation(
    change: Literal["same", "new", "failed", "empty"],
) -> None:
    """跨补答比较业务事实；新事实允许重新澄清，相同资料换调用身份不构成新事实。"""
    async def scenario() -> None:
        reads = 0

        async def observe(context: TaskToolContext) -> TaskObservation:
            """事实变化由测试控制，所有调用均拥有各自真实观察身份。"""
            nonlocal reads
            reads += 1
            if change == "empty" and reads > 1:
                return TaskObservation(tool_ref="knowledge.search", status="success", text=" \n",
                                       observation_ref=context.step_ref)
            return TaskObservation(tool_ref="knowledge.search",
                status="rejected" if change == "failed" and reads > 1 else "success", text="当前方案要求。",
                observation_ref=context.step_ref, data={"revision": 2 if change != "same" and reads > 1 else 1})

        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            task_ask_user_turn(TaskAskUser(question=_QUESTION)), native_tool_turn(("knowledge.search", {})),
            task_ask_user_turn(TaskAskUser(question=_QUESTION)), task_answer_turns(TaskFinish(answer=_CORRECTION)))
        runner, store, authorization, clock, run = await setup_run(model, tool=Tool(observe))
        waiting = await runner.run(run)
        assert waiting.question_step_ref is not None
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            await service.answer_input(OWNER, run.task_ref, expected_revision=waiting.revision,
                round_number=1, question_step_ref=waiting.question_step_ref, answer=_REPLY, request_key="choice")
            result = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
        finally:
            await service.aclose()
        changed = change == "new"
        assert result.state is (TaskState.WAITING_INPUT if changed else TaskState.COMPLETED)
        assert len(result.user_inputs) == 1 and result.round.number == 2
        if changed:
            assert result.question == _QUESTION and not _rejections(store, run.task_ref)
        else:
            assert result.result is not None and result.result.text == _CORRECTION
            assert _rejections(store, run.task_ref)[-1]["consecutive_count"] == 1
    asyncio.run(scenario())


def test_preparing_answer_cannot_reset_question_replay_count_or_launder_final_text() -> None:
    """准备声明只是协议动作；新读取之后反复声明，也不能把问题正文包装为完成结果。"""
    async def scenario() -> None:
        async def observe(context: TaskToolContext) -> TaskObservation:
            """成功资料带有业务数据，要求实际经过声明与无工具正文路径。"""
            return TaskObservation(tool_ref="knowledge.search", status="success", text="已核对本轮要求。",
                observation_ref=context.step_ref, data={"version": 2})

        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            *(task_answer_turns(TaskFinish(answer=_QUESTION)) for _ in range(3)),
            task_answer_turns(TaskFinish(answer=_CORRECTION)))
        runner, store, _, _, run = await setup_run(model, tool=Tool(observe))
        run = _seed_answered(store, run)
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.result is None and result.question is None
        assert len(model.requests) == 7
        assert [item["consecutive_count"] for item in _rejections(store, run.task_ref)] == [1, 2, 3]
    asyncio.run(scenario())


@pytest.mark.parametrize("with_result", [pytest.param(False, id="knowledge"), pytest.param(True, id="plugin-result")])
def test_rereading_pre_input_observation_cannot_reset_replay_count(with_result: bool) -> None:
    """当前轮无新事实的第三次回放应暂停，不能因重读原轮已知资料额外获得重试次数。"""
    async def scenario() -> None:
        async def observe(context: TaskToolContext) -> TaskObservation:
            """所有轮次返回同一业务版本；观察、完整结果和展示卡各自取得新引用。"""
            payload = ResultPayload(result_ref="result_" + context.step_ref, contract_ref="sample.result.v1",
                operation_id="execute", value={"revision": 1}) if with_result else None
            artifacts = () if payload is None else (DisplayArtifact(card_ref="card_" + context.step_ref,
                title="业务结果", text="当前方案要求。", result_ref=payload.result_ref),)
            return TaskObservation(tool_ref="knowledge.search", status="success", text="当前方案要求。",
                observation_ref=context.step_ref,
                data={"revision": 1} if payload is None else {"revision": 1, "result_ref": payload.result_ref},
                result_payload=payload, artifacts=artifacts,
                source_refs=() if payload is None else (payload.result_ref,))

        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            task_ask_user_turn(TaskAskUser(question=_QUESTION)),
            task_ask_user_turn(TaskAskUser(question=_QUESTION)), task_ask_user_turn(TaskAskUser(question=_QUESTION)),
            native_tool_turn(("knowledge.search", {})), task_ask_user_turn(TaskAskUser(question=_QUESTION)),
            task_answer_turns(TaskFinish(answer=_CORRECTION)))
        runner, store, authorization, clock, run = await setup_run(model, tool=Tool(observe))
        waiting = await runner.run(run)
        assert waiting.question_step_ref is not None
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            await service.answer_input(OWNER, run.task_ref, expected_revision=waiting.revision,
                round_number=1, question_step_ref=waiting.question_step_ref, answer=_REPLY, request_key="choice")
            result = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
        finally:
            await service.aclose()
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.question is None and result.result is None and len(model.requests) == 6
        assert [item["consecutive_count"] for item in _rejections(store, run.task_ref)] == [1, 2, 3]
    asyncio.run(scenario())


def test_result_progress_preserves_business_values_and_original_contract() -> None:
    """编号不算进展；结构化空结果、完整业务值、合同、操作及预览仍须比较。"""
    def key(observation: TaskObservation) -> str | None:
        """以与持久步骤相同的 JSON 形状调用实际进展判定。"""
        return observation_progress_key(json.loads(json.dumps(asdict(observation))))

    business = {"result_ref": "business-result", "card_ref": "business-card"}
    payload = ResultPayload(result_ref="result_first", contract_ref="sample.result.v1",
        operation_id="execute", value=dict(business))
    empty = TaskObservation(tool_ref="sample.query", status="success", text="")
    assert key(empty) is None
    assert key(replace(empty, data={"rows": []})) is not None
    assert key(replace(empty, result_payload=replace(payload, value=[]))) is not None
    artifact = DisplayArtifact(card_ref="card_first", title="业务结果", text="已取得结果。",
        result_ref=payload.result_ref, rows=(dict(business),))
    original = TaskObservation(tool_ref="sample.query", status="success", text="已取得结果。",
        observation_ref="observation_first", data={"result_ref": payload.result_ref, "business": dict(business)},
        result_payload=payload, artifacts=(artifact,), source_refs=(payload.result_ref, "source_business"))
    renewed = replace(original, observation_ref="observation_next",
        data={**original.data, "result_ref": "result_next"},
        result_payload=replace(payload, result_ref="result_next"),
        artifacts=(replace(artifact, card_ref="card_next", result_ref="result_next"),),
        source_refs=("result_next", "source_business"))
    assert key(original) == key(renewed)
    assert key(original) != key(replace(original, source_refs=(payload.result_ref, "source_changed")))
    for changed_payload in (replace(payload, contract_ref="sample.result.v2"),
                            replace(payload, operation_id="other")):
        assert key(original) != key(replace(original, result_payload=changed_payload))
    for field in business:
        changed = {**business, field: "changed-business-value"}
        assert key(original) != key(replace(original, result_payload=replace(payload, value=dict(changed))))
        assert key(original) != key(replace(original, data={**original.data, "business": dict(changed)}))
        assert key(original) != key(replace(original, artifacts=(replace(artifact, rows=(dict(changed),)),)))


@pytest.mark.parametrize("adapter", ("plugin-source", "attachment"))
def test_adapter_observations_keep_business_text_without_call_identity(adapter: str) -> None:
    """真实插件信封与附件辅助说明重读不解除追问保护，业务编号和日期变化仍构成新事实。"""
    async def scenario() -> None:
        _, _, _, clock, run = await setup_run(ScriptModel())
        file = AttachmentData(attachment_ref="01940000-0000-7000-8000-000000000001",
            conversation_id="conversation", filename="图表.xlsx",
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", size_bytes=1,
            sha256="a" * 64, state="attached", expires_at=None)
        context = TaskToolContext(run.task_ref, "read_first", OWNER, (), run.round.deadline_at,
                conversation_id=file.conversation_id,
                attachments=AttachmentSelection(approved=(file.attachment_ref,),
                    versions=((file.attachment_ref, file.sha256 or ""),)))
        contribution = replace(Runtime(configuration()).contributions[0],
            result_contract_ref=SOURCE_RESULT_CONTRACT, result_schema_json=SOURCE_RESULT_SCHEMA)
        plugin = PluginTaskTool(contribution, Mock(), Mock())
        interpreter = Mock(read=AsyncMock())
        attachment = AttachmentTool(Mock(get=AsyncMock(return_value=file), chunks=Mock(return_value=None)), interpreter)

        async def read(reference: str, body: str) -> TaskObservation:
            current = replace(context, step_ref=reference)
            if adapter == "plugin-source":
                result = PluginResult("success", "已读取资料", SOURCE_RESULT_CONTRACT, json.dumps({
                    "data": {"text": body}, "sources": [{"path": ["data", "text"], "title": "合成资料",
                        "source_url": None, "segments": [[0, len(body), "table"]]}]}))
                return replace(plugin._observation(result, {}, current), observation_ref=reference)
            interpreter.read.return_value = AttachmentReading(
                passages=(DocumentPassage(body, {"chart": "chart1.xml", "series": 1}, verbatim=False),
                          DocumentPassage("第二段辅助说明。", {"chart": "chart2.xml", "series": 2}, verbatim=False)),
                window_passage_count=2)
            return await attachment.execute({"attachment_ref": file.attachment_ref}, current)

        body = "业务编号 result_business，业务时点 2026-11-30。\n[read_first_2] 是原文业务标签。"
        original, repeated = await read("read_first", body), await read("read_second", body)

        def key(observation: TaskObservation) -> str | None:
            """保持持久观察的 JSON 形状，不预先删改适配器输出。"""
            return observation_progress_key(json.loads(json.dumps(asdict(observation))))

        assert key(original) is not None and key(original) == key(repeated)
        answered = TaskUserInput(round_number=1, question_step_ref="question_1", question=_QUESTION, answer=_REPLY)
        first = TaskStep(task_ref=run.task_ref, round_number=1, sequence=1, step_ref="read_first",
            kind="tool", state="completed", created_at=clock(), updated_at=clock(), input_json="{}",
            result_json=json.dumps(asdict(original)))
        latest = first.model_copy(update={"round_number": 2, "sequence": 2, "step_ref": "read_second",
                                         "result_json": json.dumps(asdict(repeated))})
        assert replayed_question(_QUESTION, (answered,), steps=(first, latest), allow_reassessment=True) == answered
        for old, new in (("result_business", "result_other"), ("2026-11-30", "2026-12-01"),
                         ("read_first_2", "read_literal_changed")):
            changed = await read("read_changed", body.replace(old, new))
            assert key(original) != key(changed)
            latest = latest.model_copy(update={"result_json": json.dumps(asdict(changed))})
            assert replayed_question(_QUESTION, (answered,), steps=(first, latest), allow_reassessment=True) is None
        if adapter == "attachment":
            literal = await read("read_first", "read_first_1")
            assert key(literal) == key(await read("read_second", "read_first_1"))
            assert body not in original.text
            visible = json.loads(serialize_model_observation(original))
            assert visible["data"]["auxiliary_passages"] == [
                {"citation_id": "read_first_1", "text": body},
                {"citation_id": "read_first_2", "text": "第二段辅助说明。"}]
            page = page_observation(original, original_ref="read_first", component="data",
                data_path=("auxiliary_passages",), start=1, limit=1)
            assert page.data["auxiliary_passages"] == visible["data"]["auxiliary_passages"][1:]
            assert [item.citation_id for item in page.citations] == ["read_first_2"]
            interpreter.read.return_value = AttachmentReading(
                passages=tuple(DocumentPassage("甲" * 4000, {"chart": "chart1.xml", "series": index}, verbatim=False)
                               for index in range(17)), window_passage_count=17,
                coverage=ReadingCoverage(reading_ref="window", total_units=1, start_unit=0, start_character=0,
                    end_unit=1, end_character=0, read_characters=68000, reached_end=True))
            limited = await attachment.execute({"attachment_ref": file.attachment_ref}, context)
            passages = limited.data["auxiliary_passages"]
            next_read = limited.data["next_read"]
            assert isinstance(passages, list) and len(passages) == len(limited.citations) == 15
            assert isinstance(next_read, dict) and next_read["offset"] == 15
            assert limited.reading_coverage[0].read_characters == limited.reading_coverage[0].end_character == 60000
            assert not limited.reading_coverage[0].reached_end

    asyncio.run(scenario())


def test_first_answer_preparation_after_rejections_is_not_new_evidence() -> None:
    """先连续回放两次追问，再首次声明并回放正文，不能靠声明动作重置失败序列。"""
    async def scenario() -> None:
        async def observe(context: TaskToolContext) -> TaskObservation:
            """首轮取得数据依赖，补答后允许使用原依据准备正文。"""
            return TaskObservation(tool_ref="knowledge.search", status="success", text="当前方案要求。",
                observation_ref=context.step_ref, data={"revision": 1})

        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            task_ask_user_turn(TaskAskUser(question=_QUESTION)),
            task_ask_user_turn(TaskAskUser(question=_QUESTION)), task_ask_user_turn(TaskAskUser(question=_QUESTION)),
            task_answer_turns(TaskFinish(answer=_QUESTION)), task_answer_turns(TaskFinish(answer=_CORRECTION)))
        runner, store, authorization, clock, run = await setup_run(model, tool=Tool(observe))
        waiting = await runner.run(run)
        assert waiting.question_step_ref is not None
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            await service.answer_input(OWNER, run.task_ref, expected_revision=waiting.revision,
                round_number=1, question_step_ref=waiting.question_step_ref, answer=_REPLY, request_key="choice")
            result = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
        finally:
            await service.aclose()
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.question is None and result.result is None and len(model.requests) == 6
        assert [item["consecutive_count"] for item in _rejections(store, run.task_ref)] == [1, 2, 3]
    asyncio.run(scenario())


@pytest.mark.parametrize("crash_after", [2, 3])
def test_clarification_replay_count_and_block_survive_restart(
    crash_after: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """拒绝收据提交后重启，沿原轮恢复计数；第三次阻断已持久化时不再调用模型。"""
    async def scenario() -> None:
        model = ScriptModel(task_ask_user_turn(TaskAskUser(question=_QUESTION)),
            native_assistant_turn(_QUESTION), task_ask_user_turn(TaskAskUser(question=_QUESTION)))
        runner, store, _, clock, run = await setup_run(model)
        run = _seed_answered(store, run)
        save = store.save

        async def interrupted_save(changed: TaskRun, *, expected_revision: int,
                                   claim_ref: str | None, step: TaskStep | None = None) -> TaskRun:
            """只在目标拒绝收据已写入后模拟进程消失，保留真实恢复输入。"""
            saved = await save(changed, expected_revision=expected_revision, claim_ref=claim_ref, step=step)
            if step and step.result_json:
                rejection = json.loads(step.result_json).get("data", {}).get("output_rejection", {})
                if rejection.get("consecutive_count") == crash_after:
                    raise asyncio.CancelledError
            return saved

        monkeypatch.setattr(store, "save", interrupted_save)
        with pytest.raises(asyncio.CancelledError):
            await runner.run(run)
        monkeypatch.setattr(store, "save", save)
        clock.now += timedelta(seconds=TASK_POLICY.lease_seconds + 1)
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.round.number == 2 and result.question is None and result.result is None
        assert len(model.requests) == 3
        assert [item["consecutive_count"] for item in _rejections(store, run.task_ref)] == [1, 2, 3]
    asyncio.run(scenario())


def test_old_question_is_not_a_permanent_task_wide_output_ban() -> None:
    """后续补答改变讨论范围后，不能再用更早问题的原文永久禁止正常澄清。"""
    async def scenario() -> None:
        model = ScriptModel(task_ask_user_turn(TaskAskUser(question=_QUESTION)), native_assistant_turn(_CORRECTION))
        runner, store, _, _, run = await setup_run(model)
        answered = _seed_answered(store, run)
        run = store._save_run(answered.model_copy(update={
            "round": run.round.model_copy(update={"number": 3}),
            "user_inputs": (*answered.user_inputs, TaskUserInput(round_number=2, question_step_ref="new_scope",
                question="采用旧版还是新版方案？", answer="改用刚发布的新版，先前选项需要重核。")),
        }))
        store.journal[run.task_ref].append(TaskStep(task_ref=run.task_ref, round_number=2,
            sequence=len(store.journal[run.task_ref]) + 1, step_ref="new_scope", kind="validation", state="completed",
            created_at=run.created_at, updated_at=run.updated_at, input_json="{}",
            result_json=json.dumps(asdict(TaskAskUser(question="采用旧版还是新版方案？")))))
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.question == _QUESTION
        assert not _rejections(store, run.task_ref)
    asyncio.run(scenario())


def test_explicit_pause_precedes_generation_and_only_runs_once() -> None:
    """先持久化本轮问题，收到回复后才允许生成正文，避免把询问写入交付物。"""
    async def scenario() -> None:
        model = ScriptModel(task_ask_user_turn(TaskAskUser(question="请确认样品数量。")),
                            task_answer_turns(TaskFinish(answer="请携带两件样品。")))
        runner, store, authorization, clock, _ = await setup_run(model)
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            run = await service.submit(OWNER, request_key="deferred",
                goal="拟个简短提醒。请先问我样品数量，等我补充后再动笔。", metadata={})
            waiting = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
            assert waiting.state is TaskState.WAITING_INPUT and len(model.requests) == 1
            assert any("请先问我样品数量" in m.content_text for m in model.requests[0].messages)
            assert waiting.question == "请确认样品数量。" and waiting.question_step_ref is not None
            await service.answer_input(OWNER, run.task_ref, expected_revision=waiting.revision,
                round_number=1, question_step_ref=waiting.question_step_ref, answer="两件", request_key="reply")
            finished = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
            assert finished.state is TaskState.COMPLETED and finished.round.number == 2
            assert len(finished.user_inputs) == 1 and finished.user_inputs[0].answer == "两件"
        finally:
            await service.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("decision", ["write", "ask", "forged", "replay"])
def test_answered_step_is_not_an_external_source(decision: str) -> None:
    """错误引用补答后，明确确认正文或继续使用工具，补答编号和重复的问题均不能交付。"""
    async def scenario() -> None:
        ask = task_ask_user_turn(TaskAskUser(question="您还有哪些需要避免的主题？"))
        confirmation = native_tool_turn(("task.prepare_answer", {"body_complete": True}))
        direct = replace(confirmation, message=replace(confirmation.message, content_text=_CORRECTION))
        forged = native_tool_turn(("task.prepare_answer", {"citation_ids": ["question_1"]}))
        replay = replace(confirmation, message=replace(confirmation.message, content_text=_QUESTION))
        choice = {"write": direct, "ask": ask, "forged": forged, "replay": replay}[decision]
        model = ScriptModel(native_tool_turn(("task.prepare_answer", {"citation_ids": ["question_1"]})), choice, ask)
        runner, store, _, _, run = await setup_run(model)
        result = await runner.run(_seed_answered(store, run))
        retry = model.requests[1]
        assert not isinstance(retry, StructuredModelRequest)
        tools = {tool.tool_ref: json.loads(tool.parameters_json) for tool in retry.tools}
        assert "task.ask_user" in tools and "citation_ids" not in tools["task.prepare_answer"]["properties"]
        assert _rejections(store, run.task_ref)[0]["issues"][0]["code"] == "citation_unknown"
        if decision == "write":
            assert result.state is TaskState.COMPLETED and result.result is not None
            assert result.result.text == _CORRECTION and not result.result.citations
            assert len(model.requests) == 2
        elif decision == "forged":
            assert result.state is TaskState.WAITING_INPUT and result.result is None and result.question is None
            assert result.reason == "repeated_invalid_output" and len(model.requests) == 2
        else:
            assert result.state is TaskState.WAITING_INPUT and result.result is None
            assert result.question == "您还有哪些需要避免的主题？"
            assert len(model.requests) == (2 if decision == "ask" else 3)
    asyncio.run(scenario())
