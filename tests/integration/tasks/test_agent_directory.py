"""在实际应用角色和 PostgreSQL 事务中验证智能体分区、版本、使用及并发语义。"""

import asyncio
from dataclasses import replace

import pytest

from app.application.agents.directory import AgentActor, AgentError
from app.infrastructure.agent_directory import PostgresAgentDirectory
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.agents import (
    AgentChange,
    AgentChoice,
    AgentConfiguration,
    AgentCreate,
    ConversationAgentChange,
)

pytestmark = pytest.mark.anyio

_MEMBER = AgentActor("account_a", "org_a", "partition_member")
_OTHER = AgentActor("account_b", "org_b", "partition_other")
_ADMIN = AgentActor("account_admin", "org_a", "partition_admin", platform_admin=True)
_LEADER = AgentActor("account_leader", "org_a", "partition_leader", organization_admin=True)
_ID = "agent_" + "1" * 32
_CONFIG = AgentConfiguration(name="档案研读", description="整理档案", instructions="核对时间与版本")


async def test_personal_is_private_and_create_is_idempotent(factory: PostgresDatabase) -> None:
    """私有配置连平台管理员也不能跨分区查看，创建重试不能重复生成版本。"""
    repo = PostgresAgentDirectory(factory)
    command = AgentCreate(scope="personal", configuration=_CONFIG, operation_id=_ID)
    first, again = await asyncio.gather(repo.create(_MEMBER, command), repo.create(_MEMBER, command))
    assert first == again
    assert first.card.version == first.card.revision == len(first.events) == 1
    preview = AgentChoice(agent_id=_ID, version=1, preview=True)
    assert await repo.resolve(_MEMBER, preview) == _CONFIG
    with pytest.raises(AgentError, match="agent_unavailable"):
        await repo.resolve(_MEMBER, preview.model_copy(update={"preview": False}))
    published = await repo.change(_MEMBER, _ID, AgentChange(action="publish", expected_revision=1))
    assert published.card.can_use and published.card.enabled
    for actor in (_ADMIN, _LEADER, _OTHER, replace(_MEMBER, partition="changed")):
        assert all(item.agent_id != _ID for item in await repo.catalog(actor))
        with pytest.raises(AgentError, match="agent_unavailable"):
            await repo.editor(actor, _ID)
        with pytest.raises(AgentError, match="agent_unavailable"):
            await repo.resolve(actor, preview)
    with pytest.raises(AgentError, match="agent_operation_conflict"):
        await repo.create(_OTHER, command)
    with pytest.raises(AgentError, match="agent_scope_denied"):
        await repo.create(_MEMBER, command.model_copy(update={"scope": "platform"}))


async def test_organization_acl_publication_and_recovery(factory: PostgresDatabase) -> None:
    """保存不污染已启用版本，当前授权收紧后旧任务也不能继续采用所撤销的配置。"""
    repo = PostgresAgentDirectory(factory)
    create = AgentCreate(scope="organization", operation_id=_ID, configuration=_CONFIG)
    with pytest.raises(AgentError, match="agent_scope_denied"):
        await repo.create(_LEADER, create.model_copy(update={"organization_ref": _OTHER.organization}))
    await repo.create(_LEADER, create)
    await repo.change(_ADMIN, _ID, AgentChange(action="publish", expected_revision=1))
    choice = AgentChoice(agent_id=_ID, version=1)
    assert (await repo.favorite(_MEMBER, _ID, True)).favorite
    assert all(not card.favorite for card in await repo.catalog(_LEADER))
    assert all(card.agent_id != _ID for card in await repo.catalog(_OTHER))
    with pytest.raises(AgentError, match="agent_unavailable"):
        await repo.resolve(_OTHER, choice)
    saved = _CONFIG.model_copy(update={"name": "内部新版", "permitted_accounts": [_LEADER.account]})
    change = AgentChange(action="save", configuration=saved, expected_revision=2)
    writes = await asyncio.gather(repo.change(_LEADER, _ID, change), repo.change(_ADMIN, _ID, change),
                                  return_exceptions=True)
    failures = [error for error in writes if isinstance(error, AgentError)]
    assert len(failures) == 1 and failures[0].reason == "agent_version_changed"
    assert (await repo.resolve(_MEMBER, choice)).name == _CONFIG.name
    item = next(card for card in await repo.catalog(_MEMBER) if card.agent_id == _ID)
    assert item.version == 1 and item.profile.name == _CONFIG.name and item.favorite
    assert "instructions" not in item.model_dump_json()
    await repo.change(_LEADER, _ID, AgentChange(action="publish", expected_revision=3))
    with pytest.raises(AgentError, match="agent_unavailable"):
        await repo.resolve(_MEMBER, choice, accepted=True)
    restored = await repo.change(_ADMIN, _ID, AgentChange(action="restore", source_version=1, expected_revision=4))
    assert (restored.selected_version, restored.configuration) == (3, _CONFIG)
    assert restored.card.published_version == 2
    await repo.change(_LEADER, _ID, AgentChange(action="publish", expected_revision=5))
    assert await repo.resolve(_MEMBER, choice, accepted=True) == _CONFIG
    with pytest.raises(AgentError, match="agent_version_changed"):
        await repo.resolve(_MEMBER, choice)
    stopped = await repo.change(_ADMIN, _ID, AgentChange(action="disable", expected_revision=6))
    assert [item.revision for item in stopped.events] == list(range(7, 0, -1))
    assert [item.version for item in stopped.versions if item.published] == [3, 2, 1]
    with pytest.raises(AgentError, match="agent_unavailable"):
        await repo.resolve(_MEMBER, choice, accepted=True)


async def test_installed_agents_and_conversation_switch(factory: PostgresDatabase) -> None:
    """初始化六个可用身份，同一会话双窗口只接受一个选择修订，撤销后显式要求重选。"""
    repo = PostgresAgentDirectory(factory)
    cards = await repo.catalog(_MEMBER)
    assert [card.agent_id for card in cards] == ["knowledge", "documents", "vision", "report", "analysis", "writing"]
    assert all(card.can_use and not card.can_manage for card in cards)
    async with factory.transaction() as tx:
        await tx.execute(
            "INSERT INTO app_core.conversations "
            "(authorization_space_ref,conversation_id,context_snapshot_ref,context_snapshot_hash,"
            "audit_ref,created_at,updated_at,next_sequence) VALUES (%s,'conversation_a','c','h','a',1,1,0)",
            (_MEMBER.partition,),
        )
    assert (await repo.selection(_MEMBER, "conversation_a")).revision == 0
    choices = [AgentChoice(agent_id=key, version=1) for key in ("knowledge", "documents")]
    results = await asyncio.gather(*(
        repo.selection(_MEMBER, "conversation_a", ConversationAgentChange(expected_revision=0, choice=value))
        for value in choices
    ), return_exceptions=True)
    assert sum(isinstance(item, AgentError) for item in results) == 1
    with pytest.raises(AgentError, match="conversation_unavailable"):
        await repo.selection(_OTHER, "conversation_a")
    saved = await PostgresAgentDirectory(factory).selection(_MEMBER, "conversation_a")
    assert saved.choice and saved.choice in choices and saved.revision == 1
    await repo.change(_ADMIN, saved.choice.agent_id, AgentChange(action="disable", expected_revision=1))
    assert (await repo.selection(_MEMBER, "conversation_a")).unavailable
    cleared = await repo.selection(_MEMBER, "conversation_a", ConversationAgentChange(expected_revision=1, choice=None))
    assert cleared.revision == 2 and not cleared.unavailable and cleared.choice is None
