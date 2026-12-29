"""从当前授权的分析材料准备评测证据；保留实际分段、原文位置和未读游标。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Literal

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeScopeV1
from agent_contracts.knowledge.evidence import BusinessTimeContextV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.application.evaluation_materials import EvaluationSegmentReader
from knowledge_base.application.material_location import material_segment_locator_v1
from knowledge_base.application.preview import (
    MaterialPreviewError,
    authorize_preview_page_v1,
    preview_rights_expiries_v1,
)
from knowledge_base.application.query.authorization import query_utc_v1
from knowledge_base.application.query.relations import (
    query_hex_digest_v1,
    query_object_field_v1,
    query_text_field_v1,
)
from knowledge_base.evaluation.dataset import EvaluationSourcePreparationV1
from knowledge_base.evaluation.drafts import EvaluationDraftEvidenceV1
from knowledge_base.evaluation.evidence import EvaluationEvidenceObservationV1
from knowledge_base.ports.preview import (
    MaterialPreviewCatalogPortV1,
)

CurrentOperator = Callable[[], Awaitable[CurrentUserAccessSnapshotV1]]


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationDraftSourcePage:
    """本页真实证据及独立原文件身份；游标和遗漏保留，不能伪称整个文件已覆盖。"""

    evidence: tuple[EvaluationDraftEvidenceV1, ...]
    source_preparations: tuple[EvaluationSourcePreparationV1, ...]
    next_material_ref: str | None
    remaining_segments: tuple[tuple[str, int], ...]
    non_retrievable_count: int
    denied_material_count: int
    access_revision: int
    expires_at: datetime


async def read_evaluation_source_evidence(
    expected: EvaluationEvidenceObservationV1, *, catalog: MaterialPreviewCatalogPortV1,
    scope: KnowledgeScopeV1, current: CurrentOperator, utc_now: Callable[[], datetime],
    dataset_role: Literal["internal_development", "version_evaluation"],
    segments: EvaluationSegmentReader,
) -> tuple[EvaluationDraftEvidenceV1, datetime]:
    """按标准的真实材料和位置读取完整片段；不把事实答案或文件开头当成核对原文。

    元数据定位按页读取，正文从目标材料的指定字节位置读取，并沿有界游标核对完整片段。
    页面权限续查不调用本函数，不重复扫描文件或执行分段。
    """
    after = None
    seen_cursors: set[str] = set()
    while True:
        actor = await current()
        page = await catalog.page(space_ref=expected.space_ref, source_version_ref=expected.source_version_ref,
                                  after_ref=after)
        allowed = authorize_preview_page_v1(page, space_ref=expected.space_ref,
            source_version_ref=expected.source_version_ref, snapshot=actor, scope=scope)
        if any(item.material_ref == expected.material_ref for item in allowed):
            row = next(item for item in page.materials
                       if query_object_field_v1(item, "material").get("material_ref") == expected.material_ref)
            metadata = query_object_field_v1(query_object_field_v1(row, "material"), "metadata")
            parent = query_object_field_v1(metadata, "parent_locator")
            locator = expected.locator.to_object()
            lower = query_object_field_v1(parent, "byte_range").get("start_byte")
            # 运行时定位已验证 uint64，并按合同输出十进制字符串；目录父位置仍为数据库整数。
            target = int(query_text_field_v1(query_object_field_v1(locator, "byte_range"), "start_byte"))
            if type(lower) is not int or target < lower:
                raise KnowledgeContractError("evaluation_source_evidence_changed")
            start = target - lower
            break
        if page.next_after_ref is None:
            raise KnowledgeContractError("evaluation_object_access_unavailable")
        if page.next_after_ref in seen_cursors:
            raise KnowledgeContractError("evaluation_source_cursor_invalid")
        seen_cursors.add(page.next_after_ref)
        after = page.next_after_ref
    while True:
        content = await read_evaluation_source_page(catalog=catalog, space_ref=expected.space_ref,
            source_version_ref=expected.source_version_ref, scope=scope, current=current, utc_now=utc_now,
            dataset_role=dataset_role,
            after_material_ref=after, after_segments={expected.material_ref: start},
            only_material_refs=frozenset({expected.material_ref}), segments=segments)
        for item in content.evidence:
            if item.observation.content_identity_object() == expected.content_identity_object():
                return item, content.expires_at
        cursor = dict(content.remaining_segments).get(expected.material_ref)
        if cursor is None:
            raise KnowledgeContractError("evaluation_source_evidence_changed")
        if cursor <= start:
            raise KnowledgeContractError("evaluation_source_cursor_invalid")
        start = cursor


async def read_evaluation_source_fragment(
    *, space_ref: str, source_version_ref: str, material_ref: str, exact_text: str,
    catalog: MaterialPreviewCatalogPortV1, scope: KnowledgeScopeV1, current: CurrentOperator,
    utc_now: Callable[[], datetime], segments: EvaluationSegmentReader,
) -> tuple[EvaluationDraftEvidenceV1, datetime]:
    """从当前授权原材料定位唯一完整分段；请求文字只能作为逐字节匹配条件。"""
    after_material = None
    seen_cursors: set[str] = set()
    matched: tuple[EvaluationDraftEvidenceV1, datetime] | None = None
    while True:
        cursor: int | None = None
        while True:
            result = await read_evaluation_source_page(
                catalog=catalog, space_ref=space_ref, source_version_ref=source_version_ref,
                scope=scope, current=current, utc_now=utc_now, dataset_role="internal_development",
                after_material_ref=after_material,
                after_segments=None if cursor is None else {material_ref: cursor},
                only_material_refs=frozenset({material_ref}), segments=segments,
            )
            for item in result.evidence:
                if item.content == exact_text:
                    if matched is not None:
                        raise KnowledgeContractError("evaluation_development_case_evidence_ambiguous")
                    matched = item, result.expires_at
            next_cursor = dict(result.remaining_segments).get(material_ref)
            if next_cursor is None:
                break
            if cursor is not None and next_cursor <= cursor:
                raise KnowledgeContractError("evaluation_source_cursor_invalid")
            cursor = next_cursor
        if matched is not None:
            return matched
        if result.next_material_ref is None:
            raise KnowledgeContractError("evaluation_development_case_evidence_invalid")
        if result.next_material_ref in seen_cursors:
            raise KnowledgeContractError("evaluation_source_cursor_invalid")
        seen_cursors.add(result.next_material_ref)
        after_material = result.next_material_ref


async def read_evaluation_source_page(
    *, catalog: MaterialPreviewCatalogPortV1, space_ref: str, source_version_ref: str,
    scope: KnowledgeScopeV1, current: CurrentOperator, utc_now: Callable[[], datetime],
    dataset_role: Literal["internal_development", "version_evaluation"],
    after_material_ref: str | None = None, after_segments: dict[str, int] | None = None,
    only_material_refs: frozenset[str] | None = None,
    segments: EvaluationSegmentReader,
) -> EvaluationDraftSourcePage:
    """每页只调用一次固定正文帮助程序；实际读取前后均授权，不因无关上传而替换当前证据。

    资料家族按逻辑来源身份分组；分组本身不构成来源划分或近重复核验的证据。
    调用方决定采用哪些候选并持久保存；本读取没有后台受理、确认或构建副作用。
    """
    initial = await current()
    initial.verify_at(utc_now())
    page = await catalog.page(space_ref=space_ref, source_version_ref=source_version_ref,
                              after_ref=after_material_ref)
    selected = authorize_preview_page_v1(page, space_ref=space_ref, source_version_ref=source_version_ref,
                                          snapshot=initial, scope=scope)
    if only_material_refs is not None:
        selected = tuple(item for item in selected if item.material_ref in only_material_refs)
    if query_object_field_v1(page.header, "version").get("rights_state") == "pending_confirmation":
        raise KnowledgeContractError("evaluation_source_rights_unconfirmed")
    if after_segments and not set(after_segments) <= {item.material_ref for item in selected}:
        raise MaterialPreviewError("source_preview_changed")
    contents = await segments(space_ref, selected, after=after_segments)
    if len(contents) != len(selected):
        raise KnowledgeContractError("evaluation_source_content_incomplete")
    actor = await current()
    actor.verify_at(utc_now())
    if not actor.has_same_subject_and_session(initial):
        raise KnowledgeContractError("evaluation_dataset_actor_changed")
    latest = await catalog.page(space_ref=space_ref, source_version_ref=source_version_ref,
                                after_ref=after_material_ref)
    allowed = authorize_preview_page_v1(latest, space_ref=space_ref, source_version_ref=source_version_ref,
                                        snapshot=actor, scope=scope)
    if only_material_refs is not None:
        allowed = tuple(item for item in allowed if item.material_ref in only_material_refs)
    # 空间访问变化顺序不属于片段身份。相关材料、规则或资料版本变化则丢弃已读正文。
    if (selected != allowed or page.materials != latest.materials or page.next_after_ref != latest.next_after_ref
            or any(page.header.get(key) != latest.header.get(key) for key in ("version", "rights", "declaration"))):
        raise MaterialPreviewError("source_preview_changed")
    actor.verify_at(utc_now())
    version = query_object_field_v1(latest.header, "version")
    source_ref = query_text_field_v1(version, "source_ref")
    rows = {query_text_field_v1(query_object_field_v1(item, "material"), "material_ref"): item
            for item in latest.materials}
    source_preparations: dict[str, EvaluationSourcePreparationV1] = {}
    evidence: list[EvaluationDraftEvidenceV1] = []
    remaining: list[tuple[str, int]] = []
    expiry = min((actor.expires_at, *preview_rights_expiries_v1(latest.header)))
    non_retrievable = 0
    for material, pieces in zip(allowed, contents, strict=True):
        row = rows[material.material_ref]
        metadata = query_object_field_v1(query_object_field_v1(row, "material"), "metadata")
        policy = query_object_field_v1(row, "policy")
        valid_through = material.authorization_expires_at
        if valid_through is not None:
            expiry = min(expiry, valid_through)
        original = query_object_field_v1(query_object_field_v1(row, "document"), "source_identity")
        original_ref = query_text_field_v1(original, "source_object_ref")
        if pieces.items:
            source_preparations[original_ref] = EvaluationSourcePreparationV1(
                original_ref, source_version_ref, source_ref, query_hex_digest_v1(original, "object_digest_hex"),
                dataset_role)
        for piece in pieces.items:
            raw = piece.text.encode("utf-8")
            if not raw or len(raw) != piece.end_byte_exclusive - piece.start_byte:
                raise KnowledgeContractError("evaluation_source_content_incomplete")
            observation = EvaluationEvidenceObservationV1(
                space_ref, source_ref, source_version_ref, material.material_ref,
                material_segment_locator_v1(metadata, content_byte_range={
                    "start_byte": piece.start_byte, "end_byte_exclusive": piece.end_byte_exclusive}),
                "sha256:" + sha256(raw).hexdigest(),
                BusinessTimeContextV1(
                    None if metadata.get("business_effective_at") is None
                    else query_utc_v1(metadata["business_effective_at"]),
                    query_text_field_v1(metadata, "business_timezone"), valid_through),
                query_hex_digest_v1(policy, "canonical_digest_hex"),
            )
            if material.material_kind not in {"prose", "table"}:
                raise KnowledgeContractError("evaluation_source_content_incomplete")
            shape: Literal["prose", "table"] = "table" if material.material_kind == "table" else "prose"
            evidence.append(EvaluationDraftEvidenceV1(
                observation, piece.text, shape, query_text_field_v1(version, "citation_source_label")))
        non_retrievable += pieces.non_retrievable_count
        if pieces.next_start_byte is not None:
            remaining.append((material.material_ref, pieces.next_start_byte))
    if expiry <= utc_now():
        raise KnowledgeContractError("evaluation_object_access_unavailable")
    revision = query_object_field_v1(latest.header, "space")["access_revision"]
    assert type(revision) is int  # 已由原预览授权核验，不能从请求提交修订。
    return EvaluationDraftSourcePage(
        tuple(evidence), tuple(source_preparations[ref] for ref in sorted(source_preparations)),
        latest.next_after_ref, tuple(remaining), non_retrievable,
        len(latest.materials) - len(allowed), revision, expiry)
