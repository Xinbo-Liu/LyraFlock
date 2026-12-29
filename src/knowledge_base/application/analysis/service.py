"""资料目录定位、完整原文窗口与来源授权；阅读不依赖检索切片，不管理任务或模型调用。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import batched

from agent_contracts.knowledge.analysis import (
    AcceptedKnowledgeActorV1,
    FrozenKnowledgeAnalysisAccessSnapshotV1,
    FrozenKnowledgeAnalysisMaterialV1,
    KnowledgeAnalysisFailure,
    KnowledgeAnalysisFailureCode,
    KnowledgeAnalysisRangeV1,
    KnowledgeDocumentWindowV1,
    knowledge_analysis_range_inventory_v1,
)
from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
    knowledge_scope_accessible_v1,
    knowledge_scope_managed_v1,
)
from agent_contracts.knowledge.documents import (
    DocumentSelection,
    DocumentSelectionReason,
    DocumentSourceChoice,
    normalized_document_name,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    KnowledgeReadUnavailable,
    canonical_json_bytes_v1,
    require_uuidv7_v1,
)
from agent_contracts.knowledge.purpose import KnowledgeUsePolicyV1
from agent_contracts.knowledge.query_request import MAX_SELECTED_SOURCE_REFS_V1
from agent_contracts.observability.knowledge_read import measure_knowledge_read
from knowledge_base.application.analysis.catalog_facts import (
    analysis_integer_v1,
    analysis_object_v1,
    analysis_text_v1,
    freeze_analysis_material_v1,
    verify_analysis_documents_v1,
    verify_analysis_header_v1,
    verify_frozen_material_record_v1,
)
from knowledge_base.application.analysis.document_reading import document_material_ranges_v1, document_text_window_v1
from knowledge_base.application.query.authorization import knowledge_policy_allows_actor_v1, query_utc_v1
from knowledge_base.application.query.core import _boottime_ns
from knowledge_base.application.query.relations import query_canonical_policy_v1
from knowledge_base.domain.analysis.documents import document_filename_matches, match_document_names
from knowledge_base.domain.analysis.models import analysis_query_failure_v1
from knowledge_base.domain.query.models import KnowledgeQueryFailure
from knowledge_base.ports.analysis import (
    AnalysisCatalogPort,
    AnalysisCatalogSessionPort,
    AnalysisContentReaderPort,
    AnalysisMaterialCursorV1,
)
from knowledge_base.ports.query import QueryEntryVerificationPort


class _DocumentVersionChanged(Exception):
    """目录名称绑定的来源版本在冻结前变化，调用方必须重新定位文件。"""


class KnowledgeAnalysisServiceV1:
    """核验安装与目录，固定原文件及版本范围；每次读取和采用仍核当前来源权限。"""

    def __init__(
        self,
        *,
        use_policy: KnowledgeUsePolicyV1,
        catalog: AnalysisCatalogPort,
        verification: QueryEntryVerificationPort,
        content: AnalysisContentReaderPort,
        boottime_ns: Callable[[], int] = _boottime_ns,
        utc_now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if type(use_policy) is not KnowledgeUsePolicyV1:
            raise TypeError("knowledge analysis requires a trusted use policy")
        self._use_policy = use_policy
        self._catalog = catalog
        self._verification = verification
        self._content = content
        self._boottime = boottime_ns
        self._utc_now = utc_now

    def _require_use_context(self, scope: KnowledgeScopeV1) -> None:
        """资料读取和原授权恢复均受同一装配用途限制。"""
        if not self._use_policy.allows(scope.use_context):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.PERMISSION_DENIED)

    @asynccontextmanager
    async def _call(self, deadline: int) -> AsyncIterator[None]:
        """原截止覆盖准入和清理；取消继续由调用者的生命周期处理。"""
        remaining = (deadline - self._boottime()) / 1_000_000_000
        if remaining <= 0:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED)
        try:
            async with asyncio.timeout(remaining):
                yield
                if self._boottime() >= deadline:
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED)
        except TimeoutError as error:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED) from error
        except KnowledgeQueryFailure as error:
            raise analysis_query_failure_v1(error) from error
        except KnowledgeReadUnavailable as error:
            code = (KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED if error.timed_out
                    else KnowledgeAnalysisFailureCode.UNAVAILABLE)
            raise KnowledgeAnalysisFailure(code) from error
        except (KnowledgeContractError, UnicodeError) as error:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED) from error

    async def describe_documents(
        self,
        *,
        scope: KnowledgeScopeV1,
        snapshot: CurrentUserAccessSnapshotV1,
        source_refs: tuple[str, ...],
        deadline_boottime_ns: int,
        expected_space_ref: str | None = None,
        canonical_document_refs: tuple[str, ...] = (),
        source_version_refs: tuple[str, ...] = (),
    ) -> tuple[DocumentSourceChoice, ...]:
        """按选件或原版本回读目录与当前 ACL；不冻结材料、枚举原文范围或形成正文读取权。"""
        if type(source_refs) is tuple and not source_refs:
            if (type(canonical_document_refs) is not tuple or canonical_document_refs
                    or type(source_version_refs) is not tuple or source_version_refs):
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
            return ()
        return await self.list_documents(scope=scope, snapshot=snapshot, source_refs=source_refs,
                                         deadline_boottime_ns=deadline_boottime_ns,
                                         expected_space_ref=expected_space_ref,
                                         canonical_document_refs=canonical_document_refs,
                                         source_version_refs=source_version_refs)

    async def list_documents(
        self, *, scope: KnowledgeScopeV1, snapshot: CurrentUserAccessSnapshotV1,
        source_refs: tuple[str, ...], deadline_boottime_ns: int, expected_space_ref: str | None = None,
        name: str = "",
        canonical_document_refs: tuple[str, ...] = (),
        source_version_refs: tuple[str, ...] = (),
    ) -> tuple[DocumentSourceChoice, ...]:
        """任务目录可先枚举授权来源；空选件只用于有限目录，绝不授予全库原文读取。"""
        self._require_use_context(scope)
        if (type(source_refs) is not tuple or len(source_refs) > MAX_SELECTED_SOURCE_REFS_V1
                or source_refs != tuple(sorted(set(source_refs)))):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        for reference in source_refs:
            require_uuidv7_v1(reference, field_name="source_ref")
        if (type(source_version_refs) is not tuple or len(source_version_refs) > 50
                or source_version_refs != tuple(sorted(set(source_version_refs)))
                or source_version_refs and (not source_refs or name)):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        for reference in source_version_refs:
            require_uuidv7_v1(reference, field_name="source_version_ref")
        if (
            type(canonical_document_refs) is not tuple
            or canonical_document_refs != tuple(sorted(set(canonical_document_refs)))
            or canonical_document_refs and not source_refs
        ):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        for reference in canonical_document_refs:
            require_uuidv7_v1(reference, field_name="canonical_document_ref")
        normalized_name = normalized_document_name(name)
        async with self._call(deadline_boottime_ns):
            await self._verification.verify(scope, deadline_boottime_ns=deadline_boottime_ns)
        async with (self._call(deadline_boottime_ns),
                    self._catalog.session(deadline_boottime_ns=deadline_boottime_ns) as session):
            choices = await session.document_candidates(
                scope=scope, name=normalized_name if normalized_name or not source_refs else None,
                source_refs=source_refs, source_version_refs=source_version_refs)
            if source_refs and any(item.source_ref not in source_refs for item in choices):
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
            if source_version_refs and any(item.source_version_ref not in source_version_refs for item in choices):
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
            if len(choices) > 50:
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.TOO_BROAD)
            requested_documents = set(canonical_document_refs)
            if requested_documents and not requested_documents <= {
                reference for choice in choices for reference in choice.canonical_document_refs
            }:
                # 原目录身份不再存在时不能退回来源默认策略，也不能按同名新文件重新定位。
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.UNAVAILABLE)
            visible = []
            for choice in choices:
                if requested_documents:
                    original_refs = tuple(ref for ref in choice.canonical_document_refs if ref in requested_documents)
                    if not original_refs:
                        continue
                    choice = replace(choice, canonical_document_refs=original_refs)
                authorized = await self._document_choice_material_refs(
                    session=session, scope=scope, snapshot=snapshot, choice=choice,
                    canonical_document_refs=choice.canonical_document_refs
                    if normalized_name or requested_documents else (), expected_space_ref=expected_space_ref)
                if authorized is not None:
                    material_refs, revision, version_ref = authorized
                    visible.append(replace(choice, material_refs=material_refs, access_revision=revision,
                                           knowledge_version_ref=version_ref))
        # 名称匹配层只在已授权候选上选择；拒权全名不能遮蔽可读的前缀文件。
        return match_document_names(normalized_name, tuple(visible)) if normalized_name else tuple(visible)

    async def _document_choice_material_refs(
        self,
        *,
        session: AnalysisCatalogSessionPort,
        scope: KnowledgeScopeV1,
        snapshot: CurrentUserAccessSnapshotV1,
        choice: DocumentSourceChoice,
        canonical_document_refs: tuple[str, ...],
        expected_space_ref: str | None = None,
    ) -> tuple[tuple[str, ...], int, str | None] | None:
        """只返回本次通过完整策略裁决的实际材料身份；目录可见性不能替代执行冻结与 guard。"""
        if not choice.readable:
            return None
        page = await session.document_policies(
            scope=scope,
            source_version_ref=choice.source_version_ref,
            canonical_document_refs=canonical_document_refs,
        )
        if expected_space_ref is not None and page.space_ref != expected_space_ref:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        if not page.records or len(page.records) > 50:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        if type(page.material_refs) is not tuple or page.material_refs != tuple(sorted(set(page.material_refs))):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        if type(page.access_revision) is not int or page.access_revision < 1:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        if page.knowledge_version_ref is not None:
            require_uuidv7_v1(page.knowledge_version_ref, field_name="knowledge_version_ref")
        elif choice.published:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        for reference in page.material_refs:
            require_uuidv7_v1(reference, field_name="material_ref")
        actor = AcceptedKnowledgeActorV1.from_snapshot(snapshot, now=page.observed_at)
        allowed = all(
            knowledge_policy_allows_actor_v1(
                query_canonical_policy_v1(policy.to_object(), space_ref=page.space_ref),
                space_ref=page.space_ref,
                scope=scope,
                actor=actor,
                effective_time=page.observed_at,
            )
            for policy in page.records
        )
        return (page.material_refs, page.access_revision, page.knowledge_version_ref) if allowed else None

    async def resolve_documents(
        self,
        *,
        scope: KnowledgeScopeV1,
        snapshot: CurrentUserAccessSnapshotV1,
        names: tuple[str, ...],
        source_refs: tuple[str, ...],
        deadline_boottime_ns: int,
    ) -> DocumentSelection:
        """在已授权目录内定位名称并冻结真实文档；未获权候选不影响名称匹配层。"""
        self._require_use_context(scope)
        if (len(names) > 50 or len(source_refs) > MAX_SELECTED_SOURCE_REFS_V1
                or source_refs != tuple(sorted(set(source_refs)))):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        if not names and not source_refs:
            return DocumentSelection(DocumentSelectionReason.TARGET_REQUIRED)
        async with self._call(deadline_boottime_ns):
            await self._verification.verify(scope, deadline_boottime_ns=deadline_boottime_ns)
        groups: list[tuple[DocumentSourceChoice, ...]] = []
        authorities: dict[tuple[str, str], FrozenKnowledgeAnalysisAccessSnapshotV1] = {}
        for name in tuple(dict.fromkeys(names)) or (None,):
            async with (
                self._call(deadline_boottime_ns),
                self._catalog.session(deadline_boottime_ns=deadline_boottime_ns) as session,
            ):
                rows = await session.document_candidates(
                    scope=scope,
                    name=None if name is None else normalized_document_name(name),
                    source_refs=source_refs,
                )
                if len(rows) > 50:
                    return DocumentSelection(DocumentSelectionReason.TOO_BROAD)
                if source_refs and name is None and {item.source_ref for item in rows} != set(source_refs):
                    return DocumentSelection(DocumentSelectionReason.NOT_FOUND)
                readable = []
                denied = False
                for item in rows:
                    directory_authorization = await self._document_choice_material_refs(
                        session=session, scope=scope, snapshot=snapshot, choice=item,
                        canonical_document_refs=item.canonical_document_refs if name is not None else (),
                    )
                    if directory_authorization is not None:
                        material_refs, revision, version_ref = directory_authorization
                        readable.append(replace(item, material_refs=material_refs, access_revision=revision,
                                                knowledge_version_ref=version_ref))
                    else:
                        denied = True
            # 库内候选保留所有有限匹配层，身份权限先于名称优先级；只冻结实际采用层。
            matches = tuple(readable) if name is None else match_document_names(name, tuple(readable))
            published_sources = {item.source_ref for item in matches if item.published}
            unique = {
                (item.source_ref, item.source_version_ref): item
                for item in matches if item.published or item.source_ref not in published_sources
            }
            matches = tuple(unique[key] for key in sorted(unique))
            if not matches:
                if denied:
                    reason = DocumentSelectionReason.PERMISSION_DENIED
                elif source_refs and names:
                    reason = DocumentSelectionReason.SELECTION_CONFLICT
                else:
                    reason = DocumentSelectionReason.NOT_FOUND
                return DocumentSelection(reason)
            if name is not None and len({item.source_ref for item in matches}) != len(matches):
                return DocumentSelection(DocumentSelectionReason.FILE_IDENTITY_AMBIGUOUS)
            visible: list[DocumentSourceChoice] = []
            unpublished: list[DocumentSourceChoice] = []
            for item in matches:
                # 原文件名命中多个真实文档时，现有来源选件不能区分它们，不能悄悄合并读取。
                if (
                    name is not None
                    and len(item.canonical_document_refs) > 1
                    and any(document_filename_matches(name, filename) for filename in item.original_filenames)
                ):
                    return DocumentSelection(DocumentSelectionReason.FILE_IDENTITY_AMBIGUOUS)
                if name is not None and not item.canonical_document_refs:
                    unpublished.append(item)
                    continue
                try:
                    authority = await self.freeze_analysis(
                        scope=scope,
                        snapshot=snapshot,
                        source_refs=(item.source_ref,),
                        deadline_boottime_ns=deadline_boottime_ns,
                        canonical_document_refs=item.canonical_document_refs if name is not None else None,
                        expected_source_versions=((item.source_ref, item.source_version_ref),),
                    )
                except _DocumentVersionChanged:
                    if item.published:
                        return DocumentSelection(DocumentSelectionReason.VERSION_CHANGED)
                    unpublished.append(item)
                    continue
                except KnowledgeAnalysisFailure as error:
                    if error.code in {
                        KnowledgeAnalysisFailureCode.PERMISSION_DENIED,
                        KnowledgeAnalysisFailureCode.REVOKED,
                    }:
                        denied = True
                        continue
                    if error.code is KnowledgeAnalysisFailureCode.NOT_PUBLISHED:
                        unpublished.append(item)
                        continue
                    raise
                if (item.knowledge_version_ref is not None
                        and item.knowledge_version_ref != authority.knowledge_version_ref):
                    return DocumentSelection(DocumentSelectionReason.VERSION_CHANGED)
                versions = {material.source_version_ref for material in authority.materials}
                if len(versions) != 1:
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                documents = tuple(sorted({material.canonical_document_ref for material in authority.materials}))
                visible.append(
                    replace(
                        item, source_version_ref=next(iter(versions)), published=True, canonical_document_refs=documents
                    )
                )
                authorities[item.source_ref, item.source_version_ref] = authority
            authorized = tuple(sorted(
                (*visible, *unpublished), key=lambda item: (item.source_ref, item.source_version_ref),
            ))
            if name is None and denied:
                return DocumentSelection(DocumentSelectionReason.PERMISSION_DENIED)
            if len(authorized) > 20 and (unpublished or (name is not None and len(authorized) > 1)):
                return DocumentSelection(DocumentSelectionReason.TOO_BROAD)
            if name is not None and len(authorized) > 1:
                return DocumentSelection(DocumentSelectionReason.AMBIGUOUS, authorized)
            if unpublished:
                return DocumentSelection(DocumentSelectionReason.NOT_PUBLISHED, authorized)
            if not visible:
                return DocumentSelection(
                    DocumentSelectionReason.PERMISSION_DENIED if denied else (DocumentSelectionReason.NOT_FOUND)
                )
            groups.append(tuple(visible))
        chosen: dict[tuple[str, str], DocumentSourceChoice] = {}
        for group in groups:
            for item in group:
                key = (item.source_ref, item.source_version_ref)
                previous = chosen.get(key)
                if previous is None:
                    chosen[key] = item
                    continue
                chosen[key] = replace(
                    previous,
                    canonical_document_refs=tuple(
                        sorted(set(previous.canonical_document_refs) | set(item.canonical_document_refs))
                    ),
                    original_filenames=tuple(sorted(set(previous.original_filenames) | set(item.original_filenames))),
                )
        choices = tuple(chosen[key] for key in sorted(chosen))
        selected_documents = tuple(sorted({ref for item in choices for ref in item.canonical_document_refs}))
        single_authority = (
            authorities[choices[0].source_ref, choices[0].source_version_ref] if len(choices) == 1 else None
        )
        if single_authority is not None and {item.canonical_document_ref for item in single_authority.materials} != set(
            selected_documents
        ):
            single_authority = None
        try:
            authority = (
                single_authority
                if single_authority is not None
                else await self.freeze_analysis(
                    scope=scope,
                    snapshot=snapshot,
                    source_refs=tuple(sorted({item.source_ref for item in choices})),
                    deadline_boottime_ns=deadline_boottime_ns,
                    canonical_document_refs=selected_documents,
                    expected_source_versions=tuple((item.source_ref, item.source_version_ref) for item in choices),
                )
            )
        except _DocumentVersionChanged:
            return DocumentSelection(DocumentSelectionReason.VERSION_CHANGED)
        if any(
            item.knowledge_version_ref is not None and item.knowledge_version_ref != authority.knowledge_version_ref
            for item in choices
        ) or {
            (item.source_ref, item.source_version_ref, document)
            for item in choices
            for document in item.canonical_document_refs
        } != {(item.source_ref, item.source_version_ref, item.canonical_document_ref) for item in authority.materials}:
            return DocumentSelection(DocumentSelectionReason.VERSION_CHANGED)
        return DocumentSelection(DocumentSelectionReason.MATCHED, choices, authority)

    async def freeze_analysis(
        self,
        *,
        scope: KnowledgeScopeV1,
        snapshot: CurrentUserAccessSnapshotV1,
        source_refs: tuple[str, ...],
        deadline_boottime_ns: int,
        canonical_document_refs: tuple[str, ...] | None = None,
        expected_source_versions: tuple[tuple[str, str], ...] | None = None,
    ) -> FrozenKnowledgeAnalysisAccessSnapshotV1:
        """当前权限通过后冻结选定来源或真实文档的材料；最终采用另核明确撤权竞态。"""
        self._require_use_context(scope)
        if (not 1 <= len(source_refs) <= MAX_SELECTED_SOURCE_REFS_V1
                or source_refs != tuple(sorted(set(source_refs)))):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        for reference in source_refs:
            require_uuidv7_v1(reference, field_name="source_ref")
        if canonical_document_refs is not None:
            if not canonical_document_refs or canonical_document_refs != tuple(sorted(set(canonical_document_refs))):
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
            for ref in canonical_document_refs:
                require_uuidv7_v1(ref, field_name="canonical_document_ref")
        async with self._call(deadline_boottime_ns):
            await self._verification.verify(scope, deadline_boottime_ns=deadline_boottime_ns)
            async with self._catalog.session(deadline_boottime_ns=deadline_boottime_ns) as session:
                header = (await session.header(scope=scope, source_refs=source_refs)).to_object()
                manifest = analysis_object_v1(header.get("manifest"))
                freshness = analysis_object_v1(header.get("freshness"))
                space = analysis_text_v1(manifest, "space_ref")
                version = analysis_text_v1(manifest, "knowledge_version_ref")
                verify_analysis_header_v1(header, space_ref=space, version_ref=version)
                observed = query_utc_v1(header.get("observed_at"))
                revision = analysis_integer_v1(header.get("access_revision"), minimum=1)
                try:
                    actor = AcceptedKnowledgeActorV1.from_snapshot(snapshot, now=observed)
                except KnowledgeContractError as error:
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.PERMISSION_DENIED) from error
                selected = header.get("selected_source_versions")
                if not isinstance(selected, list):
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                sources = sorted(
                    (
                        analysis_text_v1(analysis_object_v1(item), "source_ref"),
                        analysis_text_v1(analysis_object_v1(item), "source_version_ref"),
                    )
                    for item in selected
                )
                if (tuple(sorted({item[0] for item in sources})) != source_refs
                        or len({item[1] for item in sources}) != len(sources)):
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                if expected_source_versions is not None:
                    if (not expected_source_versions
                            or expected_source_versions != tuple(sorted(set(expected_source_versions)))
                            or tuple(sorted({item[0] for item in expected_source_versions})) != source_refs):
                        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                    if not set(expected_source_versions) <= set(sources):
                        raise _DocumentVersionChanged
                    # 完整封存集合已核验；具名读取只冻结命中的版本，其他补充版本保持原身份。
                    sources = list(expected_source_versions)
                materials: list[FrozenKnowledgeAnalysisMaterialV1] = []
                for source_ref, source_version in sources:
                    cursor: AnalysisMaterialCursorV1 | None = None
                    source_count = 0
                    while True:
                        page = await session.material_page(
                            knowledge_version_ref=version,
                            source_version_refs=(source_version,),
                            after=cursor,
                        )
                        for record in page:
                            raw_material = analysis_object_v1(record.to_object().get("material"))
                            document_ref = analysis_text_v1(raw_material, "canonical_document_ref")
                            metadata = analysis_object_v1(raw_material.get("metadata"))
                            parent = analysis_object_v1(metadata.get("parent_locator"))
                            next_cursor = AnalysisMaterialCursorV1(
                                source_ref,
                                source_version,
                                document_ref,
                                analysis_integer_v1(parent.get("node_ordinal"), minimum=1),
                                record.record_ref,
                            )
                            if cursor is not None and self._cursor_key(next_cursor) <= self._cursor_key(cursor):
                                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                            cursor = next_cursor
                            # 分页仍遍历发布目录，但只有明确选中的完整文档参与 ACL、库存及后续读取。
                            if canonical_document_refs is not None and document_ref not in canonical_document_refs:
                                continue
                            material = freeze_analysis_material_v1(
                                record,
                                space_ref=space,
                                scope=scope,
                                actor=actor,
                                observed_at=observed,
                                access_revision=revision,
                                ordinal=len(materials),
                            )
                            if (material.source_ref, material.source_version_ref) != (source_ref, source_version):
                                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                            if self._material_cursor(material) != next_cursor:
                                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                            materials.append(material)
                            source_count += 1
                        if len(page) < 20:
                            break
                    if source_count == 0:
                        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                frozen_materials = tuple(materials)
                if canonical_document_refs is not None and {
                    item.canonical_document_ref for item in frozen_materials
                } != set(canonical_document_refs):
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                verify_analysis_documents_v1(frozen_materials)
                ranges = document_material_ranges_v1(frozen_materials)
                inventory, count = knowledge_analysis_range_inventory_v1(ranges)
                authority = FrozenKnowledgeAnalysisAccessSnapshotV1(
                    scope_json=scope.canonical_bytes().decode("utf-8"),
                    space_ref=space,
                    knowledge_version_ref=version,
                    attempt_ref=analysis_text_v1(header, "attempt_ref"),
                    retrieval_manifest_ref=analysis_text_v1(manifest, "retrieval_manifest_ref"),
                    retrieval_manifest_digest=analysis_text_v1(header, "manifest_digest"),
                    freshness_snapshot_ref=analysis_text_v1(freshness, "freshness_snapshot_ref"),
                    freshness_snapshot_digest=analysis_text_v1(header, "freshness_digest"),
                    source_version_universe_digest=analysis_text_v1(freshness, "source_version_universe_digest"),
                    accepted_access_revision=revision,
                    authorized_at=observed,
                    actor=actor,
                    materials=frozen_materials,
                    original_range_inventory_digest=inventory,
                    original_range_count=count,
                )
            # 完整目录事务先结束，再另持短保护核对撤回状态。
            async with self.guard_analysis_adoption(authority=authority, deadline_boottime_ns=deadline_boottime_ns):
                pass
            return authority

    @staticmethod
    def _material_cursor(material: FrozenKnowledgeAnalysisMaterialV1) -> AnalysisMaterialCursorV1:
        parent = analysis_object_v1(json.loads(material.material_metadata_json)["parent_locator"])
        return AnalysisMaterialCursorV1(
            material.source_ref,
            material.source_version_ref,
            material.canonical_document_ref,
            analysis_integer_v1(parent.get("node_ordinal"), minimum=1),
            material.material_ref,
        )

    @staticmethod
    def _cursor_key(cursor: AnalysisMaterialCursorV1) -> tuple[object, ...]:
        return (
            cursor.source_ref,
            cursor.source_version_ref,
            cursor.canonical_document_ref,
            cursor.node_ordinal,
            cursor.material_ref,
        )

    async def analysis_ranges(
        self, *, authority: FrozenKnowledgeAnalysisAccessSnapshotV1, deadline_boottime_ns: int,
    ) -> AsyncIterator[KnowledgeAnalysisRangeV1]:
        """按原解析节点交付完整阅读目录，原文覆盖不依赖检索切片。"""
        async with self._call(deadline_boottime_ns):
            async with self.guard_analysis_adoption(authority=authority, deadline_boottime_ns=deadline_boottime_ns):
                pass
            ranges = document_material_ranges_v1(authority.materials)
        for item in ranges:
            if self._boottime() >= deadline_boottime_ns:
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED)
            yield item

    async def read_document_window(
        self, *, authority: FrozenKnowledgeAnalysisAccessSnapshotV1, original_range: KnowledgeAnalysisRangeV1,
        character_start: int, character_limit: int, deadline_boottime_ns: int,
        content_anchor: tuple[int, int, str] | None = None,
    ) -> KnowledgeDocumentWindowV1:
        """单原范围读取复用窗口交付边界，读取前后均核冻结授权与撤回事实。"""
        windows = await self.read_document_windows(
            authority=authority, original_ranges=(original_range,),
            character_start=character_start, character_limit=character_limit,
            deadline_boottime_ns=deadline_boottime_ns, content_anchor=content_anchor,
        )
        return windows[0]

    async def read_document_windows(
        self, *, authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        original_ranges: tuple[KnowledgeAnalysisRangeV1, ...],
        character_start: int, character_limit: int, deadline_boottime_ns: int,
        current_access: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]] | None = None,
        content_anchor: tuple[int, int, str] | None = None,
    ) -> tuple[KnowledgeDocumentWindowV1, ...]:
        """按一个有界窗口核身份、读正文并重新核权；完整交付前不向调用方产出半窗。"""
        materials = {item.material_ref: item for item in authority.materials}
        refs = tuple(item.material_ref for item in original_ranges)
        if (
            not original_ranges or len(set(refs)) != len(refs)
            or type(character_start) is not int or character_start < 0
            or type(character_limit) is not int or character_limit < 1
            or any(ref not in materials for ref in refs)
            or any(original != materials[original.material_ref].document_range
                   for original in original_ranges)
        ):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        async with self._call(deadline_boottime_ns):
            windows: list[KnowledgeDocumentWindowV1] = []
            visited: list[str] = []
            remaining = character_limit
            stopped = False
            # 单个字符窗口可跨越多个元数据批次；每批在独立短事务中读取。
            for batch in batched(original_ranges, 20):
                batch_refs = tuple(original.material_ref for original in batch)
                # 读取前核验本批材料；字符窗口结束即停止批次读取。
                await self._guard_reading_window(authority, batch_refs, deadline_boottime_ns, current_access)
                async with self._catalog.session(deadline_boottime_ns=deadline_boottime_ns) as session:
                    header = (await session.frozen_header(authority)).to_object()
                    verify_analysis_header_v1(
                        header, space_ref=authority.space_ref, version_ref=authority.knowledge_version_ref)
                    records = await session.report_materials(authority=authority, material_refs=batch_refs)
                    if len(records) != len(batch_refs) or {record.record_ref for record in records} != set(batch_refs):
                        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                    versions = {
                        record.record_ref: verify_frozen_material_record_v1(materials[record.record_ref], record)
                        for record in records}
                for original in batch:
                    version = versions[original.material_ref]
                    with measure_knowledge_read("body_read"):
                        raw = await self._content.read_analysis_unit(
                            authority=authority, original_range=original, deadline_boottime_ns=deadline_boottime_ns,
                        )
                    visited.append(original.material_ref)
                    unit = document_text_window_v1(
                        material=materials[original.material_ref], original_range=original, raw=raw,
                        source_label=analysis_text_v1(version, "citation_source_label"),
                        version_label=analysis_text_v1(version, "citation_version_label"),
                        character_start=character_start if not windows else 0, character_limit=remaining,
                        content_anchor=content_anchor if not windows else None,
                    )
                    if windows and len(unit.text) > remaining:
                        # 后续单元的完整数值超出剩余目标时，保留其起点供下一窗口读取。
                        stopped = True
                        break
                    windows.append(unit)
                    remaining -= len(unit.text)
                    if remaining <= 0 or (unit.text and unit.character_start + len(unit.text) < unit.total_characters):
                        stopped = True
                        break
                if stopped:
                    break
            # 元数据事务已结束；正文 I/O 不持锁，交付前以新身份快照重核所有已触及材料。
            await self._guard_reading_window(authority, tuple(visited), deadline_boottime_ns, current_access)
            return tuple(windows)

    async def _guard_reading_window(
        self, authority: FrozenKnowledgeAnalysisAccessSnapshotV1, material_refs: tuple[str, ...],
        deadline: int, current_access: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]] | None,
    ) -> None:
        """当前读者的身份仅用于本次窗口；没有读者端口的内部采用仍核原冻结授权。"""
        guard = (
            self.guard_analysis_adoption(authority=authority, deadline_boottime_ns=deadline)
            if current_access is None else self.guard_analysis_report(
                authority=authority, snapshot=await current_access(), material_refs=material_refs,
                deadline_boottime_ns=deadline,
            )
        )
        async with guard:
            pass

    def guard_analysis_adoption(
        self,
        *,
        authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        deadline_boottime_ns: int,
    ) -> AbstractAsyncContextManager[KnowledgeCallerDeadlineV1]:
        """按冻结执行授权核原版本与撤回事实，交付短时保护；不消费当前登录快照。"""
        return self._guard_authority(authority=authority, deadline_boottime_ns=deadline_boottime_ns)

    @asynccontextmanager
    async def _guard_authority(
        self,
        *,
        authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        deadline_boottime_ns: int,
        snapshot: CurrentUserAccessSnapshotV1 | None = None,
        report_material_refs: tuple[str, ...] | None = None,
    ) -> AsyncIterator[KnowledgeCallerDeadlineV1]:
        """在短时空间锁内核原授权与撤回事实，并按需核对当前主体和所读材料的访问许可。"""
        scope = KnowledgeScopeV1.from_canonical_bytes(authority.scope_json.encode("utf-8"))
        self._require_use_context(scope)
        deadline = min(deadline_boottime_ns, self._boottime() + 3_000_000_000)
        async with (
            self._call(deadline),
            self._catalog.adoption_guard(
                authority=authority,
                deadline_boottime_ns=deadline,
                report_material_refs=report_material_refs,
            ) as records,
        ):
            if len(records) != 1:
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
            row = records[0].to_object()
            status = row.get("status")
            if status == "revoked":
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.REVOKED)
            if status == "unavailable":
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.UNAVAILABLE)
            observed = query_utc_v1(row.get("observed_at"))
            if status != "guarded" or observed < authority.authorized_at:
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
            license_expiry = authority.license_expires_at
            if license_expiry is not None and (observed >= license_expiry or self._utc_now() >= license_expiry):
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.REVOKED)
            changes = row.get("policy_changes")
            if not isinstance(changes, list):
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
            current_revision = analysis_integer_v1(row.get("access_revision"), minimum=1)
            if current_revision < authority.accepted_access_revision:
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
            # 同一来源变更可覆盖多个材料；每份材料各自按访问修订推进。
            previous_by_material = {
                item.material_ref: authority.accepted_access_revision for item in authority.materials}
            for value in changes:
                change = analysis_object_v1(value)
                revision = analysis_integer_v1(change.get("access_revision"), minimum=1)
                material_ref = analysis_text_v1(change, "material_ref")
                if (material_ref not in previous_by_material
                        or not previous_by_material[material_ref] < revision <= current_revision):
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                previous_by_material[material_ref] = revision
                effective = query_utc_v1(change.get("effective_at"))
                if effective > observed:
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                policy = query_canonical_policy_v1(
                    analysis_object_v1(change.get("policy")), space_ref=authority.space_ref
                )
                if not knowledge_policy_allows_actor_v1(
                    policy,
                    space_ref=authority.space_ref,
                    scope=scope,
                    actor=authority.actor,
                    effective_time=max(effective, authority.authorized_at),
                ):
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.REVOKED)
                next_assignment = change.get("next_assignment_at")
                if next_assignment is not None and query_utc_v1(next_assignment) < effective:
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                interval_end = observed if next_assignment is None else min(observed, query_utc_v1(next_assignment))
                expiry = policy.get("expires_at")
                if expiry is not None and not knowledge_scope_managed_v1(
                    scope, authority.actor.organization_context_ref, authority.actor.effective_scope_refs,
                ):
                    expires_at = query_utc_v1(expiry)
                    still_assigned = next_assignment is None or query_utc_v1(next_assignment) > observed
                    if effective < expires_at and (
                        expires_at <= interval_end if still_assigned else expires_at < interval_end
                    ):
                        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.REVOKED)
            report_expiry = None
            if snapshot is not None:
                report_expiry = self._authorize_report_at_guard(
                    authority=authority,
                    snapshot=snapshot,
                    material_refs=report_material_refs,
                    context=row,
                    observed_at=observed,
                )
            remaining = (deadline - self._boottime()) / 1_000_000_000
            if remaining <= 0:
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED)
            commit_by = self._utc_now() + timedelta(seconds=remaining)
            if license_expiry is not None:
                commit_by = min(commit_by, license_expiry)
            if report_expiry is not None:
                commit_by = min(commit_by, report_expiry)
            yield KnowledgeCallerDeadlineV1(commit_by, deadline)
            if license_expiry is not None and self._utc_now() >= license_expiry:
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.REVOKED)
            if report_expiry is not None and self._utc_now() >= report_expiry:
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.PERMISSION_DENIED)

    def guard_analysis_report(
        self,
        *,
        authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        snapshot: CurrentUserAccessSnapshotV1,
        material_refs: tuple[str, ...],
        deadline_boottime_ns: int,
    ) -> AbstractAsyncContextManager[KnowledgeCallerDeadlineV1]:
        """在短时空间保护内核当前主体及指定原材料的访问许可；全部权限记录在同一目录事务内分块读取。"""
        if type(material_refs) is not tuple or not material_refs or len(set(material_refs)) != len(material_refs):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        if not set(material_refs) <= {item.material_ref for item in authority.materials}:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        return self._guard_authority(
            authority=authority,
            deadline_boottime_ns=deadline_boottime_ns,
            snapshot=snapshot,
            report_material_refs=material_refs,
        )

    def _authorize_report_at_guard(
        self,
        *,
        authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        snapshot: CurrentUserAccessSnapshotV1,
        material_refs: tuple[str, ...] | None,
        context: Mapping[str, object],
        observed_at: datetime,
    ) -> datetime:
        """PG 保护内的当前目录决定本次读取；自然角色变化不改写任务的原授权。"""
        try:
            actor = AcceptedKnowledgeActorV1.from_snapshot(snapshot, now=max(observed_at, self._utc_now()))
        except KnowledgeContractError as error:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.PERMISSION_DENIED) from error
        scope = KnowledgeScopeV1.from_canonical_bytes(authority.scope_json.encode("utf-8"))
        if (
            actor.identity_source != authority.actor.identity_source
            or actor.user_account_ref != authority.actor.user_account_ref
            or not knowledge_scope_accessible_v1(scope, actor.organization_context_ref, actor.effective_scope_refs)
        ):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.PERMISSION_DENIED)
        policies = context.get("report_policies")
        if material_refs is None or not isinstance(policies, list) or len(policies) != len(material_refs):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        seen: set[str] = set()
        policies_by_content: dict[bytes, dict[str, object]] = {}
        expiry = snapshot.expires_at
        if authority.license_expires_at is not None:
            expiry = min(expiry, authority.license_expires_at)
        for value in policies:
            row = analysis_object_v1(value)
            ref = analysis_text_v1(row, "material_ref")
            binding = analysis_object_v1(row.get("binding"))
            policy = query_canonical_policy_v1(analysis_object_v1(row.get("policy")), space_ref=authority.space_ref)
            if (
                ref in seen
                or ref not in material_refs
                or binding.get("material_ref") != ref
                or binding.get("acl_policy_ref") != policy.get("acl_policy_ref")
                or binding.get("acl_policy_version") != policy.get("policy_version")
                or analysis_integer_v1(binding.get("effective_access_revision"), minimum=1)
                > analysis_integer_v1(context.get("access_revision"), minimum=1)
            ):
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
            seen.add(ref)
            policies_by_content.setdefault(canonical_json_bytes_v1(policy), policy)
        # 同一保护事务、主体和观测时刻下，相同完整策略只裁决一次；每份材料的绑定仍逐项核验。
        for policy in policies_by_content.values():
            if not knowledge_policy_allows_actor_v1(
                policy,
                space_ref=authority.space_ref,
                scope=scope,
                actor=actor,
                effective_time=observed_at,
            ):
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.PERMISSION_DENIED)
            if policy.get("expires_at") is not None and not knowledge_scope_managed_v1(
                scope, actor.organization_context_ref, actor.effective_scope_refs,
            ):
                expiry = min(expiry, query_utc_v1(policy["expires_at"]))
        return expiry
