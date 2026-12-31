"""普通核查事项与其逐字出处、当前主体和未核范围。"""

from collections.abc import Mapping
from dataclasses import replace

import pytest

from agent_contracts.tasks.models import (
    ANSWER_CHECKS_MAX,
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
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.models import TaskState
from app.application.tasks.ports import TaskToolContext
from tests.unit.tasks.support import CITATION, ScriptModel, Tool, native_tool_turn, setup_run, tool_object


def declaration(checks: Mapping[str, tuple[int, ...]], *texts: str) -> TaskAnswerDeclaration:
    quotes = tuple(TaskDirectQuote(citation_id=f"C{index}", text=text) for index, text in enumerate(texts, start=1))
    return TaskAnswerDeclaration(citation_ids=tuple(q.citation_id for q in quotes), direct_quotes=quotes,
                                 checks=tuple(AnswerCheck(name=name, quotes=refs) for name, refs in checks.items()))


@pytest.mark.anyio
async def test_preparation_cannot_expand_scope_beyond_one_complete_declaration() -> None:
    """补答可复核原项目或补满剩余位置，不能使最终清单超过单次声明容量。"""
    names = tuple(f"项目{n}" for n in range(ANSWER_CHECKS_MAX))
    goal = ("、".join((*names, "新增项目")),)
    for name, previous, full in ((names[0], names, False), ("新增项目", names[:-1], False),
                                 ("新增项目", names, True)):
        _, issues = await validate_task_answer(declaration({name: ()}), observations=(), is_root=True,
                                               user_statements=goal, check_scope=previous)
        assert [issue.code for issue in issues] == (["check_scope_full"] if full else [])


def test_one_name_cannot_add_another_line_to_withdrawal_confirmation() -> None:
    name = "距离\n· 湿度"
    issue = verify_checks(declaration({name: ()}), (name,), {})
    assert issue and issue.code == "check_outside_request"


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
    assert result.partial_reason == "evidence_incomplete"


@pytest.mark.anyio
@pytest.mark.parametrize("refs", [(0, 1), (1, 0), (0, 0)])
async def test_each_requested_measure_requires_its_own_sentence(refs: tuple[int, int]) -> None:
    """分别核实距离和湿度，拒绝对调或重复使用其他字段的引文。"""
    goal = ("北岸大学的距离是多少米？湿度呢？",)
    decision = declaration({"北岸大学的距离": (refs[0],), "湿度": (refs[1],)},
                           "北岸大学的距离为25米。", "北岸大学的湿度为60%。")
    sources = tuple(replace(CITATION, citation_id=q.citation_id, quote=q.text) for q in decision.direct_quotes)
    observations = (TaskObservation(tool_ref="archive.read", status="success", text="已读", citations=sources),)
    finish = checked_answer(decision, goal)
    assert isinstance(finish, TaskFinish)
    result, issues = await validate_task_answer(finish, observations=observations, is_root=True, user_statements=goal)
    if refs != (0, 1):
        assert not result and issues[0].code == "check_source_missing"
    else:
        assert result and not issues and result.partial_reason is None and not result.limitations
        assert result.citations == sources and all(q.text in result.text for q in decision.direct_quotes)


@pytest.mark.anyio
@pytest.mark.parametrize("text", ["湿度计与北岸大学的距离为25米。", "湿度暂未记录，测量点与北岸大学的距离为25米。"])
async def test_distance_quote_cannot_resolve_an_omitted_measurement(text: str) -> None:
    """改稿只重新声明距离。引用提及其他事项，不能替代逐项关联。"""
    goal = ("请核查距离和湿度。",)
    draft = checked_answer(declaration({"距离": (0,)}, text), goal)
    assert isinstance(draft, TaskFinish)
    read = TaskObservation(tool_ref="archive.read", status="success", text="已读",
                           citations=(replace(CITATION, quote=text),))
    result, issues = await validate_task_answer(draft, observations=(read,), is_root=True, user_statements=goal,
                                                check_scope=("距离", "湿度"))
    assert not issues and result and result.partial_reason == "evidence_incomplete"
    assert text in result.text and result.text.count("尚未核实湿度。") == 1


@pytest.mark.anyio
async def test_all_unverified_items_share_one_visible_gap() -> None:
    """仅有缺项时合并本稿与改稿漏列的事项，避免重复提示。"""
    goal = ("核查距离和湿度。",)
    draft = checked_answer(declaration({"距离": ()}), goal)
    assert isinstance(draft, TaskFinish)
    result, issues = await validate_task_answer(draft, observations=(), is_root=True, user_statements=goal,
                                                check_scope=("距离", "湿度"))
    assert not issues and result and result.partial_reason == "evidence_incomplete"
    assert result.text.count("尚未核实") == 1 and "尚未核实距离、湿度。" in result.text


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


@pytest.mark.parametrize(("texts", "refs", "invalid", "hint"), [
    ((), (0,), "0", "direct_quotes 为空"),
    (("距离为25米。",), (1,), "1", "可用序号为 0。"),
    (("距离为25米。", "湿度为60%。"), (1, 2, 4), "2、4", "可用序号为 0 至 1。"),
])
def test_unknown_quote_reports_the_current_list_and_offending_values(
    texts: tuple[str, ...], refs: tuple[int, ...], invalid: str, hint: str,
) -> None:
    """先报告同项中全部越界值。没有原句时明确给出缺证写法，不生成负数上界。"""
    issue = verify_checks(declaration({"湿度": (), "距离": refs}, *texts), ("湿度和距离",), {})
    assert issue and (issue.code, issue.field, issue.index) == ("check_quote_unknown", "checks", 1)
    assert f"checks[1].quotes 中的序号 {invalid} 无效" in issue.message and hint in issue.message
    if not texts:
        assert "[]" in issue.message and "-1" not in issue.message


@pytest.mark.anyio
async def test_quote_index_feedback_reaches_the_model_before_explicit_correction() -> None:
    """来源编号不能替代原句下标，下一轮须由智能体明确改选。"""
    sources = (replace(CITATION, quote="距离为25米。"), replace(CITATION, citation_id="C2", quote="湿度为60%。"))

    async def read(_: TaskToolContext) -> TaskObservation:
        return TaskObservation(tool_ref="knowledge.search", status="success", text="已读取", citations=sources)

    model = ScriptModel(native_tool_turn(("knowledge.search", {})), *(
        native_tool_turn(("task.prepare_answer", {
            "direct_quotes": [{"citation_id": item.citation_id, "text": item.quote} for item in sources],
            "checks": [{"name": "距离", "quotes": [0]}, {"name": "湿度", "quotes": [index]}],
        })) for index in (2, 1)
    ))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    task = await runner.run(store._save_run(run.model_copy(update={"goal": "请核查距离和湿度。"})))
    assert task.state is TaskState.COMPLETED and task.result and task.result.citations == sources
    assert len(model.requests) == 3
    request = model.requests[-1]
    feedback = tool_object(request, "task.prepare_answer")
    assert isinstance(issues := feedback["issues"], list)
    assert issues[0]["code"] == "check_quote_unknown" and "序号 2 无效" in issues[0]["message"]
    assert "可用序号为 0 至 1" in issues[0]["message"]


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
