"""核对查询实例配额、排队回收、原截止和失败分类。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_result import KnowledgeQueryEnvelopeV1, KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    HistoryReauthorizationRequestV1,
    KnowledgeAclPolicyIdentityV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
    KnowledgeReauthorizationStatus,
)
from knowledge_base.application.query.core import _QueryAdmission
from knowledge_base.application.query.service import KnowledgeQueryServiceV1
from knowledge_base.domain.query.models import KnowledgeQueryFailure
from knowledge_base.ports.query import QueryPreflightV1
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _NOW, _ref, _request, _World


class _BlockedCatalog(_World):
    """只在目录连接入口等待事件；入站校验、准入和失败分类均由真实查询服务执行。"""

    def __init__(self) -> None:
        super().__init__()
        self.elapsed_ns = 0
        self.entered: dict[str, asyncio.Event] = {}
        self.release: dict[str, asyncio.Event] = {}
        self.order: list[str] = []
        self.deadlines: dict[str, int] = {}
        self.tasks: list[asyncio.Task[KnowledgeQueryEnvelopeV1]] = []

    def service(self, *, utc_now: Callable[[], datetime] | None = None) -> KnowledgeQueryServiceV1:
        return KnowledgeQueryServiceV1(
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
            catalog=self, index=self, verification=self, tokenizer=self, content=self, numeric=self,
            boottime_ns=lambda: 1_000_000_000 + self.elapsed_ns,
            utc_now=utc_now or (lambda: _NOW + timedelta(microseconds=self.elapsed_ns // 1000)),
        )

    @asynccontextmanager
    async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[_BlockedCatalog]:
        current = asyncio.current_task()
        assert current is not None and deadline_boottime_ns > 0
        name = current.get_name()
        self.order.append(name)
        self.deadlines[name] = deadline_boottime_ns
        self.entered[name].set()
        await self.release[name].wait()
        yield self

    async def preflight(self, _: object) -> QueryPreflightV1:
        """释放连接后结束本次目录读取，不需要索引、正文或外部服务。"""
        raise KnowledgeQueryFailure(KnowledgeResultReason.SNAPSHOT_UNAVAILABLE)

    async def start(
        self, service: KnowledgeQueryServiceV1, name: str, organization: str = "org-one", *,
        deadline_seconds: float = 30,
    ) -> asyncio.Task[KnowledgeQueryEnvelopeV1]:
        request = _request()
        request = replace(
            request, request_ref=_ref(90 + len(self.tasks)),
            knowledge_scope=replace(request.knowledge_scope, organization_context_ref=organization),
            current_user_access_snapshot=replace(
                request.current_user_access_snapshot, organization_context_ref=organization,
            ),
            caller_deadline=KnowledgeCallerDeadlineV1(
                _NOW + timedelta(seconds=deadline_seconds), 1_000_000_000 + int(deadline_seconds * 1_000_000_000),
            ),
        )
        started = asyncio.Event()
        self.entered[name], self.release[name] = asyncio.Event(), asyncio.Event()

        async def query() -> KnowledgeQueryEnvelopeV1:
            started.set()
            return await service.query(request)

        task = asyncio.create_task(query(), name=name)
        self.tasks.append(task)
        await started.wait()
        return task


@asynccontextmanager
async def _queries() -> AsyncIterator[_BlockedCatalog]:
    world = _BlockedCatalog()
    try:
        async with asyncio.timeout(2):
            yield world
    finally:
        for task in world.tasks:
            task.cancel()
        await asyncio.gather(*world.tasks, return_exceptions=True)


@pytest.mark.anyio
async def test_scope_limit_does_not_block_eligible_scopes_and_total_limit_still_applies() -> None:
    """同范围两项占满后，后方其他范围可先运行；总量四项满额时，任何范围都须等候。"""
    async with _queries() as world:
        service = world.service()
        first = await world.start(service, "a1")
        await world.start(service, "a2")
        await world.start(service, "a3")
        other = await world.start(service, "b1", "org-two")
        await world.start(service, "b2", "org-two")
        await world.start(service, "c1", "org-three")
        assert world.order == ["a1", "a2", "b1", "b2"]
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await world.entered["a3"].wait()
        assert not world.entered["c1"].is_set()
        other.cancel()
        with pytest.raises(asyncio.CancelledError):
            await other
        await world.entered["c1"].wait()
        assert world.order == ["a1", "a2", "b1", "b2", "a3", "c1"]


@pytest.mark.anyio
async def test_queue_capacity_and_cancelled_waiter_release_only_their_owned_slot() -> None:
    """十六个等待位以外立即繁忙；取消等候者释放一个等待位，取消执行者唤醒最早可运行者。"""
    async with _queries() as world:
        advance_ns = 0
        utc_elapsed_ns = 0
        advance_utc_ns = 0

        def utc_now() -> datetime:
            nonlocal advance_ns, utc_elapsed_ns, advance_utc_ns
            observed = _NOW + timedelta(microseconds=utc_elapsed_ns // 1000)
            world.elapsed_ns += advance_ns
            utc_elapsed_ns += advance_utc_ns
            advance_ns = 0
            advance_utc_ns = 0
            return observed

        service = world.service(utc_now=utc_now)
        active = await world.start(service, "active1")
        await world.start(service, "active2")
        waiting = [await world.start(service, f"waiting{index}") for index in range(16)]
        overflow = await world.start(service, "overflow")
        assert (await overflow).result.reason is KnowledgeResultReason.RESOURCE_SATURATED
        assert world.order == ["active1", "active2"]
        original = _request()
        history = HistoryReauthorizationRequestV1(
            original.knowledge_scope, original.current_user_access_snapshot, original.caller_deadline,
            _ref(1), _ref(2), 1, (KnowledgeHistoricalEvidenceBindingV1(
                KnowledgeHistoricalMaterialBindingV1(
                    _ref(100), _ref(101), _ref(102),
                    KnowledgeAclPolicyIdentityV1(_ref(104), 1, "sha256:" + "a" * 64),
                ), 1, "CIT-01", _ref(105), "sha256:" + "b" * 64,
            ),),
        )
        checked = await service.reauthorize(history)
        assert checked.status is KnowledgeReauthorizationStatus.UNAVAILABLE
        assert checked.failure_reason is KnowledgeResultReason.RESOURCE_SATURATED
        expired = replace(history, caller_deadline=KnowledgeCallerDeadlineV1(_NOW, 1_000_000_000))
        assert (await service.reauthorize(expired)).failure_reason is KnowledgeResultReason.DEADLINE_EXHAUSTED
        short = replace(history, caller_deadline=KnowledgeCallerDeadlineV1(
            _NOW + timedelta(milliseconds=1), 1_001_000_000,
        ))
        advance_ns = 1_000_000
        assert (await service.reauthorize(short)).failure_reason is KnowledgeResultReason.DEADLINE_EXHAUSTED
        short = replace(short, caller_deadline=KnowledgeCallerDeadlineV1(
            _NOW + timedelta(milliseconds=1), 1_002_000_000,
        ))
        advance_utc_ns = 1_000_000
        assert (await service.reauthorize(short)).failure_reason is KnowledgeResultReason.DEADLINE_EXHAUSTED
        assert world.order == ["active1", "active2"]
        waiting[5].cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting[5]
        replacement = await world.start(service, "replacement")
        assert not replacement.done() and not world.entered["replacement"].is_set()
        overflow = await world.start(service, "overflow_again")
        assert (await overflow).result.reason is KnowledgeResultReason.RESOURCE_SATURATED
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        await world.entered["waiting0"].wait()
        assert world.order == ["active1", "active2", "waiting0"]


@pytest.mark.anyio
async def test_query_cores_own_independent_admission_capacity() -> None:
    """两个真实查询服务各自拥有准入对象；第二核心不消费第一核心的同范围许可。"""
    async with _queries() as world:
        first, second = world.service(), world.service()
        await world.start(first, "first1")
        await world.start(first, "first2")
        await world.start(first, "first_waiting")
        await world.start(second, "second1")
        await world.start(second, "second2")
        assert world.order == ["first1", "first2", "second1", "second2"]


@pytest.mark.anyio
async def test_queue_and_catalog_share_one_local_budget_while_new_request_keeps_outer_deadline() -> None:
    """排队不重起三秒预算；合法新请求可有新局部上限，仍不得超过原外层截止。"""
    async with _queries() as world:
        service = world.service()
        active = await world.start(service, "active1")
        await world.start(service, "active2")
        waiting = await world.start(service, "waiting")
        world.elapsed_ns = 900_000_000
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        await world.entered["waiting"].wait()
        assert world.deadlines["waiting"] == 11_000_000_000
        world.elapsed_ns = 10_000_000_000
        world.release["waiting"].set()
        assert (await waiting).result.reason is KnowledgeResultReason.DEADLINE_EXHAUSTED
        renewed = await world.start(service, "renewed")
        await world.entered["renewed"].wait()
        assert world.deadlines["renewed"] == 21_000_000_000
        world.release["renewed"].set()
        assert (await renewed).result.reason is KnowledgeResultReason.SNAPSHOT_UNAVAILABLE
        world.elapsed_ns = 29_000_000_000
        last = await world.start(service, "last")
        await world.entered["last"].wait()
        assert world.deadlines["last"] == 31_000_000_000
        world.elapsed_ns = 30_000_000_000
        world.release["last"].set()
        assert (await last).result.reason is KnowledgeResultReason.DEADLINE_EXHAUSTED


@pytest.mark.anyio
@pytest.mark.parametrize(("reason", "expected"), [
    (KnowledgeResultReason.INTEGRITY_FAILED, KnowledgeResultReason.INTEGRITY_FAILED),
    (KnowledgeResultReason.KNOWLEDGE_VERSION_CHANGED, KnowledgeResultReason.KNOWLEDGE_VERSION_CHANGED),
    (KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED, KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED),
    (KnowledgeResultReason.SNAPSHOT_UNAVAILABLE, KnowledgeResultReason.DEADLINE_EXHAUSTED),
])
async def test_query_keeps_known_denials_when_local_deadline_expires(
    monkeypatch: pytest.MonkeyPatch, reason: KnowledgeResultReason, expected: KnowledgeResultReason,
) -> None:
    """已确认拒绝不因局部超时获得重试资格；暂时不可用仍受原请求截止约束。"""
    async with _queries() as world:
        entered, release = asyncio.Event(), asyncio.Event()

        async def preflight(_: object) -> QueryPreflightV1:
            """受控目录只报告本次读取失败；服务负责出口时限和最终分类。"""
            entered.set()
            await release.wait()
            raise KnowledgeQueryFailure(reason)

        monkeypatch.setattr(world, "preflight", preflight)
        query = await world.start(world.service(), "failure")
        world.release["failure"].set()
        await entered.wait()
        world.elapsed_ns = 10_000_000_000
        release.set()
        result = (await query).result
        assert result.reason is expected
        assert result.evidence_bundle is None


@pytest.mark.anyio
@pytest.mark.parametrize(("deadline_seconds", "elapsed_ns", "reason"), [
    (0.02, 20_000_000, KnowledgeResultReason.DEADLINE_EXHAUSTED),
    (30, 1_000_000_000, KnowledgeResultReason.RESOURCE_SATURATED),
])
async def test_waiting_call_rechecks_original_boottime_budgets_before_catalog_access(
    deadline_seconds: float, elapsed_ns: int, reason: KnowledgeResultReason,
) -> None:
    """挂起恢复可先推进 BOOTTIME；槽位唤醒不能越过原调用或一秒排队截止后再访问目录。"""
    async with _queries() as world:
        service = world.service()
        active = await world.start(service, "active1")
        await world.start(service, "active2")
        waiting = await world.start(service, "waiting", deadline_seconds=deadline_seconds)
        assert not world.entered["waiting"].is_set()
        world.elapsed_ns = elapsed_ns
        world.release["waiting"].set()
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        result = await waiting
        assert result.result.reason is reason
        assert not world.entered["waiting"].is_set()


@pytest.mark.anyio
@pytest.mark.parametrize(("deadline_ns", "reason"), [
    (3_000_000_000, KnowledgeResultReason.RESOURCE_SATURATED),
    (500_000_000, KnowledgeResultReason.DEADLINE_EXHAUSTED),
])
async def test_admission_classifies_clock_advance_before_waiting(
    deadline_ns: int, reason: KnowledgeResultReason,
) -> None:
    """同步停顿耗尽排队预算时返回繁忙；原调用也已到期时返回截止耗尽。"""
    current_ns = 0

    def boottime() -> int:
        nonlocal current_ns
        observed_ns = current_ns
        current_ns = 1_000_000_001
        return observed_ns

    admission = _QueryAdmission(boottime)
    with pytest.raises(KnowledgeQueryFailure) as failure:
        async with admission.acquire(b"scope", deadline=deadline_ns):
            pytest.fail("已过期的排队调用不得获准执行")
    assert failure.value.reason is reason
