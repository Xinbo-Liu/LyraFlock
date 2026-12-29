"""声明 root 本机启动器唯一允许触达的宿主能力。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Never, Protocol, Self

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH,
    KNOWLEDGE_KBCTL_CONTAINER_USER_V1,
)
from knowledge_base.domain.execution.local_launcher import (
    LAUNCHER_SERVICE_ENDPOINTS_TARGET_V1,
    LauncherContextV1,
    LocalCommandFamilyV1,
    LocalCommandPlanV1,
    OneShotBrokerRequestV1,
    OneShotDispatchModeV1,
    OneShotProducerTaskTypeV1,
    OneShotRuntimeObservationV1,
    OneShotTaskInputV1,
    VerifiedRuntimeBindingRecordV1,
)

if TYPE_CHECKING:
    from knowledge_base.domain.build.build_broker import ImportBuildWorkerInputV1
    from knowledge_base.domain.execution.execution_output import AttachedControlOutputV1
    from knowledge_base.domain.execution.task_diagnostic import TaskDiagnosticRequestV1
    from knowledge_base.domain.foundation.content import TokenizerRuntimeBindingV1
    from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
    from knowledge_base.domain.governance.cas_reclaim import CasProducerIdentityV1, CasReclaimTerminalInspectionV1
    from knowledge_base.domain.governance.control import DatabaseMigrationBindingV1, InternalDueTaskSetV1
    from knowledge_base.domain.governance.deletion import BuildRetirementObservationV1
    from knowledge_base.domain.governance.deletion_claim import DeletionClaimInspectionV1
    from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
    from knowledge_base.domain.governance.outbox import (
        OutboxTaskCompletionV1,
        OutboxTaskTypeV1,
        OutboxTaskV1,
    )
    from knowledge_base.domain.import_processing.document_processing_runtime import DocumentProcessingArtifactIdentityV1
    from knowledge_base.ports.task_observation import AuthoritativeObservationBrokerPortV1

ONE_SHOT_SERVER_LABEL_FIELDS_V1: Final[frozenset[str]] = frozenset(
    {
        "attempt_count",
        "candidate_lock_digest",
        "database_claimed_at",
        "host_boot_id",
        "input_digest",
        "launcher_invocation_ref",
        "operation_ref",
        "outbox_ref",
        "producer_artifact_digest",
        "producer_profile_digest",
        "preclaim_boottime_ns",
        "profile_deadline_boottime_ns",
        "task_code",
        "task_result_profile_id",
        "version_manifest_digest",
    }
)
DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1: Final[frozenset[str]] = frozenset(
    {
        "candidate_lock_digest",
        "host_boot_id",
        "input_digest",
        "launcher_invocation_ref",
        "operation_ref",
        "operation_deadline_boottime_ns",
        "producer_artifact_digest",
        "producer_profile_digest",
        "preclaim_boottime_ns",
        "profile_deadline_boottime_ns",
        "task_code",
        "version_manifest_digest",
    }
)


@dataclass(frozen=True, slots=True)
class HostCallerFactsV1:
    """记录当前 maintenance launcher 从内核与 systemd 重新读取的十二个调用身份字段。

    该对象只描述物理 ``root:root`` 的 systemd invocation，不包含 sudo 操作者
    调用，也不把逻辑 maintenance 账户身份伪装成宿主进程 UID。字段集合与冻结的
    ``HostCallerFactsV1`` 机器合同一一对应。
    """

    systemd_unit_name: str
    systemd_cgroup_path: str
    service_manager_parent_uid: int
    service_manager_provenance: str
    physical_uid: int
    physical_gid: int
    effective_process_supplementary_gids: tuple[int, ...]
    no_new_privileges: bool
    systemd_environment_property: str
    unit_environment_assignments: tuple[str, ...]
    outer_kbctl_environment: tuple[str, ...]
    launcher_argv: tuple[str, ...]


class LocalCallerSourceV1(StrEnum):
    """记录调用由哪一种部署身份认证。"""

    SUDO_OPERATOR = "sudo_operator"
    SYSTEMD_MAINTENANCE = "systemd_maintenance"
    DIRECT_ROOT = "direct_root"
    OCI_OPERATIONS = "oci_operations"


@dataclass(frozen=True, slots=True)
class AuthenticatedLocalCallerV1:
    """sealed handoff 被一次消费后交给应用层的最小调用者身份。"""

    source_code: LocalCallerSourceV1
    caller_uid: int
    caller_gid: int
    identity_code: str
    facts_digest: str


@dataclass(frozen=True, slots=True)
class LauncherWorkspaceV1:
    """本次 invocation 独占的三个 tmpfs 目录和只读单文件。"""

    invocation_ref: str
    request_file: Path | None
    context_file: Path
    baseline_file: Path
    secret_file: Path
    secret_target: PurePosixPath
    build_tokenizer_binding: TokenizerRuntimeBindingV1 | None = None

    @property
    def service_endpoints_file(self) -> Path:
        """派生同一 context 目录内唯一端点文件，不增加调用方可选路径。

        返回:
            Path: 与本次 launcher 上下文并列的固定运行绑定文件。
        """
        return self.context_file.with_name(LAUNCHER_SERVICE_ENDPOINTS_TARGET_V1.name)

    @property
    def build_tokenizer_file(self) -> Path:
        """返回同调用目录内控制面分词器的固定只读文件。

        返回:
            Path: 构建结果采用命令独占且随当前上下文清理的绑定路径。
        """
        return self.context_file.with_name(KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH.name)


@dataclass(frozen=True, slots=True)
class KbctlContainerSpecV1:
    """Docker create 的完整固定输入，不允许 adapter 补默认挂载或网络。"""

    invocation_ref: str
    image_reference: str
    image_manifest_digest: str
    plan: LocalCommandPlanV1
    workspace: LauncherWorkspaceV1
    container_name: str
    network_name: str
    network_address: str
    broker_socket: Path | None
    canonical_evidence_read_only: bool = False
    user: str = KNOWLEDGE_KBCTL_CONTAINER_USER_V1
    cpu_limit: str = "1"
    memory_limit: str = "1GiB"
    pids_limit: int = 128
    temporary_storage_size_mib: int = 256

    @property
    def arguments(self) -> tuple[str, ...]:
        """返回已解析命令计划的参数。"""
        return self.plan.arguments

    @property
    def maximum_runtime_seconds(self) -> int:
        """期限与实际命令共用同一个已解析计划。"""
        return self.plan.maximum_runtime_seconds


@dataclass(frozen=True, slots=True)
class OneShotProducerProfileV1:
    """root 从冻结 candidate 解析出的单个 producer 完整机器身份。"""

    task_type: OneShotProducerTaskTypeV1
    producer_artifact_digest: str
    producer_profile_digest: str
    task_result_profile_id: str
    maximum_runtime_seconds: int
    locked_profile_canonical_bytes: bytes


def one_shot_server_labels_v1(
    task_input: OneShotTaskInputV1,
    *,
    profile: OneShotProducerProfileV1,
    launcher_invocation_ref: str,
) -> Mapping[str, str]:
    """从可信任务输入和 producer profile 唯一形成宿主容器标签。

    参数:
        task_input（OneShotTaskInputV1）表示经身份摘要绑定、交给一次性工作者的输入记录。
        profile（OneShotProducerProfileV1）表示冻结版本选择并已验证身份的运行配置。
        launcher_invocation_ref（str）表示本次 root 启动器调用的 UUIDv7，用于隔离容器标签。

    返回:
        Mapping[str, str]: 返回覆盖 outbox、任务输入、镜像与生产者画像身份的不可变标签映射。
    """

    labels = {
        "attempt_count": str(task_input.attempt_count),
        "candidate_lock_digest": task_input.candidate_lock_digest,
        "database_claimed_at": task_input.database_claimed_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "host_boot_id": task_input.host_boot_id,
        "input_digest": task_input.input_digest,
        "launcher_invocation_ref": launcher_invocation_ref,
        "operation_ref": task_input.operation_ref,
        "outbox_ref": task_input.outbox_ref,
        "producer_artifact_digest": profile.producer_artifact_digest,
        "producer_profile_digest": profile.producer_profile_digest,
        "preclaim_boottime_ns": str(task_input.preclaim_boottime_ns),
        "profile_deadline_boottime_ns": str(task_input.profile_deadline_boottime_ns),
        "task_code": task_input.task_code,
        "task_result_profile_id": profile.task_result_profile_id,
        "version_manifest_digest": task_input.version_manifest_digest,
    }
    if set(labels) != ONE_SHOT_SERVER_LABEL_FIELDS_V1:
        raise RuntimeError("一次性任务宿主标签合同不完整")
    return MappingProxyType(labels)


def direct_one_shot_server_labels_v1(
    task_input: ImportBuildWorkerInputV1,
    *,
    profile: OneShotProducerProfileV1,
) -> Mapping[str, str]:
    """从直接工作密封输入形成不伪造 outbox 身份的宿主标签。

    参数:
        task_input（ImportBuildWorkerInputV1）表示经身份摘要绑定、交给一次性工作者的输入记录。
        profile（OneShotProducerProfileV1）表示冻结版本选择并已验证身份的运行配置。

    返回:
        Mapping[str, str]: 返回覆盖直接工作输入和生产者身份、且不含伪 outbox 字段的标签映射。
    """

    labels = {
        "candidate_lock_digest": task_input.candidate_lock_digest,
        "host_boot_id": task_input.host_boot_id,
        "input_digest": task_input.input_digest,
        "launcher_invocation_ref": task_input.launcher_invocation_ref,
        "operation_ref": task_input.authority_binding.operation_ref,
        "operation_deadline_boottime_ns": str(task_input.operation_deadline_boottime_ns),
        "producer_artifact_digest": profile.producer_artifact_digest,
        "producer_profile_digest": profile.producer_profile_digest,
        "preclaim_boottime_ns": str(task_input.preclaim_boottime_ns),
        "profile_deadline_boottime_ns": str(task_input.profile_deadline_boottime_ns),
        "task_code": task_input.task_code.value,
        "version_manifest_digest": task_input.version_manifest_digest,
    }
    if set(labels) != DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1:
        raise RuntimeError("直接一次性工作宿主标签合同不完整")
    return MappingProxyType(labels)


@dataclass(frozen=True, slots=True)
class OneShotHostLaunchSpecV1:
    """broker 校验 FD 后交给真实容器引擎适配器的服务器输入。"""

    profile: OneShotProducerProfileV1
    task_input: OneShotTaskInputV1
    launcher_invocation_ref: str
    dispatch_ticket: str
    server_labels: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class OneShotDirectHostLaunchSpecV1:
    """broker 校验直接工作 FD 后交给真实容器引擎的服务器输入。"""

    profile: OneShotProducerProfileV1
    task_input: ImportBuildWorkerInputV1
    dispatch_ticket: str
    server_labels: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class OneShotHostObservationQueryV1:
    """只允许以 ticket 绑定实例或精确恢复身份进行观察与清理。"""

    profile: OneShotProducerProfileV1
    launcher_invocation_ref: str
    dispatch_ticket: str
    dispatch_mode: OneShotDispatchModeV1
    outbox_ref: str
    attempt_count: int
    bound_container_id: str | None


@dataclass(frozen=True, slots=True)
class OneShotHostObservationResultV1:
    """真实引擎重新读取的生命周期，以及对账恢复所用旧 launcher 身份。"""

    observation: OneShotRuntimeObservationV1
    recovered_launcher_invocation_ref: str


@dataclass(frozen=True, slots=True)
class OneShotTaskResidualV1:
    """原任务已核验输入、完整容器 ID 和原启动器调用引用；不声明数据库已采用。"""

    task_input: OneShotTaskInputV1
    producer_container_id: str
    launcher_invocation_ref: str


@dataclass(frozen=True, slots=True)
class OneShotAuthoritativeObservationSpecV1:
    """宿主从既有 ticket 重建并交给独立 observer 的完整只读输入。"""

    profile: OneShotProducerProfileV1
    task_input: OneShotTaskInputV1
    result_field_names: tuple[str, ...]
    broker_identity: Mapping[str, object]
    dispatch_mode: OneShotDispatchModeV1


@dataclass(frozen=True, slots=True)
class OneShotAuthoritativeObservationResultV1:
    """独立 observer 写出的规范有界记录；不包含管理 Secret。"""

    canonical_record_bytes: bytes


@dataclass(frozen=True, slots=True)
class TaskDiagnosticSpecV1:
    """把当前冻结 profile 与原数据库任务交给宿主独立只读诊断。"""

    profile: OneShotProducerProfileV1
    request: TaskDiagnosticRequestV1
    launcher_invocation_ref: str


class FrozenOneShotProducerRegistryPort(Protocol):
    """只从已解析冻结 candidate 返回完整 producer profile。"""

    def resolve(
        self,
        task_type: OneShotProducerTaskTypeV1,
        *,
        baseline: KnowledgeContractBaselineV1,
    ) -> OneShotProducerProfileV1:
        """解析引用并重算 producer artifact/profile 身份。

        参数:
            task_type（OneShotProducerTaskTypeV1）表示限定启动器和工作者职责的封闭任务类型。
            baseline（KnowledgeContractBaselineV1）表示唯一发布真源解析并通过合同清单校验的版本基线。

        返回:
            OneShotProducerProfileV1: 返回任务类型在该冻结版本中唯一匹配且摘要重算一致的生产者画像。
        """

        ...


class OneShotHostTaskEnginePort(Protocol):
    """root broker 独占的真实容器引擎与精确恢复记录边界。"""

    def observe_application_interruption(self, query: OneShotHostObservationQueryV1) -> Mapping[str, object] | None:
        """独立回读原执行者已终止及原应用身份与状态，不能据失败推断物理删除完成。

        参数:
            query（OneShotHostObservationQueryV1）表示同 ticket 已绑定的原应用任务。

        返回:
            Mapping[str, object] | None: 固定终止观察；尚无确定终止或失败事实时为空。
        """
        ...

    def inspect_task_residual(
        self, profile: OneShotProducerProfileV1, *, launcher_invocation_ref: str, dispatch_ticket: str,
    ) -> OneShotTaskResidualV1 | None:
        """持原目录锁，只读回报至多一个原任务 owner 或已采用清理记录，不领取任务或猜测数据库终态。

        参数:
            profile（OneShotProducerProfileV1）表示支持原任务残留恢复的当前任务类型配置。
            launcher_invocation_ref（str）表示当前已认证启动器身份。
            dispatch_ticket（str）表示仅用于原任务恢复的当前票据。

        返回:
            OneShotTaskResidualV1 | None: 原任务已核验输入、完整容器 ID 和原启动器调用引用；无匹配残留时为空。
        """
        ...

    def reconcile_startup(self, *, include_direct: bool = True) -> None:
        """维护入口恢复 outbox 生产者和观察器。持宿主排他权时也核对直接任务的遗留资源。"""

        ...

    def reconcile_direct_operation(self, operation_ref: str) -> None:
        """接续原操作前核对同一父工作器的宿主账本并收尾。"""
        ...

    def verify_peer(
        self,
        *,
        peer_pid: int,
        peer_uid: int,
        peer_gid: int,
        kbctl_container_id: str,
        launcher_invocation_ref: str,
    ) -> None:
        """每次 RPC 复核 SO_PEERCRED PID 与当前 kbctl 容器 cgroup。

        参数:
            peer_pid（int）表示本机套接字对端凭据中的进程编号。
            peer_uid（int）表示本机套接字对端凭据中的用户编号。
            peer_gid（int）表示本机套接字对端凭据中的组编号。
            kbctl_container_id（str）表示经绑定证明确认的 kbctl 容器完整标识。
            launcher_invocation_ref（str）表示已经通过父调用认证的 root 启动器调用 UUIDv7。
        """

        ...

    def preflight(
        self, profile: OneShotProducerProfileV1, *,
        dispatch_mode: OneShotDispatchModeV1 = OneShotDispatchModeV1.LAUNCH_ONCE,
    ) -> None:
        """新任务领取前核执行条件；对账票据只核读取原运行及回收所需的宿主能力。

        参数:
            profile（OneShotProducerProfileV1）表示冻结版本选择并已验证身份的运行配置。
            dispatch_mode（OneShotDispatchModeV1）表示原 broker 已确认的启动或对账用途。

        副作用:
            只读检查该用途所需的条件；不得创建容器或领取数据库任务。
        """

        ...

    def launch(self, spec: OneShotHostLaunchSpecV1) -> str:
        """create-new、完整 inspect 后启动一次精确容器并返回完整 ID。

        参数:
            spec（OneShotHostLaunchSpecV1）表示已绑定 outbox、镜像、标签、挂载和 Secret 的生产者启动计划。

        返回:
            str: 返回完成 create-new、全量 inspect 与启动后的完整容器 ID。
        """

        ...

    def resolve_operation_authority(
        self, *, operation_ref: str, request_digest: str
    ) -> ManagementAccessContextV1 | None:
        """固定宿主认证适配器读取原主体当前权限交集，共享核心负责最终授权。"""
        ...

    def launch_direct(self, spec: OneShotDirectHostLaunchSpecV1) -> str:
        """create-new、完整 inspect 后启动直接工作，并交给宿主断连监督。

        参数:
            spec（OneShotDirectHostLaunchSpecV1）表示已绑定资料处理操作与父工作容器身份的直接启动计划。

        返回:
            str: 返回已纳入断连监督的直接工作完整容器 ID。
        """

        ...

    def observe(self, query: OneShotHostObservationQueryV1) -> OneShotHostObservationResultV1:
        """观察绑定容器；对账首次调用按恢复记录或唯一完整 labels 恢复。

        参数:
            query（OneShotHostObservationQueryV1）表示绑定 outbox、尝试次数、调度摘要与完整容器 ID 的观测条件。

        返回:
            OneShotHostObservationResultV1: 返回容器终态、退出码和结果文件身份组成的宿主观测。
        """

        ...

    def load_verified_task_input(self, query: OneShotHostObservationQueryV1) -> OneShotTaskInputV1:
        """从稳定输入与恢复身份重读原任务，供重启后的独立观察复用。

        参数:
            query（OneShotHostObservationQueryV1）表示绑定 outbox、尝试次数、调度摘要与完整容器 ID 的观测条件。

        返回:
            OneShotTaskInputV1: 返回与恢复记录、调度摘要和查询身份一致的原始任务输入。
        """

        ...

    def authoritative_observe(
        self,
        spec: OneShotAuthoritativeObservationSpecV1,
    ) -> OneShotAuthoritativeObservationResultV1:
        """启动与 producer 分离的同身份只读容器并返回独立外部状态记录。

        参数:
            spec（OneShotAuthoritativeObservationSpecV1）表示与生产者身份绑定、但只允许读取外部状态的观察器计划。

        返回:
            OneShotAuthoritativeObservationResultV1: 返回独立只读观察器写出的有界规范记录字节。
        """

        ...

    def require_cas_producer_absent(self, producer: CasProducerIdentityV1) -> bool:
        """精确核原生产者；仍有残留时返回 False，身份损坏仍报错。"""
        ...

    def require_completed_cas_reclaim_absent(self, inspection: CasReclaimTerminalInspectionV1) -> bool:
        """精确核已采用原执行者；尚未清理时返回 False，不等待成功年龄。"""
        ...

    def verify_deletion_claim(
        self, inspection: DeletionClaimInspectionV1, *, profile: OneShotProducerProfileV1,
    ) -> None:
        """在空间行锁内核目标对应配置和实际消费者，不能创建或删除任何任务资源。

        参数:
            inspection（DeletionClaimInspectionV1）表示服务器给出的同义务候选输入。
            profile（OneShotProducerProfileV1）表示当前单次票据已冻结的任务配置。
        """
        ...

    def require_task_producer_absent(self, spec: TaskDiagnosticSpecV1) -> None:
        """在同一原行锁与领取前核原 owner、精确任务全部状态容器及固定残留均不存在。

        参数:
            spec（TaskDiagnosticSpecV1）表示原任务与当前冻结 profile 的诊断绑定。
        """
        ...

    def diagnose_task(self, spec: TaskDiagnosticSpecV1) -> OneShotAuthoritativeObservationResultV1:
        """只读诊断原访问记录，以当前独立身份返回记录而不伪造旧 producer receipt。

        参数:
            spec（TaskDiagnosticSpecV1）表示已提交原对账领取的同一诊断绑定。

        返回:
            OneShotAuthoritativeObservationResultV1: 精确清理结束后的当前独立观察记录。
        """
        ...

    def cleanup(
        self, query: OneShotHostObservationQueryV1, *, result_adopted: bool,
    ) -> BuildRetirementObservationV1 | None:
        """只清理 query 绑定的精确容器、任务输入/恢复记录、Secret、tmpfs 与可选结果记录。

        参数:
            query（OneShotHostObservationQueryV1）表示绑定 outbox、尝试次数、调度摘要与完整容器 ID 的清理条件。
            result_adopted（bool）表示权威结果是否已被当前操作认领采用。

        副作用:
            精确删除查询绑定的容器和 invocation 临时项；结果未采用时一并移除结果记录。
        """

        ...

    def read_build_wake_generation(self, operation_ref: str) -> int | None:
        """冻结本次构建 invocation 启动时可见的清理完成事件代次。"""

        ...

    def ack_build_wake(self, operation_ref: str, *, expected_generation: int | None) -> None:
        """只在权威终态回读后退休本次已见过的耐久唤醒代次。"""

        ...

    def defer_build_wake(self, operation_ref: str, *, expected_generation: int | None) -> None:
        """清理仍在途时延后本次代次，新完成事件不受旧反馈影响。"""

        ...

    def supervise_after_client_exit(self) -> None:
        """关闭新 RPC 后仅监督已创建实例至各自冻结 deadline 并精确清理。"""

        ...


class OneShotTaskResultConsumerPort(Protocol):
    """容器内独立验证 producer 结果记录与任务 profile 登记的外部系统状态。"""

    def require_capability(self, task_type: OutboxTaskTypeV1) -> None:
        """数据库领取前证明该任务已有唯一登记的外部状态读取 adapter。

        参数:
            task_type（OutboxTaskTypeV1）表示限定启动器和工作者职责的封闭任务类型。
        """

        ...

    def read_producer_result_record(self, producer_result_fd: int) -> bytes:
        """稳定复制 producer 结果记录；调用方随后关闭 FD 并确认描述符已消费。

        参数:
            producer_result_fd（int）表示由父进程保管、用于接收生产结果的文件描述符。

        返回:
            bytes: 返回从权威来源读取并完成结构校验的当前记录。
        """

        ...

    async def consume(
        self,
        task: OutboxTaskV1,
        *,
        task_input: OneShotTaskInputV1,
        observation: OneShotRuntimeObservationV1,
        producer_result_bytes: bytes | None,
        observation_broker: AuthoritativeObservationBrokerPortV1,
    ) -> OutboxTaskCompletionV1:
        """比较不可变任务结果副本与随后独立读回的登记外部系统状态。

        参数:
            task（OutboxTaskV1）表示已经认领、需要在当前期限内处理的任务。
            task_input（OneShotTaskInputV1）表示经身份摘要绑定、交给一次性工作者的输入记录。
            observation（OneShotRuntimeObservationV1）表示从权威边界读取且待验证新鲜度的运行观测。
            producer_result_bytes（bytes | None）表示一次性生产者写出的完整规范结果记录。
            observation_broker（AuthoritativeObservationBrokerPortV1）表示只允许启动登记只读观察动作的宿主代理。

        返回:
            OutboxTaskCompletionV1: 返回通过一次性读取与身份验证后的生产者结果。
        """

        ...


@dataclass(frozen=True, slots=True)
class OneShotBrokerExchangeResultV1:
    """broker 成功响应及至多一个等待确认的只读响应描述符。"""

    result: Mapping[str, object]
    response_descriptor_fd: int | None


class OneShotBrokerClientTransportPort(Protocol):
    """容器内固定 Unix socket 的规范 frame 与 SCM_RIGHTS 传输边界。"""

    def exchange(
        self,
        request: OneShotBrokerRequestV1,
        *,
        input_fd: int | None = None,
    ) -> OneShotBrokerExchangeResultV1:
        """发送一个严格递增 RPC，并返回结构结果与可选只读响应描述符。

        参数:
            request（OneShotBrokerRequestV1）表示已经形成身份、范围与期限约束的调用请求。
            input_fd（int | None）表示已由父进程打开并移交所有权的只读文件描述符。

        返回:
            OneShotBrokerExchangeResultV1: 返回一次完整本机请求响应交换的已验证响应。
        """

        ...

    def acknowledge_response_descriptor(self) -> None:
        """consumer 关闭已消费的结果或观察描述符后发送单字节确认。"""

        ...

    def close(self) -> None:
        """关闭 invocation 专属连接，不尝试切换到 TCP 或其他 socket。"""

        ...


class InvocationScopedTaskBrokerPort(Protocol):
    """随一次 root launcher 调用创建和销毁的宿主 broker 句柄。"""

    @property
    def socket_path(self) -> Path:
        """返回只允许单 socket bind mount 的宿主绝对路径。"""

        ...

    @property
    def completed_build_operation_ref(self) -> str | None:
        """监督与精确清理均成功后，返回本次实际启动的构建引用；不代表数据库业务终态。"""

        ...

    def bind_kbctl_container(self, container_id: str) -> None:
        """在启动前固定本次 peer 必须属于的完整 kbctl 容器 ID。

        参数:
            container_id（str）表示 Docker 返回并已校验为完整长度的容器标识。

        副作用:
            固定当前 invocation 唯一允许连接 broker 的 kbctl 容器完整 ID。
        """

        ...

    def __enter__(self) -> Self:
        """创建 invocation 目录、socket 并启动同进程服务线程。

        返回:
            Self: 返回已经建立专属 socket 并启动服务线程的当前 broker 句柄。
        """

        ...

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: object | None,
    ) -> bool | None:
        """停止接收新任务、监督旧实例并清除本次 socket 目录。

        参数:
            exception_type（type[BaseException] | None）表示允许映射为稳定失败代码的异常类别。
            exception（BaseException | None）表示执行失败时捕获且待归类的具体异常实例。
            traceback（object | None）表示仅用于内部诊断、不得进入公开错误正文的回溯对象。

        返回:
            bool | None: 返回空值以保留上下文异常；实现不得吞掉调用方异常。
        """

        ...


class InvocationScopedTaskBrokerFactoryPort(Protocol):
    """为 root launcher 的一个 invocation 构造同进程 broker。"""

    def create(
        self,
        *,
        launcher_invocation_ref: str,
        command_family: LocalCommandFamilyV1,
        baseline: KnowledgeContractBaselineV1,
        project_image_reference: str,
        project_image_manifest_digest: str,
        document_processing_artifacts: DocumentProcessingArtifactIdentityV1 | None,
        maintenance_task_set: InternalDueTaskSetV1 | None,
        processing_operation_ref: str | None,
    ) -> InvocationScopedTaskBrokerPort:
        """返回绑定冻结版本、项目镜像及按需资料处理制品的未监听 broker。

        参数:
            maintenance_task_set（InternalDueTaskSetV1 | None）表示已认证维护命令选定的唯一任务集合；直接父工作为空。
            launcher_invocation_ref（str）表示本次 root 启动器调用的 UUIDv7，用于隔离 broker 目录和身份。
            command_family（LocalCommandFamilyV1）表示命令所属的固定能力族，用于拒绝跨职责调用。
            baseline（KnowledgeContractBaselineV1）表示唯一发布真源解析并通过合同清单校验的版本基线。
            project_image_reference（str）表示已经解析为 ``repository@sha256`` 的项目镜像不可变引用。
            project_image_manifest_digest（str）表示项目镜像的预期 manifest SHA-256 摘要。
            document_processing_artifacts（DocumentProcessingArtifactIdentityV1 | None）表示资料处理命令
                必须绑定的分类器、解析器和策略制品；其他命令为空。

        返回:
            InvocationScopedTaskBrokerPort: 返回尚未监听、但已绑定版本与制品身份的 invocation broker。
        """

        ...


class KnowledgeContractBaselineLauncherPort(Protocol):
    """从唯一 resolver 发布并返回本次调用的完整运行版本记录。"""

    def resolve_and_publish(self) -> KnowledgeContractBaselineV1:
        """重算两份 root 来源并单写固定运行版本记录。

        返回:
            KnowledgeContractBaselineV1: 返回经校验并原子发布的运行绑定记录。
        """

        ...


class DatabaseMigrationReleaseIdentityPort(Protocol):
    """从打包 DDL、完整目录身份和宿主证明重建迁移发布绑定。"""

    def build(
        self,
        *,
        baseline: KnowledgeContractBaselineV1,
        launcher_binding_record_digest: str,
        project_image_verification_record_digest: str,
        project_image_manifest_digest: str,
    ) -> DatabaseMigrationBindingV1:
        """返回由当前部署制品自身重算的完整规范迁移绑定。

        参数:
            baseline（KnowledgeContractBaselineV1）表示唯一发布真源解析并通过合同清单校验的版本基线。
            launcher_binding_record_digest（str）表示启动器绑定记录的 SHA-256 摘要。
            project_image_verification_record_digest（str）表示项目镜像宿主验证记录的
                SHA-256 摘要。
            project_image_manifest_digest（str）表示项目镜像的 manifest SHA-256 摘要。

        返回:
            DatabaseMigrationBindingV1: 返回同时绑定 DDL、完整目录和宿主证明的迁移身份。
        """

        ...


class DatabaseMigrationBindingResolverPort(Protocol):
    """从同一冻结候选与两项已接受宿主证明形成唯一迁移发布绑定。"""

    def resolve(
        self,
        *,
        baseline: KnowledgeContractBaselineV1,
        launcher_binding_record: VerifiedRuntimeBindingRecordV1,
        project_image_verification_record: VerifiedRuntimeBindingRecordV1,
        project_image_manifest_digest: str,
    ) -> DatabaseMigrationBindingV1:
        """在任何 workspace、迁移 Secret 或联网容器副作用前返回认证绑定。

        参数:
            baseline（KnowledgeContractBaselineV1）表示唯一发布真源解析并通过合同清单校验的版本基线。
            launcher_binding_record（VerifiedRuntimeBindingRecordV1）表示已验真的本机启动器制品与运行绑定证明。
            project_image_verification_record（VerifiedRuntimeBindingRecordV1）表示已验真的项目镜像构建与内容身份记录。
            project_image_manifest_digest（str）表示项目镜像的 manifest SHA-256 摘要。

        返回:
            DatabaseMigrationBindingV1: 返回在产生任何运行副作用前完成全量身份交叉验证的迁移绑定。
        """

        ...


class LocalCallerAuthenticatorPort(Protocol):
    """在任何业务组合前认证来源，必要时以精确环境同 PID 重新执行 launcher。"""

    def authenticate_or_exec(
        self,
        *,
        command_family: LocalCommandFamilyV1,
        arguments: tuple[str, ...],
    ) -> AuthenticatedLocalCallerV1:
        """消费既有 handoff，或创建 sealed handoff 后执行不会返回的 ``execve``。

        参数:
            command_family（LocalCommandFamilyV1）表示命令所属的固定能力族，用于拒绝跨职责调用。
            arguments（tuple[str, ...]）表示已经按固定命令合同整理的启动参数。

        返回:
            AuthenticatedLocalCallerV1: 返回一次消费 sealed handoff 后认证的调用身份；首次调用会由 ``execve`` 替换进程。
        """

        ...


class SealedCallerExecKernelPort(Protocol):
    """仅封装 caller seal 同 PID 执行这一项不可移植内核动作。

    该端口不暴露任意 FD、路径或环境参数；固定 FD3、memfd 属性、唯一 PATH 和
    launcher 路径仍全部由 POSIX adapter 决定，不能被调用方改造成通用执行协议。
    """

    def exec_same_process_with_sealed_record(
        self,
        *,
        record: Mapping[str, object],
        launcher_argv: tuple[str, ...],
    ) -> Never:
        """把规范 caller 记录密封后，以固定 launcher 和环境替换当前进程。

        参数:
            record（Mapping[str, object]）表示待解析或验证的规范持久化记录。
            launcher_argv（tuple[str, ...]）表示用于复核父进程身份的启动器参数快照。
        """

        ...


class LauncherTerminationControlPort(Protocol):
    """只保护本次资源交接和收尾；实际停止请求由宿主拥有。"""

    def protect(self) -> AbstractContextManager[None]:
        """作用域内延迟终止，退出不隐式抛出，避免覆盖真实清理失败。"""
        ...

    def checkpoint(self) -> None:
        """在已取得资源身份或完成收尾后交付原停止请求。"""
        ...


class LocalLauncherHostRuntimePort(Protocol):
    """封装账号、绑定、tmpfs、Docker 与精确清理的 Linux 宿主边界。"""

    def require_import_capacity(self) -> None:
        """只在新导入启动前核对选定卡资源，暂不可用时保留已经受理的操作。"""
        ...

    def identify_caller(self) -> AuthenticatedLocalCallerV1:
        """返回 bootstrap 已从 sealed handoff 一次消费的最小调用身份。

        返回:
            AuthenticatedLocalCallerV1: 返回已验证来源单元、用户和命令族的最小调用身份。
        """

        ...

    def verify_binding(
        self,
        binding_id: str,
        *,
        baseline: KnowledgeContractBaselineV1,
        observed_at: datetime,
    ) -> VerifiedRuntimeBindingRecordV1:
        """按注册探针重算当前输入和证据后，接受逐字段一致的 root 只读结果。

        参数:
            binding_id（str）表示候选锁登记的具体宿主或镜像绑定探针标识。
            baseline（KnowledgeContractBaselineV1）表示探针输入必须绑定的当前知识合同基线。
            observed_at（datetime）表示 ``observed_at`` 对应事实发生的带时区 UTC 时刻。

        返回:
            VerifiedRuntimeBindingRecordV1: 返回验证通过后可安全用于下一边界步骤的证明结果。
        """

        ...

    def stage_workspace(
        self,
        *,
        plan: LocalCommandPlanV1,
        context: LauncherContextV1,
        secret_id: str,
    ) -> LauncherWorkspaceV1:
        """以 create-new 在固定 tmpfs 模板写入本次只读单文件。

        参数:
            plan（LocalCommandPlanV1）表示已经通过领域约束校验的固定执行计划。
            context（LauncherContextV1）表示已经建立身份与范围约束的本次运行上下文。
            secret_id（str）表示当前命令计划允许挂载的固定 Secret 登记名。

        返回:
            LauncherWorkspaceV1: 返回包含稳定根句柄、只读文件清单与 Secret 引用的独占工作区。
        """

        ...

    def resolve_image_reference(self, manifest_digest: str) -> str:
        """从本机 Docker 内容身份选择唯一 repository@digest。

        参数:
            manifest_digest（str）表示 ``manifest_digest`` 对应制品或记录的预期 SHA-256 摘要。

        返回:
            str: 返回本机唯一匹配该 manifest 摘要的 ``repository@sha256`` 镜像引用。
        """

        ...

    def create_container(self, spec: KbctlContainerSpecV1) -> str:
        """按精确资源、网络、Secret 和单文件挂载创建一次性容器。

        参数:
            spec（KbctlContainerSpecV1）表示已绑定命令族、镜像、网络、资源、Secret 和只读文件的容器计划。

        返回:
            str: 返回创建后经全量 inspect 验证的 kbctl 容器完整 ID。
        """

        ...

    def start_container(self, container_id: str, *, spec: KbctlContainerSpecV1) -> AttachedControlOutputV1:
        """附着运行精确容器 ID，返回退出码和有界 stdout；stderr 保持原通道。

        参数:
            container_id（str）表示 Docker 返回并已校验为完整长度的容器标识。
            spec（KbctlContainerSpecV1）表示创建容器时同一份计划，期限由实际命令推导。

        返回:
            AttachedControlOutputV1: 精确容器退出码和完整 stdout 字节。
        """

        ...

    def remove_container(self, container_id: str) -> None:
        """只停止并删除本次记录的精确容器 ID。

        参数:
            container_id（str）表示 Docker 返回并已校验为完整长度的容器标识。

        副作用:
            按完整 ID 停止并删除本次容器，同时删除其匿名卷并证明容器不存在。
        """

        ...

    def cleanup_workspace(self, workspace: LauncherWorkspaceV1) -> None:
        """按稳定句柄身份删除本次 invocation 的 tmpfs 文件与目录。

        参数:
            workspace（LauncherWorkspaceV1）表示本次操作独占且可在结束后精确清理的工作目录。

        副作用:
            只删除工作区稳定句柄证明归属的单文件和目录，并在返回前验证目录消失。
        """

        ...


class LauncherContextReaderPort(Protocol):
    """容器内只读固定 context、请求文件和完整运行版本记录。"""

    def read_context(self) -> bytes:
        """读取稳定的 launcher context 固定 target 字节。

        返回:
            bytes: 返回已经完成摘要与权限验证的启动上下文。
        """

        ...

    def read_request(self) -> bytes:
        """读取稳定的行政请求固定 target 字节。

        返回:
            bytes: 返回从受控输入通道解码并验证完成的请求。
        """

        ...

    def read_baseline(self) -> KnowledgeContractBaselineV1:
        """读取固定 root 只读版本记录，不重新读取两份直接来源。

        返回:
            KnowledgeContractBaselineV1: 返回用于判断迟到结果的权威基线快照。
        """

        ...


type AuthorityLookup = Callable[[str, str, float], ManagementAccessContextV1 | None]
