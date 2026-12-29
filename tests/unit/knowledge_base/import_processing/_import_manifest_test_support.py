"""共享合法导入清单、ACL 与原始摘要构造器。"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from hashlib import sha256

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1

_UUID7_TIMESTAMP = 0x018F0A123456

_SHA_A = "sha256:" + "a" * 64

def _uuid7(sequence: int) -> str:
    """以固定时间戳和递增随机位生成可排序的确定性 UUIDv7。"""

    value = (_UUID7_TIMESTAMP << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64) | (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))

_PACKAGE_REF = _uuid7(1)

_SPACE_REF = _uuid7(2)

_BASIS_REF = _uuid7(10)

_DECLARATION_REF = _uuid7(11)

_SOURCE_REF = _uuid7(12)

_SOURCE_VERSION_REF = _uuid7(13)

_LINEAGE_REF = _uuid7(14)

_ACL_REF = _uuid7(20)

def _digest_without(value: Mapping[str, object], field_name: str) -> str:
    """对移除自身摘要字段后的规范对象计算 SHA-256。"""

    digest_document = dict(value)
    digest_document.pop(field_name, None)
    return "sha256:" + sha256(canonical_json_bytes_v1(digest_document)).hexdigest()

def _selector(*, users: tuple[str, ...] = ()) -> dict[str, object]:
    """构造字段完整且按 UTF-8 排序的 ACL 选择器。"""

    return {
        "department_refs": [],
        "position_refs": [],
        "user_account_refs": [{"identity_source": "workbench", "ref": user} for user in users],
    }

def _acl_policy(
    *,
    policy_ref: str = _ACL_REF,
    policy_kind: str = "space_authenticated",
) -> dict[str, object]:
    """构造带自身摘要的最小合法 AclPolicyV1。"""

    restricted = policy_kind == "restricted"
    policy: dict[str, object] = {
        "acl_policy_ref": policy_ref,
        "allow": _selector(users=("user:reviewer",) if restricted else ()),
        "canonical_digest": _SHA_A,
        "deny": _selector(),
        "effective_at": "2026-01-01T00:00:00.000000Z",
        "expires_at": "2027-01-01T00:00:00.000000Z",
        "policy_kind": policy_kind,
        "policy_version": 1,
        "required_scope_refs": ["knowledge:read"] if restricted else [],
        "space_ref": _SPACE_REF,
    }
    policy["canonical_digest"] = _digest_without(policy, "canonical_digest")
    return policy

def _minimal_manifest(
    *,
    paths: tuple[str, ...] = ("documents/source.pdf",),
    sizes: tuple[int, ...] | None = None,
    media_types: tuple[str, ...] | None = None,
    classification_ref: str = "public",
    policy_kind: str = "space_authenticated",
) -> dict[str, object]:
    """构造一份确定性、无文件载荷的最小合法当前清单。"""

    selected_sizes = sizes or tuple(1 for _path in paths)
    selected_media_types = media_types or tuple("text_pdf" for _path in paths)
    if not (len(paths) == len(selected_sizes) == len(selected_media_types)):
        raise AssertionError("测试生成器的对象字段数量不一致")
    policy = _acl_policy(policy_kind=policy_kind)
    policy_digest = str(policy["canonical_digest"])
    objects: list[dict[str, object]] = []
    for index, (path, size_bytes, media_type) in enumerate(
        zip(paths, selected_sizes, selected_media_types, strict=True)
    ):
        objects.append(
            {
                "acl_policy_digest": policy_digest,
                "acl_policy_ref": _ACL_REF,
                "acl_policy_version": 1,
                "business_effective_at": None,
                "business_timezone": "Asia/Shanghai",
                "citation_as_of_visibility": "business_date",
                "citation_source_label": "示例来源",
                "original_filename": None,
                "citation_version_label": "2026-08",
                "classification_ref": classification_ref,
                "media_type": media_type,
                "relative_path": path,
                "rights_basis_ref": _BASIS_REF,
                "sha256": f"sha256:{index + 1:064x}",
                "size_bytes": size_bytes,
                "source_lineage_ref": _LINEAGE_REF,
                "source_object_ref": _uuid7(100 + index),
                "source_ref": _SOURCE_REF,
                "source_version_ref": _SOURCE_VERSION_REF,
            }
        )
    document: dict[str, object] = {
        "acl_policies": [policy],
        "lineage_declarations": [
            {
                "effective_at": "2026-02-01T00:00:00.000000Z",
                "previous_source_version_ref": None,
                "relation_kind": "initial",
                "schema_version": "kb.source-lineage/1",
                "source_lineage_ref": _LINEAGE_REF,
                "source_version_ref": _SOURCE_VERSION_REF,
                "space_ref": _SPACE_REF,
            }
        ],
        "manifest_digest": _SHA_A,
        "objects": objects,
        "package_ref": _PACKAGE_REF,
        "produced_at": "2026-08-30T08:00:00.000000Z",
        "producer_ref": "system:deterministic-test-producer",
        "producer_identity_source": "workbench",
        "rights_bases": [
            {
                "basis_kind": "owner_permission",
                "basis_ref": _BASIS_REF,
                "evidence_digest": _SHA_A,
                "evidence_location": "artifact:permission-1",
                "permitted_use": ["general_assistance"],
                "provider_ref": "provider:example",
                "redistribution_mode": "organization_only",
                "schema_version": "kb.source-rights-basis/1",
                "valid_from": "2026-01-01T00:00:00.000000Z",
                "valid_until": "2027-01-01T00:00:00.000000Z",
            }
        ],
        "rights_declarations": [
            {
                "basis_ref": _BASIS_REF,
                "content_owner_ref": "owner:example",
                "declaration_ref": _DECLARATION_REF,
                "permitted_use": "general_assistance",
                "rights_expires_at": "2026-12-31T00:00:00.000000Z",
                "schema_version": "kb.source-rights-declaration/1",
                "source_ref": _SOURCE_REF,
                "source_version_ref": _SOURCE_VERSION_REF,
                "space_ref": _SPACE_REF,
            }
        ],
        "schema_version": 1,
        "space_ref": _SPACE_REF,
    }
    document["manifest_digest"] = _digest_without(document, "manifest_digest")
    return document
