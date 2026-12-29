"""空间发布的固定确认范围、阶段和停止语义；不依赖页面或运行宿主。"""

from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import Literal

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.domain.governance.control import (
    AdministrativeCommandRequestV1,
    AdministrativeCommandTypeV1,
    SourceGovernanceReviewItemV1,
)
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.management_catalog import (
    CatalogDigestV1,
    CatalogReferenceV1,
    CatalogRevisionV1,
    CatalogTimestampV1,
)
from knowledge_base.domain.governance.rights import SourceRightsConfirmationItemV1, SourceRightsConfirmPayloadV1

type PublicationPhaseV1 = Literal[
    "confirming_usage",
    "waiting_for_sync",
    "building",
    "awaiting_confirmation",
    "activating",
    "verifying",
    "blocked",
    "stopping",
    "stopped",
    "published",
]
type PublicationStepKindV1 = Literal["usage", "build", "activate"]
type PublicationActionV1 = Literal["confirm", "reconfirm", "retry", "stop"]
PUBLICATION_COMMAND_V1 = "space.publication.v1"
TERMINAL_PUBLICATION_PHASES_V1 = frozenset({"stopped", "published"})


@dataclass(frozen=True, slots=True)
class PublicationPolicyV1:
    """空间策略修订只作用于此后首次确认的流程。"""

    space_ref: CatalogReferenceV1
    revision: CatalogRevisionV1
    require_second_confirmation: bool


@dataclass(frozen=True, slots=True)
class PublicationExceptionRefV1:
    """草稿和确认快照仅公开例外身份与内容摘要，详细条款单独持久化。"""

    source_version_ref: CatalogReferenceV1
    terms_digest: CatalogDigestV1


@dataclass(frozen=True, slots=True)
class PublicationSelectionV1:
    """草稿中的采用范围、版本例外和显式冲突决定，不产生使用条件确认。"""

    excluded_version_refs: tuple[CatalogReferenceV1, ...] = ()
    exceptions: tuple[PublicationExceptionRefV1, ...] = ()
    conflicts: tuple[SourceGovernanceReviewItemV1, ...] = ()
    mode: Literal["all", "selected"] = "all"
    included_version_refs: tuple[CatalogReferenceV1, ...] = ()

    def __post_init__(self) -> None:
        """保存前拒绝重复身份及超出单次空间发布容量的输入。"""
        for refs in (
            self.excluded_version_refs,
            self.included_version_refs,
            tuple(item.source_version_ref for item in self.exceptions),
            tuple(item.source_version_ref for item in self.conflicts),
        ):
            if len(refs) > 1000 or tuple(sorted(set(refs))) != refs:
                raise KnowledgeContractError("publication_selection_invalid")
        if (self.mode not in {"all", "selected"}
                or self.mode == "all" and self.included_version_refs
                or self.mode == "selected" and self.excluded_version_refs):
            raise KnowledgeContractError("publication_selection_invalid")


@dataclass(frozen=True, slots=True)
class PublicationDraftChangeV1:
    """选择和冲突的有界更新；例外条款按版本独立更新。"""

    excluded_version_refs: tuple[CatalogReferenceV1, ...] = ()
    conflicts: tuple[SourceGovernanceReviewItemV1, ...] = ()
    mode: Literal["all", "selected"] = "all"
    included_version_refs: tuple[CatalogReferenceV1, ...] = ()
    remove_exception_refs: tuple[CatalogReferenceV1, ...] = ()

    def __post_init__(self) -> None:
        """保证选择和失效项清理均使用排序去重后的固定身份。"""
        PublicationSelectionV1(self.excluded_version_refs, (), self.conflicts, self.mode, self.included_version_refs)
        if (len(self.remove_exception_refs) > 1000
                or tuple(sorted(set(self.remove_exception_refs))) != self.remove_exception_refs):
            raise KnowledgeContractError("publication_selection_invalid")


@dataclass(frozen=True, slots=True)
class PublicationExceptionTermsV1:
    """后台只读取当前确认修订内所需的有限例外条款。"""

    items: tuple[SourceRightsConfirmationItemV1, ...]


@dataclass(frozen=True, slots=True)
class PublicationDraftV1:
    """草稿由空间和原操作者共同限定，修订用于避免不同标签页互相覆盖。"""

    space_ref: CatalogReferenceV1
    revision: CatalogRevisionV1
    selection: PublicationSelectionV1
    updated_at: CatalogTimestampV1 | None


@dataclass(frozen=True, slots=True)
class PublicationSourceV1:
    """发布范围的来源身份及安全摘要，不保存资料正文或秘密。"""

    source_ref: CatalogReferenceV1
    source_version_ref: CatalogReferenceV1
    source_label: str
    version_label: str
    scope_digest: CatalogDigestV1
    rights_digest: CatalogDigestV1 | None
    pending_use: bool
    conflict_group_ref: CatalogReferenceV1 | None
    prior_conflict_group_refs: tuple[CatalogReferenceV1, ...]


@dataclass(frozen=True, slots=True)
class PublicationSourcePageV1:
    """按来源版本游标浏览可采用资料；发布确认以服务端快照为准。"""

    items: tuple[PublicationSourceV1, ...]
    next_after_ref: CatalogReferenceV1 | None
    total: int


@dataclass(frozen=True, slots=True)
class PublicationCandidateV1:
    """与当前确认输入一致的已封存候选；复用仍保留原构建操作身份。"""

    knowledge_version_ref: CatalogReferenceV1
    build_operation_ref: CatalogReferenceV1
    state_revision: CatalogRevisionV1


@dataclass(frozen=True, slots=True)
class PublicationSnapshotV1:
    """服务端预检与确认的范围摘要；可确认的范围不依赖页面分页。"""

    space_ref: CatalogReferenceV1
    access_revision: CatalogRevisionV1
    rule_revision: CatalogRevisionV1
    active_knowledge_version_ref: CatalogReferenceV1 | None
    policy: PublicationPolicyV1
    draft_revision: CatalogRevisionV1
    selection: PublicationSelectionV1
    sources: tuple[PublicationSourceV1, ...]
    excluded_sources: tuple[PublicationSourceV1, ...]
    blockers: tuple[str, ...]
    snapshot_digest: CatalogDigestV1
    reusable_candidate: PublicationCandidateV1 | None = None

    @property
    def review(self) -> tuple[SourceGovernanceReviewItemV1, ...]:
        """只从服务端已确认集合派生构建评审，后到资料不能被静默加入。"""
        return tuple(
            SourceGovernanceReviewItemV1(item.source_version_ref, item.conflict_group_ref) for item in self.sources
        )


@dataclass(frozen=True, slots=True)
class PublicationUsageBlockerV1:
    """当前采用版本缺少有效条款的原因；条款来源决定相应编辑入口。"""

    source_version_ref: CatalogReferenceV1
    terms_source: Literal["space_rule", "version_exception"]
    reason: Literal["missing", "not_yet_valid", "expired"]


@dataclass(frozen=True, slots=True)
class PublicationPreflightV1:
    """当前预检的可修正原因与固定确认快照分开，历史快照保持原始内容。"""

    snapshot: PublicationSnapshotV1
    usage_blockers: tuple[PublicationUsageBlockerV1, ...]


@dataclass(frozen=True, slots=True)
class PublicationStepV1:
    """子步骤固定一次命令身份，失败后的新尝试保留原关联。"""

    step_ref: CatalogReferenceV1
    kind: PublicationStepKindV1
    ordinal: int
    attempt: int
    confirmation_revision: int
    operation_ref: CatalogReferenceV1
    request_digest: CatalogDigestV1
    state: Literal[
        "prepared",
        "superseded",
        "accepted",
        "running",
        "succeeded",
        "failed_retryable",
        "failed_terminal",
        "result_unknown",
    ]
    accepted_at: CatalogTimestampV1 | None
    completed_at: CatalogTimestampV1 | None
    failure_code: str | None


@dataclass(frozen=True, slots=True)
class PublicationViewV1:
    """空间发布的状态投影，不包含持久租约、授权凭据或子命令载荷。"""

    publication_ref: CatalogReferenceV1
    space_ref: CatalogReferenceV1
    revision: CatalogRevisionV1
    confirmation_revision: int
    phase: PublicationPhaseV1
    stop_requested: bool
    require_second_confirmation: bool
    candidate_version_ref: CatalogReferenceV1 | None
    snapshot: PublicationSnapshotV1
    steps: tuple[PublicationStepV1, ...]
    actions: tuple[PublicationActionV1, ...]
    blocker: str | None
    accepted_at: CatalogTimestampV1
    completed_at: CatalogTimestampV1 | None
    observed_at: CatalogTimestampV1


@dataclass(frozen=True, slots=True)
class SpaceRulePublicationV1:
    """空间规则只对一组经核实的上传生效；该身份没有账户或通用管理角色。"""

    publication_ref: CatalogReferenceV1
    space_ref: CatalogReferenceV1
    rule_operation_ref: CatalogReferenceV1
    rule_revision: CatalogRevisionV1
    upload_operation_refs: tuple[CatalogReferenceV1, ...]

    def to_json_object(self) -> dict[str, object]:
        """发布父子操作共用这一来源；JSON 数组保持冻结时的顺序。"""
        return {**asdict(self), "upload_operation_refs": list(self.upload_operation_refs)}


@dataclass(frozen=True, slots=True)
class PublicationClaimV1:
    """后台领取只绑定原发布及持久租约，不能自报其他账号的权限。"""

    publication: PublicationViewV1
    lease_ref: CatalogReferenceV1
    request_digest: CatalogDigestV1
    retry_requested: bool
    rule_origin: SpaceRulePublicationV1 | None = None
    access_revision: CatalogRevisionV1 = "0"
    sync_pending: bool = False


def publication_request_digest_v1(space_ref: str, snapshot_digest: str, draft_revision: str) -> bytes:
    """首次确认的请求身份固定用户实际确认的草稿和完整快照。"""
    return sha256(
        canonical_json_bytes_v1(
            {
                "space_ref": space_ref,
                "snapshot_digest": snapshot_digest,
                "draft_revision": draft_revision,
            }
        )
    ).digest()


def publication_usage_batch_v1(
    snapshot: PublicationSnapshotV1,
    remaining: tuple[str, ...],
    *,
    operation_ref: str,
    access_revision: int,
    authority: ManagementAccessContextV1 | SpaceRulePublicationV1,
    exception_terms: tuple[SourceRightsConfirmationItemV1, ...] = (),
) -> AdministrativeCommandRequestV1 | None:
    """按原规则修订、50 项和规范字节上限分批；已成功项不再加入后续批次。"""
    expected = {item.source_version_ref: item.terms_digest for item in snapshot.selection.exceptions}
    exceptions = {item.source_version_ref: item.exception_terms for item in exception_terms}
    for ref in remaining[:50]:
        if ref in expected:
            terms = exceptions.get(ref)
            if (terms is None or "sha256:" + sha256(canonical_json_bytes_v1(
                    terms.to_canonical_object())).hexdigest() != expected[ref]):
                raise KnowledgeContractError("publication_exception_snapshot_invalid")
    identity: Literal["workbench", "space_rule"]
    if isinstance(authority, SpaceRulePublicationV1):
        identity, operator = "space_rule", authority.rule_operation_ref
    else:
        identity, operator = authority.actor.identity_source, authority.actor.user_account_ref
    selected: list[SourceRightsConfirmationItemV1] = []
    result = None
    for ref in remaining[:50]:
        selected.append(SourceRightsConfirmationItemV1(ref, exceptions.get(ref)))
        request = AdministrativeCommandRequestV1(
            operation_ref,
            AdministrativeCommandTypeV1.SOURCE_RIGHTS_CONFIRM,
            snapshot.space_ref,
            access_revision,
            SourceRightsConfirmPayloadV1(
                operator,
                int(snapshot.rule_revision),
                tuple(selected),
                operator_identity_source=identity,
            ),
        )
        if len(request.canonical_bytes) > 60_000:
            if result is None:
                raise KnowledgeContractError("publication_confirmation_too_large")
            break
        result = request
    return result
