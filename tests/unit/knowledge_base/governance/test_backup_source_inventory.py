"""核验来源清单的物理位置、原包完整字节摘要与捕获身份。"""

from __future__ import annotations

import copy
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.domain.governance.backup_source_inventory import (
    BackupImportManifestsV1,
    BackupImportManifestV1,
    backup_cas_relative_path_v1,
    source_inventory_member_files_v1,
)
from knowledge_base.domain.governance.control import BackupInventoryCaptureV1
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1
from tests.unit.knowledge_base.import_processing._import_manifest_test_support import (
    _digest_without,
    _minimal_manifest,
    _uuid7,
)


def _fixture() -> tuple[BackupInventoryCaptureV1, BackupImportManifestsV1, dict[str, bytes], dict[str, object]]:
    """从真实导入解析器生成原规范清单，仅正文使用明确测试字节。"""
    original = b"original test source"
    document = _minimal_manifest(sizes=(len(original),))
    raw_objects = document["objects"]
    assert isinstance(raw_objects, list) and isinstance(raw_objects[0], dict)
    raw_objects[0]["sha256"] = "sha256:" + hashlib.sha256(original).hexdigest()
    document["manifest_digest"] = _digest_without(document, "manifest_digest")
    package = ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(document))
    obj = package.objects[0]
    manifest = BackupImportManifestV1(package.package_ref, package.manifest_canonical_bytes)
    contents = {backup_cas_relative_path_v1(space_ref=package.space_ref, digest=obj.sha256): original}
    members: list[dict[str, object]] = []
    for payload, published in ((b"whole canonical document", False), (b"material", True), (b"evidence", True)):
        digest = hashlib.sha256(payload).hexdigest()
        locations = [backup_cas_relative_path_v1(space_ref=package.space_ref, digest="sha256:" + digest)]
        if published:
            locations.append(f"canonical/{package.space_ref}/{_uuid7(301)}/{_uuid7(302)}/sha256/"
                             f"{digest[:2]}/{digest[2:4]}/{digest}")
        for path in locations:
            contents[path] = payload
            members.append({"canonical_relative_path": path, "canonical_sha256": "sha256:" + digest,
                            "canonical_size_bytes": len(payload)})
    members.sort(key=lambda item: str(item["canonical_relative_path"]).encode())
    member: dict[str, object] = {
        "space_ref": package.space_ref, "source_ref": obj.source_ref, "source_version_ref": obj.source_version_ref,
        "import_package_ref": package.package_ref, "source_object_ref": obj.source_object_ref,
        "classification_code": obj.classification_ref, "rights_basis_ref": obj.rights_basis_ref,
        "rights_declaration_ref": _uuid7(11), "source_lineage_ref": obj.source_lineage_ref,
        "source_object_relative_path": obj.relative_path, "source_object_sha256": obj.sha256,
        "source_object_size_bytes": len(original),
        "cas_relative_path": backup_cas_relative_path_v1(space_ref=package.space_ref, digest=obj.sha256),
        "manifest_relative_path": manifest.file.relative_path, "manifest_sha256": manifest.file.sha256,
        "manifest_size_bytes": manifest.file.size_bytes, "canonical_members": members,
    }
    now = datetime.now(UTC)
    common = {"schema_version": 1, "backup_set_ref": _uuid7(300), "captured_at": now.isoformat()}
    capture = BackupInventoryCaptureV1(
        _uuid7(300), now, now + timedelta(hours=1),
        {**common, "members": [{"space_ref": package.space_ref, "access_revision": "1",
                               "active_knowledge_version_ref": _uuid7(301), "qdrant_snapshot_ref": _uuid7(303)}]},
        {**common, "members": [member]},
    )
    manifests = BackupImportManifestsV1(
        capture.backup_set_ref, hashlib.sha256(capture.source_inventory_canonical_bytes).digest(), (manifest,),
    )
    return capture, manifests, contents, member


def test_source_inventory_retains_cas_and_distinct_published_copies_and_full_manifest_sha() -> None:
    """材料/证据的 CAS 与发布副本都存在，完整清单字节摘要不能被其自摘要替代。"""
    capture, manifests, contents, _ = _fixture()
    files = manifests.verify_for(capture)
    assert len(files) == len(contents) + 1 == 7
    package = ImmutableImportPackageV1.from_canonical_bytes(manifests.manifests[0].canonical_bytes)
    assert manifests.manifests[0].file.sha256 != package.manifest_digest
    assert {item.relative_path for item in files} == {*contents, manifests.manifests[0].file.relative_path}


@pytest.mark.parametrize("mutation", ("logical_ref", "foreign_space", "wrong_digest", "different_size", "zero_size"))
def test_source_inventory_rejects_false_physical_mapping(mutation: str) -> None:
    """错误路径、跨空间、摘要冲突及非法长度均不能生成实际文件清单。"""
    _, _, _, member = _fixture()
    changed = copy.deepcopy(member)
    if mutation == "logical_ref":
        changed["cas_relative_path"] = changed["source_object_sha256"]
    elif mutation == "foreign_space":
        changed["space_ref"] = _uuid7(999)
    else:
        entries = changed["canonical_members"]
        assert isinstance(entries, list)
        if mutation == "wrong_digest":
            entries[0]["canonical_sha256"] = "sha256:" + "0" * 64
        elif mutation == "zero_size":
            entries[0]["canonical_size_bytes"] = 0
        else:
            collision = dict(entries[0])
            collision["canonical_size_bytes"] += 1
            entries.insert(1, collision)
    with pytest.raises(KnowledgeContractError):
        source_inventory_member_files_v1(changed)


def test_manifest_omission_and_self_digest_cannot_pass_original_byte_inventory() -> None:
    """缺少原包或把其自排除摘要当文件 SHA 时，捕获身份匹配仍不能通过字节复核。"""
    capture, manifests, _, member = _fixture()
    with pytest.raises(KnowledgeContractError, match="members_mismatch"):
        BackupImportManifestsV1(manifests.backup_set_ref, manifests.source_inventory_digest, ()).verify_for(capture)
    package = ImmutableImportPackageV1.from_canonical_bytes(manifests.manifests[0].canonical_bytes)
    member["manifest_sha256"] = package.manifest_digest
    # 输入 Mapping 变化不影响已冻结 capture 字节。
    assert manifests.verify_for(capture)
    changed = replace(capture, source_inventory={**dict(capture.source_inventory), "members": [member]})
    wrong = BackupImportManifestsV1(
        changed.backup_set_ref, hashlib.sha256(changed.source_inventory_canonical_bytes).digest(), manifests.manifests,
    )
    with pytest.raises(KnowledgeContractError, match="members_mismatch"):
        wrong.verify_for(changed)
