"""对提交及历史原绑定重新核对当前元数据；不重建查询计划、不读取正文。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from agent_contracts.knowledge.context import KnowledgeScopeV1, knowledge_scope_managed_v1
from agent_contracts.knowledge.evidence import ByteRangeV1
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeAclPolicyIdentityV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeMaterialAuthorizationV1,
    KnowledgePermanentRevocationV1,
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
    KnowledgeReauthorizedDisambiguationV1,
    KnowledgeReauthorizedEvidenceV1,
)
from knowledge_base.application.query.authorization import query_utc_v1
from knowledge_base.application.query.relations import (
    QueryRelationsV1,
    query_hex_digest_v1,
    query_object_field_v1,
    query_text_field_v1,
)
from knowledge_base.ports.query import QueryCatalogPort

type ReauthorizationRequestV1 = (
    FinalizationReauthorizationRequestV1 | HistoryReauthorizationRequestV1 | CommitRecoveryReauthorizationRequestV1
)


@dataclass(frozen=True, slots=True)
class _CurrentAuthorizationBasis:
    """当前只读事务的四项实际事实，与历史查询或检索计划没有转换关系。"""

    space_ref: str
    knowledge_scope: KnowledgeScopeV1
    effective_time: datetime
    access_revision: int


def reauthorization_partition_v1(request: ReauthorizationRequestV1) -> tuple[str, str]:
    """返回原请求已绑定的空间和知识版本，不按当前新版本替换历史身份。

    参数:
        request（ReauthorizationRequestV1）表示同一端口闭集中的完整本次请求，身份和原截止不得重写。

    返回:
        tuple[str, str]: 原空间与原知识版本的二元组，不替换历史版本。
    """
    if type(request) is FinalizationReauthorizationRequestV1:
        return request.basis.query_plan.space_ref, request.basis.query_plan.knowledge_version_ref
    if type(request) in {HistoryReauthorizationRequestV1, CommitRecoveryReauthorizationRequestV1}:
        assert isinstance(request, HistoryReauthorizationRequestV1 | CommitRecoveryReauthorizationRequestV1)
        return request.space_ref, request.knowledge_version_ref
    raise TypeError("reauthorization requires an explicit request purpose")


def reauthorization_denied_v1(
    request: ReauthorizationRequestV1,
    *,
    status: KnowledgeReauthorizationStatus,
    observed_at: datetime,
    revision: int | None = None,
    revocation: KnowledgePermanentRevocationV1 | None = None,
    failure_reason: KnowledgeResultReason | None = None,
) -> KnowledgeReauthorizationResultV1:
    """拒绝路径不携带材料、策略或标签；永久状态只接受实际治理回读值。

    参数:
        request（ReauthorizationRequestV1）表示同一端口闭集中的完整本次请求，身份和原截止不得重写。
        status（KnowledgeReauthorizationStatus）表示拒绝路径对应的中立固定状态，不能包含成功正文元数据。
        observed_at（datetime）表示拒绝结果的 UTC 观测时间，由元数据事务或调用方时钟提供。
        revision（int | None）表示本次实际观察的访问修订；无法取得时保持空值。
        revocation（KnowledgePermanentRevocationV1 | None）表示同操作已生效变更及真实回答删除义务，
                不要求删除义务先完成。
        failure_reason（KnowledgeResultReason | None）仅保留已确认的容量或局部截止失败，未知原因保持空值。

    返回:
        KnowledgeReauthorizationResultV1: 不含材料标签、策略或正文绑定的拒绝结果。
    """
    space, version = reauthorization_partition_v1(request)
    return KnowledgeReauthorizationResultV1(
        status, space, version, revision, observed_at, None, (), (), (), revocation, failure_reason=failure_reason,
    )


async def reauthorize_query_metadata_v1(
    request: ReauthorizationRequestV1, *, catalog: QueryCatalogPort, deadline_boottime_ns: int
) -> KnowledgeReauthorizationResultV1:
    """重新连接读取原完整材料和绑定，再使用查询的同一规范 ACL 算法逐项裁决。

    参数:
        request（ReauthorizationRequestV1）表示新认证快照与原完整绑定，不含正文或通过标记。
        catalog（QueryCatalogPort）表示实际固定查询角色的只读连接工厂。
        deadline_boottime_ns（int）表示本次调用从原应用截止收紧的单调预算。

    返回:
        KnowledgeReauthorizationResultV1: 完整元数据允许值或不泄漏材料信息的固定拒绝结果。
    """
    relations = QueryRelationsV1()
    async with catalog.session(deadline_boottime_ns=deadline_boottime_ns) as session:
        relations.add(tuple([record async for record in session.reauthorization_records(request)]))
    return _authorization_from_records(request, relations)


def _authorization_from_records(
    request: ReauthorizationRequestV1, relations: QueryRelationsV1, *, combined: bool = False,
) -> KnowledgeReauthorizationResultV1:
    """仅从本次事务的元数据裁决原请求，保留其材料、证据顺序、历史摘要及失效上界。"""
    space, version = reauthorization_partition_v1(request)
    context = relations.get("reauthorization_context", space).to_object()
    if context.get("space_ref") != space or context.get("knowledge_version_ref") != version:
        raise ValueError("reauthorization context identity mismatch")
    observed = query_utc_v1(context.get("observed_at"))
    revision = context.get("access_revision")
    if revision is not None and (type(revision) is not int or revision < 1):
        raise ValueError("reauthorization revision invalid")
    status = context.get("status")
    if status == "permanently_unavailable":
        permanent = relations.of_kind("permanent_revocation")
        if len(permanent) != 1:
            raise ValueError("reauthorization revocation missing")
        row = permanent[0].to_object()
        proof = KnowledgePermanentRevocationV1(
            query_text_field_v1(row, "reason"),
            query_text_field_v1(row, "revocation_operation_ref"),
            query_text_field_v1(row, "deletion_obligation_ref"),
            query_utc_v1(row.get("effective_at")),
            query_text_field_v1(row, "trigger_kind"),
            query_text_field_v1(row, "trigger_ref"),
        )
        return reauthorization_denied_v1(
            request,
            status=KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE,
            observed_at=observed,
            revision=revision,
            revocation=proof,
        )
    if status in {"unavailable", "integrity_error", "temporarily_denied"}:
        return reauthorization_denied_v1(
            request,
            status=KnowledgeReauthorizationStatus(status),
            observed_at=observed,
            revision=revision,
        )
    if status != "available" or type(revision) is not int:
        raise ValueError("reauthorization context status invalid")
    if type(request) is FinalizationReauthorizationRequestV1:
        material_refs = request.basis.bound_material_refs
        evidence_refs = tuple(item.evidence_unit_ref for item in request.basis.content_bindings)
        option_inputs = request.basis.disambiguation_bindings
        alias_inputs = tuple(
            (item.identifier_alias_ref, item.material_ref, item.display_ordinal, item.public_option_id)
            for item in option_inputs
        )
    elif type(request) is HistoryReauthorizationRequestV1:
        material_refs = tuple(sorted({item.material_binding.material_ref for item in request.targets}))
        evidence_refs = tuple(
            item.evidence_unit_ref for item in request.targets if isinstance(item, KnowledgeHistoricalEvidenceBindingV1)
        )
        alias_inputs = tuple(
            (item.identifier_alias_ref, item.material_binding.material_ref, item.display_ordinal, item.public_option_id)
            for item in request.targets
            if not isinstance(item, KnowledgeHistoricalEvidenceBindingV1)
        )
    elif type(request) is CommitRecoveryReauthorizationRequestV1:
        material_refs = tuple(item.material_ref for item in request.authorization_bindings.materials)
        evidence_refs = tuple(item.evidence_unit_ref for item in request.authorization_bindings.content_bindings)
        alias_inputs = tuple(
            (item.identifier_alias_ref, item.material_ref, item.display_ordinal, item.public_option_id)
            for item in request.authorization_bindings.disambiguation_bindings
        )
    else:
        raise TypeError("reauthorization requires an explicit request purpose")
    basis = _CurrentAuthorizationBasis(space, request.knowledge_scope, observed, revision)
    decisions = relations.authorize_materials(
        plan=basis, snapshot=request.user_access_snapshot, material_refs=material_refs
    )
    # 已有全局禁读事实但尚缺有效T0证明不能当作用户临时拒绝，更不能允许正文。
    if any(
        item.source_record.to_object().get("access_state") != "readable"
        or item.version_record.to_object().get("access_state") != "readable"
        or item.version_record.to_object().get("currentness") != "current"
        for item in decisions
    ):
        return reauthorization_denied_v1(
            request, status=KnowledgeReauthorizationStatus.UNAVAILABLE, observed_at=observed, revision=revision
        )
    if any(not item.allowed for item in decisions):
        return reauthorization_denied_v1(
            request, status=KnowledgeReauthorizationStatus.TEMPORARILY_DENIED, observed_at=observed, revision=revision
        )
    ceiling = min(
        request.caller_deadline.expires_at,
        request.user_access_snapshot.expires_at,
    )
    if combined:
        # SQL 对所读材料取最早权利期限，拆回原组时按同一规则恢复该组自己的上界。
        for decision in decisions:
            expires_at = decision.version_record.to_object()["rights_expires_at"]
            if expires_at is not None:
                ceiling = min(ceiling, query_utc_v1(expires_at))
    elif context["authorization_expiry"] is not None:
        ceiling = min(ceiling, query_utc_v1(context["authorization_expiry"]))
    managed = knowledge_scope_managed_v1(request.knowledge_scope,
        request.user_access_snapshot.organization_context_ref, request.user_access_snapshot.effective_scope_refs)
    materials: dict[str, KnowledgeMaterialAuthorizationV1] = {}
    for decision in decisions:
        source = decision.version_record.to_object()
        binding = relations.get("material_acl_binding", decision.material_ref).to_object()
        policy_ref = query_text_field_v1(binding, "acl_policy_ref")
        policy_version = binding.get("acl_policy_version")
        if type(policy_version) is not int:
            raise ValueError("reauthorization policy version invalid")
        policy = relations.get("acl_policy", f"{policy_ref}:{policy_version}").to_object()
        expiry = ceiling
        for value in (source["rights_expires_at"], None if managed else policy.get("expires_at"),
                      source.get("next_transition_at")):
            if value is not None:
                expiry = min(expiry, query_utc_v1(value))
        materials[decision.material_ref] = KnowledgeMaterialAuthorizationV1(
            decision.source_ref,
            decision.source_version_ref,
            decision.material_ref,
            query_text_field_v1(source, "citation_source_label"),
            query_text_field_v1(source, "citation_version_label"),
            KnowledgeAclPolicyIdentityV1(
                policy_ref, policy_version, query_hex_digest_v1(policy, "canonical_digest_hex")
            ),
            expiry,
            query_text_field_v1(source, "citation_as_of_visibility"),
            None if source.get("business_effective_at") is None else query_utc_v1(source["business_effective_at"]),
            query_text_field_v1(source, "business_timezone"),
        )
    evidence_bindings: list[KnowledgeReauthorizedEvidenceV1] = []
    for reference in evidence_refs:
        row = relations.get("evidence_unit", reference).to_object()
        material = materials[query_text_field_v1(row, "material_ref")]
        if row.get("knowledge_version_ref") != version or row.get("attempt_ref") != context.get("accepted_attempt_ref"):
            raise ValueError("reauthorization evidence adopted identity mismatch")
        span = query_object_field_v1(row, "content_byte_range")
        start, end = span.get("start_byte"), span.get("end_byte_exclusive")
        if type(start) is not int or type(end) is not int:
            raise ValueError("reauthorization evidence range invalid")
        evidence_bindings.append(
            KnowledgeReauthorizedEvidenceV1(
                material,
                reference,
                query_hex_digest_v1(row, "unit_identity_digest_hex"),
                query_hex_digest_v1(row, "content_digest_hex"),
                ByteRangeV1(start, end),
            )
        )
    options: list[KnowledgeReauthorizedDisambiguationV1] = []
    for alias, material_ref, ordinal, public_id in alias_inputs:
        row = relations.get("identifier_alias", alias).to_object()
        material = materials[material_ref]
        if row.get("material_ref") != material_ref or row.get("source_version_ref") != material.source_version_ref:
            raise ValueError("reauthorization alias identity mismatch")
        options.append(KnowledgeReauthorizedDisambiguationV1(material, alias, ordinal, public_id))
    return KnowledgeReauthorizationResultV1(
        KnowledgeReauthorizationStatus.ALLOWED,
        space,
        version,
        revision,
        observed,
        min(material.authorization_expiry for material in materials.values()),
        tuple(materials.values()),
        tuple(evidence_bindings),
        tuple(options),
        None,
    )


async def read_related_history_v1(
    requests: tuple[HistoryReauthorizationRequestV1, ...], *, catalog: QueryCatalogPort, deadline_boottime_ns: int,
) -> tuple[KnowledgeReauthorizationResultV1, ...]:
    """同事务取得兼容原组的元数据。集合级撤销须回到逐组读取，以找到真正受影响的原绑定。"""
    first, *others = requests
    relations = QueryRelationsV1()
    async with catalog.session(deadline_boottime_ns=deadline_boottime_ns) as session:
        relations.add(tuple([record async for record in session.reauthorization_records(first, related=tuple(others))]))
    context = relations.get("reauthorization_context", first.space_ref).to_object()
    if context.get("status") != "available":
        return ()
    results = tuple(_authorization_from_records(request, relations, combined=True) for request in requests)
    for request, result in zip(requests, results, strict=True):
        result.verify_for(request)
    return results
