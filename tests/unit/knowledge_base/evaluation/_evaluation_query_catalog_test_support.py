"""共享固定候选目录、查询核心与 Gold 目标构造器；不用于构建前的资料准备。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from hashlib import sha256

from agent_contracts.knowledge.evidence import BusinessTimeContextV1, ByteRangeV1, EvidenceLocatorV1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan
from knowledge_base.application.query.core import QueryExecutionCoreV1
from knowledge_base.domain.query.observation import QueryCandidateBusinessIdentityV1
from knowledge_base.ports.query import QueryCatalogSessionPort
from tests.unit.knowledge_base.query import _knowledge_query_service_test_support as fixtures


def _core(world: fixtures._World) -> QueryExecutionCoreV1:
    """固定外部 I/O 替身，不模拟被测的真实权限、内容许可或装包方法。"""
    return QueryExecutionCoreV1(
        catalog=world,
        index=world,
        verification=world,
        tokenizer=world,
        content=world,
        numeric=world,
        boottime_ns=lambda: 1_000_000_000,
        utc_now=lambda: fixtures._NOW,
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )


def _target(world: fixtures._World, index: int = 0) -> QueryCandidateBusinessIdentityV1:
    """直接从独立 fixture 原输入形成目标，未执行第二次查询来反填金证据。"""
    policy = next(row.to_object() for row in world.catalog if row.record_ref == fixtures._ref(index * 10 + 104) + ":1")
    snapshot = world.preflight_value.records[0].to_object()
    return QueryCandidateBusinessIdentityV1(
        fixtures._ref(1),
        fixtures._ref(index * 10 + 100),
        fixtures._ref(index * 10 + 101),
        fixtures._ref(index * 10 + 102),
        EvidenceLocatorV1(
            {
                "locator_kind": "canonical_node",
                "node_ordinal": 1,
                "node_path": ["document", "text-1"],
                "byte_range": ByteRangeV1(0, len(fixtures._BODY.encode())),
            }
        ),
        "sha256:" + sha256(fixtures._BODY.encode()).hexdigest(),
        BusinessTimeContextV1(None, "UTC", datetime.fromisoformat(str(snapshot["valid_through"]))),
        "sha256:" + str(policy["canonical_digest_hex"]),
    )


class _Catalog:
    """仅把外部数据库 I/O 替为独立合成事实；不覆盖 reader 或核心安全算法。"""

    def __init__(self, world: fixtures._World) -> None:
        """测试不连接数据库，不假称该对象是生产候选初始化证明。"""
        self.world = world
        self.closed = False

    def require_valid(self) -> None:
        """记录本测试的外部目录状态检查，不代替真实安装或初始化证明。"""
        if self.closed:
            raise ValueError("evaluation target unavailable or changed")
        self.world.calls.append("catalog_valid")

    def close(self) -> None:
        """测试中保留共享候选能力的关闭事实。"""
        self.closed = True

    @asynccontextmanager
    async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[QueryCatalogSessionPort]:
        """保留原 fixture 的真实目录协议，而不是模拟授权返回值。"""
        yield self.world

    async def require_unchanged(self, plan: KnowledgeQueryPlan) -> None:
        """只记录外部状态观察；计划和原关系摘要仍由正式核心形成。"""
        await self.world.require_unchanged(plan)
