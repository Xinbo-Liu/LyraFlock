"""数量转述、引文和派生值按实际引用组与完整指标核对。"""

from dataclasses import replace
from functools import partial

import pytest

from agent_contracts.tasks.models import (
    CalculationRecord,
    SourceCitation,
    TaskCalculation,
    TaskDirectQuote,
    TaskFinish,
    TaskObservation,
    TaskValidationIssue,
)
from app.application.answers.citations import answer_citations
from app.application.answers.evidence import AnswerEvidence
from app.application.answers.inline_sources import inline_declaration
from app.application.answers.policy import AnswerPolicy
from app.application.answers.quantities import checked_quote_display, quantity_issue, supported_quantity_statement
from app.application.tasks.answer_validation import validate_task_answer
from tests.unit.tasks.support import CITATION

_ORIGINAL = "远川公司2024年场馆租金为1,200万元，同比减少8%。"
_SOURCE = replace(CITATION, quote=_ORIGINAL)
_OBSERVATION = TaskObservation(tool_ref="archive.read", status="success", text=_ORIGINAL, citations=(_SOURCE,))


@pytest.mark.anyio
@pytest.mark.parametrize(("field", "duration", "allowed"), (
    ("合同有效期", "1 个月", True), ("合同有效期", "2 个月", False),
    ("合同期限", "1 个月", False),
    ("付款期限", "1 个月", False), ("合同有效期", "1 个工作日", False),
))
async def test_duration_in_summary_table_retains_the_measured_subject(
    field: str, duration: str, allowed: bool,
) -> None:
    source = replace(CITATION, quote="合同有效期为 1 个月。")
    body = f"| 条款 | 内容 |\n| --- | --- |\n| {field} | {duration}[^C1] |"
    result, issues = await validate_task_answer(TaskFinish(answer=body, citation_ids=("C1",)),
        observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
        user_statements=("请按原文核对合同有效期。",))
    assert (result is not None) is allowed
    if not allowed:
        assert issues and issues[0].code.startswith("quantity_")


@pytest.mark.anyio
@pytest.mark.parametrize(("body", "refs", "allowed"), [
    ("《甲资料.docx》载明租金10万元。[^C1]", ("C1",), True),
    ("《乙资料.xlsx》载明租金10万元。[^C1]", ("C1",), False),
    ("依据《乙资料.xlsx》，租金为10万元。[^C1]", ("C1",), False),
    ("根据《乙资料.xlsx》：\n租金为10万元。[^C1]", ("C1",), False),
    ("根据《乙资料.xlsx》：\n- 小计：\n  租金为10万元。[^C1]", ("C1",), False),
    ("根据《甲资料.docx》：\n1. 租金为10万元。[^C1]", ("C1",), True),
    ("根据《甲资料.docx》：\n- 租金为10万元。[^C1]\n\n- 租金为20万元。[^C2]", ("C1", "C2"), False),
    ("租金为10万元，来自《乙资料.xlsx》。[^C1]", ("C1",), False),
    ("租金为20万元，来自《乙资料.xlsx》。[^C1][^C2]", ("C1", "C2"), True),
    ("《乙资料.xlsx》载明：“租金 10 万元。”[^C1]", ("C1",), False),
    ("舱门还有11分钟打开。原句为“租金 10 万元。”[^C1]", ("C1",), True),
    ("舱门还有11分钟打开。她的用词是“租金 10 万元。”[^C1]", ("C1",), True),
    ("租金20万元。原句为“租金 10 万元。”[^C1]", ("C1",), False),
    ("维修费为“租金 10 万元。”[^C1]", ("C1",), False),
    ("“《年鉴》载明成本7万元。”[^C1]", ("C1",), True),
    ("《乙资料.xlsx》载明租金10万元。[^C1][^C2]", ("C1", "C2"), False),
    ("《乙资料.xlsx》载明租金20万元。[^C1][^C2]", ("C1", "C2"), True),
    ("租金10万元。另附阅读建议《乙资料.xlsx》。[^C1]", ("C1",), True),
    ("《甲资料.docx》载明电费10万元。[^C1]", ("C1",), False),
])
async def test_public_attachment_attribution_matches_the_cited_fact(
    body: str, refs: tuple[str, ...], allowed: bool,
) -> None:
    observed = replace(_OBSERVATION, citations=(
        replace(_SOURCE, source_label="甲资料.docx",
                quote="租金 10 万元。另附阅读建议《乙资料.xlsx》。《年鉴》载明成本7万元。"),
        replace(_SOURCE, citation_id="C2", source_ref="second", source_label="乙资料.xlsx", quote="租金20万元。"),
    ))
    quotes = (TaskDirectQuote(citation_id="C1", text=body.partition("“")[2].partition("”")[0]),) if "“" in body else ()
    decision = TaskFinish(answer=body, citation_ids=refs, direct_quotes=quotes)
    answer, issues = await validate_task_answer(decision, observations=(observed,), is_root=True,
                                                user_statements=("请概述两份附件的租金。",))
    assert (answer is not None) == allowed
    if allowed:
        assert answer and "[^1]" in answer.text
    else:
        assert issues and issues[0].code.startswith("quantity_")


@pytest.mark.anyio
@pytest.mark.parametrize(("goal", "body", "refs", "wrong"), [
    ("写故事并附周报原数。", "航程11分钟。\n\n根据《甲表》，场馆租金10万元。[^C1]", ("C1",), None),
    ("写一段太空小说。", "船长终于披露飞船只剩11分钟氧气。", (), None),
    ("概述资料。", "公告载明飞船只剩11分钟氧气。", (), 0),
    ("给出航程和场馆租金的依据。", "航程11分钟。\n\n根据《甲表》，场馆租金10万元。[^C1]", ("C1",), 0),
    ("展示 Markdown 代码示例。", "```text\n简报披露场馆租金20万元。\n```", (), None),
    ("解释写法，再附实际金额。", "例句是 `简报披露场馆租金20万元。`。\n\n根据《甲表》，场馆租金20万元。[^C1]",
     ("C1",), 1),
    ("按原文报告场馆租金。", "`场馆租金20万元`。", (), 0),
])
async def test_evidence_follows_the_authored_claim(
    goal: str, body: str, refs: tuple[str, ...], wrong: int | None,
) -> None:
    """同一次检索返回两份材料。真正采用的事实、用户点名的字段和字面示例分别核对。"""
    sources = (replace(_SOURCE, source_label="甲表", quote="场馆租金10万元。"),
               replace(_SOURCE, citation_id="C2", source_label="乙表", quote="航程9分钟。"))
    observed = replace(_OBSERVATION, citations=sources)
    answer, issues = await validate_task_answer(TaskFinish(answer=body, citation_ids=refs),
                                                observations=(observed,), is_root=True, user_statements=(goal,))
    if wrong is None:
        assert answer and not issues
    else:
        assert not answer and len(issues) == 1
        assert issues[0].code.startswith("quantity_") and issues[0].index == wrong


@pytest.mark.anyio
async def test_invalid_inline_claims_must_go_back_to_the_author() -> None:
    source = replace(_SOURCE, citation_id="ref", quote="月租金为100元。")
    observation = replace(_OBSERVATION, tool_ref="attachment.read", citations=(source,))
    supplied = "按你给的金额，保证金为350元。[^ref]"
    example = '> 说明：此处仅概括已读原件。\n\n~~~text\n> "title"\n| 原样示例 |\n~~~'
    body = (f"原文约定了租金。[^ref]\n\n把“不存在的承诺”当作原文。[^ref]\n\n另称“随时退租”。[^ref]"
            "\n\n月租金为999元。[^ref]"
            f"\n\n{supplied}\n\n月租金为200元。[^ref]\n\n{example}")
    originals = {"ref": (source.source_ref, source.source_version_ref)}
    rejected = inline_declaration(body, originals, (observation,))
    assert isinstance(rejected, TaskValidationIssue) and rejected.code == "inline_quote_unbound"
    validate = partial(validate_task_answer, observations=(observation,), is_root=True,
                       user_statements=("本次保证金为350元。",))
    for value in ("999元", "200元"):
        draft = f"{supplied}\n\n月租金为{value}。[^ref]\n\n{example}"
        answer, issues = await validate(TaskFinish(answer=draft, citation_ids=("ref",)))
        assert answer is None and issues[0].code.startswith("quantity_")
    revised = f"{supplied}\n\n月租金为100元。[^ref]\n\n{example}"
    answer, issues = await validate(TaskFinish(answer=revised, citation_ids=("ref",)))
    assert answer and not issues and supplied.split("[^")[0] in answer.text and example in answer.text


@pytest.mark.anyio
async def test_followup_identifies_unverified_amounts_without_rejecting_the_reply() -> None:
    policy = AnswerPolicy.from_statements(("请细化，预算更新为380元。",), history=[
        {"role": "user", "text": "预算350元。"}, {"role": "assistant", "text": "人均 40–60 元。"}])
    source = replace(_SOURCE, quote="月租金为100元。")
    observed = (replace(_OBSERVATION, citations=(source,)),)
    body = ("按你给的预算，预算为380元。\n\n月租金为100元。[^C1]\n\n"
            "人均 40–60 元。\n\n预算是500元吗？\n\n`示例 88 元`")
    answer, issues = await validate_task_answer(TaskFinish(answer=body, citation_ids=("C1",)), is_root=True,
        observations=observed, review=policy.review(AnswerEvidence.read(observed)))
    assert answer and not issues and len(answer.limitations) == 1
    assert "第 5 行" in answer.limitations[0] and "40–60 元" in answer.text


def _assert_answer(text: str, supported: bool, sources: tuple[SourceCitation, ...] = (_SOURCE,), *,
                   user_text: str | tuple[str, ...] = "", calculation: CalculationRecord | None = None,
                   direct_quotes: tuple[TaskDirectQuote, ...] = ()) -> None:
    records = (calculation,) if calculation else ()
    observed = replace(_OBSERVATION, citations=sources, calculations=records)
    user_statements = (user_text,) if isinstance(user_text, str) else user_text
    issue = quantity_issue(text, answer_citations(text), (observed,) if sources else (), records,
        citations={c.citation_id: c for c in sources}, direct_quotes=direct_quotes, user_statements=user_statements)
    assert (issue is None) is supported, (text, issue)


@pytest.mark.anyio
@pytest.mark.parametrize(("field", "value", "title", "tool", "layout"), [
    ("传动效率", "76%", "运行摘要", "archive.read", "{}"),
    ("产品抽检合格率", "83.5%", "巡查摘要", "attachment.read", "- {}"),
    ("设备读数", "125厘米", "测量概览", "knowledge.read", "1. **{}**"),
    ("传动效率", "76%", "运行摘要", "archive.read", "> {}"),
])
async def test_structured_heading_requires_a_verified_role_or_the_same_qualifier(
    field: str, value: str, title: str, tool: str, layout: str,
) -> None:
    """展示题头可在任一侧增加；数值、指标、脚注和定义分别沿正式核验入口检查。"""
    plain = f"{field}为{value}。"
    headed = f"【{title}】{plain}"
    cases = (
        (plain, plain + "[^C1]", None),
        (headed, plain + "[^C1]", None),
        (plain, headed + "[^C1]", None),
        (headed, headed + "[^C1]", None),
        (plain, plain.replace(value, "67%") + "[^C1]",
         "quantity_value_mismatch" if value.endswith("%") else "quantity_evidence_missing"),
        (plain, "原文显示" + plain, "quantity_citation_missing"),
        (plain, plain.replace(field, "响应率") + "[^C1]", "quantity_scope_mismatch"),
        (plain, plain + "[^C1]\n\n[^C1]: 另一份来源。", "citation_conflict"),
    )
    for original, body, expected in cases:
        source = replace(_SOURCE, quote=layout.format(original))
        observation = replace(_OBSERVATION, tool_ref=tool, citations=(source,))
        answer, issues = await validate_task_answer(
            TaskFinish(answer=layout.format(body), citation_ids=("C1",)), observations=(observation,),
            is_root=True, user_statements=(f"请依据记录报告{field}和响应率。",),
        )
        assert (answer is not None) is (expected is None), (original, body, issues)
        assert [issue.code for issue in issues] == ([] if expected is None else [expected])
    for heading in (f"【{field}】", f"{field}：", "原文载明："):
        for original, body in ((heading + plain, plain), (plain, heading + plain)):
            source = replace(_SOURCE, quote=layout.format(original))
            answer, issues = await validate_task_answer(
                TaskFinish(answer=layout.format(body + "[^C1]"), citation_ids=("C1",)),
                observations=(replace(_OBSERVATION, tool_ref=tool, citations=(source,)),), is_root=True,
                user_statements=(f"请依据记录报告{field}。",),
            )
            assert answer and not issues, (original, body, issues)


@pytest.mark.parametrize("heading", ["结论", "回答", "复核小结"])
def test_markdown_report_section_keeps_the_independently_named_fact(heading: str) -> None:
    statement = "试件长度为32厘米。"
    scoped = f"## {heading}\n\n{statement}"
    _assert_answer(statement + "[^C1]", True, (replace(_SOURCE, quote=scoped),))
    _assert_answer(scoped + "[^C1]", True, (replace(_SOURCE, quote=statement),))


@pytest.mark.parametrize("heading", ["累计", "本期", "仅甲组", "累计摘要", "未知口径",
                                    "甲组摘要", "平均摘要", "境内摘要", "年度概览", "夜班小结"])
@pytest.mark.parametrize("boundary", ["【{}】", "{}：", "## {}\n\n"])
def test_structured_scope_heading_is_not_a_presentation_label(heading: str, boundary: str) -> None:
    """未知标题及数量限定不能凭分隔符消失，来源和正文必须保留同一口径。"""
    statement = "传动效率为76%。"
    scoped = boundary.format(heading) + statement
    original = replace(_SOURCE, quote=scoped, source_label=heading)
    _assert_answer(statement + "[^C1]", False, (original,))
    _assert_answer(scoped + "[^C1]", False, (replace(_SOURCE, quote=statement),))
    _assert_answer(scoped + "[^C1]", True, (original,))


@pytest.mark.anyio
@pytest.mark.parametrize(("body", "allowed"), [
    ("假设：传动效率为87%。", True),
    ("原文载明：假设：传动效率为87%。", True),
    ("例如：传动效率为87%。原文显示传动效率为76%。[^C1]", True),
    ("假定：传动效率为87%。原文显示传动效率为67%。[^C1]", False),
])
async def test_conditional_heading_preserves_the_following_assertion_boundary(body: str, allowed: bool) -> None:
    source = replace(_SOURCE, quote="传动效率为76%。")
    declared = ("C1",) if "[^C1]" in body else ()
    answer, issues = await validate_task_answer(TaskFinish(answer=body, citation_ids=declared),
        observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
        user_statements=("请依据记录报告传动效率。",))
    assert bool(answer) is allowed, issues
    assert [issue.code for issue in issues] == ([] if allowed else ["quantity_value_mismatch"])


@pytest.mark.anyio
@pytest.mark.parametrize("layout", ["【累计】\n{}", "累计：\n\n{}", "## 累计\n\n{}", "2.1 累计\n----\n\n{}",
                                   "## 累计\n\n### 传动效率\n\n{}"])
async def test_multiline_heading_keeps_its_scope_and_actual_number_position(layout: str) -> None:
    plain = "传动效率为76%。"
    source = replace(_SOURCE, quote=layout.format(plain))
    for body, allowed in ((plain + "[^C1]", False), ("【累计】" + plain + "[^C1]", True)):
        answer, issues = await validate_task_answer(TaskFinish(answer=body, citation_ids=("C1",)),
            observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
            user_statements=("请依据记录报告传动效率。",))
        assert bool(answer) is allowed, (layout, body, issues)
    body = layout.format("传动效率为67%。[^C1]")
    answer, issues = await validate_task_answer(TaskFinish(answer=body, citation_ids=("C1",)),
        observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
        user_statements=("请依据记录报告传动效率。",))
    assert answer is None and len(issues) == 1
    prefix = body[:body.index("67%")]
    assert f"正文第 {prefix.count(chr(10)) + 1} 行第 {len(prefix.rsplit(chr(10), 1)[-1]) + 1} 字符" in issues[0].message


@pytest.mark.anyio
@pytest.mark.parametrize("content", [
    "传动效率为76%。\n\n响应率为58%。",
    "- 传动效率为76%。\n- 响应率为58%。",
    "|指标|数值|\n|---|---|\n|传动效率|76%|\n\n|指标|数值|\n|---|---|\n|响应率|58%|",
])
async def test_shared_metric_heading_allows_verified_facts_to_be_rearranged(content: str) -> None:
    source = replace(_SOURCE, quote="## 传动效率和响应率\n\n" + content)
    for body, allowed in (("传动效率为76%，响应率为58%。", True), ("传动效率为76%。", True),
                          ("传动效率为58%。", False)):
        answer, issues = await validate_task_answer(TaskFinish(answer=body + "[^C1]", citation_ids=("C1",)),
            observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
            user_statements=("请依据记录报告传动效率和响应率。",))
        assert bool(answer) is allowed, (content, body, issues)
        assert [issue.code for issue in issues] == ([] if allowed else ["quantity_value_mismatch"])


@pytest.mark.anyio
@pytest.mark.parametrize(("original", "qualifier"), [
    ("## 传动效率和响应率\n\n传动效率为76%。\n\n## 传动效率和响应率\n\n响应率为58%。", "传动效率和响应率"),
    ("## 累计\n\n### 传动效率和响应率\n\n传动效率为76%。\n\n响应率为58%。", "累计"),
    ("## 传动效率和响应率\n\n【响应率】传动效率为76%。\n\n响应率为58%。", "响应率"),
    ("## 传动效率和响应率\n\n原文载明：\n传动效率为76%。\n\n原文载明：\n响应率为58%。", "传动效率和响应率"),
    ("## 传动效率和响应率\n\n### 传动效率\n\n传动效率为76%。\n\n### 响应率\n\n响应率为58%。", "传动效率和响应率"),
    ("## 响应率\n\n传动效率为76%。\n\n响应率为58%。", "响应率"),
    ("## 响应率\n\n传动效率为76%，响应率为58%。", "响应率"),
    ("【响应率】传动效率为76%，响应率为58%。", "响应率"),
])
async def test_shared_metric_heading_keeps_scope_boundaries_and_local_qualifiers(
    original: str, qualifier: str,
) -> None:
    source = replace(_SOURCE, quote=original)
    for prefix, allowed in (("", False), (f"【{qualifier}】", True)):
        answer, issues = await validate_task_answer(
            TaskFinish(answer=prefix + "传动效率为76%。[^C1]", citation_ids=("C1",)),
            observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
            user_statements=("请依据记录报告传动效率和响应率。",))
        assert bool(answer) is allowed, (original, prefix, issues)
        assert [issue.code for issue in issues] == ([] if allowed else ["quantity_heading_mismatch"])


def test_markdown_section_scope_ends_at_a_sibling_and_applies_to_table_rows() -> None:
    source = replace(_SOURCE, quote="## 2.1 累计\n\n### 传动效率\n\n传动效率为76%。\n\n## 2.2 本期\n\n"
                     "|指标|数值|\n|---|---|\n|传动效率|58%|")
    _assert_answer("【本期】传动效率为58%。[^C1]", True, (source,))
    _assert_answer("【累计】传动效率为58%。[^C1]", False, (source,))
    _assert_answer("传动效率为58%。[^C1]", False, (source,))
    body = "## 4.6 本期\n\n|指标|数值|\n|---|---|\n|传动效率|58%|[^C1]"
    _assert_answer(body, True, (source,))
    source = replace(_SOURCE, quote="> ## 累计\n> 传动效率为76%。\n\n传动效率为58%。")
    _assert_answer("传动效率为76%。[^C1]", False, (source,))
    _assert_answer("传动效率为58%。[^C1]", True, (source,))
    _assert_answer("原文载明：【累计】传动效率为76%。[^C1]", True, (source,))
    source = replace(_SOURCE, quote="## 传动效率\n\n传动效率：传动效率为76%。")
    _assert_answer("传动效率为76%。[^C1]", True, (source,))


@pytest.mark.parametrize("design", [
    "## 目标\n\n建议延迟 2 s。建议缓存 37 分钟。",
    "目标：建议延迟 2 s。\n\n| 字段 | 候选值 |\n|---|---|\n| 期限 | 7D、14D |",
    "## 目标\n\n### 候选输入\n\n| 字段 | 候选值 |\n|---|---|\n| 期限 | 7D、14D |",
])
def test_only_the_attributed_section_requires_source_evidence(design: str) -> None:
    observed = "## 原文载明\n\n### 采样\n\n实测延迟 85 秒。"
    goal = ("起草一份设计文档。",)
    sibling = "## 原文载明\n\n### 采样\n\n## 备选设计\n\n" + design
    assert quantity_issue(sibling, (), (), (), citations={}, user_statements=goal) is None
    body = design + "\n\n" + observed
    issue = quantity_issue(body, (), (), (), citations={}, user_statements=goal)
    assert issue and issue.code == "quantity_citation_missing"
    assert f"正文第 {len(body.splitlines())} 行第 6 字符" in issue.message


@pytest.mark.parametrize(("reported", "expected"), [
    ("传动效率为76%。[^C1]", None),
    ("传动效率为67%。[^C1]", "quantity_value_mismatch"),
    ("传动效率为76%。", "quantity_citation_missing"),
])
def test_source_heading_checks_the_reported_field_against_its_record(reported: str, expected: str | None) -> None:
    source = replace(_SOURCE, quote="传动效率为76%。")
    body = f"## 设计目标\n\n建议延迟 2 s。\n\n## 原文载明\n\n{reported}"
    issue = quantity_issue(body, answer_citations(body), (replace(_OBSERVATION, citations=(source,)),), (),
                           citations={source.citation_id: source})
    assert (issue.code if issue else None) == expected


def test_reported_latency_preserves_its_value_and_distinguishes_a_proposed_measurement() -> None:
    source = replace(_SOURCE, quote="甲公司实测响应延迟为0.025秒。")
    for body, expected in (
        ("## 说明\n\n甲公司实测响应延迟为25毫秒。[^C1]", None),
        ("## 说明\n\n甲公司实测响应延迟为52 ms。[^C1]", "quantity_value_mismatch"),
        ("目前实测，响应延迟为25毫秒。", "quantity_citation_missing"),
        ("甲公司实测响应延迟为25毫秒。", "quantity_citation_missing"),
        ("实测结果显示响应延迟为25毫秒。", "quantity_citation_missing"),
        ("样机的实测数据表明响应延迟为25毫秒。", "quantity_citation_missing"),
        ("尚未经实测，预计响应延迟为25毫秒。", None),
        ("建议甲公司实测响应延迟达到25毫秒再评估。", None),
    ):
        markers = answer_citations(body)
        issue = quantity_issue(body, markers, (), (), citations={"C1": source} if markers else {})
        assert (issue.code if issue else None) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(("original_prefix", "body_prefix"), [
    ("海梧公司2025年度原文载明：", "海梧公司2025年度"),
    ("海梧公司2025年度，原文载明：", "海梧公司2025年度"),
    ("海梧公司（2025年度）原文载明：", "海梧公司2025年度"),
    ("已找到海梧公司2025年度简报，", "海梧公司2025年度"),
    ("## 海梧公司2025年度\n\n", "海梧公司2025年度"),
    ("【海梧公司2025年度】", "海梧公司2025年度"),
    ("海梧公司2025年度：", "海梧公司2025年度"),
    ("海梧公司2025年度", "【海梧公司2025年度】"),
    ("【海梧公司2025年度累计】", "【累计】海梧公司2025年度"),
])
async def test_source_heading_keeps_its_named_entity_and_period(original_prefix: str, body_prefix: str) -> None:
    """标题与正文可以交换同一主体、期间的位置，其他口径仍须保留。"""
    source = replace(_SOURCE, quote=original_prefix + "传动效率为76%。")
    original = body_prefix + "传动效率为76%。[^C1]"
    cases = [(original, True), (original.replace("海梧公司", "长溪公司"), False),
             (original.replace("2025年度", "2024年度"), False)]
    if "累计" in original_prefix:
        cases.append((original.replace("【累计】", ""), False))
    for body, allowed in cases:
        answer, issues = await validate_task_answer(TaskFinish(answer=body, citation_ids=("C1",)),
            observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
            user_statements=("请依据记录报告传动效率。",))
        assert bool(answer) is allowed, (body, issues)
        assert (not issues) is allowed


@pytest.mark.anyio
@pytest.mark.parametrize("layout", ["【{}】", "{}原文载明：", "已找到{}简报，",
                                   "## 当前范围\n\n已找到{}简报，"])
@pytest.mark.parametrize(("original", "changed"), [
    ("2024年与2025年", "2023年与2025年"),
    ("海梧公司与长溪公司", "山岳公司与长溪公司"),
    ("合格率>=10%", "合格率<10%"),
    ("合格率1.0%", "合格率10%"),
])
async def test_heading_preserves_unrepresented_qualifiers(layout: str, original: str, changed: str) -> None:
    source = replace(_SOURCE, quote=layout.format(original) + "传动效率为76%。")
    for heading, allowed in ((original, True), (changed, False)):
        answer, issues = await validate_task_answer(
            TaskFinish(answer=layout.format(heading) + "传动效率为76%。[^C1]", citation_ids=("C1",)),
            observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
            user_statements=("请依据记录报告传动效率。",))
        assert bool(answer) is allowed, (heading, issues)
        assert (not issues) is allowed


@pytest.mark.anyio
@pytest.mark.parametrize(("layout", "original", "changed"), [
    ("## {}\n\n", "A_B组", "AB组"),
    ("{}原文载明：", "合格率~10%", "合格率10%"),
    ("已找到{}简报，", "A_B组", "A B组"),
    ("已找到{}简报，", "合格率~10%", "合格率 10%"),
])
async def test_heading_keeps_literal_symbols(layout: str, original: str, changed: str) -> None:
    source = replace(_SOURCE, quote=layout.format(original) + "传动效率为76%。")
    for heading, allowed in ((original, True), (changed, False)):
        answer, issues = await validate_task_answer(
            TaskFinish(answer=layout.format(heading) + "传动效率为76%。[^C1]", citation_ids=("C1",)),
            observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
            user_statements=("请依据记录报告传动效率。",))
        assert bool(answer) is allowed, (heading, issues)
        assert (not issues) is allowed


@pytest.mark.parametrize("qualifier", ["累计", "仅甲组", "平均"])
def test_source_introduction_does_not_erase_other_qualifiers(qualifier: str) -> None:
    original = f"{qualifier}原文载明：传动效率为76%。"
    source = replace(_SOURCE, quote=original)
    _assert_answer("传动效率为76%。[^C1]", False, (source,))
    _assert_answer(original + "[^C1]", True, (source,))


@pytest.mark.anyio
@pytest.mark.parametrize("introduction", ["{}原文载明：", "查到{}资料，"])
async def test_source_attribution_keeps_the_comparison_and_direction(introduction: str) -> None:
    statement = "传动效率为76%。"
    source = replace(_SOURCE, quote=introduction.format("同比下降") + statement)
    for prefix, allowed in ((introduction.format("同比下降"), True), ("", False),
                            (introduction.format("同比上升"), False), (introduction.format("环比下降"), False)):
        answer, issues = await validate_task_answer(
            TaskFinish(answer=prefix + statement + "[^C1]", citation_ids=("C1",)),
            observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
            user_statements=("请依据记录报告传动效率。",))
        assert bool(answer) is allowed, (prefix, issues)
        assert [issue.code for issue in issues] == ([] if allowed else ["quantity_heading_mismatch"])


@pytest.mark.anyio
@pytest.mark.parametrize(("layout", "original", "changed"), [
    ("## {}\n\n{}", "仅第2组", "仅第3组"),
    ("【{}】{}", "仅第2组", "仅第3组"),
    ("{}：{}", "仅第2组", "仅第3组"),
    ("【{}】\n{}", "仅第2组", "仅第3组"),
    ("【{}】{}", "> 10%", "10%"),
    ("## {}\n\n{}", "> 10%", "10%"),
    ("【{}】{}", "- 10%", "10%"),
])
async def test_numeric_heading_preserves_the_scope_and_its_own_quantity(
    layout: str, original: str, changed: str,
) -> None:
    statement = "传动效率为76%。"
    source = replace(_SOURCE, quote=layout.format(original, statement))
    for body, allowed in ((statement, False), (f"【{original}】" + statement, True),
                          (f"【{changed}】" + statement, False)):
        answer, issues = await validate_task_answer(TaskFinish(answer=body + "[^C1]", citation_ids=("C1",)),
            observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
            user_statements=("请依据记录报告传动效率。",))
        assert bool(answer) is allowed, (layout, body, issues)
        if not allowed:
            assert len(issues) == 1 and issues[0].code in {"quantity_heading_mismatch", "quantity_value_mismatch"}


@pytest.mark.anyio
@pytest.mark.parametrize(("heading", "claim", "supported"), [
    ("### **3.5** **批量试算**", "3.5批", False),
    ("> 2.4 人员安排\n> ----", "2.4人", False),
    ("## 3.5 批已完成验收", "3.5批", True),
    ("## 3.5 kg 试样", "3.5千克", True),
    ("  3.1 试算说明\n  3.2 人员安排\n  3.3 组合试算", "3.3组", False),
    ("2.4 人员安排\r\n2.5 受理流程", "2.4人", False),
    ("2.4 kW 负荷\n2.5 kg 试样", "2.5千克", True),
])
async def test_numbered_heading_as_quantity_evidence(heading: str, claim: str, supported: bool) -> None:
    answer, issues = await validate_task_answer(
        TaskFinish(answer=f"原文显示{claim}。[^C1]", citation_ids=("C1",)),
        observations=(replace(_OBSERVATION, citations=(replace(_SOURCE, quote=heading),)),), is_root=True,
    )
    assert bool(answer) is supported
    assert [issue.code for issue in issues] == ([] if supported else ["quantity_evidence_missing"])


@pytest.mark.anyio
async def test_heading_quantity_is_checked_before_its_scope_applies_to_following_text() -> None:
    source = replace(_SOURCE, quote="## 2.4 传动效率为76%\n\n响应率为58%。")
    for body, code in (("传动效率为76%。", None), ("传动效率为67%。", "quantity_value_mismatch"),
                       ("## 传动效率为**67**%", "quantity_value_mismatch"),
                       ("响应率为58%。", "quantity_heading_mismatch"),
                       ("## 传动效率为76%[^C1]\n\n响应率为58%。", None),
                       ("## 传动效率为67%[^C1]\n\n响应率为58%。", "quantity_value_mismatch"),
                       ("【传动效率为76%】响应率为58%。", None),
                       ("【传动效率为67%】响应率为58%。", "quantity_value_mismatch")):
        answer, issues = await validate_task_answer(TaskFinish(answer=body + "[^C1]", citation_ids=("C1",)),
            observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
            user_statements=("请依据记录报告传动效率和响应率。",))
        assert bool(answer) is (code is None), issues
        assert [issue.code for issue in issues] == ([] if code is None else [code])


@pytest.mark.parametrize("name", ["甲组", "境内", "平均"])
def test_source_name_is_an_attribution_not_an_unstated_metric_qualifier(name: str) -> None:
    """名称相同不授权扩充指标口径；明确声明出处仍可核对原段。"""
    source = replace(_SOURCE, quote="传动效率为76%。", source_label=name)
    _assert_answer(f"{name}传动效率为76%。[^C1]", False, (source,))
    _assert_answer(f"《{name}》载明传动效率为76%。[^C1]", True, (source,))


@pytest.mark.anyio
@pytest.mark.parametrize(("prefix", "literal", "allowed"), [
    ("", "【仅甲组】传动效率为76%。", True),
    ("原文摘录：", "【仅甲组】传动效率为76%。", True),
    ("", "传动效率为76%。", False),
    ("原文摘录：", "传动效率为76%。", False),
    ("【仅甲组】", "传动效率为76%。", True),
    ("【另一范围】", "【仅甲组】传动效率为76%。", False),
])
async def test_declared_quote_preserves_the_qualifier_in_the_excerpt_or_its_attribution(
    prefix: str, literal: str, allowed: bool,
) -> None:
    source = replace(_SOURCE, quote="【仅甲组】传动效率为76%。")
    answer, issues = await validate_task_answer(TaskFinish(answer=f"{prefix}“{literal}”[^C1]", citation_ids=("C1",),
        direct_quotes=(TaskDirectQuote(citation_id="C1", text=literal),)),
        observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
        user_statements=("请依据记录报告传动效率。",))
    assert bool(answer) is allowed, issues
    assert [issue.code for issue in issues] == ([] if allowed else ["quantity_quote_attribution"])


@pytest.mark.anyio
async def test_source_introduction_and_authored_quantity_each_require_their_own_evidence() -> None:
    literal = "Sample Cedar Finch has a volume of 47 mL."
    source = replace(_SOURCE, source_label="记录 A.docx", quote="Sample Alder has a volume of 80 mL.\n" + literal)
    observations = (replace(_OBSERVATION, citations=(source,)),)
    quoted = f"“{literal}”[^C1]"
    goal = "请仅根据选定的文件，查出样本的体积并引用原文。"
    for heading, body, code in (
        ("选定的 DOCX（记录 A.docx）中，关于 Sample Cedar Finch 的原文为", quoted, None),
        ("关于 Cedar Finch 样本的原文", quoted, "quantity_quote_attribution"),
        ("文件原文（记录 A.docx）", quoted, None),
        ("DOCX（另一份.docx）中，关于 Cedar Finch 样本的原文为", quoted, "quantity_quote_attribution"),
        ("PDF 原文", quoted, "quantity_quote_attribution"),
        ("关于 Sample Alder 的原文", quoted, "quantity_quote_attribution"),
        ("关于 Sample Cedar 的原文", quoted, "quantity_quote_attribution"),
        ("2024年度", quoted, "quantity_quote_attribution"),
        ("甲公司", quoted, "quantity_quote_attribution"),
        ("平均", quoted, "quantity_quote_attribution"),
        ("原文", quoted + "\n\n体积为47 mL。", "quantity_citation_missing"),
        ("原文", quoted + "\n\nSample Cedar Finch has a volume of 74 mL.[^C1]", "quantity_value_mismatch"),
        ("原文", quoted + "\n\nSample Cedar Finch has a volume of 47 kg.[^C1]", "quantity_evidence_missing"),
    ):
        answer, issues = await validate_task_answer(
            TaskFinish(answer=f"{heading}：\n\n{body}", citation_ids=("C1",),
                       direct_quotes=(TaskDirectQuote(citation_id="C1", text=literal),)),
            observations=observations, is_root=True, user_statements=(goal,),
        )
        assert bool(answer) is (code is None), (heading, body, issues)
        assert [issue.code for issue in issues] == ([code] if code else []), (heading, body, issues)
    identities = []
    for paraphrase in ("容量（volume）：47 mL。", "样本的 volume 为 47 mL。", "其他指标为47 mL。"):
        _, issues = await validate_task_answer(
            TaskFinish(answer=f"{quoted}\n\n{paraphrase}", citation_ids=("C1",),
                       direct_quotes=(TaskDirectQuote(citation_id="C1", text=literal),)),
            observations=observations, is_root=True, user_statements=(goal,),
        )
        assert [issue.code for issue in issues] == ["quantity_citation_missing"]
        identities.append(issues[0].source_identity)
    assert identities[0] is not None and identities[0] == identities[1] != identities[2]


@pytest.mark.anyio
@pytest.mark.parametrize(("body", "reference", "reason", "code"), [
    ("传动效率为76%。\n\n另有记录。[^C1]", "C1", "缺少同段行内脚注", "quantity_citation_missing"),
    ("- 传动效率为76%。[^C2]", "C2", "虽然有同值", "quantity_scope_mismatch"),
    ("说明。\r\n\r\n传动效率为76%。[^C3]", "C3", "未提供对应指标", "quantity_evidence_missing"),
    ("传动效率为67%。[^C1]", "C1", "数值、单位换算或方向不符", "quantity_value_mismatch"),
    ("传动效率为76%。[^C4]", "C4", "标题限定", "quantity_heading_mismatch"),
    ("|指标|数量|\n|---|---|\n|传动效率|76%|[^C2]", "C2", "虽然有同值", "quantity_scope_mismatch"),
])
async def test_quantity_feedback_locates_the_claim_and_distinguishes_the_correction(
    body: str, reference: str, reason: str, code: str,
) -> None:
    originals = ("传动效率为76%。", "响应率为76%。", "这里未列示传动效率。", "【仅甲组】传动效率为76%。")
    sources = tuple(replace(_SOURCE, citation_id=f"C{index}", source_ref=f"source{index}", quote=original)
                    for index, original in enumerate(originals, 1))
    answer, issues = await validate_task_answer(TaskFinish(answer=body, citation_ids=(reference,)),
        observations=(replace(_OBSERVATION, citations=sources),), is_root=True,
        user_statements=("请依据记录报告传动效率。",))
    assert not answer and len(issues) == 1
    issue = issues[0]
    assert (issue.code, issue.field, issue.index) == (code, "answer", 0)
    prefix = body[:body.index("67%" if "67%" in body else "76%")]
    lines = prefix.splitlines()
    assert f"正文第 {len(lines)} 行第 {len(lines[-1]) + 1} 字符" in issue.message
    assert reason in issue.message and issue.source_identity
    # 数量检查定位证据问题，引用或转述由用户的作答要求决定。
    assert not any(order in issue.message for order in ("逐字引述", "引用原句"))


@pytest.mark.parametrize(("statement", "supported"), [
    ("远川公司2024年场馆租金0.12亿元，同比为-8%。[^C1]", True),
    ("场馆租金及同比变化：远川公司2024年场馆租金为1,200万元，同比减少8%。[^C1]", True),
    ("同比增长：远川公司2024年场馆租金1,200万元。[^C1]", False),
    ("远川公司2023年场馆租金1,200万元。[^C1]", False),
    ("长溪公司2024年场馆租金1,200万元。[^C1]", False),
    ("远川公司2024年场馆租金1,200万元，同比减少8个百分点。[^C1]", False),
    ("远川公司2024年场馆租金1,200万元，同比减少18%。", False),
    ("若明年增长10%，则场馆租金为1,320万元。实际场馆租金2,000万元。[^C1]", False),
    ("若明年增长10%，则场馆租金为1,320万元，但实际场馆租金为1,200万元。[^C1]", True),
    ("若明年增长10%，则场馆租金为1,320万元，但实际场馆租金为2,000万元。[^C1]", False),
    ("远川公司2024年场馆租金并非1,300万元，而是1,200万元。[^C1]", True),
    ("远川公司2024年场馆租金不是1,200万元。[^C1]", False),
    ("远川公司2024年场馆租金为1,200万元这一说法不实。[^C1]", False),
    ("远川公司2024年场馆租金同比上升-8%。[^C1]", False),
    ("资料反映情况可能随政策变化，并非一成不变。[^C1]", True),
    ("|主体|年度|场馆租金（万元）|\n|---|---|---|\n|远川公司|2024|1200|[^C1]", True),
    ("|主体|年度|场馆租金（万元）|\n|---|---|---|\n|远川公司|2024|900|[^C1]", False),
])
def test_quantity_scope_and_inference(statement: str, supported: bool) -> None:
    """判断实际句中数字的归属，删除引用、改成表格或保留邻句假设均不会取消事实核对。"""
    _assert_answer(statement, supported)


@pytest.mark.parametrize(("original", "statement", "supported"), [
    ("若羌县采样距离120厘米。", "若羌县采样距离1.2米。", True),
    ("若羌县采样距离120厘米。", "若羌县采样距离1.8米。", False),
    ("若羌县采样距离120厘米。", "若羌县采样距离1.2克。", False),
    ("若明年增长10%，则租金为100万元。", "租金为100万元。", False),
    ("采样距离120厘米。", "采样距离1.2米。", True),
    ("采样距离120厘米。", "采样距离1.2克。", False),
    ("北区2号站温度为12摄氏度。", "北区2号站温度为12°C。", True),
    ("北区2号站温度为12摄氏度。", "北区3号站温度为12°C。", False),
    ("验收样品12件。", "验收样品21件。", False),
    ("样品合格率环比下降2%。", "样品合格率环比上升2%。", False),
    ("传动效率为76%。", "传动效率提高76%。", False),
    ("传动效率提高76%。", "传动效率为76%。", False),
    ("库存为-12件。", "库存减少12件。", False),
    ("库存减少12件。", "库存为-12件。", False),
    ("传动效率同比为15%。", "传动效率同比提高15%。", True),
    ("传动效率同比提高15%。", "传动效率同比为15%。", True),
    ("传动效率同比为-15%。", "传动效率同比下降15%。", True),
    ("传动效率同比下降15%。", "传动效率同比为-15%。", True),
    ("传动效率同比提高15%。", "传动效率为15%。", False),
    ("传动效率环比为15%。", "传动效率同比提高15%。", False),
    ("营业收入100万元。", "营收100万元。", False),
    ("海梧公司2025年场馆租金为100万元，同比下降20%。", "海梧公司2025年场馆租金为100万元，较上年减少20%。", True),
    ("海梧公司2025年维护费用为100万元，同比下降20%。", "海梧公司2025年场租为100万元，较上年减少20%。", False),
    ("场馆总租金100万元。", "场租100万元。", False),
    ("光纤电缆12米。", "光缆12米。", False),
    ("光纤电缆（简称“光缆”）12米。", "光缆12米。", True),
    ("光纤电缆12米。", "电缆12米。", False),
    ("场租80万元，场馆租金100万元。", "场租100万元。", False),
    ("此表把展位费记作场租。场馆租金100万元。", "场租100万元。", False),
    ("入库盘点数量（简称“蓝签”）为12件。", "蓝签12件。", True),
    ("入库盘点数量（简称“蓝签”）12件，出库数量（简称“蓝签”）8件。", "蓝签12件。", False),
    ("出租价格100元/平方米。", "出租价格0.01万元／平方米。", True),
    ("出租价格100元/平方米。", "出租价格100元/年。", False),
    ("达标率25%。", "达标率约为二成五。", True),
    ("达标率25%。", "达标率约为四成。", False),
    ("达标率同比提高2.5个百分点。", "达标率同比提高2.5百分点。", True),
    ("场馆总租金100万元。", "场馆租金100万元。", False),
    ("场馆租金100万元。", "远川公司场馆租金100万元。", False),
    ("场馆租金100万元。", "2023年场馆租金100万元。", False),
    ("2024年8月场馆租金100万元。", "2024年08月场馆租金100万元。", True),
    ("2024年12月场馆租金100万元。", "2024年8月场馆租金100万元。", False),
    ("海梧公司2025年场馆租金为100万元，同比下降20%。\n海梧公司2025年维护明细表原件载明：户外展演器材维护费25万元。",
     "关于海梧公司维护明细表原件：已找到2025年维护明细表原件的摘录，其中载明户外展演器材维护费为25万元。", True),
    ("海梧公司2025年维护明细表原件载明：户外展演器材维护费25万元。",
     "已找到海梧公司2025年维护明细表原件的摘录，其中载明户外展演器材维护费为25万元。", True),
    ("河湾公司2025年度复核记录原件载明：场馆租金为220万元。",
     "河湾公司2025年度验收清单原件载明：场馆租金为220万元。", False),
    ("海梧公司2025年维护明细表原件载明：户外展演器材维护费25万元。",
     "已找到北海梧公司2025年维护明细表原件的摘录，其中载明户外展演器材维护费为25万元。", False),
    ("海梧公司2025年度维护明细表原件中，户外展演器材维护费7500万元。",
     "2025年度维护明细表原件中，户外展演产生的器材维护费为7500万元，即**0.75亿元**。", True),
    ("海梧公司2025年度维护明细表原件中，户外展演器材维护费7500万元。",
     "2025年度维护明细表原件中，室内展演产生的器材维护费为7500万元，即**0.75亿元**。", False),
])
def test_original_scope_is_preserved(original: str, statement: str, supported: bool) -> None:
    """原文的计价分母、期间与指标限定共同决定金额是否能用于回答。"""
    _assert_answer(statement + "[^C1]", supported, (replace(_SOURCE, quote=original),))


@pytest.mark.anyio
@pytest.mark.parametrize(("originals", "body", "allowed"), [
    (("2024年场馆租金100万元。", "2025年场馆租金200万元。"), "场馆租金100万元。", False),
    (("2024年场馆租金100万元。", "2025年场馆租金200万元。"), "2025年场馆租金200万元。", True),
    (("2024年场馆租金100万元。", "2025年场馆租金200万元。"),
     "2024年场馆租金100万元。2025年场馆租金200万元。", True),
    (("甲公司场馆租金100万元。", "乙公司场馆租金200万元。"), "场馆租金100万元。", False),
    (("甲公司场馆租金100万元。", "乙公司场馆租金200万元。"), "乙公司场馆租金200万元。", True),
    (("场馆租金100万元。", "场馆租金0.01亿元。"), "场馆租金100万元。", True),
    (("场馆租金100万元。", "场馆租金200万元。"), "场馆租金100万元。", False),
    (("场馆租金100万元。", "场馆租金200万元。"), "场馆租金分别为100万元和200万元。", True),
    (("场馆租金100万元。", "场馆电费200万元。"), "场馆租金100万元。", True),
    (("场馆租金不是100万元。", "场馆租金不是200万元。"), "场馆租金不是100万元。", True),
    (("场馆租金不是100万元。", "场馆租金不是200万元。"), "场馆租金不是300万元。", False),
    (("场馆租金100万元。", "场馆租金不是200万元。"), "场馆租金100万元。", True),
    (("2024年场馆租金不是100万元。", "2025年场馆租金100万元。"), "场馆租金不是100万元。", False),
    (("2024年场馆租金不是100万元。", "2025年场馆租金100万元。"), "场馆租金100万元。", False),
    (("2024年场馆租金不是100万元。", "2025年场馆租金100万元。"), "2024年场馆租金不是100万元。", True),
    (("2024年场馆租金不是100万元。", "2025年场馆租金100万元。"), "2025年场馆租金不是100万元。", False),
    (("2024年场馆租金不是100万元。", "2025年场馆租金100万元。"), "2025年场馆租金100万元。", True),
    (("2024年场馆租金不是100万元。", "2025年场馆租金100万元。"),
     "2024年场馆租金不是100万元。2025年场馆租金100万元。", True),
    (("场馆租金100万元。", "场馆租金200万元。"), "场馆租金不是300万元。", True),
    (("场馆租金100万元。", "场馆租金200万元。"),
     "场馆租金不是100万元。场馆租金分别为100万元和200万元。", False),
    (("2024年传动效率同比不是-15%。", "2025年传动效率同比下降15%。"), "传动效率同比不是-15%。", False),
    pytest.param(("2024年传动效率同比不是-15%。", "2025年传动效率同比下降15%。"),
                 "2024年传动效率同比不是下降15%。2025年传动效率同比为-15%。", True,
                 id="signed_negation_listed"),
    pytest.param(("2024年传动效率同比不是下降15%。", "2025年传动效率同比为-15%。"),
                 "2024年传动效率同比为-15%。", False, id="signed_negation_not_affirmed"),
])
async def test_comparable_fact_conflicts_do_not_depend_on_citation_count(
    originals: tuple[str, str], body: str, allowed: bool,
) -> None:
    """肯定或否定事实无论放在几个片段中，限定、列示和换算的核验一致。"""
    for quotes in (("\n".join(originals),), originals):
        sources = tuple(replace(_SOURCE, citation_id=f"C{index}", source_ref=f"source_{index}", quote=quote)
                        for index, quote in enumerate(quotes, 1))
        references = tuple(source.citation_id for source in sources)
        answer, issues = await validate_task_answer(TaskFinish(
            answer=body + "".join(f"[^{ref}]" for ref in references), citation_ids=references),
            observations=(replace(_OBSERVATION, citations=sources),), is_root=True,
            user_statements=("请依据资料报告场馆租金。",))
        assert bool(answer) is allowed, (quotes, issues)


@pytest.mark.anyio
@pytest.mark.parametrize(("first_original", "body", "allowed"), [
    ("2024年场馆租金100万元。2025年场馆租金200万元。",
     "场馆租金100万元。[^C1]\n\n2025年场馆租金200万元。[^C2]", False),
    ("2024年场馆租金100万元。2025年场馆租金200万元。",
     "场馆租金100万元。[^C1]\n\n按您提供的数据，2025年场馆租金200万元。", False),
    ("2024年场馆租金100万元。2025年场馆租金200万元。",
     "场馆租金100万元。[^C1]\n\n按您提供的数据，2025年场馆租金200万元。[^C1]", False),
    ("2024年场馆租金100万元。2025年场馆租金200万元。",
     "场馆租金100万元。[^C1]\n\n2025年场馆租金200万元。[^C1]", True),
    ("2024年场馆租金100万元。2025年场馆租金200万元。",
     "场馆租金100万元。[^C1]\n\n2025年场馆租金200万元。[^C1][^C2]", True),
    ("2024年场馆租金100万元。",
     "场馆租金100万元。[^C1][^C2]\n\n2025年场馆租金200万元。[^C2]", True),
    ("2024年场馆租金100万元。2025年场馆租金200万元。",
     "2024年场馆租金100万元。[^C1]\n\n按您提供的数据，2025年场馆租金200万元。", True),
    ("2024年场馆租金不是200万元。2025年场馆租金200万元。",
     "场馆租金不是200万元。[^C1]\n\n2025年场馆租金200万元。[^C2]", False),
    ("2024年场馆租金不是200万元。2025年场馆租金200万元。",
     "场馆租金不是200万元。[^C1]\n\n按您提供的数据，2025年场馆租金200万元。", False),
    ("2024年场馆租金不是200万元。2025年场馆租金200万元。",
     "场馆租金不是200万元。[^C1]\n\n按您提供的数据，2025年场馆租金200万元。[^C1]", False),
    ("2024年场馆租金不是200万元。2025年场馆租金200万元。",
     "场馆租金不是200万元。[^C1]\n\n2025年场馆租金200万元。[^C1]", True),
])
async def test_fact_conflicts_require_statements_bound_to_the_same_source(
    first_original: str, body: str, allowed: bool,
) -> None:
    """同源事实可分段列示，其他来源及用户自报的同值不能消除当前来源的分歧。"""
    sources = (replace(_SOURCE, quote=first_original),
               replace(_SOURCE, citation_id="C2", source_ref="second", quote="2025年场馆租金200万元。"))
    references = tuple(dict.fromkeys(marker.reference for marker in answer_citations(body)))
    answer, issues = await validate_task_answer(TaskFinish(answer=body, citation_ids=references),
        observations=(replace(_OBSERVATION, citations=sources),), is_root=True,
        user_statements=("我提供2025年场馆租金200万元。请依据资料报告场馆租金。",))
    assert bool(answer) is allowed, issues
    if not allowed:
        assert issues[0].index == 0


@pytest.mark.anyio
@pytest.mark.parametrize(("originals", "body", "with_calculation", "allowed"), [
    (("2024年场馆租金不是100万元。2025年场馆租金100万元。",),
     "场馆租金不是100万元。[^C1]\n\n计算所得为100万元。[^C1]", True, False),
    (("2024年场馆租金不是100万元。2025年场馆租金100万元。",),
     "场馆租金不是100万元。[^C1]\n\n计算所得2025年场馆租金为100万元。[^C1]", True, True),
    (("场馆租金100万元。", "场馆租金200万元。"),
     "场馆租金200万元。[^C1][^C2]\n\n计算所得为100万元。[^C1]", True, False),
    (("场馆租金100万元。", "场馆租金200万元。"),
     "场馆租金200万元。[^C1][^C2]\n\n计算所得场馆租金为100万元。[^C1]", True, True),
    (("2024年总计100万元。2025年总计200万元。",),
     "总计100万元。[^C1]\n\n2025年总计200万元。[^C1]", False, True),
    (("2024年总计100万元。2025年总计200万元。",), "总计100万元。[^C1]", False, False),
])
async def test_arithmetic_result_does_not_replace_a_source_statement(
    originals: tuple[str, ...], body: str, with_calculation: bool, allowed: bool,
) -> None:
    """计算结果不替代来源业务事实；无计算记录的总计仍按原文及实际引用核对。"""
    sources = tuple(replace(_SOURCE, citation_id=f"C{index}", source_ref=f"source_{index}", quote=quote)
                    for index, quote in enumerate(originals, 1))
    record = CalculationRecord(calculation_ref="derived", value="100", unit="万元", citation_ids=("C1",))
    observed = TaskObservation(tool_ref="task.calculate" if with_calculation else "archive.read", status="success",
        text="已取得资料。", citations=sources, calculations=(record,) if with_calculation else ())
    calculations = (TaskCalculation(calculation_ref=record.calculation_ref, value=record.value, unit=record.unit),)
    answer, issues = await validate_task_answer(TaskFinish(
        answer=body, citation_ids=tuple(source.citation_id for source in sources),
        calculations=calculations if with_calculation else ()),
        observations=(observed,), is_root=True, user_statements=("请依据资料报告各项数量及已有计算结果。",))
    assert bool(answer) is allowed, issues
    if not allowed:
        assert issues[0].index == 0


@pytest.mark.anyio
@pytest.mark.parametrize(("original", "direction"), [
    ("传动效率同比为15%。", 1), ("传动效率同比为-15%。", -1),
    ("传动效率同比下降15%。", -1), ("传动效率同比为0%。", 0),
    ("传动效率为0%。", None), ("传动效率为15%。", None),
])
async def test_signed_change_quote_retains_its_scope_without_requiring_a_repeated_introduction(
    original: str, direction: int | None,
) -> None:
    """自由引导不必重述引文中的比较维度，外层明示的口径、指标和方向仍核对。"""
    source = replace(_SOURCE, quote=original)
    quote = TaskDirectQuote(citation_id="C1", text=original)
    for introduction, allowed in (("原文为", True), ("传动效率环比为", False), ("响应率为", False),
                                  ("传动效率上升为", direction is not None and direction >= 0),
                                  ("传动效率下降为", direction is not None and direction <= 0),
                                  ("传动效率持平为", direction == 0)):
        answer, issues = await validate_task_answer(TaskFinish(
            answer=f"{introduction}“{original}”[^C1]", citation_ids=("C1",), direct_quotes=(quote,)),
            observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
            user_statements=("按原文报告传动效率。",))
        assert bool(answer) is allowed, issues


@pytest.mark.anyio
@pytest.mark.parametrize(("original", "statement", "allowed"), [
    ("传动效率同比为-15%。", "传动效率同比上升-15%。", False),
    ("传动效率同比为15%。", "传动效率同比持平15%。", False),
    ("传动效率同比为0%。", "传动效率同比增长0%。", True),
    ("传动效率同比增长0%。", "传动效率同比为0%。", True),
])
async def test_change_direction_agrees_with_the_signed_comparison(
    original: str, statement: str, allowed: bool,
) -> None:
    source = replace(_SOURCE, quote=original)
    answer, issues = await validate_task_answer(TaskFinish(answer=statement + "[^C1]", citation_ids=("C1",)),
        observations=(replace(_OBSERVATION, citations=(source,)),), is_root=True,
        user_statements=("依据记录报告传动效率。",))
    assert bool(answer) is allowed, issues


@pytest.mark.parametrize(("statement", "supported"), [
    ("已核实远川公司2024年场馆租金0.12亿元。", True),
    ("0.12亿元。", False),
    ("器材维护费0.12亿元。", False),
    ("若2024年场馆租金为0.12亿元。", False),
    ("远川公司2024年场馆租金0.12亿元且资料齐备。", False),
])
def test_numeric_source_summary_requires_a_supported_fact(statement: str, supported: bool) -> None:
    """来源概括中的数量与指标都需有据，另附的定性判断不能借金额通过。"""
    assert supported_quantity_statement(statement, (_SOURCE,)) is supported


@pytest.mark.parametrize(("text", "supported"), [
    ("按你给的金额，保证金为350元。", True), ("您提供的保证金为999元。", False),
    ("按你给的金额，保证金为999元。", False),
    ("你给 8000 公里外的人发一条消息，要等 26 秒。", True),
    ("两笔费用之和为650元。", True),
    ("舱内倒计时11分钟以及你提供的保证金350元。", True),
    ("舱内倒计时11分钟以及你提供的保证金999元。", False),
])
def test_user_supplied_amount_without_observed_sources(text: str, supported: bool) -> None:
    """普通计算仍可交付；无资料时自报金额同样须能回到本次用户输入。"""
    _assert_answer(text, supported, (), user_text="本次保证金为350元。")


@pytest.mark.parametrize(("input_text", "claimed", "supported"), [
    ("我提供本次保证金350元。请复述该金额并查阅场馆租金。", "保证金350元", True),
    ("我提供本次保证金350元。", "保证金360元", False),
    ("我提供本次保证金350元。实际保证金是360元。", "保证金350元", False),
    ("我提供本次预付款350元。", "保证金350元", False),
    ("请核查保证金350元是否属实。", "保证金350元", False),
    ("本次保证金350元，这是真的吗？", "保证金350元", False),
    ("我提供的保证金为“350元”。", "保证金350元", True),
    ("我提供的保证金为“350元”，这个数值有误。实际保证金是360元。", "保证金350元", False),
    ("代码示例如下。\n```\n我提供的保证金为“350元”。\n```", "保证金350元", False),
    ("“保证金350元。”这一说法不实。我提供本次保证金360元。", "保证金350元", False),
    ("我提供的保证金为350元。保证金350元的说法不实。实际保证金360元。", "保证金350元", False),
    ("我提供的保证金为350元。保证金350元的说法不实。实际保证金360元。", "保证金360元", True),
    ("我提供传动效率同比为15%。", "传动效率同比持平15%", False),
    ("我提供传动效率同比为-15%。", "传动效率同比增长-15%", False),
    ("我提供传动效率同比为15%。", "传动效率同比增长15%", True),
    ("我提供传动效率同比增长15%。", "传动效率同比为15%", True),
    ("我提供传动效率同比为-15%。", "传动效率同比下降15%", True),
    ("我提供传动效率同比下降15%。", "传动效率同比为-15%", True),
    ("我提供传动效率同比为0%。", "传动效率同比增长0%", True),
    ("我提供传动效率同比下降0%。", "传动效率同比为0%", True),
    ("我提供传动效率为0%。", "传动效率同比为0%", False),
    ("我提供传动效率同比为0%。", "传动效率为0%", False),
])
def test_user_amount_keeps_its_own_provenance(input_text: str, claimed: str, supported: bool) -> None:
    """用户自己的事实可以和资料结论同段；取值、方向与归属均回到实际用户陈述核对。"""
    _assert_answer(f"按您提供的数据，{claimed}。远川公司2024年场馆租金1,200万元。[^C1]",
                   supported, user_text=input_text)


def test_coordinated_values_keep_the_head_metric_and_both_originals() -> None:
    """并列数值各自继承同一指标；已有两个原件时依旧需要逐个覆盖真实值。"""
    a = replace(_SOURCE, quote="预算5000万元")
    b = replace(a, citation_id="C2", source_ref="second", quote="预算6200万元")
    for text, supported in (
        ("两份资料分别记录预算5000万元和6200万元。", True),
        ("两份资料分别记录预算5000万元和6400万元。", False),
        ("两份资料分别记录预算5000万元和电费6200万元。", False),
    ):
        _assert_answer(text + "[^C1][^C2]", supported, (a, b))


def test_alternative_scope_uses_the_preceding_measure_and_its_own_source() -> None:
    """另一个口径沿用已点名的指标，其限定词和值都要与第二份来源相符。"""
    first = replace(_SOURCE, quote="采样距离100米。")
    second = replace(first, citation_id="C2", source_ref="second", quote="采样距离的室外口径为130米。")
    for qualifier, allowed in (("室外", True), ("室内", False)):
        _assert_answer(f"采样距离100米；另一个{qualifier}口径为130米。[^C1][^C2]", allowed, (first, second))


@pytest.mark.parametrize(("original", "body", "result", "supported"), [
    ("项目预算100万元，实际支出88万元。",
     "项目预算100万元，实际支出88万元，计算所得差额为12万元。", ("12", "万元"), True),
    ("项目预算100万元，实际支出88万元。", "计算所得差额为12亿元。", ("12", "万元"), False),
    ("项目预算100万元，实际支出88万元。", "计算所得差额为17万元。", ("12", "万元"), False),
    ("项目预算100万元，实际支出88万元。", "计算所得维修费为12万元。", ("12", "万元"), False),
    ("租金6万元。", "按租金计算，翻倍后为11万元。", ("12", "万元"), False),
    ("年度维修费12万元。", "计算所得年度维修费为12万元。", ("12", "万元"), True),
    ("原值100%，现值115%。", "计算所得上升15%。", ("15", "%"), True),
    ("原值100%，现值115%。", "计算所得下降15%。", ("15", "%"), False),
    ("原值100%，现值115%。", "计算所得持平15%。", ("15", "%"), False),
    ("原值100%，现值85%。", "计算所得下降15%。", ("-15", "%"), True),
    ("原值100%，现值85%。", "计算所得增长-15%。", ("-15", "%"), False),
    ("原值100%，现值115%。", "计算所得下降-15%。", ("15", "%"), False),
    ("原值100%，现值85%。", "计算所得同比为-15%。", ("-15", "%"), True),
    ("原值100%，现值100%。", "计算所得持平0%。", ("0", "%"), True),
    ("原值100%，现值100%。", "计算所得下降0%。", ("0", "%"), True),
])
def test_arithmetic_result_requires_evidence_for_named_metric(
    original: str, body: str, result: tuple[str, str], supported: bool,
) -> None:
    """计算记录核对有向数量；另行命名的指标仍需原文佐证。"""
    calculation = CalculationRecord(calculation_ref="derived", value=result[0], unit=result[1], citation_ids=("C1",))
    _assert_answer(body + "[^C1]", supported, (replace(_SOURCE, quote=original),), calculation=calculation)


def test_narrative_duration_does_not_consume_an_unrelated_calculation() -> None:
    record = CalculationRecord(calculation_ref="difference", value="12", unit="万元", citation_ids=("C1",))
    source = replace(_SOURCE, quote="项目预算100万元，实际支出88万元。")
    _assert_answer("往返飞行合计11分钟。\n\n计算所得差额为12万元。[^C1]", True, (source,), calculation=record)
    _assert_answer("计算所得差额为17万元。", False, (source,), calculation=record)


@pytest.mark.parametrize(("intro", "body", "supported"), [
    ("按约定（报告期间：2025年度；金额单位：亿元）。", "场馆租金30,000万元，即3.00亿元。费用120万美元。", True),
    ("金额单位：亿元。", "场馆租金30,000万元。费用120万美元。", False),
    ("金额单位：亿元。", "场馆租金30,000万元，即3.00亿元；成本30,000万元。", False),
    ("原报告金额单位：亿元。", "场馆租金30,000万元。", True),
    ("金额单位：亿元。\n\n金额单位：万元。", "场馆租金3.00亿元。", False),
    ("金额单位：亿元。金额单位：万美元。", "场馆租金3.00亿元。费用120万美元。", True),
    ("金额单位：亿元。金额单位：美元。", "场馆租金3.00亿元。费用120万美元。", False),
    ("金额单位：亿元。\n> 原报告说明，金额单位：万元。\n\n原报告（金额单位：万元）。", "场馆租金3.00亿元。", True),
])
def test_declared_display_unit_applies_to_each_same_currency_metric(intro: str, body: str, supported: bool) -> None:
    """声明的展示单位只约束同一币种；其他指标的同值与描述原报告的单位分别处理。"""
    citation = replace(_SOURCE, quote="场馆租金30000万元，成本30000万元，费用120万美元。")
    _assert_answer(intro + "\n\n" + body + "[^C1]", supported, (citation,))


@pytest.mark.parametrize(("instruction", "body", "supported"), [
    (("金额统一按亿元列示。核对租金。", "已补交更正后的原件。"), _ORIGINAL, False),
    (("金额统一按亿元列示。", "已补交原件。原报告认为，金额单位为万元。"
       "若预算获批，金额统一按万元列示。请说明原文件的金额单位。"), _ORIGINAL, False),
    ("核对租金。金额统一按亿元列示。", "远川公司2024年场馆租金为0.12亿元，同比减少8%。", True),
    ("核对租金。金额统一按亿元列示。", "金额单位：万元。\n远川公司2024年场馆租金0.12亿元。", False),
    ("核对租金。金额统一按亿元列示。更正，金额改按万元列示。", _ORIGINAL, True),
    (("金额统一按亿元列示。", "撤销该约定。"), _ORIGINAL, True),
    ("原文是“金额统一按亿元列示。”", _ORIGINAL, True),
    ("金额统一按亿元列示吗？", _ORIGINAL, True),
    ("甲项目金额采用亿元，乙项目金额采用万元。", _ORIGINAL, True),
])
def test_current_display_instruction_checks_the_delivered_metrics(
    instruction: str | tuple[str, ...], body: str, supported: bool,
) -> None:
    _assert_answer(body + "[^C1]", supported, user_text=instruction)


@pytest.mark.parametrize(("reported", "excerpt", "marker", "supported"), [
    ("场馆租金3.00亿元，同比增长20%", "场馆租金30000万元，同比增长20%", "C1", True),
    ("场馆租金30000万元，同比增长20%", "场馆租金30000万元，同比增长20%", "C1", False),
    ("场馆电费3.00亿元，同比增长20%", "场馆租金30000万元，同比增长20%", "C1", False),
    ("场馆租金3.00亿元，同比增长20%", "场馆租金30000万元，同比增长21%", "C1", False),
    ("场馆租金3.00亿元，同比增长20%", "场馆租金30000万元，同比增长20%", "C2", False),
    ("场馆租金3.00亿元，计算所得维修费9亿元", "场馆租金30000万元，同比增长20%", "C1", False),
])
def test_cited_original_units_require_a_separate_report_in_the_declared_unit(
    reported: str, excerpt: str, marker: str, supported: bool,
) -> None:
    """引文冠语不改变原文指标；不同指标、错误计算、自写金额或错绑脚注不能借用原单位。"""
    original = "海梧公司2025年度场馆租金30000万元，同比增长20%。"
    a = replace(_SOURCE, quote=original)
    b = replace(_SOURCE, citation_id="C2", source_ref="cost", quote=original.replace("场馆租金", "场馆电费"))
    body = (f"金额单位：亿元。\n海梧公司2025年度{reported}。\n"
            f"依据：海梧公司简报演练（rev2025_v1）原文“海梧公司2025年度{excerpt}。”[^{marker}]")
    _assert_answer(body, supported, (a, b))


@pytest.mark.parametrize(("summary", "attribution", "supported"), [
    ("2024年度场馆租金为1,200万元，即0.12亿元，同比减少8%。", "依据为", True),
    ("2024年度维修费为1,200万元，即0.12亿元，同比减少8%。", "依据为", False),
    ("2024年度场馆租金为1,200万元，即1.20亿元，同比减少8%。", "依据为", False),
    ("2023年度场馆租金为1,200万元，即0.12亿元，同比减少8%。", "依据为", False),
    ("2024年度场馆租金为1,200万元，即0.12亿元，同比减少8%。", "长溪公司的经营器材费为", False),
])
def test_named_metrics_and_declared_excerpt_keep_their_own_scopes(
    summary: str, attribution: str, supported: bool,
) -> None:
    body = ("按本项目约定，报告期间为2024年度，金额单位为亿元。\n\n"
            f"已核实的场馆租金及同比变化：{summary}{attribution}“{_ORIGINAL}”[^C1]")
    _assert_answer(body, supported, direct_quotes=(TaskDirectQuote(citation_id="C1", text=_ORIGINAL),))


@pytest.mark.parametrize(("text", "supported"), [
    ("已核实部分：海梧公司2025年度场馆租金为30,000万元（即3.00亿元），同比增长20%。[^C2]", True),
    ("2025年度场馆租金为30,000万元（即2.50亿元）。[^C2]", False),
    ("2025年度场馆租金为30,000万元（即维修费3.00亿元）。[^C2]", False),
    ("资料分别记载场馆租金30,000万元和2.50亿元。[^C2]", True),
    ("资料已核实2025年度场馆租金50万元是否触发补件规则？", False),
    ("资料已核实2025年度场馆租金3亿元是否触发补件规则？", True),
    ("请问“简报披露2025年度场馆租金为50万元”的说法是否属实？", True),
    ("资料已核实2025年度场馆租金3亿元，请问“简报披露场租50万元，同比下降90%”是否属实？", True),
    ("资料已核实2025年度场馆租金50万元并请问“简报披露场租3亿元”的说法是否属实？", False),
    ("简报披露“2025年度场馆租金为50万元”。请问预算是否需要调整？", False),
    ("预算是1,500万元吗？", True),
    ("预算是否为500万元？2025年度场馆租金为3.00亿元。[^C2]", True),
    ("2025年度场馆租金为5万元，预算是500万元吗？", False),
    ("预算是否为500万元？2025年度场馆租金为5万元。[^C2]", False),
])
def test_clarification_distinguishes_asked_values_and_reported_amounts(text: str, supported: bool) -> None:
    """括号换算沿用前项指标；向用户询问的预算和独立披露的金额各自判定。"""
    citation = replace(_SOURCE, citation_id="C2", quote="海梧公司2025年度场馆租金30000万元，同比增长20%。"
                       "海梧公司2024年度场馆租金25000万元。")
    observations = [replace(_OBSERVATION, citations=(citation,))]
    issue = quantity_issue(text, answer_citations(text), observations, (),
                                  citations={citation.citation_id: citation}, clarification=True)
    assert (issue is None) is supported


def test_source_claims_require_their_own_readable_citation() -> None:
    source = replace(_SOURCE, quote="距离为120厘米。数量为18件。")
    _assert_answer("距离为1.2米。[^C1]\n\n数量为18件。", False, (source,))
    _assert_answer("已核实数量为18件。", False, ())
    _assert_answer("简报披露下列指标。其场馆租金为20万元。", False, ())
    _assert_answer("其数量为18件。", False, (source,))
    _assert_answer("成本为7万元。数量为18件。[^C1]", False, (source,))
    issue = quantity_issue("北区场地费用20万元。", (), (), (), citations={},
                           requested_fields=("南区场地费用", "北区场地费用"))
    assert issue and issue.code.startswith("quantity_")
    _assert_answer("简报披露：\n| 指标 | 金额（万元） |\n|---|---|\n| 场馆租金 | 20 |", False, ())
    _assert_answer("根据《甲表》：\r| 指标 | 金额（万元） |\r|---|---|\r| 场馆租金 | 20 |", False, ())


@pytest.mark.parametrize(("attribution", "amount", "issue_index"), [
    ("。\n\n周报披露", 10, None), ("。周报披露", 20, 1), ("，周报披露", 10, None),
    ("。根据《甲表》，", 10, None), ("。根据《甲表》，", 20, 1),
])
def test_mixed_narrative_and_report_bind_only_the_attributed_claim(
    attribution: str, amount: int, issue_index: int | None,
) -> None:
    source = replace(_SOURCE, source_label="甲表", quote="场馆租金10万元。")
    text = f"舱内屏幕显示11分钟倒计时{attribution}场馆租金{amount}万元。[^C1]"
    issue = quantity_issue(text, answer_citations(text), (), (), citations={"C1": source})
    if issue_index is None:
        assert issue is None
    else:
        assert issue and issue.code.startswith("quantity_") and issue.index == issue_index


@pytest.mark.parametrize(("original", "statements", "converted"), [
    ("设备读数为125厘米，误差为2厘米。", ("距离统一按米列示。",), "设备读数为1.25米，误差为0.02米。"),
    ("设备用时1秒。", ("时间统一按分钟列示。",), ""),
    ("设备读数30000万元。", ("金额统一按亿元列示。", "撤销该约定。"), ""),
])
def test_display_uses_exact_conversion_and_current_setting(
    original: str, statements: tuple[str, ...], converted: str,
) -> None:
    assert checked_quote_display(original, statements) == converted


def test_calculation_compares_short_subjects_only_for_one_shared_source_metric() -> None:
    a = replace(_SOURCE, quote="星桥计划装机容量：12 MW。")
    b = replace(_SOURCE, citation_id="C2", quote="北辰计划装机容量：14 MW。")
    calc = CalculationRecord(calculation_ref="derived", value="2", unit="MW", citation_ids=("C1", "C2"))
    text = "星桥为12 MW，北辰为14 MW，差额为2 MW。[^C1][^C2]"
    _assert_answer(text, True, (a, b), calculation=calc)
    _assert_answer(text, False, (a, replace(b, quote="北辰计划额定功率：14 MW。")), calculation=calc)
    _assert_answer(text.replace("星桥为12 MW，北辰为14 MW", "星桥为14 MW，北辰为12 MW"),
                   False, (a, b), calculation=calc)


@pytest.mark.parametrize(("original", "reply", "allowed"), [
    ("水杉队领用入馆券7张。", "水杉队领取了7张入馆券。", False),
    ("木工组雕刻徽章7件。", "木工组雕刻了7件徽章。", True),
    ("水杉队领用入馆券7张。", "海棠队领用了7张入馆券。", False),
    ("水杉队领用入馆券7张。", "水杉队领用了7张纪念券。", False),
    ("水杉队领用入馆券7张。", "水杉队发放了7张入馆券。", False),
    ("水杉队领用入馆券7张。", "水杉队领用了8张入馆券。", False),
    ("水杉队领用入馆券7张。", "水杉队领用了7张入馆券。", True),
    ("木工组雕刻徽章7件。", "木工组雕刻了7件拼图。", False),
    ("维修组退回了2台打印机。", "维修组退回打印机2台。", True),
    ("维修组退回了2台打印机。", "维修组接收打印机2台。", False),
    ("西区安装备用电源3套。", "西区安装了3套备用电源。", True),
    ("西区安装备用电源3套。", "西区安装了3台备用电源。", False),
    ("西区计划安装备用电源3套。", "西区安装了3套备用电源。", False),
    ("配送组发放了5箱雨具。", "配送组发放了5箱药品。", False),
])
def test_counted_object_can_follow_its_measure_without_changing_the_action(
    original: str, reply: str, allowed: bool,
) -> None:
    """量词位置变化保留完整物品名，拒绝替换主体、物品、动作、单位或数量。"""
    _assert_answer(reply + "[^C1]", allowed, (replace(_SOURCE, quote=original),))


@pytest.mark.anyio
@pytest.mark.parametrize(("claim", "accepted"), (
    ("记录编号为 ID-013E0B。", True),
    ("记录编号为 ID-13E0B。", False),
    ("记录编号为 ID-013E0b。", False),
    ("记录编号为 ID-012CFF。", False),
    ("记录编号为 ID-013E0B，实测重 30kg。", False),
    ("记录编号为 ID-013E0B，领取了 12 张。", False),
))
async def test_exact_receipt_identifier_is_not_an_amount(claim: str, accepted: bool) -> None:
    """相同命名空间的回执编号须逐字一致，独立的数量断言不能借用编号作为依据。"""
    source = replace(CITATION, source_ref="result_" + "a" * 32,
                     source_version_ref="snapshot_sha256:" + "b" * 64, quote='{"code": "ID-013E0B"}')
    result, issues = await validate_task_answer(TaskFinish(answer=claim + "[^C1]", citation_ids=("C1",)),
        observations=(replace(_OBSERVATION, tool_ref="task.observe", citations=(source,)),), is_root=True)
    assert (result is not None) == accepted
    if not accepted:
        assert any(i.code.startswith("quantity_") or i.code == "result_identifier_mismatch" for i in issues)


@pytest.mark.anyio
@pytest.mark.parametrize("variant", [
    "valid", "no_result", "unlisted", "different_value", "ambiguous", "made_up",
    "wrong_order", "wrong_unit", "wrong_operation", "wrong_result", "wrong_scope", "code",
])
async def test_calculation_marker_is_bound_to_all_actual_operand_sources(variant: str) -> None:
    """计算脚注只对本轮成功且已声明的记录有效，仍须核对数值、单位和每一条输入引用。"""
    texts = ("东站领用展卡32张。", "西站领用展卡11张。")
    sources = tuple(replace(_SOURCE, citation_id=f"C{i}", source_ref=f"file_{i}", quote=text)
                    for i, text in enumerate(texts, 1))
    record = CalculationRecord(calculation_ref="delta", value="21.000000", unit="张", citation_ids=("C1", "C2"))
    observed = replace(_OBSERVATION, citations=sources, text="材料")
    receipt = TaskObservation(tool_ref="calculator.compute", status="success", text="计算结果：21张",
        citations=sources, calculations=(record,), data={"operation": "subtract", "calculation_ref": "delta",
            "operands": [{"fact_ref": "a", "value": "32", "unit": "张"},
                         {"fact_ref": "b", "value": "11", "unit": "张"}]})
    if variant == "ambiguous":
        observed = replace(observed, citations=(*sources, replace(_SOURCE, citation_id="delta")))
    equation = {
        "wrong_order": "算式为 11张 - 32张 = 21张。",
        "wrong_unit": "算式为 32份 - 11张 = 21张。",
        "wrong_operation": "算式为 32张 + 11张 = 21张。",
        "wrong_result": "算式为 32张 - 11张 = 23张。",
        "wrong_scope": "其他部门遗失 32张 - 11张 = 21张。",
    }.get(variant, "算式为 32张 - 11张 = 21张。")
    footnote = {"made_up": "[^elsewhere]", "code": "`[^delta]`"}.get(variant, "[^delta]")
    decision = TaskFinish(
        answer=("" if variant == "code" else "东站领用展卡32张。[^C1]\n西站领用展卡11张。[^C2]\n")
               + equation + footnote,
        citation_ids=("C1",) if variant == "unlisted" else ("C1", "C2"),
        calculations=(TaskCalculation(calculation_ref="delta",
            value="27" if variant == "different_value" else "21", unit="张"),))
    answer, issues = await validate_task_answer(decision, observations=(
        (observed,) if variant == "no_result" else (observed, receipt)),
        is_root=True, user_statements=("东站比西站多领用多少张展卡？列出算式，注明依据。",))
    if variant == "valid":
        assert answer and not issues, issues
        assert answer.citations == sources and "[^delta]" not in answer.text
        assert answer.text.endswith("[^1][^2]")
    else:
        assert not answer and issues
