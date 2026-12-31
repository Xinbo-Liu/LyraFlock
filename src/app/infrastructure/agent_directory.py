"""在会话库内管理不可变智能体版本、独立偏好和会话选择。所有写入使用短事务。"""

from dataclasses import dataclass
from datetime import UTC, datetime

from app.application.agents.defaults import INITIAL_AGENTS
from app.application.agents.directory import AgentActor, AgentError, AgentOwner
from app.application.agents.policy import AgentPolicy, agent_policy
from app.application.tasks.authorization import restore_task_identity
from app.application.tasks.models import TaskRun
from app.infrastructure.postgres import (
    PostgresDatabase,
    PostgresRow,
    PostgresTransaction,
    datetime_from_microseconds,
    utc_microseconds,
)
from app.schemas.agents import (
    AgentAuditEntry,
    AgentCard,
    AgentChange,
    AgentChoice,
    AgentConfiguration,
    AgentCreate,
    AgentEditor,
    AgentUsage,
    AgentVersionEntry,
    ConversationAgent,
    ConversationAgentChange,
)

_SELECT = """
    SELECT a.*, d.configuration_json AS draft, p.configuration_json AS published, u.favorite, u.last_used_at
    FROM app_core.workspace_agents a
    JOIN app_core.workspace_agent_versions d ON d.agent_id=a.agent_id AND d.version=a.draft_version
    LEFT JOIN app_core.workspace_agent_versions p ON p.agent_id=a.agent_id AND p.version=a.published_version
    LEFT JOIN app_core.workspace_agent_preferences u ON u.agent_id=a.agent_id AND u.owner_partition=%s
"""
_MISSING = "agent_unavailable"


@dataclass(frozen=True, slots=True)
class _Record:
    """内部记录包含配置正文，序列化公开响应前必须裁剪。"""

    owner: AgentOwner
    row: PostgresRow

    @classmethod
    def load(cls, row: PostgresRow) -> "_Record":
        """归属信息只取持久化列。"""
        return cls(AgentOwner(row["scope"], row["organization_ref"], row["creator_ref"], row["owner_partition"]), row)

    def published(self, actor: AgentActor) -> AgentConfiguration | None:
        """条目停用或账号未在当前许可范围时不提供已发布版本。"""
        if not self.row["enabled"] or not self.row["published"]:
            return None
        config = AgentConfiguration.model_validate_json(self.row["published"])
        return config if self.owner.permits(actor, config) else None

    def card(self, actor: AgentActor, services: frozenset[str] = frozenset()) -> AgentCard | None:
        """无管理权时不暴露草稿内容、创建者、草稿修订甚至是否存在草稿。"""
        row = self.row
        manage = self.owner.manages(actor)
        current = self.published(actor)
        if not manage and current is None:
            return None
        profile = AgentConfiguration.model_validate_json(row["draft"]) if manage else current
        assert profile is not None
        return AgentCard(
            agent_id=row["agent_id"], scope=self.owner.scope, organization_ref=self.owner.organization,
            owner_ref=self.owner.creator if manage else None,
            revision=row["revision"] if manage else row["published_version"],
            version=row["draft_version"] if manage else row["published_version"],
            published_version=row["published_version"], enabled=row["enabled"], can_manage=manage,
            can_use=current is not None, profile=profile.profile(),
            published_profile=None if current is None else current.profile(),
            published_usage=AgentUsage.from_configuration(current, services) if current is not None else None,
            preview_usage=AgentUsage.from_configuration(profile, services) if manage else None,
            favorite=bool(row["favorite"]),
            last_used_at=None if row["last_used_at"] is None else datetime_from_microseconds(row["last_used_at"]),
        )

    def managed(self, actor: AgentActor) -> AgentCard:
        """未获管理权与条目不存在返回相同错误。"""
        if not self.owner.manages(actor):
            raise AgentError(_MISSING, 404)
        card = self.card(actor)
        assert card is not None
        return card


async def _record(tx: PostgresTransaction, actor: AgentActor, agent_id: str) -> _Record:
    """调用方在需要写入或跨语句读取时先取得智能体事务锁。"""
    row = await tx.fetch_one(_SELECT + " WHERE a.agent_id=%s", (actor.partition, agent_id))
    if row is None:
        raise AgentError(_MISSING, 404)
    return _Record.load(row)


async def _configuration(
    tx: PostgresTransaction, agent_id: str, version: int, *, published_only: bool = False
) -> AgentConfiguration:
    """取指定版本，历史使用者只能读取真正发布过的版本。"""
    row = await tx.fetch_one(
        "SELECT configuration_json FROM app_core.workspace_agent_versions v WHERE agent_id=%s AND version=%s "
        "AND (NOT %s OR EXISTS (SELECT 1 FROM app_core.workspace_agent_audit a WHERE a.agent_id=v.agent_id "
        "AND a.version=v.version AND a.action='publish'))", (agent_id, version, published_only),
    )
    if row is None:
        raise AgentError(_MISSING, 404)
    return AgentConfiguration.model_validate_json(row["configuration_json"])


async def resolve_agent(
    tx: PostgresTransaction, actor: AgentActor, choice: AgentChoice, *, accepted: bool = False
) -> AgentConfiguration:
    """受理锁内重读同一发布配置，已运行任务保留指令，授权收紧后停止沿用原权限。"""
    await tx.lock("workspace_agent", choice.agent_id, shared=True)
    record = await _record(tx, actor, choice.agent_id)
    if choice.preview:
        if not record.owner.manages(actor) or (
            record.owner.organization is not None and record.owner.organization != actor.organization
        ):
            raise AgentError(_MISSING, 404)
        if choice.version != record.row["draft_version"]:
            raise AgentError("agent_version_changed")
        return AgentConfiguration.model_validate_json(record.row["draft"])
    current = record.published(actor)
    if current is None:
        raise AgentError(_MISSING, 404)
    if choice.version == record.row["published_version"]:
        return current
    if not accepted:
        raise AgentError("agent_version_changed")
    original = await _configuration(tx, choice.agent_id, choice.version, published_only=True)
    if not record.owner.permits(actor, original) or not _within_authority(original, current):
        raise AgentError("agent_authority_changed", 403)
    return original


def _within_authority(previous: AgentConfiguration, current: AgentConfiguration) -> bool:
    """指令更新不改变旧任务；授权缩小时原上限不能继续使用，空列表始终表示禁用。"""
    modes = ("off", "review", "auto")
    if modes.index(previous.web_access) > modes.index(current.web_access):
        return False
    if current.knowledge is not None:
        allowed = {item.space_ref: item.source_refs for item in current.knowledge}
        if previous.knowledge is None:
            return False
        for space in previous.knowledge:
            refs = allowed.get(space.space_ref)
            if refs is None or refs and (not space.source_refs or not set(space.source_refs) <= set(refs)):
                return False
    return all(limit is None or original is not None and set(original) <= set(limit)
               for original, limit in ((previous.tool_refs, current.tool_refs), (previous.mcp_ids, current.mcp_ids)))


async def _append(
    tx: PostgresTransaction, actor: AgentActor, agent_id: str, revision: int, version: int,
    action: str, configuration: AgentConfiguration | None,
) -> None:
    """同事务追加不可变快照和管理事件，发布与停用只改变指针。"""
    now = utc_microseconds(datetime.now(UTC))
    if configuration is not None:
        raw = configuration.model_dump_json()
        if len(raw.encode()) > 131072:
            raise AgentError("agent_configuration_too_large", 422)
        await tx.execute("INSERT INTO app_core.workspace_agent_versions VALUES (%s,%s,%s,%s,%s)",
                         (agent_id, version, actor.account, raw, now))
    await tx.execute("INSERT INTO app_core.workspace_agent_audit VALUES (%s,%s,%s,%s,%s,%s)",
                     (agent_id, revision, version, actor.account, action, now))


async def _editor(
    tx: PostgresTransaction, actor: AgentActor, agent_id: str, version: int | None = None
) -> AgentEditor:
    """同一个版本锁内取得编辑视图、历史元数据和审计事件，不一次返回所有指令正文。"""
    record = await _record(tx, actor, agent_id)
    card = record.managed(actor)
    selected = card.version if version is None else version
    configuration = await _configuration(tx, agent_id, selected)
    versions = await tx.fetch_all(
        "SELECT v.version,v.created_at,v.author_ref,v.configuration_json::json->>'name' AS name, "
        "EXISTS (SELECT 1 FROM app_core.workspace_agent_audit a WHERE a.agent_id=v.agent_id "
        "AND a.version=v.version AND a.action='publish') AS published "
        "FROM app_core.workspace_agent_versions v WHERE v.agent_id=%s ORDER BY version DESC", (agent_id,),
    )
    events = await tx.fetch_all(
        "SELECT revision,version,actor_ref,action,created_at FROM app_core.workspace_agent_audit "
        "WHERE agent_id=%s ORDER BY revision DESC LIMIT 100", (agent_id,),
    )
    return AgentEditor(
        card=card, selected_version=selected, configuration=configuration,
        versions=[AgentVersionEntry.model_validate({**row, "created_at": datetime_from_microseconds(row["created_at"])})
                  for row in versions],
        events=[AgentAuditEntry.model_validate({**row, "created_at": datetime_from_microseconds(row["created_at"])})
                for row in events],
    )


class PostgresAgentDirectory:
    """与消息受理共享 app_core 数据库，账号凭据和模型密钥不进入目录。"""

    def __init__(self, database: PostgresDatabase) -> None:
        """复用应用持有的连接池。"""
        self.database = database

    async def catalog(self, actor: AgentActor, *, services: frozenset[str] = frozenset()) -> list[AgentCard]:
        """SQL 先按分区过滤，随后按发布版本上的账号范围再次过滤。"""
        async with self.database.transaction(read_only=True) as tx:
            rows = await tx.fetch_all(
                _SELECT + " WHERE a.scope='platform' OR (a.scope='organization' AND "
                "(a.organization_ref=%s OR %s)) OR (a.scope='personal' AND a.owner_partition=%s "
                "AND a.creator_ref=%s) ORDER BY a.created_at DESC, a.agent_id",
                (actor.partition, actor.organization, actor.platform_admin, actor.partition, actor.account),
            )
        cards = [item for row in rows if (item := _Record.load(row).card(actor, services)) is not None]
        basic = {name: index for index, name in enumerate(INITIAL_AGENTS)}
        return sorted(cards, key=lambda item: basic.get(item.agent_id, len(basic)))

    async def create(self, actor: AgentActor, command: AgentCreate) -> AgentEditor:
        """请求身份仅用于消除重复创建，不能用不同内容或账号覆盖已有记录。"""
        owner = AgentOwner.assign(actor, command)
        owner.validate(command.configuration)
        agent_id = command.operation_id
        async with self.database.transaction() as tx:
            await tx.lock("workspace_agent", agent_id)
            row = await tx.fetch_one("SELECT * FROM app_core.workspace_agents WHERE agent_id=%s", (agent_id,))
            if row is not None:
                if (_Record.load(row).owner != owner
                        or await _configuration(tx, agent_id, 1) != command.configuration):
                    raise AgentError("agent_operation_conflict")
                return await _editor(tx, actor, agent_id)
            await tx.execute(
                "INSERT INTO app_core.workspace_agents VALUES (%s,%s,%s,%s,%s,1,1,NULL,FALSE,%s)",
                (agent_id, owner.scope, owner.organization, owner.creator, owner.partition,
                 utc_microseconds(datetime.now(UTC))),
            )
            await _append(tx, actor, agent_id, 1, 1, "create", command.configuration)
            return await _editor(tx, actor, agent_id)

    async def editor(self, actor: AgentActor, agent_id: str, version: int | None = None) -> AgentEditor:
        """只有对应层级管理者能够检查版本正文。"""
        async with self.database.transaction() as tx:
            await tx.lock("workspace_agent", agent_id, shared=True)
            return await _editor(tx, actor, agent_id, version)

    async def change(self, actor: AgentActor, agent_id: str, command: AgentChange) -> AgentEditor:
        """在受理共享锁的写端逐次核对控制版本，禁止并发发布覆盖别人的修改。"""
        async with self.database.transaction() as tx:
            await tx.lock("workspace_agent", agent_id)
            record = await _record(tx, actor, agent_id)
            card = record.managed(actor)
            if card.revision != command.expected_revision:
                raise AgentError("agent_version_changed")
            config = command.configuration
            if command.source_version is not None:
                config = await _configuration(tx, agent_id, command.source_version)
            published, enabled = card.published_version, card.enabled
            draft = card.version
            if config is not None:
                record.owner.validate(config)
                draft += 1
            elif command.action == "publish":
                published, enabled = draft, True
            elif command.action == "disable":
                if not enabled:
                    raise AgentError("agent_already_disabled")
                enabled = False
            revision = card.revision + 1
            await tx.execute(
                "UPDATE app_core.workspace_agents SET revision=%s,draft_version=%s,published_version=%s,enabled=%s "
                "WHERE agent_id=%s", (revision, draft, published, enabled, agent_id),
            )
            affected = published if command.action == "disable" and published is not None else draft
            await _append(tx, actor, agent_id, revision, affected, command.action, config)
            return await _editor(tx, actor, agent_id)

    async def favorite(self, actor: AgentActor, agent_id: str, favorite: bool) -> AgentCard:
        """不允许利用收藏接口探测不可使用的条目。"""
        async with self.database.transaction() as tx:
            await tx.lock("workspace_agent", agent_id, shared=True)
            card = (await _record(tx, actor, agent_id)).card(actor)
            if card is None or not card.can_use:
                raise AgentError(_MISSING, 404)
            await tx.execute(
                "INSERT INTO app_core.workspace_agent_preferences (agent_id,owner_partition,favorite) "
                "VALUES (%s,%s,%s) ON CONFLICT (owner_partition,agent_id) DO UPDATE SET favorite=EXCLUDED.favorite",
                (agent_id, actor.partition, favorite),
            )
            return card.model_copy(update={"favorite": favorite})

    async def resolve(
        self, actor: AgentActor, choice: AgentChoice, *, accepted: bool = False
    ) -> AgentConfiguration:
        """执行与恢复都以最新权限重新判断。"""
        async with self.database.transaction() as tx:
            return await resolve_agent(tx, actor, choice, accepted=accepted)

    async def selection(
        self, actor: AgentActor, conversation_id: str, change: ConversationAgentChange | None = None
    ) -> ConversationAgent:
        """未选择角色的会话使用通用助手。已选角色失效时要求重新选择。"""
        key = actor.partition, conversation_id
        async with self.database.transaction() as tx:
            row = await tx.fetch_one(
                "SELECT 1 FROM app_core.conversations WHERE authorization_space_ref=%s AND conversation_id=%s "
                "AND deleted_at IS NULL FOR UPDATE", key,
            )
            if row is None:
                raise AgentError("conversation_unavailable", 404)
            previous = await tx.fetch_one(
                "SELECT revision,agent_id,version,preview FROM app_core.workspace_agent_selections "
                "WHERE authorization_space_ref=%s AND conversation_id=%s", key,
            )
            revision = 0 if previous is None else int(previous["revision"])
            choice = None if previous is None or previous["agent_id"] is None else AgentChoice(
                agent_id=previous["agent_id"], version=previous["version"], preview=previous["preview"],
            )
            if change is None:
                if choice is not None:
                    try:
                        await resolve_agent(tx, actor, choice)
                    except AgentError:
                        return ConversationAgent(revision=revision, choice=None, unavailable=True)
            else:
                if change.expected_revision != revision and change.choice != choice:
                    raise AgentError("agent_selection_changed")
                if change.choice is not None:
                    await resolve_agent(tx, actor, change.choice)
                if choice != change.choice:
                    choice = change.choice
                    revision += 1
                    await tx.execute(
                        "INSERT INTO app_core.workspace_agent_selections VALUES (%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT (authorization_space_ref,conversation_id) DO UPDATE SET "
                        "revision=EXCLUDED.revision,agent_id=EXCLUDED.agent_id,version=EXCLUDED.version,"
                        "preview=EXCLUDED.preview",
                        (*key, revision, choice.agent_id if choice else None, choice.version if choice else None,
                         choice.preview if choice else False),
                    )
            return ConversationAgent(revision=revision, choice=choice)


async def admit_agent(tx: PostgresTransaction, run: TaskRun) -> AgentPolicy | None:
    """和消息、任务同一事务锁内重核所选身份，失败回滚，重放不更新最近使用。"""
    policy = agent_policy(run.metadata)
    expected = run.metadata.get("agent_revision")
    if policy is None and expected is None:
        return None
    actor = AgentActor.from_context(restore_task_identity(run.owner, run.metadata))
    if expected is not None:
        saved = await tx.fetch_one(
            "SELECT revision,agent_id,version,preview FROM app_core.workspace_agent_selections "
            "WHERE authorization_space_ref=%s AND conversation_id=%s",
            (actor.partition, run.metadata.get("conversation_id")),
        )
        previous = None if saved is None or saved["agent_id"] is None else AgentChoice(
            agent_id=saved["agent_id"], version=saved["version"], preview=saved["preview"],
        )
        if saved is None and expected == 0 and policy is not None:
            # 首次发送和首个选择共享会话受理锁。下方授权或写入失败时整笔事务回滚。
            await tx.execute(
                "INSERT INTO app_core.workspace_agent_selections VALUES (%s,%s,1,%s,%s,%s)",
                (actor.partition, run.metadata.get("conversation_id"), policy.choice.agent_id,
                 policy.choice.version, policy.choice.preview),
            )
        elif (expected != (0 if saved is None else saved["revision"])
                or previous != (policy.choice if policy is not None else None)):
            raise AgentError("agent_selection_changed")
    if policy is None:
        return None
    current = await resolve_agent(tx, actor, policy.choice)
    if policy != AgentPolicy.bind(policy.choice, current):
        raise AgentError("agent_version_changed")
    if not policy.identity.preview:
        await tx.execute(
            "INSERT INTO app_core.workspace_agent_preferences (owner_partition,agent_id,last_used_at) "
            "VALUES (%s,%s,%s) ON CONFLICT (owner_partition,agent_id) DO UPDATE SET "
            "last_used_at=greatest(app_core.workspace_agent_preferences.last_used_at,EXCLUDED.last_used_at)",
            (actor.partition, policy.identity.agent_id, utc_microseconds(run.created_at)),
        )
    return policy
