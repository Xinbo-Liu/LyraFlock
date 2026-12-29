"""全文 keyset、降级范围、冻结执行及当前报告权限的真实应用用例。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import NoReturn

import pytest

from agent_contracts.knowledge.analysis import (
    FrozenKnowledgeAnalysisAccessSnapshotV1,
    FrozenKnowledgeAnalysisMaterialV1,
    KnowledgeAnalysisFailure,
    KnowledgeAnalysisFailureCode,
)
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.documents import (
    DocumentSelection,
    DocumentSelectionReason,
    DocumentSourceChoice,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    KnowledgeReadUnavailable,
    canonical_json_bytes_v1,
)
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1, KnowledgeUsePolicyV1
from agent_contracts.knowledge.query_result import KnowledgeMissingActiveVersionV1, KnowledgeResultReason
from knowledge_base.adapters.postgres.analysis import _AnalysisSession
from knowledge_base.application.analysis.service import KnowledgeAnalysisServiceV1
from knowledge_base.application.query.relations import query_canonical_policy_v1
from knowledge_base.domain.analysis.documents import match_document_names
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryCatalogRecordV1
from knowledge_base.domain.query.source_freshness import build_freshness_projection_v1
from tests.unit.knowledge_base.agent_tools.reading_support import _TwoSourceReadingWorld
from tests.unit.knowledge_base.analysis._knowledge_reading_support import _AnalysisWorld, _append_supplement, _freeze
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import (
    _BODY,
    _NOW,
    _ref,
    _request,
    _row,
)


@pytest.mark.parametrize("mismatch", [None, "rights", "declaration", "product"])
def test_synthetic_use_runs_real_material_authorization_and_respects_product_policy(mismatch: str | None) -> None:
    """只有目录/I/O 使用替身；实际空间用途、权利声明和依据匹配由原分析算法裁决。"""
    world = _AnalysisWorld(nodes=1)
    row = world.materials[0]
    record = row.to_object()
    rights, declaration = record["rights"], record["declaration"]
    assert isinstance(rights, dict) and isinstance(declaration, dict)
    rights["permitted_use"] = ["another_use" if mismatch == "rights" else "synthetic_research"]
    declaration["permitted_use"] = "another_use" if mismatch == "declaration" else "synthetic_research"
    world.materials[0] = _row(row.record_kind, row.record_ref, record)
    request = _request()
    policy = (GENERAL_KNOWLEDGE_POLICY_V1 if mismatch == "product" else
              KnowledgeUsePolicyV1("synthetic_research", frozenset({"synthetic_research"})))
    service = KnowledgeAnalysisServiceV1(
        use_policy=policy, catalog=world, verification=world, content=world,
        boottime_ns=lambda: 1_000_000_000, utc_now=lambda: _NOW,
    )
    operation = service.freeze_analysis(
        scope=replace(request.knowledge_scope, use_context="synthetic_research"),
        snapshot=request.current_user_access_snapshot, source_refs=(_ref(100),),
        deadline_boottime_ns=20_000_000_000,
    )
    if mismatch is None:
        result = asyncio.run(operation)
        assert KnowledgeScopeV1.from_canonical_bytes(result.scope_json.encode()).use_context == "synthetic_research"
    else:
        with pytest.raises(KnowledgeAnalysisFailure) as rejected:
            asyncio.run(operation)
        assert rejected.value.code is (KnowledgeAnalysisFailureCode.INTEGRITY_FAILED if mismatch == "declaration"
                                       else KnowledgeAnalysisFailureCode.PERMISSION_DENIED)
        assert "body" not in world.calls


def test_missing_active_version_does_not_become_analysis_integrity_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """查询边界已确认活动版本缺失时，分析停止读取但不误报损坏或永久撤权。"""
    world = _AnalysisWorld(nodes=1)

    async def missing(*_: object, **__: object) -> NoReturn:
        raise KnowledgeQueryFailure(KnowledgeResultReason.ACTIVE_VERSION_MISSING,
            missing_active_version=KnowledgeMissingActiveVersionV1(_ref(1), 1))

    monkeypatch.setattr(world, "verify", missing)
    with pytest.raises(KnowledgeAnalysisFailure) as failure:
        asyncio.run(_freeze(world))
    assert failure.value.code is KnowledgeAnalysisFailureCode.UNAVAILABLE
    assert "body" not in world.calls


def test_postgres_directory_scope_is_cached_only_within_the_same_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """目录解析在一个事务内只复用同范围事实，跨范围调用失败且新 session 重新解析。"""

    async def scenario() -> None:
        class Cursor:
            """目录上下文单测不应触及游标；SQL 执行由真实 PG 集成用例覆盖。"""

            async def execute(self, *_: object, **__: object) -> object:
                raise AssertionError("scope identity mismatch must be rejected before issuing SQL")

            async def fetchone(self) -> object | None:
                raise AssertionError("scope identity mismatch must be rejected before reading SQL results")

        scope = _request().knowledge_scope
        other_scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
        calls: list[KnowledgeScopeV1] = []

        async def resolve(selected_scope: KnowledgeScopeV1) -> tuple[str | None, int, datetime]:
            calls.append(selected_scope)
            return _ref(1), 1, _NOW

        first = _AnalysisSession(Cursor(), 20_000_000_000)
        monkeypatch.setattr(first, "_resolve_scope", resolve)
        expected = (_ref(1), 1, _NOW)
        assert await first._directory_context(scope) == expected
        assert await first._directory_context(scope) == expected
        assert calls == [scope]
        with pytest.raises(KnowledgeAnalysisFailure) as caught:
            await first._directory_context(other_scope)
        assert caught.value.code is KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
        assert calls == [scope]

        second = _AnalysisSession(Cursor(), 20_000_000_000)
        monkeypatch.setattr(second, "_resolve_scope", resolve)
        assert await second._directory_context(scope) == expected
        assert calls == [scope, scope]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "name,reason",
    [
        ("Wind_HPC_部署手册.docx", DocumentSelectionReason.MATCHED),
        ("wind_hpc_部署手册", DocumentSelectionReason.MATCHED),
        ("Wind_HPC_", DocumentSelectionReason.MATCHED),
        ("HPC 服务部署手册", DocumentSelectionReason.MATCHED),
        ("不存在的文件.docx", DocumentSelectionReason.NOT_FOUND),
    ],
)
def test_document_name_resolution_freezes_the_complete_published_source(
    name: str,
    reason: DocumentSelectionReason,
) -> None:
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=3)
        request = _request()
        result = await world.analysis_service().resolve_documents(
            scope=request.knowledge_scope,
            snapshot=request.current_user_access_snapshot,
            names=(name,),
            source_refs=(),
            deadline_boottime_ns=20_000_000_000,
        )
        assert result.reason is reason
        assert "body" not in world.calls
        if result.authority is not None:
            assert result.authority.original_range_count == 3
            assert len(result.authority.materials) == 3

    asyncio.run(scenario())


def _append_document(world: _AnalysisWorld, *, document_ref: str, nodes: int) -> None:
    """同一真实来源版本加入另一完整文件，保留其独立原件、节点和范围身份。"""
    additional = _AnalysisWorld(nodes=nodes)
    for index, row in enumerate(additional.materials):
        value = row.to_object()
        material_ref = _ref(5000 + index)
        material, binding, document = value["material"], value["binding"], value["document"]
        assert isinstance(material, dict) and isinstance(binding, dict) and isinstance(document, dict)
        source_identity = document["source_identity"]
        assert isinstance(source_identity, dict)
        material["material_ref"] = material_ref
        material["canonical_document_ref"] = document_ref
        binding["material_ref"] = material_ref
        document["canonical_document_ref"] = document_ref
        source_identity["source_object_ref"] = _ref(901)
        world.materials.append(_row("analysis_material", material_ref, value))
        world.raw[material_ref] = additional.raw[row.record_ref]


def test_document_description_reads_only_current_directory_and_policies() -> None:
    """目录描述核对当前策略与完整材料身份，不枚举原文范围或形成正文读取权。"""

    async def scenario() -> None:
        world = _AnalysisWorld(nodes=23)
        request = _request()
        choices = await world.analysis_service().describe_documents(
            scope=request.knowledge_scope,
            snapshot=request.current_user_access_snapshot,
            source_refs=(_ref(100),),
            deadline_boottime_ns=20_000_000_000,
        )
        assert len(choices) == 1 and choices[0].published
        assert choices[0].original_filenames == ("Wind_HPC_部署手册.docx",)
        assert "material-page" not in world.calls and "body" not in world.calls
        assert world.metadata_depth == 0
        denied = _AnalysisWorld(nodes=2)
        for index, row in enumerate(denied.materials):
            value = row.to_object()
            policy = value["policy"]
            assert isinstance(policy, dict)
            policy["deny_user_account_refs"] = policy["allow_user_account_refs"]
            canonical = query_canonical_policy_v1(policy, space_ref=_ref(1))
            canonical.pop("canonical_digest")
            policy["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
            denied.materials[index] = _row(row.record_kind, row.record_ref, value)
        assert (
            await denied.analysis_service().describe_documents(
                scope=request.knowledge_scope,
                snapshot=request.current_user_access_snapshot,
                source_refs=(_ref(100),),
                deadline_boottime_ns=20_000_000_000,
            )
            == ()
        )
        assert "material-page" not in denied.calls and "body" not in denied.calls

    asyncio.run(scenario())


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("name,found", [
    (" Wind_HPC_部署手册.DOCX ", True),
    ("wind_hpc_部署手册", True),
    ("不存在的文件.docx", False),
    ("外部资料.docx", False),
])
def test_catalog_name_narrows_the_selected_sources_without_reading_content(
    monkeypatch: pytest.MonkeyPatch, selected: bool, name: str, found: bool,
) -> None:
    """已有选件仍按文件名称定位；选择之外的同名目录不进入返回范围，也不读取正文。"""
    async def scenario() -> None:
        world = _TwoSourceReadingWorld()
        original = await world.document_candidates()
        first_file = tuple(item for item in original if item.source_ref == _ref(100))
        assert len(first_file) == 1 and first_file[0].original_filename == "Wind_HPC_部署手册.docx"
        outside = DocumentSourceChoice(
            _ref(110), _ref(111), "其他来源", "外部资料.docx", published=True,
            canonical_document_refs=(_ref(113),), original_filenames=("外部资料.docx",),
        )
        material_refs_by_version: dict[str, tuple[str, ...]] = {}
        for row in world.materials:
            material = row.to_object()["material"]
            assert isinstance(material, dict)
            version_ref = material["source_version_ref"]
            assert isinstance(version_ref, str)
            material_refs_by_version.setdefault(version_ref, ())
            material_refs_by_version[version_ref] += (row.record_ref,)
        observed_sources: list[tuple[str, ...]] = []

        async def candidates(*, name: str | None, source_refs: tuple[str, ...],
                             **_: object) -> tuple[DocumentSourceChoice, ...]:
            """目录按实际传入的来源上界和名称返回候选，不能替应用补上被丢弃的选择。"""
            observed_sources.append(source_refs)
            available = original + (outside,)
            scoped = tuple(item for item in available if not source_refs or item.source_ref in source_refs)
            return scoped if name is None or not name else match_document_names(name, scoped)

        monkeypatch.setattr(world, "document_candidates", candidates)
        request = _request()
        sources = (_ref(100),) if selected else ()
        result = await world.analysis_service().list_documents(
            scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
            source_refs=sources, deadline_boottime_ns=20_000_000_000, name=name,
        )
        expected_choices = first_file if found else ((outside,) if not selected and name == "外部资料.docx" else ())
        expected = tuple(
            replace(
                item,
                material_refs=tuple(sorted(material_refs_by_version[item.source_version_ref])),
                access_revision=1,
                knowledge_version_ref=_ref(2),
            )
            for item in expected_choices
        )
        assert result == expected
        assert observed_sources == [sources]
        assert "material-page" not in world.calls and "body" not in world.calls
        assert world.metadata_depth == 0

    asyncio.run(scenario())


def test_catalog_rejects_a_directory_result_outside_selected_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """名称筛选后的仓储响应仍核对原来源上界，不能把目录错误作为新选择采用。"""
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1)
        outside = DocumentSourceChoice(_ref(200), _ref(201), "外部资料", "外部资料.docx", published=True)

        async def candidates(**_: object) -> tuple[DocumentSourceChoice, ...]:
            return (outside,)

        monkeypatch.setattr(world, "document_candidates", candidates)
        request = _request()
        with pytest.raises(KnowledgeAnalysisFailure) as caught:
            await world.analysis_service().list_documents(
                scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
                source_refs=(_ref(100),), deadline_boottime_ns=20_000_000_000, name="外部资料.docx",
            )
        assert caught.value.code is KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
        assert "material-page" not in world.calls and "body" not in world.calls

    asyncio.run(scenario())


def test_named_catalog_and_original_document_recheck_use_only_target_file_acl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同来源另一文件拒权不能遮蔽具名目录或原文件重核；整来源展示仍核全部文件。"""
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1)
        target = _ref(900)
        _append_document(world, document_ref=target, nodes=1)
        row = world.materials[0]
        value = row.to_object()
        policy, binding = value["policy"], value["binding"]
        assert isinstance(policy, dict) and isinstance(binding, dict)
        policy["allow_user_account_refs"] = [{"identity_source": "workbench", "ref": "other-user"}]
        policy["acl_policy_ref"] = _ref(999)
        binding["acl_policy_ref"] = _ref(999)
        canonical = query_canonical_policy_v1(policy, space_ref=_ref(1))
        canonical.pop("canonical_digest")
        policy["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
        world.materials[0] = _row("analysis_material", row.record_ref, value)

        async def candidates(*, name: str | None, **_: object) -> tuple[DocumentSourceChoice, ...]:
            refs = (target,) if name else (_ref(103), target)
            filenames = ("目标文件.docx",) if name else ("拒权文件.docx", "目标文件.docx")
            return (DocumentSourceChoice(_ref(100), _ref(101), "复合来源", "目标文件.docx", published=True,
                                         canonical_document_refs=refs, original_filenames=filenames),)

        monkeypatch.setattr(world, "document_candidates", candidates)
        request = _request()
        service = world.analysis_service()
        named = await service.list_documents(
            scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
            source_refs=(_ref(100),), deadline_boottime_ns=20_000_000_000, name="目标文件.docx",
        )
        assert len(named) == 1 and named[0].canonical_document_refs == (target,)
        rechecked = await service.describe_documents(
            scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
            source_refs=(_ref(100),), deadline_boottime_ns=20_000_000_000, canonical_document_refs=(target,),
        )
        assert len(rechecked) == 1 and rechecked[0].canonical_document_refs == (target,)
        assert await service.describe_documents(
            scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
            source_refs=(_ref(100),), deadline_boottime_ns=20_000_000_000,
        ) == ()
        with pytest.raises(KnowledgeAnalysisFailure) as caught:
            await service.describe_documents(
                scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
                source_refs=(_ref(100),), deadline_boottime_ns=20_000_000_000,
                canonical_document_refs=(_ref(800),),
            )
        assert caught.value.code is KnowledgeAnalysisFailureCode.UNAVAILABLE
        assert "material-page" not in world.calls and "body" not in world.calls

    asyncio.run(scenario())


@pytest.mark.parametrize("deny_exact", (True, False))
def test_document_match_priority_uses_current_acl_before_choosing_a_tier(
    monkeypatch: pytest.MonkeyPatch, deny_exact: bool,
) -> None:
    """同来源拒权的精确文件不能遮蔽可读前缀；精确文件可读时仍优先采用它。"""
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1)
        _append_document(world, document_ref=_ref(900), nodes=1)
        if deny_exact:
            row = world.materials[0]
            value = row.to_object()
            policy, binding = value["policy"], value["binding"]
            assert isinstance(policy, dict) and isinstance(binding, dict)
            policy["allow_user_account_refs"] = [{"identity_source": "workbench", "ref": "other-user"}]
            policy["acl_policy_ref"] = _ref(999)
            binding["acl_policy_ref"] = _ref(999)
            canonical = query_canonical_policy_v1(policy, space_ref=_ref(1))
            canonical.pop("canonical_digest")
            policy["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
            world.materials[0] = _row("analysis_material", row.record_ref, value)
        choices = tuple(
            DocumentSourceChoice(
                _ref(100), _ref(101), "复合来源", filename, published=True,
                canonical_document_refs=(reference,), original_filenames=(filename,),
            )
            for reference, filename in ((_ref(103), "预算.docx"), (_ref(900), "预算说明.docx"))
        )

        async def candidates(**_: object) -> tuple[DocumentSourceChoice, ...]:
            """与生产 SQL 一致保留有界匹配层；本用例不伪造应用授权或冻结结果。"""
            return choices

        monkeypatch.setattr(world, "document_candidates", candidates)
        request = _request()
        service = world.analysis_service()
        expected = (_ref(900),) if deny_exact else (_ref(103),)
        catalog = await service.list_documents(
            scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
            source_refs=(_ref(100),), name="预算", deadline_boottime_ns=20_000_000_000,
        )
        assert len(catalog) == 1 and catalog[0].canonical_document_refs == expected
        assert "material-page" not in world.calls and "body" not in world.calls
        result = await service.resolve_documents(
            scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
            source_refs=(_ref(100),), names=("预算",), deadline_boottime_ns=20_000_000_000,
        )
        assert result.reason is DocumentSelectionReason.MATCHED
        assert result.authority is not None
        assert {item.canonical_document_ref for item in result.authority.materials} == set(expected)
        assert "body" not in world.calls

    asyncio.run(scenario())


def test_truncated_document_candidates_report_scope_too_broad_before_acl_or_freeze(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """51 条是仓储范围截断事实；不能用不完整候选断言无答案或数据损坏。"""
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1)
        original = (await world.document_candidates())[0]

        async def candidates(**_: object) -> tuple[DocumentSourceChoice, ...]:
            return tuple(replace(original, source_ref=_ref(10000 + index)) for index in range(51))

        monkeypatch.setattr(world, "document_candidates", candidates)
        request = _request()
        service = world.analysis_service()
        with pytest.raises(KnowledgeAnalysisFailure) as caught:
            await service.list_documents(
                scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
                source_refs=(), name="Wind", deadline_boottime_ns=20_000_000_000,
            )
        assert caught.value.code is KnowledgeAnalysisFailureCode.TOO_BROAD
        result = await service.resolve_documents(
            scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
            source_refs=(), names=("Wind",), deadline_boottime_ns=20_000_000_000,
        )
        assert result.reason is DocumentSelectionReason.TOO_BROAD
        assert result.authority is None
        assert "material-page" not in world.calls and "body" not in world.calls

    asyncio.run(scenario())


@pytest.mark.parametrize("switch_at", ("local_freeze", "final_merge"))
def test_document_selection_rejects_knowledge_version_change_during_freezing(
    monkeypatch: pytest.MonkeyPatch, switch_at: str,
) -> None:
    """同一组完整材料切换知识版本时，目录选择与冻结结果必须保持同一版本身份。"""
    async def scenario() -> None:
        world = _TwoSourceReadingWorld()
        new_version = _ref(700)
        freshness = build_freshness_projection_v1(
            space_ref=_ref(1), knowledge_version_ref=new_version, access_revision=1,
            evaluated_at="2026-09-07T00:00:00.000000Z", sources=world.sources, lineages=[], snapshot_ref=_ref(704))
        freshness["knowledge_version_ref"] = new_version
        new_header = deepcopy(world.header_value)
        manifest = new_header["manifest"]
        assert isinstance(manifest, dict)
        manifest.update(knowledge_version_ref=new_version, attempt_ref=_ref(703), retrieval_manifest_ref=_ref(706))
        new_header.update(
            manifest_digest="sha256:" + sha256(canonical_json_bytes_v1(manifest)).hexdigest(),
            attempt_ref=_ref(703), version={"space_ref": _ref(1), "knowledge_version_ref": new_version},
            freshness=freshness | {
                key: "sha256:" + str(freshness[key + "_hex"])
                for key in ("source_version_universe_digest", "supersession_digest", "freshness_policy_digest")
            },
            freshness_digest="sha256:" + str(freshness["snapshot_digest_hex"]),
        )
        calls = 0
        switch_on_call = 2 if switch_at == "local_freeze" else 3

        async def header(*, source_refs: tuple[str, ...], **_: object) -> QueryCatalogRecordV1:
            """每次短事务返回完整版本事实；来源、版本对与材料保持原身份。"""
            nonlocal calls
            calls += 1
            switched = calls >= switch_on_call
            selected = deepcopy(new_header if switched else world.header_value)
            selected["selected_source_versions"] = [
                {"source_ref": item["source_ref"], "source_version_ref": item["source_version_ref"]}
                for item in world.sources if item["source_ref"] in source_refs
            ]
            return _row("analysis_header", new_version if switched else _ref(2), selected)

        monkeypatch.setattr(world, "header", header)
        request = _request()
        selected = await world.analysis_service().resolve_documents(
            scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
            names=("Wind_HPC_部署手册.docx", "项目方案"), source_refs=(_ref(100), _ref(110)),
            deadline_boottime_ns=20_000_000_000)
        assert world.metadata_depth == 0 and world.guard_depth == 0
        assert "body" not in world.calls
        assert selected.reason is DocumentSelectionReason.VERSION_CHANGED, (
            selected.reason, calls, tuple(item.knowledge_version_ref for item in selected.choices),
            None if selected.authority is None else selected.authority.knowledge_version_ref,
        )
        assert selected.authority is None
        assert calls == switch_on_call

    asyncio.run(scenario())


def test_each_document_resolution_freezes_the_current_catalog_again() -> None:
    """上一动作的冻结值不能替代新动作目录读取，新数据库观测应形成新的授权时点。"""

    async def scenario() -> None:
        world = _AnalysisWorld(nodes=2)
        request = _request()
        service = world.analysis_service()
        first = await service.resolve_documents(
            scope=request.knowledge_scope,
            snapshot=request.current_user_access_snapshot,
            names=(),
            source_refs=(_ref(100),),
            deadline_boottime_ns=20_000_000_000,
        )
        assert first.authority is not None
        world.calls.clear()
        world.observed = _NOW + timedelta(seconds=1)
        world.header_value["observed_at"] = world.observed.isoformat()
        second = await service.resolve_documents(
            scope=request.knowledge_scope,
            snapshot=request.current_user_access_snapshot,
            names=(),
            source_refs=(_ref(100),),
            deadline_boottime_ns=20_000_000_000,
        )
        assert second.authority is not None and second.authority.authorized_at > first.authority.authorized_at
        assert "material-page" in world.calls and "body" not in world.calls

    asyncio.run(scenario())


def test_multiple_named_files_in_one_source_keep_the_union_of_complete_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同来源明确点名两份不同文件时保留两份完整文档，来源去重不能覆盖掉第一份选择。"""

    async def scenario() -> None:
        world = _AnalysisWorld(nodes=2)
        _append_document(world, document_ref=_ref(900), nodes=2)

        async def candidates(*, name: str | None, **_: object) -> tuple[DocumentSourceChoice, ...]:
            filename, document = ("第一份.docx", _ref(103)) if name == "第一份.docx" else ("第二份.docx", _ref(900))
            return (
                DocumentSourceChoice(
                    _ref(100),
                    _ref(101),
                    "复合来源",
                    filename,
                    published=True,
                    canonical_document_refs=(document,),
                    original_filenames=(filename,),
                ),
            )

        monkeypatch.setattr(world, "document_candidates", candidates)
        request = _request()
        result = await world.analysis_service().resolve_documents(
            scope=request.knowledge_scope,
            snapshot=request.current_user_access_snapshot,
            names=("第一份.docx", "第二份.docx"),
            source_refs=(_ref(100),),
            deadline_boottime_ns=20_000_000_000,
        )
        assert result.reason is DocumentSelectionReason.MATCHED and result.authority is not None
        assert len(result.choices) == 1
        assert result.choices[0].canonical_document_refs == (_ref(103), _ref(900))
        assert result.choices[0].original_filenames == tuple(sorted(("第一份.docx", "第二份.docx")))
        assert {item.canonical_document_ref for item in result.authority.materials} == {_ref(103), _ref(900)}
        assert len(result.authority.materials) == 4 and "body" not in world.calls

    asyncio.run(scenario())


@pytest.mark.parametrize("selection", ["whole_source", "named_versions", "same_filename"])
def test_supplement_versions_preserve_complete_documents_and_name_identity(selection: str) -> None:
    """整来源保留补充版本；不同明确文件可合读，同名跨版本必须先澄清。"""

    async def scenario() -> None:
        world = _AnalysisWorld(nodes=2)
        original_name = "Wind_HPC_部署手册.docx"
        supplement_name = original_name if selection == "same_filename" else "Wind_HPC_补充手册.docx"
        _append_supplement(world, filename=supplement_name)
        if selection == "whole_source":
            authority = await _freeze(world)
        else:
            request = _request()
            result = await world.analysis_service().resolve_documents(
                scope=request.knowledge_scope,
                snapshot=request.current_user_access_snapshot,
                names=(original_name,) if selection == "same_filename" else (original_name, supplement_name),
                source_refs=(_ref(100),),
                deadline_boottime_ns=20_000_000_000,
            )
            if selection == "same_filename":
                assert result.reason is DocumentSelectionReason.FILE_IDENTITY_AMBIGUOUS
                assert result.authority is None and not result.choices
                assert "body" not in world.calls and world.guard_depth == world.metadata_depth == 0
                return
            assert result.reason is DocumentSelectionReason.MATCHED and result.authority is not None
            assert tuple((choice.source_ref, choice.source_version_ref) for choice in result.choices) == (
                (_ref(100), _ref(101)), (_ref(100), _ref(111)),
            )
            authority = result.authority
        assert tuple(item.material_ref for item in authority.materials) == tuple(
            _ref(index) for index in (1000, 1001, 3000, 3001)
        )
        assert {(item.source_ref, item.source_version_ref, item.canonical_document_ref)
                for item in authority.materials} == {
            (_ref(100), _ref(101), _ref(103)), (_ref(100), _ref(111), _ref(113)),
        }
        assert tuple(item.original_ordinal for item in authority.materials) == (0, 1, 2, 3)
        assert authority.original_range_count == 4
        assert "body" not in world.calls and world.guard_depth == world.metadata_depth == 0

    asyncio.run(scenario())


def test_named_file_freezes_only_its_complete_document_after_other_file_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """来源包含多个文件时，命中文件的范围不混入同来源其他文件，也不借其 ACL 拒绝目标。"""

    async def scenario() -> None:
        world = _AnalysisWorld(nodes=23)
        target = _ref(900)
        _append_document(world, document_ref=target, nodes=2)
        for index, row in enumerate(world.materials[:23]):
            value = row.to_object()
            policy, binding = value["policy"], value["binding"]
            assert isinstance(policy, dict) and isinstance(binding, dict)
            policy["allow_user_account_refs"] = [{"identity_source": "workbench", "ref": "other-user"}]
            policy["acl_policy_ref"] = _ref(999)
            binding["acl_policy_ref"] = _ref(999)
            canonical = query_canonical_policy_v1(policy, space_ref=_ref(1))
            canonical.pop("canonical_digest")
            policy["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
            world.materials[index] = _row("analysis_material", row.record_ref, value)

        async def candidates(**_: object) -> tuple[DocumentSourceChoice, ...]:
            return (
                DocumentSourceChoice(
                    _ref(100),
                    _ref(101),
                    "复合来源",
                    "目标文件.docx",
                    published=True,
                    canonical_document_refs=(target,),
                    original_filenames=("目标文件.docx",),
                ),
            )

        monkeypatch.setattr(world, "document_candidates", candidates)
        request = _request()
        selected = await world.analysis_service().resolve_documents(
            scope=request.knowledge_scope,
            snapshot=request.current_user_access_snapshot,
            names=("目标文件.docx",),
            source_refs=(),
            deadline_boottime_ns=20_000_000_000,
        )
        assert selected.reason is DocumentSelectionReason.MATCHED
        assert selected.authority is not None
        assert {item.canonical_document_ref for item in selected.authority.materials} == {target}
        assert len(selected.authority.materials) == 2
        assert selected.authority.original_range_count == 2
        assert tuple(item.original_ordinal for item in selected.authority.materials) == (0, 1)
        freshness = world.header_value["freshness"]
        assert isinstance(freshness, dict)
        assert selected.authority.source_version_universe_digest == freshness["source_version_universe_digest"]
        assert "body" not in world.calls

    asyncio.run(scenario())


def test_same_source_same_filename_with_distinct_documents_requires_safe_clarification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1)

        async def candidates(**_: object) -> tuple[DocumentSourceChoice, ...]:
            return (
                DocumentSourceChoice(
                    _ref(100),
                    _ref(101),
                    "资料.docx",
                    "资料.docx",
                    published=True,
                    canonical_document_refs=(_ref(103), _ref(900)),
                    original_filenames=("资料.docx",),
                ),
            )

        monkeypatch.setattr(world, "document_candidates", candidates)
        request = _request()
        result = await world.analysis_service().resolve_documents(
            scope=request.knowledge_scope,
            snapshot=request.current_user_access_snapshot,
            names=("资料.docx",),
            source_refs=(_ref(100),),
            deadline_boottime_ns=20_000_000_000,
        )
        assert result.reason is DocumentSelectionReason.FILE_IDENTITY_AMBIGUOUS
        assert result.authority is None and not result.choices and "body" not in world.calls

    asyncio.run(scenario())


def test_document_selection_rejects_different_source_version_or_document_than_frozen_authority() -> None:
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1)
        authority = await _freeze(world)
        for version, document in ((_ref(999), _ref(103)), (_ref(101), _ref(900))):
            with pytest.raises(ValueError, match="冻结版本"):
                DocumentSelection(
                    DocumentSelectionReason.MATCHED,
                    (DocumentSourceChoice(_ref(100), version, "目标文件", canonical_document_refs=(document,)),),
                    authority,
                )

    asyncio.run(scenario())


def test_document_subset_must_cover_every_node_of_requested_canonical_document() -> None:
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=3)
        world.materials.pop(1)
        request = _request()
        with pytest.raises(KnowledgeAnalysisFailure) as failure:
            await world.analysis_service().freeze_analysis(
                scope=request.knowledge_scope,
                snapshot=request.current_user_access_snapshot,
                source_refs=(_ref(100),),
                canonical_document_refs=(_ref(103),),
                deadline_boottime_ns=20_000_000_000,
            )
        assert failure.value.code is KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
        assert "body" not in world.calls

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure,expected",
    [
        (KnowledgeAnalysisFailureCode.NOT_PUBLISHED, DocumentSelectionReason.NOT_PUBLISHED),
        (KnowledgeAnalysisFailureCode.UNAVAILABLE, None),
        (KnowledgeAnalysisFailureCode.INTEGRITY_FAILED, None),
    ],
)
def test_directory_does_not_disguise_service_failure_as_unpublished(
    failure: KnowledgeAnalysisFailureCode,
    expected: DocumentSelectionReason | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1)

        async def fail_header(**_: object) -> QueryCatalogRecordV1:
            raise KnowledgeAnalysisFailure(failure)

        monkeypatch.setattr(world, "header", fail_header)
        request = _request()
        call = world.analysis_service().resolve_documents(
            scope=request.knowledge_scope,
            snapshot=request.current_user_access_snapshot,
            names=("Wind_HPC_",),
            source_refs=(),
            deadline_boottime_ns=20_000_000_000,
        )
        if expected is None:
            with pytest.raises(KnowledgeAnalysisFailure) as rejected:
                await call
            assert rejected.value.code is failure
        else:
            selected = await call
            assert selected.reason is expected
            assert selected.choices[0].source_ref == _ref(100)
        assert "body" not in world.calls

    asyncio.run(scenario())


@pytest.mark.parametrize("platform_cross_organization", [False, True])
def test_full_material_keyset_and_original_body_identity(platform_cross_organization: bool) -> None:
    """全文冻结保留资料组织和原主体身份；平台跨组织读取仍受当前权限重核。"""
    async def scenario() -> None:
        world = _AnalysisWorld()
        service = world.analysis_service()
        request = _request()
        snapshot = request.current_user_access_snapshot
        if platform_cross_organization:
            snapshot = replace(snapshot, organization_context_ref="platform_home",
                               effective_scope_refs=("knowledge.platform.admin",))
        authority = await _freeze(world, snapshot)
        assert len(authority.materials) == 23
        assert authority.scope_json == request.knowledge_scope.canonical_bytes().decode()
        assert authority.actor.organization_context_ref == snapshot.organization_context_ref
        assert FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(authority.canonical_bytes()) == authority
        assert authority.materials[-1].stable_locator_ref == "document/项目资料 22/原文"
        assert world.calls.count("material-page") == 2
        assert "body" not in world.calls
        ranges = [
            item async for item in service.analysis_ranges(authority=authority, deadline_boottime_ns=20_000_000_000)
        ]
        assert len(ranges) == 23
        async with service.guard_analysis_report(
            authority=authority, snapshot=snapshot,
            material_refs=tuple(item.material_ref for item in authority.materials),
            deadline_boottime_ns=20_000_000_000,
        ):
            pass
        unit = await service.read_document_window(
            authority=authority,
            original_range=ranges[-1],
            character_start=0, character_limit=16000,
            deadline_boottime_ns=20_000_000_000,
        )
        assert unit.text == _BODY
        assert unit.original_range == ranges[-1]
        if platform_cross_organization:
            for scopes in ((), ("knowledge.organization.admin",)):
                with pytest.raises(KnowledgeContractError, match="analysis_authority_organization_invalid"):
                    replace(authority, actor=replace(authority.actor, effective_scope_refs=scopes))
                with pytest.raises(KnowledgeAnalysisFailure) as denied:
                    async with service.guard_analysis_report(
                        authority=authority, snapshot=replace(snapshot, effective_scope_refs=scopes),
                        material_refs=(authority.materials[0].material_ref,),
                        deadline_boottime_ns=20_000_000_000,
                    ):
                        pytest.fail("失去平台管理权限后不能继续跨组织读取原文")
                assert denied.value.code is KnowledgeAnalysisFailureCode.PERMISSION_DENIED

    asyncio.run(scenario())


@pytest.mark.parametrize("business_at", ["2024-01-01T00:00:00Z", "2028-01-01T00:00:00Z"])
@pytest.mark.parametrize("rights_expires_at", ["2027-01-01T00:00:00.000000Z", None])
def test_directory_freeze_and_full_read_preserve_business_date(business_at: str, rights_expires_at: str | None) -> None:
    """目录与全文保留同一业务日期，未来规划文件在当前获准时可解析并读取正文。"""
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1, business_at=business_at, rights_expires_at=rights_expires_at)
        service, request = world.analysis_service(), _request()
        choices = await service.describe_documents(
            scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
            source_refs=(_ref(100),), deadline_boottime_ns=20_000_000_000,
        )
        assert len(choices) == 1
        assert choices[0].version_label == "2026版"
        assert choices[0].business_effective_at == business_at
        assert choices[0].business_timezone == "UTC"
        authority = await _freeze(world)
        ranges = [item async for item in service.analysis_ranges(
            authority=authority, deadline_boottime_ns=20_000_000_000,
        )]
        unit = await service.read_document_window(
            authority=authority, original_range=ranges[0], character_start=0, character_limit=16000,
            deadline_boottime_ns=20_000_000_000,
        )
        assert unit.text == _BODY and unit.version_label == "2026版"
        assert authority.materials[0].business_time.business_effective_at == datetime.fromisoformat(business_at)
        assert authority.materials[0].business_time.business_timezone == "UTC"
        world.guard_status = "revoked"
        with pytest.raises(KnowledgeAnalysisFailure) as denied:
            await service.read_document_window(
                authority=authority, original_range=ranges[0], character_start=0, character_limit=16000,
                deadline_boottime_ns=20_000_000_000,
            )
        assert denied.value.code is KnowledgeAnalysisFailureCode.REVOKED

    asyncio.run(scenario())


@pytest.mark.parametrize("right", ["rights_effective_at", "rights_expires_at"])
def test_future_business_date_does_not_bypass_rights_window(right: str) -> None:
    """未来业务日期只描述资料；真实访问许可尚未开始或已经到期时仍拒读。"""
    world = _AnalysisWorld(nodes=1, business_at="2028-01-01T00:00:00Z")
    value = world.materials[0].to_object()
    version, declaration = value["version"], value["declaration"]
    assert isinstance(version, dict) and isinstance(declaration, dict)
    version[right] = (_NOW + timedelta(seconds=1) if right == "rights_effective_at" else _NOW).isoformat()
    if right == "rights_expires_at":
        declaration[right] = version[right]
    world.materials[0] = _row("analysis_material", world.materials[0].record_ref, value)
    with pytest.raises(KnowledgeAnalysisFailure) as caught:
        asyncio.run(_freeze(world))
    assert caught.value.code is KnowledgeAnalysisFailureCode.PERMISSION_DENIED
    assert "body" not in world.calls


@pytest.mark.parametrize("admin_scope", ["knowledge.organization.admin", "knowledge.platform.admin"])
def test_perpetual_source_keeps_administrator_and_member_deadlines_separate(admin_scope: str) -> None:
    """成员分享期限不能误作管理员的资料许可；当前管理员身份丢失后仍按成员规则拒绝。"""
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1, rights_expires_at=None)
        row = world.materials[0]
        value = row.to_object()
        policy = value["policy"]
        assert isinstance(policy, dict)
        policy["expires_at"] = (_NOW - timedelta(seconds=1)).isoformat()
        canonical = query_canonical_policy_v1(policy, space_ref=_ref(1))
        canonical.pop("canonical_digest")
        policy["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
        world.materials[0] = _row(row.record_kind, row.record_ref, value)
        snapshot = _request().current_user_access_snapshot
        with pytest.raises(KnowledgeAnalysisFailure) as member:
            await _freeze(world, snapshot)
        assert member.value.code is KnowledgeAnalysisFailureCode.PERMISSION_DENIED
        administrator = replace(snapshot, effective_scope_refs=(admin_scope,))
        authority = await _freeze(world, administrator)
        assert authority.license_expires_at is None
        changed_policy = {**policy, "expires_at": (_NOW + timedelta(seconds=2)).isoformat()}
        canonical = query_canonical_policy_v1(changed_policy, space_ref=_ref(1))
        canonical.pop("canonical_digest")
        changed_policy["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
        world.observed = _NOW + timedelta(seconds=3)
        world.policy_changes = [{
            "material_ref": authority.materials[0].material_ref, "access_revision": 2,
            "effective_at": (_NOW + timedelta(seconds=1)).isoformat(), "next_assignment_at": None,
            "policy": changed_policy,
        }]
        world.report_policy_override = changed_policy
        service = world.analysis_service()
        async with service.guard_analysis_report(
            authority=authority, snapshot=administrator, material_refs=(authority.materials[0].material_ref,),
            deadline_boottime_ns=20_000_000_000,
        ) as deadline:
            assert deadline.expires_at <= administrator.expires_at
        with pytest.raises(KnowledgeAnalysisFailure) as downgraded:
            async with service.guard_analysis_report(
                authority=authority, snapshot=snapshot, material_refs=(authority.materials[0].material_ref,),
                deadline_boottime_ns=20_000_000_000,
            ):
                pytest.fail("成员分享已过期")
        assert downgraded.value.code is KnowledgeAnalysisFailureCode.PERMISSION_DENIED

    asyncio.run(scenario())


def test_selected_source_with_only_degraded_material_still_has_full_range() -> None:
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1, degraded=True)
        authority = await _freeze(world)
        service = world.analysis_service()
        ranges = [
            item async for item in service.analysis_ranges(authority=authority, deadline_boottime_ns=20_000_000_000)
        ]
        assert len(ranges) == authority.original_range_count == 1
        assert ranges[0].material_ref == authority.materials[0].material_ref
        unit = await service.read_document_window(
            authority=authority,
            original_range=ranges[0],
            character_start=0, character_limit=16000,
            deadline_boottime_ns=20_000_000_000,
        )
        assert unit.text == world.raw[ranges[0].material_ref].decode() and world.calls.count("body") == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("invalid_locator", ["", "\ud800"])
def test_frozen_locator_rejects_missing_or_non_scalar_text(invalid_locator: str) -> None:
    """合法位置逐字保留，但空定位或孤立代理项不能进入冻结合同。"""

    async def scenario() -> None:
        authority = await _freeze(_AnalysisWorld(nodes=1))
        with pytest.raises(KnowledgeContractError):
            replace(authority.materials[0], stable_locator_ref=invalid_locator)

    asyncio.run(scenario())


@pytest.mark.parametrize("rights_expires_at", ["2027-01-01T00:00:00.000000Z", None])
def test_expired_login_does_not_revoke_execution_but_current_report_is_denied(rights_expires_at: str | None) -> None:
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1, rights_expires_at=rights_expires_at)
        authority = await _freeze(world)
        assert FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(authority.canonical_bytes()) == authority
        if rights_expires_at is None:
            assert authority.license_expires_at is None
        world.observed = _NOW + timedelta(minutes=2)
        service = world.analysis_service()
        async with service.guard_analysis_adoption(authority=authority, deadline_boottime_ns=20_000_000_000):
            pass
        with pytest.raises(KnowledgeAnalysisFailure) as caught:
            async with service.guard_analysis_report(
                authority=authority,
                snapshot=_request().current_user_access_snapshot,
                material_refs=(authority.materials[0].material_ref,),
                deadline_boottime_ns=20_000_000_000,
            ):
                pytest.fail("到期登录不能读取报告")
        assert caught.value.code is KnowledgeAnalysisFailureCode.PERMISSION_DENIED
        assert world.guard_status == "guarded"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "mode",
    (
        "complete",
        "deny_last",
        "revoked",
        "missing_last",
        "duplicate_last",
        "binding_revision",
        "deadline",
        "execution",
    ),
)
def test_complete_report_scope_uses_one_bounded_postgres_guard_and_rejects_partial_authority(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """完整授权只核一次，47项权限仍分页受锁保护；末页失败不得发布前页权限。"""
    import knowledge_base.adapters.postgres.analysis as postgres
    import knowledge_base.adapters.postgres.read_scope as read_scope
    from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
    from knowledge_base.domain.execution.service_endpoints import (
        KnowledgeServiceEndpointProfileV1,
        KnowledgeServiceEndpointsV1,
    )

    async def scenario() -> None:
        world = _AnalysisWorld(nodes=47)
        authority = await _freeze(world)
        refs = tuple(item.material_ref for item in authority.materials)
        snapshot = _request().current_user_access_snapshot
        clock = [0]
        guard_pages: list[tuple[str, ...] | None] = []
        policy_pages: list[tuple[str, ...]] = []
        server_timeouts: list[int] = []
        events: list[str] = []
        active = [0]
        endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
        materials = {row.record_ref: row.to_object() for row in world.materials}

        class Cursor:
            """模拟持锁事务中的完整校验与安全视图分页，记录每次剩余期限。"""

            rows: list[tuple[object, ...]] = []

            async def execute(self, query: str, params: Sequence[object] | None = None) -> object:
                assert active[0] == 1
                if "statement_timeout" in query:
                    assert params is not None and isinstance(params[0], str)
                    server_timeouts.append(int(params[0]))
                if "clock_timestamp()" in query:
                    self.rows = [({"observed_at": (_NOW + timedelta(microseconds=clock[0] // 1000)).isoformat()},)]
                    return None
                if "guard_analysis_authority_v1" in query:
                    assert params is not None and len(params) == 15
                    assert params[13] == list(refs) and params[14] is None
                    guard_pages.append(None)
                    clock[0] += 250_000_000
                    self.rows = [({
                        "status": "revoked" if mode == "revoked" else "guarded",
                        "observed_at": (_NOW + timedelta(milliseconds=250)).isoformat(),
                        "access_revision": 1,
                        "policy_changes": [],
                        "report_policies": None,
                    },)]
                    return None
                if "analysis_report_policy" not in query:
                    return None
                assert params is not None and len(params) == 1 and isinstance(params[0], list)
                page = tuple(str(ref) for ref in params[0])
                assert 1 <= len(page) <= 20
                policy_pages.append(page)
                self.rows = []
                for ref in page:
                    material = materials[ref]
                    policy, binding = material["policy"], material["binding"]
                    assert isinstance(policy, dict) and isinstance(binding, dict)
                    if mode == "deny_last" and ref == refs[-1]:
                        policy = deepcopy(policy)
                        policy["deny_user_account_refs"] = policy["allow_user_account_refs"]
                        canonical = query_canonical_policy_v1(policy, space_ref=authority.space_ref)
                        canonical.pop("canonical_digest")
                        policy["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
                    if mode == "binding_revision" and ref == refs[-1]:
                        binding = binding | {"effective_access_revision": 2}
                    self.rows.append(("analysis_report_policy", ref,
                                      {"material_ref": ref, "binding": binding, "policy": policy}))
                if len(policy_pages) == 3:
                    if mode == "missing_last":
                        self.rows.pop()
                    if mode == "duplicate_last":
                        self.rows[-1] = self.rows[0]
                clock[0] += 250_000_000
                if mode == "deadline" and len(policy_pages) == 2:
                    clock[0] = 3_000_000_000
                return None

            async def fetchone(self) -> object:
                return self.rows.pop(0) if self.rows else None

        cursor = Cursor()

        class Connection:
            """同一事务与游标一直保持到调用方唯一读取完成，失败时也按原顺序关闭。"""

            @asynccontextmanager
            async def transaction(self) -> AsyncIterator[None]:
                events.append("transaction_open")
                active[0] += 1
                try:
                    yield
                finally:
                    active[0] -= 1
                    events.append("transaction_closed")

            @asynccontextmanager
            async def cursor(self) -> AsyncIterator[Cursor]:
                yield cursor

        @asynccontextmanager
        async def open_connection(
            profile: PostgresCredentialProfileV1,
            *,
            endpoints: KnowledgeServiceEndpointsV1,
        ) -> AsyncIterator[Connection]:
            assert profile is PostgresCredentialProfileV1.QUERY_READER
            events.append("connection_open")
            try:
                yield Connection()
            finally:
                events.append("connection_closed")

        monkeypatch.setattr(read_scope, "open_postgres_async_transaction_connection", open_connection)
        monkeypatch.setattr(read_scope, "postgres_async_connection_idle_v1", lambda _connection: active[0] == 0)
        monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
        monkeypatch.setattr(time, "clock_gettime_ns", lambda _kind: clock[0], raising=False)
        service = KnowledgeAnalysisServiceV1(
            catalog=postgres.PostgresKnowledgeAnalysisCatalogV1(endpoints=endpoints),
            verification=world,
            content=world,
            boottime_ns=lambda: clock[0],
            utc_now=lambda: _NOW,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        guard = (
            service.guard_analysis_adoption(authority=authority, deadline_boottime_ns=20_000_000_000)
            if mode == "execution"
            else service.guard_analysis_report(
                authority=authority,
                snapshot=snapshot,
                material_refs=refs,
                deadline_boottime_ns=20_000_000_000,
            )
        )
        if mode in {"complete", "execution"}:
            async with guard as deadline:
                assert active[0] == 1
                assert deadline.deadline_boottime_ns == 3_000_000_000
                events.append("postgres_read")
        else:
            with pytest.raises(KnowledgeAnalysisFailure) as caught:
                async with guard:
                    pytest.fail("完整末页授权未成立时不得进入 PostgreSQL 读取")
            expected = (
                KnowledgeAnalysisFailureCode.PERMISSION_DENIED
                if mode == "deny_last"
                else KnowledgeAnalysisFailureCode.REVOKED
                if mode == "revoked"
                else KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED
                if mode == "deadline"
                else KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
            )
            assert caught.value.code is expected
        assert guard_pages == [None]
        assert policy_pages == (
            []
            if mode in {"execution", "revoked"}
            else [refs[:20], refs[20:40]]
            if mode == "deadline"
            else [refs[:20], refs[20:40], refs[40:]]
        )
        expected_calls = 1 if mode in {"execution", "revoked"} else 3 if mode == "deadline" else (
            4 if mode in {"missing_last", "duplicate_last"} else 5
        )
        assert server_timeouts == [3000 - 250 * index for index in range(expected_calls)]
        assert events == [
            "connection_open",
            "transaction_open",
            *(["postgres_read"] if mode in {"complete", "execution"} else []),
            "transaction_closed",
            "connection_closed",
        ]
        assert active[0] == 0

    asyncio.run(scenario())


def test_deny_then_restore_at_same_time_does_not_restore_frozen_authority() -> None:
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1)
        authority = await _freeze(world)
        original = world.materials[0].to_object()["policy"]
        assert isinstance(original, dict)
        denied = deepcopy(original)
        denied["deny_user_account_refs"] = denied["allow_user_account_refs"]
        canonical = query_canonical_policy_v1(denied, space_ref=authority.space_ref)
        canonical.pop("canonical_digest")
        denied["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
        world.observed = _NOW + timedelta(seconds=1)
        for revision, policy in ((2, denied), (3, original)):
            world.policy_changes.append(
                {
                    "material_ref": authority.materials[0].material_ref,
                    "access_revision": revision,
                    "effective_at": world.observed.isoformat(),
                    "next_assignment_at": world.observed.isoformat(),
                    "policy": policy,
                }
            )
        with pytest.raises(KnowledgeAnalysisFailure) as caught:
            async with world.analysis_service().guard_analysis_adoption(
                authority=authority,
                deadline_boottime_ns=20_000_000_000,
            ):
                pytest.fail("明确撤权不得通过采用保护")
        assert caught.value.code is KnowledgeAnalysisFailureCode.REVOKED

    asyncio.run(scenario())


def test_twenty_unit_window_has_two_guards_and_one_metadata_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """窗口的鉴权和元数据往返不随单元数重复；身份在读前与交付前分别取得。"""
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=20)
        authority = await _freeze(world)
        service = world.analysis_service()
        ranges = tuple([item async for item in service.analysis_ranges(
            authority=authority, deadline_boottime_ns=20_000_000_000,
        )])
        guards: list[tuple[str, ...] | None] = []
        pages: list[tuple[str, ...]] = []
        identities: list[int] = []
        original_guard, original_page = world.adoption_guard, world.report_materials

        @asynccontextmanager
        async def guard(**kwargs: object) -> AsyncIterator[tuple[QueryCatalogRecordV1, ...]]:
            """记录实际保护范围，仍由原权限夹具完成核验。"""
            refs = kwargs.get("report_material_refs")
            assert isinstance(refs, tuple)
            guards.append(refs)
            async with original_guard(report_material_refs=refs) as records:
                yield records

        async def page(*, material_refs: tuple[str, ...], **kwargs: object) -> tuple[QueryCatalogRecordV1, ...]:
            """记录元数据页大小并保留原数据返回。"""
            pages.append(material_refs)
            return await original_page(material_refs=material_refs, **kwargs)

        async def identity() -> CurrentUserAccessSnapshotV1:
            """记录正文读取前后分别获取身份的时点。"""
            identities.append(len(world.calls))
            return _request().current_user_access_snapshot

        monkeypatch.setattr(world, "adoption_guard", guard)
        monkeypatch.setattr(world, "report_materials", page)
        windows = await service.read_document_windows(
            authority=authority, original_ranges=ranges, character_start=0, character_limit=16000,
            deadline_boottime_ns=20_000_000_000, current_access=identity,
        )
        refs = tuple(item.material_ref for item in authority.materials)
        assert len(windows) == 20 and guards == [refs, refs] and pages == [refs]
        assert len(identities) == 2 and identities[1] - identities[0] == 20
        assert world.guard_depth == world.metadata_depth == 0

    asyncio.run(scenario())


def test_unit_identity_change_is_rejected_before_body_io() -> None:
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1)
        authority = await _freeze(world)
        service = world.analysis_service()
        ranges = [
            item async for item in service.analysis_ranges(authority=authority, deadline_boottime_ns=20_000_000_000)
        ]
        with pytest.raises(KnowledgeAnalysisFailure) as caught:
            await service.read_document_window(
                authority=authority,
                original_range=replace(ranges[0], content_digest="sha256:" + "f" * 64),
                character_start=0, character_limit=16000,
                deadline_boottime_ns=20_000_000_000,
            )
        assert caught.value.code is KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
        assert "body" not in world.calls

    asyncio.run(scenario())


def _changed_policy(original: object, **changes: object) -> dict[str, object]:
    """自测使用原 ACL 规范算法签明实际变化，不能复用旧摘要冒充合法政策。"""
    assert isinstance(original, dict)
    policy: dict[str, object] = deepcopy(original) | changes
    canonical = query_canonical_policy_v1(policy, space_ref=_ref(1))
    canonical.pop("canonical_digest")
    policy["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
    return policy


def test_report_current_actor_is_checked_under_the_same_space_guard() -> None:
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1)
        original_snapshot = replace(_request().current_user_access_snapshot, department_refs=("department_A",))
        authority = await _freeze(world, original_snapshot)
        current = replace(original_snapshot, department_refs=("department_B",))
        policy = _changed_policy(
            world.materials[0].to_object()["policy"],
            acl_policy_ref=_ref(60),
            policy_version=2,
            allow_user_account_refs=[],
            allow_department_refs=[{"identity_source": "workbench", "ref": "department_A"}],
        )
        world.observed = _NOW + timedelta(seconds=1)
        world.policy_changes = [
            {
                "material_ref": authority.materials[0].material_ref,
                "access_revision": 2,
                "effective_at": world.observed.isoformat(),
                "next_assignment_at": None,
                "policy": policy,
            }
        ]
        world.report_policy_override = policy
        service = world.analysis_service()
        async with service.guard_analysis_adoption(authority=authority, deadline_boottime_ns=20_000_000_000):
            pass
        with pytest.raises(KnowledgeAnalysisFailure) as caught:
            async with service.guard_analysis_report(
                authority=authority,
                snapshot=current,
                material_refs=(authority.materials[0].material_ref,),
                deadline_boottime_ns=20_000_000_000,
            ):
                pytest.fail("当前已失权主体不能读取报告")
        assert caught.value.code is KnowledgeAnalysisFailureCode.PERMISSION_DENIED

    asyncio.run(scenario())


def test_report_identical_policies_are_checked_once_per_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """多材料共用策略只在本次保护内去重；再次读取必须重核，末项不同策略仍独立裁决。"""
    from unittest.mock import Mock

    import knowledge_base.application.analysis.service as analysis_module

    async def scenario() -> None:
        world = _AnalysisWorld(nodes=23)
        authority = await _freeze(world)
        from knowledge_base.application.query.authorization import knowledge_policy_allows_actor_v1
        check = Mock(wraps=knowledge_policy_allows_actor_v1)
        monkeypatch.setattr(analysis_module, "knowledge_policy_allows_actor_v1", check)
        service = world.analysis_service()
        for expected in (1, 2):
            async with service.guard_analysis_report(
                authority=authority,
                snapshot=_request().current_user_access_snapshot,
                material_refs=tuple(item.material_ref for item in authority.materials),
                deadline_boottime_ns=20_000_000_000,
            ):
                assert check.call_count == expected

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ("scope_json", "material_metadata_json", "canonical_document_source_identity_json"))
def test_frozen_authority_rejects_noncanonical_nested_json(field: str) -> None:
    """外层规范编码不能掩盖内层非规范字节；目标对象构造仍完整校验每个 JSON 字段。"""
    import json

    async def scenario() -> None:
        authority = await _freeze(_AnalysisWorld(nodes=1))
        value = json.loads(authority.canonical_bytes())
        target = value if field == "scope_json" else value["materials"][0]
        target[field] = " " + target[field]
        with pytest.raises(KnowledgeContractError):
            FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(canonical_json_bytes_v1(value))

    asyncio.run(scenario())


@pytest.mark.parametrize(("field", "invalid"), [
    ("material_ref", "not-a-uuid"), ("source_version_digest", "sha256:invalid"),
    ("stable_locator_ref", ""), ("content_object_ref", 1),
    ("content_size_bytes", True), ("material_metadata_json", {}),
])
def test_frozen_material_decode_retains_constructor_validation(field: str, invalid: object) -> None:
    """字段从解码入口交给冻结对象时，非法身份、定位、大小和元数据仍被拒绝。"""
    async def scenario() -> None:
        authority = await _freeze(_AnalysisWorld(nodes=1))
        material = authority.materials[0]
        assert FrozenKnowledgeAnalysisMaterialV1.from_object(material.to_object()) == material
        changed = material.to_object()
        changed[field] = invalid
        with pytest.raises(KnowledgeContractError):
            FrozenKnowledgeAnalysisMaterialV1.from_object(changed)
    asyncio.run(scenario())


@pytest.mark.parametrize("expired_before_restore", (True, False))
def test_historical_acl_expiry_uses_the_actual_assignment_interval(expired_before_restore: bool) -> None:
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1)
        authority = await _freeze(world)
        original = world.materials[0].to_object()["policy"]
        policy = _changed_policy(original, expires_at=(_NOW + timedelta(seconds=2)).isoformat())
        restoration = _NOW + timedelta(seconds=3 if expired_before_restore else 2)
        world.observed = _NOW + timedelta(seconds=4)
        world.policy_changes = [
            {
                "material_ref": authority.materials[0].material_ref,
                "access_revision": 2,
                "effective_at": (_NOW + timedelta(seconds=1)).isoformat(),
                "next_assignment_at": restoration.isoformat(),
                "policy": policy,
            },
            {
                "material_ref": authority.materials[0].material_ref,
                "access_revision": 3,
                "effective_at": restoration.isoformat(),
                "next_assignment_at": None,
                "policy": original,
            },
        ]

        async def adopt() -> None:
            async with world.analysis_service().guard_analysis_adoption(
                authority=authority,
                deadline_boottime_ns=20_000_000_000,
            ):
                pass

        if expired_before_restore:
            with pytest.raises(KnowledgeAnalysisFailure) as caught:
                await adopt()
            assert caught.value.code is KnowledgeAnalysisFailureCode.REVOKED
        else:
            await adopt()

    asyncio.run(scenario())


@pytest.mark.parametrize(("failure", "expected"), (
    (KnowledgeReadUnavailable(timed_out=True), KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED),
    (KnowledgeReadUnavailable(), KnowledgeAnalysisFailureCode.UNAVAILABLE),
    (KnowledgeContractError("invalid_binding"), KnowledgeAnalysisFailureCode.INTEGRITY_FAILED),
))
def test_report_guard_preserves_caller_failure_classification(
    failure: KnowledgeContractError, expected: KnowledgeAnalysisFailureCode,
) -> None:
    """采用保护中的原调用超时或资源故障保留可恢复类别，真正的合同错误仍为完整性失败。"""
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1)
        authority = await _freeze(world)
        with pytest.raises(KnowledgeAnalysisFailure) as caught:
            async with world.analysis_service().guard_analysis_report(
                authority=authority, snapshot=_request().current_user_access_snapshot,
                material_refs=tuple(item.material_ref for item in authority.materials),
                deadline_boottime_ns=20_000_000_000,
            ):
                raise failure
        assert caught.value.code is expected and caught.value.__cause__ is failure

    asyncio.run(scenario())


def test_synchronous_extraction_cannot_return_after_the_original_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        world = _AnalysisWorld(nodes=1)
        authority = await _freeze(world)
        clock = [0]

        from typing import Any

        from agent_contracts.knowledge.analysis import KnowledgeDocumentWindowV1
        from knowledge_base.application.analysis import service as reader_service
        from knowledge_base.application.analysis.document_reading import document_text_window_v1 as original

        def slow_projection(**kwargs: Any) -> KnowledgeDocumentWindowV1:
            result = original(**kwargs)
            clock[0] = 21_000_000_000
            return result

        monkeypatch.setattr(reader_service, "document_text_window_v1", slow_projection)
        service = KnowledgeAnalysisServiceV1(
            catalog=world,
            verification=world,
            content=world,
            boottime_ns=lambda: clock[0],
            utc_now=lambda: world.observed,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        ranges = [
            item async for item in service.analysis_ranges(authority=authority, deadline_boottime_ns=20_000_000_000)
        ]
        with pytest.raises(KnowledgeAnalysisFailure) as caught:
            await service.read_document_window(
                authority=authority,
                original_range=ranges[0],
                character_start=0, character_limit=16000,
                deadline_boottime_ns=20_000_000_000,
            )
        assert caught.value.code is KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED

    asyncio.run(scenario())


@pytest.mark.parametrize(("changes", "allowed"), [
    pytest.param(((0, 2),), True, id="one_material"),
    pytest.param(((0, 2), (1, 2)), True, id="source_change_multiple_materials"),
    pytest.param(((0, 2), (0, 2)), False, id="duplicate_material_revision"),
    pytest.param(((0, 3), (0, 2)), False, id="material_revision_reversed"),
    pytest.param(((2, 2),), False, id="unknown_material"),
    pytest.param(((0, 1),), False, id="accepted_revision"),
    pytest.param(((0, 3),), False, id="future_revision"),
])
def test_analysis_guard_tracks_policy_revisions_per_material(
    changes: tuple[tuple[int, int], ...], allowed: bool,
) -> None:
    """一次来源变更可覆盖多个材料；各材料修订递增，生效观测早于冻结时间仍按修订核验。"""

    async def scenario() -> None:
        world = _AnalysisWorld(nodes=2)
        authority = await _freeze(world)
        material_refs = (*[material.material_ref for material in authority.materials], _ref(999))
        world.observed = _NOW + timedelta(seconds=1)
        world.policy_changes = [
            {
                "material_ref": material_refs[index],
                "access_revision": revision,
                "effective_at": (_NOW - timedelta(seconds=1)).isoformat(),
                "next_assignment_at": None,
                "policy": world.materials[0].to_object()["policy"],
            }
            for index, revision in changes
        ]
        guard = world.analysis_service().guard_analysis_adoption(
            authority=authority, deadline_boottime_ns=20_000_000_000)
        if allowed:
            async with guard:
                pass
        else:
            with pytest.raises(KnowledgeAnalysisFailure) as caught:
                async with guard:
                    pytest.fail("无效材料修订不能交付采用许可")
            assert caught.value.code is KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
        assert world.guard_depth == 0

    asyncio.run(scenario())
