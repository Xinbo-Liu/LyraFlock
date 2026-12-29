"""固定已封存版本的离线只读端口；生产目录入口仍只解析活动版本。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeScopeV1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
)
from knowledge_base.adapters.postgres.connection import (
    open_postgres_async_transaction_connection,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.query import _Session
from knowledge_base.adapters.postgres.query_session import PostgresQueryCursorPort
from knowledge_base.application.query.authorization import query_utc_v1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationTargetBindingV1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryCatalogRecordV1
from knowledge_base.ports.query import QueryCatalogSessionPort, QueryPreflightV1, SpaceSourceInventoryV1

_STATE_FIELDS = frozenset(
    {
        "space_ref",
        "knowledge_version_ref",
        "state_revision",
        "access_revision",
        "accepted_attempt_ref",
        "collection_ref",
        "retrieval_manifest_ref",
        "build_operation_ref",
        "writer_revoke_outbox_ref",
        "writer_revoke_result_digest",
        "index_finalization_record_digest",
        "freshness_snapshot_ref",
        "freshness_snapshot_digest",
        "observed_at",
    }
)


class PostgresEvaluationQueryCatalogV1:
    """固定本次候选和采用事实；当前授权独立核对，无关访问修订不改变评测目标。"""

    def __init__(self, target: EvaluationTargetBindingV1, *, endpoints: KnowledgeServiceEndpointsV1) -> None:
        """只由离线组合根传固定目标和已核部署端点。

        参数:
            target（EvaluationTargetBindingV1）表示本次不可变评测目标。
            endpoints（KnowledgeServiceEndpointsV1）表示受信安装选定的固定内部端点。
        """
        self.target = target
        self._endpoints = endpoints
        self._pinned_state: bytes | None = None
        self._invalidated = False

    async def initialize(self, *, deadline_boottime_ns: int) -> None:
        """运行开始取得实际采用身份；不是从目标声明复制数据库状态。

        参数:
            deadline_boottime_ns（int）表示启动检查的实际单调截止。
        """
        if self._pinned_state is not None or self._invalidated:
            raise ValueError("evaluation catalog initialization repeated")
        async with self._session(deadline_boottime_ns=deadline_boottime_ns) as session:
            await session.read_target()

    def require_valid(self) -> None:
        """失效后整次评测失败，不把原目标变化压缩成普通业务未命中。"""
        if self._invalidated or self._pinned_state is None:
            raise ValueError("evaluation target unavailable or changed")

    def close(self) -> None:
        """同时封闭查询与资料读取共用的原候选能力，已取得的服务引用也不能继续使用。"""
        self._invalidated = True

    def _require_state(self, context: dict[str, object]) -> None:
        """比较候选采用身份；访问修订和观察时间允许前进，资料有效性由数据库重新核对。"""
        if set(context) != _STATE_FIELDS:
            self._invalidated = True
            raise ValueError("evaluation target context fields invalid")
        revision = context["access_revision"]
        if type(revision) is not int or revision < self.target.built_access_revision:
            self._invalidated = True
            raise ValueError("evaluation access revision invalid")
        encoded = canonical_json_bytes_v1(
            {key: value for key, value in context.items() if key not in {"observed_at", "access_revision"}}
        )
        if self._invalidated or (self._pinned_state is not None and encoded != self._pinned_state):
            self._invalidated = True
            raise ValueError("evaluation target state changed")
        self._pinned_state = encoded

    @asynccontextmanager
    async def _session(self, *, deadline_boottime_ns: int) -> AsyncIterator[_EvaluationSession]:
        """和正式目录一样使用真实 QUERY_READER 登录；不使用 SET ROLE 冒充登录角色。"""
        if self._invalidated:
            raise ValueError("evaluation target invalidated")
        async with (
            open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.QUERY_READER,
                endpoints=self._endpoints,
            ) as connection,
            connection.transaction(),
            connection.cursor() as cursor,
        ):
            await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            session = _EvaluationSession(cursor, deadline_boottime_ns, self)
            try:
                yield session
            finally:
                session.closed = True

    @asynccontextmanager
    async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[QueryCatalogSessionPort]:
        """同一算法使用的只读目录事务，不允许获取管理连接。

        参数:
            deadline_boottime_ns（int）表示原调用在 BOOTTIME 上的绝对截止。

        返回:
            AsyncIterator[QueryCatalogSessionPort]: 当前已钉住目标的受控元数据会话。
        """
        self.require_valid()
        async with self._session(deadline_boottime_ns=deadline_boottime_ns) as session:
            yield session

    async def require_unchanged(self, plan: KnowledgeQueryPlan) -> None:
        """正文前和结果前重新核对采用身份及当前授权；无关访问变化不终止整次评测。

        参数:
            plan（KnowledgeQueryPlan）表示同核心已形成的原候选查询计划。
        """
        async with self.session(deadline_boottime_ns=plan.deadline_boottime_ns) as session:
            state = await session.preflight(plan.knowledge_scope)
        if (state.space_ref, state.knowledge_version_ref, state.freshness_snapshot_ref) != (
            plan.space_ref,
            plan.knowledge_version_ref,
            plan.freshness_snapshot_ref,
        ) or state.access_revision < plan.access_revision:
            self._invalidated = True
            raise ValueError("evaluation query plan target changed")


class _EvaluationSession(_Session):
    """使用评测候选入口，行预算、实际 SQL 时限、关系和证据读取复用目录查询实现。"""

    def __init__(self, cursor: PostgresQueryCursorPort, deadline: int, owner: PostgresEvaluationQueryCatalogV1) -> None:
        super().__init__(cursor, deadline)
        self._access_revision: int | None = None
        self._owner = owner
        self._target = owner.target
        self._target_json = self._target.canonical_bytes().decode("utf-8")

    async def resolve_space(self, scope: KnowledgeScopeV1) -> str:
        """候选只核固定目标，不沿用生产默认空间的活动指针解析。"""
        return (await self.preflight(scope)).space_ref

    async def selected_scope(self, space_ref: str, organization_context_ref: str,
                             *, effective_scope_refs: tuple[str, ...] = ()) -> KnowledgeScopeV1:
        """消息选件核实际空间映射及原候选，不读取活动版本指针。"""
        if space_ref != self._target.space_ref:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        scope = await super().selected_scope(
            space_ref, organization_context_ref, effective_scope_refs=effective_scope_refs)
        await self.preflight(scope)
        return scope

    async def source_inventory(self, scope: KnowledgeScopeV1, selected_refs: tuple[str, ...]) -> SpaceSourceInventoryV1:
        """活动来源管理目录不属于候选能力；候选选件通过同会话的 analysis 目录读取。"""
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)

    async def read_target(self) -> tuple[dict[str, object], tuple[QueryCatalogRecordV1, ...]]:
        """受控函数同时核 sealed 采用事实并读原四类元数据，不恢复写入权限。"""
        self._space = self._target.space_ref
        await self._execute("SELECT kb_control.set_query_space_v1(%s::uuid)", (self._space,))
        try:
            records = tuple(
                [
                    row
                    async for row in self._rows(
                        "SELECT * FROM kb_control.read_evaluation_target_v1(%s::jsonb)",
                        (self._target_json,),
                    )
                ]
            )
            contexts = tuple(row for row in records if row.record_kind == "evaluation_target_context")
            if len(contexts) != 1:
                raise ValueError("evaluation target context missing")
            context = contexts[0].to_object()
            self._owner._require_state(context)
            return context, tuple(row for row in records if row.record_kind != "evaluation_target_context")
        except Exception:
            self._owner._invalidated = True
            raise

    async def preflight(self, scope: KnowledgeScopeV1) -> QueryPreflightV1:
        """唯一范围映射与固定的封存目标必须一致，不要求版本已经业务启用。"""
        if self._space is not None:
            raise ValueError("evaluation query scope already bound")
        await self._execute(
            "SELECT space_ref FROM kb_control.resolve_knowledge_scope_v1(%s,%s,%s) "
            "WHERE state IN ('active','closing') LIMIT 2",
            (scope.audience_kind.value, scope.organization_context_ref, scope.use_context),
        )
        raw = await self._cursor.fetchone()
        if (
            not isinstance(raw, tuple | list)
            or len(raw) != 1
            or str(raw[0]) != self._target.space_ref
            or await self._cursor.fetchone() is not None
        ):
            raise KnowledgeQueryFailure(KnowledgeResultReason.SPACE_MAPPING_NOT_UNIQUE)
        context, records = await self.read_target()
        by_kind = {row.record_kind: row for row in records}
        if len(by_kind) != len(records) or set(by_kind) != {
            "space",
            "knowledge_version",
            "retrieval_manifest",
            "freshness_snapshot",
        }:
            raise ValueError("evaluation target metadata incomplete")
        self._require_compatible_index(by_kind["knowledge_version"])
        attempt = context["accepted_attempt_ref"]
        collection = context["collection_ref"]
        if not isinstance(attempt, str) or not isinstance(collection, str):
            raise ValueError("evaluation target adoption invalid")
        freshness = by_kind["freshness_snapshot"].to_object()
        revision, snapshot_revision = context["access_revision"], freshness.get("access_revision")
        if (
            type(revision) is not int
            or type(snapshot_revision) is not int
            or not self._target.built_access_revision <= snapshot_revision <= revision
        ):
            raise ValueError("evaluation freshness revision invalid")
        self._access_revision = revision
        self._attempt = attempt
        return QueryPreflightV1(
            self._target.space_ref,
            revision,
            self._target.knowledge_version_ref,
            by_kind["freshness_snapshot"].record_ref,
            attempt,
            collection,
            query_utc_v1(context["observed_at"]),
            records,
        )

    def _require_plan(self, plan: KnowledgeQueryPlan) -> None:
        super()._require_plan(plan)
        if (
            plan.knowledge_version_ref != self._target.knowledge_version_ref
            or self._access_revision is None
            or not self._target.built_access_revision <= plan.access_revision <= self._access_revision
        ):
            raise ValueError("evaluation query cannot replace target")

    def governance(self, plan: KnowledgeQueryPlan) -> AsyncIterator[QueryCatalogRecordV1]:
        """按固定评测目标读取完整来源治理记录。"""
        self._require_plan(plan)
        return self._rows(
            "SELECT * FROM kb_control.read_evaluation_governance_v1(%s::jsonb,NULL::uuid)", (self._target_json,)
        )

    def aliases(
        self,
        plan: KnowledgeQueryPlan,
        identifier: str,
        snapshot: CurrentUserAccessSnapshotV1,
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        """使用相同完整 ACL 预筛，不让被拒别名影响精确结果。"""
        self._require_plan(plan)
        if plan.identifier_values != (identifier,) or snapshot.canonical_digest != plan.user_access_snapshot_digest:
            raise ValueError("evaluation identifier binding mismatch")
        return self._rows(
            "SELECT * FROM kb_control.read_evaluation_identifier_candidates_v1"
            "(%s::jsonb,%s,%s,%s,%s,%s::text[],%s::text[],%s::text[],%s::uuid[],%s::uuid[])",
            (
                self._target_json,
                identifier,
                snapshot.identity_source,
                snapshot.user_account_ref,
                snapshot.organization_context_ref,
                list(snapshot.department_refs),
                list(snapshot.position_refs),
                list(snapshot.effective_scope_refs),
                list(plan.source_refs),
                list(plan.material_refs_filter),
            ),
        )

    async def reauthorization_records(
        self,
        request: FinalizationReauthorizationRequestV1
        | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
        *, related: tuple[HistoryReauthorizationRequestV1, ...] = (),
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        """三种原请求保留各自材料绑定与用途，重新授权仍只能读取本次固定候选。"""
        space, version, revision, purpose, materials, evidence, aliases = self._reauthorization_keys(request, related)
        if (space, version) != (self._target.space_ref, self._target.knowledge_version_ref):
            raise ValueError("evaluation reauthorization cannot replace original target")
        preflight = await self.preflight(request.knowledge_scope)
        if not self._target.built_access_revision <= revision <= preflight.access_revision:
            raise ValueError("evaluation reauthorization revision invalid")
        async for row in self._rows(
            "SELECT * FROM kb_control.read_evaluation_reauthorization_v1"
            "(%s::jsonb,%s::jsonb,%s,%s::bigint,%s::jsonb,%s::uuid[],%s::uuid[])",
            (
                self._target_json,
                request.knowledge_scope.canonical_bytes().decode("utf-8"),
                purpose,
                revision,
                json.dumps(materials, separators=(",", ":"), sort_keys=True),
                evidence,
                aliases,
            ),
        ):
            yield row
