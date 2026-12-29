"""任务资料目录与连续原文读取，使用真实知识应用服务校验 ACL、原范围和事务释放。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, Literal, cast

import pytest
from pydantic import JsonValue

from agent_contracts.knowledge.analysis import (
    FrozenKnowledgeAnalysisAccessSnapshotV1,
    KnowledgeAnalysisFailure,
    KnowledgeAnalysisFailureCode,
    KnowledgeAnalysisRangeV1,
)
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeScopeV1
from agent_contracts.knowledge.dependencies import KnowledgeDependencyGroupV1
from agent_contracts.knowledge.documents import DocumentSourceChoice
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.reauthorization import (
    KnowledgeAclPolicyIdentityV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
)
from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, table_row_bytes_v1
from agent_contracts.tasks.models import TaskObservation
from agent_contracts.tasks.sources import (
    CatalogSourceBinding,
    DocumentSourceBinding,
    EvidenceSourceBinding,
    unique_task_source_bindings,
)
from app.application.answers.table_evidence import read_rows
from app.application.tasks.authorization import (
    authorize_task_sources,
    knowledge_deadline,
)
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskAuthorizationUnavailable,
    TaskDependencyUnavailable,
)
from app.composition.knowledge_tools import build_knowledge_task_tool
from knowledge_base.domain.query.models import QueryCatalogRecordV1
from tests.unit.knowledge_base.agent_tools.reading_support import (
    _HistoricalReadingWorld,
    _NamedReadingWorld,
    _ReadingWorld,
    _setup,
    _TwoSourceReadingWorld,
    _workbook,
)
from tests.unit.knowledge_base.analysis._knowledge_reading_support import _append_supplement
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _NOW, _ref, _request, _row, _World


def test_character_window_does_not_authorize_the_unvisited_document_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    """小字符窗口只核当前内部批次及实际触及材料，不把整篇余量带入授权短事务。"""
    async def scenario() -> None:
        world = _ReadingWorld(nodes=41, bodies=("原文内容" * 100,) * 41)
        tool, context, runtime = _setup(world)
        first = await tool.execute({"character_limit": 100}, context)
        binding = first.source_bindings[0]
        assert isinstance(binding, DocumentSourceBinding) and runtime.analysis is not None
        authority = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(binding.authority_json.encode())
        original_guard = world.adoption_guard
        requested: list[tuple[str, ...]] = []

        @asynccontextmanager
        async def guard(*, report_material_refs: tuple[str, ...] | None = None,
                        **kwargs: object) -> AsyncIterator[tuple[QueryCatalogRecordV1, ...]]:
            if report_material_refs is not None:
                requested.append(report_material_refs)
            async with original_guard(report_material_refs=report_material_refs, **kwargs) as records:
                yield records

        monkeypatch.setattr(world, "adoption_guard", guard)
        async def access() -> CurrentUserAccessSnapshotV1:
            return _request().current_user_access_snapshot

        windows = await runtime.analysis.read_document_windows(
            authority=authority, original_ranges=binding.range_inventory,
            character_start=0, character_limit=100, deadline_boottime_ns=10_000_000_000,
            current_access=access,
        )
        assert len(windows) == 1 and len(windows[0].text) == 100
        assert requested and all(len(refs) <= 20 for refs in requested)
        assert requested[-1] == (binding.range_inventory[0].material_ref,)
        assert all(binding.range_inventory[-1].material_ref not in refs for refs in requested)

    asyncio.run(scenario())


def test_catalog_and_read_observations_preserve_business_metadata() -> None:
    """任务目录和原文引用传播同一版本与业务事实，日期不被转成可读性结论。"""

    async def scenario() -> None:
        business_at = "2028-01-01T00:00:00Z"
        tool, context, runtime = _setup(_ReadingWorld(nodes=1, business_at=business_at))
        catalog = await build_knowledge_task_tool("catalog", runtime, tool.authorization).execute({}, context)
        assert catalog.status == "success"
        choices = catalog.data["documents"]
        assert isinstance(choices, list) and len(choices) == 1
        choice = choices[0]
        assert isinstance(choice, dict)
        assert choice["version_label"] == "2026版"
        assert choice["business_effective_at"] == business_at and choice["business_timezone"] == "UTC"
        result = await tool.execute({"source_refs": [_ref(100)]}, context)
        assert result.status == "success" and result.citations
        citation = result.citations[0]
        assert citation.version_label == "2026版"
        assert citation.business_effective_at is not None
        assert datetime.fromisoformat(citation.business_effective_at) == datetime.fromisoformat(business_at)
        assert citation.business_timezone == "UTC"

    asyncio.run(scenario())


@pytest.mark.parametrize("initial_published_count", (0, 1, 2))
def test_catalog_distinguishes_visible_metadata_from_published_content(
    initial_published_count: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已授权未发布目录不宣称正文可读；混合目录逐项说明，重新查询采用实际发布状态。"""
    async def scenario() -> None:
        world = _TwoSourceReadingWorld()
        original_candidates = world.document_candidates
        published_count = initial_published_count

        async def candidates(
            *, name: str | None = None, source_refs: tuple[str, ...] = (), **kwargs: object,
        ) -> tuple[DocumentSourceChoice, ...]:
            choices = await original_candidates(name=name, source_refs=source_refs, **kwargs)
            return tuple(replace(item, published=index < published_count) for index, item in enumerate(choices))

        monkeypatch.setattr(world, "document_candidates", candidates)
        read, context, runtime = _setup(world)
        context = replace(context, source_scope=())
        catalog = build_knowledge_task_tool("catalog", runtime, read.authorization)
        observed = await catalog.execute({}, context)
        documents = observed.data["documents"]
        assert observed.status == "success" and isinstance(documents, list) and len(documents) == 2
        assert [item["content_status"] for item in documents if isinstance(item, dict)] == (
            ["published"] * published_count + ["not_published"] * (2 - published_count)
        )
        assert all(isinstance(item, dict) and "readable" not in item and "published" not in item for item in documents)
        assert bool(observed.limitations) is (published_count < 2)
        assert "body" not in world.calls and "active-header" not in world.calls
        assert observed.source_refs == (_ref(100), _ref(110)) and observed.source_bindings

        published_count = 2
        current = await catalog.execute({}, context)
        assert not current.limitations
        assert isinstance(current.data["documents"], list)
        assert all(isinstance(item, dict) and item["content_status"] == "published"
                   for item in current.data["documents"])

    asyncio.run(scenario())


@pytest.mark.parametrize("by_name", (False, True))
def test_unpublished_read_reports_publication_precondition(
    by_name: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按来源或名称读取都保留未发布事实，不把改变阅读参数描述成解决发布缺口的办法。"""
    async def scenario() -> None:
        world = _ReadingWorld(nodes=1)

        async def unpublished(**_: object) -> QueryCatalogRecordV1:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.NOT_PUBLISHED)

        monkeypatch.setattr(world, "header", unpublished)
        tool, context, _runtime = _setup(world)
        result = await tool.execute({"names": ["Wind_HPC_部署手册.docx"]} if by_name else {}, context)
        assert result.status == "unavailable" and result.data["reason"] == "not_published"
        assert "管理入口" in result.text and "发布" in result.text
        assert not result.citations and not result.source_bindings and "body" not in world.calls

    asyncio.run(scenario())


@pytest.mark.parametrize("name,expected_count", [("", 1), ("正文编号-007", 0), ("Première.docx", 1)])
def test_catalog_reports_name_filter_without_claiming_scope_is_empty(name: str, expected_count: int) -> None:
    """目录空匹配只描述名称选择事实，不能把正文编号未命中报告成整个授权范围无资料。"""

    async def scenario() -> None:
        read, context, runtime = _setup(_NamedReadingWorld())
        catalog = build_knowledge_task_tool("catalog", runtime, read.authorization)
        observed = await catalog.execute({"name": name}, context)
        assert observed.status == "success"
        choices = observed.data["documents"]
        assert isinstance(choices, list) and len(choices) == expected_count
        assert observed.data["selection"] == {
            "name": name.casefold(),
            "source_refs": list(context.source_scope),
            "match_mode": "best_name_tier" if name else "source_directory",
        }
        assert "未检索正文" in observed.text
        if name and expected_count == 0:
            assert observed.limitations == ("名称筛选无匹配，不表示本次来源范围内没有资料。",)
            assert not observed.source_refs and not observed.source_bindings
            unfiltered = await catalog.execute({}, context)
            assert unfiltered.data["documents"] and unfiltered.source_bindings
        else:
            assert not observed.limitations

    asyncio.run(scenario())


@pytest.mark.parametrize("method", ("original", "ocr", "visual"))
def test_search_observation_exposes_authorized_business_facts(method: str) -> None:
    """实际检索与重授权保留业务时间，并按原节点的方法区分逐字材料和模型解读。"""

    async def scenario() -> None:
        business_at = "2028-01-01T00:00:00Z"
        world = _World(business_at=business_at)
        if method != "original":
            for index, row in enumerate(world.catalog):
                if row.record_kind != "material":
                    continue
                value = row.to_object()
                metadata = value["metadata"]
                assert isinstance(metadata, dict) and isinstance(metadata["parent_locator"], dict)
                metadata["parent_locator"]["node_path"] = [
                    "document", "image", "1", "visual-unit", "1", method, "test-model", "1", "a" * 64,
                    "1", "page", "1"]
                world.catalog[index] = _row("material", row.record_ref, value)
        tool, context, runtime = _setup(_ReadingWorld(nodes=1))
        runtime = replace(runtime, query=world.service())
        result = await build_knowledge_task_tool("search", runtime, tool.authorization).execute(
            {"query": "资料中下一年度的业务安排"},
            context,
        )
        assert result.status == "success" and result.citations and result.source_bindings
        assert "body" in world.calls and "reauthorization-metadata" in world.calls
        citation = result.citations[0]
        assert citation.version_label == "2026版" and citation.business_timezone == "UTC"
        assert citation.business_effective_at is not None
        assert datetime.fromisoformat(citation.business_effective_at) == datetime.fromisoformat(business_at)
        if method == "visual":
            assert citation.quote is None and citation.interpretation
            assert result.data["numeric_facts"] == []
        else:
            assert citation.quote and citation.interpretation is None
        views = result.data["evidence_views"]
        assert isinstance(views, list) and isinstance(views[0], dict)
        assert views[0]["included_characters"] == len(citation.quote or citation.interpretation or "")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "names,expected_documents",
    [
        (["Première.docx"], {_ref(103)}),
        (["Première.docx", "Deuxième.docx"], {_ref(103), _ref(900)}),
        ([], {_ref(103), _ref(900)}),
    ],
)
def test_explicit_file_names_freeze_only_selected_documents(
    names: list[str],
    expected_documents: set[str],
) -> None:
    """来源上限与具名文件范围分别表达；未选名称时仍可读取来源内全部文件。"""

    async def scenario() -> None:
        world = _NamedReadingWorld()
        tool, context, runtime = _setup(world)
        arguments: dict[str, JsonValue] = {"source_refs": [_ref(100)]}
        if names:
            arguments["names"] = list(names)
        result = await tool.execute(arguments, context)
        assert result.status == "success" and result.data["next"] is None
        assert isinstance(result.source_bindings[0], DocumentSourceBinding)
        authority = json.loads(result.source_bindings[0].authority_json)
        assert isinstance(authority, dict) and isinstance(authority["materials"], list)
        selected = {item["canonical_document_ref"] for item in authority["materials"] if isinstance(item, dict)}
        assert selected == expected_documents
        assert result.data["total_units"] == 2 * len(expected_documents)
        assert world.calls.count("body") == 2 * len(expected_documents)
        if names == ["Première.docx"]:
            assert all("第一份" in (item.quote or "") for item in result.citations)
            assert world.calls.count("active-header") == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("scope_selected", [True, False])
@pytest.mark.parametrize("include_names", [True, False])
def test_named_read_continuation_reuses_file_authority_and_normalized_names(
    scope_selected: bool,
    include_names: bool,
) -> None:
    """同名规范形式可续页，但换文件不能借原游标重选；续页不再解析目录。"""

    async def scenario() -> None:
        world = _NamedReadingWorld()
        tool, context, runtime = _setup(world)
        if not scope_selected:
            context = replace(context, source_scope=())
        first = await tool.execute({"names": [" PREMIÈRE.docx "], "unit_limit": 1}, context)
        assert first.status == "success"
        cursor = first.data["next"]
        assert isinstance(cursor, dict) and cursor["names"] == ["première.docx"]
        before = tuple(world.calls)
        continuation = replace(context, step_ref="step_next", observations=(first,))
        changed = await tool.execute(cursor | {"names": ["Deuxième.docx"]}, continuation)
        assert changed.status == "rejected" and tuple(world.calls) == before
        next_arguments = cursor | {"names": ["Premie\u0300re.DOCX"]}
        if not include_names:
            next_arguments.pop("names")
        second = await tool.execute(next_arguments, continuation)
        assert second.status == "success" and second.data["next"] is None
        assert second.citations[0].quote == "第一份资料第2节。"
        assert isinstance(second.source_bindings[0], DocumentSourceBinding)
        authority = json.loads(second.source_bindings[0].authority_json)
        assert isinstance(authority, dict) and isinstance(authority["materials"], list)
        selected = {item["canonical_document_ref"] for item in authority["materials"] if isinstance(item, dict)}
        assert selected == {_ref(103)}
        assert world.calls.count("document-candidates") == before.count("document-candidates")
        assert world.calls.count("active-header") == before.count("active-header")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "names,duplicate_name,scope_selected,reason",
    [
        (["不存在.docx"], False, True, "selection_conflict"),
        (["不存在.docx"], False, False, "not_found"),
        (["Première.docx"], True, True, "file_identity_ambiguous"),
    ],
)
def test_named_file_selection_requests_clarification_without_reading(
    names: list[str],
    duplicate_name: bool,
    scope_selected: bool,
    reason: str,
) -> None:
    """未定位或同名多原件保留选择缺口，不退回来源级全部读取。"""

    async def scenario() -> None:
        world = _NamedReadingWorld(duplicate_name=duplicate_name)
        tool, context, runtime = _setup(world)
        if not scope_selected:
            context = replace(context, source_scope=())
        result = await tool.execute({"names": list(names)}, context)
        assert result.status == "needs_input" and result.data["reason"] == reason
        assert not result.citations and "body" not in world.calls

    asyncio.run(scenario())


def test_named_file_selection_preserves_source_upper_bound_and_version_identity() -> None:
    """具名选择不能扩大来源；目录版本过期时不能改读该来源的当前文件。"""

    async def scenario() -> None:
        world = _NamedReadingWorld()
        tool, context, runtime = _setup(world)
        expanded = await tool.execute({"names": ["Première.docx"], "source_refs": [_ref(999)]}, context)
        assert expanded.status == "rejected" and not world.calls
        stale_source_version = _ref(999)
        # 目录替代版本有自己的真实材料与ACL页；封存 published header 仍指原版本101。
        for index, row in enumerate(world.materials):
            value = row.to_object()
            for record_name in ("material", "document", "version", "declaration"):
                record = value.get(record_name)
                if isinstance(record, dict) and "source_version_ref" in record:
                    record["source_version_ref"] = stale_source_version
            world.materials[index] = _row(row.record_kind, row.record_ref, value)
        world.candidate_version_ref = stale_source_version
        changed = await tool.execute({"names": ["Première.docx"]}, context)
        assert changed.status == "unavailable" and changed.data["reason"] == "version_changed"
        assert not changed.citations and "body" not in world.calls

    asyncio.run(scenario())


def test_named_read_permission_change_stops_continuation_before_body() -> None:
    """复用文件范围仍须每页重核当前权限，旧的目录匹配不能授予续读权。"""

    async def scenario() -> None:
        world = _NamedReadingWorld()
        tool, context, runtime = _setup(world)
        first = await tool.execute({"names": ["Première.docx"], "unit_limit": 1}, context)
        cursor = first.data["next"]
        assert isinstance(cursor, dict) and world.calls.count("body") == 1
        world.guard_status = "revoked"
        with pytest.raises(TaskAuthorizationDenied):
            await tool.execute(cursor, replace(context, step_ref="step_next", observations=(first,)))
        assert world.calls.count("body") == 1

    asyncio.run(scenario())


def test_named_read_rejects_blank_names_before_external_selection() -> None:
    """空白名称不是来源级读取的别名，拒绝后不得创建全文冻结。"""

    async def scenario() -> None:
        world = _NamedReadingWorld()
        tool, context, runtime = _setup(world)
        result = await tool.execute({"names": ["   "]}, context)
        assert result.status == "rejected" and not world.calls

    asyncio.run(scenario())


@pytest.mark.parametrize("named", [True, False])
def test_catalog_adoption_rechecks_actual_file_selection_without_widening(named: bool) -> None:
    """具名目录只采用实际原文件；无名目录仍保持来源全文件授权，选中文件撤回均终止。"""

    async def scenario() -> None:
        world = _NamedReadingWorld()
        read, context, runtime = _setup(world)
        catalog = build_knowledge_task_tool("catalog", runtime, read.authorization)
        observed = await catalog.execute({"name": "Première.docx"} if named else {}, context)
        assert observed.status == "success" and observed.source_bindings
        snapshot = _request().current_user_access_snapshot
        deadline = knowledge_deadline(runtime, context.deadline_at)
        world.deny_document(_ref(900))
        if named:
            await authorize_task_sources(runtime, snapshot, observed.source_bindings, deadline)
        else:
            with pytest.raises(TaskAuthorizationDenied):
                await authorize_task_sources(runtime, snapshot, observed.source_bindings, deadline)
        world.deny_document(_ref(103))
        with pytest.raises(TaskAuthorizationDenied):
            await authorize_task_sources(runtime, snapshot, observed.source_bindings, deadline)
        assert not {"material-page", "body", "active-header"}.intersection(world.calls)

    asyncio.run(scenario())


def test_named_catalog_adoption_rejects_changed_source_version() -> None:
    """目录采用重新核验原文件及原版本，不能把当前新版本名称相同当作原观察。"""

    async def scenario() -> None:
        world = _NamedReadingWorld()
        read, context, runtime = _setup(world)
        observed = await build_knowledge_task_tool("catalog", runtime, read.authorization).execute(
            {"name": "Première.docx"}, context
        )
        world.candidate_version_ref = _ref(999)
        with pytest.raises(TaskDependencyUnavailable) as failed:
            await authorize_task_sources(
                runtime,
                _request().current_user_access_snapshot,
                observed.source_bindings,
                knowledge_deadline(runtime, context.deadline_at),
            )
        assert type(failed.value) is TaskDependencyUnavailable
        assert failed.value.reason_code == "knowledge_integrity_failed" and not failed.value.retryable
        assert not {"material-page", "body", "active-header"}.intersection(world.calls)

    asyncio.run(scenario())


@pytest.mark.parametrize("consumer", ("tool", "authorization"))
def test_catalog_consumer_rejects_original_utc_deadline_after_directory_read(
    monkeypatch: pytest.MonkeyPatch, consumer: str,
) -> None:
    """目录首次读取与原来源重核都服从原双截止；UTC 到期不能被剩余单调预算覆盖。"""
    async def scenario() -> None:
        world = _ReadingWorld(nodes=1)
        read, context, runtime = _setup(world)
        now = [_NOW]
        runtime = replace(runtime, clock=lambda: (now[0], 1_000_000_000))
        deadline = knowledge_deadline(runtime, _NOW + timedelta(seconds=3))
        catalog = build_knowledge_task_tool("catalog", runtime, read.authorization)
        observed = await catalog.execute({}, context) if consumer == "authorization" else None
        original = world.document_candidates

        async def directory(**kwargs: Any) -> tuple[DocumentSourceChoice, ...]:
            choices = await original(**kwargs)
            now[0] = deadline.expires_at
            return choices

        monkeypatch.setattr(world, "document_candidates", directory)
        with pytest.raises(TaskDependencyUnavailable) as caught:
            if observed is None:
                await catalog.execute({}, replace(context, deadline_at=deadline.expires_at))
            else:
                await authorize_task_sources(
                    runtime, _request().current_user_access_snapshot, observed.source_bindings, deadline,
                )
        assert type(caught.value) is TaskDependencyUnavailable
        assert caught.value.retryable and caught.value.reason_code == "knowledge_query_timeout"

    asyncio.run(scenario())


@pytest.mark.parametrize("boundary", ("entry", "cleanup"))
def test_empty_source_authorization_keeps_deadline_through_resource_cleanup(boundary: str) -> None:
    """空来源仍受调用截止约束；资源清理越过 UTC 截止也不能返回允许。"""
    async def scenario() -> None:
        _read, _context, runtime = _setup(_ReadingWorld(nodes=1))
        now = [_NOW]
        runtime = replace(runtime, clock=lambda: (now[0], 1_000_000_000))
        deadline = knowledge_deadline(runtime, _NOW + timedelta(seconds=3))
        stages: list[str] = []

        class ReadScope:
            @asynccontextmanager
            async def scope(self, *, deadline_boottime_ns: int) -> AsyncIterator[None]:
                stages.append("entered")
                yield
                now[0] = deadline.expires_at
                stages.append("closed")

        runtime = replace(runtime, read_scope=ReadScope())
        if boundary == "entry":
            now[0] = deadline.expires_at
        with pytest.raises(TaskDependencyUnavailable) as caught:
            await authorize_task_sources(runtime, _request().current_user_access_snapshot, (), deadline)
        assert type(caught.value) is TaskDependencyUnavailable
        assert caught.value.retryable and caught.value.reason_code == "knowledge_query_timeout"
        assert stages == ([] if boundary == "entry" else ["entered", "closed"])

    asyncio.run(scenario())


@pytest.mark.parametrize("restricted_scope", [True, False])
def test_continuation_reuses_original_inventory_and_checks_each_body(restricted_scope: bool) -> None:
    """续读使用同一原版本，第二单元不重扫全部范围，并且每次正文读取均在 PG 事务外。"""

    async def scenario() -> None:
        world = _ReadingWorld(nodes=3)
        tool, context, runtime = _setup(world)
        if not restricted_scope:
            context = replace(context, source_scope=())
        first = await tool.execute({"source_refs": [_ref(100)], "unit_limit": 1}, context)
        assert first.status == "success" and first.citations and world.calls.count("active-header") == 1
        cursor = first.data["next"]
        assert isinstance(cursor, dict)
        second = await tool.execute(cursor, replace(context, step_ref="step_next", observations=(first,)))
        assert second.status == "success"
        views = second.data["units"]
        assert isinstance(views, list) and isinstance(views[0], dict) and views[0]["unit_index"] == 1
        first_location = json.loads(first.citations[0].locator)
        second_location = json.loads(second.citations[0].locator)
        assert first_location["locator_kind"] == second_location["locator_kind"] == "canonical_node"
        assert first_location["node_ordinal"] == 1 and second_location["node_ordinal"] == 2
        assert views[0]["character_window"] == {"start": 0, "end_exclusive": len(second.citations[0].quote or "")}
        assert first.citations[0].source_version_ref == second.citations[0].source_version_ref
        assert world.calls.count("active-header") == 1
        assert world.calls.count("body") == 2 and world.guard_depth == world.metadata_depth == 0
        assert isinstance(first.source_bindings[0], DocumentSourceBinding)
        assert first.source_bindings[0].range_inventory
        assert isinstance(second.source_bindings[0], DocumentSourceBinding)
        assert not second.source_bindings[0].range_inventory

    asyncio.run(scenario())


def test_invalid_or_cross_scope_cursor_is_rejected_before_body_read() -> None:
    """错误游标与超出原选件的来源均被拒绝，不读取正文。"""

    async def scenario() -> None:
        world = _ReadingWorld(nodes=2)
        tool, context, runtime = _setup(world)
        result = await tool.execute({"unit_index": 1}, context)
        assert result.status == "rejected" and "body" not in world.calls
        rejected = await tool.execute({"source_refs": [_ref(999)]}, context)
        assert rejected.status == "rejected" and not rejected.source_bindings
        assert "reason_code" not in rejected.data
        missing = await tool.execute({"citation_id": "unknown"}, context)
        assert missing.status == "rejected" and missing.data["reason_code"] == "invalid_tool_arguments"
        assert not (missing.citations or missing.source_bindings or missing.source_refs)
        assert "body" not in world.calls

    asyncio.run(scenario())


@pytest.mark.parametrize("source_ref", ("result_external", "snapshot_external", "not-a-source"))
def test_non_knowledge_source_argument_is_rejected_before_freezing(source_ref: str) -> None:
    """模型把外部结果身份直接填进 source_refs 时同样不得进入知识合同。"""
    async def scenario() -> None:
        world = _ReadingWorld(nodes=1)
        tool, context, _ = _setup(world)
        result = await tool.execute({"source_refs": [source_ref]}, replace(context, source_scope=()))
        assert result.status == "rejected" and result.data["reason"] == "invalid_arguments"
        assert "body" not in world.calls
    asyncio.run(scenario())


def test_citation_read_starts_at_original_range_and_continues_without_rescanning() -> None:
    """引用中的节点序号与阅读下标不同；按真实范围定位，续页仍沿同一冻结库存。"""

    async def scenario() -> None:
        world = _ReadingWorld(nodes=3)
        tool, context, _ = _setup(world)
        original = await tool.execute({"unit_limit": 2}, context)
        citation = original.citations[1]
        assert json.loads(citation.locator)["node_ordinal"] == 2
        search = replace(original, tool_ref="knowledge.search", citations=(citation,), data={})
        targeted = await tool.execute(
            {"citation_id": citation.citation_id, "unit_limit": 1},
            replace(context, step_ref="targeted_read", observations=(search,)),
        )
        assert targeted.status == "success" and targeted.citations[0].quote == citation.quote
        assert targeted.reading_coverage[0].start_unit == 1
        assert targeted.reading_coverage[0].read_characters == len(citation.quote or "")
        cursor = targeted.data["next"]
        assert isinstance(cursor, dict) and cursor["unit_index"] == 2 and "citation_id" not in cursor
        before = world.calls.count("active-header")
        continued = await tool.execute(cursor, replace(context, step_ref="target_next", observations=(targeted,)))
        assert continued.status == "success" and continued.data["next"] is None
        assert json.loads(continued.citations[0].locator)["node_ordinal"] == 3
        assert world.calls.count("active-header") == before

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["unknown", "source", "version", "digest", "locator", "space", "cursor"])
def test_citation_read_rejects_unbound_or_mismatched_position_before_body(change: str) -> None:
    """引用仅作定位输入，不能跳过来源选择、当前版本、原范围及游标模式检查。"""

    async def scenario() -> None:
        world = _ReadingWorld(nodes=2)
        tool, context, _ = _setup(world)
        original = await tool.execute({"unit_limit": 1}, context)
        citation = original.citations[0]
        changes: dict[str, dict[str, Any]] = {
            "source": {"source_ref": _ref(999)}, "version": {"source_version_ref": _ref(998)},
            "digest": {"content_digest": "sha256:" + "0" * 64},
            "locator": {"locator": json.dumps(json.loads(citation.locator) | {"node_ordinal": 999})},
            "space": {"space_ref": _ref(999)},
        }
        altered = replace(citation, **changes.get(change, {}))
        observed = replace(original, tool_ref="knowledge.search", citations=(altered,), data={})
        arguments: dict[str, JsonValue] = {"citation_id": "missing" if change == "unknown" else citation.citation_id}
        if change == "cursor":
            arguments["unit_index"] = 1
        before = world.calls.count("body")
        result = await tool.execute(arguments, replace(context, step_ref="target_reject", observations=(observed,)))
        assert result.status == "rejected" and result.data["reason"] and not result.citations
        assert world.calls.count("body") == before

    asyncio.run(scenario())


def test_citation_read_rechecks_current_permission() -> None:
    """已取得的引用不能在撤权后再次读取正文。"""

    async def scenario() -> None:
        world = _ReadingWorld(nodes=2)
        tool, context, _ = _setup(world)
        original = await tool.execute({"unit_limit": 1}, context)
        world.guard_status = "revoked"
        with pytest.raises(TaskAuthorizationDenied):
            await tool.execute(
                {"citation_id": original.citations[0].citation_id},
                replace(context, step_ref="target_revoked", observations=(original,)),
            )
        assert world.calls.count("body") == 1

    asyncio.run(scenario())


def test_revocation_after_first_read_stops_before_second_body() -> None:
    """已有原文不能为续读授予旧允许结论，当前撤回阻止新正文。"""

    async def scenario() -> None:
        world = _ReadingWorld(nodes=2)
        tool, context, runtime = _setup(world)
        first = await tool.execute({"unit_limit": 1}, context)
        cursor = first.data["next"]
        assert isinstance(cursor, dict)
        world.guard_status = "revoked"
        with pytest.raises(TaskAuthorizationDenied):
            await tool.execute(cursor, replace(context, step_ref="step_after_revoke", observations=(first,)))
        assert world.calls.count("body") == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("supplement", (False, True))
def test_catalog_keeps_actual_space_and_rejects_wrong_space(supplement: bool) -> None:
    """目录名称是受授权资料，绑定真实空间以支持撤权和永久回收。"""

    async def scenario() -> None:
        world = _ReadingWorld(nodes=1)
        if supplement:
            _append_supplement(world)
        version_count = 2 if supplement else 1
        read, context, runtime = _setup(world)
        catalog = build_knowledge_task_tool("catalog", runtime, read.authorization)
        result: TaskObservation = await catalog.execute({}, context)
        assert (
            result.status == "success"
            and isinstance(result.source_bindings[0], CatalogSourceBinding)
            and result.source_bindings[0].space_ref == _ref(1)
        )
        binding = result.source_bindings[0]
        assert isinstance(binding, CatalogSourceBinding)
        expected_material_refs = tuple(sorted(row.record_ref for row in world.materials))
        assert binding.material_refs == expected_material_refs and binding.access_revision == 1
        assert binding.knowledge_version_ref == _ref(2)
        assert world.candidate_session_ids == [1] and world.policy_session_ids == [1] * version_count
        documents = result.data["documents"]
        assert isinstance(documents, list) and len(documents) == version_count and isinstance(documents[0], dict)
        assert all(field not in documents[0] for field in ("material_refs", "access_revision", "knowledge_version_ref"))
        assert all(reference not in json.dumps(documents) for reference in (*expected_material_refs, _ref(2)))
        if supplement:
            assert result.source_refs == (_ref(100),)
            assert binding.source_versions == ((_ref(100), _ref(101)), (_ref(100), _ref(111)))
            assert "本次返回2个资料版本，其中2个已收录正文。" in result.text
            await authorize_task_sources(
                runtime, _request().current_user_access_snapshot, result.source_bindings,
                knowledge_deadline(runtime, context.deadline_at),
            )
        with pytest.raises(TaskDependencyUnavailable) as failed:
            await catalog.execute({}, replace(context, space_ref=_ref(99)))
        assert type(failed.value) is TaskDependencyUnavailable
        assert failed.value.reason_code == "knowledge_integrity_failed" and not failed.value.retryable
        assert "body" not in world.calls

    asyncio.run(scenario())


def test_catalog_refuses_to_persist_a_success_without_material_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """新目录结果必须带同一快照读取的材料集合和修订，不能封存未知范围为成功。"""

    async def scenario() -> None:
        read, context, runtime = _setup(_ReadingWorld(nodes=1))
        analysis = runtime.analysis
        assert analysis is not None
        actual_list_documents = analysis.list_documents

        async def missing_identity(**kwargs: Any) -> tuple[DocumentSourceChoice, ...]:
            """只在已授权测试目录上剥离材料字段，模拟不完整仓储响应。"""
            return tuple(
                replace(choice, material_refs=None, access_revision=None, knowledge_version_ref=None)
                for choice in await actual_list_documents(**kwargs)
            )

        monkeypatch.setattr(analysis, "list_documents", missing_identity)
        catalog = build_knowledge_task_tool("catalog", runtime, read.authorization)
        with pytest.raises(TaskAuthorizationUnavailable, match="catalog_binding_identity_unavailable"):
            await catalog.execute({}, context)

    asyncio.run(scenario())


def test_catalog_rejects_mixed_access_revisions_before_persisting_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同次目录组里的材料页必须来自一个访问修订，不能合并跨快照身份。"""

    async def scenario() -> None:
        read, context, runtime = _setup(_ReadingWorld(nodes=1))
        analysis = runtime.analysis
        assert analysis is not None
        requested_sources = (_ref(100), _ref(110))
        choices = (
            DocumentSourceChoice(
                _ref(100), _ref(101), "第一来源", "A.docx", published=True,
                canonical_document_refs=(_ref(112),), material_refs=(_ref(114),), access_revision=1,
                knowledge_version_ref=_ref(2),
            ),
            DocumentSourceChoice(
                _ref(110), _ref(111), "第二来源", "B.docx", published=True,
                canonical_document_refs=(_ref(113),), material_refs=(_ref(115),), access_revision=2,
                knowledge_version_ref=_ref(2),
            ),
        )

        async def inconsistent_directory(**kwargs: Any) -> tuple[DocumentSourceChoice, ...]:
            """只替换已受范围约束的目录页，模拟无法组成一致快照的仓储结果。"""
            assert kwargs["source_refs"] == requested_sources
            return choices

        monkeypatch.setattr(analysis, "list_documents", inconsistent_directory)
        tool = build_knowledge_task_tool("catalog", runtime, read.authorization)
        scoped_context = replace(context, source_scope=requested_sources)
        with pytest.raises(TaskAuthorizationUnavailable, match="catalog_access_changed"):
            await tool.execute({}, scoped_context)

    asyncio.run(scenario())


def test_wrong_source_continuation_preserves_legitimate_original_read() -> None:
    """模型误选另一文件仅拒绝动作，原合法读取仍可按原游标继续。"""

    async def scenario() -> None:
        world = _ReadingWorld(nodes=2)
        tool, context, runtime = _setup(world)
        first = await tool.execute({"unit_limit": 1}, context)
        cursor = first.data["next"]
        assert isinstance(cursor, dict)
        next_context = replace(context, step_ref="next_original", observations=(first,))
        wrong = await tool.execute({**cursor, "source_refs": [_ref(999)]}, next_context)
        assert wrong.status == "rejected" and world.calls.count("body") == 1
        continued = await tool.execute(cursor, next_context)
        assert continued.status == "success" and world.calls.count("body") == 2
        assert continued.citations[0].source_ref == first.citations[0].source_ref

    asyncio.run(scenario())


def test_oversized_cursor_does_not_claim_reading_complete() -> None:
    """任意跳过未读原单元的游标被拒绝，准确末尾游标仍可确认读取状态。"""

    async def scenario() -> None:
        """固定同一原库存分别核越界和实际末尾，不重复准备资料。"""
        world = _ReadingWorld(nodes=2)
        tool, context, runtime = _setup(world)
        first = await tool.execute({"unit_limit": 1}, context)
        continuation = replace(context, step_ref="end_check", observations=(first,))
        oversized = await tool.execute({"reading_ref": first.data["reading_ref"], "unit_index": 999}, continuation)
        assert oversized.status == "rejected" and world.calls.count("body") == 1
        end = await tool.execute({"reading_ref": first.data["reading_ref"], "unit_index": 2}, continuation)
        assert end.status == "success" and end.data["next"] is None and end.data["total_units"] == 2

    asyncio.run(scenario())


def test_repeated_document_authority_is_normalized_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一已校验授权只压缩定位目录，不重复解析；原绑定及其范围目录保持不可变。"""
    async def scenario() -> None:
        """从真实读取取得完整绑定，计数规范化构造并保留真实合同校验。"""
        tool, context, _ = _setup(_ReadingWorld(nodes=2))
        first = await tool.execute({"unit_limit": 1}, context)
        binding = first.source_bindings[0]
        assert isinstance(binding, DocumentSourceBinding) and binding.range_inventory
        original = DocumentSourceBinding.__post_init__
        calls: list[str] = []

        def validate(self: DocumentSourceBinding) -> None:
            """测试替身：只计数构造，原规范身份与范围合同仍由真实校验器检查。"""
            calls.append(self.authority_json)
            original(self)

        monkeypatch.setattr(DocumentSourceBinding, "__post_init__", validate)
        unique = unique_task_source_bindings((binding,) * 40)
        assert len(unique) == 1 and not calls
        normalized = unique[0]
        assert isinstance(normalized, DocumentSourceBinding) and not normalized.range_inventory
        assert normalized.authority_json == binding.authority_json and binding.range_inventory
        assert unique_task_source_bindings(unique * 40) == unique and not calls

    asyncio.run(scenario())


@pytest.mark.parametrize("corruption", (
    "binding_missing", "authority_invalid", "authority_inventory_invalid", "material_inventory_invalid",
    "inventory_invalid", "inventory_reordered",
))
def test_damaged_saved_reading_is_unavailable_and_preserves_original_record(corruption: str) -> None:
    """已匹配原读取引用但持久元数据损坏属于服务故障，不能归罪于模型参数或永久撤权。"""

    async def scenario() -> None:
        """使用真实首次读取，损坏其保存投影后核续读在正文获取前停止。"""
        world = _ReadingWorld(nodes=2)
        tool, context, runtime = _setup(world)
        first = await tool.execute({"unit_limit": 1}, context)
        original = first.source_bindings[0]
        assert isinstance(original, DocumentSourceBinding) and original.range_inventory
        if corruption == "binding_missing":
            stored = replace(first, source_bindings=())
            cursor = first.data["next"]
            assert isinstance(cursor, dict)
            with pytest.raises(TaskAuthorizationUnavailable):
                await tool.execute(cursor, replace(context, step_ref="damaged_next", observations=(stored,)))
            assert world.calls.count("body") == 1
        elif corruption == "authority_invalid":
            with pytest.raises(KnowledgeContractError):
                DocumentSourceBinding(authority_json='{"unexpected":true}')
        elif corruption == "authority_inventory_invalid":
            authority = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(original.authority_json.encode())
            with pytest.raises(KnowledgeContractError, match="analysis_authority_inventory_mismatch"):
                replace(authority, original_range_count=authority.original_range_count + 1)
        elif corruption == "material_inventory_invalid":
            authority = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(original.authority_json.encode())
            with pytest.raises(KnowledgeContractError, match="analysis_authority_inventory_mismatch"):
                replace(authority, materials=(
                    replace(authority.materials[0], content_object_ref="sha256:" + "f" * 64), *authority.materials[1:],
                ))
        elif corruption == "inventory_reordered":
            with pytest.raises(KnowledgeContractError, match="task_document_inventory_mismatch"):
                DocumentSourceBinding(authority_json=original.authority_json,
                                      range_inventory=tuple(reversed(original.range_inventory)))
        else:
            with pytest.raises(KnowledgeContractError):
                # 负向类型测试：注入空范围条目，确认持久授权绑定拒绝损坏的范围清单。
                invalid_range = cast(KnowledgeAnalysisRangeV1, None)
                DocumentSourceBinding(authority_json=original.authority_json, range_inventory=(invalid_range,))
        assert world.calls.count("body") == 1 and first.source_bindings[0] is original

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ("catalog", "search", "read"))
def test_scoped_tool_requires_concrete_space_before_dispatch(kind: Literal["catalog", "search", "read"]) -> None:
    """不能仅凭旧 scope 绕过当前空间选择，三种资料能力均在外部读取前要求补答。"""

    async def scenario() -> None:
        """保留资料 scope 并去掉 space，避免把普通无资料任务误作此场景。"""
        world = _ReadingWorld(nodes=1)
        read, context, runtime = _setup(world)
        tool = build_knowledge_task_tool(kind, runtime, read.authorization)
        arguments: dict[str, JsonValue] = {"query": "资料问题"} if kind == "search" else {}
        observation = await tool.execute(arguments, replace(context, space_ref=None))
        assert observation.status == "needs_input" and not observation.citations
        assert "active-header" not in world.calls and "body" not in world.calls

    asyncio.run(scenario())


def test_long_document_uses_bounded_windows_with_original_citations_and_unique_facts() -> None:
    """主动收窄的单元窗口可连续补读，引用和数值仍逐单元绑定。"""

    async def scenario() -> None:
        """31 个原单元通过 20+11 两个有限阅读窗交付，并分别保留引用和数值。"""
        bodies = tuple(f"第{index + 1}单元，金额{100 + index}万元。" + "原文内容。" * 50 for index in range(31))
        world = _ReadingWorld(nodes=len(bodies), bodies=bodies)
        tool, context, runtime = _setup(world)
        first = await tool.execute({"unit_limit": 20}, context)
        assert first.status == "success" and len(first.citations) == 20
        assert first.data["read_characters"] == sum(map(len, bodies[:20]))
        cursor = first.data["next"]
        assert isinstance(cursor, dict) and cursor["unit_index"] == 20 and cursor["character_offset"] == 0
        second = await tool.execute(cursor, replace(context, step_ref="step_second", observations=(first,)))
        assert second.status == "success" and len(second.citations) == 11 and second.data["next"] is None
        assert world.calls.count("active-header") == 1
        assert world.calls.count("body") == 31 and world.guard_depth == world.metadata_depth == 0
        citations = first.citations + second.citations
        assert tuple(item.quote for item in citations) == bodies
        assert len({item.citation_id for item in citations}) == 31
        assert [json.loads(item.locator)["node_ordinal"] for item in citations] == list(range(1, 32))
        assert all(
            item.source_ref == _ref(100)
            and item.source_version_ref == _ref(101)
            and item.space_ref == _ref(1)
            and item.source_label
            for item in citations
        )
        all_refs: list[str] = []
        for observation, step in ((first, "step_first"), (second, "step_second")):
            facts, views = observation.data["numeric_facts"], observation.data["units"]
            assert isinstance(facts, list) and facts and isinstance(views, list)
            for fact in facts:
                assert isinstance(fact, dict) and isinstance(fact["fact_ref"], str)
                assert fact["fact_ref"].startswith(f"{step}:number.")
                all_refs.append(fact["fact_ref"])
            assert len(observation.source_bindings) == 1
            assert isinstance(observation.source_bindings[0], DocumentSourceBinding)
            assert observation.source_refs == (_ref(100),)
            assert len(observation.text) < 300
        assert len(all_refs) == len(set(all_refs))

    asyncio.run(scenario())


def test_fragmented_short_document_fills_one_character_window() -> None:
    """大量短原单元在一次阅读内交付，内部分批仍保留原定位及完整授权边界。"""
    async def scenario() -> None:
        bodies = tuple(f"样例 {index + 1}：核对业务规则及来源。" for index in range(193))
        world = _ReadingWorld(nodes=len(bodies), bodies=bodies)
        tool, context, _ = _setup(world)
        observed = await tool.execute({}, context)
        assert observed.status == "success" and observed.data["next"] is None
        assert tuple(citation.quote for citation in observed.citations) == bodies
        assert len({citation.citation_id for citation in observed.citations}) == len(bodies)
        assert observed.reading_coverage[0].reached_end
        assert observed.reading_coverage[0].read_characters == sum(map(len, bodies))
        assert world.calls.count("body") == len(bodies)
        assert world.guard_depth == world.metadata_depth == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(("nodes", "changed_unit"), ((7, 6), (20, 0), (20, 11), (20, 12), (20, 19), (41, 40)))
def test_read_window_authorizes_original_materials_without_retrieval_groups(nodes: int, changed_unit: int) -> None:
    """原文采用核当前材料权限；检索单元变化不改变原文身份，也不产生重复检索授权组。"""

    async def scenario() -> None:
        world = _HistoricalReadingWorld(nodes=nodes)
        original, context, runtime = _setup(world)
        runtime = replace(runtime, query=world.service())
        tool = build_knowledge_task_tool("read", runtime, original.authorization)
        observed = await tool.execute({}, context)
        assert observed.status == "success" and len(observed.citations) == nodes
        snapshot = _request().current_user_access_snapshot
        deadline = knowledge_deadline(runtime, context.deadline_at)
        await authorize_task_sources(runtime, snapshot, observed.source_bindings, deadline)
        assert world.calls.count("reauthorization-metadata") == 0
        assert world.calls.count("body") == nodes
        changed_ref = _ref(2000 + changed_unit)
        for index, row in enumerate(world.units):
            if row.record_ref == changed_ref:
                world.units[index] = _row(
                    row.record_kind, row.record_ref, row.to_object() | {"unit_identity_digest_hex": "f" * 64}
                )
        await authorize_task_sources(runtime, snapshot, observed.source_bindings, deadline)
        row = world.materials[changed_unit]
        value = row.to_object()
        from knowledge_base.application.query.relations import query_canonical_policy_v1
        assert isinstance(value["policy"], dict)
        from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
        value["policy"]["required_scope_refs"] = ["denied-scope"]
        canonical = query_canonical_policy_v1(value["policy"], space_ref=_ref(1))
        canonical.pop("canonical_digest")
        value["policy"]["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
        world.materials[changed_unit] = _row(row.record_kind, row.record_ref, value)
        with pytest.raises(TaskAuthorizationDenied):
            await authorize_task_sources(runtime, snapshot, observed.source_bindings, deadline)
        assert world.calls.count("body") == nodes

    asyncio.run(scenario())


def test_character_budget_spans_units_and_continuation_preserves_exact_original_bytes() -> None:
    """16000 字符总窗可停在第二原单元内部，续读不丢字、不重复、定位不改为虚构片段。"""

    async def scenario() -> None:
        """正文窗口和数值候选采用同一字符边界，原单元定位始终保持完整身份。"""
        bodies = tuple("原文" * 4500 + f"金额{index + 100}万元。" for index in range(3))
        world = _ReadingWorld(nodes=3, bodies=bodies)
        tool, context, runtime = _setup(world)
        first = await tool.execute({}, context)
        assert first.status == "success" and first.data["read_characters"] == 16000
        assert sum(len(item.quote or "") for item in first.citations) == 16000
        cursor = first.data["next"]
        assert isinstance(cursor, dict) and cursor["unit_index"] == 1
        offset = 16000 - len(bodies[0])
        assert cursor["character_offset"] == offset
        views = first.data["units"]
        assert isinstance(views, list) and isinstance(views[1], dict)
        assert views[1]["character_window"] == {"start": 0, "end_exclusive": offset}
        first_facts = first.data["numeric_facts"]
        assert isinstance(first_facts, list) and len(first_facts) == 1
        assert isinstance(first_facts[0], dict) and first_facts[0]["citation_id"] == first.citations[0].citation_id
        second = await tool.execute(cursor, replace(context, step_ref="step_rest", observations=(first,)))
        assert second.status == "success" and second.data["next"] is None
        assert "".join(item.quote or "" for item in first.citations + second.citations) == "".join(bodies)
        assert first.citations[1].locator == second.citations[0].locator
        assert first.citations[1].content_digest == second.citations[0].content_digest
        assert second.data["read_characters"] == sum(map(len, bodies)) - 16000
        second_views = second.data["units"]
        assert isinstance(second_views, list) and isinstance(second_views[0], dict)
        assert second_views[0]["character_window"] == {"start": offset, "end_exclusive": len(bodies[1])}
        second_facts = second.data["numeric_facts"]
        assert isinstance(second_facts, list) and len(second_facts) == 2
        assert world.calls.count("body") == 4 and world.guard_depth == world.metadata_depth == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(("nodes", "revoke_after"), ((4, 1), (4, 2), (22, 21)))
def test_revocation_during_window_publishes_no_partial_observation(nodes: int, revoke_after: int) -> None:
    """有界窗口读取期间撤权，交付前拒绝整个窗口，不发布已读正文或成功游标。"""

    class RevokingWorld(_ReadingWorld):
        """在窗口内部的原文读取边界撤销 authority，交付保护必须识别。"""

        async def read_analysis_unit(self, *, original_range: KnowledgeAnalysisRangeV1, **kwargs: object) -> bytes:
            """当前原件返回后模拟授权撤回，窗口交付保护必须拒绝。"""
            body = await super().read_analysis_unit(original_range=original_range, **kwargs)
            if self.calls.count("body") == revoke_after:
                self.guard_status = "revoked"
            return body

    async def scenario() -> None:
        """同一有界调用内不捕获撤权后继续形成成功观察。"""
        world = RevokingWorld(nodes=nodes)
        tool, context, runtime = _setup(world)
        with pytest.raises(TaskAuthorizationDenied):
            await tool.execute({}, context)
        assert world.calls.count("body") == nodes and world.guard_depth == world.metadata_depth == 0

    asyncio.run(scenario())


def test_original_read_covers_materials_excluded_from_the_retrieval_index() -> None:
    """检索容量不能剥夺原文读取能力；无索引材料仍按完整原件核摘要及当前权限。"""
    async def scenario() -> None:
        bodies = ("第一段", "超长单元格内容" * 600)
        world = _ReadingWorld(nodes=2, degraded=True, bodies=bodies)
        tool, context, runtime = _setup(world)
        result = await tool.execute({}, context)
        assert result.status == "success" and result.data["next"] is None
        assert tuple(item.quote for item in result.citations) == tuple(raw.decode() for raw in world.raw.values())
        assert len(result.citations[-1].quote or "") > 512
        assert world.calls.count("body") == 2
        assert world.guard_depth == world.metadata_depth == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("prefix", ["", '{"cells": ' ])
def test_read_discloses_only_visited_derived_materials_without_adopting_their_numbers(prefix: str) -> None:
    """辅助材料保留实际引用，识别缺口只随已读窗口披露，正文数值仍可独立采用。"""
    async def scenario() -> None:
        visual = ("visual-unit", "1", "ocr", "test-model", "1", "a" * 64, "1", "page", "1")
        samples: tuple[tuple[str, tuple[str, ...]], ...] = (
            ("正文金额 42.5 万元。", ("document", "text-1")),
            ("图表系列：收入 52.5 万元。", ("document", "chart", "word", "charts", "chart1.xml")),
            ("图片作者说明：收入 62.5 万元。", ("document", "picture", "word", "document.xml", "anchor-1")),
            ("PNG 图片，宽 100 像素，高 200 像素。", ("document", "image", "1", "dimensions")),
            ("识别文字：收入 72.5 万元。", ("document", "image", "1", *visual)),
            ("模型解读：收入柱体约为 75 万元。", ("document", "image", "1", *visual[:2], "visual", *visual[3:])),
            ("局部识别：收入 82.5 万元。", ("document", "pdf-page", "1", "visual-partial", *visual[1:])),
            ("链接地址：https://example.org/report/2026", ("document", "source-link-v1", "docx")),
            ("末段金额 92.5 万元。", ("document", "text-2")),
        )
        samples = tuple((prefix + body, path) for body, path in samples)
        world = _ReadingWorld(nodes=len(samples), bodies=tuple(body for body, _ in samples))
        for index, (row, (_, path)) in enumerate(zip(world.materials, samples, strict=True)):
            value = row.to_object()
            material = value["material"]
            assert isinstance(material, dict)
            metadata = material["metadata"]
            assert isinstance(metadata, dict) and isinstance(metadata["parent_locator"], dict)
            metadata["parent_locator"]["node_path"] = list(path)
            world.materials[index] = _row("analysis_material", row.record_ref, value)
        tool, context, _ = _setup(world)
        first = await tool.execute({"unit_limit": 1}, context)
        assert first.status == "success" and first.limitations == first.required_disclosures == ()
        cursor = first.data["next"]
        assert isinstance(cursor, dict)
        middle = await tool.execute({**cursor, "unit_limit": 4},
            replace(context, step_ref="read_visual", observations=(first,)))
        derived = "本窗包含辅助解析内容（图像、图表或来源说明），这部分内容的数值不作为原文数值候选。"
        assert middle.status == "success" and middle.data["numeric_facts"] == []
        assert middle.limitations == middle.required_disclosures == (derived,)
        cursor = middle.data["next"]
        assert isinstance(cursor, dict)
        last = await tool.execute(cursor,
            replace(context, step_ref="read_partial", observations=(first, middle)))
        assert last.status == "success" and last.data["next"] is None
        assert last.limitations == last.required_disclosures == (derived, "本窗包含未完整识别的图像内容。")
        assert last.reading_coverage[0].reached_end
        observations = (first, middle, last)
        citations = tuple(citation for item in observations for citation in item.citations)
        assert tuple(citation.quote or citation.interpretation for citation in citations) == tuple(
            body for body, _ in samples)
        assert citations[5].quote is None and citations[5].interpretation == samples[5][0]
        assert all(citation.interpretation is None for index, citation in enumerate(citations) if index != 5)
        assert tuple(json.loads(citation.locator)["node_path"] for citation in citations) == tuple(
            list(path) for _, path in samples)
        facts = [fact for item in observations for fact in cast(list[dict[str, Any]], item.data["numeric_facts"])]
        assert [fact["value"] for fact in facts] == ["42.5", "92.5"]
        assert all("读取覆盖仅统计解析材料，不表示原件已完整解析" in item.text for item in observations)
        assert world.calls.count("body") == len(samples) and world.guard_depth == world.metadata_depth == 0

    asyncio.run(scenario())


def test_numeric_context_does_not_expose_text_outside_returned_character_window() -> None:
    """窗边数值的解释上下文也只能来自本次返回原文，不能暗中补带未读取的后文。"""

    async def scenario() -> None:
        """边缘数值本身合法可见，真正受限的是候选旁边的原文上下文。"""
        body = "甲" * 90 + "金额123万元。" + "此为后续原文。" * 30
        world = _ReadingWorld(nodes=1, bodies=(body,))
        tool, context, runtime = _setup(world)
        result = await tool.execute({"character_limit": 100}, context)
        assert result.status == "success" and result.citations[0].quote == body[:100]
        facts = result.data["numeric_facts"]
        assert isinstance(facts, list) and len(facts) == 1 and isinstance(facts[0], dict)
        fact_context = facts[0]["source_context"]
        assert isinstance(fact_context, str) and fact_context in body[:100] and "123" in fact_context
        assert result.data["read_characters"] == 100

    asyncio.run(scenario())


@pytest.mark.parametrize("limit", (100, 16000))
@pytest.mark.parametrize("separate_node", (False, True))
def test_read_continuation_preserves_numbers_at_the_character_boundary(limit: int, separate_node: bool) -> None:
    """连续阅读不拆开完整数值；跨节点的剩余额度也不能使数值在两窗中都失去计算资格。"""
    async def scenario() -> None:
        prefix, number = "甲" * (limit - 2), "12345"
        bodies = (prefix, number + "万元。") if separate_node else (prefix + number + "万元。",)
        tool, context, _ = _setup(_ReadingWorld(nodes=len(bodies), bodies=bodies))
        first = await tool.execute({"character_limit": limit}, context)
        cursor = first.data["next"]
        assert isinstance(cursor, dict)
        second = await tool.execute(cursor, replace(context, step_ref="step_next", observations=(first,)))
        assert first.status == second.status == "success" and second.data["next"] is None
        assert "".join(item.quote or "" for item in first.citations + second.citations) == "".join(bodies)
        first_facts, second_facts = first.data["numeric_facts"], second.data["numeric_facts"]
        assert isinstance(first_facts, list) and isinstance(second_facts, list)
        assert [item["value"] for item in first_facts + second_facts if isinstance(item, dict)] == [number]
        assert all(number in (citation.quote or "") for citation in second.citations)
        assert first.data["read_characters"] == len(prefix)

    asyncio.run(scenario())


def test_small_read_target_keeps_a_complete_number_and_reports_the_actual_cursor() -> None:
    """小目标不足一个合法数值时完整返回该数值，仍保持有界且不把材料标成不可读。"""
    async def scenario() -> None:
        number = "1" * 110
        body = number + "万元。后续说明"
        tool, context, _ = _setup(_ReadingWorld(nodes=1, bodies=(body,)))
        first = await tool.execute({"character_limit": 100}, context)
        assert first.citations[0].quote == number
        facts = first.data["numeric_facts"]
        assert isinstance(facts, list) and isinstance(facts[0], dict) and facts[0]["value"] == number
        cursor = first.data["next"]
        assert isinstance(cursor, dict) and cursor["character_offset"] == len(number)
        second = await tool.execute(cursor, replace(context, step_ref="step_next", observations=(first,)))
        assert (first.citations[0].quote or "") + (second.citations[0].quote or "") == body
        resumed = await tool.execute(cursor | {"character_offset": 5},
            replace(context, step_ref="step_inside_number", observations=(first,)))
        assert resumed.citations[0].quote == number
        assert resumed.reading_coverage[0].start_character == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("extra_offset", (0, 1))
def test_read_cursor_at_or_after_material_end_is_a_recoverable_parameter_error(extra_offset: int) -> None:
    """越界续读作为工具参数拒绝返回，不抛出未分类异常或发布此前读取的部分内容。"""
    async def scenario() -> None:
        body = "说明" * 60
        tool, context, _ = _setup(_ReadingWorld(nodes=1, bodies=(body,)))
        first = await tool.execute({"character_limit": 100}, context)
        cursor = first.data["next"]
        assert isinstance(cursor, dict)
        second = await tool.execute(cursor | {"character_offset": len(body) + extra_offset},
            replace(context, step_ref="step_invalid", observations=(first,)))
        assert second.status == "rejected" and not second.citations
        recovered = await tool.execute(cursor, replace(context, step_ref="step_next", observations=(first,)))
        assert recovered.status == "success" and recovered.citations[0].quote == body[100:]

    asyncio.run(scenario())


@pytest.mark.parametrize("tampered", (False, True))
def test_table_locator_fragment_reads_its_original_structure(tampered: bool) -> None:
    """检索片段经原字节摘要核验后回到完整节点；错误片段摘要不能发布原文。"""

    async def scenario() -> None:
        body = "| 能力项 | 一级 | 二级 |\n|---|---|---|\n|能力体系|" + "完整限定条件" * 200 + "|完整要求|"
        tool, context, _ = _setup(_ReadingWorld(nodes=1, bodies=(body,), material_kind="table"))
        original = await tool.execute({}, context)
        source = original.citations[0]
        locator = json.loads(source.locator)
        raw = body.encode()
        start, end = len(body[:100].encode()), len(body[:200].encode())
        locator["byte_range"] = {"start_byte": start, "end_byte_exclusive": end}
        digest = "sha256:" + ("0" * 64 if tampered else sha256(raw[start:end]).hexdigest())
        located = replace(source, citation_id="search:1", locator=json.dumps(locator),
                          content_digest=digest, quote=None, requires_context=True)
        observed = replace(original, tool_ref="knowledge.search", citations=(located,), data={})
        if tampered:
            with pytest.raises(TaskDependencyUnavailable) as failed:
                await tool.execute({"citation_id": located.citation_id},
                    replace(context, step_ref="read_original", observations=(observed,)))
            assert type(failed.value) is TaskDependencyUnavailable
            assert failed.value.reason_code == "knowledge_integrity_failed" and not failed.value.retryable
            return
        result = await tool.execute({"citation_id": located.citation_id},
            replace(context, step_ref="read_original", observations=(observed,)))
        assert result.status == "success" and result.citations[0].quote == body
        assert not result.citations[0].requires_context
        assert result.citations[0].content_digest == source.content_digest

    asyncio.run(scenario())


def test_table_fragment_seek_returns_matching_group_and_exact_continuation() -> None:
    """命中末尾行组时直接读取该组，并保留与实际可读窗口一致的续读和覆盖位置。"""
    async def scenario() -> None:
        header = "| 能力项 | 内容 |\n|---|---|\n"
        first, last = header + "|前组|" + "前文" * 9000 + "|\n\n", header + "|目标组|完整限定条件|"
        body = first + last
        world = _ReadingWorld(nodes=1, bodies=(body,), material_kind="table")
        tool, context, _ = _setup(world)
        original = await tool.execute({}, context)
        source = original.citations[0]
        raw = body.encode()
        start = raw.index("目标组".encode())
        locator = json.loads(source.locator)
        locator["byte_range"] = {"start_byte": start, "end_byte_exclusive": start + len("目标组".encode())}
        located = replace(source, citation_id="search:late", locator=json.dumps(locator), quote=None,
            content_digest="sha256:" + sha256("目标组".encode()).hexdigest(), requires_context=True)
        result = await tool.execute({"citation_id": located.citation_id}, replace(context, step_ref="read_late",
            observations=(replace(original, tool_ref="knowledge.search", citations=(located,), data={}),)))
        assert result.status == "success" and result.citations[0].quote == last and result.data["next"] is None
        assert result.reading_coverage[0].start_character == len(first)
        assert result.data["read_characters"] == len(last)
    asyncio.run(scenario())


def _check_frame_identity(observation: TaskObservation, raw: bytes) -> None:
    """同原件的检索帧与完整阅读窗口可相互印证。授权、位置和摘要必须各自一致。"""
    first = observation.citations[0]
    binding, = observation.source_bindings
    assert isinstance(binding, DocumentSourceBinding) and first.quote
    grant = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(binding.authority_json.encode())
    material, = grant.materials
    policy = KnowledgeAclPolicyIdentityV1(material.acl_policy_ref, material.acl_policy_version,
                                          material.acl_policy_digest)
    record = KnowledgeHistoricalMaterialBindingV1(first.source_ref, first.source_version_ref,
                                                  material.material_ref, policy)
    target = KnowledgeHistoricalEvidenceBindingV1(record, 1, "CIT-01", _ref(86), "sha256:" + "e" * 64)
    group = KnowledgeDependencyGroupV1(KnowledgeScopeV1.from_canonical_bytes(grant.scope_json.encode()),
        grant.space_ref, grant.knowledge_version_ref, grant.accepted_access_revision, (target,))
    locator = json.loads(first.locator)
    span = locator["byte_range"]
    span["end_byte_exclusive"] = str(int(span["start_byte"]) + len(raw))
    found = replace(first, citation_id="query:1", locator=json.dumps(locator), quote=first.quote.removesuffix("\n\n"),
                    content_digest="sha256:" + sha256(raw).hexdigest())
    units = observation.data["units"]
    assert isinstance(units, list) and isinstance(units[0], dict)
    hit = TaskObservation(tool_ref="knowledge.search", status="success", text="原表单元", citations=(found,),
        source_bindings=(EvidenceSourceBinding.from_group(group),),
        data={"evidence_views": [{"citation_id": found.citation_id, "row_cells": units[0]["row_cells"]}]})
    for a, b in ((hit, observation), (observation, hit)):
        rows = read_rows((a, b))
        current = rows[b.citations[0].citation_id]
        assert current and current.source == b.citations[0] and not rows[a.citations[0].citation_id]
    changed = replace(group, access_revision=group.access_revision + 1)
    moved = replace(found, locator=first.locator)
    forged = replace(found, content_digest="sha256:" + "e" * 64)
    altered = replace(found, quote=first.quote.replace("866", "800").removesuffix("\n\n"))
    for bad in (replace(hit, source_bindings=(EvidenceSourceBinding.from_group(changed),)),
                replace(hit, citations=(forged,)), replace(hit, citations=(moved,)),
                replace(hit, citations=(altered,)), replace(hit, source_bindings=())):
        rows = read_rows((bad, observation, hit))
        assert not rows[first.citation_id] and not rows[found.citation_id]


def test_native_workbook_read_binds_each_value_to_its_original_row() -> None:
    """同表相邻行即使同值也各自可定位，续读半行保留原坐标和真实可见片段。"""

    async def scenario() -> None:
        frames = [table_row_bytes_v1({
            "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "4" * 64,
            "sheet": "运行", "sheet_ordinal": 1, "row_start": row, "row_end": row,
            "column_start": 1, "column_end": 3, "headers": [],
            "cells": [[f"A{row}", label, None, "General", False, 1, 1],
                      [f"B{row}", "866", "866", "General", False, 1, 1],
                      [f"C{row}", "MWh", None, "General", False, 1, 1]],
        }) for row, label in [(363, "上一班"), (364, "末班" * 60)]]
        world = _workbook(frames)
        tool, context, _ = _setup(world)
        observation = await tool.execute({}, context)
        first, last = observation.citations
        _check_frame_identity(observation, frames[0] + b"\n")
        assert [(c.sheet, c.row) for c in (first, last)] == [("运行", 363), ("运行", 364)]
        assert first.quote is not None and last.quote is not None
        assert "B364" not in first.quote and "B363" not in last.quote
        facts = observation.data["numeric_facts"]
        assert isinstance(facts, list)
        first_fact, last_fact = facts
        assert isinstance(first_fact, dict) and isinstance(last_fact, dict)
        assert [(fact["value"], fact["citation_id"]) for fact in (first_fact, last_fact)] == [
            ("866", first.citation_id), ("866", last.citation_id)]
        clipped = await tool.execute({"character_limit": 100}, context)
        cursor = clipped.data["next"]
        assert isinstance(cursor, dict)
        rest = await tool.execute({**cursor, "character_limit": 300},
                                  replace(context, step_ref="next", observations=(clipped,)))
        assert rest.citations[0].row == 364
        clipped_quote, rest_quote = clipped.citations[-1].quote, rest.citations[0].quote
        assert clipped_quote is not None and rest_quote is not None
        assert clipped_quote + rest_quote == last.quote
        only, = world.materials
        value = only.to_object()
        material = value["material"]
        assert isinstance(material, dict)
        metadata = material["metadata"]
        assert isinstance(metadata, dict) and isinstance(metadata["parent_locator"], dict)
        metadata["parent_locator"]["node_path"] = ["document", "picture", "xl", "drawings", "drawing1.xml"]
        world.materials[0] = _row("analysis_material", only.record_ref, value)
        derived = await tool.execute({}, context)
        assert derived.status == "success" and derived.data["numeric_facts"] == []
        assert [(c.sheet, c.row, c.quote, c.content_digest) for c in derived.citations] == [
            (c.sheet, c.row, c.quote, c.content_digest) for c in observation.citations]

    asyncio.run(scenario())
