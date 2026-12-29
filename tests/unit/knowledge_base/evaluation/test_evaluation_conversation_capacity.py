"""评测真实 PG 容量准入；容量来自受信维护采样，不读取评测客户端的临时卷。"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeCallerDeadlineV1, KnowledgeScopeV1
from app.application.conversation.errors import ConversationServiceError
from app.infrastructure.postgres import PostgresDatabase, utc_microseconds
from app.infrastructure.postgres.connection import open_installation_transaction
from app.schemas.response import ErrorCode
from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _uuid
from tests.unit.knowledge_base.evaluation._evaluation_end_to_end_test_support import (
    _EvaluationQuery,
    _task_flow,
    _TaskGateway,
)

pytestmark = pytest.mark.integration


def _sample(database: PostgresDatabase, *, total: int, free: int) -> None:
    """通过独立迁移角色写入指定容量样本，业务角色仍只读容量状态。"""
    async def write() -> None:
        async with open_installation_transaction(database.profile) as connection:
            await connection.execute(
                "UPDATE app_ops.capacity_sample SET disk_total_bytes=%s,disk_free_bytes=%s,observed_at_us=%s",
                (total, free, utc_microseconds(datetime.now(UTC))),
            )
    asyncio.run(write())


@pytest.mark.parametrize("volume_gib", [4, 8])
def test_evaluation_answers_on_healthy_database_volume(
    postgres_test_databases: dict[str, PostgresDatabase], volume_gib: int,
) -> None:
    """满足数据库主机水位时，完整会话和工具链提交真实 PG 任务回答。"""
    total = volume_gib * 1024**3
    _sample(postgres_test_databases["admin"], total=total, free=total * 7 // 8)
    query, gateway = _EvaluationQuery(deny=False), _TaskGateway()
    flow = _task_flow(query, gateway, postgres_test_databases["app_core"])
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org_test", use_context="general_assistance")
    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=40), 40_000_000_000)
    task = asyncio.run(flow.execute_end_to_end("请综合资料", scope, _uuid(80), deadline))
    assert task.run.result is not None and task.validation.status == "validated"
    assert task.run.result.text.startswith("两份资料需要结合理解")
    assert len(gateway.requests) == 4 and query.calls == 2
    assert task.run.round.deadline_at == deadline.expires_at


def test_evaluation_rejects_new_work_when_database_volume_is_full(
    postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    """低容量在真实会话准入事务中阻断，不调用模型，也不借用客户端磁盘余量。"""
    _sample(postgres_test_databases["admin"], total=4 * 1024**3, free=40 * 1024**2)
    query, gateway = _EvaluationQuery(deny=False), _TaskGateway()
    flow = _task_flow(query, gateway, postgres_test_databases["app_core"])
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org_test", use_context="general_assistance")
    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=40), 40_000_000_000)
    with pytest.raises(ConversationServiceError) as captured:
        asyncio.run(flow.execute_end_to_end("请综合资料", scope, _uuid(80), deadline))
    assert captured.value.code is ErrorCode.STORAGE_CAPACITY_EXCEEDED
    assert gateway.requests == []
