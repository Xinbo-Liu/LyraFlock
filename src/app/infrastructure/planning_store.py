"""规划受理、调用和回执共用现有会话库。执行中不持有事务，失联结果不能重复派发。"""

import json
from dataclasses import asdict
from datetime import UTC, datetime

from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind
from agent_contracts.runtime.native_model import ModelUsage
from app.application.agents.directory import AgentError
from app.application.collaboration.planning_model import PlanningKey
from app.infrastructure.postgres import PostgresDatabase, utc_microseconds
from app.schemas.planning import PlanningResult

_FILTER = ("authorization_space_ref=%s AND principal_id=%s AND operation_id=%s AND conversation_id=%s "
           "AND request_digest=%s")


def _params(key: PlanningKey) -> tuple[str, str, str, str, str]:
    """所有完成和派发写入必须匹配发起范围及输入摘要。"""
    return key.owner.namespace, key.owner.principal_id, key.operation, key.conversation, key.digest


class PostgresPlanningJournal:
    """一次自然语言操作只保留一个规划结果，客户端重传不会新开模型轮。"""

    def __init__(self, database: PostgresDatabase) -> None:
        """使用已有会话连接池。"""
        self._database = database

    async def begin(self, key: PlanningKey) -> PlanningResult | None:
        """账号侧同一时间只允许一次规划，每分钟至多六次。过期未决操作不自动重提。"""
        params = _params(key)
        async with self._database.transaction() as tx:
            await tx.lock("workbench-planning", key.owner.principal_id)
            now = utc_microseconds(datetime.now(UTC))
            row = await tx.fetch_one(
                "SELECT conversation_id,request_digest,reply_json,created_at FROM app_core.workspace_planning "
                "WHERE authorization_space_ref=%s AND principal_id=%s AND operation_id=%s", params[:3],
            )
            if row:
                if row["conversation_id"] != key.conversation or row["request_digest"] != key.digest:
                    raise AgentError("collaboration_operation_conflict")
                if row["reply_json"] is not None:
                    return PlanningResult.model_validate_json(row["reply_json"])
                if now - row["created_at"] < 120_000_000:
                    raise AgentError("planning_in_progress", 409)
                return PlanningResult(status="manual", reason="planning_unknown")
            quota = await tx.fetch_one(
                "SELECT count(*) FILTER (WHERE created_at>=%s) AS recent, "
                "count(*) FILTER (WHERE reply_json IS NULL) AS pending FROM app_core.workspace_planning "
                "WHERE principal_id=%s AND created_at>=%s",
                (now - 60_000_000, key.owner.principal_id, now - 120_000_000),
            )
            if quota and (quota["recent"] >= 6 or quota["pending"]):
                raise AgentError("planning_busy", 429)
            await tx.execute(
                "INSERT INTO app_core.workspace_planning(authorization_space_ref,principal_id,operation_id,"
                "conversation_id,request_digest,created_at) VALUES (%s,%s,%s,%s,%s,%s)", (*params, now),
            )
        return None

    async def dispatch(self, key: PlanningKey, call: ExternalCallDispatch) -> None:
        """只有未曾派发、会话依然有效且额度未过期的规划可以跨出网关。"""
        if call.kind is not ExternalCallKind.MODEL:
            raise AgentError("planning_dispatch_denied", 403)
        async with self._database.transaction() as tx:
            if await tx.execute(
                "UPDATE app_core.workspace_planning SET invocation_ref=%s,dispatch_digest=%s WHERE " + _FILTER
                + " AND invocation_ref IS NULL AND reply_json IS NULL AND created_at>=%s "
                "AND EXISTS (SELECT 1 FROM app_core.conversations c WHERE c.authorization_space_ref=%s "
                "AND c.conversation_id=%s AND deleted_at IS NULL)",
                (call.invocation_ref, call.request_digest, *_params(key),
                 utc_microseconds(datetime.now(UTC)) - 120_000_000, key.owner.namespace, key.conversation),
            ) != 1:
                raise AgentError("planning_dispatch_denied", 409)

    async def record_usage(self, key: PlanningKey, invocation: str, usage: ModelUsage) -> None:
        """缺失用量保留为空，同一回执不二次计量。"""
        raw = json.dumps(asdict(usage), sort_keys=True, separators=(",", ":"))
        async with self._database.transaction() as tx:
            if await tx.execute(
                "UPDATE app_core.workspace_planning SET usage_json=%s WHERE " + _FILTER
                + " AND invocation_ref=%s AND (usage_json IS NULL OR usage_json=%s)",
                (raw, *_params(key), invocation, raw),
            ) != 1:
                raise AgentError("planning_result_changed")

    async def finish(self, key: PlanningKey, result: PlanningResult) -> None:
        """执行组有独立的进度记录，不能在这里缓存组状态或答案。"""
        async with self._database.transaction() as tx:
            if await tx.execute(
                "UPDATE app_core.workspace_planning SET reply_json=%s WHERE " + _FILTER + " AND reply_json IS NULL",
                (result.model_dump_json(exclude={"group"}), *_params(key)),
            ) != 1:
                raise AgentError("planning_result_changed")
