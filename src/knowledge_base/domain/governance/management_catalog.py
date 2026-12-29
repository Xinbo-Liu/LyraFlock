"""管理目录的不可变字段投影；数据库解码和 HTTP/OpenAPI 共用这些类型。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum
from typing import Annotated, ClassVar, Literal

from agent_contracts.knowledge.purpose import require_knowledge_use_context_v1
from knowledge_base.domain.governance.control import (
    KnowledgeAudienceKindV1,
    OperationCommandTypeV1,
    OperationProgressPhaseV1,
    OperationProgressV1,
    OperationStateV1,
    SourceGovernanceReviewItemV1,
)
from knowledge_base.domain.governance.outbox import OutboxTaskStateV1, OutboxTaskTypeV1
from knowledge_base.domain.governance.rights import SourceUseTermsV1

# 标量元数据只由目录解码器解释，不引入 HTTP 或校验框架依赖。
type CatalogReferenceV1 = Annotated[str, "uuid7"]
type CatalogDigestV1 = Annotated[str, "sha256"]
type CatalogRevisionV1 = Annotated[str, "revision"]
type CatalogTimestampV1 = Annotated[str, "timestamp"]
type CatalogCountV1 = Annotated[int, "nonnegative"]
type CatalogJsonV1 = None | bool | int | float | str | list[CatalogJsonV1] | dict[str, CatalogJsonV1]
type SourceRightsStateV1 = Literal["pending_confirmation", "expired", "confirmed"]
type SourceContentRetentionStateV1 = Literal["retained", "pending_deletion", "deleted", "unknown"]
type SourceRestoreReasonV1 = Literal[
    "available", "management_access_denied", "source_restore_state_changed", "source_restore_window_expired",
    "space_access_revision_conflict", "space_state_disallows_command",
    "source_restore_version_unavailable", "source_restore_package_unavailable",
    "source_restore_rights_not_effective", "source_restore_rights_expired",
    "source_restore_rights_unavailable", "source_restore_acl_unavailable", "source_permanent_deletion_started",
]
type BuildScopeV1 = Literal["document", "space"]


@dataclass(frozen=True, slots=True)
class SpaceUsageRuleRecordV1:
    """空间当前默认声明的原操作者记录，不代替资料自身的授权。"""

    terms: SourceUseTermsV1
    operator_identity_source: Literal["workbench"]
    operator_ref: str
    operation_ref: CatalogReferenceV1
    confirmed_at: CatalogTimestampV1
    auto_publish_new_sources: bool = False


@dataclass(frozen=True, slots=True)
class SourceRightsConfirmationRecordV1:
    """资料版本原确认事实及可空规则来源。"""

    schema_version: Literal[1]
    operation_ref: CatalogReferenceV1
    operator_identity_source: Literal["workbench", "space_rule"]
    operator_ref: str
    space_ref: CatalogReferenceV1
    source_ref: CatalogReferenceV1
    source_version_ref: CatalogReferenceV1
    confirmed_at: CatalogTimestampV1
    rule_revision: CatalogRevisionV1 | None
    rule_operation_ref: CatalogReferenceV1 | None
    terms: SourceUseTermsV1
    upload_operation_ref: CatalogReferenceV1 | None = None


@dataclass(frozen=True, slots=True)
class CatalogRowV1:
    """外层目录排序身份；解析分析目录使用自己的 parse-result 引用。"""

    ref: CatalogReferenceV1
    IDENTITY_FIELD: ClassVar[str | None] = None


@dataclass(frozen=True, slots=True)
class SpaceCatalogRowV1(CatalogRowV1):
    """列表的刷新状态显式为空，单空间观察才返回实际布尔值。"""

    space_ref: CatalogReferenceV1
    audience_kind: KnowledgeAudienceKindV1
    organization_context_ref: str | None
    state: str
    access_revision: CatalogRevisionV1
    pending_access_revision: CatalogRevisionV1 | None
    active_knowledge_version_ref: CatalogReferenceV1 | None
    use_context: str
    usage_rule_revision: CatalogRevisionV1
    usage_rule: SpaceUsageRuleRecordV1 | None
    needs_refresh: bool | None
    IDENTITY_FIELD: ClassVar[str] = "space_ref"

    def __post_init__(self) -> None:
        require_knowledge_use_context_v1(self.use_context)


@dataclass(frozen=True, slots=True)
class SourceCatalogRowV1(CatalogRowV1):
    """来源生命周期与当前版本权利、清退状态分别投影；占用统计全部保留版本。"""

    source_ref: CatalogReferenceV1
    source_label: str
    classification: Literal["public", "internal", "internal_confidential"]
    state: str
    current_source_version_ref: CatalogReferenceV1
    version_label: str
    rights_expires_at: CatalogTimestampV1 | None
    rights_state: SourceRightsStateV1
    content_retention_state: SourceContentRetentionStateV1
    recycled_at: CatalogTimestampV1 | None
    purge_after: CatalogTimestampV1 | None
    recycle_operation_ref: CatalogReferenceV1 | None
    version_count: CatalogCountV1
    size_bytes: CatalogCountV1 | None
    owner: AccessIdentityCatalogV1 | None
    visibility: Literal["owner_only", "selected", "space_authenticated", "custom"] | None
    owned: bool = False
    content_visible: bool = False
    restore_reason: SourceRestoreReasonV1 | None = None
    IDENTITY_FIELD: ClassVar[str] = "source_ref"


@dataclass(frozen=True, slots=True)
class SourceVersionCatalogRowV1(CatalogRowV1):
    """不可变来源版本、原使用依据与清退事实；治理记录保留不代表正文仍可读取。"""

    source_ref: CatalogReferenceV1
    source_version_ref: CatalogReferenceV1
    version_label: str
    rights_expires_at: CatalogTimestampV1 | None
    rights_state: SourceRightsStateV1
    content_retention_state: SourceContentRetentionStateV1
    import_package_ref: CatalogReferenceV1
    created_at: CatalogTimestampV1
    rights_confirmation: SourceRightsConfirmationRecordV1 | None
    IDENTITY_FIELD: ClassVar[str] = "source_version_ref"


@dataclass(frozen=True, slots=True)
class PendingUseCatalogRowV1(CatalogRowV1):
    """当前来源关系中待确认使用条件的版本，以实际版本身份排序和续页。"""

    source_ref: CatalogReferenceV1
    source_version_ref: CatalogReferenceV1
    source_label: str
    version_label: str
    import_package_ref: CatalogReferenceV1
    created_at: CatalogTimestampV1
    IDENTITY_FIELD: ClassVar[str] = "source_version_ref"


@dataclass(frozen=True, slots=True)
class AccessIdentityCatalogV1:
    """采用工作台认证来源，以稳定账号标识核对操作主体。"""

    identity_source: Literal["workbench"]
    ref: str


@dataclass(frozen=True, slots=True)
class AccessSelectorCatalogV1:
    """策略的原身份选择器，不按当前会话替换历史目标。"""

    department_refs: tuple[AccessIdentityCatalogV1, ...]
    position_refs: tuple[AccessIdentityCatalogV1, ...]
    user_account_refs: tuple[AccessIdentityCatalogV1, ...]


@dataclass(frozen=True, slots=True)
class SourceAccessPolicyCatalogV1:
    """只读当前权限范围；修改仍提交完整的共享控制命令。"""

    policy_kind: Literal["restricted", "space_authenticated"]
    allow: AccessSelectorCatalogV1
    deny: AccessSelectorCatalogV1
    required_scope_refs: tuple[str, ...]
    effective_at: CatalogTimestampV1
    expires_at: CatalogTimestampV1 | None


@dataclass(frozen=True, slots=True)
class SourceAccessCatalogRowV1(CatalogRowV1):
    """只向归属主体展示当前版本策略；混合规则不伪装成单一分享范围。"""

    source_ref: CatalogReferenceV1
    policy_count: CatalogCountV1
    policy: SourceAccessPolicyCatalogV1 | None
    IDENTITY_FIELD: ClassVar[str] = "source_ref"


@dataclass(frozen=True, slots=True)
class ImportCatalogRowV1(CatalogRowV1):
    """原导入包处理状态；不将上传完成等同于业务处理完成。"""

    import_package_ref: CatalogReferenceV1
    manifest_digest: CatalogDigestV1
    state: str
    stage: str | None
    object_count: CatalogCountV1
    size_bytes: CatalogCountV1
    revision: CatalogRevisionV1
    failure_codes: tuple[str, ...] | None
    finished_at: CatalogTimestampV1 | None
    operation_ref: CatalogReferenceV1
    IDENTITY_FIELD: ClassVar[str] = "import_package_ref"


@dataclass(frozen=True, slots=True)
class AnalysisCatalogRowV1(CatalogRowV1):
    """解析结果身份与对象身份分别保存，结构统计保留合法 JSON 展示。"""

    source_ref: CatalogReferenceV1
    source_version_ref: CatalogReferenceV1
    source_object_ref: CatalogReferenceV1
    state: str
    termination_code: str
    structure_counts: dict[str, CatalogJsonV1]
    locator_rebuild_failure_count: CatalogCountV1
    media_type: str
    size_bytes: CatalogCountV1
    original_filename: str | None
    created_at: CatalogTimestampV1
    coverage_verified: bool


@dataclass(frozen=True, slots=True)
class EvaluationRunSummaryV1:
    """构建最近一次可见检查的操作、执行和判定事实。"""

    operation_ref: CatalogReferenceV1
    run_ref: CatalogReferenceV1 | None
    state: OperationStateV1
    phase: OperationProgressPhaseV1
    accepted_at: CatalogTimestampV1
    execution_finished_at: CatalogTimestampV1 | None
    failure_code: str | None
    result_kind: Literal["completed", "failed_infrastructure", "canceled"] | None
    decision: Literal["accept", "reject"] | None


@dataclass(frozen=True, slots=True)
class VersionCatalogRowV1(CatalogRowV1):
    """构建版本状态与独立评测计数；评测结论不决定空间版本启用。"""

    knowledge_version_ref: CatalogReferenceV1
    state: str
    revision: CatalogRevisionV1
    built_access_revision: CatalogRevisionV1
    operation_ref: CatalogReferenceV1
    source_count: CatalogCountV1
    source_version_ref: CatalogReferenceV1 | None
    build_scope: BuildScopeV1
    development_evaluation_count: CatalogCountV1
    latest_evaluation: EvaluationRunSummaryV1 | None = field(default=None, kw_only=True)
    created_at: CatalogTimestampV1
    activated_at: CatalogTimestampV1 | None
    attempt_ref: CatalogReferenceV1 | None
    IDENTITY_FIELD: ClassVar[str] = "knowledge_version_ref"


@dataclass(frozen=True, slots=True)
class SourceReleaseCandidateCatalogRowV1(CatalogRowV1):
    """指定资料在候选中的计划或封存成员关系。

    membership 区分当前版本、旧版、缺席与未核验；空成员数组本身不证明资料缺席。
    """

    knowledge_version_ref: CatalogReferenceV1
    state: str
    revision: CatalogRevisionV1
    operation_ref: CatalogReferenceV1
    source_count: CatalogCountV1
    member_source_version_refs: tuple[CatalogReferenceV1, ...]
    current_source_version_refs: tuple[CatalogReferenceV1, ...]
    membership_basis: Literal["sealed", "planned"] | None
    membership: Literal["current", "older", "absent", "unverified"]
    IDENTITY_FIELD: ClassVar[str] = "knowledge_version_ref"


@dataclass(frozen=True, slots=True)
class BuildSourceChangeV1:
    """一份逻辑资料相对活动版本的真实变更，不自行选择版本。"""

    source_ref: CatalogReferenceV1
    source_label: str
    change: Literal["new", "updated", "kept", "removed"]
    selected_version_refs: tuple[CatalogReferenceV1, ...]
    active_version_refs: tuple[CatalogReferenceV1, ...]
    pending_update: bool


@dataclass(frozen=True, slots=True)
class BuildChangeCountsV1:
    """本次构建准备的完整统计，缺项不能解释为零。"""

    new: CatalogCountV1
    updated: CatalogCountV1
    kept: CatalogCountV1
    removed: CatalogCountV1
    pending: CatalogCountV1


@dataclass(frozen=True, slots=True)
class BuildPreparationV1:
    """构建输入与内部变更分页；next_after_ref 不充当外层目录游标。"""

    space_ref: CatalogReferenceV1
    source_ref: CatalogReferenceV1 | None
    build_scope: BuildScopeV1
    expected_access_revision: CatalogRevisionV1
    active_knowledge_version_ref: CatalogReferenceV1 | None
    source_governance_review: tuple[SourceGovernanceReviewItemV1, ...]
    prior_conflict_groups: dict[CatalogReferenceV1, tuple[CatalogReferenceV1, ...]]
    counts: BuildChangeCountsV1
    changes: tuple[BuildSourceChangeV1, ...]
    next_after_ref: CatalogReferenceV1 | None


@dataclass(frozen=True, slots=True)
class BuildPreparationCatalogRowV1(BuildPreparationV1):
    """正常准备目录项，独立容量超限形态不补充这些字段。"""

    ref: CatalogReferenceV1
    IDENTITY_FIELD: ClassVar[str] = "space_ref"


@dataclass(frozen=True, slots=True)
class BuildCapacityCatalogRowV1(CatalogRowV1):
    """容量超限是合法的独立结果，不伪造空构建准备。"""

    capacity_exceeded: Literal[True]


@dataclass(frozen=True, slots=True)
class EvaluationSourceCatalogRowV1(CatalogRowV1):
    """当前可读且具备拟题使用条件的来源版本；授权和资格筛选先于分页。"""

    source_ref: CatalogReferenceV1
    source_version_ref: CatalogReferenceV1
    source_label: str
    version_label: str
    IDENTITY_FIELD: ClassVar[str] = "source_version_ref"


@dataclass(frozen=True, slots=True)
class EvaluationDatasetChoiceV1:
    """独立评测定义的当前头、草稿及可用性；至少一个摘要存在。"""

    dataset_ref: CatalogReferenceV1
    definition_digest: CatalogDigestV1 | None
    draft_digest: CatalogDigestV1 | None
    sample_count: CatalogCountV1
    available: bool
    source_version_ref: CatalogReferenceV1 | None
    draft_sample_count: CatalogCountV1
    dataset_role: Literal["internal_development", "version_evaluation"] | None = field(default=None, kw_only=True)
    source_version_refs: tuple[CatalogReferenceV1, ...] = field(default=(), kw_only=True)
    draft_source_version_refs: tuple[CatalogReferenceV1, ...] = field(default=(), kw_only=True)
    draft_content_ready: bool | None = field(default=None, kw_only=True)
    created_at: CatalogTimestampV1 | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class EvaluationDatasetCatalogRowV1(EvaluationDatasetChoiceV1):
    """目录排序沿用数据集身份，专用选择接口复用父类型。"""

    ref: CatalogReferenceV1
    IDENTITY_FIELD: ClassVar[str] = "dataset_ref"


@dataclass(frozen=True, slots=True)
class OperationCatalogRowV1(CatalogRowV1):
    """数据库裁决的原操作状态，进度复用既有公开领域 DTO。"""

    operation_ref: CatalogReferenceV1
    command_type: OperationCommandTypeV1
    state: OperationStateV1
    failure_code: str | None
    accepted_at: CatalogTimestampV1
    completed_at: CatalogTimestampV1 | None
    progress: OperationProgressV1
    IDENTITY_FIELD: ClassVar[str] = "operation_ref"


@dataclass(frozen=True, slots=True)
class OperationTaskV1:
    """任务只读明细，不含内部载荷、错误正文或第二业务状态。"""

    outbox_ref: CatalogReferenceV1
    task_type: OutboxTaskTypeV1
    action_code: str | None
    state: OutboxTaskStateV1
    next_attempt_at: CatalogTimestampV1 | None
    attempt_count: CatalogCountV1
    reconciliation_required: bool
    created_at: CatalogTimestampV1
    last_started_at: CatalogTimestampV1 | None
    completed_at: CatalogTimestampV1 | None
    attempt_ref: CatalogReferenceV1 | None
    failure_code: str | None


@dataclass(frozen=True, slots=True)
class OperationTaskCatalogRowV1(OperationTaskV1):
    """外层任务目录项；专用接口复用父类型而不隐瞒 ref 必填字段。"""

    ref: CatalogReferenceV1
    IDENTITY_FIELD: ClassVar[str] = "outbox_ref"


@dataclass(frozen=True, slots=True)
class ManagementPageV1[View: str, Row]:
    """view 是明确判别字段，行和外层游标来自同一身份与授权状态读取。"""

    view: View
    items: tuple[Row, ...]
    next_after_ref: CatalogReferenceV1 | None

    def to_json_object(self) -> dict[str, object]:
        """CLI 与 HTTP 都投影同一类型；保留合法 JSON，不用请求规范编码器收紧值域。"""
        return {
            "view": self.view,
            "items": [_catalog_json(item) for item in self.items],
            "next_after_ref": self.next_after_ref,
        }


def catalog_payload_v1[Payload](value: object, payload: Callable[..., Payload]) -> Payload:
    """专用接口复用父载荷字段及已解码值，不带出目录排序 ref。"""
    constructor = payload
    if not isinstance(payload, type) or not is_dataclass(payload) or not isinstance(value, payload):
        raise TypeError("catalog payload must be its declared dataclass")
    return constructor(**{item.name: getattr(value, item.name) for item in fields(payload)})


def _catalog_json(value: object) -> object:
    """仅转换不可变容器和已有 DTO，原字符串、空值及数值不猜测或归一。"""
    if isinstance(value, OperationProgressV1):
        return value.to_json_object()
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _catalog_json(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, tuple | list):
        return [_catalog_json(item) for item in value]
    if isinstance(value, dict):
        return {name: _catalog_json(item) for name, item in value.items()}
    return value


type ManagementCatalogWithSourcesV1[SourceRow: SourceCatalogRowV1] = (
    ManagementPageV1[Literal["spaces"], SpaceCatalogRowV1]
    | ManagementPageV1[Literal["space"], SpaceCatalogRowV1]
    | ManagementPageV1[Literal["sources"], SourceRow]
    | ManagementPageV1[Literal["pending_use"], PendingUseCatalogRowV1]
    | ManagementPageV1[Literal["source"], SourceRow]
    | ManagementPageV1[Literal["source_access"], SourceAccessCatalogRowV1]
    | ManagementPageV1[Literal["recycle"], SourceRow]
    | ManagementPageV1[Literal["content_match"], SourceRow]
    | ManagementPageV1[Literal["source_versions"], SourceVersionCatalogRowV1]
    | ManagementPageV1[Literal["imports"], ImportCatalogRowV1]
    | ManagementPageV1[Literal["analysis"], AnalysisCatalogRowV1]
    | ManagementPageV1[Literal["versions"], VersionCatalogRowV1]
    | ManagementPageV1[Literal["source_release_candidates"], SourceReleaseCandidateCatalogRowV1]
    | ManagementPageV1[Literal["build_preparation"], BuildPreparationCatalogRowV1 | BuildCapacityCatalogRowV1]
    | ManagementPageV1[Literal["evaluation_datasets"], EvaluationDatasetCatalogRowV1]
    | ManagementPageV1[Literal["evaluation_sources"], EvaluationSourceCatalogRowV1]
    | ManagementPageV1[Literal["operations"], OperationCatalogRowV1]
    | ManagementPageV1[Literal["operation_tasks"], OperationTaskCatalogRowV1]
)

type ManagementCatalogV1 = ManagementCatalogWithSourcesV1[SourceCatalogRowV1]
