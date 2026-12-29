"""共享构建前评测元数据目录与当前授权快照，正文和模型由各测试显式装配。"""

from hashlib import sha256

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeScopeV1,
    knowledge_scope_accessible_v1,
)
from knowledge_base.evaluation.dataset import EvaluationSourcePreparationV1
from knowledge_base.ports.preview import MaterialPreviewPageV1
from tests.unit.knowledge_base.query import _knowledge_query_service_test_support as fixtures

_ORIGINAL = "fd2fc03efad9a85e2c2004eecdbb65ce3baf5dc36889089718d7eb2636f99ee1"


class _ContextWorld(fixtures._World):
    """沿用原 ACL 目录样本；本读取器没有正文、模型、检索或候选执行能力。"""

    async def scope(self, *, space_ref: str, organization_context_ref: str,
                    effective_scope_refs: tuple[str, ...]) -> KnowledgeScopeV1:
        """目录替身保存实际组织，跨组织读取仍核可信管理范围。"""
        scope = fixtures._request().knowledge_scope
        assert space_ref == fixtures._ref(1)
        assert knowledge_scope_accessible_v1(scope, organization_context_ref, effective_scope_refs)
        return scope

    def __init__(self, *, denied: tuple[int, ...] = (), media: str = "xlsx") -> None:
        """两个来源使用同一原件与家族，权利证据为普通文本，没有评测格式要求。"""
        super().__init__(count=2, denied=denied)
        # 这些来源目录可见；denied 只收紧材料，保持评测目录与正文权限的独立边界。
        self.directory_policy = next(row.to_object() for row in fixtures._World().catalog
                                     if row.record_kind == "acl_policy")
        self.preparations: list[EvaluationSourcePreparationV1] = []
        self.lineages: list[dict[str, object]] = []
        self.space: dict[str, object] = {
            "space_ref": fixtures._ref(1), "state": "active", "audience_kind": "organization_private",
            "organization_context_ref": "org-one", "use_context": "general_assistance", "access_revision": 1,
        }
        for index, version in enumerate(self.sources):
            basis, declaration, lineage, package, original = (fixtures._ref(700 + 10 * index + n) for n in range(5))
            source_ref, version_ref = str(version["source_ref"]), str(version["source_version_ref"])
            raw = f"测试资料的独立使用许可 {index}".encode()
            self.preparations.append(EvaluationSourcePreparationV1(
                original, version_ref, fixtures._ref(800), "sha256:" + _ORIGINAL, "version_evaluation",
            ))
            version.update({"rights_basis_ref": basis, "rights_declaration_ref": declaration,
                            "source_lineage_ref": lineage, "import_package_ref": package})
            self.lineages.append({"space_ref": fixtures._ref(1), "source_version_ref": version_ref,
                                  "source_lineage_ref": lineage})
            self.catalog.extend((
                fixtures._row("source_rights_basis", basis, {"basis_ref": basis, "import_package_ref": package,
                    "evidence_digest": "sha256:" + sha256(raw).hexdigest(),
                    "rights_effective_at": "2026-01-01T00:00:00Z", "valid_until": None}),
                fixtures._row("source_rights_declaration", declaration, {"declaration_ref": declaration,
                    "basis_ref": basis, "space_ref": fixtures._ref(1), "source_ref": source_ref,
                    "source_version_ref": version_ref}),
            ))
        for position, row in enumerate(self.catalog):
            value = dict(row.to_object())
            if row.record_kind == "source":
                value["current_source_version_ref"] = next(
                    item["source_version_ref"] for item in self.sources if item["source_ref"] == row.record_ref
                )
            elif row.record_kind == "canonical_document":
                value.update(canonical_document_ref=row.record_ref, size_bytes=len(fixtures._BODY.encode()))
                index = next(i for i, item in enumerate(self.sources)
                             if item["source_version_ref"] == value["source_version_ref"])
                value["source_identity"] = {"source_object_ref": self.preparations[index].source_object_ref,
                                           "object_digest_hex": _ORIGINAL, "media_type": media}
            elif row.record_kind == "material":
                value.update(material_kind="prose", content_digest_hex=sha256(fixtures._BODY.encode()).hexdigest())
            self.catalog[position] = fixtures._row(row.record_kind, row.record_ref, value)

    async def page(self, *, space_ref: str, source_version_ref: str,
                   after_ref: str | None = None) -> MaterialPreviewPageV1:
        """只模拟数据库返回的原始页，空间、权利和材料关系交给正式实现核对。"""
        self.calls.append("metadata")
        assert after_ref is None and space_ref == fixtures._ref(1)
        version = next(item for item in self.sources if item["source_version_ref"] == source_version_ref)
        rows = {(row.record_kind, row.record_ref): row.to_object() for row in self.catalog}
        selected = []
        for row in self.catalog:
            material = row.to_object()
            if row.record_kind == "material" and material["source_version_ref"] == source_version_ref:
                binding = rows[("material_acl_binding", row.record_ref)]
                selected.append({"material": material,
                    "document": rows[("canonical_document", str(material["canonical_document_ref"]))],
                    "binding": binding,
                    "policy": rows[("acl_policy", f"{binding['acl_policy_ref']}:{binding['acl_policy_version']}")]})
        return MaterialPreviewPageV1(fixtures._NOW, {
            "space": self.space, "version": version,
            "source": rows[("source", str(version["source_ref"]))],
            "rights": rows[("source_rights_basis", str(version["rights_basis_ref"]))],
            "declaration": rows[("source_rights_declaration", str(version["rights_declaration_ref"]))],
            "lineage": next(item for item in self.lineages if item["source_version_ref"] == source_version_ref),
            "directories": [{"canonical_document_ref": item["document"]["canonical_document_ref"],
                             "policy": self.directory_policy} for item in selected],
        }, tuple(selected), None)


async def _request() -> CurrentUserAccessSnapshotV1:
    """每次有界读取提供新的调用对象；外部时间在当前场景中保持受控。"""
    return fixtures._request().current_user_access_snapshot
