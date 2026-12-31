"""普通核查事项与其逐字出处、当前主体和未核范围。"""

from collections.abc import Mapping
from dataclasses import replace

import pytest

from agent_contracts.tasks.models import (
    AnswerCheck,
    TaskAnswer,
    TaskAnswerDeclaration,
    TaskCalculation,
    TaskDirectQuote,
    TaskFinish,
    TaskObservation,
    TaskValidationIssue,
)
from agent_contracts.tasks.outputs import markdown_output
from app.application.answers.checks import checked_answer, verify_checks
from app.application.answers.evidence import AnswerEvidence
from app.application.answers.policy import AnswerPolicy
from app.application.answers.request_items import requested_items
from app.application.tasks.answer_validation import validate_task_answer
from tests.unit.tasks.support import CITATION


def declaration(checks: Mapping[str, tuple[int, ...]], *texts: str) -> TaskAnswerDeclaration:
    quotes = tuple(TaskDirectQuote(citation_id=f"C{index}", text=text) for index, text in enumerate(texts, start=1))
    return TaskAnswerDeclaration(citation_ids=tuple(q.citation_id for q in quotes), direct_quotes=quotes,
                                 checks=tuple(AnswerCheck(name=name, quotes=refs) for name, refs in checks.items()))


@pytest.mark.parametrize("question", [
    "YS-51 实际采集用了多少秒，存在哪里？", "上个月支出了多少元，转给谁？", "旅客去了哪里，买过什么？",
])
def test_action_questions_do_not_invent_literal_field_names(question: str) -> None:
    assert not requested_items((question,))
    fields = requested_items((question + "北岸大学的距离是多少米？湿度呢？",))
    assert [item.name for item in fields] == ["北岸大学的距离", "湿度"]


@pytest.mark.parametrize("subject", ("北岸大学", "博物馆", "沿海医院", "A-5", "北岸公司"))
@pytest.mark.parametrize("filler", ("", "具体"))
@pytest.mark.anyio
async def test_user_item_must_bind_its_own_whole_sentence(subject: str, filler: str) -> None:
    name = subject + "的距离"
    goal = (f"{name}{filler}是多少米？湿度呢？",)
    quote = f"{name}为25米。"
    decision = declaration({name: (0,), "湿度": ()}, quote)
    whole = checked_answer(decision, goal)
    assert isinstance(whole, TaskFinish)
    source = replace(CITATION, quote=quote)
    seen = (TaskObservation(tool_ref="archive.read", status="success", text="已读", citations=(source,)),)
    result, issues = await validate_task_answer(whole, observations=seen, is_root=True, user_statements=goal)
    assert result and not issues and result.direct_quotes == decision.direct_quotes
    assert result.citations == (source,) and result.limitations == ("尚未核实湿度。",)
    assert quote in result.text and result.text.count("尚未核实湿度。") == 1


@pytest.mark.parametrize(("name", "index", "witness", "code"), [
    ("温度", 0, "温度为25摄氏度。", "check_outside_request"),
    ("A-5", 0, "A-50 开放。", "check_source_missing"),
    ("A-5", 0, "A-5 开放。", "check_source_missing"),
    ("A-5", 1, "试用期内 A-5 开放。", "check_quote_unknown"),
    ("A-5", 0, "B-2 已关闭。", "check_source_missing"),
])
def test_unsupported_check_cannot_borrow_a_value_or_lose_a_condition(
    name: str, index: int, witness: str, code: str,
) -> None:
    statement = "试用期内 A-5 开放。A-50 开放。B-2 已关闭。"
    issue = verify_checks(declaration({name: (index,)}, witness), ("A-5 是否开放？",),
                          {"C1": replace(CITATION, quote=statement)})
    assert issue and issue.code == code


@pytest.mark.anyio
async def test_matching_field_does_not_replace_the_required_reading_or_calculator() -> None:
    original = "已签发。"
    reference = replace(CITATION, quote=original)
    read = TaskObservation(tool_ref="archive.read", status="success", text="已读", citations=(reference,))
    for observation in (replace(read, status="unavailable"), replace(read, citations=()),
                        replace(read, citations=(replace(reference, requires_context=True),))):
        claim = checked_answer(declaration({"签发": (0,)}, original), ("签发",))
        assert isinstance(claim, TaskFinish)
        result, issues = await validate_task_answer(claim, observations=(observation,), is_root=True,
                                                    user_statements=("签发",))
        assert result is None and issues
    claim = TaskFinish(answer=original + "[^C1]", citation_ids=("C1",), calculations=(
        TaskCalculation(calculation_ref="not-recorded", value="20", unit="件"),))
    result, issues = await validate_task_answer(claim, observations=(read,), is_root=True)
    assert result is None and issues[0].code == "calculation_unknown"


@pytest.mark.parametrize("changed", ("same", "space", "source", "version", "locator", "sheet", "row",
                                     "digest", "content", "summary", "unavailable", "conflicting"))
def test_prior_quote_is_usable_only_with_fresh_unambiguous_evidence(changed: str) -> None:
    old = replace(CITATION, space_ref="workshop", source_label="原记录", quote="采样距离为24厘米。",
                  sheet="观察", row=3, content_digest="a" * 64)
    quote = TaskDirectQuote(citation_id=old.citation_id, text=old.quote or "")
    previous = TaskAnswer(outputs=(markdown_output(quote.text + "[^1]"),), citations=(old,), direct_quotes=(quote,))
    policy = AnswerPolicy.from_statements(("核对采样距离。", "请继续。"), previous_report=previous)
    item = replace(old, citation_id="fresh")
    modified = {
        "space": replace(item, space_ref="lab"), "source": replace(item, source_ref="replacement"),
        "version": replace(item, source_version_ref="v2"), "locator": replace(item, locator="page B"),
        "sheet": replace(item, sheet="外场"), "row": replace(item, row=4),
        "digest": replace(item, content_digest="b" * 64), "content": replace(item, quote="采样距离为23厘米。"),
        "summary": replace(item, requires_context=True),
    }.get(changed, item)
    read = TaskObservation(tool_ref="archive.read", status="success", text="已读", citations=(modified,))
    records: tuple[TaskObservation, ...] = (read,)
    if changed == "conflicting":
        records = (read, replace(read, citations=(replace(modified, source_version_ref="conflict"),)))
    elif changed == "unavailable":
        records = (replace(read, status="unavailable"),)
    verified = policy.review(AnswerEvidence.read(records)).previous_quotes
    assert verified == ((replace(quote, citation_id=item.citation_id),) if changed == "same" else ())


def test_overlong_checked_answer_returns_actionable_field_feedback() -> None:
    decision = declaration({"设备说明": (0, 1, 2, 3)}, *(("设备说明" * 4_000,) * 4))
    issue = checked_answer(decision, ())
    assert isinstance(issue, TaskValidationIssue) and (issue.code, issue.field) == ("answer_too_long", "direct_quotes")


@pytest.mark.anyio
@pytest.mark.parametrize("goal", [
    "写一个故事，列出地点和人物。", "翻译这两句话：距离是多少？湿度呢？",
    "示例：列出地址和电话。", "请润色“北岸大学的距离是多少米？湿度呢？”",
    "> 预算是多少？日期呢？\n\n把这两句话改写得更自然。", "核对这段代码。\n\n~~~\n列出甲和乙。\n~~~",
])
async def test_examples_and_writing_do_not_require_fact_checks(goal: str) -> None:
    answer, issues = await validate_task_answer(TaskFinish(answer="这里是改写后的正文。"),
                                                observations=(), is_root=True, user_statements=(goal,))
    assert answer and not issues and not answer.partial_reason and not answer.limitations


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["unavailable", "rejected", "needs_input", "ambiguous"])
async def test_no_evidence_preview_for_a_blocked_read_or_unresolved_choice(status: str) -> None:
    observations = {
        "unavailable": TaskObservation(tool_ref="knowledge.read", status="unavailable", text="依赖不可用"),
        "rejected": TaskObservation(tool_ref="knowledge.read", status="rejected", text="拒绝访问"),
        "needs_input": TaskObservation(tool_ref="knowledge.read", status="needs_input", text="需要选择"),
        "ambiguous": TaskObservation(tool_ref="knowledge.search", status="success", text="存在同号记录",
                                     data={"query_status": "disambiguation_required"}),
    }
    answer, issues = await validate_task_answer(TaskFinish(answer="尚未核实预算和日期。"),
                                                observations=(observations[status],), is_root=True,
                                                user_statements=("列出预算和日期。",))
    expected = "answer_source_unavailable" if status in {"unavailable", "rejected"} else "answer_scope_ambiguous"
    assert answer is None and issues[0].code == expected


@pytest.mark.anyio
@pytest.mark.parametrize("scope", ["湿度可作为补充", "不要湿度", "撤回湿度这一项，只要距离"])
async def test_old_empty_declarations_do_not_force_cancelled_or_optional_work(scope: str) -> None:
    goal = ("北岸大学的距离是多少米？湿度呢？", scope)
    text = "北岸大学的距离为25米。"
    source = replace(CITATION, quote=text)
    seen = (TaskObservation(tool_ref="archive.read", status="success", text="已读", citations=(source,)),)
    decision = checked_answer(declaration({"距离": (0,), "湿度": ()}, text), goal)
    assert isinstance(decision, TaskFinish)
    answer, issues = await validate_task_answer(decision, observations=seen, is_root=True, user_statements=goal)
    assert answer and not issues and not answer.partial_reason and "湿度" not in answer.text
    assert text in answer.text and not answer.limitations


@pytest.mark.anyio
@pytest.mark.parametrize("delivery", ["complete", "reverse", "missing", "mixed", "partial_question"])
async def test_two_statistics_stay_bound_to_their_originals_not_order(delivery: str) -> None:
    """同一活动分别引用报名和签到原文。漏项不能通过一个带追问的可下载报告绕过核验。"""
    goal = ("分别给出春季活动的报名人数和签到人数，注明截至时间、去重方式和各自依据。",)
    common = "春季活动，截至2026年5月19日18时，按学号去重，"
    registration, attendance = common + "报名120人。", common + "签到96人。"
    sources = (replace(CITATION, quote=registration), replace(CITATION, citation_id="C2", quote=attendance))
    seen = TaskObservation(tool_ref="archive.read", status="success", text="已读",
                           citations=sources if delivery != "reverse" else sources[::-1])
    body = registration + "[^C1]\n\n" + attendance + "[^C2]"
    if delivery == "mixed":
        body = registration + "[^C2]\n\n" + attendance + "[^C1]"
    if delivery in {"missing", "partial_question"}:
        body = registration + "[^C1]"
    decision = TaskFinish(answer=body, citation_ids=("C1", "C2"),
                          follow_up="需要继续吗？" if delivery == "partial_question" else None)
    answer, issues = await validate_task_answer(decision, observations=(seen,), is_root=True, user_statements=goal)
    if delivery in {"complete", "reverse"}:
        assert answer and answer.citations == sources and not answer.partial_reason
    else:
        assert not answer and issues


@pytest.mark.anyio
async def test_partial_report_cannot_offer_a_download_alongside_a_question() -> None:
    text = "地址为北街。"
    seen = TaskObservation(tool_ref="archive.read", status="success", text="已读",
                           citations=(replace(CITATION, quote=text),))
    answer, issues = await validate_task_answer(
        TaskFinish(answer=text + "[^C1]", citation_ids=("C1",), follow_up="需要继续吗？"),
        observations=(seen,), is_root=True, user_statements=("列出地址和电话。",))
    assert not issues and answer and answer.partial_reason == "evidence_incomplete" and "电话" in answer.text
