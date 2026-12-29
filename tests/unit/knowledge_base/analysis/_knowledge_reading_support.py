"""知识原文读取的目录、ACL、正文与分页测试世界；不承担任务编排。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from typing import Literal

from agent_contracts.knowledge.analysis import FrozenKnowledgeAnalysisAccessSnapshotV1, KnowledgeAnalysisRangeV1
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from agent_contracts.knowledge.documents import DocumentSourceChoice
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from knowledge_base.application.analysis.service import KnowledgeAnalysisServiceV1
from knowledge_base.domain.query.models import QueryCatalogRecordV1
from knowledge_base.domain.query.source_freshness import build_freshness_projection_v1
from knowledge_base.ports.analysis import AnalysisMaterialCursorV1, DocumentPolicyPageV1
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import (
    _BODY,
    _NOW,
    _ref,
    _request,
    _row,
    _World,
)


class _AnalysisWorld(_World):
    """沿用查询目录和 ACL 构造器，只补固定全文记录及可观察短事务。"""

    def __init__(self, *, nodes: int = 23, degraded: bool = False, bodies: tuple[str, ...] | None = None,
                 material_kind: Literal["prose", "table"] = "prose",
                 business_at: str | None = None, rights_expires_at: str | None = "2027-01-01T00:00:00.000000Z") -> None:
        """按给定原文构建真实范围、字节摘要和完整文档位置，默认沿用已有短正文。"""
        super().__init__(count=2, business_at=business_at, rights_expires_at=rights_expires_at)
        self.materials: list[QueryCatalogRecordV1] = []
        self.raw: dict[str, bytes] = {}
        self.policy_changes: list[dict[str, object]] = []
        self.observed = _NOW
        self.guard_status = "guarded"
        self.report_policy_override: dict[str, object] | None = None
        self.guard_depth = 0
        self.metadata_depth = 0
        self.directory_session_number = 0
        self.active_directory_session = 0
        self.candidate_session_ids: list[int] = []
        self.policy_session_ids: list[int] = []
        self.additional_document_choices: tuple[DocumentSourceChoice, ...] = ()
        self.additional_directory_records: tuple[QueryCatalogRecordV1, ...] = ()
        base = {
            row.record_kind: row.to_object()
            for row in self.catalog
            if row.record_ref
            in {
                _ref(100),
                _ref(102),
                _ref(103),
                _ref(104) + ":1",
                _ref(102),
            }
        }
        # 原查询 fixture 的主体与时效不变，另一来源只保留在封存来源宇宙中。
        base["source"] = {"source_ref": _ref(100), "access_state": "readable"}
        base["acl_policy"] = next(
            row.to_object()
            for row in self.catalog
            if row.record_kind == "acl_policy" and row.record_ref == _ref(104) + ":1"
        )
        version = dict(self.sources[0]) | {
            "source_version_digest_hex": "1" * 64,
            "rights_state": "confirmed",
            "rights_basis_ref": _ref(50),
            "rights_declaration_ref": _ref(51),
            "import_package_ref": _ref(52),
        }
        bodies = tuple([_BODY] * nodes) if bodies is None else bodies
        assert len(bodies) == nodes and all(bodies)
        body_values = list(bodies)
        if degraded:
            body_values[-1] = "完整超长原子" * 600
        full = "".join(body_values).encode()
        document = {
            "canonical_document_ref": _ref(103),
            "source_version_ref": _ref(101),
            "canonical_digest_hex": "2" * 64,
            "structural_inventory_digest_hex": "3" * 64,
            "content_object_ref": "sha256:" + sha256(full).hexdigest(),
            "size_bytes": len(full),
            "source_identity": {"source_object_ref": _ref(55), "object_digest_hex": "4" * 64, "media_type": "docx"},
        }
        offset = 0
        limitations = []
        for index, body in enumerate(body_values):
            reference = _ref(1000 + index)
            raw = body.encode()
            material = deepcopy(base["material"])
            material.update(
                {
                    "material_ref": reference,
                    "material_kind": material_kind,
                    "stable_locator_ref": f"document/项目资料 {index}/原文",
                    "content_digest_hex": sha256(raw).hexdigest(),
                    "derivation_digest_hex": "5" * 64,
                }
            )
            metadata = material["metadata"]
            assert isinstance(metadata, dict)
            parent_locator = metadata["parent_locator"]
            assert isinstance(parent_locator, dict)
            parent_locator.update(
                {
                    "node_ordinal": index + 1,
                    "node_path": ["document", f"node-{index + 1}"],
                    "byte_range": {"start_byte": offset, "end_byte_exclusive": offset + len(raw)},
                }
            )
            offset += len(raw)
            self.materials.append(
                _row(
                    "analysis_material",
                    reference,
                    {
                        "material": material,
                        "document": document,
                        "source": base["source"],
                        "version": version,
                        "binding": {
                            "material_ref": reference,
                            "acl_policy_ref": _ref(104),
                            "acl_policy_version": 1,
                            "effective_access_revision": 1,
                        },
                        "policy": base["acl_policy"],
                        "rights": {
                            "basis_ref": _ref(50),
                            "import_package_ref": _ref(52),
                            "permitted_use": ["general_assistance"],
                            "redistribution_mode": "organization_only",
                        },
                        "declaration": {
                            "space_ref": _ref(1),
                            "source_ref": _ref(100),
                            "source_version_ref": _ref(101),
                            "basis_ref": _ref(50),
                            "declaration_ref": _ref(51),
                            "permitted_use": "general_assistance",
                            "rights_expires_at": version["rights_expires_at"],
                        },
                    },
                )
            )
            self.raw[reference] = raw
            if degraded and index == nodes - 1:
                limitations.append(
                    {
                        "material_ref": reference,
                        "stable_locator_ref": f"document/项目资料 {index}/原文 #0",
                        "content_byte_range": {"start_byte": 0, "end_byte_exclusive": len(raw)},
                        "token_count": 513,
                        "reason_code": "complete_structure_exceeds_512_tokens",
                    }
                )
        manifest = {
            "space_ref": _ref(1),
            "knowledge_version_ref": _ref(2),
            "attempt_ref": _ref(3),
            "retrieval_manifest_ref": _ref(6),
            "non_retrievable_segments": {"schema_version": 1, "segments": limitations},
        }
        freshness = self.preflight_value.records[0].to_object()
        for key in ("source_version_universe_digest", "supersession_digest", "freshness_policy_digest"):
            digest = freshness[key + "_hex"]
            assert isinstance(digest, str)
            freshness[key] = "sha256:" + digest
        snapshot_digest = freshness["snapshot_digest_hex"]
        assert isinstance(snapshot_digest, str)
        self.header_value = {
            "manifest": manifest,
            "manifest_digest": "sha256:" + sha256(canonical_json_bytes_v1(manifest)).hexdigest(),
            "freshness": freshness,
            "freshness_digest": "sha256:" + snapshot_digest,
            "version": {"space_ref": _ref(1), "knowledge_version_ref": _ref(2)},
            "attempt_ref": _ref(3),
            "observed_at": _NOW.isoformat(),
            "access_revision": 1,
            "original_governance_sources": self.sources,
            "selected_source_versions": [{"source_ref": _ref(100), "source_version_ref": _ref(101)}],
        }

    @asynccontextmanager
    async def session(self, **_: object) -> AsyncIterator[_AnalysisWorld]:
        self.metadata_depth += 1
        self.directory_session_number += 1
        self.active_directory_session = self.directory_session_number
        try:
            yield self
        finally:
            self.active_directory_session = 0
            self.metadata_depth -= 1

    async def header(self, **_: object) -> QueryCatalogRecordV1:
        return _row("analysis_header", _ref(2), self.header_value)

    async def document_candidates(
        self, *, name: str | None = None, source_refs: tuple[str, ...] = (), **_: object,
    ) -> tuple[DocumentSourceChoice, ...]:
        self.candidate_session_ids.append(self.active_directory_session)
        version_label = self.sources[0]["citation_version_label"]
        business_at = self.sources[0]["business_effective_at"]
        business_timezone = self.sources[0]["business_timezone"]
        assert isinstance(version_label, str)
        assert business_at is None or isinstance(business_at, str)
        assert isinstance(business_timezone, str)
        return (
            DocumentSourceChoice(
                _ref(100),
                _ref(101),
                "HPC 服务部署手册",
                "Wind_HPC_部署手册.docx",
                published=True,
                canonical_document_refs=(_ref(103),),
                original_filenames=("Wind_HPC_部署手册.docx",),
                version_label=version_label,
                business_effective_at=business_at,
                business_timezone=business_timezone,
            ),
        ) + self.additional_document_choices

    async def document_directory_records(self) -> tuple[QueryCatalogRecordV1, ...]:
        """提供评测目录查询的原件记录；保留已登记图片及原解析声明。"""
        return (
            _row(
                "source_version",
                _ref(101),
                {
                    "source_ref": _ref(100),
                    "source_version_ref": _ref(101),
                    "source_object_ref": _ref(55),
                    "canonical_document_ref": _ref(103),
                    "object_digest_hex": "4" * 64,
                    "media_type": "docx",
                    "citation_source_label": "HPC 服务部署手册",
                    "original_filename": "Wind_HPC_部署手册.docx",
                    "parse_state": "complete",
                    "parser_identity": None,
                    "structure_counts": {"media_counts": {"observed": 1}},
                },
            ),
        ) + self.additional_directory_records

    async def document_policies(
        self,
        *,
        source_version_ref: str | None = None,
        canonical_document_refs: tuple[str, ...] = (),
        **_: object,
    ) -> DocumentPolicyPageV1:
        self.policy_session_ids.append(self.active_directory_session)
        policies: dict[str, dict[str, object]] = {}
        for row in self.materials:
            value = row.to_object()
            material, policy = value["material"], value["policy"]
            assert isinstance(material, dict) and isinstance(policy, dict)
            document_ref, policy_ref = material["canonical_document_ref"], policy["acl_policy_ref"]
            row_version = material["source_version_ref"]
            assert isinstance(document_ref, str) and isinstance(policy_ref, str) and isinstance(row_version, str)
            if ((source_version_ref is None or row_version == source_version_ref)
                    and (not canonical_document_refs or document_ref in canonical_document_refs)):
                policies[policy_ref] = policy
        material_refs: list[str] = []
        for row in self.materials:
            material = row.to_object()["material"]
            assert isinstance(material, dict)
            document_ref, row_version = material["canonical_document_ref"], material["source_version_ref"]
            assert isinstance(document_ref, str) and isinstance(row_version, str)
            if ((source_version_ref is None or row_version == source_version_ref)
                    and (not canonical_document_refs or document_ref in canonical_document_refs)):
                material_refs.append(row.record_ref)
        return DocumentPolicyPageV1(
            _ref(1),
            self.observed,
            (*(_row("acl_policy", str(ref) + ":1", policy) for ref, policy in policies.items()),),
            tuple(sorted(material_refs)),
            1 + len(self.policy_changes),
            _ref(2),
        )

    async def frozen_header(self, _: object) -> QueryCatalogRecordV1:
        return _row("analysis_header", _ref(2), self.header_value | {"observed_at": self.observed.isoformat()})

    async def material_page(
        self,
        *,
        after: AnalysisMaterialCursorV1 | None,
        source_version_refs: tuple[str, ...] = (),
        material_refs: tuple[str, ...] | None = None,
        **_: object,
    ) -> tuple[QueryCatalogRecordV1, ...]:
        self.calls.append("material-page")

        def key(row: QueryCatalogRecordV1) -> tuple[str, str, int, str]:
            material = row.to_object()["material"]
            assert isinstance(material, dict)
            metadata = material["metadata"]
            assert isinstance(metadata, dict)
            locator = metadata["parent_locator"]
            assert isinstance(locator, dict)
            version_ref, document_ref, ordinal = (
                material["source_version_ref"], material["canonical_document_ref"], locator["node_ordinal"]
            )
            assert isinstance(version_ref, str) and isinstance(document_ref, str) and isinstance(ordinal, int)
            return (
                version_ref,
                document_ref,
                ordinal,
                row.record_ref,
            )

        after_key = (
            None
            if after is None
            else (
                after.source_version_ref,
                after.canonical_document_ref,
                after.node_ordinal,
                after.material_ref,
            )
        )
        return tuple(
            row for row in sorted(self.materials, key=key)
            if (not source_version_refs or key(row)[0] in source_version_refs)
            and (material_refs is None or row.record_ref in material_refs)
            and (after_key is None or key(row) > after_key)
        )[:20]

    async def report_materials(
        self,
        *,
        material_refs: tuple[str, ...],
        **_: object,
    ) -> tuple[QueryCatalogRecordV1, ...]:
        return tuple(row for row in self.materials if row.record_ref in material_refs)

    @asynccontextmanager
    async def adoption_guard(
        self,
        *,
        report_material_refs: tuple[str, ...] | None = None,
        **_: object,
    ) -> AsyncIterator[tuple[QueryCatalogRecordV1, ...]]:
        self.guard_depth += 1
        try:
            report_policies = None
            if report_material_refs is not None:
                report_policies = []
                for row in self.materials:
                    if row.record_ref not in report_material_refs:
                        continue
                    original = row.to_object()
                    binding = original["binding"]
                    assert isinstance(binding, dict)
                    if self.report_policy_override is not None:
                        binding = binding | {
                            "acl_policy_ref": self.report_policy_override["acl_policy_ref"],
                            "acl_policy_version": self.report_policy_override["policy_version"],
                            "effective_access_revision": 1 + len(self.policy_changes),
                        }
                    report_policies.append(
                        {
                            "material_ref": row.record_ref,
                            "policy": self.report_policy_override or original["policy"],
                            "binding": binding,
                        }
                    )
            yield (
                _row(
                    "analysis_authority_context",
                    _ref(1),
                    {
                        "status": self.guard_status,
                        "observed_at": self.observed.isoformat(),
                        "access_revision": 1 + len(self.policy_changes),
                        "policy_changes": self.policy_changes,
                        "report_policies": report_policies,
                    },
                ),
            )
        finally:
            self.guard_depth -= 1

    async def read_analysis_unit(self, *, original_range: KnowledgeAnalysisRangeV1, **_: object) -> bytes:
        assert self.guard_depth == 0 and self.metadata_depth == 0
        self.calls.append("body")
        return self.raw[original_range.material_ref][: original_range.content_size_bytes]

    def analysis_service(self) -> KnowledgeAnalysisServiceV1:
        return KnowledgeAnalysisServiceV1(
            catalog=self,
            verification=self,
            content=self,
            boottime_ns=lambda: 0,
            utc_now=lambda: self.observed,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )


def _append_supplement(world: _AnalysisWorld, *, filename: str = "Wind_HPC_补充手册.docx") -> None:
    """补入同来源的完整第二版，并按 initial/supplements 关系生成真实封存快照。"""
    world.sources[1].update(source_ref=_ref(100), citation_source_label=world.sources[0]["citation_source_label"])
    for source in world.sources:
        source["current_source_version_ref"] = _ref(111)
    for index, row in enumerate(tuple(world.materials)):
        value = row.to_object()
        material, document, version, binding, rights, declaration = (
            value[key] for key in ("material", "document", "version", "binding", "rights", "declaration")
        )
        assert isinstance(material, dict) and isinstance(document, dict) and isinstance(version, dict)
        assert isinstance(binding, dict) and isinstance(rights, dict) and isinstance(declaration, dict)
        reference = _ref(3000 + index)
        material.update(material_ref=reference, source_version_ref=_ref(111), canonical_document_ref=_ref(113))
        document.update(source_version_ref=_ref(111), canonical_document_ref=_ref(113))
        identity = document["source_identity"]
        assert isinstance(identity, dict)
        identity["source_object_ref"] = _ref(65)
        version.update(world.sources[1])
        version.update(source_version_digest_hex="6" * 64, rights_declaration_ref=_ref(61), import_package_ref=_ref(62))
        binding["material_ref"] = reference
        rights["import_package_ref"] = _ref(62)
        declaration.update(source_version_ref=_ref(111), declaration_ref=_ref(61))
        world.materials.append(_row("analysis_material", reference, value))
        world.raw[reference] = world.raw[row.record_ref]
    world.additional_document_choices = (
        DocumentSourceChoice(
            _ref(100), _ref(111), "HPC 服务部署手册", filename, published=True,
            canonical_document_refs=(_ref(113),), original_filenames=(filename,),
        ),
    )
    world.additional_directory_records = (
        _row("source_version", _ref(111), {
            "source_ref": _ref(100), "source_version_ref": _ref(111), "source_object_ref": _ref(65),
            "canonical_document_ref": _ref(113), "object_digest_hex": "4" * 64, "media_type": "docx",
            "citation_source_label": "HPC 服务部署手册", "original_filename": filename,
            "parse_state": "complete", "parser_identity": None,
            "structure_counts": {"media_counts": {"observed": 1}},
        }),
    )
    snapshot = build_freshness_projection_v1(
        space_ref=_ref(1), knowledge_version_ref=_ref(2), access_revision=1,
        evaluated_at="2026-09-07T00:00:00.000000Z", sources=world.sources,
        lineages=[{
            "schema_version": "kb.source-lineage/1", "source_lineage_ref": _ref(500 + index),
            "space_ref": _ref(1), "source_version_ref": _ref(version),
            "previous_source_version_ref": None if index == 0 else _ref(101),
            "relation_kind": "initial" if index == 0 else "supplements",
            "effective_at": "2026-01-01T00:00:00.000000Z",
        } for index, version in enumerate((101, 111))],
        snapshot_ref=_ref(4),
    )
    snapshot["knowledge_version_ref"] = _ref(2)
    world.preflight_value = replace(world.preflight_value, records=(_row("freshness_snapshot", _ref(4), snapshot),))
    freshness = dict(snapshot)
    for key in ("source_version_universe_digest", "supersession_digest", "freshness_policy_digest"):
        digest = snapshot[key + "_hex"]
        assert isinstance(digest, str)
        freshness[key] = "sha256:" + digest
    digest = snapshot["snapshot_digest_hex"]
    assert isinstance(digest, str)
    world.header_value.update(
        freshness=freshness, freshness_digest="sha256:" + digest,
        original_governance_sources=world.sources, selected_source_versions=snapshot["source_items"],
    )


async def _freeze(
    world: _AnalysisWorld,
    snapshot: CurrentUserAccessSnapshotV1 | None = None,
) -> FrozenKnowledgeAnalysisAccessSnapshotV1:
    request = _request()
    return await world.analysis_service().freeze_analysis(
        scope=request.knowledge_scope,
        snapshot=request.current_user_access_snapshot if snapshot is None else snapshot,
        source_refs=(_ref(100),),
        deadline_boottime_ns=20_000_000_000,
    )
