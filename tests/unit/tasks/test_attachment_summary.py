"""附件摘要经正文拒绝和容量恢复后，声明、原文与原轮交付保持一致。"""

import json
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import JsonValue

from agent_contracts.foundation.document_media import DocumentPassage
from agent_contracts.runtime.model import ModelInputCapacity
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn, StructuredModelRequest
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import (
    ReadingCoverage,
    TaskAskUser,
    TaskDirectQuote,
    TaskFinish,
    TaskObservation,
)
from agent_contracts.tasks.sources import AttachmentSourceBinding
from agent_runtime.configuration import RuntimeConfiguration
from agent_runtime.errors import ModelInputTooLarge, ModelNotDispatched
from agent_runtime.state import RuntimeLimits
from app.application.agents.defaults import INITIAL_AGENTS
from app.application.agents.policy import AgentPolicy
from app.application.answers.evidence import AnswerEvidence
from app.application.answers.policy import AnswerPolicy
from app.application.answers.quantities import literal_quantities
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.attachment_tool import AttachmentReading, AttachmentTool, attachment_tool_spec
from app.application.tasks.calculator import CalculatorTool
from app.application.tasks.materials import AttachmentSelection
from app.application.tasks.models import TaskState
from app.application.tasks.observation_projection import model_observation
from app.application.tasks.observation_references import validate_reread_step
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.schemas.agents import AgentChoice
from app.schemas.attachments import AttachmentData
from tests.unit.tasks.support import (
    CITATION,
    OWNER,
    ScriptModel,
    Tool,
    model_observations,
    native_assistant_turn,
    native_tool_turn,
    setup_run,
    task_answer_turns,
    task_ask_user_turn,
    tool_reply,
)


class _AttachmentReadTool(Tool):
    @property
    def definition(self) -> ToolSpec:
        return attachment_tool_spec()


def _complete_readings(
    passages: tuple[str, str], *, interrupted: int = 0,
) -> tuple[list[str], list[TaskObservation], _AttachmentReadTool]:
    """为两份完整文本建立按读取次序绑定的原文工具和观察记录。"""
    refs = [f"01940000-0000-7000-8000-00000000000{i}" for i in (1, 2)]
    files = list(zip(refs, passages, ("A", "B"), strict=True))
    readings = iter([*files[:interrupted], *files])
    observations: list[TaskObservation] = []

    async def read(context: TaskToolContext) -> TaskObservation:
        """为各文件提供覆盖到末尾的原段落和正式来源绑定。"""
        ref, text, key = next(readings)
        digest = key.lower() * 64
        binding = AttachmentSourceBinding(conversation_id="conversation", attachment_ref=ref, content_digest=digest)
        source = replace(CITATION, citation_id=key, source_ref=ref, source_version_ref=digest, quote=text)
        coverage = ReadingCoverage(reading_ref="attachment:" + ref, total_units=1, start_unit=0, start_character=0,
                                   end_unit=1, end_character=0, read_characters=len(text), reached_end=True)
        result = TaskObservation(tool_ref="attachment.read", status="success", text="已读取。",
            source_bindings=(binding,), data={"attachment_ref": ref}, citations=(source,),
            reading_coverage=(coverage,), observation_ref=context.step_ref)
        observations.append(result)
        return result

    return refs, observations, _AttachmentReadTool(read)


@pytest.mark.anyio
@pytest.mark.parametrize("prior_count", (1, 2))
async def test_resumed_attachment_statements_include_every_original(prior_count: int) -> None:
    """一次读取后中断或全部读完后中断，恢复声明的每个标记均须有同版原文。"""
    texts = ("北区完成检测8次。", "南区完成检测19次。")
    refs, observations, tool = _complete_readings(texts, interrupted=prior_count)
    calls = [native_tool_turn(("attachment.read", {"attachment_ref": ref})) for ref in refs]

    def pause(_request: ModelRequest) -> ModelTurn:
        raise ModelNotDispatched("model_not_dispatched")

    model = ScriptModel(*calls[:prior_count], pause, calls[0], *calls, native_assistant_turn(json.dumps({
        "statements": [{"form": "quote", "source": f"[^s{i}.1]", "text": ""} for i in (1, 2)],
    })))
    runner, store, auth, clock, run = await setup_run(model, tool=tool)
    run = store._save_run(run.model_copy(update={"goal": "列出两地的检测次数与出处。", "metadata": {
        **run.metadata, "conversation_id": "conversation", "attachment_refs": refs,
        "attachment_catalog": [{"attachment_ref": ref, "filename": f"资料{i}.txt"} for i, ref in enumerate(refs)],
        "attachment_digests": {refs[0]: "a" * 64, refs[1]: "b" * 64},
    }}))
    waiting = await runner.run(run)
    assert waiting.state is TaskState.WAITING_INPUT and waiting.reason == "model_not_dispatched"
    assert len(observations) == prior_count
    tasks = TaskService(store, runner, auth, clock=clock,
        runtime_configuration=RuntimeConfiguration(limits=run.round.limits))
    try:
        await tasks.continue_task(OWNER, run.task_ref, expected_revision=waiting.revision,
                                  round_number=1, request_key="resume_files")
        prompt = await tasks.wait(OWNER, run.task_ref, timeout_seconds=1)
        assert prompt.state is TaskState.WAITING_INPUT and prompt.question_step_ref
        assert tool.calls == prior_count and all(text not in str(model.requests[-1].messages) for text in texts)
        await tasks.answer_input(OWNER, run.task_ref, expected_revision=prompt.revision,
            answer="", selected_option_id=prompt.question_options[0].option_id, request_key="resume_permission",
            round_number=2, question_step_ref=prompt.question_step_ref)
        result = await tasks.wait(OWNER, run.task_ref, timeout_seconds=1)
    finally:
        await tasks.aclose()
    assert tool.calls == prior_count + 2 and len(model.requests) == prior_count + 5
    final = model.requests[-1]
    assert isinstance(final, StructuredModelRequest)
    entries = json.loads(final.response_schema_json)["properties"]["statements"]["items"]["properties"]
    visible = [(item.answer_marker, item.quote, obs.sources[item.source_index].source_version_ref)
               for obs in model_observations(final, "attachment.read") for item in obs.citations]
    assert sorted(visible) == [(f"[^s{i}.1]", text, observations[prior_count + i - 1].citations[0].source_version_ref)
                               for i, text in enumerate(texts, 1)]
    assert set(entries["source"]["enum"]) == {marker for marker, _, _ in visible}
    assert result.state is TaskState.COMPLETED and result.round.number == 3 and result.result
    assert tuple(c.quote for c in result.result.citations) == texts


@pytest.mark.anyio
@pytest.mark.parametrize("retry", ("quoted", "paraphrase", "copy", "switched", "wrong", "empty"))
async def test_retry_quantity_with_same_verified_attachment_set(retry: str) -> None:
    """数量转述被拒后只再提供一次同版来源，仍拒绝错引并可退回完整工具协议。"""
    rewrite = retry in {"paraphrase", "copy", "switched"}
    refs, observations, tool = _complete_readings(("东湖队实际收到入场券17张。", "西山队实际收到入场券46张。"))

    def declare(request: ModelRequest) -> ModelTurn:
        """重试保留原有表达要求，不能把标题或反馈当作新的事实。"""
        assert isinstance(request, StructuredModelRequest)
        assert all(alias in request.response_schema_json for alias in ("[^s1.1]", "[^s2.1]"))
        entries = [{"form": "quote", "text": "", "source": f"[^s{i}.1]"} for i in (1, 2)]
        if len(model.requests) == 3:
            entries[0].update(form="paraphrase", text="东湖队签收表显示该队收到入场券17张")
            if rewrite:
                entries[1].update(form="paraphrase", text="西山队实际收到46张入场券。")
        else:
            assert len(model.requests) == 4
            feedback = "\n".join(msg.content_text for msg in request.messages)
            assert "quantity_" in feedback
            if rewrite:
                fields = json.loads(request.response_schema_json)["properties"]["statements"]["items"]["properties"]
                assert fields["form"]["enum"] == ["paraphrase"]
                assert "逐字引述所需的原数量句" not in feedback
                assert "quote" not in request.response_schema_json and "换一种语序" not in feedback
                for entry, team, amount in zip(entries, ("东湖队", "西山队"), (17, 46), strict=True):
                    entry.update(form="paraphrase", text=f"{team}实际收到{amount}张入场券。")
                if retry == "copy":
                    entries[0].update(text="东湖队实际收到入场券 17 张")
                elif retry == "switched":
                    entries[0].update(form="quote", text="")
            elif retry == "wrong":
                entries[0].update(text="东湖队实际收到入场券46张。")
            elif retry == "empty":
                entries.clear()
        return native_assistant_turn(json.dumps({"statements": entries}, ensure_ascii=False))

    body = ("东湖队实际收到17张入场券。[^A]\n西山队实际收到46张入场券。[^B]" if rewrite else
            "东湖队实际收到入场券17张。[^A]\n西山队实际收到入场券46张。[^B]")
    answer = TaskFinish(answer=body, citation_ids=("A", "B"))
    model = ScriptModel(*(native_tool_turn(("attachment.read", {"attachment_ref": ref})) for ref in refs),
                        declare, declare, task_answer_turns(answer))
    runner, store, _, _, run = await setup_run(model, tool=tool)
    result = await runner.run(store._save_run(run.model_copy(update={
        "goal": ("请分别转述两份记录中的张数，并标明来源。" if rewrite
                 else "根据两份记录分别列出各队收到的入场券张数，注明出处。"),
        "metadata": {**run.metadata, "conversation_id": "conversation", "attachment_refs": refs},
    })))
    assert result.state is TaskState.COMPLETED and result.result
    assert [c.citation_id for c in result.result.citations] == ["A", "B"]
    assert len(observations) == 2
    if rewrite:
        assert len(model.requests) == (4 if retry == "paraphrase" else 6)
        assert not result.result.direct_quotes
        if retry != "paraphrase":
            assert any(t.tool_ref == "task.prepare_answer" for t in model.requests[4].tools)
        assert "东湖队实际收到17张入场券。" in result.result.text
        assert "西山队实际收到46张入场券。" in result.result.text
        return
    assert "东湖队实际收到入场券17张。" in result.result.text
    assert "西山队实际收到入场券46张。" in result.result.text
    if retry == "quoted":
        assert len(model.requests) == 4
        assert [q.text for q in result.result.direct_quotes] == [o.citations[0].quote for o in observations]
    else:
        assert len(model.requests) == 6
        assert any(t.tool_ref == "task.prepare_answer" for t in model.requests[4].tools)


@pytest.mark.anyio
@pytest.mark.parametrize("fallback", ("", "needs_evidence", "partial", "fabricated"))
async def test_complete_attachments_bind_declared_sources_to_the_answer(fallback: str) -> None:
    """仅完整读取后开放结构声明，逐字引文与正文同源，错误或不足必须补充或重新声明。"""
    refs, observations, tool = _complete_readings(("北站已签收。", "西站待领取。"))

    def declare(request: ModelRequest) -> ModelTurn:
        """覆盖摘录、转述、漏项、退回工具及体例正确但文字错误的回复。"""
        assert isinstance(request, StructuredModelRequest)
        assert all(alias in request.response_schema_json for alias in ("[^s1.1]", "[^s2.1]"))
        assert '"form"' in request.response_schema_json
        entries = [{"form": "quote", "text": "", "source": "[^s1.1]"},
                   {"form": "paraphrase", "text": "西站仍未领取。", "source": "[^s2.1]"}]
        if fallback == "needs_evidence":
            entries = []
        elif fallback == "partial":
            entries.pop()
        elif fallback == "fabricated":
            entries[0]["text"] = "北站未签收。"
        return native_assistant_turn(json.dumps({"statements": entries}, ensure_ascii=False))

    answer = TaskFinish(answer="北站已收。[^A]\n西站仍未领取。[^B]", citation_ids=("A", "B"))
    model = ScriptModel(*(native_tool_turn(("attachment.read", {"attachment_ref": ref})) for ref in refs),
                        declare, task_answer_turns(answer))
    runner, store, _, _, run = await setup_run(model, tool=tool)
    result = await runner.run(store._save_run(run.model_copy(update={
        "goal": "核对两份附件。北站请引用原句，西站请转述。",
        "metadata": {**run.metadata, "conversation_id": "conversation", "attachment_refs": refs},
    })))
    assert result.state is TaskState.COMPLETED and result.result
    assert [c.citation_id for c in result.result.citations] == ["A", "B"]
    if fallback:
        assert len(model.requests) == 5 and result.result.text == "北站已收。[^1]\n西站仍未领取。[^2]"
        assert any(t.tool_ref == "task.prepare_answer" for t in model.requests[3].tools)
    else:
        assert len(model.requests) == 3
        assert "“北站已签收。” [^1]" in result.result.text
        assert [q.text for q in result.result.direct_quotes] == ["北站已签收。"]
    first, second = observations
    assert not AnswerEvidence.read((first,)).complete_text_originals(refs)
    for changed in (replace(first, reading_coverage=()), replace(first, limitations=("漏页",)),
                    replace(first, data={"images": {"total": 1, "read": 1}, "page": 1})):
        assert not AnswerEvidence.read((changed, second)).complete_text_originals(refs)


@pytest.mark.anyio
@pytest.mark.parametrize("with_agent", [True, False])
async def test_multiple_attachment_facts_require_preparation(with_agent: bool) -> None:
    """多份附件的逐项答复不能绕过声明。纠错请求和原请求都不混入单件交付提示。"""
    refs = [f"01940000-0000-7000-8000-00000000000{i}" for i in (1, 2, 3)]
    readings = iter(zip(refs, ("北站", "西站", "南站"), ("A", "B", "C"), strict=True))

    async def read(context: TaskToolContext) -> TaskObservation:
        ref, label, key = next(readings)
        digest = key.lower() * 64
        binding = AttachmentSourceBinding(conversation_id="conversation", attachment_ref=ref, content_digest=digest)
        source = replace(CITATION, citation_id=key, source_ref=ref, source_version_ref=digest, quote=label)
        return TaskObservation(tool_ref="attachment.read", status="success", text="已读取站名。",
            source_bindings=(binding,), data={"attachment_ref": ref}, citations=(source,),
            observation_ref=context.step_ref)

    body = "北站。[^A]\n西站。[^B]\n南站。[^C]"
    model = ScriptModel(*(native_tool_turn(("attachment.read", {"attachment_ref": ref})) for ref in refs),
        native_assistant_turn(body), task_answer_turns(TaskFinish(answer=body, citation_ids=("A", "B", "C"))))
    runner, store, _, _, run = await setup_run(model, tool=_AttachmentReadTool(read))
    metadata = {**run.metadata, "conversation_id": "conversation", "attachment_refs": refs}
    if with_agent:
        policy = AgentPolicy.bind(AgentChoice(agent_id="documents", version=1), INITIAL_AGENTS["documents"])
        metadata["agent"] = policy.model_dump(mode="json")
    run = store._save_run(run.model_copy(update={
        "goal": "逐份阅读，分别列出各文件写明的车站名称。", "metadata": metadata}))
    result = await runner.run(run)
    assert result.state is TaskState.COMPLETED and result.result
    assert [c.citation_id for c in result.result.citations] == ["A", "B", "C"]
    assert "prepare_required" in (tool_reply(model.requests[4], "answer_feedback") or "")
    for request in model.requests[3:5]:
        controls = {t.tool_ref for t in request.tools}
        assert {"task.prepare_answer", "task.prepare_document"} <= controls
        assert "task.list_tools" not in controls
        message = "".join(m.content_text for m in request.messages if m.role.value == "system")
        assert "task.prepare_answer" in message and "citation_id" in message
        assert "用行内出处直接交付" not in message and "请在聊天中直接交付" not in message


@pytest.mark.anyio
async def test_agent_resume_offers_explicit_answer_declaration() -> None:
    """收到补答后先声明完成意图，不提示直接交稿，也不丢失文件或后续追问入口。"""
    model = ScriptModel(task_ask_user_turn(TaskAskUser(question="在哪里集合？")),
                        task_answer_turns(TaskFinish(answer="请到南站集合。")))
    runner, store, authorization, clock, run = await setup_run(model)
    agent = AgentPolicy.bind(AgentChoice(agent_id="writing", version=1), INITIAL_AGENTS["writing"])
    run = store._save_run(run.model_copy(update={"goal": "写一条集合通知。",
        "metadata": {**run.metadata, "agent": agent.model_dump(mode="json")}}))
    first = await runner.run(run)
    assert first.question_step_ref
    service = TaskService(store, runner, authorization, clock=clock)
    try:
        await service.answer_input(OWNER, run.task_ref, expected_revision=first.revision,
            round_number=1, question_step_ref=first.question_step_ref, answer="南站", request_key="reply")
        result = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
        assert result.result and result.result.text == "请到南站集合。"
        tools = {item.tool_ref for item in model.requests[1].tools}
        assert {"task.prepare_answer", "task.prepare_document", "task.ask_user"} <= tools
        assert all("请在聊天中直接交付" not in message.content_text for message in model.requests[1].messages)
    finally:
        await service.aclose()


@pytest.mark.anyio
async def test_confirmed_empty_attachment_window_reuses_only_its_current_version() -> None:
    ref = "01940000-0000-7000-8000-000000000011"
    file = AttachmentData(attachment_ref=ref, conversation_id="conversation", filename="材料.pdf",
        media_type="application/pdf", size_bytes=1, sha256="a" * 64, state="attached", expires_at=None)
    files = Mock(get=AsyncMock(return_value=file), chunks=Mock(return_value=None))
    coverage = ReadingCoverage(reading_ref="body", total_units=2, start_unit=0, end_unit=1,
                               start_character=0, end_character=0, read_characters=0)
    reader = Mock(read=AsyncMock(return_value=AttachmentReading((), window_passage_count=0, coverage=coverage)))
    tool = AttachmentTool(files, reader)
    context = TaskToolContext("task", "first", OWNER, (ref,), datetime.now(UTC),
                              conversation_id=file.conversation_id,
                              attachments=AttachmentSelection(approved=(ref,),
                                  versions=((ref, file.sha256 or ""),)))
    args: dict[str, JsonValue] = {"attachment_ref": ref}
    first = await tool.execute(args, context)
    repeated = replace(context, step_ref="again", observations=(first,))
    assert (await tool.execute(args, repeated)).reread_of == first.observation_ref
    reader.read.assert_awaited_once()
    files.get.return_value = file.model_copy(update={"sha256": "b" * 64})
    changed = await tool.execute(args, repeated)
    assert changed.status == "unavailable" and changed.reread_of is None
    reader.read.assert_awaited_once()


@pytest.mark.anyio
async def test_summary_delivers_the_analysis_with_the_sources_used() -> None:
    reference, digest = "01940000-0000-7000-8000-000000000011", "a" * 64
    originals = ("付款与期限", "合同有效期为 1 个月。原文中的 [^2] 是例文。",
                 "保密约定", "履约中取得的信息须保密，但双方书面同意时可以披露。")
    file = AttachmentData(attachment_ref=reference, conversation_id="conversation", filename="材料.docx",
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        size_bytes=1, sha256=digest, state="attached", expires_at=None)
    files = Mock(get=AsyncMock(return_value=file), chunks=Mock(return_value=None))
    reading = AttachmentReading(tuple(DocumentPassage(line, {"paragraph": i}) for i, line in enumerate(originals, 1)),
        window_passage_count=len(originals), coverage=ReadingCoverage(reading_ref="body", total_units=1,
            start_unit=0, end_unit=1, start_character=0, end_character=0,
            read_characters=sum(map(len, originals)), reached_end=True))
    interpreter = Mock(read=AsyncMock(return_value=reading))
    conclusion = "合同把披露权限留给双方共同决定，单方不能自行公开履约信息。"

    def write(request: ModelRequest) -> ModelTurn:
        tools = {tool.tool_ref for tool in request.tools}
        assert "task.observe" in tools and "task.prepare_document" in tools
        original, duplicate = model_observations(request, "attachment.read")
        assert original.citations and not duplicate.citations
        marker = original.citations[-1].answer_marker
        assert marker == "[^s1.4]"
        return native_assistant_turn(conclusion + marker)

    call: dict[str, JsonValue] = {"attachment_ref": reference}
    model = ScriptModel(native_tool_turn(("attachment.read", call)), native_tool_turn(("attachment.read", call)), write)
    runner, store, _, _, run = await setup_run(model)
    runner.tools = TaskToolBindings((AttachmentTool(files, interpreter),))
    run = store._save_run(run.model_copy(update={"goal": "分析总结文档", "metadata": {
        **run.metadata, "conversation_id": "conversation", "knowledge_mode": "disabled", "attachment_refs": [reference],
        "attachment_digests": {reference: digest},
        "attachment_catalog": [{"attachment_ref": reference, "filename": file.filename}]}}))
    result = await runner.run(run)
    assert result.state is TaskState.COMPLETED and result.result
    assert result.result.text == conclusion + "[^1]" and result.result.citations[0].quote == originals[-1]
    assert not result.result.direct_quotes and result.round.model_calls == 3
    interpreter.read.assert_awaited_once()
    first, repeat = (s for s in store.journal[run.task_ref] if s.kind == "tool")
    await validate_reread_step(repeat, steps={first.step_ref: first}, source_scope=(reference,), maximum_depth=2)
    moved = json.loads(first.input_json)
    moved["arguments"]["page"] = 2
    wrong_page = first.model_copy(update={"input_json": json.dumps(moved)})
    with pytest.raises(ValueError, match="原调用位置"):
        await validate_reread_step(repeat, steps={first.step_ref: wrong_page},
                                   source_scope=(reference,), maximum_depth=2)


@pytest.mark.anyio
@pytest.mark.parametrize(("retained", "fee_ref"), (
    ("应先核实中断归责和当月月费，再判断赔偿是否覆盖实际损失。", "[^s1.1]"),
    ("应先核实中断归责和当月月费，再判断赔偿是否覆盖实际损失。", ""),
    ("# 合同分析", "[^s1.1]"), ("", "[^s1.1]"),
))
async def test_rejected_quantity_is_not_silently_removed_from_a_partial_answer(retained: str, fee_ref: str) -> None:
    reference, digest = "01940000-0000-7000-8000-000000000011", "a" * 64
    binding = AttachmentSourceBinding(conversation_id="conversation", attachment_ref=reference, content_digest=digest)
    sources = tuple(replace(CITATION, citation_id=f"C{i}", source_ref=reference, source_version_ref=digest, quote=q)
                    for i, q in enumerate(("合同含税金额为2460元。", "赔偿不超过当月月费。"), 1))

    async def read(context: TaskToolContext) -> TaskObservation:
        return TaskObservation(tool_ref="attachment.read", status="success", text="已读原件。", citations=sources,
            observation_ref=context.step_ref, source_bindings=(binding,), data={"attachment_ref": reference})

    model = ScriptModel(native_tool_turn(("attachment.read", {"attachment_ref": reference})),
        native_assistant_turn("赔偿以当月月费（2460元）为上限。" + fee_ref + "\n\n" + retained + "[^s1.2]"))
    tool = _AttachmentReadTool(read)
    runner, store, _, _, run = await setup_run(model, tool=tool, limits=RuntimeLimits(model_calls=2))
    run = store._save_run(run.model_copy(update={"goal": "分析的结果是什么", "metadata": {
        **run.metadata, "conversation_id": "conversation", "attachment_refs": [reference],
        "attachment_digests": {reference: digest},
        "history": [{"role": "assistant", "text": "已列出合同条款。"}]}}))
    result = await runner.run(run)
    assert tool.calls == 1 and result.round.model_calls == 2
    assert result.state is not TaskState.COMPLETED and result.result is None
    assert result.reason == "model_calls_exhausted"
    checks = [json.loads(step.result_json) for step in store.journal[run.task_ref]
              if step.kind == "validation" and step.result_json]
    assert any(item["status"] == "rejected" for item in checks)


@pytest.mark.anyio
async def test_message_corrects_the_local_quantity_without_regenerating_the_answer() -> None:
    source = replace(CITATION, quote="【仅甲组】传动效率为76%。")

    async def read(_context: TaskToolContext) -> TaskObservation:
        return TaskObservation(tool_ref="knowledge.search", status="success", text="已读", citations=(source,))

    def correct(request: ModelRequest) -> ModelTurn:
        feedback = json.loads(tool_reply(request, "answer_feedback") or "null")
        assert feedback["replace_line"] == 3 and feedback["issues"][0]["code"] == "quantity_heading_mismatch"
        return native_assistant_turn(json.dumps({"draft_ref": feedback["draft_ref"], "replacement": fixed}))

    fixed = "【仅甲组】传动效率为76%。[^C1]"
    intro = "先核对适用范围。"
    model = ScriptModel(native_tool_turn(("knowledge.search", {})), native_tool_turn(("task.prepare_answer", {
        "citation_ids": ["C1"], "direct_quotes": [], "calculations": []})),
        native_assistant_turn(intro + "\n\n传动效率为76%。[^C1]"), correct)
    runner, _, _, _, run = await setup_run(model, tool=Tool(read))
    done = await runner.run(run)
    assert done.result and done.result.text == intro + "\n\n" + fixed.replace("[^C1]", "[^1]")
    assert done.result.citations == (source,) and done.round.model_calls == 4


@pytest.mark.anyio
async def test_freeform_summary_must_use_the_sources_selected_in_advance() -> None:
    ref, digest = "01940000-0000-7000-8000-000000000011", "a" * 64
    sources = tuple(replace(CITATION, citation_id=key, source_ref=ref, source_version_ref=digest,
                            quote=quote) for key, quote in (("C1", "已启动。"), ("C2", "已验收。")))
    observation = TaskObservation(tool_ref="attachment.read", status="success", text="原件", citations=sources,
        source_bindings=(AttachmentSourceBinding(conversation_id="conversation", attachment_ref=ref,
                                                 content_digest=digest),))
    review = AnswerPolicy.from_statements(("分析总结文档",)).review(AnswerEvidence.read((observation,)))
    finish = TaskFinish(answer="已启动。[^C1]", citation_ids=("C1", "C2"),
                        direct_quotes=(TaskDirectQuote(citation_id="C2", text="已验收。"),))
    answer, issues = await validate_task_answer(finish, observations=(observation,), is_root=True,
                                                attachment_refs=(ref,), review=review)
    assert answer is None and {i.code for i in issues} == {"citation_required", "quote_not_in_answer"}


@pytest.mark.anyio
@pytest.mark.parametrize("failed", (False, True))
async def test_disclose_unread_attachment_without_forcing_a_read(failed: bool) -> None:
    records = (TaskObservation(tool_ref="attachment.read", status="unavailable", text="原件当前不可读。",
               data={"attachment_ref": "a", "page": 1, "offset": 0},
               required_disclosures=("原件当前不可读。",)),) if failed else ()
    review = AnswerPolicy.from_statements(("分析总结文档",)).review(AnswerEvidence.read(records))
    result, issues = await validate_task_answer(TaskFinish(answer="目前尚未核验附件内容。"),
        observations=records, attachment_refs=("a",), is_root=True, review=review)
    assert result and not issues and not result.citations
    assert result.limitations


@pytest.mark.anyio
async def test_amended_summary_reconfirms_files_before_restoring_sources_and_clock() -> None:
    """修订后原轮材料退出上下文；重新选择后正文携带新回执与当前时钟。"""
    reference, digest = "01940000-0000-7000-8000-000000000001", "a" * 64
    fact = "该工艺必须先完成压力测试，再进入正式投产。"
    prefix = "已读材料概述：\n\n"
    source = replace(CITATION, source_ref=reference, source_version_ref=digest, quote=fact,
        locator=json.dumps({"locator_kind": "attachment", "part": "word/document.xml", "paragraph": 98}))
    binding = AttachmentSourceBinding(conversation_id="conversation", attachment_ref=reference, content_digest=digest)

    async def read(_context: TaskToolContext) -> TaskObservation:
        return TaskObservation(tool_ref="attachment.read", status="success", text="原文材料",
            citations=(source,), source_bindings=(binding,), data={"attachment_ref": reference},
            reading_coverage=(ReadingCoverage(reading_ref="body", total_units=1,
                start_unit=0, start_character=0, end_unit=1, end_character=0,
                read_characters=len(fact), reached_end=True),))

    def deliver(request: ModelRequest) -> ModelTurn:
        assert not request.tools
        original, = model_observations(request, "attachment.read")
        assert [(item.citation_id, item.quote, item.locator) for item in original.citations] == [
            (source.citation_id, fact, source.locator)]
        assert original.sources[0].source_version_ref == digest
        assert request.host_observation is not None and request.host_observation.tool_ref == "time_calibration"
        assert json.loads(request.host_observation.content_text)["current_time"]["zone"] == "Asia/Shanghai"
        preparation = tool_reply(request, "task.prepare_answer")
        assert preparation is not None and json.loads(preparation.splitlines()[-1])["pending_answer_prefix"] == prefix
        return native_assistant_turn("须先完成压力测试，再正式投产。[^C1]")

    preparation = native_tool_turn(("task.prepare_answer", {
        "citation_ids": ["C1"], "direct_quotes": [], "calculations": [],
    }))
    preparation = replace(preparation, message=replace(preparation.message, content_text=prefix))
    model = ScriptModel(native_tool_turn(("attachment.read", {"attachment_ref": reference})),
        task_ask_user_turn(TaskAskUser(question="请确认摘要的受众。")),
        native_tool_turn(("attachment.read", {"attachment_ref": reference})),
        native_tool_turn(("attachment.read", {"attachment_ref": reference})), preparation, deliver)
    tool = _AttachmentReadTool(read)
    runner, store, auth, clock, run = await setup_run(model, tool=tool)
    run = store._save_run(run.model_copy(update={"goal": "分析总结文档", "metadata": {
        **run.metadata, "conversation_id": "conversation", "knowledge_mode": "disabled", "attachment_refs": [reference],
        "attachment_catalog": [{"attachment_ref": reference, "filename": "资料.txt"}],
        "attachment_digests": {reference: digest},
    }}))
    waiting = await runner.run(run)
    assert waiting.state is TaskState.WAITING_INPUT and waiting.question_step_ref is not None
    tasks = TaskService(store, runner, auth, clock=clock,
        runtime_configuration=RuntimeConfiguration(limits=run.round.limits))
    try:
        await tasks.answer_input(OWNER, run.task_ref, expected_revision=waiting.revision,
            answer="向部门同事说明即可。", request_key="summary_audience", round_number=1,
            question_step_ref=waiting.question_step_ref)
        again = await tasks.wait(OWNER, run.task_ref, timeout_seconds=1)
        assert again.state is TaskState.WAITING_INPUT and again.question_step_ref and tool.calls == 1
        assert fact not in str(model.requests[-1].messages)
        await tasks.answer_input(OWNER, run.task_ref, expected_revision=again.revision,
            answer="", selected_option_id=again.question_options[0].option_id, request_key="authorize_again",
            round_number=2, question_step_ref=again.question_step_ref)
        result = await tasks.wait(OWNER, run.task_ref, timeout_seconds=1)
        reopened = await tasks.read_round(OWNER, run.task_ref, 3)
        latest = await tasks.read_round(OWNER, run.task_ref, None)
    finally:
        await tasks.aclose()
    assert result.state is TaskState.COMPLETED and result.round.number == 3
    assert result.result is not None and result.result.citations == (source,)
    assert result.result.text == prefix + "须先完成压力测试，再正式投产。[^1]"
    assert reopened.snapshot.result == latest.snapshot.result == result.result
    assert tool.calls == 2 and len(model.requests) == 6 and result.round.model_calls == 3


@pytest.mark.anyio
@pytest.mark.parametrize("redeclare", (False, True), ids=("reuse", "redeclare"))
async def test_attachment_summary_rejects_uncited_index_after_capacity_recovery(redeclare: bool) -> None:
    """智能体决定读完两窗。折叠后沿用、重声明和清空来源都不能交付索引，两窗事实随原轮保存。"""
    reference, digest = "01940000-0000-7000-8000-000000000001", "a" * 64
    originals = ("【仅甲组】传动效率为76%。", "实施前须完成审批。")
    citations = tuple(replace(CITATION, citation_id=f"C{index}", source_ref=reference,
        source_version_ref=digest, source_label="材料.docx", quote=original,
        locator=json.dumps({"locator_kind": "attachment", "part": "word/document.xml", "paragraph": index}))
        for index, original in enumerate(originals, 1))
    binding = AttachmentSourceBinding(conversation_id="conversation", attachment_ref=reference, content_digest=digest)
    continuation: dict[str, JsonValue] = {"attachment_ref": reference, "page": 1, "offset": 60, "image": 1}

    async def read(context: TaskToolContext) -> TaskObservation:
        assert context.attachments.approved == (reference,)
        index = tool.calls - 1
        start = len(originals[0]) if index else 0
        return TaskObservation(tool_ref="attachment.read", status="success",
            text=originals[index] + "\n其他说明仅用于展示读取窗口。" * 200,
            citations=(citations[index],), source_bindings=(binding,),
            data={"attachment_ref": reference, "filename": "材料.docx", "page": 1, "offset": 60 if index else 0,
                  "next_read": None if index else continuation, "images": {"total": 1, "read": None},
                  "visual_attempt": 1},
            reading_coverage=(ReadingCoverage(reading_ref="body", total_units=1,
                start_unit=0, start_character=start, end_unit=index, end_character=0 if index else len(originals[0]),
                read_characters=len(originals[index]), reached_end=bool(index)),))

    def read_tail(request: ModelRequest) -> ModelTurn:
        assert tool_reply(request, "attachment.read")
        return native_tool_turn(("attachment.read", continuation))

    def prepare() -> ModelTurn:
        return native_tool_turn(("task.prepare_answer", {
            "citation_ids": [item.citation_id for item in citations], "direct_quotes": [], "calculations": [],
        }))
    index_body = json.dumps({"stored_message": 17, "content_available": False, "sha256": "b" * 64})
    answer_body = f"{originals[0]}[^C1]\n\n{originals[1]}[^C2]"

    def exceed_capacity(request: ModelRequest) -> ModelTurn:
        feedback = json.loads(tool_reply(request, "answer_feedback") or "null")
        assert feedback["issues"][0]["code"] == "quantity_heading_mismatch"
        raise ModelInputTooLarge("model_context_capacity_exhausted",
                                 capacity=ModelInputCapacity(43293, 24576, 65536))

    def folded_candidate(request: ModelRequest) -> ModelTurn:
        reads = [json.loads(message.content_text) for message in request.messages
                 if message.tool_ref == "attachment.read"]
        assert any(item.get("read_with") == "agent.read_context" and not item["content_available"] for item in reads)
        if redeclare:
            return prepare()
        original = next(item["stored_message"] for item in reads if "stored_message" in item)
        return native_tool_turn(("agent.read_context", {"message_index": original, "limit": 120}))

    def reuse_after_navigation(request: ModelRequest) -> ModelTurn:
        assert tool_reply(request, "agent.read_context") and tool_reply(request, "answer_feedback")
        return native_assistant_turn(answer_body)

    def correct_index(request: ModelRequest) -> ModelTurn:
        current = store.runs[run.task_ref]
        original_round = store.rounds[(run.task_ref, 1)]
        assert current.state is TaskState.RUNNING and current.result is None
        assert original_round.state is TaskState.RUNNING and original_round.result is None
        feedback = json.loads(tool_reply(request, "answer_feedback") or "null")
        assert feedback["category"] == "answer_declaration"
        assert [(issue["code"], issue["field"]) for issue in feedback["issues"]] == [
            ("citation_required", "answer")]
        return native_tool_turn(("task.prepare_answer", {"citation_ids": [], "direct_quotes": [], "calculations": []}))

    def correct_empty(request: ModelRequest) -> ModelTurn:
        assert store.runs[run.task_ref].result is None
        feedback = json.loads(tool_reply(request, "task.prepare_answer") or "null")
        assert feedback["issues"][0]["code"] == "citation_required"
        return prepare()

    def deliver(request: ModelRequest) -> ModelTurn:
        assert not request.tools
        preparations = [call for message in request.messages for call in message.tool_calls
                        if call.tool_ref == "task.prepare_answer"]
        assert len(preparations) == 1
        assert json.loads(preparations[0].arguments_json)["citation_ids"] == ["C1", "C2"]
        observed = model_observations(request, "attachment.read")
        assert {(item.citation_id, item.quote) for window in observed for item in window.citations} == {
            (item.citation_id, item.quote) for item in citations}
        assert {(item.source_ref, item.source_version_ref) for window in observed for item in window.sources} == {
            (reference, digest)}
        assert any(window.reading_coverage[0].reached_end for window in observed)
        return native_assistant_turn(answer_body)

    model = ScriptModel(native_tool_turn(("attachment.read", {"attachment_ref": reference})),
        read_tail, prepare(),
        native_assistant_turn("传动效率为76%。[^C1]"), exceed_capacity, folded_candidate,
        *((native_assistant_turn(index_body), correct_index, correct_empty, deliver)
          if redeclare else (reuse_after_navigation,)))
    tool = _AttachmentReadTool(read)
    runner, store, auth, clock, run = await setup_run(model, tool=tool)
    run = store._save_run(run.model_copy(update={"goal": "分析总结文档", "metadata": {
        **run.metadata, "conversation_id": "conversation", "knowledge_mode": "disabled", "attachment_refs": [reference],
        "attachment_catalog": [{"attachment_ref": reference, "filename": "材料.docx", "available": True,
            "media_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}],
    }}))
    result = await runner.run(run)
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert result.result.text == answer_body.replace("[^C1]", "[^1]").replace("[^C2]", "[^2]")
    assert result.result.citations == citations
    assert tool.calls == 2 and result.round.model_calls == len(model.requests) == (10 if redeclare else 7)
    steps = store.journal[run.task_ref]
    capacity_failures = [step for step in steps if step.kind == "model" and step.error_code == "model_input_too_large"]
    assert len(capacity_failures) == 1 and capacity_failures[0].state == "completed"
    rejections = [json.loads(step.result_json)["data"]["output_rejection"] for step in steps
                  if step.kind == "validation" and step.result_json
                  and json.loads(step.result_json).get("status") == "rejected"]
    assert [receipt["issues"][0]["code"] for receipt in rejections] == (
        ["quantity_heading_mismatch", "citation_required"] if redeclare else ["quantity_heading_mismatch"])
    tasks = TaskService(store, runner, auth, clock=clock)
    try:
        reopened = await tasks.read_round(OWNER, run.task_ref, 1)
        latest = await tasks.read_round(OWNER, run.task_ref, None)
    finally:
        await tasks.aclose()
    assert reopened.snapshot.result == latest.snapshot.result == result.result
    assert reopened.snapshot.state is TaskState.COMPLETED and reopened.snapshot.round_number == 1


@pytest.mark.anyio
@pytest.mark.parametrize("selection", (
    "reread_alias", "subset", "other_attachment", "label_alias", "navigation_offset",
    "navigation_question", "navigation_image",
))
async def test_uncited_attachment_rewrites_keep_one_rejection_identity(selection: str) -> None:
    """已有来源的调序、子集、标签、续读参数和同文重读，都没有修正正文零采用的问题。"""
    reference, digest = "01940000-0000-7000-8000-000000000001", "a" * 64
    other_ref = "01940000-0000-7000-8000-000000000002"
    binding = AttachmentSourceBinding(conversation_id="conversation", attachment_ref=reference, content_digest=digest)
    sources = tuple(replace(CITATION, citation_id=f"C{index}", source_ref=reference,
        source_version_ref=digest, quote=text, locator=f"第 {index} 段")
        for index, text in enumerate(("已完成条件核验。", "实施前须完成审批。"), 1))
    aliases = tuple(replace(source, citation_id=f"alias{index}", source_label="材料的公开名称")
                    for index, source in enumerate(sources, 1))
    navigation_options: dict[str, dict[str, JsonValue]] = {
        "navigation_offset": {"offset": 1}, "navigation_question": {"question": "请解释图形趋势。"},
        "navigation_image": {"image": 2}}
    navigation = navigation_options.get(selection, {})
    reread = selection == "reread_alias" or bool(navigation)
    reads = 0

    async def read(context: TaskToolContext) -> TaskObservation:
        nonlocal reads
        reads += 1
        if selection == "other_attachment" and reads == 2:
            return TaskObservation(tool_ref="attachment.read", status="success", text="另一份材料。",
                source_bindings=(replace(binding, attachment_ref=other_ref, content_digest="b" * 64),),
                data={"attachment_ref": other_ref}, citations=(replace(sources[0], citation_id="other",
                    source_ref=other_ref, source_version_ref="b" * 64),))
        request = navigation if reads > 1 else {}
        return TaskObservation(tool_ref="attachment.read", status="success", text="材料见引用。",
            source_bindings=(binding,), data={"attachment_ref": reference, "offset": request.get("offset", 0),
                "next_read": {"attachment_ref": reference, "page": 1, "offset": 2,
                              "image": request.get("image", 1), "question": request.get("question")}},
            citations=(*sources, *aliases) if selection == "label_alias" else sources if reads == 1 else tuple(
                replace(source, citation_id=f"alias{index}") for index, source in enumerate(sources, 1)))

    declarations = {
        "subset": (("C1", "C2"), ("C1",), ("C2",)),
        "other_attachment": (("C1",), ("other",), ("C2",)),
        "label_alias": (("C1", "C2"), ("alias1", "alias2"), ("C1", "C2")),
    }.get(selection, (("C1", "C2"), ("C2", "C1"), ("alias1", "alias2")))
    model = ScriptModel(native_tool_turn(("attachment.read", {"attachment_ref": reference})),
        *((native_tool_turn(("attachment.read", {"attachment_ref": other_ref})),)
          if selection == "other_attachment" else ()),
        task_answer_turns(TaskFinish(answer='{"stored_message":17,"sha256":"first"}',
                                    citation_ids=declarations[0])),
        task_answer_turns(TaskFinish(answer='{"stored_message":29,"sha256":"second"}',
                                    citation_ids=declarations[1])),
        *((native_tool_turn(("attachment.read", {"attachment_ref": reference, **navigation})),) if reread else ()),
        task_answer_turns(TaskFinish(answer='{"stored_message":31,"sha256":"third"}',
                                    citation_ids=declarations[2])),
        task_answer_turns(TaskFinish(answer="已完成条件核验。[^C1]", citation_ids=("C1",))))
    tool = _AttachmentReadTool(read)
    runner, store, _, _, run = await setup_run(model, tool=tool)
    references = [reference, other_ref] if selection == "other_attachment" else [reference]
    run = store._save_run(run.model_copy(update={"metadata": {**run.metadata,
        "conversation_id": "conversation", "attachment_refs": references}}))
    result = await runner.run(run)
    receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                for step in store.journal[run.task_ref] if step.kind == "validation" and step.result_json
                and json.loads(step.result_json).get("status") == "rejected"]
    assert [receipt["consecutive_count"] for receipt in receipts] == [1, 2, 3]
    assert len({receipt["signature"] for receipt in receipts}) == 1
    assert all([issue["code"] for issue in receipt["issues"]] == ["citation_required"] for receipt in receipts)
    assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
    assert result.result is None and store.rounds[(run.task_ref, 1)].result is None
    expected_reads = 2 if reread or selection == "other_attachment" else 1
    assert tool.calls == expected_reads and result.round.model_calls == len(model.requests) == 6 + expected_reads


@pytest.mark.anyio
@pytest.mark.parametrize("new_evidence", (False, True), ids=("body_correction", "new_evidence"))
async def test_uncited_attachment_can_complete_after_correction_or_new_evidence(new_evidence: bool) -> None:
    """正文补上原脚注即可交付；读到新事实后，同一失败计数重新开始。"""
    reference, digest = "01940000-0000-7000-8000-000000000001", "a" * 64
    binding = AttachmentSourceBinding(conversation_id="conversation", attachment_ref=reference, content_digest=digest)
    sources = tuple(replace(CITATION, citation_id=f"C{index}", source_ref=reference,
        source_version_ref=digest, quote=text, locator=f"第 {index} 段")
        for index, text in enumerate(("已完成条件核验。", "实施前须取得书面授权。"), 1))
    reads = 0

    async def read(context: TaskToolContext) -> TaskObservation:
        nonlocal reads
        source = sources[reads]
        reads += 1
        return TaskObservation(tool_ref="attachment.read", status="success", text=source.quote or "",
            source_bindings=(binding,), data={"attachment_ref": reference}, citations=(source,))

    selected = sources[1 if new_evidence else 0]
    model = ScriptModel(native_tool_turn(("attachment.read", {"attachment_ref": reference})),
        task_answer_turns(TaskFinish(answer='{"stored_message":17}', citation_ids=("C1",))),
        task_answer_turns(TaskFinish(answer='{"stored_message":29}', citation_ids=("C1",))),
        *((native_tool_turn(("attachment.read", {"attachment_ref": reference, "offset": 1})),
           task_answer_turns(TaskFinish(answer='{"stored_message":31}', citation_ids=("C1",))))
          if new_evidence else ()),
        task_answer_turns(TaskFinish(answer=f"{selected.quote}[^{selected.citation_id}]",
                                    citation_ids=(selected.citation_id,))))
    tool = _AttachmentReadTool(read)
    runner, store, _, _, run = await setup_run(model, tool=tool)
    run = store._save_run(run.model_copy(update={"metadata": {**run.metadata,
        "conversation_id": "conversation", "attachment_refs": [reference]}}))
    result = await runner.run(run)
    receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                for step in store.journal[run.task_ref] if step.kind == "validation" and step.result_json
                and json.loads(step.result_json).get("status") == "rejected"]
    assert [receipt["consecutive_count"] for receipt in receipts] == ([1, 2, 1] if new_evidence else [1, 2])
    assert len({receipt["signature"] for receipt in receipts}) == 1
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert result.result.text == f"{selected.quote}[^1]" and result.result.citations == (selected,)
    assert store.rounds[(run.task_ref, 1)].result == result.result
    assert tool.calls == (2 if new_evidence else 1)
    assert result.round.model_calls == len(model.requests) == (10 if new_evidence else 7)


def test_literal_quantities_use_original_positions_without_identifier_or_unit_inference() -> None:
    """编号、否定、条件、无单位数字和待核实的数值均不能生成可用的操作数。"""
    value = "批号 AF-30、ZK73，样号 306。若有12张。并非7张。尚未确认3张。净重2.30kg，入库1,200个。"
    assert [(value[a:b], number, unit) for a, b, number, unit in literal_quantities(value)] == [
        ("2.30kg", "2.3", "kg"), ("1,200个", "1200", "个")]
    assert not list(literal_quantities("AB-27张。0027XYZ。三成。2026年2月1日。"))


@pytest.mark.anyio
async def test_document_text_uses_cited_operands_and_preserves_its_access_binding() -> None:
    """同一原文段内可按位置区分数量，算式与原始附件共用访问依赖，辅助解析不能参与计算。"""
    ref = "01940000-0000-7000-8000-000000000011"
    file = AttachmentData(attachment_ref=ref, conversation_id="conversation", filename="清单.pdf",
        media_type="application/pdf", size_bytes=1, sha256="a" * 64, state="attached", expires_at=None)
    files = Mock(get=AsyncMock(return_value=file), chunks=Mock(return_value=None))
    reading = AttachmentReading((
        DocumentPassage("甲组领用23张，乙组领用14张。", {"page": 1}),
        DocumentPassage("推测为49张", {"method": "visual"}, verbatim=False),
        DocumentPassage("估计为37张", {"method": "auxiliary"}, verbatim=False),
    ), window_passage_count=3)
    tool = AttachmentTool(files, Mock(read=AsyncMock(return_value=reading)))
    context = TaskToolContext("task", "read", OWNER, (ref,), datetime.now(UTC),
                              conversation_id=file.conversation_id,
                              attachments=AttachmentSelection(approved=(ref,),
                                  versions=((ref, file.sha256 or ""),)))
    observation = await tool.execute({"attachment_ref": ref}, context)
    facts = observation.data["numeric_facts"]
    assert isinstance(facts, list) and len(facts) == 2
    assert model_observation(observation).data["numeric_facts"] == facts
    refs = [r["fact_ref"] for r in facts if isinstance(r, dict)]
    assert refs == ["read:text_1_4", "read:text_1_12"]
    calc = await CalculatorTool().execute({"operation": "subtract", "decimal_places": 0, "operands": [
        {"fact_ref": ref} for ref in refs]}, replace(context, step_ref="calc", observations=(observation,)))
    assert calc.status == "success" and calc.source_bindings == observation.source_bindings
    assert calc.calculations[0].value == "9" and calc.calculations[0].unit == "张"
    assert calc.calculations[0].citation_ids == (observation.citations[0].citation_id,)
