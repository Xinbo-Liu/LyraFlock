"""同一条已核实测站记录在不同口径下的采纳、澄清与撤回。"""

import json
from dataclasses import replace
from datetime import date

import pytest

from agent_contracts.tasks.models import TaskFinish, TaskObservation
from agent_contracts.tasks.sources import AttachmentSourceBinding
from app.application.answers.citations import quote_body
from app.application.answers.definitions import DefinitionScope
from app.application.answers.evidence import AnswerEvidence
from app.application.answers.policy import AnswerPolicy
from app.application.answers.semantics import review_semantics
from app.application.answers.table_evidence import TableSelection, selected_cells
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.models import TaskState
from app.application.tasks.ports import TaskToolContext
from app.schemas.domain_definitions import DefinitionCommand, DomainDefinition
from tests.unit.answers.test_table_evidence import _frame, _record
from tests.unit.tasks.support import CITATION, ScriptModel, Tool, native_tool_turn, setup_run

QUESTION = "YS-51 实际采集用了多少秒，存在哪里？"
RULE = DomainDefinition(term="实际采集用时", sheet="测站", column="采样时长（秒）", basis="测站手册第三节",
                        aliases=["净采集时间"], excluded=["预计时长（秒）"])


class Directory:
    def __init__(self, rule: DomainDefinition = RULE) -> None:
        self.rules: tuple[DomainDefinition, ...] = (rule,)
        self.calls: list[DefinitionScope] = []

    async def published(self, scope: DefinitionScope) -> tuple[DomainDefinition, ...]:
        self.calls.append(scope)
        return self.rules


def _station(*, whole: bool = False, total: bool = False) -> TaskObservation:
    frame = _frame()
    frame["column_end"] = 4
    titles = ("编号", "全程作业耗时（秒）" if whole else "预计时长（秒）", "采样时长（秒）", "保存位置")
    frame["headers"] = [[f"{c}2", title, None, "General", False, 1, 1] for c, title in zip("ABCD", titles, strict=True)]
    frame["cells"] = [[f"{c}7", value, None, "General", False, 1, 1]
                      for c, value in zip("ABCD", ("YS-51", "25", "18", "东站"), strict=True)]
    if total:
        frame["column_end"] = 5
        headers, records = frame["headers"], frame["cells"]
        assert isinstance(headers, list) and isinstance(records, list)
        headers.append(["E2", "作业总耗时（秒）", None, "General", False, 1, 1])
        records.append(["E7", "31", None, "General", False, 1, 1])
    return _record(frame=frame)


def _finish(item: TaskObservation, *times: str) -> TaskFinish:
    chosen = selected_cells((TableSelection("C1", ("A7", *times, "D7")),), (item,))
    return TaskFinish(answer=quote_body(chosen), citation_ids=("C1",), direct_quotes=chosen)


@pytest.mark.anyio
async def test_estimate_is_not_an_actual_reading_and_sampling_is_not_a_total() -> None:
    item = _station()
    answer, issues = await validate_task_answer(_finish(item, "B7"), observations=(item,),
                                                user_statements=(QUESTION,), is_root=True)
    assert not answer and issues[0].code == "domain_field_mismatch"
    chosen = selected_cells((TableSelection("C1", ("A7", "C7")),), (item,))
    missing_location = TaskFinish(answer=quote_body(chosen), citation_ids=("C1",), direct_quotes=chosen)
    answer, issues = await validate_task_answer(missing_location, observations=(item,), user_statements=(QUESTION,),
                                                is_root=True)
    assert not answer and issues[0].code == "domain_field_mismatch" and "位置" in issues[0].message
    sampling = _finish(item, "C7")
    answer, issues = await validate_task_answer(sampling, observations=(item,), is_root=True,
                                                user_statements=(QUESTION,))
    assert answer and not issues and not answer.partial_reason
    assert all(s in answer.text for s in ("采样时长", "18", "东站", "尚不能")) and "25" not in answer.text
    answer, issues = await validate_task_answer(sampling, observations=(item,), is_root=True,
                                                user_statements=("YS-51 完整作业耗时是多少秒？",))
    assert answer and not issues and answer.partial_reason == "evidence_incomplete" and "尚未核实" in answer.text
    answer, issues = await validate_task_answer(_finish(item, "B7"), observations=(item,),
                                                user_statements=("YS-51 预计时长是多少秒？",), is_root=True)
    assert answer and not issues and "25" in answer.text and not answer.partial_reason


@pytest.mark.anyio
async def test_published_meaning_is_rechecked_against_each_authorized_original() -> None:
    item = _station()
    directory = Directory()
    source, = item.citations
    for question in (QUESTION, "YS-51 净采集时间和保存位置"):
        answer, issues = await validate_task_answer(_finish(item, "C7"), observations=(item,), definitions=directory,
                                                    user_statements=(question,), is_root=True)
        assert answer and not issues and "已发布" in answer.text and "18" in answer.text and "东站" in answer.text
        assert RULE.basis not in answer.text and "25" not in answer.text
    assert source.space_ref
    assert directory.calls == [DefinitionScope(source.space_ref, source.source_ref, source.source_version_ref)] * 2
    for fields in (("B7", "C7"), ("B7",)):
        answer, issues = await validate_task_answer(_finish(item, *fields), observations=(item,), definitions=directory,
                                                    user_statements=(QUESTION,), is_root=True)
        assert not answer and issues[0].code == "domain_field_mismatch"
    for rules in ((), (RULE.model_copy(update={"sheet": "同名旧表"}),),
                  (RULE.model_copy(update={"valid_from": date(2099, 1, 1)}),)):
        directory.rules = rules
        answer, issues = await validate_task_answer(_finish(item, "C7"), observations=(item,), definitions=directory,
                                                    user_statements=(QUESTION,), is_root=True)
        assert answer and not issues and "已发布" not in answer.text and "尚不能" in answer.text


@pytest.mark.anyio
async def test_ambiguous_request_waits_with_a_verified_report_and_resumes_with_the_confirmed_field() -> None:
    item = _station(whole=True)

    async def read(_: TaskToolContext) -> TaskObservation:
        return item

    model = ScriptModel(native_tool_turn(("knowledge.search", {})), native_tool_turn(("task.prepare_answer", {
        "rows": [{"citation_id": "C1", "cells": ["A7", "C7", "D7"]}],
    })))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    result = await runner.run(store._save_run(run.model_copy(update={"goal": QUESTION})))
    assert result.state is TaskState.WAITING_INPUT and result.question
    assert "全部作业" in result.question and result.result
    assert "东站" in result.result.text
    for choice, cell in (("只看采样环节", "C7"), ("完整作业", "B7")):
        questions: list[str] = []
        answer, issues = await validate_task_answer(_finish(item, cell), observations=(item,), is_root=True,
                                                    clarifications=questions, user_statements=(QUESTION, choice))
        assert answer and not issues and not questions and not answer.partial_reason


@pytest.mark.anyio
async def test_personal_setting_scoped_to_users_authorized_history_and_withdrawn() -> None:
    item = _station()
    ask = "沿用本会话的实际采集用时约定。" + QUESTION
    for previous, expected in ((["本会话的实际采集用时采用采样时长。"], True),
                               (["本会话的实际采集用时采用采样时长。", "撤销本会话的实际采集用时约定。"], False),
                               ([], False)):
        policy = AnswerPolicy.from_statements((ask,), history=[
            {"role": "user", "source_message_id": str(i), "agreement_sequence": i, "text": text}
            for i, text in enumerate(previous, 1)
        ])
        answer, issues = await validate_task_answer(_finish(item, "C7"), observations=(item,), is_root=True,
                                                    review=policy.review(AnswerEvidence.read((item,))))
        assert answer and not issues and ("用户约定" in answer.text) == expected


@pytest.mark.anyio
async def test_direct_workbook_cannot_load_a_shared_definition_from_its_name() -> None:
    directory = Directory()
    binding = AttachmentSourceBinding(conversation_id="chat", attachment_ref="01958d5d-2025-7111-8000-135795111117",
                                      content_digest="2" * 64)
    cells = [("B2", "预计时长（秒）"), ("C2", "采样时长（秒）"), ("B7", "25"), ("C7", "18")]
    item = TaskObservation(tool_ref="attachment.read", status="success", text="校核", source_bindings=(binding,),
        citations=tuple(replace(CITATION, citation_id=cell, source_label="样本.xlsx", quote=text,
                                source_ref=binding.attachment_ref, source_version_ref=binding.content_digest,
                                content_digest="sha256:" + binding.content_digest,
                                locator=json.dumps({"locator_kind": "attachment", "sheet": "测站", "character": 0,
                                                    "cell": cell, "formula_cache": False})) for cell, text in cells))


    for cell in ("B7", "C7"):
        finish = TaskFinish(answer="原表摘录", citation_ids=(cell,))
        result = await review_semantics(finish, {}, (QUESTION,), (item,), directory)
        assert not directory.calls
        if cell == "B7":
            assert result.issue
        else:
            assert "尚不能" in result.note


@pytest.mark.anyio
async def test_whole_or_unspecified_duration_in_the_five_column_table() -> None:
    item = _station(total=True)
    for cell in ("B7", "C7", "E7"):
        answer, issues = await validate_task_answer(_finish(item, cell), observations=(item,), is_root=True,
                                                    user_statements=("YS-51 的作业总耗时是多少秒？",))
        if cell == "E7":
            assert answer and not issues and "E2" in answer.text and "E7" in answer.text and "31" in answer.text
        else:
            assert not answer and issues
    for cell in ("C7", "E7"):
        clarifications: list[str] = []
        answer, issues = await validate_task_answer(_finish(item, cell), observations=(item,), is_root=True,
                                                    user_statements=("YS-51 用了多久？",),
                                                    clarifications=clarifications)
        assert answer and not issues and clarifications and answer.partial_reason == "evidence_incomplete"


def test_invalid_or_unreviewed_changes_do_not_create_definitions() -> None:
    with pytest.raises(ValueError):
        DefinitionCommand(action="publish", entry_id=1, operation_ref="unreviewed_change", expected_revision=1,
                          definition=RULE)
    with pytest.raises(ValueError):
        DomainDefinition.model_validate({**RULE.model_dump(), "excluded": [RULE.column]})
