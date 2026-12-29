"""活动来源目录只复用查询预检封存成员，不暴露正文或目录外资料。"""

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import cast
from unittest.mock import Mock

import pytest

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.sources import SourceDirectorySummaryV1, VisibleSourceVersionV1
from knowledge_base.adapters.postgres import query_session
from knowledge_base.application.query.service import KnowledgeQueryServiceV1
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryCatalogRecordV1
from knowledge_base.ports.query import (
    QueryCatalogPort,
    QueryPreflightV1,
    SpaceSourceInventoryV1,
)


def _snapshot(now: datetime) -> CurrentUserAccessSnapshotV1:
    return CurrentUserAccessSnapshotV1(
        "member", "organization", ("department",), (), (), "session",
        now, now + timedelta(seconds=60), identity_source="workbench",
    )


def _service(
    catalog: object, *, utc_now: Callable[[], datetime], boottime_ns: Callable[[], int] = lambda: 0,
) -> KnowledgeQueryServiceV1:
    """只测活动目录读取，其他查询依赖不会在此路径触发。"""
    # 故障注入替身：局部 Catalog 仅实现活动目录所需的会话方法。
    stub = cast(QueryCatalogPort, catalog)
    return KnowledgeQueryServiceV1(
        catalog=stub, index=Mock(), verification=Mock(), tokenizer=Mock(),
        content=Mock(), numeric=Mock(), boottime_ns=boottime_ns, utc_now=utc_now,
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )


@pytest.mark.parametrize("allowed", [True, False])
def test_active_sources_are_bound_to_preflight_version_and_digest(allowed: bool) -> None:
    space = "01940000-0000-7000-8000-000000000001"
    version = "01940000-0000-7000-8000-000000000002"
    source = "01940000-0000-7000-8000-000000000003"
    source_version = "01940000-0000-7000-8000-000000000004"
    snapshot_ref = "01940000-0000-7000-8000-000000000005"
    observed = datetime(2026, 11, 3, tzinfo=UTC)
    universe = {"schema_version": 1, "space_ref": space, "knowledge_version_ref": version,
                "source_versions": [{"source_ref": source, "source_version_ref": source_version}]}
    snapshot = {"source_items": [{"source_ref": source, "source_version_ref": source_version}],
                "source_version_universe_digest_hex": sha256(canonical_json_bytes_v1(universe)).hexdigest()}
    scope = KnowledgeScopeV1(
        KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "organization", use_context="general_assistance"
    )
    visible_rows = [VisibleSourceVersionV1(source, source_version, "confirmed", True)]
    visible_reads: list[tuple[str, ...]] = []

    class Session:
        async def visible_source_versions(
            self, versions: tuple[str, ...], access: CurrentUserAccessSnapshotV1,
        ) -> tuple[VisibleSourceVersionV1, ...]:
            assert access == _snapshot(observed)
            visible_reads.append(versions)
            return tuple(visible_rows) if allowed else ()

        async def source_inventory(
            self, received: KnowledgeScopeV1, refs: tuple[str, ...]
        ) -> SpaceSourceInventoryV1:
            assert received == scope
            preflight = QueryPreflightV1(space, 1, version, snapshot_ref, snapshot_ref, "collection", observed,
                                         (QueryCatalogRecordV1("freshness_snapshot", snapshot_ref,
                                                               canonical_json_bytes_v1(snapshot)),))
            summaries = (SourceDirectorySummaryV1(source, "完整的业务需求文档.docx", source_version,
                                                   "readable", "confirmed"),) if refs else ()
            return SpaceSourceInventoryV1(space, observed, preflight, summaries)

    class Catalog:
        @asynccontextmanager
        async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[Session]:
            assert deadline_boottime_ns == 3_000_000_000
            yield Session()

    service = _service(Catalog(), utc_now=lambda: observed)

    async def run() -> None:
        result = await service.inspect_active_sources(scope, snapshot=_snapshot(observed))
        assert result.space_ref == space and result.knowledge_version_ref == version
        assert result.source_versions == (tuple(visible_rows) if allowed else ())
        selected = await service.inspect_active_sources(scope, (source,), snapshot=_snapshot(observed))
        assert [item.source_label for item in selected.selected_sources] == (
            ["完整的业务需求文档.docx"] if allowed else []
        )
        assert all(item.active_rights_state == "confirmed" and item.active_rights_valid
                   for item in selected.selected_sources)
        if allowed:
            valid_row = visible_rows[0]
            for invalid_rows in (
                [VisibleSourceVersionV1(snapshot_ref, source_version, "confirmed", True)],
                [VisibleSourceVersionV1(source, snapshot_ref, "confirmed", True)],
                [valid_row, valid_row],
            ):
                visible_rows[:] = invalid_rows
                with pytest.raises(KnowledgeQueryFailure) as failure:
                    await service.inspect_active_sources(scope, (source,), snapshot=_snapshot(observed))
                assert failure.value.reason is KnowledgeResultReason.INTEGRITY_FAILED
            visible_rows[:] = [valid_row]
        original_items = snapshot["source_items"]
        member = {"source_ref": source, "source_version_ref": source_version}
        wrong_owner = {"source_ref": snapshot_ref, "source_version_ref": source_version}
        previous_reads = len(visible_reads)
        for invalid_members in ([member, member], [member, wrong_owner], [wrong_owner]):
            snapshot["source_items"] = invalid_members
            snapshot["source_version_universe_digest_hex"] = sha256(canonical_json_bytes_v1(
                {**universe, "source_versions": invalid_members},
            )).hexdigest()
            with pytest.raises(KnowledgeQueryFailure) as failure:
                await service.inspect_active_sources(scope, (source,), snapshot=_snapshot(observed))
            assert failure.value.reason is KnowledgeResultReason.INTEGRITY_FAILED
        assert len(visible_reads) == previous_reads
        other_version = "01940000-0000-7000-8000-000000000007"
        expanded = [*original_items, {"source_ref": snapshot_ref, "source_version_ref": other_version}]
        snapshot["source_items"] = expanded
        snapshot["source_version_universe_digest_hex"] = sha256(canonical_json_bytes_v1(
            {**universe, "source_versions": expanded},
        )).hexdigest()
        for only_selected, reads in ((False, (source_version, other_version)), (True, (source_version,))):
            projection = await service.inspect_active_sources(
                scope, (source,), snapshot=_snapshot(observed), selected_members_only=only_selected,
            )
            assert visible_reads[-1] == reads and projection == selected
        snapshot["source_version_universe_digest_hex"] = "0" * 64
        before_invalid = len(visible_reads)
        for only_selected in (False, True):
            with pytest.raises(KnowledgeQueryFailure) as failure:
                await service.inspect_active_sources(
                    scope, (source,), snapshot=_snapshot(observed), selected_members_only=only_selected,
                )
            assert failure.value.reason is KnowledgeResultReason.INTEGRITY_FAILED
        assert len(visible_reads) == before_invalid

    asyncio.run(run())


@pytest.mark.parametrize(("visible", "valid", "current", "available"), [
    pytest.param(("original", "supplement"), ("original", "supplement"), "supplement", True,
                 id="both-versions-usable"),
    pytest.param(("original", "supplement"), ("original",), "supplement", True,
                 id="current-expired-older-usable"),
    pytest.param(("original", "supplement"), ("supplement",), "supplement", True,
                 id="current-usable-older-expired"),
    pytest.param(("original", "pending"), ("supplement",), "pending", False, id="hidden-valid-version"),
    pytest.param(("original", "pending"), ("original",), "pending", True, id="hidden-invalid-current-pending"),
    pytest.param(("original",), ("original",), "supplement", True, id="hidden-current-older-usable"),
    pytest.param(("original", "supplement"), (), "supplement", False, id="visible-versions-invalid"),
])
def test_active_sources_keep_supplements_and_use_only_visible_member_rights(
    visible: tuple[str, ...], valid: tuple[str, ...], current: str, available: bool,
) -> None:
    """补充版本共同收录；隐藏成员与尚未收录的当前版不能改变可见活动版本的可用性。"""
    space = "01940000-0000-7000-8000-000000000001"
    knowledge_version = "01940000-0000-7000-8000-000000000002"
    source = "01940000-0000-7000-8000-000000000003"
    version_a = "01940000-0000-7000-8000-000000000004"
    version_b = "01940000-0000-7000-8000-000000000005"
    snapshot_ref = "01940000-0000-7000-8000-000000000006"
    pending_version = "01940000-0000-7000-8000-000000000007"
    version_refs = {"original": version_a, "supplement": version_b, "pending": pending_version}
    observed = datetime(2026, 11, 3, tzinfo=UTC)
    scope = KnowledgeScopeV1(
        KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "organization", use_context="general_assistance"
    )
    items = [{"source_ref": source, "source_version_ref": version}
             for version in (version_a, version_b)]
    universe = {"schema_version": 1, "space_ref": space, "knowledge_version_ref": knowledge_version,
                "source_versions": items}
    snapshot = {"source_items": items,
                "source_version_universe_digest_hex": sha256(canonical_json_bytes_v1(universe)).hexdigest()}

    class Session:
        async def source_inventory(self, received: KnowledgeScopeV1, refs: tuple[str, ...]) -> SpaceSourceInventoryV1:
            assert received == scope and refs == (source,)
            preflight = QueryPreflightV1(space, 1, knowledge_version, snapshot_ref, snapshot_ref,
                                         "collection", observed, (QueryCatalogRecordV1(
                                             "freshness_snapshot", snapshot_ref,
                                             canonical_json_bytes_v1(snapshot)),))
            return SpaceSourceInventoryV1(space, observed, preflight, (
                SourceDirectorySummaryV1(source, "补充资料.docx", version_refs[current], "readable",
                                         "pending_confirmation" if current == "pending" else "confirmed"),
            ))

        async def visible_source_versions(
            self, refs: tuple[str, ...], access: CurrentUserAccessSnapshotV1,
        ) -> tuple[VisibleSourceVersionV1, ...]:
            assert access == _snapshot(observed)
            assert set(refs) == {version_a, version_b, version_refs[current]}
            return tuple(
                VisibleSourceVersionV1(source, ref, "pending_confirmation" if name == "pending" else "confirmed",
                                       name in valid)
                for name, ref in version_refs.items() if name in visible
            )

    class Catalog:
        @asynccontextmanager
        async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[Session]:
            yield Session()

    result = asyncio.run(_service(Catalog(), utc_now=lambda: observed).inspect_active_sources(
        scope, (source,), snapshot=_snapshot(observed),
    ))
    assert result.source_versions == tuple(
        VisibleSourceVersionV1(source, version_refs[name], "confirmed", name in valid)
        for name in visible if name != "pending"
    )
    if current not in visible:
        assert result.selected_sources == ()
        return
    assert len(result.selected_sources) == 1
    summary = result.selected_sources[0]
    assert summary.source_ref == source and summary.current_source_version_ref == version_refs[current]
    assert summary.active_rights_state == "confirmed"
    assert summary.active_rights_valid is available


@pytest.mark.parametrize("allowed", [True, False])
def test_selected_file_directory_is_available_before_first_activation(allowed: bool) -> None:
    """上传后尚无活动版本时，弹窗仍得到明确文件身份，不把查询预检放宽。"""
    space = "01940000-0000-7000-8000-000000000001"
    source = "01940000-0000-7000-8000-000000000003"
    version = "01940000-0000-7000-8000-000000000004"
    observed = datetime(2026, 11, 3, tzinfo=UTC)
    scope = KnowledgeScopeV1(
        KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "organization", use_context="general_assistance"
    )

    class Session:
        async def visible_source_versions(
            self, versions: tuple[str, ...], access: CurrentUserAccessSnapshotV1,
        ) -> tuple[VisibleSourceVersionV1, ...]:
            assert access == _snapshot(observed)
            return tuple(VisibleSourceVersionV1(source, ref, "confirmed", True) for ref in versions) if allowed else ()

        async def source_inventory(self, received: KnowledgeScopeV1, refs: tuple[str, ...]) -> SpaceSourceInventoryV1:
            assert received == scope and refs == (source,)
            return SpaceSourceInventoryV1(space, observed, None, (
                SourceDirectorySummaryV1(source, "待构建的文件.docx", version, "readable", "confirmed"),
            ))

    class Catalog:
        @asynccontextmanager
        async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[Session]:
            yield Session()

    service = _service(Catalog(), utc_now=lambda: observed)
    result = asyncio.run(service.inspect_active_sources(scope, (source,), snapshot=_snapshot(observed)))
    assert result.knowledge_version_ref is None and result.source_versions == ()
    assert [item.source_label for item in result.selected_sources] == (["待构建的文件.docx"] if allowed else [])
    assert all(item.active_rights_state is None and not item.active_rights_valid for item in result.selected_sources)


@pytest.mark.parametrize("boundary", ["visibility", "session_exit"])
@pytest.mark.parametrize("expired_clock", ["utc", "boottime"])
def test_active_sources_reject_expiry_before_delivery(boundary: str, expired_clock: str) -> None:
    """可见性读取或事务退出期间越过原期限，均不得交付文件身份。"""
    now = datetime(2026, 11, 3, tzinfo=UTC)
    snapshot = replace(_snapshot(now), expires_at=now + timedelta(seconds=1))
    utc_clock, boot_clock = [now], [0]
    calls: list[str] = []
    space = "01940000-0000-7000-8000-000000000001"
    source = "01940000-0000-7000-8000-000000000003"
    version = "01940000-0000-7000-8000-000000000004"
    scope = KnowledgeScopeV1(
        KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "organization", use_context="general_assistance"
    )

    def expire() -> None:
        if expired_clock == "utc":
            utc_clock[0] = snapshot.expires_at
        else:
            boot_clock[0] = 3_000_000_000

    class Session:
        async def source_inventory(self, received: KnowledgeScopeV1, refs: tuple[str, ...]) -> SpaceSourceInventoryV1:
            assert received == scope and refs == (source,)
            calls.append("inventory")
            return SpaceSourceInventoryV1(space, now, None, (
                SourceDirectorySummaryV1(source, "文件.docx", version, "readable", "confirmed"),
            ))

        async def visible_source_versions(
            self, versions: tuple[str, ...], access: CurrentUserAccessSnapshotV1,
        ) -> tuple[VisibleSourceVersionV1, ...]:
            assert versions == (version,) and access is snapshot
            calls.append("visibility")
            if boundary == "visibility":
                expire()
            return (VisibleSourceVersionV1(source, version, "confirmed", True),)

    class Catalog:
        @asynccontextmanager
        async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[Session]:
            assert deadline_boottime_ns == 3_000_000_000
            calls.append("open")
            try:
                yield Session()
            finally:
                calls.append("close")
                if boundary == "session_exit":
                    expire()

    service = _service(Catalog(), utc_now=lambda: utc_clock[0], boottime_ns=lambda: boot_clock[0])
    with pytest.raises(KnowledgeQueryFailure) as failure:
        asyncio.run(service.inspect_active_sources(scope, (source,), snapshot=snapshot))
    assert failure.value.reason is (
        KnowledgeResultReason.SNAPSHOT_UNAVAILABLE if expired_clock == "utc"
        else KnowledgeResultReason.DEADLINE_EXHAUSTED
    )
    assert calls == ["open", "inventory", "visibility", "close"]


@pytest.mark.parametrize("expired", [None, "boot_before", "utc_before", "boot_after", "utc_after", "catalog"])
def test_message_scope_uses_original_deadline_and_neutral_failure(expired: str | None) -> None:
    """选件解析按两时钟的原预算完成，事务关闭后越界也不得交付 scope。"""
    now = datetime(2026, 10, 4, tzinfo=UTC)
    deadline = KnowledgeCallerDeadlineV1(now + timedelta(seconds=1), 1_000_000_000)
    boot_clock = [1_000_000_000 if expired == "boot_before" else 0]
    utc_clock = [deadline.expires_at if expired == "utc_before" else now]
    calls = []
    scope = KnowledgeScopeV1(
        KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "organization", use_context="general_assistance"
    )

    class Session:
        async def selected_scope(self, space_ref: str, organization_context_ref: str,
                                 *, effective_scope_refs: tuple[str, ...] = ()) -> KnowledgeScopeV1:
            calls.append("selected_scope")
            assert space_ref == "01940000-0000-7000-8000-000000000001"
            assert organization_context_ref == "organization"
            if expired == "catalog":
                raise KnowledgeQueryFailure(KnowledgeResultReason.SPACE_UNCONFIGURED)
            return scope

    class Catalog:
        @asynccontextmanager
        async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[Session]:
            assert deadline_boottime_ns == deadline.deadline_boottime_ns
            calls.append("open")
            try:
                yield Session()
            finally:
                calls.append("close")
                if expired == "boot_after":
                    boot_clock[0] = deadline.deadline_boottime_ns
                elif expired == "utc_after":
                    utc_clock[0] = deadline.expires_at

    service = KnowledgeQueryServiceV1(
        # 故障注入替身：仅提供活动来源目录读取，在遍历期间推进真实截止。
        catalog=cast(QueryCatalogPort, Catalog()),
        index=Mock(),
        verification=Mock(),
        tokenizer=Mock(),
        content=Mock(),
        numeric=Mock(),
        boottime_ns=lambda: boot_clock[0],
        utc_now=lambda: utc_clock[0],
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    result = asyncio.run(
        service.resolve_message_scope(
            space_ref="01940000-0000-7000-8000-000000000001",
            organization_context_ref="organization",
            deadline=deadline,
        )
    )
    assert calls == ([] if expired in {"boot_before", "utc_before"} else ["open", "selected_scope", "close"])
    assert result.scope == (scope if expired is None else None)
    assert result.reason == (
        None
        if expired is None
        else KnowledgeResultReason.SPACE_UNCONFIGURED
        if expired == "catalog"
        else KnowledgeResultReason.DEADLINE_EXHAUSTED
    )


@pytest.mark.parametrize(
    ("rows", "failure"),
    [
        pytest.param([("organization_private", "organization", "general_assistance")], None, id="private"),
        pytest.param([("platform_public", None, "general_assistance")], None, id="public"),
        pytest.param([], KnowledgeResultReason.SPACE_UNCONFIGURED, id="missing"),
        pytest.param([("organization_private", "other_organization", "general_assistance")],
                     KnowledgeResultReason.INTEGRITY_FAILED, id="foreign-organization"),
        pytest.param([("organization_private", "organization", "other_context")], None, id="neutral-use"),
        pytest.param([("organization_private", "organization", "invalid/context")],
                     KnowledgeResultReason.INTEGRITY_FAILED, id="malformed-use"),
        pytest.param([("organization_private", "organization", "general_assistance")] * 2,
                     KnowledgeResultReason.INTEGRITY_FAILED, id="duplicate"),
    ],
)
def test_message_scope_driver_reads_exact_mapping_without_query_preflight(
    monkeypatch: pytest.MonkeyPatch, rows: list[tuple[str, str | None, str]], failure: KnowledgeResultReason | None,
) -> None:
    """驱动保留合法用途身份；格式、组织和唯一映射仍独立核验，产品支持范围由服务裁决。"""
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
    monkeypatch.setattr(time, "clock_gettime_ns", lambda _clock: 0, raising=False)

    class Cursor:
        def __init__(self) -> None:
            self.remaining = iter(rows)
            self.statements: list[tuple[str, Sequence[object] | None]] = []

        async def execute(self, statement: str, parameters: Sequence[object] | None = None) -> None:
            self.statements.append((statement, parameters))

        async def fetchone(self) -> object:
            return next(self.remaining, None)

    cursor = Cursor()
    driver = query_session.PostgresQuerySessionDriverV1(cursor, 1_000_000_000)
    if failure is None:
        result = asyncio.run(driver.selected_scope("01940000-0000-7000-8000-000000000001", "organization"))
        assert result.use_context == rows[0][2]
        assert result.organization_context_ref == rows[0][1]
    else:
        with pytest.raises(KnowledgeQueryFailure) as rejected:
            asyncio.run(driver.selected_scope("01940000-0000-7000-8000-000000000001", "organization"))
        assert rejected.value.reason is failure
    assert len(cursor.statements) == 2
    assert "resolve_message_knowledge_scope_v1" in cursor.statements[1][0]
    assert cursor.statements[1][1] == ("01940000-0000-7000-8000-000000000001", "organization", [])


def test_scope_driver_never_dispatches_select_after_configuration_uses_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """配置服务器 timeout 的等待也消耗原预算，不在返回后创建一次已经到期的 SELECT。"""
    clock = [0]
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
    monkeypatch.setattr(time, "clock_gettime_ns", lambda _clock: clock[0], raising=False)

    class Cursor:
        def __init__(self) -> None:
            self.statements: list[str] = []

        async def execute(self, statement: str, parameters: Sequence[object] | None = None) -> None:
            self.statements.append(statement)
            clock[0] = 1_000_000_000

        async def fetchone(self) -> object:
            raise AssertionError("已耗尽预算不能读取新查询")

    cursor = Cursor()
    driver = query_session.PostgresQuerySessionDriverV1(cursor, 1_000_000_000)
    with pytest.raises(KnowledgeQueryFailure) as failure:
        asyncio.run(driver.selected_scope("01940000-0000-7000-8000-000000000001", "organization"))
    assert failure.value.reason is KnowledgeResultReason.DEADLINE_EXHAUSTED
    assert len(cursor.statements) == 1 and "set_config" in cursor.statements[0]
