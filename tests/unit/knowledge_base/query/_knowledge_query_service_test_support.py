"""共享知识查询的目录世界、正文与请求构造器。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan, KnowledgeQueryRequest
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.sources import VisibleSourceVersionV1
from knowledge_base.application.query.authorization import QueryAuthorizationContextV1
from knowledge_base.application.query.service import KnowledgeQueryServiceV1
from knowledge_base.domain.query.models import (
    KnowledgeQueryFailure,
    QueryCatalogRecordV1,
    QuerySufficiencyThresholdsV1,
)
from knowledge_base.domain.query.source_freshness import build_freshness_projection_v1
from knowledge_base.ports.query import (
    QueryChannelsV1,
    QueryPreflightV1,
    SpaceSourceInventoryV1,
)

_NOW = datetime(2026, 9, 7, tzinfo=UTC)

_BODY = "文档 DOC-123456 的本期公开说明。"


def _ref(index: int) -> str:
    return f"01940000-0000-7000-8000-{index:012d}"


def _row(kind: str, reference: str, value: dict[str, object]) -> QueryCatalogRecordV1:
    return QueryCatalogRecordV1(kind, reference, canonical_json_bytes_v1(value))


def _request(text: str = "文档 DOC-123456") -> KnowledgeQueryRequest:
    snapshot = CurrentUserAccessSnapshotV1(
        "user-one",
        "org-one",
        (),
        (),
        (),
        "session-one",
        _NOW,
        _NOW + timedelta(minutes=1),
        identity_source="workbench",
    )
    return KnowledgeQueryRequest(
        _ref(90),
        "conv-one",
        "msg-one",
        text,
        KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org-one", use_context="general_assistance"),
        snapshot,
        KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=30), 30_000_000_000),
    )


class _World:
    """只提供原始元数据与受监控 I/O；授权和公开结果必须由正式服务计算。"""

    def __init__(self, *, count: int = 1, denied: tuple[int, ...] = (), conflict: bool = False,
                 business_at: str | None = None, rights_expires_at: str | None = "2027-01-01T00:00:00.000000Z") -> None:
        self.calls: list[str] = []
        self.body_contexts: list[QueryAuthorizationContextV1] = []
        self.fail_gate = False
        self.hold_body = False
        self.catalog: list[QueryCatalogRecordV1] = []
        self.alias_rows: list[QueryCatalogRecordV1] = []
        self.units: list[QueryCatalogRecordV1] = []
        self.bodies: dict[str, str] = {}
        self.sources: list[dict[str, object]] = []
        for index in range(count):
            source, version, material, document, policy, evidence = (_ref(index * 10 + 100 + n) for n in range(6))
            source_row: dict[str, object] = {
                "source_ref": source,
                "source_version_ref": version,
                "current_source_version_ref": version,
                "currentness": "current",
                "access_state": "readable",
                "conflict_group_ref": _ref(80) if conflict else None,
                "business_effective_at": business_at,
                "business_timezone": "UTC",
                "rights_effective_at": "2026-01-01T00:00:00.000000Z",
                "rights_expires_at": rights_expires_at,
                "next_transition_at": None,
                "classification_ref": "public",
                "citation_source_label": f"公开来源{index+1}",
                "citation_version_label": "2026版",
                "citation_as_of_visibility": "hidden",
            }
            self.sources.append(source_row)
            selector = {
                "user_account_refs": [{"identity_source": "workbench", "ref": "user-one"}],
                "department_refs": [],
                "position_refs": [],
            }
            empty: dict[str, list[dict[str, str]]] = {name: [] for name in selector}
            acl: dict[str, Any] = {
                "space_ref": _ref(1),
                "acl_policy_ref": policy,
                "policy_version": 1,
                "policy_kind": "restricted",
                "allow": selector,
                "deny": selector if index in denied else empty,
                "required_scope_refs": [],
                "effective_at": "2026-01-01T00:00:00.000000Z",
                "expires_at": None,
            }
            digest = sha256(canonical_json_bytes_v1(acl)).hexdigest()
            flat = {key: value for key, value in acl.items() if key not in {"allow", "deny"}}
            flat.update({f"{name}_{key}": value for name in ("allow", "deny") for key, value in acl[name].items()})
            flat["canonical_digest_hex"] = digest
            content = sha256(_BODY.encode()).hexdigest()
            self.catalog.extend(
                (
                    _row("source", source, {"source_ref": source, "access_state": "readable"}),
                    _row(
                        "material",
                        material,
                        {
                            "material_ref": material,
                            "material_kind": "prose",
                            "source_version_ref": version,
                            "canonical_document_ref": document,
                            "metadata": {
                                "classification_ref": "public",
                                "business_effective_at": business_at,
                                "business_timezone": "UTC",
                                "parent_locator": {
                                    "locator_kind": "canonical_node",
                                    "node_ordinal": 1,
                                    "node_path": ["document", "text-1"],
                                    "byte_range": {"start_byte": 0, "end_byte_exclusive": len(_BODY.encode())},
                                },
                            },
                        },
                    ),
                    _row(
                        "canonical_document",
                        document,
                        {
                            "source_version_ref": version,
                            "source_identity": {
                                "source_object_ref": document,
                                "object_digest_hex": content,
                                "media_type": "docx",
                            },
                        },
                    ),
                    _row(
                        "material_acl_binding",
                        material,
                        {
                            "material_ref": material,
                            "acl_policy_ref": policy,
                            "acl_policy_version": 1,
                            "effective_access_revision": 1,
                        },
                    ),
                    _row("acl_policy", policy + ":1", flat),
                )
            )
            unit = _row(
                "evidence_unit",
                evidence,
                {
                    "evidence_unit_ref": evidence,
                    "source_ref": source,
                    "material_ref": material,
                    "attempt_ref": _ref(3),
                    "knowledge_version_ref": _ref(2),
                    "content_digest_hex": content,
                    "retrieval_input_digest_hex": content,
                    "content_object_ref": "sha256:" + content,
                    "content_byte_range": {"start_byte": 0, "end_byte_exclusive": len(_BODY.encode())},
                    "parent_unit_ref": None,
                    "token_count": 10,
                    "unit_identity_digest_hex": "a" * 64,
                    "required_relations_digest_hex": "b" * 64,
                    "point_write_digest_hex": "c" * 64,
                },
            )
            self.units.append(unit)
            self.alias_rows.append(
                _row(
                    "identifier_alias",
                    _ref(index + 500),
                    {
                        "identifier_type": "document_code",
                        "normalized_value": "DOC-123456",
                        "material_ref": material,
                        "source_version_ref": version,
                    },
                )
            )
        snapshot = build_freshness_projection_v1(
            space_ref=_ref(1),
            knowledge_version_ref=_ref(2),
            access_revision=1,
            evaluated_at="2026-09-07T00:00:00.000000Z",
            sources=self.sources.copy(),
            lineages=[],
            snapshot_ref=_ref(4),
        )
        snapshot["knowledge_version_ref"] = _ref(2)
        self.preflight_value = QueryPreflightV1(
            _ref(1), 1, _ref(2), _ref(4), _ref(3), "kb_fixture", _NOW, (_row("freshness_snapshot", _ref(4), snapshot),)
        )

    async def verify(self, *_: object, **__: object) -> QuerySufficiencyThresholdsV1:
        self.calls.append("gate")
        if self.fail_gate:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        return QuerySufficiencyThresholdsV1("0.5")

    @asynccontextmanager
    async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[_World]:
        assert deadline_boottime_ns > 0
        self.calls.append("open")
        try:
            yield self
        finally:
            self.calls.append("close")

    async def preflight(self, _: object) -> QueryPreflightV1:
        self.calls.append("preflight")
        return self.preflight_value

    async def selected_scope(self, space_ref: str, organization_context_ref: str,
                                 *, effective_scope_refs: tuple[str, ...] = ()) -> KnowledgeScopeV1:
        """当前 fixture 只消费已经确定的范围，指定空间解析由专用目录测试覆盖。"""
        raise AssertionError(f"unexpected scope resolution: {space_ref}, {organization_context_ref}")

    async def resolve_space(self, scope: KnowledgeScopeV1) -> str:
        """固定查询核心 fixture 不隐式开启默认空间选择。"""
        raise AssertionError("default scope resolution is outside this query fixture")

    async def source_inventory(self, _: KnowledgeScopeV1, selected_refs: tuple[str, ...]) -> SpaceSourceInventoryV1:
        raise AssertionError(f"source inventory is outside this query fixture: {selected_refs}")

    async def visible_source_versions(
        self, source_version_refs: tuple[str, ...], snapshot: CurrentUserAccessSnapshotV1,
    ) -> tuple[VisibleSourceVersionV1, ...]:
        """整份资料目录的权限由独立目录场景验证，本检索夹具不能隐式放行。"""
        raise AssertionError("source directory authorization is outside this query fixture")

    async def require_unchanged(self, _: object) -> None:
        self.calls.append("recheck")

    async def governance(self, _: object) -> AsyncIterator[QueryCatalogRecordV1]:
        for source in self.sources:
            yield _row("source_version", str(source["source_version_ref"]), source)

    async def reauthorization_records(
        self, _: object, *, related: tuple[object, ...] = (),
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        """返回重新连接时的原始事实；正式 ACL 和绑定核验仍由服务执行。"""
        self.calls.append("reauthorization-metadata")
        yield _row(
            "reauthorization_context",
            _ref(1),
            {
                "space_ref": _ref(1),
                "knowledge_version_ref": _ref(2),
                "access_revision": 1,
                "observed_at": "2026-09-07T00:00:00.000000Z",
                "status": "available",
                "accepted_attempt_ref": _ref(3),
                "authorization_expiry": self.sources[0]["rights_expires_at"],
            },
        )
        for row in self.catalog + self.units + self.alias_rows:
            yield row
        async for row in self.governance(None):
            yield row

    async def aliases(self, plan: KnowledgeQueryPlan, *_: object) -> AsyncIterator[QueryCatalogRecordV1]:
        for row in self.alias_rows:
            if not plan.material_refs_filter or row.to_object()["material_ref"] in plan.material_refs_filter:
                yield row

    async def relations(
        self, _: object, *, evidence_refs: tuple[str, ...], material_refs: tuple[str, ...]
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        for row in self.catalog:
            yield row
        for row in self.units:
            if row.record_ref in evidence_refs:
                yield row

    async def material_evidence(self, _: object, material_ref: str) -> AsyncIterator[QueryCatalogRecordV1]:
        for row in self.units:
            if row.to_object()["material_ref"] == material_ref:
                yield row

    async def document_members(
        self, plan: KnowledgeQueryPlan, selected_material_ref: str
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        self.calls.append("document-members")
        selected = next(
            row.to_object()
            for row in self.catalog
            if row.record_kind == "material" and row.record_ref == selected_material_ref
        )
        materials = tuple(
            row
            for row in self.catalog
            if row.record_kind == "material"
            and row.to_object()["source_version_ref"] == selected["source_version_ref"]
            and row.to_object()["canonical_document_ref"] == selected["canonical_document_ref"]
            and (not plan.material_refs_filter or row.record_ref in plan.material_refs_filter)
        )
        for row in materials[:21]:
            yield row
        material_refs = {row.record_ref for row in materials[:21]}
        count = 0
        for row in self.units:
            unit = row.to_object()
            if (
                unit["material_ref"] in material_refs
                and unit["knowledge_version_ref"] == plan.knowledge_version_ref
                and unit["attempt_ref"] == self.preflight_value.attempt_ref
            ):
                yield row
                count += 1
                if count == 21:
                    break

    async def retrieve(self, plan: KnowledgeQueryPlan, **__: object) -> QueryChannelsV1:
        self.calls.append("hybrid")
        from knowledge_base.application.query.relations import evidence_hit_from_catalog_v1

        hits = tuple(
            replace(evidence_hit_from_catalog_v1(row), score=0.9)
            for row in self.units
            if not plan.material_refs_filter or row.to_object()["material_ref"] in plan.material_refs_filter
        )
        return QueryChannelsV1(hits, hits, False, False)

    def count_tokens(self, _: str) -> int:
        return 10

    def read(self, *, authorization: QueryAuthorizationContextV1, plan: Any, binding: Any) -> str:
        authorization.require_content(plan, binding, now_boottime_ns=1_000_000_000)
        self.calls.append("body")
        self.body_contexts.append(authorization)
        if self.hold_body:
            current = asyncio.current_task()
            assert current is not None
            current.cancel()
        return self.bodies.get(binding.evidence_unit_ref, _BODY)

    def extract(self, _: object, *, native_sources: object) -> tuple[()]:
        return ()

    def service(self) -> KnowledgeQueryServiceV1:
        return KnowledgeQueryServiceV1(
            catalog=self,
            index=self,
            verification=self,
            tokenizer=self,
            content=self,
            numeric=self,
            boottime_ns=lambda: 1_000_000_000,
            utc_now=lambda: _NOW,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
