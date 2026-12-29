"""活动来源端口的运行期装配与知识读取资源共享，不依赖数据库或安装环境。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

import app.composition.runtime as runtime_module
from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_request import KnowledgeQueryRequest
from agent_contracts.knowledge.query_result import KnowledgeQueryEnvelopeV1
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeReauthorizationResultV1,
)
from agent_contracts.knowledge.selection import KnowledgeScopeResolutionV1, KnowledgeSpaceResolutionV1
from agent_contracts.knowledge.sources import ActiveSourceSnapshotV1
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.conversation.memory_store import InMemoryConversationStore
from app.application.conversation.service import ConversationService
from app.application.knowledge_access import CurrentKnowledgeAccessReaderPort
from app.composition.paths import freeze_runtime_local_paths
from app.composition.runtime import RuntimeApplicationContainer
from app.composition.services import ConversationServices, RuntimeStorageBundle, build_application_conversation_store
from app.composition.settings_plan import project_application_runtime_plan
from app.infrastructure.async_io import BlockingIoRunnerPort, InlineBlockingIoRunner
from app.infrastructure.knowledge_dates import LockedKnowledgeDatesV1
from app.infrastructure.memory_store_adapters import AsyncConversationStoreAdapter
from app.schemas.context import TrustedContext
from app.schemas.material_readiness import MaterialReadinessRegistry
from knowledge_base import composition
from knowledge_base.adapters.filesystem import query_verification
from knowledge_base.adapters.filesystem.query_verification import QueryRuntimeInputsV1
from knowledge_base.adapters.postgres.analysis import PostgresKnowledgeAnalysisCatalogV1
from knowledge_base.adapters.postgres.query import PostgresKnowledgeQueryCatalogV1
from knowledge_base.adapters.qdrant import query as qdrant_query
from knowledge_base.adapters.query import locked_tokenizer
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1
from knowledge_base.adapters.tei import client as tei_client
from knowledge_base.application.analysis.service import KnowledgeAnalysisServiceV1
from knowledge_base.application.query.service import KnowledgeQueryServiceV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from tests.settings_test_support import build_test_settings


class _Query:
    """结构化查询替身不实现活动来源能力；装配不得从查询对象反推该能力。"""

    async def resolve_default_scope(
        self, *, organization_context_ref: str, deadline: KnowledgeCallerDeadlineV1,
        preferred_scope: KnowledgeScopeV1 | None = None, effective_scope_refs: tuple[str, ...] = (),
    ) -> KnowledgeSpaceResolutionV1:
        raise AssertionError("活动来源装配不执行查询")

    async def resolve_message_scope(
        self, *, space_ref: str, organization_context_ref: str, deadline: KnowledgeCallerDeadlineV1,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> KnowledgeScopeResolutionV1:
        raise AssertionError("活动来源装配不执行查询")

    async def query(self, request: KnowledgeQueryRequest) -> KnowledgeQueryEnvelopeV1:
        raise AssertionError("活动来源装配不执行查询")

    async def reauthorize(
        self, request: FinalizationReauthorizationRequestV1 | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
    ) -> KnowledgeReauthorizationResultV1:
        raise AssertionError("活动来源装配不执行查询")


class _ActiveSources:
    """记录原始目录请求并交付同一个投影，不提供查询实现或正文权限。"""

    def __init__(self, result: ActiveSourceSnapshotV1) -> None:
        self.result = result
        self.calls: list[tuple[KnowledgeScopeV1, tuple[str, ...], CurrentUserAccessSnapshotV1]] = []

    async def inspect_active_sources(
        self, scope: KnowledgeScopeV1, selected_refs: tuple[str, ...] = (),
        *, snapshot: CurrentUserAccessSnapshotV1, selected_members_only: bool = False,
    ) -> ActiveSourceSnapshotV1:
        assert not selected_members_only
        self.calls.append((scope, selected_refs, snapshot))
        return self.result


class _Identity:
    """容器只转交已经取得的访问快照，不在装配或目录代理处重新认证。"""

    async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
        raise AssertionError("装配不能重新读取身份")


class _StartupBarrier:
    """在知识装配之后暂停资源启动，观察未就绪和回滚期间的请求边界。"""

    def __init__(self) -> None:
        self.entered, self.release, self.closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.close_release: asyncio.Event | None = None
        self.failure: RuntimeError | None = None
        self.close_count = 0

    async def astart(self) -> None:
        self.entered.set()
        await self.release.wait()
        if self.failure is not None:
            raise self.failure

    async def aclose(self) -> None:
        self.closing.set()
        if self.close_release is not None:
            await self.close_release.wait()
        self.close_count += 1


@pytest.mark.anyio
@pytest.mark.usefixtures("prevalidated_windows_private_acl")
@pytest.mark.parametrize("outcome", (
    "ready", "unconfigured", "missing_port", "failed", "cancelled", "closed_during_start", "closed_during_knowledge",
    "late_knowledge_after_close",
))
async def test_active_sources_follow_real_container_lifecycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str,
) -> None:
    """真实启动/关闭链只在就绪后开放独立来源端口，失败或取消均关闭同一资源。"""
    now = datetime(2026, 11, 3, tzinfo=UTC)
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "organization",
                             use_context=GENERAL_KNOWLEDGE_POLICY_V1.default_use_context)
    snapshot = CurrentUserAccessSnapshotV1(
        "member", "organization", ("department",), (), (), "session", now, now + timedelta(seconds=60),
        identity_source="workbench",
    )
    selected_refs = ("01940000-0000-7000-8000-000000000001",)
    result = ActiveSourceSnapshotV1("01940000-0000-7000-8000-000000000002", None, now, ())
    active_sources, identity, barrier = _ActiveSources(result), _Identity(), _StartupBarrier()
    knowledge = KnowledgeConversationRuntime(
        _Query(), identity, lambda: (now, 0), lambda: selected_refs[0], lambda _material: None,
        active_sources=None if outcome == "missing_port" else active_sources,
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    events: list[str] = []

    @asynccontextmanager
    async def knowledge_resources(
        authenticator: CurrentKnowledgeAccessReaderPort, dates: LockedKnowledgeDatesV1,
        *, startup_remaining_seconds: float, blocking_io_runner: BlockingIoRunnerPort,
    ) -> AsyncIterator[KnowledgeConversationRuntime]:
        assert authenticator is identity and dates is test_dates and startup_remaining_seconds > 0
        events.append("open")
        try:
            if outcome in {"cancelled", "closed_during_knowledge", "late_knowledge_after_close"}:
                barrier.entered.set()
                try:
                    await barrier.release.wait()
                except asyncio.CancelledError:
                    if outcome != "late_knowledge_after_close":
                        raise
                    # 关闭序列已越过知识栈，再交付迟到资源，必须由同一所有者补偿关闭。
                    await barrier.closing.wait()
            yield knowledge
        finally:
            events.append("close")

    settings = freeze_runtime_local_paths(build_test_settings(), application_root=tmp_path)
    plan = project_application_runtime_plan(settings, runtime_root=tmp_path)
    # 存储只提供装配所需的实例引用；数据库连通性由存储集成测试验证。
    store = build_application_conversation_store(
        plan.storage, application_root=tmp_path, blocking_io_runner=InlineBlockingIoRunner(),
    )
    storage = RuntimeStorageBundle(store, (), (barrier,))
    service = ConversationService(
        AsyncConversationStoreAdapter(InMemoryConversationStore(), InlineBlockingIoRunner()), UuidReferenceFactory(),
    )
    build_conversation = Mock(return_value=ConversationServices(service, None, None))
    monkeypatch.setattr(runtime_module, "build_application_storage_bundle", lambda *_args, **_kwargs: storage)
    monkeypatch.setattr(runtime_module, "build_conversation_services", build_conversation)
    test_dates = object()
    monkeypatch.setattr(runtime_module, "load_production_knowledge_dates_v1", lambda: test_dates)
    runtime = RuntimeApplicationContainer(
        plan=plan, material_registry=MaterialReadinessRegistry(items=()),
        knowledge_authenticator=identity,
        knowledge_runtime_factory=None if outcome == "unconfigured" else knowledge_resources,
        startup_timeout_seconds=5, resource_close_timeout_seconds=1,
    )

    async def require_unavailable() -> None:
        with pytest.raises(RuntimeError, match="knowledge_environment_unavailable"):
            await runtime.inspect_active_sources(scope, selected_refs, snapshot=snapshot)

    await require_unavailable()
    startup = asyncio.create_task(runtime.astart())
    try:
        if outcome == "missing_port":
            with pytest.raises(RuntimeError, match="knowledge_active_sources_unavailable"):
                await startup
        else:
            await asyncio.wait_for(barrier.entered.wait(), timeout=1)
            starting_state = runtime.lifecycle_state
            assert starting_state == "starting"
            await require_unavailable()
            if outcome == "cancelled":
                startup.cancel()
                with pytest.raises(BaseExceptionGroup) as startup_failure:
                    await startup
                cancellation, other = startup_failure.value.split(asyncio.CancelledError)
                assert cancellation is not None and other is None
            elif outcome in {"closed_during_start", "closed_during_knowledge", "late_knowledge_after_close"}:
                barrier.close_release = asyncio.Event()
                closing = asyncio.create_task(runtime.aclose())
                await asyncio.wait_for(barrier.closing.wait(), timeout=1)
                repeated_close = asyncio.create_task(runtime.aclose())
                await require_unavailable()
                barrier.close_release.set()
                if outcome in {"closed_during_start", "closed_during_knowledge"}:
                    results = await asyncio.gather(closing, repeated_close, startup, return_exceptions=True)
                    for failure in results:
                        assert isinstance(failure, BaseExceptionGroup)
                        cancellation, other = failure.split(asyncio.CancelledError)
                        assert cancellation is not None and other is None
                else:
                    await asyncio.gather(closing, repeated_close)
                    with pytest.raises(asyncio.CancelledError):
                        await startup
                assert runtime.lifecycle_state == "closed"
                await require_unavailable()
            elif outcome == "failed":
                barrier.failure = RuntimeError("resource_start_failed")
                barrier.release.set()
                with pytest.raises(RuntimeError, match="resource_start_failed"):
                    await startup
            else:
                barrier.release.set()
                await startup
                assert runtime.lifecycle_state == "ready"
                assert build_conversation.call_args.kwargs["knowledge_runtime"] is (
                    None if outcome == "unconfigured" else knowledge
                )
                if outcome == "unconfigured":
                    await require_unavailable()
                else:
                    assert runtime.knowledge_available
                    assert await runtime.inspect_active_sources(scope, selected_refs, snapshot=snapshot) is result
                    received_scope, received_refs, received_snapshot = active_sources.calls[0]
                    assert received_scope is scope and received_refs is selected_refs and received_snapshot is snapshot
                barrier.close_release = asyncio.Event()
                closing = asyncio.create_task(runtime.aclose())
                await asyncio.wait_for(barrier.closing.wait(), timeout=1)
                await require_unavailable()
                barrier.close_release.set()
                await closing
        await require_unavailable()
        assert not runtime.knowledge_available
        assert barrier.close_count == (2 if outcome == "closed_during_start" else 1)
        assert events == ([] if outcome == "unconfigured" else ["open", "close"])
        assert len(active_sources.calls) == (1 if outcome == "ready" else 0)
    finally:
        barrier.release.set()
        if barrier.close_release is not None:
            barrier.close_release.set()
        if not startup.done():
            startup.cancel()
        await asyncio.gather(startup, return_exceptions=True)
        if outcome in {"cancelled", "closed_during_start", "closed_during_knowledge"}:
            previous_closes = barrier.close_count
            with pytest.raises(BaseExceptionGroup) as close_failure:
                await runtime.aclose()
            cancellation, other = close_failure.value.split(asyncio.CancelledError)
            assert cancellation is not None and other is None
            assert barrier.close_count == previous_closes
        else:
            await runtime.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("index_failure", (False, True))
async def test_production_knowledge_composition_shares_read_resources_and_owns_clients(
    monkeypatch: pytest.MonkeyPatch, index_failure: bool,
) -> None:
    """真实查询和原文服务共用读取资源；活动目录复用查询实例，失败仅关闭已创建客户端。"""
    raw = (Path(__file__).parents[3] / "docs/knowledge_base/contract/candidate-lock.json").read_bytes()
    inputs = QueryRuntimeInputsV1(
        KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION),
        tokenizer_binding_from_candidate_v1(json.loads(raw)),
    )
    verification = query_verification.RootRecordedQueryVerificationV1()
    verify_installation = Mock()
    monkeypatch.setattr(verification, "load_runtime", lambda: inputs)
    monkeypatch.setattr(verification, "verify_installation", verify_installation)
    monkeypatch.setattr(query_verification, "RootRecordedQueryVerificationV1", lambda: verification)
    tokenizer = object()
    create_tokenizer = Mock(return_value=tokenizer)
    monkeypatch.setattr(locked_tokenizer, "LockedTokenizerV1", create_tokenizer)
    closed: list[str] = []

    class Client:
        """仅替代外部 HTTP 资源，真实服务构造与 finally 保持执行。"""

        def __init__(self, name: str) -> None:
            self.name = name

        async def aclose(self) -> None:
            closed.append(self.name)

    embedding, index = Client("embedding"), Client("index")
    create_embedding = Mock(return_value=embedding)
    create_index = Mock(
        side_effect=RuntimeError("index_creation_failed") if index_failure else None, return_value=index,
    )
    monkeypatch.setattr(tei_client, "FixedTeiEmbeddingClientV1", create_embedding)
    monkeypatch.setattr(qdrant_query, "FixedQdrantKnowledgeQueryV1", create_index)

    async def run_canonical_read(operation: Callable[[], bytes]) -> bytes:
        raise AssertionError("资源装配不能读取正文")

    async def assemble() -> None:
        async with composition.build_production_knowledge_conversation_services_v1(
            startup_deadline_boottime_ns=123, run_canonical_read=run_canonical_read,
        ) as services:
            query, analysis = services.query, services.analysis
            assert isinstance(query, KnowledgeQueryServiceV1) and isinstance(analysis, KnowledgeAnalysisServiceV1)
            assert services.active_sources is query
            assert isinstance(query._catalog, PostgresKnowledgeQueryCatalogV1)
            assert isinstance(analysis._catalog, PostgresKnowledgeAnalysisCatalogV1)
            assert query._catalog._reads is services.read_scope
            assert analysis._catalog._reads is services.read_scope
            assert id(query._core._content) == id(analysis._content)
            assert query._core._verification is analysis._verification is verification
            assert query._core._tokenizer is tokenizer and id(query._core._index) == id(index)
            assert query._use_policy is analysis._use_policy is GENERAL_KNOWLEDGE_POLICY_V1
            assert not closed

    if index_failure:
        with pytest.raises(RuntimeError, match="index_creation_failed"):
            await assemble()
    else:
        await assemble()
    verify_installation.assert_called_once_with(deadline_boottime_ns=123)
    create_tokenizer.assert_called_once_with(model_root=Path(inputs.tokenizer.container_root), binding=inputs.tokenizer)
    create_embedding.assert_called_once_with(endpoints=inputs.endpoints)
    create_index.assert_called_once_with(endpoints=inputs.endpoints, embedding=embedding)
    assert closed == (["embedding"] if index_failure else ["index", "embedding"])
