"""从已受理的同一版本生成补建清单。原件、可见性和权利使用来源事实。"""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1


@dataclass(frozen=True)
class Candidate:
    """同一快照中的补建来源、原版本、权利声明及空间访问修订。"""

    source: str
    version: str
    original: ImmutableImportPackageV1
    basis: dict[str, object] | None
    declaration: dict[str, object] | None
    revision: int


def backfill_ref(version: str, kind: str, attempt: int) -> str:
    """按原版本、识别合同和尝试号固定引用，重启后可查回同一操作。"""
    previous = UUID(version)
    tail = bytearray(hashlib.sha256(f"visual-index/v1/{version}/{attempt}/{kind}".encode()).digest()[:16])
    tail[:6] = previous.bytes[:6]
    tail[6] = (tail[6] & 15) | 0x70
    tail[8] = (tail[8] & 63) | 0x80
    return str(UUID(bytes=bytes(tail)))


def reparse_manifest(
    original: ImmutableImportPackageV1,
    *,
    version: str,
    attempt: int,
    at: datetime,
    rights_basis: dict[str, object] | None,
    rights_declaration: dict[str, object] | None,
) -> ImmutableImportPackageV1:
    """沿用选定版本的原件与 ACL，绑定提供的权利声明并生成重解析谱系及清单摘要。"""
    doc = json.loads(original.manifest_canonical_bytes)
    objects = [dict(item) for item in doc["objects"] if item["source_version_ref"] == version]
    if not objects or attempt < 1 or (rights_basis is None) != (rights_declaration is None):
        raise ValueError("visual_backfill_input_invalid")
    new_version = backfill_ref(version, "version", attempt)
    lineage = backfill_ref(version, "lineage", attempt)
    when = at.isoformat(timespec="microseconds").replace("+00:00", "Z")
    for item in objects:
        item.update(
            source_object_ref=backfill_ref(version, str(item["source_object_ref"]), attempt),
            source_version_ref=new_version,
            source_lineage_ref=lineage,
            citation_version_label=new_version,
            rights_basis_ref=None if rights_basis is None else rights_basis["basis_ref"],
        )
    policies = {(o["acl_policy_ref"], o["acl_policy_version"]) for o in objects}
    doc.update(
        package_ref=backfill_ref(version, "package", attempt),
        produced_at=when,
        objects=objects,
        acl_policies=[
            policy for policy in doc["acl_policies"] if (policy["acl_policy_ref"], policy["policy_version"]) in policies
        ],
        rights_bases=[] if rights_basis is None else [rights_basis],
        rights_declarations=[]
        if rights_declaration is None
        else [
            {
                **rights_declaration,
                "source_version_ref": new_version,
                "declaration_ref": backfill_ref(version, "declaration", attempt),
            }
        ],
        lineage_declarations=[
            {
                "schema_version": "kb.source-lineage/1",
                "space_ref": original.space_ref,
                "source_lineage_ref": lineage,
                "source_version_ref": new_version,
                "previous_source_version_ref": version,
                "relation_kind": "reparses",
                "effective_at": when,
            }
        ],
    )
    del doc["manifest_digest"]
    doc["manifest_digest"] = "sha256:" + hashlib.sha256(canonical_json_bytes_v1(doc)).hexdigest()
    return ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(doc))
