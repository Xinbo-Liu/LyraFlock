"""任务知识能力的真实查询结果与提交核对依据对象及授权替身，不构造生成草稿。"""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import NoReturn

from pydantic import JsonValue

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.dependencies import KnowledgeDependencyGroupV1
from agent_contracts.knowledge.evidence import (
    BusinessTimeContextV1,
    ByteRangeV1,
    Evidence,
    EvidenceBundle,
    EvidenceLocatorV1,
    EvidenceRankingV1,
    GroundedGenerationInputV1,
    KnowledgeContentBindingV1,
    KnowledgeFinalizationBasisV1,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.knowledge.query_request import (
    KnowledgeQueryBudgetsV1,
    KnowledgeQueryPlan,
    KnowledgeQueryRequest,
    KnowledgeQueryRoute,
)
from agent_contracts.knowledge.query_result import (
    KnowledgeQueryEnvelopeV1,
    KnowledgeQueryResult,
    KnowledgeResultReason,
)
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeAclPolicyIdentityV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
    KnowledgeMaterialAuthorizationV1,
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
    KnowledgeReauthorizedEvidenceV1,
)
from agent_contracts.knowledge.selection import KnowledgeScopeResolutionV1, KnowledgeSpaceResolutionV1
from app.schemas.context import TrustedContext

_NOW = datetime(2026, 9, 7, tzinfo=UTC)


def _uuid(index: int) -> str:
    """形成稳定 UUIDv7 资料定位，不能以测试顺序推导权限。"""
    return f"01940000-0000-7000-8000-{index:012d}"


def _values() -> dict[str, dict[str, JsonValue]]:
    """新任务只需当前公开空间范围，不引用已退出执行路径的提交协议。"""
    return {"knowledge_scope": {"schema_version": 1, "audience_kind": "platform_public",
                                 "organization_context_ref": None, "use_context": "general_assistance"}}


class _Query:
    """按收到的真实请求形成完整查询返回对象，记录三个独立授权快照和未缩减材料集合。"""

    async def resolve_default_scope(
        self, *, organization_context_ref: str, deadline: KnowledgeCallerDeadlineV1,
        preferred_scope: KnowledgeScopeV1 | None = None,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> KnowledgeSpaceResolutionV1:
        """受控 fixture 的默认只有原公共空间，不能推导其他组织或版本授权。"""
        assert organization_context_ref and deadline.deadline_boottime_ns > 0
        scope = KnowledgeScopeV1.from_canonical_bytes(canonical_json_bytes_v1(_values()["knowledge_scope"]))
        if preferred_scope is not None and preferred_scope != scope:
            return KnowledgeSpaceResolutionV1(None, None, KnowledgeResultReason.SPACE_UNCONFIGURED)
        return KnowledgeSpaceResolutionV1(scope, _uuid(1))

    async def resolve_message_scope(
        self,
        *,
        space_ref: str,
        organization_context_ref: str,
        deadline: KnowledgeCallerDeadlineV1,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> KnowledgeScopeResolutionV1:
        """资料用例替代受控空间映射，不借当前活动版本改写选择。"""
        assert space_ref == _uuid(1) and organization_context_ref
        return KnowledgeScopeResolutionV1(
            KnowledgeScopeV1.from_canonical_bytes(canonical_json_bytes_v1(_values()["knowledge_scope"]))
        )

    def __init__(self, *, change_before_write: bool) -> None:
        self.change_before_write = change_before_write
        self.checks: list[
            FinalizationReauthorizationRequestV1
            | HistoryReauthorizationRequestV1
            | CommitRecoveryReauthorizationRequestV1
        ] = []
        self.envelope: KnowledgeQueryEnvelopeV1 | None = None
        self.materials = tuple(
            KnowledgeMaterialAuthorizationV1(
                _uuid(10 + index),
                _uuid(20 + index),
                _uuid(30 + index),
                "公开资料",
                "版本一",
                KnowledgeAclPolicyIdentityV1(_uuid(40 + index), 1, "sha256:" + "a" * 64),
                _NOW + timedelta(seconds=40),
                "hidden",
                None,
                "UTC",
            )
            for index in range(3)
        )
        self.evidence = tuple(
            Evidence(
                f"CIT-{index + 1:02}",
                _uuid(50 + index),
                item.source_ref,
                item.source_version_ref,
                item.source_label,
                item.version_label,
                item.material_ref,
                "prose",
                "public",
                BusinessTimeContextV1(None, "UTC", _NOW + timedelta(days=1)),
                EvidenceLocatorV1(
                    {
                        "locator_kind": "canonical_node",
                        "node_ordinal": index + 1,
                        "node_path": ("document", "pdf-page", str(index + 1), f"text-{index + 1:06d}"),
                        "byte_range": ByteRangeV1(0, 3),
                    }
                ),
                "事实甲" if index == 0 else "事实乙",
                "sha256:" + sha256(("事实甲" if index == 0 else "事实乙").encode()).hexdigest(),
                (f"fact_{index}",),
                EvidenceRankingV1(None, index + 1, None, index + 1, "0.01"),
            )
            for index, item in enumerate(self.materials[:2])
        )

    async def query(self, request: KnowledgeQueryRequest) -> KnowledgeQueryEnvelopeV1:
        """用同一个 scope 实例、原摘要和真实形状证据形成可验证查询结果。"""
        plan = KnowledgeQueryPlan(
            request.request_digest,
            request.query_text,
            request.knowledge_scope,
            request.current_user_access_snapshot.canonical_digest,
            _uuid(1),
            1,
            KnowledgeQueryRoute.HYBRID,
            (),
            _NOW,
            _uuid(6),
            _uuid(7),
            KnowledgeQueryBudgetsV1(),
            3_000_000_000,
            source_refs=request.source_refs,
        )
        bundle = EvidenceBundle(plan.query_plan_digest, self.evidence, 10)
        input = GroundedGenerationInputV1(request.query_text, bundle, ())
        result = KnowledgeQueryResult(
            request.request_ref,
            plan.query_plan_digest,
            KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE,
            (),
            "sha256:" + "b" * 64,
            bundle,
            input,
        )
        self.envelope = KnowledgeQueryEnvelopeV1(
            result,
            KnowledgeFinalizationBasisV1(
                plan,
                tuple(item.material_ref for item in self.materials),
                tuple(
                    KnowledgeContentBindingV1(
                        item.material_ref,
                        item.evidence_unit_ref,
                        item.content_digest,
                        ByteRangeV1(0, len(item.content.encode())),
                    )
                    for item in self.evidence
                ),
                (),
            ),
        )
        return self.envelope

    async def reauthorize(
        self,
        request: FinalizationReauthorizationRequestV1
        | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
    ) -> KnowledgeReauthorizationResultV1:
        """第二次提交授权可显式变化访问版本；不隐式复用前次通过结果。"""
        self.checks.append(request)
        bound = (
            request.basis.bound_material_refs
            if isinstance(request, FinalizationReauthorizationRequestV1)
            else tuple(item.material_ref for item in request.authorization_bindings.materials)
            if isinstance(request, CommitRecoveryReauthorizationRequestV1)
            else tuple(sorted({item.material_binding.material_ref for item in request.targets}))
        )
        selected = tuple(item for item in self.materials if item.material_ref in bound)
        materials = {item.material_ref: item for item in selected}
        return KnowledgeReauthorizationResultV1(
            KnowledgeReauthorizationStatus.ALLOWED,
            _uuid(1),
            _uuid(6),
            2 if self.change_before_write and len(self.checks) == 2 else 1,
            _NOW,
            min(_NOW + timedelta(seconds=40), request.caller_deadline.expires_at,
                request.user_access_snapshot.expires_at),
            selected,
            tuple(
                KnowledgeReauthorizedEvidenceV1(
                    materials[item.material_ref],
                    item.evidence_unit_ref,
                    "sha256:" + str(index + 3) * 64,
                    item.content_digest,
                    ByteRangeV1(0, len(item.content.encode())),
                )
                for index, item in enumerate(self.evidence)
                if item.material_ref in materials
            ),
            (),
            None,
        )


def _dependency_group(query: _Query, order: tuple[int, ...] = (0,)) -> KnowledgeDependencyGroupV1:
    """同一组检索原件按当轮呈现次序绑定，重读仍使用原始材料、证据和策略。"""
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    records = []
    for ordinal, i in enumerate(order, 1):
        material, evidence = query.materials[i], query.evidence[i]
        records.append(KnowledgeHistoricalEvidenceBindingV1(
            KnowledgeHistoricalMaterialBindingV1(
                material.source_ref, material.source_version_ref, material.material_ref, material.acl_policy,
            ),
            ordinal, f"CIT-{ordinal:02}", evidence.evidence_unit_ref, "sha256:" + str(i + 3) * 64,
        ))
    return KnowledgeDependencyGroupV1(scope, _uuid(1), _uuid(6), 1, tuple(records))


class _Auth:
    """记录当前状态读取次数，每次返回新快照，不把相同测试时间当作真实认证实测。"""

    def __init__(self) -> None:
        self.snapshots: list[CurrentUserAccessSnapshotV1] = []

    async def authenticate(self, access_token: str, trace_id: str) -> NoReturn:
        """测试已在入口认证，不允许知识分流伪造第二次 Bearer 认证。"""
        raise AssertionError("知识分流不得再次解析 Bearer")

    async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
        snapshot = CurrentUserAccessSnapshotV1(
            "user_test",
            context.org_context_ref,
            (context.organization.department_id,),
            (context.organization.position_ref,) if context.organization.position_ref else (),
            tuple(sorted(context.effective_scope.scope_refs)),
            context.auth_session_ref,
            _NOW,
            _NOW + timedelta(seconds=60),
            identity_source="workbench",
        )
        self.snapshots.append(snapshot)
        return snapshot
