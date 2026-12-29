"""本机控制命令、操作状态与幂等身份的纯领域合同。

本模块只接受冻结命令的逐字段 DTO。它不解析任意 JSON、不接收路径，也不把
数据库或容器实现泄露给调用方。
"""

from __future__ import annotations

import hmac
import json
import math
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any, ClassVar, Final, Literal

from agent_contracts.knowledge.primitives import KnowledgeContractError as _KnowledgeContractError
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1 as _canonical_json_bytes_v1
from agent_contracts.knowledge.primitives import require_scalar_unicode_v1 as _require_scalar_unicode_v1
from agent_contracts.knowledge.purpose import require_knowledge_use_context_v1
from knowledge_base.domain.build.build_reuse import BuildReuseBaseV1, BuildReuseSummaryV1
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.acl import SourceAccessAssignPayloadV1
from knowledge_base.domain.governance.backup_source_inventory import source_inventory_member_files_v1
from knowledge_base.domain.governance.management import ManagementQueryV1
from knowledge_base.domain.governance.outbox import (
    QDRANT_BUILD_SETUP_ACTION_CODES_V1,
    OneShotWorkerFailureV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
)
from knowledge_base.domain.governance.rights import (
    SourceRightsConfirmationItemV1,
    SourceRightsConfirmPayloadV1,
    SourceUseTermsV1,
    SpaceUsageRuleSetPayloadV1,
)
from knowledge_base.domain.import_processing.diagnostics import import_diagnostics_v1

_SCHEMA_VERSION: Final[int] = 1
_MAX_UINT64: Final[int] = (1 << 64) - 1
_MAX_CALLER_UID: Final[int] = 4_294_967_294
_SHA256_TEXT: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_CONTROL_CHARACTER: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
_FAILURE_CODE: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]{0,127}")
_OUTBOX_TASK_TYPES: Final[frozenset[str]] = frozenset(task.value for task in OutboxTaskTypeV1)
_OUTBOX_STATES: Final[frozenset[str]] = frozenset(state.value for state in OutboxTaskStateV1)
_KNOWLEDGE_VERSION_STATES: Final[frozenset[str]] = frozenset(
    {"building", "ready", "failed", "active", "inactive", "deleted"}
)
_BUILD_ATTEMPT_STATES: Final[frozenset[str]] = frozenset(
    {"running", "revoking", "succeeded", "failed", "canceled", "orphaned"}
)
_BACKUP_SET_STATES: Final[frozenset[str]] = frozenset({"creating", "complete", "verified", "failed"})
_RECOVERY_CHECK_STATES: Final[frozenset[str]] = frozenset({"verification_only", "verified", "failed"})


class AdministrativeCommandTypeV1(StrEnum):
    """行政命令合同标识；当前可受理集合及会话专属入口由下方集合限定。"""

    SPACE_REGISTER = "space.register.v1"
    SPACE_USAGE_RULE_SET = "space.usage_rule.set.v1"
    SOURCE_RIGHTS_CONFIRM = "source.rights.confirm.v1"
    SPACE_CLOSE = "space.close.v1"
    IMPORT_PACKAGE_ACCEPT = "import_package.accept.v1"
    SOURCE_REVOKE = "source.revoke.v1"
    SOURCE_RECYCLE = "source.recycle.v1"
    SOURCE_RESTORE = "source.restore.v1"
    MATERIAL_ACCESS_ASSIGN = "material_access.assign.v1"
    SOURCE_ACCESS_ASSIGN = "source_access.assign.v1"
    KNOWLEDGE_VERSION_BUILD = "knowledge_version.build.v1"
    KNOWLEDGE_VERSION_EVALUATE = "knowledge_version.evaluate.v1"
    KNOWLEDGE_VERSION_ACTIVATE = "knowledge_version.activate.v1"
    KNOWLEDGE_VERSION_DEACTIVATE = "knowledge_version.deactivate.v1"
    KNOWLEDGE_VERSION_DELETE = "knowledge_version.delete.v1"
    BUILD_ATTEMPT_CANCEL = "build_attempt.cancel.v1"
    BACKUP_CREATE = "backup.create.v1"
    BACKUP_VERIFY = "backup.verify.v1"
    RESTORE_VERIFY = "restore.verify.v1"
    RESTORE_INITIALIZE = "restore.initialize.v1"


ACTIVE_ADMINISTRATIVE_COMMANDS_V1: Final[tuple[AdministrativeCommandTypeV1, ...]] = (
    AdministrativeCommandTypeV1.SPACE_REGISTER,
    AdministrativeCommandTypeV1.SPACE_USAGE_RULE_SET,
    AdministrativeCommandTypeV1.SOURCE_RIGHTS_CONFIRM,
    AdministrativeCommandTypeV1.SPACE_CLOSE,
    AdministrativeCommandTypeV1.IMPORT_PACKAGE_ACCEPT,
    AdministrativeCommandTypeV1.SOURCE_REVOKE,
    AdministrativeCommandTypeV1.SOURCE_RECYCLE,
    AdministrativeCommandTypeV1.SOURCE_RESTORE,
    AdministrativeCommandTypeV1.MATERIAL_ACCESS_ASSIGN,
    AdministrativeCommandTypeV1.SOURCE_ACCESS_ASSIGN,
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_BUILD,
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE,
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_ACTIVATE,
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_DEACTIVATE,
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_DELETE,
    AdministrativeCommandTypeV1.BUILD_ATTEMPT_CANCEL,
)
# 解析入口与共享受理服务消费同一命令边界；读取合同不装配受理服务。
SESSION_BOUND_ADMINISTRATIVE_COMMANDS_V1: Final[frozenset[AdministrativeCommandTypeV1]] = frozenset(
    {
        AdministrativeCommandTypeV1.SPACE_USAGE_RULE_SET,
        AdministrativeCommandTypeV1.SOURCE_RIGHTS_CONFIRM,
        AdministrativeCommandTypeV1.SOURCE_ACCESS_ASSIGN,
        AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE,
    }
)
if not set(ACTIVE_ADMINISTRATIVE_COMMANDS_V1) >= SESSION_BOUND_ADMINISTRATIVE_COMMANDS_V1:
    raise RuntimeError("可信主体专属行政命令必须属于当前可执行命令集合")


class OperationCommandTypeV1(StrEnum):
    """操作表允许记录的命令全集，包含唯一内部权利到期操作。"""

    SPACE_REGISTER = "space.register.v1"
    SPACE_USAGE_RULE_SET = "space.usage_rule.set.v1"
    SOURCE_RIGHTS_CONFIRM = "source.rights.confirm.v1"
    SPACE_CLOSE = "space.close.v1"
    IMPORT_PACKAGE_ACCEPT = "import_package.accept.v1"
    SOURCE_REVOKE = "source.revoke.v1"
    SOURCE_RECYCLE = "source.recycle.v1"
    SOURCE_RESTORE = "source.restore.v1"
    MATERIAL_ACCESS_ASSIGN = "material_access.assign.v1"
    SOURCE_ACCESS_ASSIGN = "source_access.assign.v1"
    KNOWLEDGE_VERSION_BUILD = "knowledge_version.build.v1"
    KNOWLEDGE_VERSION_EVALUATE = "knowledge_version.evaluate.v1"
    KNOWLEDGE_VERSION_ACTIVATE = "knowledge_version.activate.v1"
    KNOWLEDGE_VERSION_DEACTIVATE = "knowledge_version.deactivate.v1"
    KNOWLEDGE_VERSION_DELETE = "knowledge_version.delete.v1"
    BUILD_ATTEMPT_CANCEL = "build_attempt.cancel.v1"
    BACKUP_CREATE = "backup.create.v1"
    BACKUP_VERIFY = "backup.verify.v1"
    RESTORE_VERIFY = "restore.verify.v1"
    RESTORE_INITIALIZE = "restore.initialize.v1"
    SOURCE_RIGHTS_EXPIRE_INTERNAL = "source.rights_expire.internal.v1"
    EVALUATION_DATASET_PREPARE = "evaluation_dataset.prepare.v1"
    SPACE_PUBLICATION = "space.publication.v1"


class OperationStateV1(StrEnum):
    """控制表允许的操作状态集合。"""

    ACCEPTED = "accepted"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED_RETRYABLE = "failed_retryable"
    FAILED_TERMINAL = "failed_terminal"
    RESULT_UNKNOWN = "result_unknown"


class KnowledgeAudienceKindV1(StrEnum):
    """当前知识空间允许的两种受众边界。"""

    ORGANIZATION_PRIVATE = "organization_private"
    PLATFORM_PUBLIC = "platform_public"


class InternalControlCommandV1(StrEnum):
    """当前生产代码中可由 root systemd/启动器实际路由的固定内部命令。"""

    DATABASE_MIGRATE = "database-migrate"
    PROCESS_IMPORT_PACKAGE = "process-import-package"
    PROCESS_KNOWLEDGE_VERSION_BUILD = "process-knowledge-version-build"
    RUN_DUE = "run-due"
    ACCESS_CHANGE_PUBLISH_DUE = "access-change-publish-due"


class AdministrativeProcessingKindV1(StrEnum):
    """行政操作受理后由宿主管理器唤醒的两类异步处理单元。"""

    IMPORT = "import"
    BUILD = "build"

    @property
    def internal_command(self) -> InternalControlCommandV1:
        """返回该处理种类唯一对应的内部控制命令。"""

        return {
            self.IMPORT: InternalControlCommandV1.PROCESS_IMPORT_PACKAGE,
            self.BUILD: InternalControlCommandV1.PROCESS_KNOWLEDGE_VERSION_BUILD,
        }[self]

    @property
    def template_unit_code(self) -> str:
        """返回 systemd 模板单元代码；部署层只负责加统一前缀和 .service。"""

        return self.value + "@"


def administrative_processing_kind_v1(
    command: AdministrativeCommandTypeV1,
) -> AdministrativeProcessingKindV1 | None:
    """从已类型化行政命令选择异步处理种类；非导入/构建命令不产生该 follow-up。"""

    if not isinstance(command, AdministrativeCommandTypeV1):
        raise TypeError("administrative command type invalid")
    if command is AdministrativeCommandTypeV1.IMPORT_PACKAGE_ACCEPT:
        return AdministrativeProcessingKindV1.IMPORT
    if command is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_BUILD:
        return AdministrativeProcessingKindV1.BUILD
    return None


class InternalDueTaskSetV1(StrEnum):
    """run-due 的固定任务集合；宿主许可和调度复用同一类型映射。"""

    QDRANT_CONTROL = "qdrant-control"
    DELETION = "deletion"
    EVALUATION = "evaluation"

    @property
    def task_type(self) -> OutboxTaskTypeV1:
        """命令选择只对应一类已提交任务，不能从参数传入任意任务代码。"""
        return {
            self.QDRANT_CONTROL: OutboxTaskTypeV1.QDRANT_CONTROL,
            self.DELETION: OutboxTaskTypeV1.DELETION,
            self.EVALUATION: OutboxTaskTypeV1.RELEASE_EVALUATION,
        }[self]

    @property
    def arguments(self) -> tuple[str, ...]:
        """安装、调用授权和容器计划复用固定参数，不维护平行命令文本。"""
        return (
            "internal",
            InternalControlCommandV1.RUN_DUE.value,
            "--task-set",
            self.value,
            "--reconcile-result-unknown",
        )

    @property
    def unit_code(self) -> str:
        """安装与调用共用任务集合的固定单元名；Qdrant 保留已有维护身份绑定。"""
        return "maintenance" if self is self.QDRANT_CONTROL else self.value


def is_direct_root_due_command_v1(arguments: tuple[str, ...]) -> bool:
    """新增固定任务也必须属于完整命令闭集，不能以部分参数匹配放行 root 调度。"""
    return any(arguments == item.arguments for item in InternalDueTaskSetV1
               if item is not InternalDueTaskSetV1.QDRANT_CONTROL)


@dataclass(frozen=True, slots=True)
class BackgroundControlUnitV1:
    """一个已实现后台任务对应的安装单元和固定参数，供安装与工作台共用。"""

    task_type: OutboxTaskTypeV1
    unit_code: str
    arguments: tuple[str, ...]


def background_control_units_v1() -> tuple[BackgroundControlUnitV1, ...]:
    """从实际调度命令形成单元目录；访问发布保留既有独立命令职责。"""
    return (
        *(BackgroundControlUnitV1(item.task_type, item.unit_code, item.arguments) for item in InternalDueTaskSetV1),
        BackgroundControlUnitV1(OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH, "access-change",
            ("internal", InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE.value)),
    )


@dataclass(frozen=True, slots=True)
class ImportPackageProcessingRequestV1:
    """只以已提交操作引用选择一个导入包，不接受现场运行参数。"""

    operation_ref: str

    def __post_init__(self) -> None:
        """校验并固化 ``ImportPackageProcessingRequestV1`` 值对象的字段格式与跨字段不变量。"""
        _require_uuidv7(self.operation_ref, field_name="operation_ref")


@dataclass(frozen=True, slots=True)
class KnowledgeVersionBuildProcessingRequestV1:
    """只以已提交操作引用选择一个知识版本构建，不接受运行参数。"""

    operation_ref: str

    MAXIMUM_RUNTIME_SECONDS: ClassVar[int] = 72_000
    QDRANT_SETUP_TASK_COUNT: ClassVar[int] = len(QDRANT_BUILD_SETUP_ACTION_CODES_V1)

    def __post_init__(self) -> None:
        """拒绝非规范 UUIDv7，确保其他构建身份只能由数据库解析。"""

        _require_uuidv7(self.operation_ref, field_name="operation_ref")


class ControlTransactionIsolationV1(StrEnum):
    """控制应用允许选择的两种固定数据库事务隔离级别。"""

    READ_COMMITTED = "read_committed"
    SERIALIZABLE = "serializable"


@dataclass(frozen=True, slots=True)
class SpaceRegisterPayloadV1:
    """注册私有或公共知识空间所需的唯一业务参数。"""

    audience_kind: KnowledgeAudienceKindV1
    organization_context_ref: str | None
    use_context: str

    def __post_init__(self) -> None:
        """校验并固化 ``SpaceRegisterPayloadV1`` 值对象的字段格式与跨字段不变量。"""
        if not isinstance(self.audience_kind, KnowledgeAudienceKindV1):
            raise _KnowledgeContractError("audience_kind 必须来自冻结受众集合")
        require_knowledge_use_context_v1(self.use_context)
        if self.audience_kind is KnowledgeAudienceKindV1.ORGANIZATION_PRIVATE:
            _require_nonempty_text(self.organization_context_ref, field_name="organization_context_ref")
        elif self.organization_context_ref is not None:
            raise _KnowledgeContractError("公共空间不得携带 organization_context_ref")

    def to_canonical_object(self) -> dict[str, object]:
        """从完整请求对象提取 payload 需要的精确三个字段。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return {
            "audience_kind": self.audience_kind.value,
            "organization_context_ref": self.organization_context_ref,
            "use_context": self.use_context,
        }


@dataclass(frozen=True, slots=True)
class SpaceClosePayloadV1:
    """表示关闭空间命令没有客户端可选参数。"""

    def to_canonical_object(self) -> dict[str, object]:
        """形成冻结的空 payload。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return {}


@dataclass(frozen=True, slots=True)
class ImportPackageAcceptPayloadV1:
    """以不可变清单摘要启动资料包接收；显式重试绑定用户选择的失败尝试。"""

    manifest_digest: str
    retry_previous_operation_ref: str | None = None

    def __post_init__(self) -> None:
        """校验并固化 ``ImportPackageAcceptPayloadV1`` 值对象的字段格式与跨字段不变量。"""
        _require_sha256_text(self.manifest_digest, field_name="manifest_digest")
        if self.retry_previous_operation_ref is not None:
            _require_uuidv7(self.retry_previous_operation_ref, field_name="retry_previous_operation_ref")

    def to_canonical_object(self) -> dict[str, object]:
        """从完整请求中提取资料包接收审核所需参数。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return {"manifest_digest": self.manifest_digest, **(
            {"retry_previous_operation_ref": self.retry_previous_operation_ref}
            if self.retry_previous_operation_ref is not None else {}
        )}


@dataclass(frozen=True, slots=True)
class SourceReferencePayloadV1:
    """定位整份来源；具体状态变化由命令类型决定。"""

    source_ref: str

    def __post_init__(self) -> None:
        """校验并固化 ``SourceReferencePayloadV1`` 值对象的字段格式与跨字段不变量。"""
        _require_uuidv7(self.source_ref, field_name="source_ref")

    def to_canonical_object(self) -> dict[str, object]:
        """提取来源操作参数。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return {"source_ref": self.source_ref}


@dataclass(frozen=True, slots=True)
class MaterialAccessAssignPayloadV1:
    """把材料原子绑定到已登记的精确访问规则版本。"""

    material_ref: str
    acl_policy_ref: str
    acl_policy_version: int

    def __post_init__(self) -> None:
        """校验并固化 ``MaterialAccessAssignPayloadV1`` 值对象的字段格式与跨字段不变量。"""
        _require_uuidv7(self.material_ref, field_name="material_ref")
        _require_uuidv7(self.acl_policy_ref, field_name="acl_policy_ref")
        _require_uint64(self.acl_policy_version, field_name="acl_policy_version")

    def to_canonical_object(self) -> dict[str, object]:
        """提取材料规则参数，并按机器锁编码 uint64。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return {
            "material_ref": self.material_ref,
            "acl_policy_ref": self.acl_policy_ref,
            "acl_policy_version": str(self.acl_policy_version),
        }


@dataclass(frozen=True, slots=True)
class SourceGovernanceReviewItemV1:
    """操作人对一个有效来源版本的显式内容冲突评审。"""

    source_version_ref: str
    conflict_group_ref: str | None

    def __post_init__(self) -> None:
        """只接受规范版本和可空冲突组引用，不推断缺省无冲突。"""

        _require_uuidv7(self.source_version_ref, field_name="source_version_ref")
        if self.conflict_group_ref is not None:
            _require_uuidv7(self.conflict_group_ref, field_name="conflict_group_ref")


@dataclass(frozen=True, slots=True)
class KnowledgeVersionBuildPayloadV1:
    """冻结文档诊断或整空间发布所需的来源评审。"""

    build_scope: str
    source_governance_review: tuple[SourceGovernanceReviewItemV1, ...]

    def __post_init__(self) -> None:
        """检查构建范围、来源数量与稳定顺序；完整性由控制面核对。"""

        if self.build_scope not in {"document", "space"}:
            raise _KnowledgeContractError("构建范围非法")
        if type(self.source_governance_review) is not tuple or not 1 <= len(self.source_governance_review) <= 1000:
            raise _KnowledgeContractError("构建来源版本数量非法")
        previous = ""
        for item in self.source_governance_review:
            if not isinstance(item, SourceGovernanceReviewItemV1) or item.source_version_ref <= previous:
                raise _KnowledgeContractError("来源治理评审必须按版本 UUID 严格递增且无重复")
            previous = item.source_version_ref

    def to_canonical_object(self) -> dict[str, object]:
        """形成请求摘要覆盖的精确评审数组，不把操作者输入作为来源选择器。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return {"build_scope": self.build_scope, "source_governance_review": [
            {"source_version_ref": item.source_version_ref, "conflict_group_ref": item.conflict_group_ref}
            for item in self.source_governance_review
        ]}


@dataclass(frozen=True, slots=True)
class KnowledgeVersionEvaluatePayloadV1:
    """开发评测绑定一份已封存构建和已确认样本，不改变知识版本状态。"""

    knowledge_version_ref: str
    expected_version_revision: int
    evaluation_dataset_ref: str
    evaluation_definition_digest: str

    def __post_init__(self) -> None:
        _validate_version_transition_fields(self.knowledge_version_ref, self.expected_version_revision)
        _require_uuidv7(self.evaluation_dataset_ref, field_name="evaluation_dataset_ref")
        _require_sha256_text(self.evaluation_definition_digest, field_name="evaluation_definition_digest")

    def to_canonical_object(self) -> dict[str, object]:
        """按固定字段输出开发评测请求，供身份摘要与事务核验共用。"""

        return {
            "knowledge_version_ref": self.knowledge_version_ref,
            "expected_version_revision": str(self.expected_version_revision),
            "evaluation_dataset_ref": self.evaluation_dataset_ref,
            "evaluation_definition_digest": self.evaluation_definition_digest,
        }


@dataclass(frozen=True, slots=True)
class KnowledgeVersionActivatePayloadV1:
    """核对目标状态与将被替换的活动版本，原子启用已封存的构建。"""

    knowledge_version_ref: str
    expected_version_revision: int
    expected_active_knowledge_version_ref: str | None = None

    def __post_init__(self) -> None:
        """校验并固化 ``KnowledgeVersionActivatePayloadV1`` 值对象的字段格式与跨字段不变量。"""
        _validate_version_transition_fields(self.knowledge_version_ref, self.expected_version_revision)
        if self.expected_active_knowledge_version_ref is not None:
            _require_uuidv7(
                self.expected_active_knowledge_version_ref, field_name="expected_active_knowledge_version_ref",
            )

    def to_canonical_object(self) -> dict[str, object]:
        """提取启用参数，并按机器锁编码 uint64。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return {
            **_version_transition_object(self.knowledge_version_ref, self.expected_version_revision),
            "expected_active_knowledge_version_ref": self.expected_active_knowledge_version_ref,
        }


@dataclass(frozen=True, slots=True)
class KnowledgeVersionDeactivatePayloadV1:
    """以目标版本和预期状态修订号执行原子停用。"""

    knowledge_version_ref: str
    expected_version_revision: int

    def __post_init__(self) -> None:
        """校验并固化 ``KnowledgeVersionDeactivatePayloadV1`` 值对象的字段格式与跨字段不变量。"""
        _validate_version_transition_fields(self.knowledge_version_ref, self.expected_version_revision)

    def to_canonical_object(self) -> dict[str, object]:
        """提取停用参数，并按机器锁编码 uint64。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return _version_transition_object(self.knowledge_version_ref, self.expected_version_revision)


@dataclass(frozen=True, slots=True)
class KnowledgeVersionDeletePayloadV1:
    """以目标版本和预期状态修订号创建删除义务。"""

    knowledge_version_ref: str
    expected_version_revision: int

    def __post_init__(self) -> None:
        """校验并固化 ``KnowledgeVersionDeletePayloadV1`` 值对象的字段格式与跨字段不变量。"""
        _validate_version_transition_fields(self.knowledge_version_ref, self.expected_version_revision)

    def to_canonical_object(self) -> dict[str, object]:
        """提取删除参数，并按机器锁编码 uint64。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return _version_transition_object(self.knowledge_version_ref, self.expected_version_revision)


@dataclass(frozen=True, slots=True)
class BuildAttemptCancelPayloadV1:
    """唯一定位需要取消并撤销写凭据的构建尝试。"""

    attempt_ref: str

    def __post_init__(self) -> None:
        """校验并固化 ``BuildAttemptCancelPayloadV1`` 值对象的字段格式与跨字段不变量。"""
        _require_uuidv7(self.attempt_ref, field_name="attempt_ref")

    def to_canonical_object(self) -> dict[str, object]:
        """提取构建取消参数。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return {"attempt_ref": self.attempt_ref}


@dataclass(frozen=True, slots=True)
class BackupCreatePayloadV1:
    """表示整实例备份命令没有客户端范围参数。"""

    def to_canonical_object(self) -> dict[str, object]:
        """形成冻结的空 payload。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return {}


@dataclass(frozen=True, slots=True)
class BackupVerifyPayloadV1:
    """唯一定位需要完整验证的整实例备份集合。"""

    backup_set_ref: str

    def __post_init__(self) -> None:
        """校验并固化 ``BackupVerifyPayloadV1`` 值对象的字段格式与跨字段不变量。"""
        _require_uuidv7(self.backup_set_ref, field_name="backup_set_ref")

    def to_canonical_object(self) -> dict[str, object]:
        """提取备份验证参数。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return {"backup_set_ref": self.backup_set_ref}


@dataclass(frozen=True, slots=True)
class RestoreVerifyPayloadV1:
    """唯一定位需要在隔离目标验证的整实例备份集合。"""

    backup_set_ref: str

    def __post_init__(self) -> None:
        """校验并固化 ``RestoreVerifyPayloadV1`` 值对象的字段格式与跨字段不变量。"""
        _require_uuidv7(self.backup_set_ref, field_name="backup_set_ref")

    def to_canonical_object(self) -> dict[str, object]:
        """提取恢复验证参数。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return {"backup_set_ref": self.backup_set_ref}


@dataclass(frozen=True, slots=True)
class RestoreInitializePayloadV1:
    """唯一定位已通过且资料完整的整实例恢复检查。"""

    recovery_check_ref: str

    def __post_init__(self) -> None:
        """校验并固化 ``RestoreInitializePayloadV1`` 值对象的字段格式与跨字段不变量。"""
        _require_uuidv7(self.recovery_check_ref, field_name="recovery_check_ref")

    def to_canonical_object(self) -> dict[str, object]:
        """提取恢复初始化参数。

        返回:
            dict[str, object]: 返回字段集合和顺序语义固定的可规范编码对象。
        """

        return {"recovery_check_ref": self.recovery_check_ref}


type AdministrativeCommandPayloadV1 = (
    SpaceRegisterPayloadV1
    | SpaceUsageRuleSetPayloadV1
    | SourceRightsConfirmPayloadV1
    | SpaceClosePayloadV1
    | ImportPackageAcceptPayloadV1
    | SourceReferencePayloadV1
    | MaterialAccessAssignPayloadV1
    | SourceAccessAssignPayloadV1
    | KnowledgeVersionBuildPayloadV1
    | KnowledgeVersionEvaluatePayloadV1
    | KnowledgeVersionActivatePayloadV1
    | KnowledgeVersionDeactivatePayloadV1
    | KnowledgeVersionDeletePayloadV1
    | BuildAttemptCancelPayloadV1
    | BackupCreatePayloadV1
    | BackupVerifyPayloadV1
    | RestoreVerifyPayloadV1
    | RestoreInitializePayloadV1
)

_PAYLOAD_TYPE_BY_COMMAND: Final[Mapping[AdministrativeCommandTypeV1, type[object]]] = {
    AdministrativeCommandTypeV1.SPACE_REGISTER: SpaceRegisterPayloadV1,
    AdministrativeCommandTypeV1.SPACE_USAGE_RULE_SET: SpaceUsageRuleSetPayloadV1,
    AdministrativeCommandTypeV1.SOURCE_RIGHTS_CONFIRM: SourceRightsConfirmPayloadV1,
    AdministrativeCommandTypeV1.SPACE_CLOSE: SpaceClosePayloadV1,
    AdministrativeCommandTypeV1.IMPORT_PACKAGE_ACCEPT: ImportPackageAcceptPayloadV1,
    AdministrativeCommandTypeV1.SOURCE_REVOKE: SourceReferencePayloadV1,
    AdministrativeCommandTypeV1.SOURCE_RECYCLE: SourceReferencePayloadV1,
    AdministrativeCommandTypeV1.SOURCE_RESTORE: SourceReferencePayloadV1,
    AdministrativeCommandTypeV1.MATERIAL_ACCESS_ASSIGN: MaterialAccessAssignPayloadV1,
    AdministrativeCommandTypeV1.SOURCE_ACCESS_ASSIGN: SourceAccessAssignPayloadV1,
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_BUILD: KnowledgeVersionBuildPayloadV1,
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE: KnowledgeVersionEvaluatePayloadV1,
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_ACTIVATE: KnowledgeVersionActivatePayloadV1,
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_DEACTIVATE: KnowledgeVersionDeactivatePayloadV1,
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_DELETE: KnowledgeVersionDeletePayloadV1,
    AdministrativeCommandTypeV1.BUILD_ATTEMPT_CANCEL: BuildAttemptCancelPayloadV1,
    AdministrativeCommandTypeV1.BACKUP_CREATE: BackupCreatePayloadV1,
    AdministrativeCommandTypeV1.BACKUP_VERIFY: BackupVerifyPayloadV1,
    AdministrativeCommandTypeV1.RESTORE_VERIFY: RestoreVerifyPayloadV1,
    AdministrativeCommandTypeV1.RESTORE_INITIALIZE: RestoreInitializePayloadV1,
}

_GLOBAL_COMMANDS: Final[frozenset[AdministrativeCommandTypeV1]] = frozenset(
    {
        AdministrativeCommandTypeV1.SPACE_REGISTER,
        AdministrativeCommandTypeV1.BACKUP_CREATE,
        AdministrativeCommandTypeV1.BACKUP_VERIFY,
        AdministrativeCommandTypeV1.RESTORE_VERIFY,
        AdministrativeCommandTypeV1.RESTORE_INITIALIZE,
    }
)

_GLOBAL_OPERATION_COMMANDS: Final[frozenset[OperationCommandTypeV1]] = frozenset(
    {
        OperationCommandTypeV1.SPACE_REGISTER,
        OperationCommandTypeV1.BACKUP_CREATE,
        OperationCommandTypeV1.BACKUP_VERIFY,
        OperationCommandTypeV1.RESTORE_VERIFY,
        OperationCommandTypeV1.RESTORE_INITIALIZE,
    }
)


@dataclass(frozen=True, slots=True)
class AdministrativeCommandRequestV1:
    """启动器从固定参数构造的唯一六字段状态变更请求。"""

    operation_ref: str
    command_type: AdministrativeCommandTypeV1
    space_ref: str | None
    expected_access_revision: int | None
    payload: AdministrativeCommandPayloadV1
    schema_version: int = field(init=False, default=_SCHEMA_VERSION)

    def __post_init__(self) -> None:
        """校验并固化 ``AdministrativeCommandRequestV1`` 值对象的字段格式与跨字段不变量。"""
        _require_uuidv7(self.operation_ref, field_name="operation_ref")
        if not isinstance(self.command_type, AdministrativeCommandTypeV1):
            raise _KnowledgeContractError("command_type 必须来自冻结命令集合")
        expected_payload_type = _PAYLOAD_TYPE_BY_COMMAND[self.command_type]
        if type(self.payload) is not expected_payload_type:
            raise _KnowledgeContractError("command_type 与 payload DTO 不匹配")
        if self.command_type in _GLOBAL_COMMANDS:
            if self.space_ref is not None or self.expected_access_revision is not None:
                raise _KnowledgeContractError("全局命令不得携带空间或访问修订号")
        else:
            _require_uuidv7(self.space_ref, field_name="space_ref")
            _require_uint64(self.expected_access_revision, field_name="expected_access_revision")
        if isinstance(self.payload, SourceAccessAssignPayloadV1) and self.payload.policy["space_ref"] != self.space_ref:
            raise _KnowledgeContractError("source_access_policy_space_invalid")

    @property
    def canonical_bytes(self) -> bytes:
        """返回按 RFC 8785 约束生成的六字段规范 UTF-8 字节。

        返回:
            bytes: 返回字段顺序稳定、可直接参与摘要计算的规范字节。
        """

        return _canonical_json_bytes_v1(
            {
                "schema_version": self.schema_version,
                "operation_ref": self.operation_ref,
                "command_type": self.command_type.value,
                "space_ref": self.space_ref,
                "expected_access_revision": (
                    None if self.expected_access_revision is None else str(self.expected_access_revision)
                ),
                "payload": self.payload.to_canonical_object(),
            }
        )

    @property
    def request_digest(self) -> bytes:
        """对精确规范请求求 SHA-256，供数据库幂等身份比较。

        返回:
            bytes: 返回用于幂等与重放检测的请求 SHA-256 摘要。
        """

        return sha256(self.canonical_bytes).digest()


def parse_canonical_administrative_request_v1(payload: bytes) -> AdministrativeCommandRequestV1:
    """从 launcher 固定只读文件解析唯一规范请求并拒绝非规范等价 JSON。

    参数:
        payload（bytes）表示待解析、规范化并做字段闭包校验的原始载荷。

    返回:
        AdministrativeCommandRequestV1: 返回命令类型、幂等键、操作引用和专属载荷相互一致的管理请求。
    """

    if not isinstance(payload, bytes) or not 0 < len(payload) <= 65_536:
        raise _KnowledgeContractError("AdministrativeCommandRequestV1 文件大小无效")
    try:
        document = json.loads(payload.decode("utf-8", errors="strict"), object_pairs_hook=_unique_json_object)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _KnowledgeContractError("AdministrativeCommandRequestV1 不是严格 UTF-8 JSON") from None
    if not isinstance(document, Mapping) or set(document) != {
        "schema_version",
        "operation_ref",
        "command_type",
        "space_ref",
        "expected_access_revision",
        "payload",
    }:
        raise _KnowledgeContractError("AdministrativeCommandRequestV1 字段集合不一致")
    if document.get("schema_version") != _SCHEMA_VERSION:
        raise _KnowledgeContractError("AdministrativeCommandRequestV1 schema_version 不一致")
    command_type_text = document.get("command_type")
    if not isinstance(command_type_text, str):
        raise _KnowledgeContractError("AdministrativeCommandRequestV1 command_type 无效")
    try:
        command_type = AdministrativeCommandTypeV1(command_type_text)
    except (TypeError, ValueError):
        raise _KnowledgeContractError("AdministrativeCommandRequestV1 command_type 无效") from None
    raw_payload = document.get("payload")
    if not isinstance(raw_payload, Mapping):
        raise _KnowledgeContractError("AdministrativeCommandRequestV1 payload 必须为对象")
    operation_ref = document.get("operation_ref")
    if not isinstance(operation_ref, str):
        raise _KnowledgeContractError("operation_ref 必须为文本")
    space_ref = document.get("space_ref")
    if space_ref is not None and not isinstance(space_ref, str):
        raise _KnowledgeContractError("space_ref 必须为文本或 null")
    expected_access_revision = document.get("expected_access_revision")
    request = AdministrativeCommandRequestV1(
        operation_ref=operation_ref,
        command_type=command_type,
        space_ref=space_ref,
        expected_access_revision=(
            None
            if expected_access_revision is None
            else int(_require_uint64_text(expected_access_revision, field_name="expected_access_revision"))
        ),
        payload=_administrative_payload_from_object(command_type, raw_payload),
    )
    if not hmac.compare_digest(request.canonical_bytes, payload):
        raise _KnowledgeContractError("AdministrativeCommandRequestV1 文件不是 RFC 8785 规范字节")
    return request


@dataclass(frozen=True, slots=True)
class BackupInventoryCaptureV1:
    """同一数据库快照返回的备份身份、截止时间与两份结构化清单。"""

    backup_set_ref: str
    captured_at: datetime
    content_pin_deadline: datetime
    space_inventory: Mapping[str, object]
    source_inventory: Mapping[str, object]
    space_inventory_canonical_bytes: bytes = field(init=False, repr=False)
    source_inventory_canonical_bytes: bytes = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """校验并固化 ``BackupInventoryCaptureV1`` 值对象的字段格式与跨字段不变量。"""
        _require_uuidv7(self.backup_set_ref, field_name="backup_set_ref")
        captured_at = _require_utc_datetime(self.captured_at, field_name="captured_at")
        pin_deadline = _require_utc_datetime(self.content_pin_deadline, field_name="content_pin_deadline")
        if pin_deadline <= captured_at:
            raise _KnowledgeContractError("content_pin_deadline 必须晚于 captured_at")
        space_bytes = _validate_captured_inventory(
            self.space_inventory,
            schema_id="BackupSpaceInventoryV1",
            backup_set_ref=self.backup_set_ref,
            captured_at=captured_at,
            member_sort_key=_space_inventory_member_sort_key,
        )
        source_bytes = _validate_captured_inventory(
            self.source_inventory,
            schema_id="SourceInventoryV1",
            backup_set_ref=self.backup_set_ref,
            captured_at=captured_at,
            member_sort_key=_source_inventory_member_sort_key,
        )
        object.__setattr__(self, "space_inventory_canonical_bytes", space_bytes)
        object.__setattr__(self, "source_inventory_canonical_bytes", source_bytes)


@dataclass(frozen=True, slots=True)
class VerifiedBackupInventoriesV1:
    """应用独立规范化并核对后交给管理函数的三份备份清单。"""

    space_inventory_canonical_bytes: bytes
    source_inventory_canonical_bytes: bytes
    artifact_inventory_canonical_bytes: bytes
    space_inventory_digest: bytes
    source_inventory_digest: bytes
    artifact_inventory_digest: bytes
    content_pin_deadline: datetime

    def __post_init__(self) -> None:
        """校验并固化 ``VerifiedBackupInventoriesV1`` 值对象的字段格式与跨字段不变量。"""
        for field_name in (
            "space_inventory_canonical_bytes",
            "source_inventory_canonical_bytes",
            "artifact_inventory_canonical_bytes",
        ):
            value = getattr(self, field_name)
            if not isinstance(value, bytes) or not value:
                raise _KnowledgeContractError(f"{field_name} 必须为非空规范 JSON 字节")
        pairs = (
            (self.space_inventory_canonical_bytes, self.space_inventory_digest, "space_inventory_digest"),
            (self.source_inventory_canonical_bytes, self.source_inventory_digest, "source_inventory_digest"),
            (self.artifact_inventory_canonical_bytes, self.artifact_inventory_digest, "artifact_inventory_digest"),
        )
        for canonical_bytes, digest, field_name in pairs:
            _require_digest_bytes_or_none(digest, field_name=field_name, allow_none=False)
            if not hmac.compare_digest(sha256(canonical_bytes).digest(), digest):
                raise _KnowledgeContractError(f"{field_name} 与规范字节不一致")
        _require_utc_datetime(self.content_pin_deadline, field_name="content_pin_deadline")

    @classmethod
    def from_capture(
        cls,
        capture: BackupInventoryCaptureV1,
        artifact_inventory_document: Mapping[str, object],
    ) -> VerifiedBackupInventoriesV1:
        """核对制品清单与同次备份快照，形成三份清单的规范字节和摘要。

        参数:
            capture（BackupInventoryCaptureV1）表示从权威运行环境取得且待固化的观测快照。
            artifact_inventory_document（Mapping[str, object]）表示制品清单结构化文档，
                字段必须按冻结合同闭合。

        返回:
            VerifiedBackupInventoriesV1: 返回三份清单规范字节、摘要与内容保护期限相互一致的验证结果。
        """

        if not isinstance(capture, BackupInventoryCaptureV1):
            raise _KnowledgeContractError("备份捕获结果不是冻结类型")
        artifact_bytes = _validate_artifact_inventory(artifact_inventory_document, capture=capture)
        return cls(
            space_inventory_canonical_bytes=capture.space_inventory_canonical_bytes,
            source_inventory_canonical_bytes=capture.source_inventory_canonical_bytes,
            artifact_inventory_canonical_bytes=artifact_bytes,
            space_inventory_digest=sha256(capture.space_inventory_canonical_bytes).digest(),
            source_inventory_digest=sha256(capture.source_inventory_canonical_bytes).digest(),
            artifact_inventory_digest=sha256(artifact_bytes).digest(),
            content_pin_deadline=capture.content_pin_deadline,
        )

    def internal_context_object(self) -> dict[str, object]:
        """只固定字段集三份摘要和成员保护截止时间，不嵌入任意长度规范字节。

        返回:
            dict[str, object]: 返回仅含三份清单摘要和内容保护截止时间的内部上下文对象。
        """

        return {
            "artifact_inventory_digest": "sha256:" + self.artifact_inventory_digest.hex(),
            "content_pin_deadline": _utc_text(self.content_pin_deadline),
            "source_inventory_digest": "sha256:" + self.source_inventory_digest.hex(),
            "space_inventory_digest": "sha256:" + self.space_inventory_digest.hex(),
        }


class OperationProgressPhaseV1(StrEnum):
    """区分实际运行、等待操作者处理与定时维护，供页面展示可解释的进度。"""

    QUEUED = "queued"
    RUNNING = "running"
    CLEANING = "cleaning"
    FINALIZING = "finalizing"
    WAITING_RECEIPT = "waiting_receipt"
    WAITING_REVIEW = "waiting_review"
    WAITING_ADOPTION = "waiting_adoption"
    WAITING_MAINTENANCE = "waiting_maintenance"
    RESULT_UNKNOWN = "result_unknown"
    BLOCKED = "blocked"
    COMPLETED = "completed"


class OperationNextActionV1(StrEnum):
    """管理界面展示的固定接续动作；不携带任务载荷或任意命令。"""

    WAIT = "wait"
    REVIEW = "review"
    INSPECT = "inspect"
    RECONCILE = "reconcile"
    RETRY = "retry"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class OperationFollowUpV1:
    """原操作当前可执行的后续工作；仅为唤醒提示，领取与采用仍重新核验数据库。"""

    operation_ref: str
    task_types: tuple[OutboxTaskTypeV1, ...]
    build_required: bool

    def __post_init__(self) -> None:
        """只接受原操作、已登记任务类型及明确的构建处理提示。"""
        require_operation_ref_v1(self.operation_ref)
        if (type(self.build_required) is not bool or type(self.task_types) is not tuple
                or any(type(item) is not OutboxTaskTypeV1 for item in self.task_types)
                or self.task_types != tuple(sorted(set(self.task_types), key=lambda item: item.value))):
            raise _KnowledgeContractError("operation_followup_invalid")


@dataclass(frozen=True, slots=True)
class ImportRetrySuccessorV1:
    """沿原包前序关系可见的最新尝试；不改写原失败及其诊断。"""

    operation_ref: str
    state: OperationStateV1

    def __post_init__(self) -> None:
        _require_uuidv7(self.operation_ref, field_name="retry_successor.operation_ref")
        if type(self.state) is not OperationStateV1:
            raise _KnowledgeContractError("operation_retry_successor_invalid")


@dataclass(frozen=True, slots=True)
class OperationProgressV1:
    """有界业务摘要，由权威存储计算；同一具名定义供内部 API 生成页面类型。"""

    phase: OperationProgressPhaseV1
    needs_refresh: bool
    next_action: OperationNextActionV1
    next_attempt_at: datetime | None
    reason_code: str | None
    evaluation_run_ref: str | None
    task_types: tuple[OutboxTaskTypeV1, ...]
    retry_successor: ImportRetrySuccessorV1 | None = None

    def __post_init__(self) -> None:
        """固定枚举、布尔值、时刻和引用，不接受任意诊断文本。"""
        if (type(self.phase) is not OperationProgressPhaseV1 or type(self.next_action) is not OperationNextActionV1
                or type(self.needs_refresh) is not bool):
            raise _KnowledgeContractError("operation_progress_invalid")
        if self.next_attempt_at is not None:
            _require_utc_datetime(self.next_attempt_at, field_name="next_attempt_at")
        if self.evaluation_run_ref is not None:
            _require_uuidv7(self.evaluation_run_ref, field_name="evaluation_run_ref")
        if (type(self.task_types) is not tuple or any(type(item) is not OutboxTaskTypeV1 for item in self.task_types)
                or self.task_types != tuple(sorted(set(self.task_types), key=lambda item: item.value))):
            raise _KnowledgeContractError("operation_progress_tasks_invalid")
        if self.reason_code is not None and (
                not isinstance(self.reason_code, str)
                or re.fullmatch(r"[a-z][a-z0-9_]{0,127}", self.reason_code) is None):
            raise _KnowledgeContractError("operation_progress_reason_invalid")
        if self.retry_successor is not None and type(self.retry_successor) is not ImportRetrySuccessorV1:
            raise _KnowledgeContractError("operation_retry_successor_invalid")

    @classmethod
    def from_object(cls, value: Mapping[str, object]) -> OperationProgressV1:
        """读取存储的同一摘要，缺失字段不被默认值掩盖。"""
        fields = set(cls.__dataclass_fields__)
        if "retry_successor" not in value:
            fields.remove("retry_successor")
        _require_exact_status_fields(value, fields, field_name="operation_progress")
        timestamp = value["next_attempt_at"]
        if timestamp is not None and not isinstance(timestamp, str):
            raise _KnowledgeContractError("operation_progress_time_invalid")
        reason, run = value["reason_code"], value["evaluation_run_ref"]
        if (reason is not None and not isinstance(reason, str)) or (run is not None and not isinstance(run, str)):
            raise _KnowledgeContractError("operation_progress_reference_invalid")
        task_types = value["task_types"]
        if not isinstance(task_types, list) or any(not isinstance(item, str) for item in task_types):
            raise _KnowledgeContractError("operation_progress_tasks_invalid")
        successor = None
        if value.get("retry_successor") is not None:
            row = _require_status_mapping(value["retry_successor"], field_name="retry_successor")
            _require_exact_status_fields(row, {"operation_ref", "state"}, field_name="retry_successor")
            successor = ImportRetrySuccessorV1(
                _require_uuidv7(row["operation_ref"], field_name="retry_successor.operation_ref"),
                OperationStateV1(_require_nonempty_text(row["state"], field_name="retry_successor.state")),
            )
        return cls(OperationProgressPhaseV1(_require_nonempty_text(value["phase"], field_name="phase")),
            _require_status_boolean(value["needs_refresh"], field_name="needs_refresh"),
            OperationNextActionV1(_require_nonempty_text(value["next_action"], field_name="next_action")),
            None if timestamp is None else datetime.fromisoformat(timestamp), reason, run,
            tuple(OutboxTaskTypeV1(item) for item in task_types), successor)

    def to_json_object(self) -> dict[str, object]:
        """只投影声明字段；不从操作状态再次推导刷新条件。"""
        return {"phase": self.phase.value, "needs_refresh": self.needs_refresh, "next_action": self.next_action.value,
                "next_attempt_at": None if self.next_attempt_at is None else _utc_text(self.next_attempt_at),
                "reason_code": self.reason_code, "evaluation_run_ref": self.evaluation_run_ref,
                "task_types": [item.value for item in self.task_types], **(
                    {"retry_successor": {"operation_ref": self.retry_successor.operation_ref,
                                         "state": self.retry_successor.state.value}}
                    if self.retry_successor is not None else {}
                )}


@dataclass(frozen=True, slots=True, init=False)
class OperationStatusDetailV1:
    """只保存经过允许字段检查的安全进度固定字段集。"""

    _canonical_bytes: bytes = field(repr=False)

    def __init__(self, status_document: Mapping[str, object]) -> None:
        """校验管理操作的安全进度字段，并保存不可变的规范 JSON 表示。

        参数:
            status_document（Mapping[str, object]）表示仅含当前命令允许公开的进度字段对象。
        """
        normalized = _normalize_operation_status_detail(status_document)
        object.__setattr__(self, "_canonical_bytes", _canonical_json_bytes_v1(normalized))

    @property
    def progress(self) -> OperationProgressV1:
        """运行接续直接读取具名摘要，不由页面或宿主调用方重新解释任务明细。"""
        value = self.to_json_object().get("progress")
        if not isinstance(value, Mapping):
            raise _KnowledgeContractError("operation_progress_missing")
        return OperationProgressV1.from_object(value)

    def to_json_object(self) -> dict[str, object]:
        """恢复全新 JSON 对象，避免调用方修改领域对象内部状态。

        返回:
            dict[str, object]: 返回只含冻结字段且可直接规范 JSON 编码的对象。
        """

        value = json.loads(self._canonical_bytes)
        if not isinstance(value, dict):
            raise _KnowledgeContractError("status_detail 规范固定字段集不是对象")
        return {str(key): nested for key, nested in value.items()}

    def validate_for(self, command_type: OperationCommandTypeV1) -> None:
        """核对命令关联的业务详情；任务摘要由数据库按所属操作读取。

        参数:
            command_type（OperationCommandTypeV1）表示冻结清单中的命令类型标识。
        """

        status_document = self.to_json_object()
        actual = frozenset(status_document)
        allowed = _operation_status_detail_fields(command_type) | {"progress"}
        if not actual <= allowed:
            raise _KnowledgeContractError("status_detail 与 command_type 不一致")


@dataclass(frozen=True, slots=True)
class OperationStatusV1:
    """只读状态命令允许公开的十字段操作固定字段集。"""

    operation_ref: str
    space_ref: str | None
    command_type: OperationCommandTypeV1
    state: OperationStateV1
    result_digest: bytes | None
    failure_code: str | None
    accepted_at: datetime
    completed_at: datetime | None
    status_detail: OperationStatusDetailV1
    observed_at: datetime

    def __post_init__(self) -> None:
        """校验并固化 ``OperationStatusV1`` 值对象的字段格式与跨字段不变量。"""
        _require_uuidv7(self.operation_ref, field_name="operation_ref")
        if not isinstance(self.command_type, OperationCommandTypeV1):
            raise _KnowledgeContractError("operation command_type 不在冻结集合")
        if not isinstance(self.state, OperationStateV1):
            raise _KnowledgeContractError("operation state 不在冻结集合")
        if self.command_type is OperationCommandTypeV1.SPACE_REGISTER:
            _require_uuidv7(self.space_ref, field_name="space_ref")
        elif self.command_type in _GLOBAL_OPERATION_COMMANDS:
            if self.space_ref is not None:
                raise _KnowledgeContractError("全局备份或恢复操作的 space_ref 必须为空")
        else:
            _require_uuidv7(self.space_ref, field_name="space_ref")
        _require_digest_bytes_or_none(self.result_digest, field_name="result_digest")
        _require_utc_datetime(self.accepted_at, field_name="accepted_at")
        if not isinstance(self.status_detail, OperationStatusDetailV1):
            raise _KnowledgeContractError("status_detail 必须为冻结安全进度类型")
        self.status_detail.validate_for(self.command_type)
        _require_utc_datetime(self.observed_at, field_name="observed_at")
        if self.observed_at < self.accepted_at:
            raise _KnowledgeContractError("observed_at 不得早于 accepted_at")
        if self.completed_at is not None:
            _require_utc_datetime(self.completed_at, field_name="completed_at")
            if self.completed_at < self.accepted_at:
                raise _KnowledgeContractError("completed_at 不得早于 accepted_at")
            if self.completed_at > self.observed_at:
                raise _KnowledgeContractError("completed_at 不得晚于 observed_at")
        self._validate_state_fields()

    def _validate_state_fields(self) -> None:
        """拒绝状态、结果摘要、失败码和完成时间之间的值不一致组合。"""

        completed_states = {
            OperationStateV1.SUCCEEDED,
            OperationStateV1.FAILED_RETRYABLE,
            OperationStateV1.FAILED_TERMINAL,
        }
        failed_states = {OperationStateV1.FAILED_RETRYABLE, OperationStateV1.FAILED_TERMINAL}
        if self.state in completed_states:
            if self.completed_at is None or self.result_digest is None:
                raise _KnowledgeContractError("已确认结束状态必须携带完成时间和结果摘要")
        elif self.completed_at is not None or self.result_digest is not None:
            raise _KnowledgeContractError("未确认结束状态不得携带完成时间或结果摘要")
        if self.state in failed_states:
            if not isinstance(self.failure_code, str) or _FAILURE_CODE.fullmatch(self.failure_code) is None:
                raise _KnowledgeContractError("失败状态的 failure_code 必须为受限 ASCII 机器码")
        elif self.failure_code is not None:
            raise _KnowledgeContractError("非失败状态不得携带 failure_code")

    def to_json_object(self) -> dict[str, object]:
        """形成 CLI 稳定输出；数据库摘要以带算法前缀文本呈现。

        返回:
            dict[str, object]: 返回只含冻结字段且可直接规范 JSON 编码的对象。
        """

        return {
            "operation_ref": self.operation_ref,
            "space_ref": self.space_ref,
            "command_type": self.command_type.value,
            "state": self.state.value,
            "result_digest": _digest_text_or_none(self.result_digest),
            "failure_code": self.failure_code,
            "accepted_at": _utc_text(self.accepted_at),
            "completed_at": (None if self.completed_at is None else _utc_text(self.completed_at)),
            "status_detail": self.status_detail.to_json_object(),
            "observed_at": _utc_text(self.observed_at),
        }


@dataclass(frozen=True, slots=True)
class AdministrativeOperationRecordV1:
    """控制仓储在同一事务内重新读取的操作状态。"""

    status: OperationStatusV1

    def __post_init__(self) -> None:
        """校验并固化 ``AdministrativeOperationRecordV1`` 值对象的字段格式与跨字段不变量。"""
        if not isinstance(self.status, OperationStatusV1):
            raise _KnowledgeContractError("控制仓储记录必须携带冻结操作状态")


@dataclass(frozen=True, slots=True)
class DatabaseMigrationBindingV1:
    """把发布基线、DDL、完整目录身份与两项宿主证明绑定为一次调用输入。

    ``migration_artifact_version`` 标识 DDL 制品，不选择知识库合同版本。
    """

    version_baseline: KnowledgeContractBaselineV1
    migration_artifact_version: str
    migration_filename: str
    ddl_sha256: str
    locked_catalog_identity_digest: bytes
    launcher_binding_record_digest: str
    project_image_verification_record_digest: str
    project_image_manifest_digest: str
    _binding_digest: str = field(init=False, repr=False)
    schema_version: int = _SCHEMA_VERSION

    def __post_init__(self) -> None:
        """校验并固化 ``DatabaseMigrationBindingV1`` 值对象的字段格式与跨字段不变量。"""
        if not isinstance(self.version_baseline, KnowledgeContractBaselineV1):
            raise _KnowledgeContractError("数据库迁移绑定必须携带知识合同基线")
        _require_nonempty_text(
            self.migration_artifact_version,
            field_name="migration_artifact_version",
        )
        if self.migration_filename != "baseline.sql":
            raise _KnowledgeContractError("数据库建库仅接受当前唯一基线文件")
        _require_sha256_text(self.ddl_sha256, field_name="ddl_sha256")
        for field_name in (
            "launcher_binding_record_digest",
            "project_image_verification_record_digest",
            "project_image_manifest_digest",
        ):
            _require_sha256_text(getattr(self, field_name), field_name=field_name)
        _require_digest_bytes_or_none(
            self.locked_catalog_identity_digest,
            field_name="locked_catalog_identity_digest",
            allow_none=False,
        )
        if type(self.schema_version) is not int or self.schema_version != _SCHEMA_VERSION:
            raise _KnowledgeContractError("数据库迁移绑定 schema_version 无效")
        binding_digest = "sha256:" + sha256(_canonical_json_bytes_v1(self._body())).hexdigest()
        object.__setattr__(self, "_binding_digest", binding_digest)

    @property
    def binding_digest(self) -> str:
        """返回覆盖知识合同基线、两项宿主证明和完整迁移发布身份的规范摘要。

        返回:
            str: 返回绑定记录规范表示的 SHA-256 摘要。
        """

        return self._binding_digest

    def _body(self) -> dict[str, object]:
        """构造 binding_digest 覆盖的固定发布身份。"""

        return {
            "schema_version": self.schema_version,
            "version_baseline": self.version_baseline.to_json_object(),
            "migration_artifact_version": self.migration_artifact_version,
            "migration_filename": self.migration_filename,
            "ddl_sha256": self.ddl_sha256,
            "locked_catalog_identity_digest": "sha256:" + self.locked_catalog_identity_digest.hex(),
            "launcher_binding_record_digest": self.launcher_binding_record_digest,
            "project_image_verification_record_digest": self.project_image_verification_record_digest,
            "project_image_manifest_digest": self.project_image_manifest_digest,
        }


@dataclass(frozen=True, slots=True)
class DatabaseMigrationResultV1:
    """分别保存精确结构采用结果与已回读的说明发布结果，no-op 不掩盖说明更新。"""

    binding: DatabaseMigrationBindingV1
    applied: bool
    catalog_identity_digest: bytes
    description_digest: bytes
    description_changed_count: int

    def __post_init__(self) -> None:
        """校验并固化 ``DatabaseMigrationResultV1`` 值对象的字段格式与跨字段不变量。"""
        if not isinstance(self.binding, DatabaseMigrationBindingV1):
            raise _KnowledgeContractError("数据库迁移结果必须回带已消费的冻结绑定")
        if type(self.applied) is not bool:
            raise _KnowledgeContractError("applied 必须为布尔值")
        _require_digest_bytes_or_none(
            self.catalog_identity_digest,
            field_name="catalog_identity_digest",
            allow_none=False,
        )
        if not hmac.compare_digest(
            self.catalog_identity_digest,
            self.binding.locked_catalog_identity_digest,
        ):
            raise _KnowledgeContractError("数据库迁移结果目录身份与锁定值不一致")
        _require_digest_bytes_or_none(self.description_digest, field_name="description_digest", allow_none=False)
        if type(self.description_changed_count) is not int or self.description_changed_count < 0:
            raise _KnowledgeContractError("description_changed_count 必须为非负整数")


@dataclass(frozen=True, slots=True)
class InternalControlTaskResultV1:
    """内部固定调度命令完成数据库内领取与对账后的摘要结果。"""

    command: InternalControlCommandV1
    processed_count: int
    result_digest: bytes
    worker_failures: tuple[Mapping[str, object], ...] = ()
    related_operation_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """校验并固化 ``InternalControlTaskResultV1`` 值对象的字段格式与跨字段不变量。"""
        if not isinstance(self.command, InternalControlCommandV1) or self.command in {
            InternalControlCommandV1.DATABASE_MIGRATE,
            InternalControlCommandV1.PROCESS_IMPORT_PACKAGE,
            InternalControlCommandV1.PROCESS_KNOWLEDGE_VERSION_BUILD,
        }:
            raise _KnowledgeContractError("内部任务结果 command 无效")
        if type(self.processed_count) is not int or self.processed_count < 0:
            raise _KnowledgeContractError("processed_count 必须为非负整数")
        _require_digest_bytes_or_none(self.result_digest, field_name="result_digest", allow_none=False)
        failures: list[Mapping[str, object]] = []
        for diagnostic in self.worker_failures:
            if set(diagnostic) != {
                "outbox_ref", "operation_ref", "task_type", "phase", "failure_code", "attempt_count",
            }:
                raise _KnowledgeContractError("内部任务诊断字段无效")
            _require_uuidv7(diagnostic["outbox_ref"], field_name="outbox_ref")
            _require_uuidv7(diagnostic["operation_ref"], field_name="operation_ref")
            if diagnostic["task_type"] not in {
                OutboxTaskTypeV1.QDRANT_CONTROL.value, OutboxTaskTypeV1.DELETION.value,
                OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH.value,
                OutboxTaskTypeV1.RELEASE_EVALUATION.value,
            }:
                raise _KnowledgeContractError("内部任务诊断类型无效")
            OneShotWorkerFailureV1.from_object({
                key: diagnostic[key] for key in ("phase", "failure_code", "attempt_count")
            })
            failures.append(MappingProxyType(dict(diagnostic)))
        object.__setattr__(self, "worker_failures", tuple(failures))
        if (type(self.related_operation_refs) is not tuple
                or self.related_operation_refs != tuple(sorted(set(self.related_operation_refs)))):
            raise _KnowledgeContractError("内部任务相关操作必须去重并排序")
        for reference in self.related_operation_refs:
            _require_uuidv7(reference, field_name="operation_ref")


@dataclass(frozen=True, slots=True)
class AdministrativeCommandInvocationV1:
    """交给控制应用受理的固定状态变更调用。"""

    request: AdministrativeCommandRequestV1


@dataclass(frozen=True, slots=True)
class OperationStatusInvocationV1:
    """不创建操作记录的只读状态调用。"""

    operation_ref: str

    def __post_init__(self) -> None:
        """校验并固化 ``OperationStatusInvocationV1`` 值对象的字段格式与跨字段不变量。"""
        _require_uuidv7(self.operation_ref, field_name="operation_ref")


@dataclass(frozen=True, slots=True)
class DatabaseMigrationInvocationV1:
    """只允许独立迁移凭据配置执行的内部迁移调用。"""


@dataclass(frozen=True, slots=True)
class InternalScheduledInvocationV1:
    """已实现的固定内部调度调用；未知结果对账是路由职责，不由调用者关闭。"""

    command: InternalControlCommandV1
    task_set: InternalDueTaskSetV1 | None = None

    def __post_init__(self) -> None:
        """校验并固化 ``InternalScheduledInvocationV1`` 值对象的字段格式与跨字段不变量。"""
        if not isinstance(self.command, InternalControlCommandV1) or self.command not in {
            InternalControlCommandV1.RUN_DUE,
            InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE,
        }:
            raise _KnowledgeContractError("内部调度命令无效")
        if self.command is InternalControlCommandV1.RUN_DUE:
            if not isinstance(self.task_set, InternalDueTaskSetV1):
                raise _KnowledgeContractError("run-due 必须选择固定任务集合")
        elif self.task_set is not None:
            raise _KnowledgeContractError("访问变化发布不接收任务集合")


@dataclass(frozen=True, slots=True)
class ImportPackageProcessingInvocationV1:
    """只携带数据库已提交操作引用的导入包处理调用。"""

    operation: ImportPackageProcessingRequestV1

    def __post_init__(self) -> None:
        """校验并固化 ``ImportPackageProcessingInvocationV1`` 值对象的字段格式与跨字段不变量。"""
        if not isinstance(self.operation, ImportPackageProcessingRequestV1):
            raise _KnowledgeContractError("process-import-package 必须携带已受理操作")


@dataclass(frozen=True, slots=True)
class KnowledgeVersionBuildProcessingInvocationV1:
    """只携带数据库已提交操作引用的知识版本构建调用。"""

    operation: KnowledgeVersionBuildProcessingRequestV1

    def __post_init__(self) -> None:
        """校验并固化 ``KnowledgeVersionBuildProcessingInvocationV1`` 值对象的字段格式与跨字段不变量。"""
        if not isinstance(self.operation, KnowledgeVersionBuildProcessingRequestV1):
            raise _KnowledgeContractError("process-knowledge-version-build 必须携带已受理操作")


type KbctlInvocationV1 = (
    AdministrativeCommandInvocationV1
    | OperationStatusInvocationV1
    | ManagementQueryV1
    | DatabaseMigrationInvocationV1
    | ImportPackageProcessingInvocationV1
    | KnowledgeVersionBuildProcessingInvocationV1
    | InternalScheduledInvocationV1
)


@dataclass(frozen=True, slots=True)
class LauncherInvocationV1:
    """启动器认证后注入的、不能由公开 argv 指定的最小调用身份。"""

    binding_id: str
    caller_uid: int
    canonical_request_path: PurePosixPath | None
    administrative_request: AdministrativeCommandRequestV1 | None
    version_baseline: KnowledgeContractBaselineV1
    database_migration_binding: DatabaseMigrationBindingV1 | None
    invocation_ref: str | None = None
    invocation_digest: str | None = None
    remaining_runtime_seconds: float | None = None

    def __post_init__(self) -> None:
        """校验并固化 ``LauncherInvocationV1`` 值对象的字段格式与跨字段不变量。"""
        if not isinstance(self.version_baseline, KnowledgeContractBaselineV1):
            raise _KnowledgeContractError("launcher 调用必须携带已验证知识合同基线")
        if self.invocation_ref is not None:
            _require_uuidv7(self.invocation_ref, field_name="invocation_ref")
        internal = (self.invocation_ref, self.invocation_digest, self.remaining_runtime_seconds)
        if any(value is not None for value in internal) and (
            any(value is None for value in internal)
            or not isinstance(self.invocation_digest, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", self.invocation_digest) is None
            or not isinstance(self.remaining_runtime_seconds, int | float)
            or isinstance(self.remaining_runtime_seconds, bool)
            or not math.isfinite(self.remaining_runtime_seconds)
            or self.remaining_runtime_seconds < 0
        ):
            raise _KnowledgeContractError("launcher 内部执行身份或观察预算无效")
        if self.database_migration_binding is not None and not isinstance(
            self.database_migration_binding,
            DatabaseMigrationBindingV1,
        ):
            raise _KnowledgeContractError("launcher 调用数据库迁移绑定类型无效")


def require_caller_uid_v1(value: object) -> int:
    """只校验 Linux 调用者 UID 的格式与范围；身份认证由各受信入口负责。

    参数:
        value（object）表示待执行结构、范围或标识格式校验的输入值。

    返回:
        int: 返回经格式与范围校验后的规范值；无效输入以领域错误拒绝。
    """

    if type(value) is not int or not 0 <= value <= _MAX_CALLER_UID:
        raise _KnowledgeContractError("caller_uid 超出冻结 Linux UID 范围")
    return value


def require_operation_ref_v1(value: object) -> str:
    """验证只读或对账入口使用的 UUIDv7 操作引用。

    参数:
        value（object）表示待执行结构、范围或标识格式校验的输入值。

    返回:
        str: 返回经格式与范围校验后的规范值；无效输入以领域错误拒绝。
    """

    return _require_uuidv7(value, field_name="operation_ref")


def operation_command_type_for_administrative_v1(
    command_type: AdministrativeCommandTypeV1,
) -> OperationCommandTypeV1:
    """把外部命令安全转换为操作表允许的命令类型，不允许内部类型反向进入请求。

    参数:
        command_type（AdministrativeCommandTypeV1）表示冻结清单中的命令类型标识。

        返回:
            OperationCommandTypeV1: 返回与外部管理命令同值的内部操作类型。
    """

    if not isinstance(command_type, AdministrativeCommandTypeV1):
        raise _KnowledgeContractError("外部 command_type 不在冻结集合")
    return OperationCommandTypeV1(command_type.value)


def _administrative_payload_from_object(
    command_type: AdministrativeCommandTypeV1,
    payload: Mapping[str, object],
) -> AdministrativeCommandPayloadV1:
    """逐命令把规范请求对象恢复为独立 DTO，不提供通用 Mapping 透传。"""

    if command_type in {AdministrativeCommandTypeV1.SPACE_USAGE_RULE_SET,
                        AdministrativeCommandTypeV1.SOURCE_RIGHTS_CONFIRM}:
        field_name = "terms" if command_type is AdministrativeCommandTypeV1.SPACE_USAGE_RULE_SET else "confirmations"
        fields = {"operator_ref", "operator_identity_source", "expected_rule_revision", field_name}
        auto_publish = (command_type is AdministrativeCommandTypeV1.SPACE_USAGE_RULE_SET
                        and "auto_publish_new_sources" in payload)
        if auto_publish:
            fields.add("auto_publish_new_sources")
            if payload["auto_publish_new_sources"] is not True:
                raise _KnowledgeContractError("usage_rule_full_coverage_required")
        _require_exact_payload_fields(payload, fields)
        operator = _payload_text(payload, "operator_ref")
        operator_identity_source = _payload_text(payload, "operator_identity_source")
        raw_revision = payload.get("expected_rule_revision")
        revision = 0 if raw_revision == "0" else int(
            _require_uint64_text(raw_revision, field_name="expected_rule_revision"),
        )
        if command_type is AdministrativeCommandTypeV1.SPACE_USAGE_RULE_SET:
            if operator_identity_source not in ("workbench",):
                raise _KnowledgeContractError("rights_operator_identity_source_invalid")
            raw_terms = payload["terms"]
            return SpaceUsageRuleSetPayloadV1(
                operator, revision, None if raw_terms is None else SourceUseTermsV1.from_object(raw_terms),
                operator_identity_source="workbench",
                auto_publish_new_sources=auto_publish,
            )
        verified_identity_source: Literal["workbench", "space_rule"]
        if operator_identity_source == "space_rule":
            verified_identity_source = "space_rule"
        elif operator_identity_source == "workbench":
            verified_identity_source = "workbench"
        else:
            raise _KnowledgeContractError("rights_operator_identity_source_invalid")
        rows = payload["confirmations"]
        if not isinstance(rows, list):
            raise _KnowledgeContractError("rights_confirmation_count_invalid")
        confirmations: list[SourceRightsConfirmationItemV1] = []
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"source_version_ref", "exception_terms"}:
                raise _KnowledgeContractError("rights_confirmation_fields_invalid")
            confirmations.append(SourceRightsConfirmationItemV1(
                _payload_text(row, "source_version_ref"),
                None if row["exception_terms"] is None else SourceUseTermsV1.from_object(row["exception_terms"]),
            ))
        return SourceRightsConfirmPayloadV1(operator, revision, tuple(confirmations),
                                            operator_identity_source=verified_identity_source)
    if command_type is AdministrativeCommandTypeV1.SPACE_REGISTER:
        _require_exact_payload_fields(
            payload,
            {"audience_kind", "organization_context_ref", "use_context"},
        )
        organization_context_ref = payload.get("organization_context_ref")
        if organization_context_ref is not None and not isinstance(organization_context_ref, str):
            raise _KnowledgeContractError("organization_context_ref 必须为文本或 null")
        try:
            audience_kind = KnowledgeAudienceKindV1(_payload_text(payload, "audience_kind"))
            use_context = require_knowledge_use_context_v1(_payload_text(payload, "use_context"))
        except (TypeError, ValueError):
            raise _KnowledgeContractError("space.register.v1 受众或用途无效") from None
        return SpaceRegisterPayloadV1(
            audience_kind=audience_kind,
            organization_context_ref=organization_context_ref,
            use_context=use_context,
        )
    if command_type is AdministrativeCommandTypeV1.SPACE_CLOSE:
        _require_exact_payload_fields(payload, set())
        return SpaceClosePayloadV1()
    if command_type is AdministrativeCommandTypeV1.IMPORT_PACKAGE_ACCEPT:
        fields = {"manifest_digest"}
        if "retry_previous_operation_ref" in payload:
            fields.add("retry_previous_operation_ref")
        _require_exact_payload_fields(payload, fields)
        return ImportPackageAcceptPayloadV1(
            manifest_digest=_payload_text(payload, "manifest_digest"),
            retry_previous_operation_ref=(
                _payload_text(payload, "retry_previous_operation_ref")
                if "retry_previous_operation_ref" in payload else None
            ),
        )
    if command_type in {AdministrativeCommandTypeV1.SOURCE_REVOKE, AdministrativeCommandTypeV1.SOURCE_RECYCLE,
                        AdministrativeCommandTypeV1.SOURCE_RESTORE}:
        _require_exact_payload_fields(payload, {"source_ref"})
        return SourceReferencePayloadV1(source_ref=_payload_text(payload, "source_ref"))
    if command_type is AdministrativeCommandTypeV1.SOURCE_ACCESS_ASSIGN:
        return SourceAccessAssignPayloadV1.from_object(payload)
    if command_type is AdministrativeCommandTypeV1.MATERIAL_ACCESS_ASSIGN:
        _require_exact_payload_fields(payload, {"material_ref", "acl_policy_ref", "acl_policy_version"})
        return MaterialAccessAssignPayloadV1(
            material_ref=_payload_text(payload, "material_ref"),
            acl_policy_ref=_payload_text(payload, "acl_policy_ref"),
            acl_policy_version=int(
                _require_uint64_text(payload.get("acl_policy_version"), field_name="acl_policy_version")
            ),
        )
    if command_type is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_BUILD:
        _require_exact_payload_fields(payload, {"build_scope", "source_governance_review"})
        reviews = payload.get("source_governance_review")
        if not isinstance(reviews, list):
            raise _KnowledgeContractError("来源治理评审必须为数组")
        items: list[SourceGovernanceReviewItemV1] = []
        for row in reviews:
            if not isinstance(row, dict) or set(row) != {"source_version_ref", "conflict_group_ref"}:
                raise _KnowledgeContractError("来源治理评审字段不完整")
            reference, group = row["source_version_ref"], row["conflict_group_ref"]
            if not isinstance(reference, str) or group is not None and not isinstance(group, str):
                raise _KnowledgeContractError("来源治理评审引用非法")
            items.append(SourceGovernanceReviewItemV1(reference, group))
        return KnowledgeVersionBuildPayloadV1(_payload_text(payload, "build_scope"), tuple(items))
    if command_type is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE:
        _require_exact_payload_fields(payload, {
            "knowledge_version_ref", "expected_version_revision",
            "evaluation_dataset_ref", "evaluation_definition_digest",
        })
        return KnowledgeVersionEvaluatePayloadV1(
            knowledge_version_ref=_payload_text(payload, "knowledge_version_ref"),
            expected_version_revision=int(_require_uint64_text(
                payload.get("expected_version_revision"), field_name="expected_version_revision")),
            evaluation_dataset_ref=_payload_text(payload, "evaluation_dataset_ref"),
            evaluation_definition_digest=_payload_text(payload, "evaluation_definition_digest"),
        )
    if command_type in {
        AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_ACTIVATE,
        AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_DEACTIVATE,
        AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_DELETE,
    }:
        fields = {"knowledge_version_ref", "expected_version_revision"}
        if command_type is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_ACTIVATE:
            fields.add("expected_active_knowledge_version_ref")
        _require_exact_payload_fields(payload, fields)
        knowledge_version_ref = _payload_text(payload, "knowledge_version_ref")
        expected_version_revision = int(
            _require_uint64_text(
                payload.get("expected_version_revision"),
                field_name="expected_version_revision",
            )
        )
        if command_type is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_ACTIVATE:
            return KnowledgeVersionActivatePayloadV1(
                knowledge_version_ref=knowledge_version_ref,
                expected_version_revision=expected_version_revision,
                expected_active_knowledge_version_ref=(
                    None if payload["expected_active_knowledge_version_ref"] is None
                    else _payload_text(payload, "expected_active_knowledge_version_ref")
                ),
            )
        if command_type is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_DEACTIVATE:
            return KnowledgeVersionDeactivatePayloadV1(
                knowledge_version_ref=knowledge_version_ref,
                expected_version_revision=expected_version_revision,
            )
        return KnowledgeVersionDeletePayloadV1(
            knowledge_version_ref=knowledge_version_ref,
            expected_version_revision=expected_version_revision,
        )
    if command_type is AdministrativeCommandTypeV1.BUILD_ATTEMPT_CANCEL:
        _require_exact_payload_fields(payload, {"attempt_ref"})
        return BuildAttemptCancelPayloadV1(attempt_ref=_payload_text(payload, "attempt_ref"))
    if command_type is AdministrativeCommandTypeV1.BACKUP_CREATE:
        _require_exact_payload_fields(payload, set())
        return BackupCreatePayloadV1()
    if command_type is AdministrativeCommandTypeV1.BACKUP_VERIFY:
        _require_exact_payload_fields(payload, {"backup_set_ref"})
        return BackupVerifyPayloadV1(backup_set_ref=_payload_text(payload, "backup_set_ref"))
    if command_type is AdministrativeCommandTypeV1.RESTORE_VERIFY:
        _require_exact_payload_fields(payload, {"backup_set_ref"})
        return RestoreVerifyPayloadV1(backup_set_ref=_payload_text(payload, "backup_set_ref"))
    if command_type is AdministrativeCommandTypeV1.RESTORE_INITIALIZE:
        _require_exact_payload_fields(payload, {"recovery_check_ref"})
        return RestoreInitializePayloadV1(recovery_check_ref=_payload_text(payload, "recovery_check_ref"))
    raise _KnowledgeContractError("命令没有冻结 payload DTO")


def _require_exact_payload_fields(payload: Mapping[str, object], expected: set[str]) -> None:
    """拒绝缺少或新增任一命令专属 payload 字段。"""

    if set(payload) != expected:
        raise _KnowledgeContractError("命令 payload 字段集合不一致")


def _payload_text(payload: Mapping[str, object], field_name: str) -> str:
    """读取规范 payload 中的文本，具体格式继续由领域 DTO 校验。"""

    value = payload.get(field_name)
    if not isinstance(value, str):
        raise _KnowledgeContractError(f"payload 字段 {field_name} 必须为文本")
    return value


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """拒绝请求文件中的重复 JSON 键，避免摘要与数据库解释分叉。"""

    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _KnowledgeContractError("AdministrativeCommandRequestV1 包含重复字段")
        result[key] = value
    return result


def _version_transition_object(knowledge_version_ref: str, expected_version_revision: int) -> dict[str, object]:
    """形成三种版本动作共用但不共享 DTO 类型的字段固定字段集。"""

    return {
        "knowledge_version_ref": knowledge_version_ref,
        "expected_version_revision": str(expected_version_revision),
    }


def _validate_version_transition_fields(knowledge_version_ref: str, expected_version_revision: int) -> None:
    """验证版本动作共同的引用和预期修订边界。"""

    _require_uuidv7(knowledge_version_ref, field_name="knowledge_version_ref")
    _require_uint64(expected_version_revision, field_name="expected_version_revision")


def _require_uuidv7(value: object, *, field_name: str) -> str:
    """返回规范小写 UUIDv7 文本并拒绝其他 UUID 版本。"""

    if not isinstance(value, str):
        raise _KnowledgeContractError(f"{field_name} 必须为 UUIDv7 文本")
    try:
        parsed = uuid.UUID(value)
    except ValueError as error:
        raise _KnowledgeContractError(f"{field_name} 必须为 UUIDv7 文本") from error
    if parsed.version != 7 or str(parsed) != value:
        raise _KnowledgeContractError(f"{field_name} 必须为规范小写 UUIDv7 文本")
    return value


def _require_uint64(value: object, *, field_name: str) -> int:
    """验证数据库正修订号使用的非零 uint64。"""

    if type(value) is not int or not 1 <= value <= _MAX_UINT64:
        raise _KnowledgeContractError(f"{field_name} 必须为 1..2^64-1 的整数")
    return value


def _require_nonempty_text(value: object, *, field_name: str) -> str:
    """拒绝空白和控制字符，同时保留调用方的精确业务文本。"""

    if not isinstance(value, str) or not value.strip() or _CONTROL_CHARACTER.search(value) is not None:
        raise _KnowledgeContractError(f"{field_name} 必须为不含控制字符的非空文本")
    _require_scalar_unicode_v1(value, field_name=field_name)
    return value


def _require_sha256_text(value: object, *, field_name: str) -> str:
    """验证对外使用的带算法前缀 SHA-256 文本。"""

    if not isinstance(value, str) or _SHA256_TEXT.fullmatch(value) is None:
        raise _KnowledgeContractError(f"{field_name} 必须为 sha256:<64位小写十六进制>")
    return value


def _require_digest_bytes_or_none(
    value: object,
    *,
    field_name: str,
    allow_none: bool = True,
) -> bytes | None:
    """验证 PostgreSQL bytea 固定字段集只能是 32 字节摘要或允许的空值。"""

    if value is None and allow_none:
        return None
    if not isinstance(value, bytes) or len(value) != 32:
        raise _KnowledgeContractError(f"{field_name} 必须为 32 字节 SHA-256")
    return value


def _digest_text_or_none(value: bytes | None) -> str | None:
    """把数据库摘要稳定呈现为带算法前缀文本。"""

    return None if value is None else "sha256:" + value.hex()


def _validate_captured_inventory(
    inventory: Mapping[str, object],
    *,
    schema_id: str,
    backup_set_ref: str,
    captured_at: datetime,
    member_sort_key: Callable[[Mapping[str, object]], tuple[bytes, ...]],
) -> bytes:
    """核对数据库捕获清单的顶层身份、完整成员集合与冻结排序。"""

    if not isinstance(inventory, Mapping) or set(inventory) != {
        "schema_version",
        "backup_set_ref",
        "captured_at",
        "members",
    }:
        raise _KnowledgeContractError(f"{schema_id} 顶层字段不完整")
    if type(inventory.get("schema_version")) is not int or inventory["schema_version"] != 1:
        raise _KnowledgeContractError(f"{schema_id} schema_version 必须为 1")
    if inventory.get("backup_set_ref") != backup_set_ref:
        raise _KnowledgeContractError(f"{schema_id} 与捕获身份不一致")
    _require_matching_inventory_time(
        inventory.get("captured_at"),
        captured_at=captured_at,
        schema_id=schema_id,
    )
    raw_members = _require_mapping_sequence(
        inventory.get("members"),
        field_name=f"{schema_id}.members",
    )
    members = (
        tuple(_normalize_space_inventory_member(member) for member in raw_members)
        if schema_id == "BackupSpaceInventoryV1"
        else raw_members
    )
    keys = [member_sort_key(member) for member in members]
    if keys != sorted(keys) or len(keys) != len(set(keys)):
        raise _KnowledgeContractError(f"{schema_id} 成员未按冻结身份唯一排序")
    return _canonical_json_bytes_v1(
        {
            "schema_version": 1,
            "backup_set_ref": backup_set_ref,
            "captured_at": _utc_text(captured_at),
            "members": members,
        }
    )


def _require_matching_inventory_time(
    value: object,
    *,
    captured_at: datetime,
    schema_id: str,
) -> None:
    """核对 PostgreSQL JSONB 时间后统一为规范 UTC 微秒文本。"""

    if not isinstance(value, str):
        raise _KnowledgeContractError(f"{schema_id} captured_at 类型无效")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise _KnowledgeContractError(f"{schema_id} captured_at 格式无效") from None
    if parsed != captured_at or parsed.utcoffset() != timedelta(0):
        raise _KnowledgeContractError(f"{schema_id} 与捕获时间不一致")


def _normalize_space_inventory_member(member: Mapping[str, object]) -> Mapping[str, object]:
    """把 PostgreSQL bigint 规范化为机器锁要求的无前导零 uint64 字符串。"""

    revision = member.get("access_revision")
    if type(revision) is int:
        _require_uint64(revision, field_name="space inventory access_revision")
        revision_text = str(revision)
    else:
        revision_text = _require_uint64_text(
            revision,
            field_name="space inventory access_revision",
        )
    return {**member, "access_revision": revision_text}


def _space_inventory_member_sort_key(member: Mapping[str, object]) -> tuple[bytes, ...]:
    """验证空间清单成员并返回 UUID 原字节排序键。"""

    expected_fields = {
        "space_ref",
        "access_revision",
        "active_knowledge_version_ref",
        "qdrant_snapshot_ref",
    }
    if set(member) != expected_fields:
        raise _KnowledgeContractError("BackupSpaceInventoryItemV1 字段不完整")
    space_ref = _require_uuidv7(member.get("space_ref"), field_name="space inventory space_ref")
    _require_uint64_text(member.get("access_revision"), field_name="space inventory access_revision")
    active_version = member.get("active_knowledge_version_ref")
    snapshot_ref = member.get("qdrant_snapshot_ref")
    if active_version is None:
        if snapshot_ref is not None:
            raise _KnowledgeContractError("无活动知识版本时不得预分配 Qdrant 快照目标")
    else:
        _require_uuidv7(active_version, field_name="active_knowledge_version_ref")
        _require_nonempty_text(snapshot_ref, field_name="qdrant_snapshot_ref")
    return (uuid.UUID(space_ref).bytes,)


def _source_inventory_member_sort_key(member: Mapping[str, object]) -> tuple[bytes, ...]:
    """验证来源清单成员及规范文件身份并返回冻结 UTF-8 排序键。"""

    expected_fields = {
        "space_ref",
        "source_ref",
        "source_version_ref",
        "import_package_ref",
        "source_object_ref",
        "classification_code",
        "rights_basis_ref",
        "rights_declaration_ref",
        "source_lineage_ref",
        "source_object_relative_path",
        "source_object_sha256",
        "source_object_size_bytes",
        "cas_relative_path",
        "manifest_relative_path",
        "manifest_sha256",
        "manifest_size_bytes",
        "canonical_members",
    }
    if set(member) != expected_fields:
        raise _KnowledgeContractError("SourceInventoryV1 成员字段不完整")
    for field_name in (
        "space_ref",
        "source_ref",
        "source_version_ref",
        "import_package_ref",
        "source_object_ref",
        "source_lineage_ref",
    ):
        _require_uuidv7(member.get(field_name), field_name=field_name)
    basis_ref, declaration_ref = member.get("rights_basis_ref"), member.get("rights_declaration_ref")
    if (basis_ref is None) != (declaration_ref is None):
        raise _KnowledgeContractError("SourceInventoryV1 权利引用必须同时为空或同时完整")
    if basis_ref is not None:
        _require_uuidv7(basis_ref, field_name="rights_basis_ref")
        _require_uuidv7(declaration_ref, field_name="rights_declaration_ref")
    _require_nonempty_text(member.get("classification_code"), field_name="classification_code")
    source_path = _require_relative_path(
        member.get("source_object_relative_path"),
        field_name="source_object_relative_path",
    )
    _require_sha256_text(member.get("source_object_sha256"), field_name="source_object_sha256")
    _require_nonnegative_safe_integer(member.get("source_object_size_bytes"), field_name="source_object_size_bytes")
    _require_relative_path(member.get("cas_relative_path"), field_name="cas_relative_path")
    _require_relative_path(member.get("manifest_relative_path"), field_name="manifest_relative_path")
    _require_sha256_text(member.get("manifest_sha256"), field_name="manifest_sha256")
    _require_nonnegative_safe_integer(member.get("manifest_size_bytes"), field_name="manifest_size_bytes")
    canonical_members = _require_mapping_sequence(
        member.get("canonical_members"),
        field_name="canonical_members",
    )
    canonical_paths: list[bytes] = []
    for canonical_member in canonical_members:
        if set(canonical_member) != {
            "canonical_relative_path",
            "canonical_sha256",
            "canonical_size_bytes",
        }:
            raise _KnowledgeContractError("canonical_members 字段不完整")
        canonical_path = _require_relative_path(
            canonical_member.get("canonical_relative_path"),
            field_name="canonical_relative_path",
        )
        _require_sha256_text(canonical_member.get("canonical_sha256"), field_name="canonical_sha256")
        _require_nonnegative_safe_integer(
            canonical_member.get("canonical_size_bytes"),
            field_name="canonical_size_bytes",
        )
        canonical_paths.append(canonical_path.encode("utf-8"))
    if canonical_paths != sorted(canonical_paths) or len(canonical_paths) != len(set(canonical_paths)):
        raise _KnowledgeContractError("canonical_members 必须按相对路径唯一排序")
    source_inventory_member_files_v1(member)
    source_object_ref = str(member["source_object_ref"])
    return (source_path.encode("utf-8"), source_object_ref.encode("utf-8"))


def _validate_artifact_inventory(
    document: Mapping[str, object],
    *,
    capture: BackupInventoryCaptureV1,
) -> bytes:
    """核对制品清单字段、捕获身份、成员定位与排序及恢复密钥引用。"""

    expected_fields = {
        "schema_version",
        "backup_set_ref",
        "captured_at",
        "members",
        "recovery_key_refs",
    }
    if not isinstance(document, Mapping) or set(document) != expected_fields:
        raise _KnowledgeContractError("ArtifactInventoryV1 顶层字段不完整")
    if (
        type(document.get("schema_version")) is not int
        or document["schema_version"] != 1
        or document.get("backup_set_ref") != capture.backup_set_ref
        or document.get("captured_at") != _utc_text(capture.captured_at)
    ):
        raise _KnowledgeContractError("ArtifactInventoryV1 与捕获身份不一致")
    members = _require_mapping_sequence(document.get("members"), field_name="ArtifactInventoryV1.members")
    member_keys: list[tuple[bytes, bytes, bytes]] = []
    for member in members:
        if set(member) != {
            "artifact_kind",
            "artifact_id",
            "location_kind",
            "relative_path",
            "durable_ref",
            "sha256",
            "size_bytes",
        }:
            raise _KnowledgeContractError("ArtifactInventoryV1 成员字段不完整")
        _require_nonempty_text(member.get("artifact_kind"), field_name="artifact_kind")
        artifact_id = _require_nonempty_text(member.get("artifact_id"), field_name="artifact_id")
        location_kind = member.get("location_kind")
        if location_kind == "local_file":
            location = _require_relative_path(member.get("relative_path"), field_name="relative_path")
            if member.get("durable_ref") is not None:
                raise _KnowledgeContractError("本地制品不得携带 durable_ref")
        elif location_kind == "durable_artifact_ref":
            location = _require_nonempty_text(member.get("durable_ref"), field_name="durable_ref")
            if member.get("relative_path") is not None:
                raise _KnowledgeContractError("耐久制品不得携带 relative_path")
        else:
            raise _KnowledgeContractError("ArtifactInventoryV1 location_kind 不在冻结集合")
        _require_sha256_text(member.get("sha256"), field_name="artifact sha256")
        _require_nonnegative_safe_integer(member.get("size_bytes"), field_name="artifact size_bytes")
        member_keys.append(
            (
                str(location_kind).encode("utf-8"),
                location.encode("utf-8"),
                artifact_id.encode("utf-8"),
            )
        )
    if member_keys != sorted(member_keys) or len(member_keys) != len(set(member_keys)):
        raise _KnowledgeContractError("ArtifactInventoryV1 成员未按冻结身份唯一排序")
    recovery_refs = document.get("recovery_key_refs")
    if not isinstance(recovery_refs, Sequence) or isinstance(recovery_refs, str | bytes | bytearray):
        raise _KnowledgeContractError("recovery_key_refs 必须是引用数组")
    normalized_refs = [_require_nonempty_text(value, field_name="recovery_key_ref") for value in recovery_refs]
    if len(normalized_refs) != len(set(normalized_refs)):
        raise _KnowledgeContractError("recovery_key_refs 不得重复")
    return _canonical_json_bytes_v1(document)


def _operation_status_detail_fields(command_type: OperationCommandTypeV1) -> frozenset[str]:
    """返回每种操作可从固定业务关系导出的状态详情种类。"""

    if command_type is OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT:
        return frozenset({"import_manifest_digest", "retry_previous_operation_ref", "import_diagnostics"})
    if command_type is OperationCommandTypeV1.BACKUP_CREATE:
        return frozenset({"backup_set"})
    if command_type in {OperationCommandTypeV1.BACKUP_VERIFY, OperationCommandTypeV1.RESTORE_VERIFY}:
        return frozenset({"backup_set", "recovery_check"})
    if command_type is OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD:
        return frozenset({"deletion_obligations", "knowledge_version", "build_attempt", "build_setup_tasks"})
    if command_type is OperationCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE:
        return frozenset({"development_evaluation"})
    if command_type is OperationCommandTypeV1.BUILD_ATTEMPT_CANCEL:
        return frozenset({"deletion_obligations", "knowledge_version", "build_attempt"})
    if command_type is OperationCommandTypeV1.KNOWLEDGE_VERSION_DELETE:
        return frozenset({"deletion_obligations", "knowledge_version"})
    if command_type in {
        OperationCommandTypeV1.MATERIAL_ACCESS_ASSIGN,
        OperationCommandTypeV1.SOURCE_ACCESS_ASSIGN,
        OperationCommandTypeV1.SOURCE_REVOKE,
        OperationCommandTypeV1.SOURCE_RECYCLE,
        OperationCommandTypeV1.SOURCE_RESTORE,
        OperationCommandTypeV1.SOURCE_RIGHTS_EXPIRE_INTERNAL,
        OperationCommandTypeV1.SPACE_CLOSE,
    }:
        return frozenset({"deletion_obligations"})
    return frozenset()


def _normalize_operation_status_detail(status_document: Mapping[str, object]) -> dict[str, object]:
    """严格白名单化数据库状态详情，禁止任意 payload 或内部任务结果穿透。"""

    if not isinstance(status_document, Mapping):
        raise _KnowledgeContractError("status_detail 必须是对象")
    allowed_fields = {
        "import_diagnostics",
        "import_manifest_digest",
        "retry_previous_operation_ref",
        "build_setup_tasks",
        "progress",
        "deletion_obligations",
        "knowledge_version",
        "build_attempt",
        "development_evaluation",
        "backup_set",
        "recovery_check",
    }
    if not set(status_document) <= allowed_fields:
        raise _KnowledgeContractError("status_detail 包含未冻结字段")

    normalized: dict[str, object] = {}
    if "import_diagnostics" in status_document:
        normalized["import_diagnostics"] = [
            detail.to_object() for detail in import_diagnostics_v1(status_document["import_diagnostics"])
        ]
    if "progress" in status_document:
        normalized["progress"] = OperationProgressV1.from_object(
            _require_status_mapping(status_document["progress"], field_name="progress")).to_json_object()
    if "import_manifest_digest" in status_document:
        digest = status_document["import_manifest_digest"]
        _require_sha256_text(digest, field_name="status_detail.import_manifest_digest")
        normalized["import_manifest_digest"] = digest

    if "retry_previous_operation_ref" in status_document:
        previous_ref = status_document["retry_previous_operation_ref"]
        normalized["retry_previous_operation_ref"] = _require_uuidv7(
            previous_ref, field_name="status_detail.retry_previous_operation_ref"
        )

    if "build_setup_tasks" in status_document:
        rows = _require_mapping_sequence(
            status_document["build_setup_tasks"], field_name="status_detail.build_setup_tasks")
        if not 1 <= len(rows) <= KnowledgeVersionBuildProcessingRequestV1.QDRANT_SETUP_TASK_COUNT:
            raise _KnowledgeContractError("build_setup_tasks 数量超出固定前置任务闭集")
        outbox_refs: set[str] = set()
        normalized_rows: list[dict[str, object]] = []
        for row in rows:
            base_fields = {
                "outbox_ref",
                "task_type",
                "state",
                "retry_pending",
                "reconciliation_required",
            }
            if row.get("prepare_collection") is True and row.get("action_code") == "writer_credential_issue":
                base_fields.add("prepare_collection")
            if frozenset(row) not in {frozenset(base_fields), frozenset({*base_fields, "action_code"})}:
                raise _KnowledgeContractError("status_detail.build_setup_tasks[] 字段集合不一致")
            outbox_ref = _require_uuidv7(row["outbox_ref"], field_name="outbox_ref")
            if outbox_ref in outbox_refs:
                raise _KnowledgeContractError("build_setup_tasks 不得重复 outbox_ref")
            outbox_refs.add(outbox_ref)
            task_type = _require_status_enum(row["task_type"], allowed=_OUTBOX_TASK_TYPES, field_name="task_type")
            state = _require_status_enum(row["state"], allowed=_OUTBOX_STATES, field_name="outbox state")
            retry_pending = _require_status_boolean(row["retry_pending"], field_name="retry_pending")
            reconciliation_required = _require_status_boolean(
                row["reconciliation_required"], field_name="reconciliation_required"
            )
            if retry_pending and state != "failed":
                raise _KnowledgeContractError("retry_pending 只允许 failed outbox")
            if reconciliation_required and state not in {"running", "result_unknown"}:
                raise _KnowledgeContractError("reconciliation_required 只允许 running/result_unknown outbox")
            normalized_row: dict[str, object] = {
                "outbox_ref": outbox_ref,
                "task_type": task_type,
                "state": state,
                "retry_pending": retry_pending,
                "reconciliation_required": reconciliation_required,
            }
            if "action_code" in row:
                normalized_row["action_code"] = _require_nonempty_text(
                    row["action_code"],
                    field_name="action_code",
                )
            if "prepare_collection" in row:
                normalized_row["prepare_collection"] = True
            normalized_rows.append(normalized_row)
        normalized["build_setup_tasks"] = normalized_rows

    if "deletion_obligations" in status_document:
        row = _require_status_mapping(status_document["deletion_obligations"], field_name="deletion_obligations")
        _require_exact_status_fields(
            row,
            {"total_count", "succeeded_count", "completed_late_count", "earliest_due_at", "still_blocking"},
            field_name="deletion_obligations",
        )
        total_count = _require_nonnegative_safe_integer(row["total_count"], field_name="deletion total_count")
        succeeded_count = _require_nonnegative_safe_integer(
            row["succeeded_count"], field_name="deletion succeeded_count"
        )
        completed_late_count = _require_nonnegative_safe_integer(
            row["completed_late_count"], field_name="deletion completed_late_count"
        )
        still_blocking = _require_status_boolean(row["still_blocking"], field_name="deletion still_blocking")
        if total_count == 0 or succeeded_count > total_count or completed_late_count > succeeded_count:
            raise _KnowledgeContractError("删除义务计数关系无效")
        if still_blocking != (succeeded_count < total_count):
            raise _KnowledgeContractError("删除义务的 pending 拒绝标记与计数不一致")
        normalized["deletion_obligations"] = {
            "total_count": total_count,
            "succeeded_count": succeeded_count,
            "completed_late_count": completed_late_count,
            "earliest_due_at": _normalize_status_utc_text(
                row["earliest_due_at"], field_name="deletion earliest_due_at"
            ),
            "still_blocking": still_blocking,
        }

    if "knowledge_version" in status_document:
        row = _require_status_mapping(status_document["knowledge_version"], field_name="knowledge_version")
        _require_exact_status_fields(
            row,
            {
                "knowledge_version_ref",
                "source_snapshot_ref",
                "build_input_digest",
                "built_access_revision",
                "state",
                "state_revision",
            },
            field_name="knowledge_version",
        )
        normalized["knowledge_version"] = {
            "knowledge_version_ref": _require_uuidv7(row["knowledge_version_ref"], field_name="knowledge_version_ref"),
            "source_snapshot_ref": _require_sha256_text(row["source_snapshot_ref"], field_name="source_snapshot_ref"),
            "build_input_digest": _require_sha256_text(row["build_input_digest"], field_name="build_input_digest"),
            "built_access_revision": _require_uint64_text(
                row["built_access_revision"], field_name="built_access_revision"
            ),
            "state": _require_status_enum(
                row["state"], allowed=_KNOWLEDGE_VERSION_STATES, field_name="knowledge version state"
            ),
            "state_revision": _require_uint64_text(
                row["state_revision"], field_name="knowledge version state_revision"
            ),
        }

    if "build_attempt" in status_document:
        row = _require_status_mapping(status_document["build_attempt"], field_name="build_attempt")
        _require_exact_status_fields(
            {key: value for key, value in row.items() if key not in {"reuse_base", "reuse_summary"}},
            {
                "attempt_ref",
                "knowledge_version_ref",
                "collection_ref",
                "writer_credential_ref",
                "credential_expires_at",
                "state",
            },
            field_name="build_attempt",
        )
        attempt_detail: dict[str, object] = {
            "attempt_ref": _require_uuidv7(row["attempt_ref"], field_name="attempt_ref"),
            "knowledge_version_ref": _require_uuidv7(row["knowledge_version_ref"], field_name="knowledge_version_ref"),
            "collection_ref": _require_nonempty_text(row["collection_ref"], field_name="collection_ref"),
            "writer_credential_ref": _require_uuidv7(
                row["writer_credential_ref"],
                field_name="writer_credential_ref",
            ),
            "credential_expires_at": _normalize_status_utc_text(
                row["credential_expires_at"],
                field_name="credential_expires_at",
            ),
            "state": _require_status_enum(
                row["state"], allowed=_BUILD_ATTEMPT_STATES, field_name="build attempt state"
            ),
        }
        if "reuse_base" in row:
            attempt_detail["reuse_base"] = BuildReuseBaseV1.from_object(
                _require_status_mapping(row["reuse_base"], field_name="reuse_base")
            ).to_json_object()
        if "reuse_summary" in row:
            attempt_detail["reuse_summary"] = BuildReuseSummaryV1.from_object(
                _require_status_mapping(row["reuse_summary"], field_name="reuse_summary")
            ).to_json_object()
        normalized["build_attempt"] = attempt_detail

    if "development_evaluation" in status_document:
        row = _require_status_mapping(status_document["development_evaluation"], field_name="development_evaluation")
        _require_exact_status_fields(row, {"run_ref", "result_kind", "decision"}, field_name="development_evaluation")
        normalized["development_evaluation"] = {
            "run_ref": _require_uuidv7(row["run_ref"], field_name="development_evaluation.run_ref"),
            "result_kind": _require_status_enum(
                row["result_kind"], allowed=frozenset({"completed", "failed_infrastructure", "canceled"}),
                field_name="development_evaluation.result_kind",
            ),
            "decision": _require_status_enum(
                row["decision"], allowed=frozenset({"accept", "reject"}),
                field_name="development_evaluation.decision",
            ),
        }

    if "backup_set" in status_document:
        row = _require_status_mapping(status_document["backup_set"], field_name="backup_set")
        _require_exact_status_fields(row, {"backup_set_ref", "state"}, field_name="backup_set")
        normalized["backup_set"] = {
            "backup_set_ref": _require_uuidv7(row["backup_set_ref"], field_name="backup_set_ref"),
            "state": _require_status_enum(row["state"], allowed=_BACKUP_SET_STATES, field_name="backup set state"),
        }

    if "recovery_check" in status_document:
        row = _require_status_mapping(status_document["recovery_check"], field_name="recovery_check")
        _require_exact_status_fields(
            row,
            {"recovery_check_ref", "state", "required_data_complete"},
            field_name="recovery_check",
        )
        state = _require_status_enum(row["state"], allowed=_RECOVERY_CHECK_STATES, field_name="recovery check state")
        required_data_complete = _require_status_boolean(
            row["required_data_complete"], field_name="required_data_complete"
        )
        if required_data_complete != (state == "verified"):
            raise _KnowledgeContractError("恢复状态与 required_data_complete 不一致")
        normalized["recovery_check"] = {
            "recovery_check_ref": _require_uuidv7(row["recovery_check_ref"], field_name="recovery_check_ref"),
            "state": state,
            "required_data_complete": required_data_complete,
        }
    return normalized


def _require_status_mapping(value: object, *, field_name: str) -> Mapping[str, object]:
    """读取状态详情中的单个对象并拒绝非文本键。"""

    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise _KnowledgeContractError(f"{field_name} 必须为对象")
    return value


def _require_exact_status_fields(value: Mapping[str, object], expected: set[str], *, field_name: str) -> None:
    """拒绝安全进度子对象缺字段或夹带字段。"""

    if set(value) != expected:
        raise _KnowledgeContractError(f"{field_name} 字段集合不一致")


def _require_status_enum(value: object, *, allowed: frozenset[str], field_name: str) -> str:
    """验证状态详情中的文本枚举。"""

    if not isinstance(value, str) or value not in allowed:
        raise _KnowledgeContractError(f"{field_name} 不在冻结集合")
    return value


def _require_status_boolean(value: object, *, field_name: str) -> bool:
    """拒绝 0/1 等非 bool 值冒充 PostgreSQL boolean。"""

    if type(value) is not bool:
        raise _KnowledgeContractError(f"{field_name} 必须为 boolean")
    return value


def _normalize_status_utc_text(value: object, *, field_name: str) -> str:
    """把 JSONB 中的数据库时间规范为 UTC 微秒文本。"""

    if not isinstance(value, str):
        raise _KnowledgeContractError(f"{field_name} 必须为 UTC 文本")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise _KnowledgeContractError(f"{field_name} 格式无效") from None
    _require_utc_datetime(parsed, field_name=field_name)
    return _utc_text(parsed)


def _require_mapping_sequence(value: object, *, field_name: str) -> tuple[Mapping[str, object], ...]:
    """读取只由 JSON 对象组成的数组，拒绝字符串和任意对象。"""

    if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray):
        raise _KnowledgeContractError(f"{field_name} 必须是对象数组")
    result: list[Mapping[str, object]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise _KnowledgeContractError(f"{field_name} 必须是对象数组")
        result.append(item)
    return tuple(result)


def _require_uint64_text(value: object, *, field_name: str) -> str:
    """验证备份 JSON 中 uint64 使用无前导零十进制字符串。"""

    if not isinstance(value, str) or re.fullmatch(r"[1-9][0-9]*", value) is None:
        raise _KnowledgeContractError(f"{field_name} 必须为规范 uint64 字符串")
    parsed = int(value)
    if parsed > _MAX_UINT64:
        raise _KnowledgeContractError(f"{field_name} 超出 uint64")
    return value


def _require_nonnegative_safe_integer(value: object, *, field_name: str) -> int:
    """验证 RFC 8785 可精确表示的非负字节计数。"""

    if type(value) is not int or not 0 <= value <= (1 << 53) - 1:
        raise _KnowledgeContractError(f"{field_name} 必须为非负安全整数")
    return value


def _require_relative_path(value: object, *, field_name: str) -> str:
    """验证清单位置是无反斜杠、无逃逸段的规范相对 POSIX 路径。"""

    text = _require_nonempty_text(value, field_name=field_name)
    if text.startswith("/") or "\\" in text or any(part in {"", ".", ".."} for part in text.split("/")):
        raise _KnowledgeContractError(f"{field_name} 必须为规范相对 POSIX 路径")
    return text


def _utc_text(value: datetime) -> str:
    """把数据库 UTC 时间稳定转换为带 Z 的微秒精度文本。"""

    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _require_utc_datetime(value: object, *, field_name: str) -> datetime:
    """验证数据库时间转换为带 UTC 偏移的 aware datetime。"""

    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise _KnowledgeContractError(f"{field_name} 必须为 UTC aware datetime")
    return value
