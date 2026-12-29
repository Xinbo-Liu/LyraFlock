"""按当前身份、资料权利与 ACL 裁决解析材料及整份原文件的阅读权限，不要求先启用知识版本。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeScopeV1,
    knowledge_scope_accessible_v1,
    knowledge_scope_managed_v1,
)
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from agent_contracts.knowledge.purpose import require_knowledge_use_context_v1
from knowledge_base.application.query.authorization import query_policy_allows_v1, query_utc_v1
from knowledge_base.application.query.relations import (
    query_canonical_policy_v1,
    query_hex_digest_v1,
    query_object_field_v1,
    query_text_field_v1,
)
from knowledge_base.domain.build.build_input import CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
from knowledge_base.ports.preview import MaterialPreviewPageV1, SourceFilesSnapshotV1

PREVIEW_PAGE_SIZE = 10
PREVIEW_TEXT_BYTES = 4096
_ORIGINAL_MEDIA_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


class MaterialPreviewError(RuntimeError):
    """预览只返回固定原因；无权限、回收或资料已删除都不读取正文。"""






@dataclass(frozen=True, slots=True)
class PreviewAuthorizationBasisV1:
    """独立预览所需的空间、访问修订和当前时间，不伪造查询或构建版本。"""

    space_ref: str
    knowledge_scope: KnowledgeScopeV1
    effective_time: datetime
    access_revision: int


@dataclass(frozen=True, slots=True)
class PreviewMaterialV1:
    """已授权材料的内容身份及权利、ACL 期限；账户快照期限由当前读取请求约束。"""

    material_ref: str
    content_object_ref: str
    size_bytes: int
    material_kind: str
    authorization_expires_at: datetime | None = field(compare=False)


@dataclass(frozen=True, slots=True)
class PreviewOriginalV1:
    """原文件内容身份、完整阅读许可及当前目录或正文的授权期限；大小由固定读取者核验。"""

    source_object_ref: str
    filename: str
    media_type: str
    content_object_ref: str
    allowed: bool
    expires_at: datetime
    version_label: str | None = None


def preview_rights_expiries_v1(header: Mapping[str, object]) -> tuple[datetime, ...]:
    """提取已授权页面头的来源权利期限；不查询目录，也不授予访问权。"""
    version = query_object_field_v1(header, "version")
    rights = header.get("rights")
    return tuple(query_utc_v1(value) for value in (
        version.get("rights_expires_at"), rights.get("valid_until") if isinstance(rights, Mapping) else None,
    ) if value is not None)


def _preview_scope(space: Mapping[str, object]) -> KnowledgeScopeV1:
    """空间归属取受控目录，是否允许跨组织由当前管理能力核验。"""
    use_context = require_knowledge_use_context_v1(space.get("use_context"))
    if space.get("audience_kind") == KnowledgeAudienceKind.PLATFORM_PUBLIC.value:
        return KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context=use_context)
    organization = space.get("organization_context_ref")
    if not isinstance(organization, str):
        raise MaterialPreviewError("source_preview_invalid")
    return KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, organization, use_context=use_context)


def authorize_preview_files_v1(
    files: SourceFilesSnapshotV1, *, space_ref: str, source_version_ref: str,
    snapshot: CurrentUserAccessSnapshotV1,
) -> tuple[PreviewOriginalV1, ...]:
    """先核当前空间和权利，再核文件目录及覆盖全文的每项 ACL；部分授权不能下载整件。"""
    authorize_preview_page_v1(MaterialPreviewPageV1(files.observed_at, files.header, (), None),
        space_ref=space_ref, source_version_ref=source_version_ref, snapshot=snapshot)
    space = query_object_field_v1(files.header, "space")
    revision = space["access_revision"]
    assert type(revision) is int
    scope = _preview_scope(space)
    basis = PreviewAuthorizationBasisV1(space_ref, scope, files.observed_at, revision)
    managed = knowledge_scope_managed_v1(scope, snapshot.organization_context_ref, snapshot.effective_scope_refs)
    common_expiries = (snapshot.expires_at, *preview_rights_expiries_v1(files.header))
    result: list[PreviewOriginalV1] = []
    for row in files.files:
        original = query_object_field_v1(row, "object")
        directory = query_canonical_policy_v1(query_object_field_v1(row, "directory_policy"), space_ref=space_ref)
        if not query_policy_allows_v1(directory, plan=basis, snapshot=snapshot):
            continue
        ref = require_uuidv7_v1(original.get("source_object_ref"), field_name="source_object_ref")
        if original.get("source_version_ref") != source_version_ref:
            raise MaterialPreviewError("source_preview_invalid")
        policies, revisions = row.get("policies"), row.get("binding_revisions")
        if not isinstance(policies, list) or not isinstance(revisions, list):
            raise MaterialPreviewError("source_preview_invalid")
        allowed = all(type(value) is int and 1 <= value <= revision for value in revisions)
        expires = list(common_expiries)
        if not managed and directory["expires_at"] is not None:
            expires.append(query_utc_v1(directory["expires_at"]))
        material_expiries: list[datetime] = []
        for raw in policies:
            if not isinstance(raw, Mapping):
                allowed = False
                continue
            policy = query_canonical_policy_v1(raw, space_ref=space_ref)
            allowed = query_policy_allows_v1(policy, plan=basis, snapshot=snapshot) and allowed
            if not managed and policy["expires_at"] is not None:
                material_expiries.append(query_utc_v1(policy["expires_at"]))
        if allowed:
            expires.extend(material_expiries)
        filename = original.get("original_filename")
        if not isinstance(filename, str) or not filename or any(ch in filename for ch in ('/', '\\', '\r', '\n')):
            filename = "原文件"
        label = original.get("citation_version_label")
        stored_type = query_text_field_v1(original, "media_type")
        media_type = _ORIGINAL_MEDIA_TYPES.get(stored_type,
            stored_type if stored_type in _ORIGINAL_MEDIA_TYPES.values() else "application/octet-stream")
        result.append(PreviewOriginalV1(ref, filename, media_type,
            query_hex_digest_v1(original, "object_digest_hex"), allowed, min(expires),
            version_label=label if isinstance(label, str) else None))
    return tuple(result)


def authorize_preview_page_v1(
    page: MaterialPreviewPageV1, *, space_ref: str, source_version_ref: str,
    snapshot: CurrentUserAccessSnapshotV1,
    scope: KnowledgeScopeV1 | None = None,
) -> tuple[PreviewMaterialV1, ...]:
    """先核资料目录可见性，再按当前权利及资料读取权限返回获准片段；拒绝泄露隐藏资料的游标。"""
    require_uuidv7_v1(space_ref, field_name="space_ref")
    require_uuidv7_v1(source_version_ref, field_name="source_version_ref")
    if len(page.materials) > PREVIEW_PAGE_SIZE:
        raise MaterialPreviewError("source_preview_invalid")
    now = query_utc_v1(page.observed_at)
    snapshot.verify_at(now)
    space = query_object_field_v1(page.header, "space")
    scope = scope or _preview_scope(space)
    source = query_object_field_v1(page.header, "source")
    version = query_object_field_v1(page.header, "version")
    rights = page.header.get("rights")
    revision = space.get("access_revision")
    if (
        space.get("space_ref") != space_ref or space.get("state") != "active"
        or space.get("audience_kind") != scope.audience_kind.value
        or space.get("organization_context_ref") != scope.organization_context_ref
        or not knowledge_scope_accessible_v1(scope, snapshot.organization_context_ref, snapshot.effective_scope_refs)
        or space.get("use_context") != scope.use_context
        or type(revision) is not int or revision < 1
        or any(space.get(key) is not None for key in (
            "pending_access_revision", "pending_access_change_digest_hex", "pending_access_operation_ref"))
        or source.get("access_state") != "readable" or version.get("access_state") != "readable"
        or source.get("source_ref") != version.get("source_ref")
        or version.get("source_version_ref") != source_version_ref
    ):
        raise MaterialPreviewError("source_preview_unavailable")
    managed = knowledge_scope_managed_v1(scope, snapshot.organization_context_ref, snapshot.effective_scope_refs)
    if version.get("rights_state") == "pending_confirmation":
        # 待确认资料仅供归属人和对应管理员预览，不进入检索、生成和历史读取。
        if (rights is not None or version.get("rights_basis_ref") is not None
            or version.get("rights_expires_at") is not None
            or not (managed
                    or (source.get("owner_ref"), source.get("owner_identity_source"))
                    == (snapshot.user_account_ref, snapshot.identity_source))):
            raise MaterialPreviewError("source_preview_unavailable")
    elif (
        not isinstance(rights, Mapping)
        or rights.get("basis_ref") != version.get("rights_basis_ref")
        or rights.get("import_package_ref") != version.get("import_package_ref")
        or now < query_utc_v1(rights.get("rights_effective_at"))
        or (version["rights_expires_at"] is not None and now >= query_utc_v1(version["rights_expires_at"]))
        or (rights.get("valid_until") is not None and now >= query_utc_v1(rights["valid_until"]))
    ):
        raise MaterialPreviewError("source_preview_unavailable")
    source_expiries = preview_rights_expiries_v1(page.header)
    basis = PreviewAuthorizationBasisV1(space_ref, scope, now, revision)
    directories = page.header.get("directories")
    if not isinstance(directories, list) or not directories:
        raise MaterialPreviewError("source_preview_unavailable")
    visible_documents: dict[str, tuple[datetime, ...]] = {}
    for raw in directories:
        if not isinstance(raw, Mapping):
            raise MaterialPreviewError("source_preview_invalid")
        document_ref = require_uuidv7_v1(raw.get("canonical_document_ref"), field_name="canonical_document_ref")
        directory = query_canonical_policy_v1(query_object_field_v1(raw, "policy"), space_ref=space_ref)
        if query_policy_allows_v1(directory, plan=basis, snapshot=snapshot):
            visible_documents[document_ref] = (
                (query_utc_v1(directory["expires_at"]),) if not managed and directory["expires_at"] is not None else ()
            )
    if not visible_documents:
        raise MaterialPreviewError("source_preview_unavailable")
    allowed: list[PreviewMaterialV1] = []
    seen: set[str] = set()
    for row in page.materials:
        material = query_object_field_v1(row, "material")
        document = query_object_field_v1(row, "document")
        binding = query_object_field_v1(row, "binding")
        policy = query_canonical_policy_v1(query_object_field_v1(row, "policy"), space_ref=space_ref)
        reference = query_text_field_v1(material, "material_ref")
        require_uuidv7_v1(reference, field_name="material_ref")
        document_ref = query_text_field_v1(material, "canonical_document_ref")
        require_uuidv7_v1(document_ref, field_name="canonical_document_ref")
        metadata = query_object_field_v1(material, "metadata")
        locator = query_object_field_v1(metadata, "parent_locator")
        byte_range = query_object_field_v1(locator, "byte_range")
        start, end = byte_range.get("start_byte"), byte_range.get("end_byte_exclusive")
        size = document.get("size_bytes")
        binding_revision = binding.get("effective_access_revision")
        if (
            reference in seen or material.get("source_version_ref") != source_version_ref
            or document.get("source_version_ref") != source_version_ref
            or document.get("canonical_document_ref") != document_ref
            or binding.get("material_ref") != reference
            or binding.get("acl_policy_ref") != policy.get("acl_policy_ref")
            or binding.get("acl_policy_version") != policy.get("policy_version")
            or type(binding_revision) is not int or not 1 <= binding_revision <= revision
            or locator.get("locator_kind") != "canonical_node"
            or type(start) is not int or type(end) is not int or type(size) is not int
            or not 0 <= start < end <= size or end - start > CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
            or material.get("material_kind") not in {"prose", "table"}
        ):
            raise MaterialPreviewError("source_preview_invalid")
        seen.add(reference)
        if document_ref in visible_documents and query_policy_allows_v1(policy, plan=basis, snapshot=snapshot):
            expiries = [*source_expiries, *visible_documents[document_ref]]
            if not managed and policy["expires_at"] is not None:
                expiries.append(query_utc_v1(policy["expires_at"]))
            allowed.append(PreviewMaterialV1(
                reference, query_hex_digest_v1(material, "content_digest_hex"), end-start,
                query_text_field_v1(material, "material_kind"), min(expiries, default=None),
            ))
    return tuple(allowed)
