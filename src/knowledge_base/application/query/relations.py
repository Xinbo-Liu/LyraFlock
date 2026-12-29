"""核对完整目录关系、构建时效与实际索引负载，然后一次性完成材料 ACL 裁决。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, knowledge_scope_managed_v1
from agent_contracts.knowledge.evidence import ByteRangeV1, KnowledgeContentBindingV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.application.query.authorization import (
    QueryAuthorizationBasisPort,
    QueryAuthorizationContextV1,
    QueryAuthorizedContentV1,
    query_policy_allows_v1,
    query_utc_v1,
)
from knowledge_base.domain.query.models import (
    KnowledgeQueryFailure,
    QueryCatalogRecordV1,
    QueryIndexHitV1,
    require_query_digest_v1,
)
from knowledge_base.domain.query.source_freshness import verify_sealed_freshness_v1


def query_text_field_v1(row: Mapping[str, object], name: str) -> str:
    """关系必需字段缺失是完整性错误，禁止用空字符串构造看似有效的身份。

    参数:
        row（Mapping[str, object]）表示已经规范解码的数据库关系原对象。
        name（str）表示调用方固定要求读取的字段名，缺失或类型不符必须拒绝。

    返回:
        str: 原对象中非空且类型正确的指定文本字段。
    """
    value = row.get(name)
    if not isinstance(value, str) or not value:
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    return value


def query_object_field_v1(row: Mapping[str, object], name: str) -> Mapping[str, object]:
    """只读取已经规范化的完整对象，不接受字符串 JSON 或被截断的关系。

    参数:
        row（Mapping[str, object]）表示已经规范解码的数据库关系原对象。
        name（str）表示调用方固定要求读取的字段名，缺失或类型不符必须拒绝。

    返回:
        Mapping[str, object]: 原对象中指定字段的完整映射值。
    """
    value = row.get(name)
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    return value


def query_hex_digest_v1(row: Mapping[str, object], name: str) -> str:
    """固定数据库 bytea 投影转换为同一带算法摘要，不执行替代哈希。

    参数:
        row（Mapping[str, object]）表示已经规范解码的数据库关系原对象。
        name（str）表示调用方固定要求读取的字段名，缺失或类型不符必须拒绝。

    返回:
        str: 带 sha256 算法前缀且内容不变的规范摘要。
    """
    return require_query_digest_v1("sha256:" + query_text_field_v1(row, name))


@dataclass(frozen=True, slots=True, repr=False)
class QueryMaterialDecisionV1:
    """整批授权阶段完成的材料关联与期限；拒绝材料不交给正文读取者。"""

    material_ref: str
    source_ref: str
    source_version_ref: str
    allowed: bool
    expires_at: datetime
    material_record: QueryCatalogRecordV1
    source_record: QueryCatalogRecordV1
    version_record: QueryCatalogRecordV1


class QueryRelationsV1:
    """本次全部实际关系的内存索引；总上限适用于聚合全集而非每个 SQL 页。"""

    def __init__(self) -> None:
        """空实际集合不制造占位身份，后续添加必须逐项保持唯一。"""
        self._records: dict[tuple[str, str], QueryCatalogRecordV1] = {}
        self._bytes = 0

    @property
    def records(self) -> tuple[QueryCatalogRecordV1, ...]:
        """返回全部已取得记录，调用者只能在完整性闭合后对其计算集合摘要。

        返回:
            tuple[QueryCatalogRecordV1, ...]: 当前已取得全部记录的不可变序列。
        """
        return tuple(self._records.values())

    def add(self, records: tuple[QueryCatalogRecordV1, ...]) -> None:
        """同身份重复读取必须逐字相同；所有 SQL 结果共同使用一个 256/1 MiB 上限。

        参数:
            records（tuple[QueryCatalogRecordV1, ...]）表示同一调用取得的完整原始目录记录集合。
        """
        for record in records:
            identity = (record.record_kind, record.record_ref)
            previous = self._records.get(identity)
            if previous is not None:
                if previous != record:
                    raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
                continue
            self._bytes += len(record.canonical_bytes)
            self._records[identity] = record
            if len(self._records) > 256 or self._bytes > 1_048_576:
                raise KnowledgeQueryFailure(KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED)

    def get(self, kind: str, reference: str) -> QueryCatalogRecordV1:
        """任何必需关系缺件都失败，不缩为剩余可用材料。

        参数:
            kind（str）表示固定目录记录种类，不能作为任意数据库筛选表达式。
            reference（str）表示所需目录对象的原始引用，不能以另一个对象代替缺件。

        返回:
            QueryCatalogRecordV1: 种类和原引用均精确匹配的目录记录。
        """
        try:
            return self._records[(kind, reference)]
        except KeyError as error:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED) from error

    def of_kind(self, kind: str) -> tuple[QueryCatalogRecordV1, ...]:
        """在已取得全集上按固定种类取子集，不触发新的权限或数据库读取。

        参数:
            kind（str）表示固定目录记录种类，不能作为任意数据库筛选表达式。

        返回:
            tuple[QueryCatalogRecordV1, ...]: 当前已取得全集中同一种类的全部记录。
        """
        return tuple(row for row in self._records.values() if row.record_kind == kind)

    def verify_freshness(self, plan: KnowledgeQueryPlan) -> None:
        """核对版本封存的固定资料；当前访问修订与逐材料授权另行判断。"""
        try:
            verify_sealed_freshness_v1(
                space_ref=plan.space_ref,
                knowledge_version_ref=plan.knowledge_version_ref,
                snapshot_ref=plan.freshness_snapshot_ref,
                current_access_revision=plan.access_revision,
                observed_at=plan.effective_time,
                snapshot=self.get("freshness_snapshot", plan.freshness_snapshot_ref).to_object(),
                sources=[row.to_object() for row in self.of_kind("source_version")],
            )
        except (KnowledgeContractError, ValueError) as error:
            raise KnowledgeQueryFailure(KnowledgeResultReason.SNAPSHOT_UNAVAILABLE) from error

    def material_expiry(self, material_ref: str) -> datetime | None:
        """业务时间描述资料权利期限；当前主体的 ACL 截止在授权时单独收紧。"""
        material = self.get("material", material_ref).to_object()
        version = self.get("source_version", query_text_field_v1(material, "source_version_ref")).to_object()
        return None if version["rights_expires_at"] is None else query_utc_v1(version["rights_expires_at"])

    def authorize_materials(
        self,
        *,
        plan: QueryAuthorizationBasisPort,
        snapshot: CurrentUserAccessSnapshotV1,
        material_refs: tuple[str, ...],
    ) -> tuple[QueryMaterialDecisionV1, ...]:
        """先核整个候选集合的所有关系，再逐材料裁决，不提前读取任一正文。

        参数:
            plan（QueryAuthorizationBasisPort）表示当前调用已经绑定空间、版本、访问修订和原单调截止的查询计划。
            snapshot（CurrentUserAccessSnapshotV1）表示本次已核验的成员身份和组织关系快照，不能跨成员或调用复用。
            material_refs（tuple[str, ...]）表示本次必须整批检查的完整材料引用集合。

        返回:
            tuple[QueryMaterialDecisionV1, ...]: 逐项覆盖原完整材料集合的权限裁决。
        """
        if tuple(sorted(set(material_refs))) != material_refs or len(material_refs) > 20:
            raise KnowledgeQueryFailure(KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED)
        if (
            isinstance(plan, KnowledgeQueryPlan)
            and plan.material_refs_filter
            and not set(material_refs) <= set(plan.material_refs_filter)
        ):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        decisions: list[QueryMaterialDecisionV1] = []
        managed = knowledge_scope_managed_v1(
            plan.knowledge_scope, snapshot.organization_context_ref, snapshot.effective_scope_refs,
        )
        for reference in material_refs:
            material_record = self.get("material", reference)
            material = material_record.to_object()
            if material.get("material_ref") != reference:
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            version_ref = query_text_field_v1(material, "source_version_ref")
            version_record = self.get("source_version", version_ref)
            version = version_record.to_object()
            source_ref = query_text_field_v1(version, "source_ref")
            source_record = self.get("source", source_ref)
            source = source_record.to_object()
            metadata = query_object_field_v1(material, "metadata")
            document = self.get(
                "canonical_document", query_text_field_v1(material, "canonical_document_ref")
            ).to_object()
            binding = self.get("material_acl_binding", reference).to_object()
            revision = binding.get("effective_access_revision")
            policy_version = binding.get("acl_policy_version")
            if (
                type(revision) is not int
                or not 1 <= revision <= plan.access_revision
                or type(policy_version) is not int
                or policy_version < 1
                or document.get("source_version_ref") != version_ref
                or binding.get("material_ref") != reference
                or version.get("source_version_ref") != version_ref
                or source.get("source_ref") != source_ref
                or set(metadata)
                != {"parent_locator", "classification_ref", "business_effective_at", "business_timezone"}
                or metadata.get("classification_ref") != version.get("classification_ref")
                or metadata.get("business_timezone") != version.get("business_timezone")
            ):
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            policy_ref = query_text_field_v1(binding, "acl_policy_ref")
            policy = self.get("acl_policy", f"{policy_ref}:{policy_version}").to_object()
            canonical_policy = query_canonical_policy_v1(policy, space_ref=plan.space_ref)
            if (
                canonical_policy.get("acl_policy_ref") != policy_ref
                or canonical_policy.get("policy_version") != policy_version
            ):
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            allowed = query_policy_allows_v1(canonical_policy, plan=plan, snapshot=snapshot)
            # 显式撤权或权利无效仍按实际来源事实拒绝，不由用户 conflict review 覆盖。
            allowed = allowed and source.get("access_state") == "readable" and version.get("access_state") == "readable"
            allowed = allowed and version.get("currentness") == "current"
            expiry = snapshot.expires_at
            for value in (version["rights_expires_at"], None if managed else canonical_policy["expires_at"]):
                if value is not None:
                    expiry = min(expiry, query_utc_v1(value))
            allowed = allowed and (
                query_utc_v1(version.get("rights_effective_at"))
                <= plan.effective_time < expiry
            )
            # 年份和业务生效时间由证据披露并交给模型分析，不参与当前访问许可。
            decisions.append(
                QueryMaterialDecisionV1(
                    reference, source_ref, version_ref, allowed, expiry, material_record, source_record, version_record
                )
            )
        return tuple(decisions)

    def authorize_content(
        self,
        *,
        plan: KnowledgeQueryPlan,
        attempt_ref: str,
        snapshot: CurrentUserAccessSnapshotV1,
        utc_now: Callable[[], datetime],
        decisions: tuple[QueryMaterialDecisionV1, ...],
        candidates: tuple[QueryIndexHitV1, ...],
    ) -> QueryAuthorizationContextV1:
        """逐项核对索引的目录身份，再按原文摘要授予本次允许的完整对象。

        两路索引输入摘要均与数据库保存的检索输入摘要比较；资料读取、引用和数值事实
        始终绑定原文摘要。身份检查不读取正文，也不重新生成检索文本。

        参数:
            plan（KnowledgeQueryPlan）表示当前调用已经绑定空间、版本、访问修订和原单调截止的查询计划。
            attempt_ref（str）表示目标知识版本已采用的构建尝试引用。
            snapshot（CurrentUserAccessSnapshotV1）表示同次已核的原成员访问快照，随读取能力保持原截止。
            utc_now（Callable[[], datetime]）表示查询核心原时钟，由正文许可在每次实际读取时采样。
            decisions（tuple[QueryMaterialDecisionV1, ...]）表示完整候选材料集合的权限裁决，不能用引用子集替代。
            candidates（tuple[QueryIndexHitV1, ...]）表示实际通道或精确元数据产生的候选原负载。

        返回:
            QueryAuthorizationContextV1: 只允许本次计划下读取完整原证据单元的短期能力。
        """
        materials = {item.material_ref: item for item in decisions}
        allowed: list[QueryAuthorizedContentV1] = []
        for candidate in candidates:
            evidence = self.get("evidence_unit", candidate.evidence_unit_ref).to_object()
            byte_range = query_object_field_v1(evidence, "content_byte_range")
            start, end = byte_range.get("start_byte"), byte_range.get("end_byte_exclusive")
            if type(start) is not int or type(end) is not int:
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            content_digest = query_hex_digest_v1(evidence, "content_digest_hex")
            expected = (
                query_text_field_v1(evidence, "material_ref"),
                query_text_field_v1(evidence, "source_ref"),
                query_hex_digest_v1(evidence, "unit_identity_digest_hex"),
                query_hex_digest_v1(evidence, "retrieval_input_digest_hex"),
                query_hex_digest_v1(evidence, "retrieval_input_digest_hex"),
                query_hex_digest_v1(evidence, "required_relations_digest_hex"),
                query_hex_digest_v1(evidence, "point_write_digest_hex"),
            )
            if (
                evidence.get("attempt_ref") != attempt_ref
                or evidence.get("knowledge_version_ref") != plan.knowledge_version_ref
                or evidence.get("evidence_unit_ref") != candidate.evidence_unit_ref
                or expected != candidate.payload_identity
                or evidence.get("content_object_ref") != content_digest
                or evidence.get("parent_unit_ref") is not None
                or candidate.material_ref not in materials
            ):
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            decision = materials[candidate.material_ref]
            if candidate.source_ref != decision.source_ref or (
                plan.source_refs and decision.source_ref not in plan.source_refs
            ):
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            if decision.allowed:
                allowed.append(
                    QueryAuthorizedContentV1(
                        KnowledgeContentBindingV1(
                            candidate.material_ref, candidate.evidence_unit_ref, content_digest, ByteRangeV1(start, end)
                        ),
                        decision.source_ref,
                        decision.source_version_ref,
                        decision.expires_at,
                    )
                )
        return QueryAuthorizationContextV1(
            plan=plan,
            attempt_ref=attempt_ref,
            snapshot=snapshot,
            utc_now=utc_now,
            checked_material_refs=tuple(sorted(materials)),
            allowed=tuple(allowed),
        )


def query_canonical_policy_v1(row: Mapping[str, object], *, space_ref: str) -> dict[str, object]:
    """从固定扁平数据库列恢复原 ACL 规范对象，摘要由唯一 ACL 解析器复算。"""
    policy: dict[str, object] = {
        key: row.get(key) for key in ("acl_policy_ref", "policy_version", "policy_kind", "required_scope_refs")
    }
    policy["space_ref"] = space_ref
    for name in ("allow", "deny"):
        policy[name] = {
            key: row.get(f"{name}_{key}") for key in ("user_account_refs", "department_refs", "position_refs")
        }
    for name in ("effective_at", "expires_at"):
        policy[name] = None if row.get(name) is None else query_utc_v1(row[name]).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    policy["canonical_digest"] = query_hex_digest_v1(row, "canonical_digest_hex")
    return policy


def evidence_hit_from_catalog_v1(record: QueryCatalogRecordV1) -> QueryIndexHitV1:
    """精确标识单元直接使用数据库元数据，不伪造一次稠密或词法检索。

    参数:
        record（QueryCatalogRecordV1）表示当前空间与版本受控读取出的单条原证据元数据。

    返回:
        QueryIndexHitV1: 由目录原字段形成的精确候选，不包含伪造通道排名。
    """
    row = record.to_object()
    retrieval_input = query_hex_digest_v1(row, "retrieval_input_digest_hex")
    return QueryIndexHitV1(
        record.record_ref,
        0.0,
        query_text_field_v1(row, "material_ref"),
        query_hex_digest_v1(row, "unit_identity_digest_hex"),
        retrieval_input,
        retrieval_input,
        query_hex_digest_v1(row, "required_relations_digest_hex"),
        query_hex_digest_v1(row, "point_write_digest_hex"),
        source_ref=query_text_field_v1(row, "source_ref"),
    )
