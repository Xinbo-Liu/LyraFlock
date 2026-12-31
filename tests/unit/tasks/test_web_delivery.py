"""从真实来源页收据验证网页引文、历史隔离、受控缺口和终态复核。"""

import asyncio
from dataclasses import replace
from hashlib import sha256
from unittest.mock import Mock

import pytest
from pydantic import JsonValue

from agent_contracts.foundation.strict_json import canonical_json_bytes
from agent_contracts.plugins.source_result import SOURCE_RESULT_CONTRACT
from agent_contracts.runtime.native_model import MessageRole, ModelMessage
from agent_contracts.tasks.models import AnswerCheck, ResultPayload, TaskDirectQuote, TaskFinish, TaskObservation
from agent_contracts.tasks.outputs import markdown_output
from agent_contracts.tasks.sources import PluginResultSourceBinding
from agent_runtime.state import RuntimeJob
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.models import TaskStep
from app.application.tasks.observation_projection import model_observation
from app.application.tasks.result_evidence import result_evidence_page, result_page_receipt
from app.application.tasks.runtime_answers import RuntimeAnswers
from app.application.tasks.runtime_evidence import RuntimeEvidence
from app.application.tasks.runtime_journal import ApplicationRuntimeJournal
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.web_authorization import WebGrant, WebSelection, WebTaskStore
from app.application.tasks.web_delivery import (
    TABLE_WEB_NOTICE,
    WebDelivery,
    quoted_blocks,
    verify_stored_web_outcome,
    verify_web_outcome,
)
from tests.unit.tasks.support import CITATION, ScriptModel, setup_run

_WEB = WebDelivery("task_test", "docs.example.com")
_PATH = ("data", "pages", 0, "text")
_FACT = "标准版提供两个接口。"
_SELECTION = WebSelection(grant_ref="grant", policy_ref="policy", provider="Tavily", mode="review",
                          site_ref="docs", host=_WEB.host, plugin_revision=1)


def _read(text: str = _FACT, *, start: int = 0, limit: int = 4000,
          truncated: bool = False) -> tuple[TaskObservation, TaskObservation]:
    """用同一已采用的完整快照生成模型真实可见的分段回执。"""
    url = "https://docs.example.com/standard"
    value: JsonValue = {"data": {"candidates": [], "pages": [{"url": url, "text": text, "truncated": truncated,
        "queried_at": "2026-01-12T08:00:01+00:00", "extraction": "tavily_raw_content",
        "query_index": 0, "title": "规格"}]},
        "sources": [{"title": "规格", "source_url": url, "path": list(_PATH),
                     "segments": [[0, len(text), "original"]]}]}
    binding = PluginResultSourceBinding(result_ref="result_a", task_ref=_WEB.task_ref, step_ref="step_a",
        plugin_id="lyra_web", tool_ref="web.search", operation_id="search", contract_ref=SOURCE_RESULT_CONTRACT,
        binding_identity="binding", content_digest=sha256(canonical_json_bytes(value)).hexdigest(),
        queried_at="2026-01-12T08:00:00+00:00")
    payload = ResultPayload(result_ref=binding.result_ref, operation_id="search",
                            contract_ref=SOURCE_RESULT_CONTRACT, value=value)
    original = TaskObservation(tool_ref="web.search", status="success", text="已保存网页", observation_ref="step_a",
        source_bindings=(binding,), result_payload=payload, source_refs=(binding.result_ref,),
        data={"plugin_id": "lyra_web", "result_status": "success"})
    page = result_evidence_page(original, data_path=_PATH, start=start, limit=limit, observation_ref="step_b")
    assert page
    return original, result_page_receipt(page)


def _quote(page: TaskObservation, text: str = _FACT) -> TaskFinish:
    """按本页引文登记来源，使用实际工具返回的不可猜测引用号。"""
    ref = page.citations[0].citation_id
    quotes = (TaskDirectQuote(citation_id=ref, text=text),)
    return TaskFinish(answer=quoted_blocks(quotes), citation_ids=(ref,), direct_quotes=quotes)


def test_web_delivery_uses_actual_utf8_page_and_removes_unverified_claims() -> None:
    observations = _read("上一行。\n" + _FACT, start=5)
    decision = _quote(observations[1])
    answer, issues = asyncio.run(validate_task_answer(
        replace(decision, answer=decision.answer + "\n\n因此一定支持新协议。"),
        observations=observations, is_root=True, web=_WEB))
    assert answer and not issues and not answer.partial_reason
    assert answer.text == f"- “{_FACT}” [^1]"
    assert answer.citations == observations[1].citations
    assert "08:00:01" in answer.citations[0].locator and "tavily_raw_content" in answer.citations[0].locator
    _, _, _, _, run = asyncio.run(setup_run(ScriptModel()))
    run = run.model_copy(update={"metadata": {"web_selection_v1": _SELECTION.model_dump()}})
    verify_web_outcome(run, answer, observations)
    with pytest.raises(ValueError, match="web_source_mismatch"):
        verify_web_outcome(run, answer, observations[:1])
    with pytest.raises(ValueError, match="web_question_report_forbidden"):
        verify_web_outcome(run, answer, (), question=True)


@pytest.mark.parametrize("change", ["另一任务", "另一网站", "改页范围", "换快照", "无实际回读"])
def test_web_delivery_rejects_forged_receipts(change: str) -> None:
    original, page = _read()
    scope = _WEB
    if change == "另一任务":
        scope = replace(_WEB, task_ref="task_another")
    elif change == "另一网站":
        scope = replace(_WEB, host="other.example.com")
    elif change == "改页范围":
        window = page.data["result_page"]
        assert isinstance(window, dict)
        window["start"] = 1
    elif change == "换快照":
        original, _ = _read("另一版。")
    else:
        page = replace(page, source_bindings=(), reread_of=None)
    answer, issues = asyncio.run(validate_task_answer(_quote(page), observations=(original, page),
                                                     is_root=True, web=scope))
    assert answer is None and issues[0].code == "web_quote_invalid"


@pytest.mark.parametrize(("text", "quote", "truncated"), [
    ("非" + _FACT, _FACT, False), ("只适用于旧版本", "只适用于旧版本", True),
    ("[下载](https://example.com)。", "[下载](https://example.com)。", False),
    ("本机~~不~~支持。", "本机~~不~~支持。", False),
    ("本机支持 &#x31; 个。", "本机支持 &#x31; 个。", False),
])
def test_web_delivery_rejects_half_sentence_and_active_markup(text: str, quote: str, truncated: bool) -> None:
    original, page = _read(text, truncated=truncated)
    answer, issues = asyncio.run(validate_task_answer(_quote(page, quote), observations=(original, page),
                                                     is_root=True, web=_WEB))
    assert answer is None and issues[0].code == "web_quote_invalid"


def test_missing_check_remains_visible_with_an_adopted_web_quote() -> None:
    observations = _read()
    decision = replace(_quote(observations[1]), checks=(AnswerCheck(name="接口", quotes=(0,)),
                                                        AnswerCheck(name="协议", quotes=())))
    answer, issues = asyncio.run(validate_task_answer(decision, observations=observations, is_root=True, web=_WEB,
                                                     user_statements=("请核对接口和协议。",)))
    assert answer and not issues and answer.partial_reason == "evidence_incomplete"
    assert "尚未核实协议" in answer.text and _FACT in answer.text
    _, _, _, _, run = asyncio.run(setup_run(ScriptModel()))
    run = run.model_copy(update={"metadata": {"web_selection_v1": _SELECTION.model_dump()}})
    verify_web_outcome(run, answer, observations)
    hidden = replace(answer, outputs=(markdown_output(answer.text.split("\n\n")[0]),))
    with pytest.raises(ValueError, match="web_missing_gap"):
        verify_web_outcome(run, hidden, observations)
    forged = replace(answer, outputs=(markdown_output(answer.text + "\n\n肯定兼容。"),))
    with pytest.raises(ValueError, match="web_unverified_statement"):
        verify_web_outcome(run, forged, observations)


def test_web_read_receipt_must_target_the_exact_model_body_path() -> None:
    original, _ = _read()
    page = result_evidence_page(original, data_path=("data", "pages"), start=0, limit=1,
                                observation_ref="step_user")
    assert page and page.citations
    receipt = result_page_receipt(page)
    answer, issues = asyncio.run(validate_task_answer(
        _quote(receipt), observations=(original, receipt), is_root=True, web=_WEB))
    assert not answer and issues[0].code == "web_quote_invalid"


@pytest.mark.parametrize(("reason", "complete"), [
    ("web_stopped", False), ("web_skipped", False), ("web_local_only", False),
    ("web_stopped", True), ("web_finished", True),
])
def test_visual_replay_requires_local_scope_and_discloses_gap(reason: str, complete: bool) -> None:
    """用户停止联网后仅交付附件已识别部分，恢复也须从原图回执重建。"""
    from app.application.answers.visual_evidence import visual_body, visual_readings
    from tests.unit.answers.test_visual_evidence import _receipt

    event = _receipt()
    if not complete:
        event = replace(event, data={**event.data, "images": {"total": 3}})
    citation, = event.citations
    declaration = TaskFinish(answer=".", citation_ids=(citation.citation_id,))
    decision = replace(declaration, answer=visual_body(declaration, visual_readings((event,))))
    answer, issues = asyncio.run(validate_task_answer(
        decision, observations=(event,), is_root=True, attachment_refs=(citation.source_ref,),
        web=replace(_WEB, reason=reason)))
    assert answer and not issues and citation.interpretation
    _, _, _, _, run = asyncio.run(setup_run(ScriptModel()))
    run = run.model_copy(update={"metadata": {"web_selection_v1": _SELECTION.model_dump()}})
    verify_web_outcome(run, answer, (event,), reason=reason)
    if reason == "web_finished":
        assert not answer.citations and citation.interpretation not in answer.text and answer.partial_reason
        return
    assert answer.citations == event.citations and citation.interpretation in answer.text
    assert answer.partial_reason == (None if complete else "visual_incomplete")
    assert "停止后续网页检索" in answer.text
    if not complete:
        assert "图片中仍有内容未核实。" in answer.text
        hidden = replace(answer, outputs=(markdown_output(answer.text.replace("图片中仍有内容未核实。", "")),))
        with pytest.raises(ValueError):
            verify_web_outcome(run, hidden, (event,), reason=reason)
    changed = answer.text.replace(citation.interpretation, "未核实的位置。")
    with pytest.raises(ValueError):
        verify_web_outcome(run, replace(answer, outputs=(markdown_output(changed),)), (event,), reason=reason)
    with pytest.raises(ValueError):
        verify_web_outcome(run, answer, (replace(event, source_bindings=()),), reason=reason)
    with pytest.raises(ValueError):
        verify_web_outcome(run, answer, (event,), reason="web_finished")


@pytest.mark.parametrize(("goal", "reason"), [
    ("请查 YS-51 的高度。", "web_stopped"),
    ("请查 YS-51 的读数。", None),
])
def test_web_table_replay_requires_the_original_cell_layout_and_gap(goal: str, reason: str | None) -> None:
    from app.application.answers.citations import quote_body
    from app.application.answers.table_evidence import TableSelection, selected_cells
    from tests.unit.answers.test_table_evidence import _record

    observations = (_record(),)
    quotes = selected_cells((TableSelection("C1", ("A7", "C7")),), observations)
    decision = TaskFinish(answer=quote_body(quotes), citation_ids=("C1",), direct_quotes=quotes)
    answer, issues = asyncio.run(validate_task_answer(
        decision, observations=observations, is_root=True, web=replace(_WEB, reason=reason), user_statements=(goal,)))
    assert answer and not issues
    _, _, _, _, run = asyncio.run(setup_run(ScriptModel()))
    run = run.model_copy(update={"goal": goal, "metadata": {"web_selection_v1": _SELECTION.model_dump()}})
    verify_web_outcome(run, answer, observations, reason=reason)
    if reason:
        assert not answer.partial_reason and "已按你的选择" in answer.text
    else:
        assert answer.partial_reason and TABLE_WEB_NOTICE in answer.text and "多列无法区分" in answer.text
        hidden = replace(answer, outputs=(markdown_output(answer.text.replace(answer.limitations[0], "")),))
        with pytest.raises(ValueError, match="web_missing_gap"):
            verify_web_outcome(run, hidden, observations)
    forged = replace(answer, outputs=(markdown_output("另加未经核实的结论。"),))
    with pytest.raises(ValueError, match="web_unverified_statement"):
        verify_web_outcome(run, forged, observations, reason=reason)


def test_web_and_internal_statements_keep_separate_footnotes_and_knowledge_obligation() -> None:
    original, page = _read()
    description = "采购型号为标准版。"
    internal = TaskObservation(tool_ref="knowledge.read", status="success", text="清单",
        citations=(replace(CITATION, quote=description),))
    quotes = _quote(internal, description).direct_quotes + _quote(page).direct_quotes
    decision = TaskFinish(answer=quoted_blocks(quotes), direct_quotes=quotes,
                          citation_ids=tuple(q.citation_id for q in quotes))
    answer, issues = asyncio.run(validate_task_answer(decision, observations=(internal, original, page),
        is_root=True, web=_WEB, knowledge_required=True, knowledge_citation_ids=frozenset({CITATION.citation_id})))
    assert answer and not issues and answer.partial_reason is None
    assert answer.text == f"- “{description}” [^1]\n\n- “{_FACT}” [^2]"
    missing, issues = asyncio.run(validate_task_answer(_quote(page), observations=(internal, original, page),
        is_root=True, web=_WEB, knowledge_required=True, knowledge_citation_ids=frozenset({CITATION.citation_id})))
    assert missing is None and issues[0].code == "knowledge_evidence_required"


@pytest.mark.parametrize("tool", ["knowledge.read", "attachment.read"])
def test_web_comparison_cannot_omit_negation_from_internal_text(tool: str) -> None:
    original, page = _read()
    internal = TaskObservation(tool_ref=tool, status="success", text="产品文档",
        citations=(replace(CITATION, quote="本机不支持新协议。"),))
    quotes = _quote(internal, "支持新协议。").direct_quotes + _quote(page).direct_quotes
    decision = TaskFinish(answer=quoted_blocks(quotes), direct_quotes=quotes,
                          citation_ids=tuple(q.citation_id for q in quotes))
    answer, issues = asyncio.run(validate_task_answer(
        decision, observations=(internal, original, page), is_root=True, web=_WEB))
    assert answer is None and issues[0].code == "web_quote_invalid"


def test_knowledge_alone_cannot_discharge_web_obligation_and_skip_preserves_independent_local_answer() -> None:
    observation = TaskObservation(tool_ref="knowledge.read", status="success", text="本地文档",
                                  citations=(replace(CITATION, quote=_FACT),))
    decision = _quote(observation)
    partial, issues = asyncio.run(validate_task_answer(decision, observations=(observation,), is_root=True, web=_WEB))
    assert partial and not issues and partial.partial_reason == "evidence_incomplete"
    assert "不能确认所问的外部事实" in partial.text and _FACT in partial.text
    local, issues = asyncio.run(validate_task_answer(decision, observations=(observation,), is_root=True,
                                                     web=replace(_WEB, reason="web_skipped")))
    assert local and not issues and not local.partial_reason
    assert _FACT in local.text and "停止后续网页检索" in local.text
    _, _, _, _, run = asyncio.run(setup_run(ScriptModel()))
    run = run.model_copy(update={"metadata": {"web_selection_v1": _SELECTION.model_dump()}})
    with pytest.raises(ValueError, match="web_evidence_required"):
        verify_web_outcome(run, local, (observation,), reason="web_finished")
    store = Mock(spec=WebTaskStore)
    store.web_status.return_value = WebGrant(selection=_SELECTION, phase="closed", round_number=1,
        revision=1, web_revision=2, requests=0, pages=0, reason="web_skipped")
    asyncio.run(verify_stored_web_outcome(store, run, local, (observation,)))
    store.web_status.assert_awaited_once_with(run.owner, run.task_ref)

    limited, issues = asyncio.run(validate_task_answer(
        replace(decision, limitations=("还需更多依据。",)), observations=(observation,), is_root=True,
        web=replace(_WEB, reason="web_skipped")))
    assert limited and not issues and limited.partial_reason
    asyncio.run(verify_stored_web_outcome(store, run, limited, (observation,)))


def test_missing_page_can_receive_one_read_hint_then_only_a_controlled_gap() -> None:
    original, _ = _read()
    decision = TaskFinish(answer="产品一定兼容。", limitations=("供应商肯定支持。",))
    answer, issues = asyncio.run(validate_task_answer(decision, observations=(original,), is_root=True,
                                                     web=replace(_WEB, correctable=True)))
    assert answer is None and issues[0].code == "web_read_required"
    answer, issues = asyncio.run(validate_task_answer(decision, observations=(original,), is_root=True, web=_WEB))
    assert answer and not issues and answer.partial_reason == "evidence_incomplete"
    assert "尚未读到" in answer.text and "肯定支持" not in str(answer) and "一定兼容" not in answer.text


def test_table_only_notice_does_not_trigger_a_search_or_claim_completion() -> None:
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer=TABLE_WEB_NOTICE), observations=(), is_root=True, web=replace(_WEB, correctable=True)))
    assert answer and not issues and answer.partial_reason == "evidence_incomplete"
    assert TABLE_WEB_NOTICE in answer.text and "尚未核实" in answer.text


def test_dense_web_page_shrinks_once_and_carries_the_successful_window_forward() -> None:
    text = "共有 123 个端口。\n" * 600
    original, receipt = _read(text, limit=16000)
    first = result_evidence_page(original, data_path=_PATH, start=0, limit=4000, observation_ref="step_b")
    assert first and result_page_receipt(first) == receipt
    window = model_observation(first).data["result_page"]
    assert isinstance(window, dict) and window["has_more"] is True
    limit = window["limit"]
    assert type(limit) is int and 0 < limit < 4000 and window["end_exclusive"] == limit
    assert window["next"] == {"observation_ref": "step_a", "component": "result",
                              "data_path": list(_PATH), "start": limit, "limit": limit}
    second = result_evidence_page(original, data_path=_PATH, start=limit, limit=limit, observation_ref="step_c")
    assert second and first.data["value"] == text[:limit] and second.data["value"] == text[limit:2 * limit]
    assert first.citations[0].citation_id != second.citations[0].citation_id


def test_first_fragment_is_not_published_and_persisted_feedback_limits_correction() -> None:
    _, store, _, clock, run = asyncio.run(setup_run(ScriptModel()))
    run = run.model_copy(update={"metadata": {"web_selection_v1": _SELECTION.model_dump()}})
    journal = ApplicationRuntimeJournal(store, run, (), clock, catalog=TaskToolBindings(()).catalog)
    journal.active_models["root"] = "model_step"
    evidence = RuntimeEvidence(journal)
    runtime = RuntimeAnswers(journal, evidence, None)
    job = RuntimeJob("root", run.goal, (ModelMessage(role=MessageRole.USER, content_text=run.goal),))

    async def unexpected_release() -> None:
        raise AssertionError("未经查证的片段不应进入发布流程")

    asyncio.run(runtime.receive_content(job, "尚未核实的文本。" * 100, unexpected_release))
    grant = WebGrant(selection=_SELECTION, phase="ready", round_number=1, revision=1,
                     web_revision=1, requests=0, pages=0)
    assert evidence.web_delivery(grant, ()).correctable
    rejection = runtime.reject(job, "assistant.text", {}, category="answer_declaration",
        issues=[{"code": "web_read_required", "field": "direct_quotes"}], message="请补查原句。")
    journal.steps.append(TaskStep(task_ref=run.task_ref, step_ref="validation", sequence=1,
        kind="validation", state="completed", round_number=1, created_at=clock(), updated_at=clock(),
        input_json="{}", result_json=rejection.record_json))
    assert not evidence.web_delivery(grant, ()).correctable
