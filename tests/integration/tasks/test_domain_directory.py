"""真实 PostgreSQL 上验证成员候选隔离、试点开关、冲突和修订可追溯性。"""

import asyncio
from dataclasses import replace

import pytest

from app.application.answers.definitions import DefinitionConflict, DefinitionScope
from app.application.tasks.answer_validation import validate_task_answer
from app.infrastructure.domain_definitions import PostgresDefinitionDirectory
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.domain_definitions import DefinitionCommand, DefinitionView, DomainDefinition
from tests.unit.answers.test_semantics import QUESTION, _finish, _station


@pytest.mark.anyio
async def test_definition_lifecycle(postgres_core_database: PostgresDatabase) -> None:
    record = _station()
    source, = record.citations
    assert source.space_ref
    scope = DefinitionScope(source.space_ref, source.source_ref, source.source_version_ref)
    rule = DomainDefinition(term="实际采集用时", column="采样时长（秒）", sheet="测站", basis="作业手册")
    async with postgres_core_database as pool:
        directory = PostgresDefinitionDirectory(pool)

        async def change(actor: str, command: DefinitionCommand | None = None) -> DefinitionView:
            return await directory.manage(scope, actor=actor, administrator=actor in {"admin", "platform"},
                                          platform=actor == "platform", command=command)

        async def question(*, expected_published: bool) -> None:
            answer, issues = await validate_task_answer(
                _finish(record, "C7"), observations=(record,), definitions=directory,
                user_statements=(QUESTION,), is_root=True,
            )
            assert not issues and answer and "18" in answer.text and "东站" in answer.text
            assert ("已发布" in answer.text) == expected_published
            assert ("尚不能" in answer.text) != expected_published

        submit = DefinitionCommand(action="submit", origin="agent", definition=rule,
                                   expected_revision=0, operation_ref="submission_agent_1")
        first = await change("member", submit)
        assert first.entries[0].mine and first.entries[0].state == "pending"
        assert await change("member", submit) == first
        assert not (await change("peer")).entries
        publish = DefinitionCommand(action="publish", entry_id=1, expected_revision=1,
                                    operation_ref="admin_publish_01")
        with pytest.raises(DefinitionConflict):
            await change("member", publish)
        assert not await directory.published(scope)
        await change("admin", publish)
        await question(expected_published=False)
        assert not await directory.published(scope)
        pilot = DefinitionCommand(action="enable", expected_revision=2, operation_ref="platform_enable_1")
        with pytest.raises(DefinitionConflict):
            await change("admin", pilot)
        await change("platform", pilot)
        await question(expected_published=True)
        assert await directory.published(scope) == (rule,)
        for other in (replace(scope, space="second"), replace(scope, source="other"), replace(scope, version="v2")):
            assert not await directory.published(other)
        with pytest.raises(DefinitionConflict):
            await change("member", submit.model_copy(update={"expected_revision": 3}))
        changed = rule.model_copy(update={"basis": "修订手册"})
        revise = DefinitionCommand(action="revise", expected_revision=3, entry_id=1, definition=changed,
                                   operation_ref="admin_revise_001")
        with pytest.raises(DefinitionConflict):
            await change("member", revise)
        outcomes = await asyncio.gather(change("admin", revise), change("platform", revise), return_exceptions=True)
        assert sum(isinstance(result, DefinitionConflict) for result in outcomes) == 1
        assert not await directory.published(scope)
        assert not (await change("peer")).entries
        await change("admin", publish.model_copy(update={"expected_revision": 4, "operation_ref": "admin_publish_02"}))
        assert await directory.published(scope) == (changed,)
        await question(expected_published=True)
        conflict = rule.model_copy(update={"term": "净时长", "aliases": [rule.term]})
        await change("admin", DefinitionCommand(action="submit", expected_revision=5, definition=conflict,
                                                operation_ref="submission_admin_2"))
        with pytest.raises(DefinitionConflict):
            await change("admin", DefinitionCommand(action="publish", expected_revision=6, entry_id=6,
                                                    operation_ref="admin_publish_03"))
        await change("platform", DefinitionCommand(action="disable", expected_revision=6,
                                                   operation_ref="platform_disable_1"))
        assert not await directory.published(scope)
        view = await change("admin", DefinitionCommand(action="withdraw", expected_revision=7, entry_id=1,
                                                       operation_ref="admin_withdraw_1"))
        assert view.revision == 8 and [e.revision for e in view.events] == list(range(8, 0, -1))
        again = pilot.model_copy(update={"expected_revision": 8, "operation_ref": "platform_enable_2"})
        await change("platform", again)
        await question(expected_published=False)
        assert not await directory.published(scope)
