"""业务工作台知识管理 HTTP 的共享端口、公开错误、能力策略与基础 DTO。

管理主体与能力由当前账户事实派生；HTTP 会话和路由能力检查由 security 负责。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Literal, Protocol

from pydantic import Field

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from app.schemas.common import StrictSchema
from business_workbench.http_types import Revision, Uuid7
from business_workbench.operation_contracts import OperationExecution
from knowledge_base.domain.execution.storage_capacity import ImportWaitReason
from knowledge_base.domain.governance.control import (
    AdministrativeCommandRequestV1,
    OperationCommandTypeV1,
    OperationFollowUpV1,
    OperationProgressPhaseV1,
    OperationProgressV1,
    OperationStateV1,
    OperationStatusV1,
)
from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1, ManagementRoleV1
from knowledge_base.domain.governance.management_catalog import (
    ManagementCatalogV1,
    ManagementCatalogWithSourcesV1,
    SourceCatalogRowV1,
    SpaceCatalogRowV1,
)
from knowledge_base.domain.import_processing.diagnostics import DiagnosticCategoryV1, import_diagnostics_v1
from knowledge_base.evaluation.preparation import EVALUATION_PREPARATION_COMMAND_V1


class ManagementCapability(StrEnum):
    """页面入口的动作职责；所有权及正文权限继续由共享核心核验。"""

    VIEW = "view"
    IMPORT = "import"
    BUILD = "build"
    REVIEW = "review_evaluation"
    RIGHTS = "confirm_use"
    SPACE_RULE = "configure_space_use"
    ACTIVATE = "activate"
    RECYCLE = "recycle_restore"
    PURGE = "permanent_delete"
    SHARE = "share_source"


@dataclass(frozen=True, slots=True)
class ManagementCommandPolicy:
    """首次提交、原操作接续与展示共用的能力。

    capability 表示原命令要求的管理权限；can_resume 只限定现有接续入口的命令范围，
    不能代替数据库状态、任务阶段及原尝试身份的执行核验。
    """

    capability: ManagementCapability
    can_resume: bool


MANAGEMENT_COMMAND_POLICIES = MappingProxyType(
    {
        "space.register.v1": ManagementCommandPolicy(ManagementCapability.SPACE_RULE, False),
        "space.usage_rule.set.v1": ManagementCommandPolicy(ManagementCapability.SPACE_RULE, False),
        "space.publication.v1": ManagementCommandPolicy(ManagementCapability.ACTIVATE, False),
        "import_package.accept.v1": ManagementCommandPolicy(ManagementCapability.IMPORT, True),
        "knowledge_version.build.v1": ManagementCommandPolicy(ManagementCapability.BUILD, True),
        "knowledge_version.evaluate.v1": ManagementCommandPolicy(ManagementCapability.REVIEW, True),
        "build_attempt.cancel.v1": ManagementCommandPolicy(ManagementCapability.BUILD, True),
        EVALUATION_PREPARATION_COMMAND_V1: ManagementCommandPolicy(ManagementCapability.REVIEW, True),
        "source.recycle.v1": ManagementCommandPolicy(ManagementCapability.RECYCLE, True),
        "source.restore.v1": ManagementCommandPolicy(ManagementCapability.RECYCLE, True),
        "source.rights.confirm.v1": ManagementCommandPolicy(ManagementCapability.RIGHTS, True),
        "source.revoke.v1": ManagementCommandPolicy(ManagementCapability.PURGE, True),
        "source_access.assign.v1": ManagementCommandPolicy(ManagementCapability.SHARE, True),
        "knowledge_version.activate.v1": ManagementCommandPolicy(ManagementCapability.ACTIVATE, False),
        "knowledge_version.deactivate.v1": ManagementCommandPolicy(ManagementCapability.ACTIVATE, False),
    }
)


MEMBER_CAPABILITIES = frozenset(
    {
        ManagementCapability.VIEW,
        ManagementCapability.IMPORT,
        ManagementCapability.RECYCLE,
        ManagementCapability.PURGE,
        ManagementCapability.SHARE,
    }
)


def management_capabilities(role: ManagementRoleV1) -> frozenset[ManagementCapability]:
    """会话展示与 HTTP 职责检查使用同一集合；目标空间和资料权限仍由核心判断。"""
    return MEMBER_CAPABILITIES if role is ManagementRoleV1.MEMBER else frozenset(ManagementCapability)


class ManagementOperationOrigin(Protocol):
    """本次可信入口的管理主体与原操作来源登记能力。"""

    @property
    def authority(self) -> ManagementAccessContextV1:
        """已认证主体的当前组织、职责与权限上限。"""
        ...

    async def bind(self, operation_ref: str, request_digest: bytes) -> None:
        """在登记事务内复核当前身份，按原操作与请求摘要追加候选。"""
        ...


class KnowledgeManagementError(RuntimeError):
    """只携带固定原因、状态和原操作引用，不向页面暴露数据库异常。"""

    def __init__(self, reason: str, status: int = 503, operation_ref: str | None = None,
                 existing_source_ref: str | None = None, *,
                 submission_state: Literal["not_written"] | None = None) -> None:
        super().__init__(reason)
        self.reason, self.status, self.operation_ref = reason, status, operation_ref
        self.existing_source_ref = existing_source_ref
        self.submission_state = submission_state


class KnowledgeIntakePort(Protocol):
    """工作台只读取权威目录和受理规范请求，不自建知识状态。"""

    async def page(self, query: ManagementQueryV1) -> ManagementCatalogV1:
        """按 ManagementQueryV1 读取知识库的一页目录行和分页位置。"""
        ...

    async def accept(
        self, command: AdministrativeCommandRequestV1, *, origin: ManagementOperationOrigin,
    ) -> OperationStatusV1:
        """登记可信入口来源后受理规范命令；未知结果保留原操作身份。"""
        ...

    async def status(
        self, operation_ref: str, *, authority: ManagementAccessContextV1,
    ) -> OperationStatusV1:
        """按原操作引用重新读取数据库身份与授权状态。"""
        ...


class KnowledgeManagementPort(KnowledgeIntakePort, Protocol):
    """管理受理与已受理操作的受控接续、宿主观察能力。"""

    async def execution(self, status: OperationStatusV1) -> list[OperationExecution]:
        """读取当前操作关联后台单元的有界执行观察。"""
        ...

    @property
    def import_wait_reason(self) -> ImportWaitReason | None:
        """当前实例仍有效的导入等待原因，供调度和界面共同读取。"""
        ...

    async def resume(
        self, status: OperationStatusV1, *, follow_up: OperationFollowUpV1 | None = None,
    ) -> ImportWaitReason | None:
        """仅对仍可执行的既有操作唤醒原后台处理链。"""
        ...


async def resolve_knowledge_space(
    management: KnowledgeIntakePort | None, authority: ManagementAccessContextV1, space_ref: str,
) -> tuple[KnowledgeScopeV1, SpaceCatalogRowV1]:
    """从权威目录解析当前组织可见的空间及其受众；消息与管理入口共用。"""
    if management is None:
        raise KnowledgeManagementError("knowledge_not_configured", 409)
    result = await management.page(ManagementQueryV1(
        ManagementViewV1.SPACE, authority.actor.organization_context_ref, space_ref, limit=1,
        authority=authority,
    ))
    if result.view != "space":
        raise KnowledgeManagementError("knowledge_space_unavailable")
    items = result.items
    if len(items) != 1:
        raise KnowledgeManagementError("knowledge_space_unavailable", 404)
    item = items[0]
    if item.space_ref != space_ref:
        raise KnowledgeManagementError("knowledge_space_unavailable", 404)
    if not GENERAL_KNOWLEDGE_POLICY_V1.allows(item.use_context):
        raise KnowledgeManagementError("knowledge_use_context_unsupported")
    try:
        audience = KnowledgeAudienceKind(item.audience_kind.value)
    except ValueError:
        raise KnowledgeManagementError("knowledge_space_unavailable") from None
    scope = KnowledgeScopeV1(audience, item.organization_context_ref
                             if audience is KnowledgeAudienceKind.ORGANIZATION_PRIVATE else None,
                             use_context=item.use_context)
    return scope, item


@dataclass(frozen=True, slots=True)
class WorkbenchSourceCatalogRow(SourceCatalogRowV1):
    """核心决定归属和可见性；工作台仅补充当前管理范围内账号的展示名称。"""

    owner_display_name: str | None = None


CatalogPage = Annotated[ManagementCatalogWithSourcesV1[WorkbenchSourceCatalogRow], Field(discriminator="view")]


class BuildComputationView(StrictSchema):
    """当前构建的计算计数与基准版本，不包含旧点载荷、正文或凭据。"""

    attempt_ref: str
    base_knowledge_version_ref: str | None
    reused: int = Field(ge=0)
    recomputed: int = Field(ge=0)
    reasons: dict[str, int]


class ImportDiagnosticView(StrictSchema):
    """导入失败的有界位置和可处理原因；所属操作提供稳定操作引用。"""

    stage: Literal["classifying", "parsing"]
    file: str
    part: str | None
    object_type: str
    reason_code: str
    category: DiagnosticCategoryV1
    reason: str
    advice: str


def workbench_progress(
    command: OperationCommandTypeV1, state: OperationStateV1, progress: OperationProgressV1,
    wait: ImportWaitReason | None,
) -> OperationProgressV1:
    """导入领取事务把 accepted 改为 running。只有尚未领取的操作采用宿主最近的排队原因。"""
    if (command is OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT and state is OperationStateV1.ACCEPTED
            and progress.phase in {OperationProgressPhaseV1.QUEUED, OperationProgressPhaseV1.RUNNING}):
        if progress.reason_code == "import_content_cleanup_pending":
            return progress
        return replace(progress, phase=OperationProgressPhaseV1.QUEUED, reason_code=wait or progress.reason_code)
    return progress


class OperationView(StrictSchema):
    """公开原操作事实与摘要，不包含内部任务载荷。"""

    operation_ref: str
    space_ref: str | None
    command_type: OperationCommandTypeV1
    state: OperationStateV1
    result_digest: str | None
    failure_code: str | None
    accepted_at: str
    completed_at: str | None
    progress: OperationProgressV1
    development_evaluation: dict[str, str] | None = None
    build_computation: BuildComputationView | None = None
    import_diagnostics: list[ImportDiagnosticView] = Field(default_factory=list, max_length=16)
    observed_at: str

    @classmethod
    def from_status(cls, status: OperationStatusV1, wait: ImportWaitReason | None = None) -> OperationView:
        """工作台只需要具名进度；构建启动凭据引用和内部业务绑定不进入页面响应。"""
        value = status.to_json_object()
        value.pop("status_detail")
        detail = status.status_detail.to_json_object()
        value["progress"] = workbench_progress(status.command_type, status.state, status.status_detail.progress, wait)
        value["development_evaluation"] = detail.get("development_evaluation")
        value["import_diagnostics"] = [
            item.display_object() for item in import_diagnostics_v1(detail.get("import_diagnostics", []))
        ]
        attempt = detail.get("build_attempt")
        if isinstance(attempt, dict):
            base = attempt.get("reuse_base")
            summary = attempt.get("reuse_summary", {"reused": 0, "recomputed": 0, "reasons": {}})
            if isinstance(summary, dict):
                value["build_computation"] = {
                    "attempt_ref": attempt["attempt_ref"],
                    "base_knowledge_version_ref": base["knowledge_version_ref"] if isinstance(base, dict) else None,
                    **summary,
                }
        return cls.model_validate(value)


class OperationRequest(StrictSchema):
    """重传必须复用 operation_ref，修订冲突由数据库拒绝。"""

    operation_ref: Uuid7
    expected_access_revision: Revision
