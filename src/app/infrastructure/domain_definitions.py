"""业务定义的追加式修订记录。每个空间独立串行，发布和停用不改写历史。"""

from datetime import UTC, datetime
from hashlib import sha256

from app.application.answers.definitions import DefinitionConflict, DefinitionScope
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction
from app.schemas.domain_definitions import (
    DefinitionCommand,
    DefinitionEntry,
    DefinitionEvent,
    DefinitionView,
    DomainDefinition,
)

DEFINITION_DDL = (
    """CREATE TABLE app_core.workspace_definition_events (
        space_ref TEXT COLLATE "C" NOT NULL,
        revision BIGINT NOT NULL CHECK (revision > 0),
        source_ref TEXT COLLATE "C" NOT NULL,
        version_ref TEXT COLLATE "C" NOT NULL,
        entry_id BIGINT NOT NULL CHECK (entry_id >= 0),
        actor_ref TEXT COLLATE "C" NOT NULL,
        operation_ref TEXT COLLATE "C" NOT NULL,
        request_digest TEXT NOT NULL,
        action TEXT NOT NULL,
        recorded_at TIMESTAMPTZ NOT NULL,
        entry_json TEXT CHECK (octet_length(entry_json) <= 16384),
        PRIMARY KEY (space_ref, revision),
        UNIQUE (space_ref, actor_ref, operation_ref),
        CHECK ((entry_id = 0) = (entry_json IS NULL)),
        CHECK ((entry_id = 0) = (action IN ('enable','disable')))
    )""",
    """CREATE INDEX workspace_definition_latest ON app_core.workspace_definition_events
        (space_ref,source_ref,version_ref,entry_id,revision DESC)""",
)

_TABLE = "app_core.workspace_definition_events"


async def _enabled(tx: PostgresTransaction, space: str) -> bool:
    row = await tx.fetch_one(
        f"SELECT action FROM {_TABLE} WHERE space_ref=%s AND entry_id=0 ORDER BY revision DESC LIMIT 1", (space,),
    )
    return bool(row and row["action"] == "enable")


async def _entries(tx: PostgresTransaction, scope: DefinitionScope) -> list[DefinitionEntry]:
    rows = await tx.fetch_all(
        f"SELECT DISTINCT ON (entry_id) entry_json FROM {_TABLE} WHERE space_ref=%s "
        "AND source_ref=%s AND version_ref=%s AND entry_id>0 ORDER BY entry_id,revision DESC",
        scope.key,
    )
    return [DefinitionEntry.model_validate_json(row["entry_json"]) for row in rows]


def _next(
    entries: list[DefinitionEntry], command: DefinitionCommand, revision: int, mine: set[int],
    *, administrator: bool, platform: bool,
) -> DefinitionEntry | None:
    """同一条目的修订先退出使用，重新审核后才生效。"""
    action = command.action
    if action in {"enable", "disable"}:
        if not platform:
            raise DefinitionConflict
        return None
    if action == "submit":
        if command.definition is None or len(entries) >= 256:
            raise DefinitionConflict
        if any(e.state in {"pending", "published"} and e.definition == command.definition
               and (administrator or e.entry_id in mine) for e in entries):
            raise DefinitionConflict
        return DefinitionEntry(entry_id=revision, revision=revision, definition=command.definition,
                               state="pending", origin=command.origin)
    current = next((entry for entry in entries if entry.entry_id == command.entry_id), None)
    if current is None or not (administrator or (
        current.entry_id in mine and current.state in {"pending", "rejected"} and action in {"withdraw", "revise"}
    )):
        raise DefinitionConflict
    if action == "revise":
        if current.state == "withdrawn" or command.definition is None:
            raise DefinitionConflict
        return current.model_copy(update={"revision": revision, "state": "pending", "definition": command.definition})
    if action == "withdraw" and current.state != "withdrawn":
        return current.model_copy(update={"revision": revision, "state": "withdrawn"})
    if action not in {"publish", "reject"} or current.state != "pending":
        raise DefinitionConflict
    if action == "publish":
        rule = current.definition
        terms = {term.casefold() for term in [rule.term, *rule.aliases]}
        for entry in entries:
            other = entry.definition
            if entry.state != "published" or other.sheet != rule.sheet:
                continue
            if ((rule.valid_until and other.valid_from and rule.valid_until < other.valid_from)
                    or (other.valid_until and rule.valid_from and other.valid_until < rule.valid_from)):
                continue
            if terms.intersection(term.casefold() for term in [other.term, *other.aliases]):
                raise DefinitionConflict
    state = "published" if action == "publish" else "rejected"
    return current.model_copy(update={"revision": revision, "state": state})


class PostgresDefinitionDirectory:
    """调用方先核对当前可读资料版本，目录再隔离审批角色和成员候选。"""

    def __init__(self, database: PostgresDatabase) -> None:
        self._database = database

    async def published(self, scope: DefinitionScope) -> tuple[DomainDefinition, ...]:
        async with self._database.transaction() as tx:
            await tx.lock("domain-definitions", scope.space, shared=True)
            if not await _enabled(tx, scope.space):
                return ()
            return tuple(e.definition for e in await _entries(tx, scope) if e.state == "published")

    async def manage(
        self, scope: DefinitionScope, *, actor: str, administrator: bool, platform: bool,
        command: DefinitionCommand | None = None,
    ) -> DefinitionView:
        async with self._database.transaction() as tx:
            await tx.lock("domain-definitions", scope.space, shared=command is None)
            latest = await tx.fetch_one(
                f"SELECT max(revision) AS revision FROM {_TABLE} WHERE space_ref=%s", (scope.space,),
            )
            revision = int(latest["revision"] or 0) if latest else 0
            owners = await tx.fetch_all(
                f"SELECT entry_id FROM {_TABLE} WHERE space_ref=%s AND source_ref=%s AND version_ref=%s "
                "AND action='submit' AND actor_ref=%s", (*scope.key, actor),
            )
            mine = {int(row["entry_id"]) for row in owners}
            entries = await _entries(tx, scope)
            if command is not None:
                previous = await tx.fetch_one(
                    f"SELECT request_digest FROM {_TABLE} WHERE space_ref=%s AND actor_ref=%s AND operation_ref=%s",
                    (scope.space, actor, command.operation_ref),
                )
                digest = sha256(("\n".join(scope.key) + "\n" + command.model_dump_json()).encode()).hexdigest()
                if previous:
                    if previous["request_digest"] != digest:
                        raise DefinitionConflict
                else:
                    if revision != command.expected_revision:
                        raise DefinitionConflict
                    revision += 1
                    saved = _next(entries, command, revision, mine, administrator=administrator, platform=platform)
                    entry_id = saved.entry_id if saved else 0
                    await tx.execute(
                        f"INSERT INTO {_TABLE} (space_ref,source_ref,version_ref,revision,entry_id,actor_ref,"
                        "operation_ref,request_digest,action,recorded_at,entry_json) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (*scope.key, revision, entry_id, actor, command.operation_ref, digest, command.action,
                         datetime.now(UTC), saved.model_dump_json() if saved else None),
                    )
                    if saved:
                        if command.action == "submit":
                            mine.add(entry_id)
                        entries = [e for e in entries if e.entry_id != entry_id] + [saved]
            events = await tx.fetch_all(
                f"SELECT revision, entry_id, action, recorded_at FROM {_TABLE} "
                "WHERE space_ref=%s AND ((source_ref=%s AND version_ref=%s) OR entry_id=0) "
                "ORDER BY revision DESC LIMIT 50", scope.key,
            ) if administrator else []
            return DefinitionView(
                revision=revision, enabled=await _enabled(tx, scope.space),
                entries=[e.model_copy(update={"mine": e.entry_id in mine}) for e in entries
                         if administrator or e.entry_id in mine or e.state == "published"],
                events=[DefinitionEvent(revision=r["revision"], entry_id=r["entry_id"], action=r["action"],
                                        recorded_at=r["recorded_at"].isoformat()) for r in events],
            )
