"""把固定目录记录核为不可变资料事实；不读取正文或保存第二份目录。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from hashlib import sha256

from agent_contracts.knowledge.analysis import (
    AcceptedKnowledgeActorV1,
    FrozenKnowledgeAnalysisMaterialV1,
    KnowledgeAnalysisFailure,
    KnowledgeAnalysisFailureCode,
)
from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1, knowledge_scope_managed_v1
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.application.query.authorization import knowledge_policy_allows_actor_v1, query_utc_v1
from knowledge_base.application.query.relations import query_canonical_policy_v1
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryCatalogRecordV1
from knowledge_base.domain.query.source_freshness import verify_sealed_freshness_v1


def analysis_object_v1(value: object) -> Mapping[str, object]:
    """缺失关系必须失败，不能以空对象补齐权限或来源。"""
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    return value


def analysis_text_v1(row: Mapping[str, object], key: str) -> str:
    """从实际目录字段取得非空文本，缺失或类型错误时拒绝。"""
    value = row.get(key)
    if not isinstance(value, str) or not value:
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    return value


def analysis_integer_v1(value: object, *, minimum: int = 0) -> int:
    """核验目录安全整数及下界，拒绝布尔值和精度不受控的数值。"""
    if type(value) is not int or not minimum <= value <= (1 << 53) - 1:
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    return value


def analysis_digest_hex_v1(row: Mapping[str, object], key: str) -> str:
    """核验原目录的 64 位十六进制摘要并加规范算法前缀。"""
    value = analysis_text_v1(row, key)
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    return "sha256:" + value


def verify_analysis_header_v1(row: Mapping[str, object], *, space_ref: str, version_ref: str) -> None:
    """复用版本时效算法核对完整来源集合，不用所选文件子集重新计算版本身份。"""
    manifest = analysis_object_v1(row.get("manifest"))
    freshness = analysis_object_v1(row.get("freshness"))
    version = analysis_object_v1(row.get("version"))
    sources = row.get("original_governance_sources")
    if (
        manifest.get("space_ref") != space_ref
        or manifest.get("knowledge_version_ref") != version_ref
        or manifest.get("attempt_ref") != row.get("attempt_ref")
        or version.get("space_ref") != space_ref
        or version.get("knowledge_version_ref") != version_ref
        or "sha256:" + sha256(canonical_json_bytes_v1(manifest)).hexdigest() != row.get("manifest_digest")
        or not isinstance(sources, list)
    ):
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    projection = dict(freshness)
    for key in ("source_version_universe_digest", "supersession_digest", "freshness_policy_digest"):
        digest = analysis_text_v1(freshness, key)
        if not digest.startswith("sha256:"):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        projection[key + "_hex"] = digest[7:]
    projection["snapshot_digest_hex"] = analysis_text_v1(row, "freshness_digest")[7:]
    try:
        verify_sealed_freshness_v1(
            space_ref=space_ref,
            knowledge_version_ref=version_ref,
            snapshot_ref=analysis_text_v1(freshness, "freshness_snapshot_ref"),
            current_access_revision=analysis_integer_v1(row.get("access_revision"), minimum=1),
            observed_at=query_utc_v1(row.get("observed_at")),
            snapshot=projection,
            sources=[analysis_object_v1(item) for item in sources],
        )
    except (KnowledgeContractError, KnowledgeQueryFailure) as error:
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED) from error


def freeze_analysis_material_v1(
    record: QueryCatalogRecordV1,
    *,
    space_ref: str,
    scope: KnowledgeScopeV1,
    actor: AcceptedKnowledgeActorV1,
    observed_at: datetime,
    access_revision: int,
    ordinal: int,
) -> FrozenKnowledgeAnalysisMaterialV1:
    """所有关系和许可先核完整；自然版本切换不改变这份原材料身份。"""
    row = record.to_object()
    material = analysis_object_v1(row.get("material"))
    document = analysis_object_v1(row.get("document"))
    source = analysis_object_v1(row.get("source"))
    version = analysis_object_v1(row.get("version"))
    binding = analysis_object_v1(row.get("binding"))
    policy_row = analysis_object_v1(row.get("policy"))
    rights = analysis_object_v1(row.get("rights"))
    declaration = analysis_object_v1(row.get("declaration"))
    metadata = analysis_object_v1(material.get("metadata"))
    parent = analysis_object_v1(metadata.get("parent_locator"))
    span = analysis_object_v1(parent.get("byte_range"))
    source_ref = analysis_text_v1(version, "source_ref")
    version_ref = analysis_text_v1(material, "source_version_ref")
    material_ref = analysis_text_v1(material, "material_ref")
    basis_ref = analysis_text_v1(version, "rights_basis_ref")
    declaration_ref = analysis_text_v1(version, "rights_declaration_ref")
    if (
        record.record_ref != material_ref
        or source.get("source_ref") != source_ref
        or version.get("source_version_ref") != version_ref
        or document.get("source_version_ref") != version_ref
        or document.get("canonical_document_ref") != material.get("canonical_document_ref")
        or binding.get("material_ref") != material_ref
        or metadata.get("classification_ref") != version.get("classification_ref")
        or metadata.get("business_timezone") != version.get("business_timezone")
        or rights.get("basis_ref") != basis_ref
        or rights.get("import_package_ref") != version.get("import_package_ref")
        or declaration.get("space_ref") != space_ref
        or declaration.get("source_ref") != source_ref
        or declaration.get("source_version_ref") != version_ref
        or declaration.get("basis_ref") != basis_ref
        or declaration.get("declaration_ref") != declaration_ref
        or declaration.get("permitted_use") != scope.use_context
    ):
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    expiry = None if version["rights_expires_at"] is None else query_utc_v1(version["rights_expires_at"])
    declaration_expiry = (None if declaration["rights_expires_at"] is None else
                          query_utc_v1(declaration["rights_expires_at"]))
    uses = rights.get("permitted_use")
    if (
        version.get("rights_state") != "confirmed"
        or source.get("access_state") != "readable"
        or version.get("access_state") != "readable"
        or not isinstance(uses, list)
        or scope.use_context not in uses
        or observed_at < query_utc_v1(version.get("rights_effective_at"))
        or (expiry is not None and observed_at >= expiry)
        or declaration_expiry != expiry
        or (
            scope.audience_kind is KnowledgeAudienceKind.PLATFORM_PUBLIC
            and rights.get("redistribution_mode") != "authenticated_platform_sharing_and_demonstration"
        )
    ):
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.PERMISSION_DENIED)
    policy = query_canonical_policy_v1(policy_row, space_ref=space_ref)
    if (
        policy.get("acl_policy_ref") != binding.get("acl_policy_ref")
        or policy.get("policy_version") != binding.get("acl_policy_version")
        or analysis_integer_v1(binding.get("effective_access_revision"), minimum=1) > access_revision
    ):
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    if not knowledge_policy_allows_actor_v1(
        policy,
        space_ref=space_ref,
        scope=scope,
        actor=actor,
        effective_time=observed_at,
    ):
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.PERMISSION_DENIED)
    if policy.get("expires_at") is not None and not knowledge_scope_managed_v1(
        scope, actor.organization_context_ref, actor.effective_scope_refs,
    ):
        policy_expiry = query_utc_v1(policy["expires_at"])
        expiry = policy_expiry if expiry is None else min(expiry, policy_expiry)
    # 业务日期继续进入冻结元数据与证据；未来日期不意味着资料尚未获准读取。
    start = analysis_integer_v1(span.get("start_byte"))
    end = analysis_integer_v1(span.get("end_byte_exclusive"), minimum=1)
    kind = analysis_text_v1(material, "material_kind")
    if kind not in {"prose", "table"}:
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    return FrozenKnowledgeAnalysisMaterialV1(
        material_ref=material_ref,
        source_ref=source_ref,
        source_version_ref=version_ref,
        source_version_digest=analysis_digest_hex_v1(version, "source_version_digest_hex"),
        material_kind="prose" if kind == "prose" else "table",
        stable_locator_ref=analysis_text_v1(material, "stable_locator_ref"),
        content_object_ref=analysis_digest_hex_v1(material, "content_digest_hex"),
        content_size_bytes=end - start,
        derivation_digest=analysis_digest_hex_v1(material, "derivation_digest_hex"),
        material_metadata_json=canonical_json_bytes_v1(metadata).decode("utf-8"),
        canonical_document_ref=analysis_text_v1(document, "canonical_document_ref"),
        canonical_document_digest=analysis_digest_hex_v1(document, "canonical_digest_hex"),
        canonical_document_object_ref=analysis_text_v1(document, "content_object_ref"),
        canonical_document_size_bytes=analysis_integer_v1(document.get("size_bytes"), minimum=1),
        structural_inventory_digest=analysis_digest_hex_v1(document, "structural_inventory_digest_hex"),
        canonical_document_source_identity_json=canonical_json_bytes_v1(
            analysis_object_v1(document.get("source_identity")),
        ).decode("utf-8"),
        acl_policy_ref=analysis_text_v1(binding, "acl_policy_ref"),
        acl_policy_version=analysis_integer_v1(binding.get("acl_policy_version"), minimum=1),
        acl_policy_digest=analysis_digest_hex_v1(policy_row, "canonical_digest_hex"),
        binding_access_revision=analysis_integer_v1(binding.get("effective_access_revision"), minimum=1),
        rights_basis_ref=basis_ref,
        rights_declaration_ref=declaration_ref,
        license_expires_at=expiry,
        original_ordinal=ordinal,
    )


def verify_frozen_material_record_v1(
    frozen: FrozenKnowledgeAnalysisMaterialV1,
    record: QueryCatalogRecordV1,
) -> Mapping[str, object]:
    """只核原版本不可变事实；当前 ACL 和访问修订不能改写冻结执行身份。"""
    row = record.to_object()
    material = analysis_object_v1(row.get("material"))
    document = analysis_object_v1(row.get("document"))
    version = analysis_object_v1(row.get("version"))
    expected_material = {
        "material_ref": frozen.material_ref,
        "source_version_ref": frozen.source_version_ref,
        "canonical_document_ref": frozen.canonical_document_ref,
        "material_kind": frozen.material_kind,
        "stable_locator_ref": frozen.stable_locator_ref,
        "content_digest_hex": frozen.content_object_ref[7:],
        "derivation_digest_hex": frozen.derivation_digest[7:],
    }
    expected_document = {
        "canonical_document_ref": frozen.canonical_document_ref,
        "source_version_ref": frozen.source_version_ref,
        "content_object_ref": frozen.canonical_document_object_ref,
        "canonical_digest_hex": frozen.canonical_document_digest[7:],
        "structural_inventory_digest_hex": frozen.structural_inventory_digest[7:],
        "size_bytes": frozen.canonical_document_size_bytes,
    }
    if (
        record.record_ref != frozen.material_ref
        or any(material.get(key) != value for key, value in expected_material.items())
        or any(document.get(key) != value for key, value in expected_document.items())
        or canonical_json_bytes_v1(analysis_object_v1(material.get("metadata"))).decode("utf-8")
        != frozen.material_metadata_json
        or canonical_json_bytes_v1(analysis_object_v1(document.get("source_identity"))).decode("utf-8")
        != frozen.canonical_document_source_identity_json
        or version.get("source_ref") != frozen.source_ref
        or version.get("source_version_ref") != frozen.source_version_ref
        or version.get("source_version_digest_hex") != frozen.source_version_digest[7:]
        or version.get("rights_basis_ref") != frozen.rights_basis_ref
        or version.get("rights_declaration_ref") != frozen.rights_declaration_ref
    ):
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    return version


def verify_analysis_documents_v1(materials: tuple[FrozenKnowledgeAnalysisMaterialV1, ...]) -> None:
    """规范节点连续覆盖整文档，文档大小不受单材料 8 MiB 上限替代。"""
    documents: dict[str, tuple[str, str, int, int, int]] = {}
    for material in materials:
        metadata = analysis_object_v1(json.loads(material.material_metadata_json))
        parent = analysis_object_v1(metadata["parent_locator"])
        span = analysis_object_v1(parent["byte_range"])
        identity = (
            material.canonical_document_digest,
            material.canonical_document_object_ref,
            material.canonical_document_size_bytes,
        )
        previous = documents.get(material.canonical_document_ref, (*identity, 0, 0))
        start = analysis_integer_v1(span["start_byte"])
        end = analysis_integer_v1(span["end_byte_exclusive"], minimum=1)
        ordinal = analysis_integer_v1(parent["node_ordinal"], minimum=1)
        if previous[:3] != identity or start != previous[3] or ordinal != previous[4] + 1:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        documents[material.canonical_document_ref] = (*identity, end, ordinal)
    if not documents or any(size != end for _digest, _object, size, end, _ordinal in documents.values()):
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
