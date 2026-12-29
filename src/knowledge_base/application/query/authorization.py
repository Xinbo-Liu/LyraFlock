"""整批材料授权和一次性正文读取能力；不把目录对象或类型构造当成许可。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import NoReturn, Protocol, SupportsIndex

from agent_contracts.knowledge.analysis import AcceptedKnowledgeActorV1
from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeScopeV1,
    knowledge_scope_managed_v1,
)
from agent_contracts.knowledge.evidence import KnowledgeContentBindingV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.domain.governance.acl import validate_acl_policies_v1
from knowledge_base.domain.query.models import KnowledgeQueryFailure


def query_utc_v1(value: object) -> datetime:
    """将数据库 UTC 时间投影统一为 datetime，拒绝无时区或非 UTC 值；客户端时钟不决定目录时效。"""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED) from error
    else:
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(parsed):
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    return parsed.astimezone(UTC)


class QueryAuthorizationBasisPort(Protocol):
    """查询计划与元数据重授权共用的当前事实形状，不要求重建历史查询计划。"""

    @property
    def space_ref(self) -> str: ...

    @property
    def knowledge_scope(self) -> KnowledgeScopeV1: ...

    @property
    def effective_time(self) -> datetime: ...

    @property
    def access_revision(self) -> int: ...


def require_query_snapshot_v1(snapshot: CurrentUserAccessSnapshotV1, now: datetime) -> None:
    """核验本次成员访问快照，仅将其时效或摘要错误转为快照不可用。

    now 使用读取边界的实际 UTC；形成查询计划时使用数据库观测时间。
    """
    try:
        snapshot.verify_at(now)
    except KnowledgeContractError as error:
        raise KnowledgeQueryFailure(KnowledgeResultReason.SNAPSHOT_UNAVAILABLE) from error


def query_policy_allows_v1(
    policy: Mapping[str, object], *, plan: QueryAuthorizationBasisPort, snapshot: CurrentUserAccessSnapshotV1
) -> bool:
    """复核完整 ACL 摘要及本次成员访问快照，再按管理范围或普通成员的 deny、范围、allow 裁决。

    plan 绑定当前空间、知识范围、生效时间及访问修订，查询计划和重授权事实共用此依据。
    成员访问快照及组织关系不能跨成员或调用复用。
    """
    require_query_snapshot_v1(snapshot, plan.effective_time)
    actor = AcceptedKnowledgeActorV1(
        snapshot.identity_source, snapshot.user_account_ref, snapshot.organization_context_ref,
        snapshot.department_refs, snapshot.position_refs, snapshot.effective_scope_refs,
    )
    return knowledge_policy_allows_actor_v1(
        policy, space_ref=plan.space_ref, scope=plan.knowledge_scope, actor=actor, effective_time=plan.effective_time,
    )


def knowledge_policy_allows_actor_v1(
    policy: Mapping[str, object], *, space_ref: str, scope: KnowledgeScopeV1,
    actor: AcceptedKnowledgeActorV1, effective_time: datetime,
) -> bool:
    """同一 ACL 核心消费真实主体事实；当前快照时效由入站边界核验，冻结任务不伪造快照。"""
    try:
        validated = validate_acl_policies_v1([dict(policy)], space_ref=space_ref)
        if len(validated) != 1:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        envelope, _policy_kind = next(iter(validated.values()))
        verified_policy = decode_canonical_json_object_v1(
            envelope.full_canonical_bytes,
            field_name="query_acl_policy",
        )
    except KnowledgeContractError as error:
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED) from error
    if knowledge_scope_managed_v1(scope, actor.organization_context_ref, actor.effective_scope_refs):
        return True
    if scope.audience_kind is KnowledgeAudienceKind.ORGANIZATION_PRIVATE:
        if scope.organization_context_ref != actor.organization_context_ref:
            return False
    elif verified_policy["policy_kind"] != "space_authenticated":
        return False
    effective = query_utc_v1(verified_policy["effective_at"])
    expires = verified_policy["expires_at"]
    if effective > effective_time or (expires is not None and query_utc_v1(expires) <= effective_time):
        return False
    subject = {
        "user_account_refs": frozenset({(actor.identity_source, actor.user_account_ref)}),
        "department_refs": frozenset((actor.identity_source, ref) for ref in actor.department_refs),
        "position_refs": frozenset((actor.identity_source, ref) for ref in actor.position_refs),
    }

    def matches(name: str) -> bool:
        """完整结构已经过唯一 ACL 解析器校验，此处只比较确定集合。"""
        selector = verified_policy[name]
        assert isinstance(selector, Mapping)
        return any(bool(subject[key].intersection(
            (item["identity_source"], item["ref"]) for item in selector[key]
        )) for key in subject)

    if matches("deny"):
        return False
    required = verified_policy["required_scope_refs"]
    assert isinstance(required, list)
    if not set(required).issubset(actor.effective_scope_refs):
        return False
    return verified_policy["policy_kind"] == "space_authenticated" or matches("allow")


@dataclass(frozen=True, slots=True, repr=False)
class QueryAuthorizedContentV1:
    """实际整批核对后的单个完整正文身份，不能携带任意文件路径。"""

    binding: KnowledgeContentBindingV1
    source_ref: str
    source_version_ref: str
    expires_at: datetime

    def __post_init__(self) -> None:
        """将读取身份限制为该空间中已核对的来源和完整证据。"""
        if type(self.binding) is not KnowledgeContentBindingV1:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        require_uuidv7_v1(self.source_ref, field_name="source_ref")
        require_uuidv7_v1(self.source_version_ref, field_name="source_version_ref")
        query_utc_v1(self.expires_at)


class QueryAuthorizationContextV1:
    """仅原调用持有的整批许可，显式失效后无法再次读取，禁止持久化。"""

    __slots__ = ("_active", "_allowed", "_checked", "_plan", "_attempt_ref", "_snapshot", "_utc")

    def __init__(
        self,
        *,
        plan: KnowledgeQueryPlan,
        attempt_ref: str,
        snapshot: CurrentUserAccessSnapshotV1,
        utc_now: Callable[[], datetime],
        checked_material_refs: tuple[str, ...],
        allowed: tuple[QueryAuthorizedContentV1, ...],
    ) -> None:
        """由整批关系授权流程装配，保留同一查询计划、成员访问快照及已采用的构建尝试。

        checked_material_refs 包含所有已核材料，包括最终未引用的材料；allowed 保存完整允许绑定。
        每次实际读取重新采样 utc_now，不延长原快照或正文读取许可。
        """
        require_uuidv7_v1(attempt_ref, field_name="attempt_ref")
        if (type(snapshot) is not CurrentUserAccessSnapshotV1
                or snapshot.canonical_digest != plan.user_access_snapshot_digest):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        require_query_snapshot_v1(snapshot, plan.effective_time)
        if tuple(sorted(set(checked_material_refs))) != checked_material_refs or len(checked_material_refs) > 20:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        identities = [item.binding.evidence_unit_ref for item in allowed]
        if len(set(identities)) != len(identities) or any(
            item.binding.material_ref not in checked_material_refs for item in allowed
        ):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        self._plan = plan
        self._attempt_ref = attempt_ref
        self._snapshot = snapshot
        self._utc = utc_now
        self._checked = checked_material_refs
        self._allowed = allowed
        self._active = True

    def require_content(
        self, plan: KnowledgeQueryPlan, binding: KnowledgeContentBindingV1, *, now_boottime_ns: int
    ) -> tuple[str, str, str]:
        """每次打开、逐块读取与读后核对同一计划、原单调截止、当前快照及完整证据绑定。

        now_boottime_ns 必须在读取时重新采样；通过后返回原空间、知识版本和构建尝试引用。
        """
        if not self._active or plan is not self._plan or now_boottime_ns >= plan.deadline_boottime_ns:
            raise KnowledgeQueryFailure(KnowledgeResultReason.DEADLINE_EXHAUSTED)
        observed = self._utc()
        require_query_snapshot_v1(self._snapshot, observed)
        selected = next((item for item in self._allowed if item.binding == binding), None)
        if selected is None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        if observed >= selected.expires_at:
            raise KnowledgeQueryFailure(KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE)
        return plan.space_ref, plan.knowledge_version_ref, self._attempt_ref

    @property
    def checked_material_refs(self) -> tuple[str, ...]:
        """返回原整批已核材料，包含最终未引用的成员。"""
        return self._checked

    @property
    def content_bindings(self) -> tuple[KnowledgeContentBindingV1, ...]:
        """返回本次允许的完整正文绑定作为提交依据；这些值不提供后续读取许可。"""
        return tuple(item.binding for item in self._allowed)

    def invalidate(self) -> None:
        """查询正常返回、失败或取消时撤销唯一读取能力。"""
        self._active = False
        self._allowed = ()

    def __reduce_ex__(self, protocol: SupportsIndex) -> NoReturn:
        """所有 pickle 协议均拒绝序列化本次授权能力。"""
        raise TypeError("query_authorization_is_not_serializable")
