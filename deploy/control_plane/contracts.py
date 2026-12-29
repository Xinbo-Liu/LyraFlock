"""部署控制面的稳定数据合同、状态枚举、诊断与命令协议。"""

from __future__ import annotations

import dataclasses
import ipaddress
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum, StrEnum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_SAFE_REFERENCE_PATTERN_TEXT,
)
from agent_contracts.deployment.container import DEPLOYMENT_IMAGE_SPECS
from agent_contracts.deployment.layout import (
    DeploymentCandidateLayout,
    DeploymentLayout,
    DeploymentReleaseLayout,
)
from agent_contracts.deployment.package import parse_package_image
from agent_contracts.observability.http import DEPLOYMENT_LOG_EVENT_SCHEMA

if TYPE_CHECKING:
    from agent_contracts.runtime_topology import (
        RuntimeTopologyContract,
        RuntimeTopologyProjection,
    )
    from deploy.edge_public_identity import (
        EdgePublicIdentityMaterial,
    )
    from scripts.operations.edge_security.runtime import (
        EdgeRuntimePolicyDocument,
    )

DEPLOYMENT_CONFIRMATION_ENVIRONMENT: Final[str] = "DEPLOY_CONFIRMATION"
CANDIDATE_CONFIRMATION_PREFIX: Final[str] = "APPLY_CANDIDATE_"
CANDIDATE_ABORT_CONFIRMATION_PREFIX: Final[str] = "ABORT_CANDIDATE_"
PROMOTION_READINESS_SCHEMA: Final[str] = "lyraflockDeploymentPromotionReadiness/v3"
PROMOTION_CONFIRMATION_PREFIX: Final[str] = "PROMOTE_"
PLAN_SCHEMA: Final[str] = "lyraflockDeploymentPlan/v6"
PACKAGE_PLAN_SCHEMA: Final[str] = "lyraflockDeploymentPlan/v7"
SUPPORTED_PLAN_SCHEMAS: Final[frozenset[str]] = frozenset({PLAN_SCHEMA, PACKAGE_PLAN_SCHEMA})
RUN_SCHEMA: Final[str] = "lyraflockDeploymentRun/v4"
PREPARATION_SCHEMA: Final[str] = "lyraflockDeploymentPreparation/v1"
NODE_SERVICES_SCHEMA = "lyraflockNodeServices/v1"
DIAGNOSTICS_SCHEMA: Final[str] = "lyraflockDeploymentDiagnostics/v1"
STATUS_SCHEMA: Final[str] = "lyraflockDeploymentStatus/v4"
QUICK_STATUS_SCHEMA: Final[str] = "lyraflockDeploymentQuickStatus/v2"
ENTRY_SCHEMA: Final[str] = "lyraflockDeploymentEntry/v1"
HISTORY_SCHEMA: Final[str] = "lyraflockDeploymentHistory/v1"
DOCTOR_SCHEMA: Final[str] = "lyraflockDeploymentDoctor/v1"
LOG_EVENT_SCHEMA: Final[str] = DEPLOYMENT_LOG_EVENT_SCHEMA
WORKBENCH_LOG_EVENT_SCHEMA: Final[str] = "lyraflockWorkbenchJournalEvent/v1"
SUPPORT_BUNDLE_SCHEMA: Final[str] = "lyraflockSupportBundle/v3"
DEPLOYMENT_EXPORT_SCHEMA: Final[str] = "lyraflockDeploymentExport/v1"
DEPLOYMENT_EXPORT_RECEIPT_SCHEMA: Final[str] = "lyraflockDeploymentExportReceipt/v1"
STORAGE_SCHEMA_STATUS_SCHEMA: Final[str] = "lyraflockDeploymentStorageSchemaStatus/v3"
ROTATION_STATUS_SCHEMA: Final[str] = "lyraflockDeploymentRotationStatus/v1"
DEFAULT_LOG_TAIL: Final[int] = 200
DEFAULT_HISTORY_LIMIT: Final[int] = 20


_SAFE_REF_PATTERN: Final[re.Pattern[str]] = re.compile(DEPLOYMENT_SAFE_REFERENCE_PATTERN_TEXT)


@dataclass(frozen=True, slots=True)
class _PlanOperationsContract:
    """正式发布从当前 plan 冻结的安装观察参数。"""

    observation_duration_seconds: int
    observation_checkpoint_seconds: tuple[int, ...]


class DeploymentRunStatus(StrEnum):
    """当前部署 journal 的完整状态闭集及合法命令入口关系。"""

    RUNNING = "running"
    FAILED = "failed"
    FAILED_CANDIDATE_CLEANED = "failed_candidate_cleaned"
    CANCELLED_CANDIDATE_CLEANED = "cancelled_candidate_cleaned"
    CANDIDATE_CLEANUP_FAILED = "candidate_cleanup_failed"
    CANDIDATE_PASSED = "candidate_passed"
    PROMOTING = "promoting"
    COMMITTED_NEEDS_ATTENTION = "committed_needs_attention"
    ROLLBACK_FAILED_AFTER_FAILED_PROMOTE = "rollback_failed_after_failed_promote"
    ROLLBACK_FAILED_AFTER_INTERRUPTED_PROMOTE = "rollback_failed_after_interrupted_promote"
    PROMOTED = "promoted"

    @property
    def requires_complete_candidate(self) -> bool:
        """候选通过及正式发布、安装清理状态要求完整候选阶段和镜像登记。"""

        return self not in {
            self.RUNNING,
            self.FAILED,
            self.FAILED_CANDIDATE_CLEANED,
            self.CANCELLED_CANDIDATE_CLEANED,
            self.CANDIDATE_CLEANUP_FAILED,
        }

    @property
    def allows_candidate_revalidation(self) -> bool:
        """返回该状态是否允许重新执行隔离候选验收（bool）。"""

        return self in {
            self.RUNNING,
            self.FAILED,
            self.FAILED_CANDIDATE_CLEANED,
            self.CANDIDATE_CLEANUP_FAILED,
            self.CANDIDATE_PASSED,
        }

    @property
    def allows_promotion(self) -> bool:
        """返回无需安装类型前提即可进入正式发布的状态资格（bool）。"""

        return self in {
            self.CANDIDATE_PASSED,
            self.PROMOTING,
            self.COMMITTED_NEEDS_ATTENTION,
        }

    def allows_install_inverse_recovery(self, *, deployment_kind: object, install_commit_point: object) -> bool:
        """只允许未越过提交点的首装从发布入口补完失败的原 inverse。"""

        return (
            deployment_kind == "install"
            and install_commit_point is None
            and self in {
                self.ROLLBACK_FAILED_AFTER_FAILED_PROMOTE,
                self.ROLLBACK_FAILED_AFTER_INTERRUPTED_PROMOTE,
            }
        )


class OperationalWarningSource(StrEnum):
    """活动发布运维告警的事实来源。"""

    RUN_JOURNAL = "run_journal"
    STATUS_DERIVED = "status_derived"


class OperationalWarningCode(StrEnum):
    """持久发布记录与现场查询共用的稳定运维告警闭集。"""

    PROMOTION_JOURNAL_DURABILITY_LOST = "PROMOTION_JOURNAL_DURABILITY_LOST"
    FAILURE_EVIDENCE_PERSIST_RETRY_REQUIRED = "FAILURE_EVIDENCE_PERSIST_RETRY_REQUIRED"
    INSTALL_COMMITTED_NEEDS_ATTENTION = "INSTALL_COMMITTED_NEEDS_ATTENTION"
    OBSERVATION_ORDINARY_ERRORS_PRESENT = "OBSERVATION_ORDINARY_ERRORS_PRESENT"
    ACTIVE_DEPLOYMENT_GOVERNANCE_UNAVAILABLE = "ACTIVE_DEPLOYMENT_GOVERNANCE_UNAVAILABLE"

    @property
    def source(self) -> OperationalWarningSource:
        """返回该告警由发布记录持久化还是由当前状态查询派生。

        返回:
            OperationalWarningSource: journal 可持久化来源或只允许现场查询派生的来源。
        """

        if self in {
            type(self).ACTIVE_DEPLOYMENT_GOVERNANCE_UNAVAILABLE,
        }:
            return OperationalWarningSource.STATUS_DERIVED
        return OperationalWarningSource.RUN_JOURNAL

    @property
    def operator_summary(self) -> str:
        """返回不把告警误述为服务故障的中文影响说明。

        返回:
            str: 当前告警对发布、证据或后台清理的稳定影响。
        """

        warning_type = type(self)
        return {
            warning_type.PROMOTION_JOURNAL_DURABILITY_LOST: "安装清理动作已执行，但最终 journal 状态未能可靠落盘",
            warning_type.FAILURE_EVIDENCE_PERSIST_RETRY_REQUIRED: "失败阶段证据曾写入失败，后续 journal 需要复核",
            warning_type.INSTALL_COMMITTED_NEEDS_ATTENTION: "首次安装已越过提交点，服务状态需人工确认后再处置",
            warning_type.OBSERVATION_ORDINARY_ERRORS_PRESENT: "观察窗口发现普通错误日志，请检查当前运行状态",
            warning_type.ACTIVE_DEPLOYMENT_GOVERNANCE_UNAVAILABLE: "活动发布存在，但 plan/run 治理证据无法完整读取",
        }[self]

    @property
    def operator_action(self) -> str:
        """返回不会扩大清理权限的安全处置入口。

        返回:
            str: 操作者可从当前登记事实继续核对的命令或动作。
        """

        warning_type = type(self)
        return {
            warning_type.PROMOTION_JOURNAL_DURABILITY_LOST: (
                "保持当前服务，使用 lyfk history 定位 run journal，修复控制目录后按同一 plan 恢复"
            ),
            warning_type.FAILURE_EVIDENCE_PERSIST_RETRY_REQUIRED: (
                "使用 lyfk history 定位 run journal，保留日志并核对失败阶段证据"
            ),
            warning_type.INSTALL_COMMITTED_NEEDS_ATTENTION: (
                "先运行 lyfk status 和 lyfk doctor，不要按首次安装前状态直接清理"
            ),
            warning_type.OBSERVATION_ORDINARY_ERRORS_PRESENT: (
                "按需运行 lyfk logs all，并用真实 Trace 继续查询证据"
            ),
            warning_type.ACTIVE_DEPLOYMENT_GOVERNANCE_UNAVAILABLE: (
                "使用当前显示的 Profile 路径和 lyfk history 核对活动登记"
            ),
        }[self]


def decode_journal_operational_warnings(value: object) -> tuple[OperationalWarningCode, ...]:
    """严格解码 run journal 告警，不以字符串形状代替语义闭集。

    参数:
        value（object）表示 journal 中尚未信任的告警字段；字段缺失时允许传入空值。

    返回:
        tuple[OperationalWarningCode, ...]: 保持登记顺序且已排除重复、未知和现场派生值的告警。

    异常:
        ValueError: 字段不是列表，或成员不属于可持久化告警闭集时抛出。
    """

    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError("run journal operational_warnings 不是列表")
    warnings: list[OperationalWarningCode] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError("run journal operational_warnings 包含非字符串")
        warning = OperationalWarningCode(item)
        if warning.source is not OperationalWarningSource.RUN_JOURNAL:
            raise ValueError("run journal 包含仅允许由现场查询派生的告警")
        if warning in warnings:
            raise ValueError("run journal operational_warnings 包含重复告警")
        warnings.append(warning)
    return tuple(warnings)


def validate_persisted_operational_warning_fields(
    value: Mapping[str, object],
) -> tuple[OperationalWarningCode, ...]:
    """验证当前安装事务的告警均属于登记的操作告警集。"""

    return decode_journal_operational_warnings(value.get("operational_warnings"))


class _StableContainerStatus(StrEnum):
    """定义可进入发布证据的稳定 Docker 容器生命周期状态。"""

    CREATED = "created"
    EXITED = "exited"
    RUNNING = "running"

    @property
    def is_running(self) -> bool:
        """返回该稳定状态是否表示容器正在运行。

        返回:
            bool: 状态为 ``running`` 时为真；``created`` 或 ``exited`` 时为假。
        """

        return self is _StableContainerStatus.RUNNING


@dataclass(frozen=True)
class Diagnostic:
    """一个不包含配置值的稳定部署诊断。"""

    code: str
    key: str
    reason: str
    remediation: str

    def as_dict(self) -> dict[str, str]:
        """把稳定诊断投影为可序列化字段。

        返回:
            dict[str, str]: 包含错误码、键、原因和修复建议的独立字典。
        """

        return dataclasses.asdict(self)


class DeploymentControlError(RuntimeError):
    """携带可聚合脱敏诊断的部署失败。"""

    def __init__(
        self,
        *diagnostics: Diagnostic,
        human_locations: Sequence[str] = (),
    ) -> None:
        """保存稳定失败原因及只供 Human Presenter 使用的真实定位位置。

        参数:
            diagnostics（Diagnostic）表示同次控制操作可独立发现的稳定诊断；为空时生成通用诊断。
            human_locations（Sequence[str]）表示与本机失败直接相关的路径或已确认的完整容器身份；
                这些定位信息不得进入机器诊断文档。
        """

        if not diagnostics:
            diagnostics = (
                Diagnostic(
                    "DEPLOYMENT_CONTROL_FAILED",
                    "deployment",
                    "部署控制面失败",
                    "检查同次命令的固定错误码并修复后重新生成 plan",
                ),
            )
        self.diagnostics = tuple(diagnostics)
        self.human_locations = tuple(dict.fromkeys(human_locations))
        super().__init__(self.diagnostics[0].reason)


def plan_package_input(plan: Mapping[str, Any]) -> Mapping[str, str] | None:
    """区分源码 v6 与预制包 v7，禁止把包身份或镜像静默解释成源码构建。"""

    build = plan.get("build")
    package = plan.get("package")
    valid = isinstance(build, dict)
    if plan.get("schema") == PLAN_SCHEMA:
        if package is None and (not isinstance(build, dict) or "prebuilt" not in build):
            return None
        valid = False
    images = build.get("prebuilt") if isinstance(build, dict) else None
    valid = bool(
        valid and plan.get("schema") == PACKAGE_PLAN_SCHEMA and isinstance(build, dict) and "builder" not in build
        and isinstance(package, dict) and set(package) == {"description_sha256", "payload_digest", "snapshot_digest"}
        and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in package.values())
        and isinstance(images, dict) and set(images) == {spec.role for spec in DEPLOYMENT_IMAGE_SPECS}
    )
    if valid and isinstance(images, dict):
        for image in images.values():
            try:
                parse_package_image(image)
            except ValueError:
                valid = False
                break
    if not valid or not isinstance(package, dict):
        raise DeploymentControlError(Diagnostic(
            "PLAN_PACKAGE_INPUT_INVALID", "plan input", "计划版本与源码或预制包输入身份不闭合",
            "使用未修改的登记计划，不把未知包格式解释为源码构建",
        ))
    return package


def plan_snapshot_digest(plan: Mapping[str, Any]) -> str:
    """返回 release 实际复制成员的摘要；包计划的原始 Git 树保持独立身份。"""

    package = plan_package_input(plan)
    return package["snapshot_digest"] if package is not None else str(plan["source"]["tree_digest"])


@dataclass(frozen=True)
class CompletedCommand:
    """一个不经 shell 执行且输出容量受限的命令结果。

    完整未截断的输出已经通过严格 UTF-8 解码；非零退出且 ``check=False`` 时，截断后的失败尾部可能
    在字符边界使用替换解码，只能结合截断标志形成失败证据，不能作为结构化成功结果消费。
    """

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    stdout_truncated: bool = False
    stderr_truncated: bool = False


@dataclass(frozen=True, slots=True)
class CommandExecutionPolicy:
    """为单条外部命令声明独立于命令类别的执行预算。"""

    hard_timeout_seconds: int
    inactivity_timeout_seconds: int | None = None
    heartbeat_interval_seconds: int | None = None
    progress_label: str | None = None

    def __post_init__(self) -> None:
        """拒绝无界时间、无标签心跳和可能泄露上下文的进度身份。"""

        positive_values = (
            self.hard_timeout_seconds,
            self.inactivity_timeout_seconds,
            self.heartbeat_interval_seconds,
        )
        if any(value is not None and (type(value) is not int or value <= 0) for value in positive_values):
            raise ValueError("命令执行预算必须为正整数")
        if (self.heartbeat_interval_seconds is None) != (self.progress_label is None):
            raise ValueError("命令进度标签与心跳间隔必须同时提供")
        if self.progress_label is not None and _SAFE_REF_PATTERN.fullmatch(self.progress_label) is None:
            raise ValueError("命令进度标签不符合安全引用合同")


@dataclass(frozen=True, slots=True)
class CommandProgress:
    """向人工入口投影不包含命令内容的长任务存活信息。"""

    operation: str
    elapsed_seconds: int
    idle_seconds: int


class CommandRunner(Protocol):
    """外部命令无 shell 执行边界的结构化协议。"""

    @property
    def control_environment(self) -> Mapping[str, str]:
        """返回策略登记且不继承调用者变量的宿主命令环境。"""

        ...

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        execution_policy: CommandExecutionPolicy | None = None,
    ) -> CompletedCommand:
        """执行一条已拆分命令并返回受控结果。

        参数:
            args（Sequence[str]）表示不含 shell 拼接的独立命令参数。
            cwd（Path | None）表示可选工作目录。
            env（Mapping[str, str] | None）表示仅供当前 Python 原语使用的可选完整隔离环境。
            check（bool）表示非零退出码是否应转换为控制错误。
            execution_policy（CommandExecutionPolicy | None）表示该调用覆盖默认预算的可选执行合同。

        返回:
            CompletedCommand: 命令参数、退出码及受控文本输出；完整未截断结果保证为严格 UTF-8。
        """

        ...


@dataclass(frozen=True)
class ProfileContract:
    """由 env.template 与部署契约共同形成的稀疏 Profile 投影。"""

    template_values: Mapping[str, str]
    settings_operator_defaults: Mapping[str, str]
    profile_names: frozenset[str]
    derived_names: frozenset[str]
    secret_host_names: frozenset[str]
    tls_host_names: frozenset[str]

    @property
    def allowed_profile_names(self) -> frozenset[str]:
        """返回 Profile 允许人工维护的完整键闭集（frozenset[str]）。"""

        return self.profile_names | self.settings_operator_names

    @property
    def settings_operator_names(self) -> frozenset[str]:
        """返回 Settings 投影中全部操作者环境键（frozenset[str]）。"""

        return frozenset(self.settings_operator_defaults)


@dataclass(frozen=True)
class DeploymentPlanContext:
    """规范 plan 及执行阶段所需、但不得写入 plan/run 的内存值。"""

    plan: Mapping[str, Any]
    profile: Mapping[str, str]
    profile_path: Path
    source_root: Path
    tracked_files: tuple[str, ...]
    deployment_layout: DeploymentLayout
    release_layout: DeploymentReleaseLayout
    candidate_layout: DeploymentCandidateLayout
    candidate_topology: RuntimeTopologyProjection
    candidate_environment: Mapping[str, str]
    production_environment: Mapping[str, str] | None
    edge_public_identity_ipv4s: tuple[str, ...]
    runtime_policy: EdgeRuntimePolicyDocument
    topology: RuntimeTopologyContract
    knowledge_query_binding: Mapping[str, Any] | None = None
    instance_binding: Mapping[str, Any] | None = None

    @property
    def release_root(self) -> Path:
        """返回当前 plan 的源码快照与受控运行材料根（Path）。"""

        return self.release_layout.root

    @property
    def candidate_root(self) -> Path:
        """返回当前 plan 的隔离候选根（Path）。"""

        return self.candidate_layout.root

    @property
    def candidate_instance_root(self) -> Path:
        """返回当前 plan 的隔离候选实例根（Path）。"""

        return self.candidate_layout.instance_root


@dataclass(frozen=True)
class NetworkOccupation:
    """一条 Docker 网络或宿主路由占用证据。"""

    network: ipaddress.IPv4Network
    source: str
    compose_project: str | None = None
    instance_id: str | None = None


@dataclass(frozen=True)
class RegisteredCandidateNetwork:
    """一个由部署索引和原 plan 共同认证的候选网络绑定。"""

    slot: int
    compose_project: str


class _InstallStorageRecoveryPhase(StrEnum):
    """定义首装正式存储在 owner intent 之后允许恢复的阶段闭集。"""

    ABSENT = "absent"
    CONTROL_ONLY = "control_only"
    PREPARING = "preparing"
    PREPARED = "prepared"
    ACTIVE = "active"


class DeploymentResumeVerificationDomain(Enum):
    """候选或正式续跑中由最新阶段统一代表的运行状态域。"""

    CANDIDATE_RUNTIME = auto()
    PRODUCTION_RUNTIME = auto()


class CandidatePhaseLifetime(Enum):
    """声明候选阶段在正式发布回退后的证据生命周期。"""

    PLAN_INVARIANT = auto()
    PLAN_IMAGE = auto()
    VALIDATION_ATTEMPT = auto()


@dataclass(frozen=True)
class DeploymentPhaseSpec[PhaseExecutorT]:
    """部署状态机的单一阶段登记。"""

    name: str
    action: Callable[[PhaseExecutorT], None]
    rollback: Callable[[PhaseExecutorT], None] | None = None
    resume_verifier: (
        Callable[
            [PhaseExecutorT, DeploymentPhaseSpec[PhaseExecutorT], Mapping[str, Any]],
            None,
        ]
        | None
    ) = None
    resume_verification_domain: DeploymentResumeVerificationDomain | None = None
    resource_role: str | None = None
    destroys_candidate_runtime: bool = False
    # 该阶段完成后，正向续跑只接受正式环境摘要。
    binds_production_environment: bool = False
    timeout_seconds: int | None = None
    predecessor: str | None = None
    candidate_lifetime: CandidatePhaseLifetime | None = None


@dataclass(frozen=True, slots=True)
class _InstallPlanHistoryEntry:
    """一个由索引身份和 安装进度闭合的历史条目。"""

    plan_id: str
    release_id: str
    candidate_ref: str
    run_schema: str
    status: str
    run_state_digest: str

    def as_dict(self) -> dict[str, object]:
        """返回参与历史摘要的规范机器投影。

        返回:
            dict[str, object]: 仅含登记身份、状态和 run 摘要的独立字典。
        """

        return {
            "plan_id": self.plan_id,
            "release_id": self.release_id,
            "candidate_ref": self.candidate_ref,
            "run_schema": self.run_schema,
            "status": self.status,
            "run_state_digest": self.run_state_digest,
        }

@dataclass(frozen=True, slots=True)
class _InstallPlanHistorySnapshot:
    """一次原子读取语义下的规范安装记录及内容摘要。"""

    layout_root: Path
    entries: tuple[_InstallPlanHistoryEntry, ...]
    digest: str


@dataclass(frozen=True, slots=True)
class _PromotionTargetPreparation:
    """保存已通过登记候选与目标 release 安全复核的内存证据。"""

    verified_image_ids: Mapping[str, str]
    release_root: Path
    policy: EdgeRuntimePolicyDocument
    topology: RuntimeTopologyContract
    contract: ProfileContract
    profile: Mapping[str, str]
    edge_public_identity: EdgePublicIdentityMaterial
    instance_root: Path
    active_binding: tuple[str, str] | None
    pointer_release: Path | None
