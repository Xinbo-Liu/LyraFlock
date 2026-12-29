"""默认单一空间的组织隔离、失败边界和原截止检查。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import Mock

import pytest

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeCallerDeadlineV1, KnowledgeScopeV1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1, KnowledgeUsePolicyV1
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.application.query.service import KnowledgeQueryServiceV1
from knowledge_base.domain.query.models import KnowledgeQueryFailure
from knowledge_base.ports.query import QueryCatalogPort

pytestmark = pytest.mark.anyio
_NOW = datetime(2026, 10, 11, tzinfo=UTC)
_SPACE = "01940000-0000-7000-8000-000000000001"
_PRIVATE = KnowledgeScopeV1(
    KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "organization", use_context="general_assistance"
)
_PUBLIC = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")


async def test_trusted_use_policy_controls_default_explicit_and_restored_scopes() -> None:
    """受信合成策略使用同一解析实现；通用入口拒绝目录或历史范围中的未支持用途。"""
    synthetic = replace(_PRIVATE, use_context="synthetic_research")
    resolved: list[KnowledgeScopeV1] = []

    class Session:
        async def resolve_space(self, scope: KnowledgeScopeV1) -> str:
            resolved.append(scope)
            return _SPACE

        async def selected_scope(self, *_: str, effective_scope_refs: tuple[str, ...] = ()) -> KnowledgeScopeV1:
            return synthetic

    class Catalog:
        @asynccontextmanager
        async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[Session]:
            yield Session()

    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=1), 1_000_000_000)
    for policy in (KnowledgeUsePolicyV1("synthetic_research", frozenset({"synthetic_research"})),
                   GENERAL_KNOWLEDGE_POLICY_V1):
        query = KnowledgeQueryServiceV1(
            use_policy=policy, catalog=cast(QueryCatalogPort, Catalog()), index=Mock(), verification=Mock(),
            tokenizer=Mock(), content=Mock(), numeric=Mock(), boottime_ns=lambda: 0, utc_now=lambda: _NOW,
        )
        initial = await query.resolve_default_scope(organization_context_ref="organization", deadline=deadline)
        assert initial.scope is not None and initial.scope.use_context == policy.default_use_context
        chosen = await query.resolve_message_scope(
            space_ref=_SPACE, organization_context_ref="organization", deadline=deadline,
        )
        restored = await query.resolve_default_scope(
            organization_context_ref="organization", deadline=deadline,
            preferred_scope=KnowledgeScopeV1.from_canonical_bytes(synthetic.canonical_bytes()),
        )
        if policy.allows(synthetic.use_context):
            assert chosen.scope == restored.scope == synthetic
        else:
            assert chosen.scope is restored.scope is None
            assert chosen.reason is restored.reason is KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED
    assert resolved == [synthetic, synthetic, _PRIVATE]


@pytest.mark.parametrize("failure", [None, KnowledgeResultReason.SPACE_UNCONFIGURED,
    KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE, KnowledgeResultReason.SPACE_MAPPING_NOT_UNIQUE])
async def test_only_absent_org_mapping_falls_back_to_public(failure: KnowledgeResultReason | None) -> None:
    """发布、状态和完整性异常不能把默认请求送到另一空间；内容能力在映射阶段不可达。"""
    scopes: list[KnowledgeScopeV1] = []

    class Session:
        async def resolve_space(self, scope: KnowledgeScopeV1) -> str:
            scopes.append(scope)
            if scope == _PRIVATE and failure is not None:
                raise KnowledgeQueryFailure(failure)
            return _SPACE

    class Catalog:
        @asynccontextmanager
        async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[Session]:
            assert deadline_boottime_ns == 1_000_000_000
            yield Session()

    content = Mock()
    # 故障注入替身：目录仅提供空间映射会话，隔离各类失败是否错误触发公共空间回退。
    query = KnowledgeQueryServiceV1(
        catalog=cast(QueryCatalogPort, Catalog()),
        index=Mock(),
        verification=Mock(),
        tokenizer=Mock(),
        content=content,
        numeric=Mock(),
        boottime_ns=lambda: 0,
        utc_now=lambda: _NOW,
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    result = await query.resolve_default_scope(organization_context_ref="organization",
        deadline=KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=1), 1_000_000_000))
    expected = _PUBLIC if failure is KnowledgeResultReason.SPACE_UNCONFIGURED else _PRIVATE
    assert scopes == ([_PRIVATE, _PUBLIC] if expected == _PUBLIC else [_PRIVATE])
    if failure in {None, KnowledgeResultReason.SPACE_UNCONFIGURED}:
        assert result.scope == expected and result.space_ref == _SPACE and result.reason is None
    else:
        assert result.scope is None and result.space_ref is None and result.reason == failure
    assert content.mock_calls == []


@pytest.mark.parametrize("case", ["before", "after", "foreign_org", "preferred_missing"])
async def test_original_deadline_and_explicit_default_cannot_be_widened(case: str) -> None:
    calls = []
    clock = [1_000_000_000 if case == "before" else 0]

    class Session:
        async def resolve_space(self, scope: KnowledgeScopeV1) -> str:
            calls.append(scope)
            if case == "preferred_missing":
                raise KnowledgeQueryFailure(KnowledgeResultReason.SPACE_UNCONFIGURED)
            return _SPACE

    class Catalog:
        @asynccontextmanager
        async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[Session]:
            yield Session()
            if case == "after":
                clock[0] = deadline_boottime_ns

    # 故障注入替身：目录仅提供空间映射会话，在原截止前后及指定空间失败处注入边界。
    query = KnowledgeQueryServiceV1(
        catalog=cast(QueryCatalogPort, Catalog()),
        index=Mock(),
        verification=Mock(),
        tokenizer=Mock(),
        content=Mock(),
        numeric=Mock(),
        boottime_ns=lambda: clock[0],
        utc_now=lambda: _NOW,
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    scope = (KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "foreign", use_context="general_assistance")
             if case == "foreign_org" else _PRIVATE)
    result = await query.resolve_default_scope(organization_context_ref="organization", preferred_scope=scope,
        deadline=KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=1), 1_000_000_000))
    assert result.scope is None and result.space_ref is None
    assert calls == ([] if case in {"before", "foreign_org"} else [_PRIVATE])
    assert result.reason == (KnowledgeResultReason.INTEGRITY_FAILED if case == "foreign_org"
        else KnowledgeResultReason.SPACE_UNCONFIGURED if case == "preferred_missing"
        else KnowledgeResultReason.DEADLINE_EXHAUSTED)
