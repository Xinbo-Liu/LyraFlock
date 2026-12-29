"""应用唯一知识查询端口；固定生产装配不接候选目标或评测开关。"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
    knowledge_scope_accessible_v1,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from agent_contracts.knowledge.purpose import KnowledgeUsePolicyV1
from agent_contracts.knowledge.query_request import (
    KNOWLEDGE_METADATA_DEADLINE_MS_V1,
    MAX_SELECTED_SOURCE_REFS_V1,
    KnowledgeQueryRequest,
)
from agent_contracts.knowledge.query_result import KnowledgeQueryEnvelopeV1, KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeReauthorizationResultV1,
)
from agent_contracts.knowledge.selection import KnowledgeScopeResolutionV1, KnowledgeSpaceResolutionV1
from agent_contracts.knowledge.sources import ActiveSourceSnapshotV1, SourceDirectorySummaryV1, VisibleSourceVersionV1
from knowledge_base.application.query.authorization import require_query_snapshot_v1
from knowledge_base.application.query.core import QueryExecutionCoreV1, _boottime_ns, _ContentReader, _NumericExtractor
from knowledge_base.domain.query.models import KnowledgeQueryFailure
from knowledge_base.ports.query import (
    QueryCatalogPort,
    QueryEntryVerificationPort,
    QueryIndexPort,
    QueryTokenizerPort,
    SpaceSourceInventoryV1,
)


class KnowledgeQueryServiceV1:
    """组合根唯一业务实现，候选评测不能通过此接口改变活动版本选择。"""

    def __init__(
        self,
        *,
        use_policy: KnowledgeUsePolicyV1,
        catalog: QueryCatalogPort,
        index: QueryIndexPort,
        verification: QueryEntryVerificationPort,
        tokenizer: QueryTokenizerPort,
        content: _ContentReader,
        numeric: _NumericExtractor,
        query_max_tokens: int = 256,
        boottime_ns: Callable[[], int] | None = None,
        utc_now: Callable[[], datetime] | None = None,
    ) -> None:
        """注入目录、索引、安装核验及已授权正文读取能力，业务请求不改变依赖装配。

        目录提供受控只读事务与当前元数据回核，索引返回同一版本的两通道结果。
        tokenizer 绑定已核验的本地文件，不访问远端或填充输入；数值及位置来自授权原文，实体、单位和期间仍按原文解释。
        boottime_ns 默认使用系统 BOOTTIME，测试可控制其推进；utc_now 核对结果时限，不替代数据库事务时间。
        """
        self._use_policy = use_policy
        self._catalog = catalog
        self._boottime = boottime_ns or _boottime_ns
        self._utc_now = utc_now or (lambda: datetime.now(UTC))
        self._core = QueryExecutionCoreV1(
            use_policy=use_policy, catalog=catalog, index=index, verification=verification, tokenizer=tokenizer,
            query_max_tokens=query_max_tokens,
            content=content, numeric=numeric, boottime_ns=self._boottime, utc_now=utc_now,
        )

    async def resolve_message_scope(
        self, *, space_ref: str, organization_context_ref: str, deadline: KnowledgeCallerDeadlineV1,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> KnowledgeScopeResolutionV1:
        """在原消息剩余预算内精确解析空间；不检查活动版本、读取资料或授予权限。"""
        require_uuidv7_v1(space_ref, field_name="space_ref")
        remaining = min(
            (deadline.deadline_boottime_ns - self._boottime()) / 1_000_000_000,
            (deadline.expires_at - self._utc_now()).total_seconds(),
        )
        if remaining <= 0:
            return KnowledgeScopeResolutionV1(None, KnowledgeResultReason.DEADLINE_EXHAUSTED)
        try:
            async with asyncio.timeout(remaining):
                async with self._catalog.session(deadline_boottime_ns=deadline.deadline_boottime_ns) as session:
                    scope = await session.selected_scope(space_ref, organization_context_ref,
                                                         effective_scope_refs=effective_scope_refs)
                if self._boottime() >= deadline.deadline_boottime_ns or self._utc_now() >= deadline.expires_at:
                    return KnowledgeScopeResolutionV1(None, KnowledgeResultReason.DEADLINE_EXHAUSTED)
                if not self._use_policy.allows(scope.use_context):
                    return KnowledgeScopeResolutionV1(None, KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED)
                return KnowledgeScopeResolutionV1(scope)
        except TimeoutError:
            return KnowledgeScopeResolutionV1(None, KnowledgeResultReason.DEADLINE_EXHAUSTED)
        except KnowledgeQueryFailure as exc:
            return KnowledgeScopeResolutionV1(None, exc.reason)

    async def resolve_default_scope(
        self, *, organization_context_ref: str, deadline: KnowledgeCallerDeadlineV1,
        preferred_scope: KnowledgeScopeV1 | None = None,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> KnowledgeSpaceResolutionV1:
        """首次选当前组织，否则公共；已有默认只解析该范围，错误和暂停不触发换空间。"""
        if preferred_scope is not None and not self._use_policy.allows(preferred_scope.use_context):
            return KnowledgeSpaceResolutionV1(None, None, KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED)
        private = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, organization_context_ref,
                                   use_context=self._use_policy.default_use_context)
        public = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None,
                                  use_context=self._use_policy.default_use_context)
        if (preferred_scope is not None
                and not knowledge_scope_accessible_v1(preferred_scope, organization_context_ref, effective_scope_refs)):
            return KnowledgeSpaceResolutionV1(None, None, KnowledgeResultReason.INTEGRITY_FAILED)
        scopes = (preferred_scope,) if preferred_scope is not None else (private, public)
        for scope in scopes:
            remaining = min((deadline.deadline_boottime_ns - self._boottime()) / 1_000_000_000,
                            (deadline.expires_at - self._utc_now()).total_seconds())
            if remaining <= 0:
                return KnowledgeSpaceResolutionV1(None, None, KnowledgeResultReason.DEADLINE_EXHAUSTED)
            try:
                async with asyncio.timeout(remaining):
                    async with self._catalog.session(deadline_boottime_ns=deadline.deadline_boottime_ns) as session:
                        space = await session.resolve_space(scope)
                if self._boottime() >= deadline.deadline_boottime_ns or self._utc_now() >= deadline.expires_at:
                    return KnowledgeSpaceResolutionV1(None, None, KnowledgeResultReason.DEADLINE_EXHAUSTED)
                return KnowledgeSpaceResolutionV1(scope, space)
            except TimeoutError:
                return KnowledgeSpaceResolutionV1(None, None, KnowledgeResultReason.DEADLINE_EXHAUSTED)
            except KnowledgeQueryFailure as exc:
                if preferred_scope is not None or exc.reason is not KnowledgeResultReason.SPACE_UNCONFIGURED:
                    return KnowledgeSpaceResolutionV1(None, None, exc.reason)
        return KnowledgeSpaceResolutionV1(None, None, KnowledgeResultReason.SPACE_UNCONFIGURED)

    async def inspect_active_sources(
        self, scope: KnowledgeScopeV1, selected_refs: tuple[str, ...] = (),
        *, snapshot: CurrentUserAccessSnapshotV1, selected_members_only: bool = False,
    ) -> ActiveSourceSnapshotV1:
        """同一事务读取活动版本收录的资料和文件目录，退出后复核原预算和当前成员的访问快照。

        尚无活动版本仍返回已授权的文件身份。
        """
        if not self._use_policy.allows(scope.use_context):
            raise KnowledgeQueryFailure(KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED)
        if (selected_members_only and not selected_refs or len(selected_refs) > MAX_SELECTED_SOURCE_REFS_V1
                or tuple(sorted(set(selected_refs))) != selected_refs):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        for ref in selected_refs:
            require_uuidv7_v1(ref, field_name="source_ref")
        deadline = self._boottime() + KNOWLEDGE_METADATA_DEADLINE_MS_V1 * 1_000_000
        try:
            async with asyncio.timeout(3):
                async with self._catalog.session(deadline_boottime_ns=deadline) as session:
                    inventory = await session.source_inventory(scope, selected_refs)
                    require_query_snapshot_v1(snapshot, inventory.observed_at)
                    members = _validated_source_inventory(inventory, selected_refs)
                    bindings = {version: source for source, version in members}
                    for item in inventory.selected_sources:
                        current_ref = item.current_source_version_ref
                        if current_ref is not None:
                            if current_ref in bindings and bindings[current_ref] != item.source_ref:
                                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
                            bindings[current_ref] = item.source_ref
                    if selected_members_only:
                        selected = set(selected_refs)
                        members = tuple(pair for pair in members if pair[0] in selected)
                        bindings = {version: source for version, source in bindings.items() if source in selected}
                    visible = await session.visible_source_versions(tuple(sorted(bindings)), snapshot)
                    result = _visible_source_snapshot(inventory, members, bindings, visible)
        except TimeoutError:
            raise KnowledgeQueryFailure(KnowledgeResultReason.DEADLINE_EXHAUSTED) from None
        if self._boottime() >= deadline:
            raise KnowledgeQueryFailure(KnowledgeResultReason.DEADLINE_EXHAUSTED)
        require_query_snapshot_v1(snapshot, self._utc_now())
        return result

    async def query(self, request: KnowledgeQueryRequest) -> KnowledgeQueryEnvelopeV1:
        """查询当前活动版本；请求不选择候选版本，也不注入离线观察器。"""
        return await self._core.query(request)

    async def reauthorize_related_history(
        self, requests: tuple[HistoryReauthorizationRequestV1, ...],
    ) -> tuple[KnowledgeReauthorizationResultV1, ...]:
        """复核连续历史证据组，保留每个原请求的结果身份。"""
        return await self._core.reauthorize_related_history(requests)

    async def reauthorize(
        self, request: FinalizationReauthorizationRequestV1 | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
    ) -> KnowledgeReauthorizationResultV1:
        """按当前目录复核权限及完整绑定，不恢复原读取许可。"""
        return await self._core.reauthorize(request)


def _validated_source_inventory(
    inventory: SpaceSourceInventoryV1, selected_refs: tuple[str, ...],
) -> tuple[tuple[str, str], ...]:
    """先验证完整封存成员摘要，再由调用会话按当前 ACL 筛选可展示成员。"""
    summaries = inventory.selected_sources
    if len(summaries) > len(selected_refs) or {item.source_ref for item in summaries} - set(selected_refs):
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    if len({item.source_ref for item in summaries}) != len(summaries):
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    for item in summaries:
        current_ref = item.current_source_version_ref
        if current_ref is not None:
            try:
                require_uuidv7_v1(current_ref, field_name="current_source_version_ref")
            except (TypeError, ValueError):
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED) from None
    preflight = inventory.active_preflight
    if preflight is None:
        return ()
    if preflight.space_ref != inventory.space_ref or preflight.observed_at != inventory.observed_at:
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    records = [record.to_object() for record in preflight.records if record.record_kind == "freshness_snapshot"]
    if len(records) != 1:
        raise KnowledgeQueryFailure(KnowledgeResultReason.SNAPSHOT_UNAVAILABLE)
    snapshot = records[0]
    items = snapshot.get("source_items")
    if not isinstance(items, list) or not 1 <= len(items) <= 1000:
        raise KnowledgeQueryFailure(KnowledgeResultReason.SNAPSHOT_UNAVAILABLE)
    members: list[tuple[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        source_ref, version_ref = item.get("source_ref"), item.get("source_version_ref")
        if not isinstance(source_ref, str) or not isinstance(version_ref, str):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        try:
            require_uuidv7_v1(source_ref, field_name="source_ref")
            require_uuidv7_v1(version_ref, field_name="source_version_ref")
        except (TypeError, ValueError):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED) from None
        members.append((source_ref, version_ref))
    if len({version_ref for _source_ref, version_ref in members}) != len(members):
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    universe = {
        "schema_version": 1, "space_ref": preflight.space_ref,
        "knowledge_version_ref": preflight.knowledge_version_ref,
        "source_versions": [
            {"source_ref": source_ref, "source_version_ref": version_ref}
            for source_ref, version_ref in members
        ],
    }
    if snapshot.get("source_version_universe_digest_hex") != sha256(canonical_json_bytes_v1(universe)).hexdigest():
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    return tuple(members)


def _visible_source_snapshot(
    inventory: SpaceSourceInventoryV1, members: tuple[tuple[str, str], ...],
    bindings: dict[str, str], versions: tuple[VisibleSourceVersionV1, ...],
) -> ActiveSourceSnapshotV1:
    """保留可见成员的逐版本权利观察，再汇总来源状态；未收录当前版不参与活动汇总。"""
    visible = {item.source_version_ref: item for item in versions}
    if len(visible) != len(versions) or any(
        bindings.get(ref) != item.source_ref or item.rights_state not in {"confirmed", "pending_confirmation"}
        or type(item.rights_valid) is not bool or (item.rights_valid and item.rights_state != "confirmed")
        for ref, item in visible.items()
    ):
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    visible_members = tuple(visible[version_ref] for _source_ref, version_ref in members if version_ref in visible)
    by_source: dict[str, list[VisibleSourceVersionV1]] = {}
    for member in visible_members:
        by_source.setdefault(member.source_ref, []).append(member)
    summaries: list[SourceDirectorySummaryV1] = []
    for item in inventory.selected_sources:
        if item.current_source_version_ref not in visible:
            continue
        active = by_source.get(item.source_ref, [])
        state = ("confirmed" if any(version.rights_state == "confirmed" for version in active)
                 else "pending_confirmation" if active else None)
        summaries.append(replace(
            item, active_rights_state=state,
            active_rights_valid=item.state == "readable" and any(version.rights_valid for version in active),
        ))
    return ActiveSourceSnapshotV1(
        inventory.space_ref,
        inventory.active_preflight.knowledge_version_ref if inventory.active_preflight is not None else None,
        inventory.observed_at, visible_members, tuple(summaries),
    )
