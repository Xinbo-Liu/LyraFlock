"""协作组短租约与不可变受理回执。轮询不持有数据库连接，过期领取不能再提交。"""

from datetime import UTC, datetime

from app.application.agents.directory import AgentError
from app.application.agents.policy import agent_policy
from app.application.collaboration.models import GroupRecord
from app.application.tasks.errors import TaskConflict
from app.application.tasks.models import TaskOwner, TaskRun
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction, utc_microseconds
from app.infrastructure.task_metadata_sql import CONVERSATION_SQL
from app.schemas.collaboration import CollaborationPage
from app.schemas.collaboration_message import BranchReceipt

_OWNER = "authorization_space_ref=%s AND principal_id=%s"
_PAGE = 20


def _now() -> int:
    """跨进程统一采用 UTC 微秒。"""
    return utc_microseconds(datetime.now(UTC))


async def _find(tx: PostgresTransaction, space: str, principal: str, conversation: str,
                operation: str, digest: str) -> GroupRecord | None:
    """仅在同会话同请求时复用原操作。"""
    row = await tx.fetch_one(
        "SELECT conversation_id,request_digest,record_json FROM app_core.workspace_collaborations WHERE "
        + _OWNER + " AND operation_id=%s", (space, principal, operation),
    )
    if row is None:
        return None
    if row["request_digest"] != digest or row["conversation_id"] != conversation:
        raise AgentError("collaboration_operation_conflict")
    return GroupRecord.model_validate_json(row["record_json"])


async def _update(tx: PostgresTransaction, record: GroupRecord, claim: str | None,
                  delay: float | None, changed: bool) -> bool:
    """只有可见状态变化才增加版本，空轮询不会让用户按钮失效。"""
    view = record.view
    previous = view.revision
    if changed:
        view.revision += 1
        view.updated_at = datetime.now(UTC)
    changed_rows = await tx.execute(
        "UPDATE app_core.workspace_collaborations SET record_json=%s,revision=%s,next_tick=%s,claim_ref=NULL "
        "WHERE group_ref=%s AND revision=%s AND " + _OWNER + (" AND claim_ref=%s" if claim else ""),
        (record.model_dump_json(), view.revision, None if delay is None else _now() + int(delay * 1_000_000),
         view.group_ref, previous, record.grant.authorization_space_ref,
         record.grant.principal_id, *((claim,) if claim else ())),
    )
    return changed_rows == 1


class PostgresGroupRepository:
    """任务组既是用户计划，也是执行恢复点。每次提交最多受理一个步骤。"""

    def __init__(self, database: PostgresDatabase) -> None:
        """复用现有会话连接池。"""
        self._database = database

    async def find(self, owner: TaskOwner, conversation: str, operation: str, digest: str) -> GroupRecord | None:
        """返回相同输入已接受的图，不重新调用模型。"""
        async with self._database.transaction(read_only=True) as tx:
            return await _find(tx, owner.namespace, owner.principal_id, conversation, operation, digest)

    async def create(self, record: GroupRecord, operation: str, digest: str) -> GroupRecord:
        """锁定账号的短期受理窗口，防止重复提交或无界积压。"""
        grant, view = record.grant, record.view
        owner = grant.authorization_space_ref, grant.principal_id
        async with self._database.transaction() as tx:
            await tx.lock("workspace-groups", grant.principal_id)
            existing = await _find(tx, *owner, view.conversation_id, operation, digest)
            if existing is not None:
                return existing
            active = await tx.fetch_one(
                "SELECT count(*) AS groups FROM app_core.workspace_collaborations WHERE "
                + _OWNER + " AND next_tick IS NOT NULL", owner,
            )
            if active and active["groups"] >= 12:
                raise AgentError("collaboration_limit", 429)
            if not await tx.fetch_one(
                "SELECT 1 FROM app_core.conversations WHERE authorization_space_ref=%s AND conversation_id=%s "
                "AND deleted_at IS NULL FOR SHARE", (owner[0], view.conversation_id),
            ):
                raise AgentError("collaboration_unavailable", 404)
            await tx.execute(
                "INSERT INTO app_core.workspace_collaborations(group_ref,authorization_space_ref,principal_id,"
                "conversation_id,operation_id,request_digest,revision,record_json,next_tick,created_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (view.group_ref, *owner, view.conversation_id, operation, digest, view.revision,
                 record.model_dump_json(), _now(), utc_microseconds(view.created_at)),
            )
        return record

    async def get(self, owner: TaskOwner, conversation: str, group: str) -> GroupRecord:
        """限定成员归属和会话。跨会话访问和不存在的响应一致。"""
        async with self._database.transaction(read_only=True) as tx:
            row = await tx.fetch_one("SELECT record_json FROM app_core.workspace_collaborations WHERE " + _OWNER
                                     + " AND conversation_id=%s AND group_ref=%s",
                                     (owner.namespace, owner.principal_id, conversation, group))
        if row is None:
            raise AgentError("collaboration_unavailable", 404)
        return GroupRecord.model_validate_json(row["record_json"])

    async def page(self, owner: TaskOwner, conversation: str, before: str | None) -> CollaborationPage:
        """游标也必须属于原会话。"""
        scope = owner.namespace, owner.principal_id, conversation
        where = _OWNER + " AND conversation_id=%s"
        cursor = (" AND (created_at,group_ref)<(SELECT created_at,group_ref FROM app_core.workspace_collaborations "
                  "WHERE " + where + " AND group_ref=%s)") if before else ""
        async with self._database.transaction(read_only=True) as tx:
            rows = await tx.fetch_all(
                "SELECT record_json FROM app_core.workspace_collaborations WHERE " + where + cursor
                + " ORDER BY created_at DESC,group_ref DESC LIMIT %s",
                (*scope, *((*scope, before) if before else ()), _PAGE + 1),
            )
        views = [GroupRecord.model_validate_json(row["record_json"]).view for row in rows[:_PAGE]]
        return CollaborationPage(items=views, next_before=views[-1].group_ref if len(rows) > _PAGE else None)

    async def claim(self, claim: str) -> GroupRecord | None:
        """租期覆盖受理检查。即使旧进程晚到，也必须再次核对领取令牌。"""
        now = _now()
        async with self._database.transaction() as tx:
            row = await tx.fetch_one(
                "UPDATE app_core.workspace_collaborations SET claim_ref=%s,next_tick=%s "
                "WHERE group_ref=(SELECT group_ref FROM app_core.workspace_collaborations WHERE next_tick<=%s "
                "ORDER BY next_tick,group_ref LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING record_json",
                (claim, now + 30_000_000, now),
            )
        return GroupRecord.model_validate_json(row["record_json"]) if row else None

    async def save(self, record: GroupRecord, *, claim: str | None = None, delay: float | None = 0,
                   changed: bool = True) -> bool:
        """用户控制无需等待工作进程，版本变化直接使旧领取失效。"""
        async with self._database.transaction() as tx:
            return await _update(tx, record, claim, delay, changed)


async def link_branch(tx: PostgresTransaction, run: TaskRun) -> TaskRun:
    """与消息、配额和任务共用同一事务，断连不会产生未绑定的任务或重复启动分支。"""
    if "collaboration" not in run.metadata:
        return run
    receipt = BranchReceipt.model_validate(run.metadata["collaboration"])
    branch = receipt.branch
    metadata = dict(run.metadata)
    claim = metadata.pop("branch_claim", None)
    revision = metadata.pop("group_revision", None)
    if run.owner.source != "workbench" or not isinstance(claim, str) or not claim or not run.metadata.get("parallel"):
        raise TaskConflict("collaboration_admission_invalid")
    row = await tx.fetch_one(
        "SELECT record_json FROM app_core.workspace_collaborations WHERE group_ref=%s AND " + _OWNER
        + " AND conversation_id=%s AND revision=%s AND claim_ref=%s AND next_tick>%s FOR UPDATE",
        (branch.group_ref, run.owner.namespace, run.owner.principal_id, run.metadata.get("conversation_id"),
         revision, claim, _now()),
    )
    if row is None:
        raise TaskConflict("collaboration_claim_lost")
    record = GroupRecord.model_validate_json(row["record_json"])
    node = record.node(branch.key)
    policy = agent_policy(metadata)
    if (policy is None or policy.identity != node.agent or run.goal != record.step(node.key).goal
            or node.state != "ready" or node.task_ref or record.view.state != "running"
            or node.key in record.stopping or branch != record.branch(node.key)):
        raise TaskConflict("collaboration_branch_changed")
    for source in sorted(receipt.lineage, key=lambda item: item.task_ref):
        if not await tx.fetch_one(
            "SELECT 1 FROM app_core.agent_tasks WHERE owner_source='workbench' AND owner_namespace=%s "
            "AND principal_id=%s AND task_ref=%s AND current_round=%s AND revision=%s AND state='completed' "
            f"AND {CONVERSATION_SQL}=%s FOR SHARE",
            (run.owner.namespace, run.owner.principal_id, source.task_ref, source.round_number,
             source.revision, record.view.conversation_id),
        ):
            raise TaskConflict("collaboration_input_changed")
    await tx.execute(
        "INSERT INTO app_core.workspace_collaboration_runs VALUES (%s,%s,%s,%s,%s,%s)",
        (branch.group_ref, branch.key, branch.attempt, run.task_ref,
         receipt.model_dump_json(), utc_microseconds(run.created_at)),
    )
    node.task_ref, node.round_number, node.task_revision = run.task_ref, run.round.number, run.revision
    node.state, node.reason, node.actions = "running", None, ["stop_step"]
    node.adopted, node.missing, node.partial = receipt.adopted, branch.missing, bool(receipt.omissions)
    node.omissions = receipt.omissions
    record.retries.pop(branch.key, None)
    record.failures = 0
    if not await _update(tx, record, claim, 0, True):
        raise TaskConflict("collaboration_claim_lost")
    return run.model_copy(update={"metadata": metadata})
