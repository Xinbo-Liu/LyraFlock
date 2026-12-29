"""定义 Linux 本机启动器在宿主与一次性容器之间传递的最小可信身份字段。

本模块不读取宿主文件、环境变量或容器状态。它只约束已经由宿主认证的调用计划、
绑定验证记录摘要和单文件 launcher context，避免公开 kbctl 参数承担安全凭据职责。
"""

from __future__ import annotations

import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Final
from uuid import UUID

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_REQUEST_TARGET_PATH, KNOWLEDGE_RUNTIME_ROOT_PATH
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1
from knowledge_base.domain.governance.binding_identity import KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1
from knowledge_base.domain.governance.cas_reclaim import CasProducerIdentityV1, CasReclaimTerminalInspectionV1
from knowledge_base.domain.governance.control import (
    AdministrativeProcessingKindV1,
    InternalControlCommandV1,
    InternalDueTaskSetV1,
    KnowledgeVersionBuildProcessingRequestV1,
)
from knowledge_base.domain.governance.outbox import (
    ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1,
    OutboxTaskTypeV1,
    task_profile_runtime_seconds_v1,
)
from knowledge_base.domain.import_processing.import_operation_identity import IMPORT_OPERATION_DEADLINE_SECONDS_V1

LAUNCHER_CONTEXT_TARGET_V1: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "launcher-context.json"
LAUNCHER_REQUEST_TARGET_V1: Final[PurePosixPath] = KNOWLEDGE_REQUEST_TARGET_PATH
LAUNCHER_SERVICE_ENDPOINTS_TARGET_V1: Final[PurePosixPath] = (
    KNOWLEDGE_RUNTIME_ROOT_PATH / "knowledge-service-endpoints.json"
)
LAUNCHER_HOST_BROKER_TARGET_V1: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "host-broker.sock"

_SCHEMA_VERSION: Final[int] = 1
_MAX_CONTEXT_BYTES: Final[int] = 16_384
_MAX_ARGUMENT_COUNT: Final[int] = 40
_MAX_ARGUMENT_BYTES: Final[int] = 4_096
_MAX_CALLER_UID: Final[int] = 4_294_967_294
_MAX_UINT32: Final[int] = 4_294_967_295
_MAX_UINT64: Final[int] = 18_446_744_073_709_551_615
_SHA256_TEXT: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_CONTAINER_ID_TEXT: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_DISPATCH_TICKET_TEXT: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]{43}")
_STABLE_ID_TEXT: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9-]{0,127}")
_UINT64_TEXT: Final[re.Pattern[str]] = re.compile(r"0|[1-9][0-9]{0,19}")
_UTC_TEXT: Final[re.Pattern[str]] = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")
_CONTEXT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "binding_id",
        "invocation_ref",
        "caller_uid",
        "storage_capacity_profile",
        "command_family",
        "invocation_digest",
        "request_digest",
        "candidate_lock_digest",
        "version_manifest_digest",
        "launcher_binding_record_digest",
        "image_build_verification_record_digest",
        "image_manifest_digest",
        "database_migration_binding_digest",
        "created_at",
        "expires_at",
        "record_digest",
    }
)
RUNTIME_BINDING_VERIFICATION_RECORD_FIELDS_V1: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "binding_id",
        "candidate_lock_digest",
        "version_manifest_digest",
        "resolved_input_digest",
        "procedure_id",
        "verifier_identity_digest",
        "evidence",
        "checked_at",
        "outcome",
        "record_digest",
    }
)
_BROKER_REQUEST_FIELDS: Final[frozenset[str]] = frozenset(
    {"schema_version", "launcher_invocation_ref", "sequence", "action_code", "arguments"}
)
_TASK_INPUT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "outbox_ref",
        "operation_ref",
        "attempt_count",
        "task_code",
        "candidate_lock_digest",
        "version_manifest_digest",
        "database_claimed_at",
        "host_boot_id",
        "preclaim_boottime_ns",
        "profile_deadline_boottime_ns",
        "task_input",
        "input_digest",
    }
)


class LocalLauncherContractError(ValueError):
    """启动器内部对象不满足冻结的字段、身份或时效合同。"""


class LauncherTerminationRequestedV1(BaseException):
    """宿主请求停止当前启动器；资源结清后保留原停止原因。"""

    def __init__(self, signal_number: int) -> None:
        """保存原信号编号，供宿主入口形成退出码，不携带业务载荷。"""
        super().__init__(signal_number)
        self.signal_number = signal_number


class LocalLauncherFailure(RuntimeError):
    """本机启动器以稳定代码失败且不携带路径、argv 或 Secret。"""

    def __init__(self, failure_code: str) -> None:
        """保留可安全呈现的固定允许失败代码。

        参数:
            failure_code（str）表示进入失败终态时写入的稳定机器码。
        """

        super().__init__(failure_code)
        self.failure_code = failure_code


class ImportCapacityUnavailable(LocalLauncherFailure):
    """新导入暂时无法取得资源；原操作保持已受理，后续调度可再次检查。"""


def one_shot_dispatch_ref_v1(outbox_ref: str, attempt_count: int, producer_profile_digest: str) -> str:
    """按冻结三字段规范形成 broker 与 engine 共用的动态实例调度摘要。

    参数:
        outbox_ref（str）表示当前待执行 outbox 任务的 UUIDv7。
        attempt_count（int）表示当前任务已经发生的尝试次数，用于计算下一次处置。
        producer_profile_digest（str）表示 ``producer_profile_digest`` 对应制品或记录的预期 SHA-256 摘要。

    返回:
        str: 返回绑定任务、尝试次数和生产者画像的 ``sha256:`` 调度引用。
    """

    return (
        "sha256:"
        + sha256(
            canonical_json_bytes_v1(
                {
                    "outbox_ref": outbox_ref,
                    "attempt_count": attempt_count,
                    "producer_profile_digest": producer_profile_digest,
                }
            )
        ).hexdigest()
    )


class LocalCommandFamilyV1(StrEnum):
    """决定调用者、请求文件、网络和 Secret 的唯一命令族。"""

    ADMINISTRATIVE_STATE_CHANGE = "administrative_state_change"
    ADMINISTRATIVE_OBSERVATION = "administrative_observation"
    DATABASE_MIGRATION = "database_migration"
    IMPORT_PACKAGE_PROCESSING = "import_package_processing"
    KNOWLEDGE_VERSION_BUILD_PROCESSING = "knowledge_version_build_processing"
    INTERNAL_MAINTENANCE = "internal_maintenance"
    INTERNAL_BACKUP_CONTROL = "internal_backup_control"


class OneShotBrokerActionV1(StrEnum):
    """一次性宿主代理的固定生命周期、独立读回与缺失生产者诊断动作。"""

    PREFLIGHT = "preflight"
    LAUNCH = "launch"
    OBSERVE = "observe"
    CLEANUP = "cleanup"
    AUTHORITATIVE_OBSERVE = "authoritative_observe"
    BIND_TASK_RECONCILE = "bind_task_reconcile"
    DIAGNOSE_TASK = "diagnose_task"
    VERIFY_DELETION_CLAIM = "verify_deletion_claim"
    VERIFY_CAS_PRODUCER_ABSENCE = "verify_cas_producer_absence"
    VERIFY_COMPLETED_CAS_RECLAIM = "verify_completed_cas_reclaim"
    INSPECT_TASK_RESIDUAL = "inspect_task_residual"
    OBSERVE_APPLICATION_INTERRUPTION = "observe_application_interruption"
    ACK_BUILD_WAKE = "ack_build_wake"
    DEFER_BUILD_WAKE = "defer_build_wake"
    RESOLVE_OPERATION_AUTHORITY = "resolve_operation_authority"


class OneShotDispatchModeV1(StrEnum):
    """区分首次副作用执行与只读结果未知对账。"""

    LAUNCH_ONCE = "launch_once"
    RECONCILE_ONLY = "reconcile_only"


class OneShotDirectTaskTypeV1(StrEnum):
    """不经过 outbox 领取、但复用同一宿主生命周期代理的直接工作。"""

    IMPORT_BUILD_WORKER = "kb-import-build-worker"


type OneShotProducerTaskTypeV1 = OutboxTaskTypeV1 | OneShotDirectTaskTypeV1


def parse_one_shot_producer_task_type_v1(value: object) -> OneShotProducerTaskTypeV1:
    """解析 producer 任务代码，同时保持 outbox 与直接工作两个语义集合独立。

    参数:
        value（object）表示待执行结构、范围或标识格式校验的输入值。

    返回:
        OneShotProducerTaskTypeV1: 返回匹配 outbox 或直接工作封闭集合的任务类型。
    """

    text = _require_stable_id(value, field_name="task_code")
    try:
        return OutboxTaskTypeV1(text)
    except ValueError:
        try:
            return OneShotDirectTaskTypeV1(text)
        except ValueError:
            raise LocalLauncherContractError("task_code 不在已登记 producer 集合") from None


def one_shot_launch_argument_fields_v1(
    task_type: OneShotProducerTaskTypeV1,
) -> frozenset[str]:
    """按 preflight 锁定的任务语义返回唯一 LAUNCH 字段集。

    参数:
        task_type（OneShotProducerTaskTypeV1）表示限定启动器和工作者职责的封闭任务类型。

    返回:
        frozenset[str]: 返回该任务类型唯一允许出现在 LAUNCH 请求中的字段名集合。
    """

    if isinstance(task_type, OneShotDirectTaskTypeV1):
        return _DIRECT_LAUNCH_ARGUMENT_FIELDS
    if isinstance(task_type, OutboxTaskTypeV1):
        return _BROKER_ACTION_ARGUMENT_FIELDS[OneShotBrokerActionV1.LAUNCH]
    raise LocalLauncherContractError("task_code 不在已登记 producer 集合")


class OneShotContainerLifecycleV1(StrEnum):
    """只描述宿主容器生命周期，不表达业务成功。"""

    NOT_CREATED = "not_created"
    CREATED = "created"
    RUNNING = "running"
    EXITED = "exited"
    ABSENT = "absent"
    AMBIGUOUS = "ambiguous"


class OneShotProducerResultStateV1(StrEnum):
    """描述唯一结果文件的存在与文件身份状态。"""

    ABSENT = "absent"
    PRESENT = "present"
    INVALID = "invalid"


class OneShotDeadlineStateV1(StrEnum):
    """描述宿主启动内单调 deadline 的核验状态。"""

    NOT_APPLICABLE_RESULT_UNKNOWN = "not_applicable_result_unknown"
    BEFORE_DEADLINE = "before_deadline"
    REACHED = "reached"
    CROSS_BOOT_UNVERIFIABLE = "cross_boot_unverifiable"


def one_shot_readback_is_ready_v1(
    *, lifecycle: OneShotContainerLifecycleV1, deadline: OneShotDeadlineStateV1,
    result_state: OneShotProducerResultStateV1, reconcile_only: bool,
    task_type: OutboxTaskTypeV1 | OneShotDirectTaskTypeV1,
) -> bool:
    """已退出进程或带宿主失败回执的未启动评测可读回；独立观察仍须核验实际终态。

    参数:
        lifecycle（OneShotContainerLifecycleV1）表示已核验的容器状态。
        deadline（OneShotDeadlineStateV1）表示本次宿主启动内的截止状态；跨启动或未知状态不放行。
        result_state（OneShotProducerResultStateV1）表示结果文件的存在与有效性；INVALID 始终拒绝。
        reconcile_only（bool）表示是否走正式恢复路径；为 True 时允许缺失结果或已达到截止时间。
        task_type 表示原任务类型；仅评测允许核验未启动的失败回执。

    返回:
        bool: 生命周期、时间和结果记录满足当前读回条件时返回 True。
    """
    return (
        (lifecycle is OneShotContainerLifecycleV1.EXITED or (
            lifecycle is OneShotContainerLifecycleV1.CREATED
            and task_type is OutboxTaskTypeV1.RELEASE_EVALUATION
            and result_state is OneShotProducerResultStateV1.PRESENT
        ))
        and deadline in {OneShotDeadlineStateV1.BEFORE_DEADLINE, OneShotDeadlineStateV1.REACHED}
        and result_state is not OneShotProducerResultStateV1.INVALID
        and (reconcile_only or (
            deadline is OneShotDeadlineStateV1.BEFORE_DEADLINE
            and result_state is OneShotProducerResultStateV1.PRESENT
        ))
    )


_BROKER_ACTION_ARGUMENT_FIELDS: Final[Mapping[OneShotBrokerActionV1, frozenset[str]]] = MappingProxyType(
    {
        OneShotBrokerActionV1.RESOLVE_OPERATION_AUTHORITY: frozenset({"operation_ref", "request_digest"}),
        OneShotBrokerActionV1.VERIFY_CAS_PRODUCER_ABSENCE: frozenset({"inspection"}),
        OneShotBrokerActionV1.VERIFY_COMPLETED_CAS_RECLAIM: frozenset({"inspection"}),
        OneShotBrokerActionV1.PREFLIGHT: frozenset({"dispatch_mode", "task_code"}),
        OneShotBrokerActionV1.LAUNCH: frozenset(
            {"attempt_count", "dispatch_ticket", "input_digest", "operation_ref", "outbox_ref"}
        ),
        OneShotBrokerActionV1.OBSERVE: frozenset({"attempt_count", "dispatch_ticket", "outbox_ref"}),
        OneShotBrokerActionV1.CLEANUP: frozenset({"attempt_count", "dispatch_ticket", "outbox_ref"}),
        OneShotBrokerActionV1.ACK_BUILD_WAKE: frozenset({"operation_ref", "operation_state"}),
        OneShotBrokerActionV1.DEFER_BUILD_WAKE: frozenset({"operation_ref"}),
        OneShotBrokerActionV1.INSPECT_TASK_RESIDUAL: frozenset({"dispatch_ticket"}),
        OneShotBrokerActionV1.OBSERVE_APPLICATION_INTERRUPTION: frozenset(
            {"dispatch_ticket", "outbox_ref", "attempt_count"}
        ),
        OneShotBrokerActionV1.BIND_TASK_RECONCILE: frozenset(
            {"attempt_count", "dispatch_ticket", "outbox_ref", "operation_ref", "input_digest"}
        ),
        OneShotBrokerActionV1.VERIFY_DELETION_CLAIM: frozenset(
            {"attempt_count", "dispatch_ticket", "outbox_ref", "operation_ref", "input_digest"}
        ),
        OneShotBrokerActionV1.DIAGNOSE_TASK: frozenset(
            {"attempt_count", "dispatch_ticket", "outbox_ref", "operation_ref", "input_digest"}
        ),
        OneShotBrokerActionV1.AUTHORITATIVE_OBSERVE: frozenset(
            {
                "outbox_ref",
                "operation_ref",
                "attempt_count",
                "task_code",
                "task_input_digest",
                "producer_profile_digest",
                "task_result_profile_id",
                "result_field_names_digest",
            }
        ),
    }
)
_DIRECT_LAUNCH_ARGUMENT_FIELDS: Final[frozenset[str]] = frozenset({"dispatch_ticket", "input_digest", "operation_ref"})


@dataclass(frozen=True, slots=True)
class ManagementFollowUpV1:
    """一次已受理导入或构建操作对应的唯一后台处理唤醒。"""

    operation_ref: str
    processing_kind: AdministrativeProcessingKindV1

    def __post_init__(self) -> None:
        """拒绝自由操作引用或未知处理种类。"""

        _require_uuidv7(self.operation_ref, field_name="operation_ref")
        if not isinstance(self.processing_kind, AdministrativeProcessingKindV1):
            raise LocalLauncherContractError("management follow-up kind invalid")


def _parse_internal_schedule_identity_v1(
    command_family: LocalCommandFamilyV1,
    arguments: tuple[str, ...],
    payload: bytes,
) -> tuple[InternalControlCommandV1 | None, InternalDueTaskSetV1 | None]:
    """只为内部调度命令族解析一次规范 identity，并拒绝字段闭集或命令族换绑。"""

    if command_family not in {
        LocalCommandFamilyV1.INTERNAL_MAINTENANCE,
        LocalCommandFamilyV1.INTERNAL_BACKUP_CONTROL,
    }:
        return None, None
    document = _decode_canonical_object(
        payload,
        maximum_bytes=_MAX_ARGUMENT_BYTES,
        label="internal scheduled invocation identity",
    )
    expected_fields = {
        "route",
        "command",
        "reconcile_result_unknown",
        "task_set",
    }
    if set(document) != expected_fields or document.get("route") != "internal-scheduled":
        raise LocalLauncherContractError("内部调度调用 identity 字段不一致")
    try:
        command = InternalControlCommandV1(_required_text(document, "command"))
    except ValueError:
        raise LocalLauncherContractError("内部调度调用命令不受支持") from None
    if command not in {
        InternalControlCommandV1.RUN_DUE,
        InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE,
    }:
        raise LocalLauncherContractError("内部调度调用命令不受支持")
    reconcile_result_unknown = document.get("reconcile_result_unknown")
    if type(reconcile_result_unknown) is not bool or (
        reconcile_result_unknown != (command is InternalControlCommandV1.RUN_DUE)
    ):
        raise LocalLauncherContractError("内部调度调用对账语义不一致")
    raw_task_set = document.get("task_set")
    if command is InternalControlCommandV1.RUN_DUE:
        if not isinstance(raw_task_set, str):
            raise LocalLauncherContractError("run-due 计划缺少固定任务集合")
        try:
            task_set: InternalDueTaskSetV1 | None = InternalDueTaskSetV1(raw_task_set)
        except ValueError:
            raise LocalLauncherContractError("run-due 任务集合不受支持") from None
        expected_family = LocalCommandFamilyV1.INTERNAL_MAINTENANCE
    else:
        if raw_task_set is not None:
            raise LocalLauncherContractError("访问变化发布不得携带 due 任务集合")
        task_set = None
        expected_family = LocalCommandFamilyV1.INTERNAL_BACKUP_CONTROL
    if command_family is not expected_family:
        raise LocalLauncherContractError("内部调度调用与命令族不一致")
    expected_arguments = (
        task_set.arguments
        if task_set is not None
        else ("internal", command.value)
    )
    if arguments != expected_arguments:
        raise LocalLauncherContractError("内部调度调用 argv 与规范 identity 不一致")
    expected_identity = {
        "route": "internal-scheduled",
        "command": command.value,
        "reconcile_result_unknown": command is InternalControlCommandV1.RUN_DUE,
        "task_set": None if task_set is None else task_set.value,
    }
    if not hmac.compare_digest(payload, canonical_json_bytes_v1(expected_identity)):
        raise LocalLauncherContractError("内部调度调用 identity 不是规范字节")
    return command, task_set


@dataclass(frozen=True, slots=True)
class LocalCommandPlanV1:
    """公开类型化解析完成后交给 root 启动器的不可扩展计划。"""

    arguments: tuple[str, ...]
    command_family: LocalCommandFamilyV1
    invocation_canonical_bytes: bytes
    administrative_request_bytes: bytes | None
    management_follow_up: ManagementFollowUpV1 | None = None
    _internal_command: InternalControlCommandV1 | None = field(init=False, repr=False)
    _internal_task_set: InternalDueTaskSetV1 | None = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """拒绝空命令、超限 argv、NUL 和请求文件与命令族错配。"""

        if not isinstance(self.command_family, LocalCommandFamilyV1):
            raise LocalLauncherContractError("command_family 不在固定集合")
        if not 0 < len(self.arguments) <= _MAX_ARGUMENT_COUNT:
            raise LocalLauncherContractError("arguments 数量无效")
        encoded_size = 0
        for argument in self.arguments:
            if not isinstance(argument, str) or not argument or "\x00" in argument:
                raise LocalLauncherContractError("arguments 含无效成员")
            encoded_size += len(argument.encode("utf-8", errors="strict"))
        if encoded_size > _MAX_ARGUMENT_BYTES:
            raise LocalLauncherContractError("arguments 超过固定容量")
        if not isinstance(self.invocation_canonical_bytes, bytes) or not self.invocation_canonical_bytes:
            raise LocalLauncherContractError("invocation_canonical_bytes 无效")
        state_change = self.command_family is LocalCommandFamilyV1.ADMINISTRATIVE_STATE_CHANGE
        if state_change != isinstance(self.administrative_request_bytes, bytes):
            raise LocalLauncherContractError("请求文件与命令族不一致")
        if self.management_follow_up is not None and (
            not state_change or not isinstance(self.management_follow_up, ManagementFollowUpV1)
        ):
            raise LocalLauncherContractError("management follow-up 与命令族不一致")
        if isinstance(self.administrative_request_bytes, bytes) and not self.administrative_request_bytes:
            raise LocalLauncherContractError("行政请求不能为空")
        internal_command, internal_task_set = _parse_internal_schedule_identity_v1(
            self.command_family,
            self.arguments,
            self.invocation_canonical_bytes,
        )
        object.__setattr__(self, "_internal_command", internal_command)
        object.__setattr__(self, "_internal_task_set", internal_task_set)

    @property
    def processing_operation_ref(self) -> str | None:
        """返回固定处理命令末尾的操作引用，供 broker 绑定和阶段观察共用。"""
        if self.command_family in {
            LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING,
            LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING,
        }:
            return _require_uuidv7(self.arguments[-1], field_name="operation_ref")
        return None

    @property
    def internal_command(self) -> InternalControlCommandV1 | None:
        """返回从规范调用 identity 闭集解析出的内部调度命令；非调度计划返回空值。"""

        return self._internal_command

    @property
    def uses_import_control_slot(self) -> bool:
        """导入、到期扫描和删除协调器各自租用一个受限控制地址。"""
        return (self.command_family is LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING
                or self.internal_task_set is InternalDueTaskSetV1.DELETION
                or self.internal_command is InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE)

    @property
    def internal_task_set(self) -> InternalDueTaskSetV1 | None:
        """返回从规范调用 identity 闭集解析出的 due 任务集合；其他计划返回空值。"""

        return self._internal_task_set

    @property
    def invocation_digest(self) -> str:
        """返回容器用于绑定实际类型化调用的语义摘要。

        返回:
            str: 返回一次启动调用规范参数的 SHA-256 摘要。
        """

        return _sha256_text(self.invocation_canonical_bytes)

    @property
    def request_digest(self) -> str | None:
        """仅对行政状态变更返回固定请求文件摘要。

        返回:
            str | None: 返回用于幂等与重放检测的请求 SHA-256 摘要。
        """

        request = self.administrative_request_bytes
        return None if request is None else _sha256_text(request)

    @property
    def maximum_runtime_seconds(self) -> int:
        """控制进程覆盖既有业务期限和收尾，不把短期认证凭据的有效期当成任务期限。

        维护轮次在领取窗口末尾仍可领取一个任务，外层需容纳它的完整期限及独立观察收尾。
        这里不延长任何已领取任务的期限，也不接收请求提供的超时值。
        """
        cleanup = ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1
        if self.command_family is LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING:
            return IMPORT_OPERATION_DEADLINE_SECONDS_V1 + cleanup
        if self.command_family is LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING:
            return KnowledgeVersionBuildProcessingRequestV1.MAXIMUM_RUNTIME_SECONDS + cleanup
        if self.internal_command is InternalControlCommandV1.RUN_DUE:
            task_set = self.internal_task_set
            if not isinstance(task_set, InternalDueTaskSetV1):
                raise LocalLauncherContractError("run-due 计划缺少类型化任务集合")
            return 2 * (task_profile_runtime_seconds_v1(task_set.task_type) + cleanup)
        if self.internal_command in {
            InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE,
        }:
            return 2 * (task_profile_runtime_seconds_v1(OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH) + cleanup)
        return 900


@dataclass(frozen=True, slots=True)
class VerifiedRuntimeBindingRecordV1:
    """注册探针已按当前版本、输入、TTL 和真实证据复核的最小可接受结果。"""

    binding_id: str
    record_digest: str
    evidence: Mapping[str, object]

    def __post_init__(self) -> None:
        """冻结已接受的结果，防止验证后由调用方改写证据。"""

        if not isinstance(self.binding_id, str) or not self.binding_id:
            raise LocalLauncherContractError("binding_id 无效")
        _require_sha256(self.record_digest, field_name="record_digest")
        if not isinstance(self.evidence, Mapping):
            raise LocalLauncherContractError("evidence 必须为对象")
        object.__setattr__(self, "evidence", MappingProxyType(dict(self.evidence)))

    def require_sha256_evidence(self, field_name: str) -> str:
        """读取一个已经由注册探针核验并接受的 SHA-256 证据字段。

        参数:
            field_name（str）表示错误信息和记录中使用的固定字段名称。

        返回:
            str: 返回经格式与范围校验后的规范值；无效输入以领域错误拒绝。
        """

        value = self.evidence.get(field_name)
        return _require_sha256(value, field_name=field_name)


@dataclass(frozen=True, slots=True)
class LauncherContextV1:
    """宿主单写并由 kbctl 容器独立重新读取和核对的精确 launcher context。"""

    invocation_ref: str
    caller_uid: int
    command_family: LocalCommandFamilyV1
    invocation_digest: str
    request_digest: str | None
    candidate_lock_digest: str
    version_manifest_digest: str
    launcher_binding_record_digest: str
    image_build_verification_record_digest: str
    image_manifest_digest: str
    database_migration_binding_digest: str | None
    created_at: datetime
    expires_at: datetime
    storage_capacity_profile: StorageCapacityProfileV1 = StorageCapacityProfileV1.PRODUCTION
    _record_digest: str = field(init=False, repr=False)
    _canonical_bytes: bytes = field(init=False, repr=False)
    binding_id: str = KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1
    schema_version: int = _SCHEMA_VERSION

    def __post_init__(self) -> None:
        """验证换绑所需的 UUIDv7、UID、摘要和短时有效区间。"""

        _require_uuidv7(self.invocation_ref, field_name="invocation_ref")
        if type(self.caller_uid) is not int or not 0 <= self.caller_uid <= _MAX_CALLER_UID:
            raise LocalLauncherContractError("caller_uid 无效")
        if not isinstance(self.command_family, LocalCommandFamilyV1):
            raise LocalLauncherContractError("command_family 无效")
        if not isinstance(self.storage_capacity_profile, StorageCapacityProfileV1):
            raise LocalLauncherContractError("storage_capacity_profile 无效")
        for name in (
            "invocation_digest",
            "candidate_lock_digest",
            "version_manifest_digest",
            "launcher_binding_record_digest",
            "image_build_verification_record_digest",
            "image_manifest_digest",
        ):
            _require_sha256(getattr(self, name), field_name=name)
        if self.request_digest is not None:
            _require_sha256(self.request_digest, field_name="request_digest")
        if (self.command_family is LocalCommandFamilyV1.ADMINISTRATIVE_STATE_CHANGE) != (
            self.request_digest is not None
        ):
            raise LocalLauncherContractError("request_digest 与命令族不一致")
        if (self.command_family is LocalCommandFamilyV1.DATABASE_MIGRATION) != (
            self.database_migration_binding_digest is not None
        ):
            raise LocalLauncherContractError("数据库迁移身份摘要与命令族不一致")
        if self.database_migration_binding_digest is not None:
            _require_sha256(
                self.database_migration_binding_digest,
                field_name="database_migration_binding_digest",
            )
        created_at = _require_utc(self.created_at, field_name="created_at")
        expires_at = _require_utc(self.expires_at, field_name="expires_at")
        if not created_at < expires_at or (expires_at - created_at).total_seconds() > 60:
            raise LocalLauncherContractError("launcher context 有效区间无效")
        if (
            self.binding_id != KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1
            or type(self.schema_version) is not int
            or self.schema_version != _SCHEMA_VERSION
        ):
            raise LocalLauncherContractError("launcher context 身份无效")
        body = self._body()
        record_digest = _sha256_text(canonical_json_bytes_v1(body))
        canonical_bytes = canonical_json_bytes_v1({**body, "record_digest": record_digest})
        object.__setattr__(self, "_record_digest", record_digest)
        object.__setattr__(self, "_canonical_bytes", canonical_bytes)

    @property
    def canonical_bytes(self) -> bytes:
        """返回构造时形成且带自校验摘要的严格 RFC 8785 单文件内容。

        返回:
            bytes: 返回字段顺序稳定、可直接参与摘要计算的规范字节。
        """

        return self._canonical_bytes

    @property
    def record_digest(self) -> str:
        """返回构造时对排除自身字段的 body 计算出的传输摘要。

        返回:
            str: 返回绑定规范记录全部身份字段的 SHA-256 摘要。
        """

        return self._record_digest

    def _body(self) -> dict[str, object]:
        """构造 record_digest 覆盖的固定 launcher context 对象。"""

        return {
            "schema_version": self.schema_version,
            "binding_id": self.binding_id,
            "invocation_ref": self.invocation_ref,
            "caller_uid": self.caller_uid,
            "storage_capacity_profile": self.storage_capacity_profile.value,
            "command_family": self.command_family.value,
            "invocation_digest": self.invocation_digest,
            "request_digest": self.request_digest,
            "candidate_lock_digest": self.candidate_lock_digest,
            "version_manifest_digest": self.version_manifest_digest,
            "launcher_binding_record_digest": self.launcher_binding_record_digest,
            "image_build_verification_record_digest": self.image_build_verification_record_digest,
            "image_manifest_digest": self.image_manifest_digest,
            "database_migration_binding_digest": self.database_migration_binding_digest,
            "created_at": _format_utc(self.created_at),
            "expires_at": _format_utc(self.expires_at),
        }


@dataclass(frozen=True, slots=True)
class OneShotBrokerRequestV1:
    """容器发往 invocation-scoped broker 的严格规范请求。"""

    launcher_invocation_ref: str
    sequence: int
    action_code: OneShotBrokerActionV1
    arguments: Mapping[str, object]
    schema_version: int = _SCHEMA_VERSION

    def __post_init__(self) -> None:
        """拒绝身份、序号、动作参数字段集合或 JSON 类型值不一致。"""

        _require_uuidv7(self.launcher_invocation_ref, field_name="launcher_invocation_ref")
        _require_uint(self.sequence, maximum=_MAX_UINT64, field_name="sequence")
        if not isinstance(self.action_code, OneShotBrokerActionV1):
            raise LocalLauncherContractError("action_code 不在 broker 允许动作列表中")
        if (
            type(self.schema_version) is not int
            or self.schema_version != _SCHEMA_VERSION
            or not isinstance(self.arguments, Mapping)
        ):
            raise LocalLauncherContractError("broker 请求身份无效")
        arguments = dict(self.arguments)
        expected_fields = _BROKER_ACTION_ARGUMENT_FIELDS[self.action_code]
        if self.action_code is OneShotBrokerActionV1.LAUNCH and set(arguments) == _DIRECT_LAUNCH_ARGUMENT_FIELDS:
            expected_fields = _DIRECT_LAUNCH_ARGUMENT_FIELDS
        if set(arguments) != expected_fields:
            raise LocalLauncherContractError("broker action arguments 字段不一致")
        _validate_broker_arguments(self.action_code, arguments)
        object.__setattr__(self, "arguments", MappingProxyType(arguments))

    @property
    def canonical_bytes(self) -> bytes:
        """返回可直接作为 RPC frame 内容的 RFC 8785 字节。

        返回:
            bytes: 返回字段顺序稳定、可直接参与摘要计算的规范字节。
        """

        return canonical_json_bytes_v1(
            {
                "schema_version": self.schema_version,
                "launcher_invocation_ref": self.launcher_invocation_ref,
                "sequence": self.sequence,
                "action_code": self.action_code.value,
                "arguments": dict(self.arguments),
            }
        )


@dataclass(frozen=True, slots=True)
class OneShotPreflightResultV1:
    """root broker 预检成功后返回的一次性 ticket 与锁定 profile 身份。"""

    dispatch_ticket: str
    task_code: str
    dispatch_mode: OneShotDispatchModeV1
    authenticated_peer_pid: int
    next_sequence: int
    producer_artifact_digest: str
    producer_profile_digest: str
    task_result_profile_id: str
    candidate_lock_digest: str
    version_manifest_digest: str
    profile_runtime_seconds: int
    host_boot_id: str | None
    preclaim_boottime_ns: int | None
    profile_deadline_boottime_ns: int | None

    def __post_init__(self) -> None:
        """首次执行必须生成一致的 host_boot_id、preclaim_boottime_ns、
        profile_deadline_boottime_ns；只读对账不得生成这三项新值。
        """

        if not isinstance(self.dispatch_ticket, str) or _DISPATCH_TICKET_TEXT.fullmatch(self.dispatch_ticket) is None:
            raise LocalLauncherContractError("dispatch_ticket 无效")
        _require_stable_id(self.task_code, field_name="task_code")
        if not isinstance(self.dispatch_mode, OneShotDispatchModeV1):
            raise LocalLauncherContractError("dispatch_mode 无效")
        _require_uint(self.authenticated_peer_pid, maximum=_MAX_UINT32, field_name="authenticated_peer_pid")
        _require_uint(self.next_sequence, maximum=_MAX_UINT64, field_name="next_sequence")
        for name in (
            "producer_artifact_digest",
            "producer_profile_digest",
            "candidate_lock_digest",
            "version_manifest_digest",
        ):
            _require_sha256(getattr(self, name), field_name=name)
        _require_stable_id(self.task_result_profile_id, field_name="task_result_profile_id")
        _require_uint(self.profile_runtime_seconds, maximum=_MAX_UINT32, field_name="profile_runtime_seconds")
        anchors = (self.host_boot_id, self.preclaim_boottime_ns, self.profile_deadline_boottime_ns)
        if self.dispatch_mode is OneShotDispatchModeV1.RECONCILE_ONLY:
            if anchors != (None, None, None):
                raise LocalLauncherContractError(
                    "reconcile_only 预检不得生成 host_boot_id、preclaim_boottime_ns 或 profile_deadline_boottime_ns"
                )
            return
        _require_uuid(self.host_boot_id, field_name="host_boot_id")
        preclaim = _require_uint(
            self.preclaim_boottime_ns,
            maximum=_MAX_UINT64,
            field_name="preclaim_boottime_ns",
            allow_zero=True,
        )
        deadline = _require_uint(
            self.profile_deadline_boottime_ns,
            maximum=_MAX_UINT64,
            field_name="profile_deadline_boottime_ns",
            allow_zero=True,
        )
        expected = preclaim + (self.profile_runtime_seconds + ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1) * 1_000_000_000
        if expected > _MAX_UINT64 or deadline != expected:
            raise LocalLauncherContractError("profile_deadline_boottime_ns 与 preclaim_boottime_ns 不一致")

    def to_json_object(self) -> dict[str, object]:
        """生成 broker 响应中的严格结果对象，uint64 统一为十进制文本。

        返回:
            dict[str, object]: 返回只含冻结字段且可直接规范 JSON 编码的对象。
        """

        return {
            "dispatch_ticket": self.dispatch_ticket,
            "task_code": self.task_code,
            "dispatch_mode": self.dispatch_mode.value,
            "authenticated_peer_pid": self.authenticated_peer_pid,
            "next_sequence": self.next_sequence,
            "producer_artifact_digest": self.producer_artifact_digest,
            "producer_profile_digest": self.producer_profile_digest,
            "task_result_profile_id": self.task_result_profile_id,
            "candidate_lock_digest": self.candidate_lock_digest,
            "version_manifest_digest": self.version_manifest_digest,
            "profile_runtime_seconds": self.profile_runtime_seconds,
            "host_boot_id": self.host_boot_id,
            "preclaim_boottime_ns": _optional_uint64_text(self.preclaim_boottime_ns),
            "profile_deadline_boottime_ns": _optional_uint64_text(self.profile_deadline_boottime_ns),
        }


@dataclass(frozen=True, slots=True, init=False)
class OneShotTaskInputV1:
    """已领取 outbox 行、知识合同基线和 launch ticket 的唯一规范任务输入。"""

    outbox_ref: str
    operation_ref: str
    attempt_count: int
    task_code: str
    candidate_lock_digest: str
    version_manifest_digest: str
    database_claimed_at: datetime
    host_boot_id: str
    preclaim_boottime_ns: int
    profile_deadline_boottime_ns: int
    _task_input_bytes: bytes
    _input_digest: str
    _canonical_bytes: bytes
    schema_version: int

    def __init__(
        self,
        *,
        outbox_ref: str,
        operation_ref: str,
        attempt_count: int,
        task_code: str,
        candidate_lock_digest: str,
        version_manifest_digest: str,
        database_claimed_at: datetime,
        host_boot_id: str,
        preclaim_boottime_ns: int,
        profile_deadline_boottime_ns: int,
        task_input: Mapping[str, object],
        schema_version: int = _SCHEMA_VERSION,
    ) -> None:
        """复制任务的固定字段记录并验证全部服务器身份，避免领取后被调用方改写。

        参数:
            outbox_ref（str）表示当前已领取 outbox 任务的 UUIDv7。
            operation_ref（str）表示该任务所属管理操作的 UUIDv7。
            attempt_count（int）表示当前任务已经发生的尝试次数，用于计算下一次处置。
            task_code（str）表示冻结工作者清单中的任务类型机器码。
            candidate_lock_digest（str）表示 ``candidate_lock_digest`` 对应制品或记录的预期 SHA-256 摘要。
            version_manifest_digest（str）表示 ``version_manifest_digest`` 对应制品或记录的预期 SHA-256 摘要。
            database_claimed_at（datetime）表示 ``database_claimed_at`` 对应事实发生的带时区 UTC 时刻。
            host_boot_id（str）表示启动工作进程时读取的 Linux 内核 boot ID UUID。
            preclaim_boottime_ns（int）表示 ``preclaim_boottime_ns`` 对应启动时钟上的纳秒值，禁止与墙上时钟混用。
            profile_deadline_boottime_ns（int）表示运行画像在启动时钟上的绝对截止纳秒值，
                禁止与墙上时钟混用。
            task_input（Mapping[str, object]）表示经身份摘要绑定、交给一次性工作者的输入记录。
            schema_version（int）表示记录声明且必须受当前实现支持的 schema 版本。
        """

        _require_uuidv7(outbox_ref, field_name="outbox_ref")
        _require_uuidv7(operation_ref, field_name="operation_ref")
        _require_uint(attempt_count, maximum=_MAX_UINT32, field_name="attempt_count")
        _require_stable_id(task_code, field_name="task_code")
        _require_sha256(candidate_lock_digest, field_name="candidate_lock_digest")
        _require_sha256(version_manifest_digest, field_name="version_manifest_digest")
        database_claimed_at = _require_utc(database_claimed_at, field_name="database_claimed_at")
        _require_uuid(host_boot_id, field_name="host_boot_id")
        preclaim_boottime_ns = _require_uint(
            preclaim_boottime_ns,
            maximum=_MAX_UINT64,
            field_name="preclaim_boottime_ns",
            allow_zero=True,
        )
        profile_deadline_boottime_ns = _require_uint(
            profile_deadline_boottime_ns,
            maximum=_MAX_UINT64,
            field_name="profile_deadline_boottime_ns",
            allow_zero=True,
        )
        if profile_deadline_boottime_ns <= preclaim_boottime_ns:
            raise LocalLauncherContractError("profile_deadline_boottime_ns 必须晚于 preclaim_boottime_ns")
        if (
            not isinstance(task_input, Mapping)
            or type(schema_version) is not int
            or schema_version != _SCHEMA_VERSION
        ):
            raise LocalLauncherContractError("task_input 身份无效")
        task_input_bytes = canonical_json_bytes_v1(dict(task_input))
        if not task_input_bytes.startswith(b"{"):
            raise LocalLauncherContractError("task_input 必须为对象")
        object.__setattr__(self, "outbox_ref", outbox_ref)
        object.__setattr__(self, "operation_ref", operation_ref)
        object.__setattr__(self, "attempt_count", attempt_count)
        object.__setattr__(self, "task_code", task_code)
        object.__setattr__(self, "candidate_lock_digest", candidate_lock_digest)
        object.__setattr__(self, "version_manifest_digest", version_manifest_digest)
        object.__setattr__(self, "database_claimed_at", database_claimed_at)
        object.__setattr__(self, "host_boot_id", host_boot_id)
        object.__setattr__(self, "preclaim_boottime_ns", preclaim_boottime_ns)
        object.__setattr__(self, "profile_deadline_boottime_ns", profile_deadline_boottime_ns)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "_task_input_bytes", task_input_bytes)
        body = self._body()
        input_digest = _sha256_text(canonical_json_bytes_v1(body))
        canonical_bytes = canonical_json_bytes_v1({**body, "input_digest": input_digest})
        object.__setattr__(self, "_input_digest", input_digest)
        object.__setattr__(self, "_canonical_bytes", canonical_bytes)

    def task_input_object(self) -> dict[str, object]:
        """返回任务 profile 验证器可独立消费的新对象。

        返回:
            dict[str, object]: 返回交给一次性工作者的闭合输入字段对象。
        """

        value = json.loads(self._task_input_bytes)
        if not isinstance(value, dict):
            raise LocalLauncherContractError("task_input 不是对象")
        return value

    @property
    def input_digest(self) -> str:
        """返回构造时覆盖完整任务输入并冻结的 SHA-256。

        返回:
            str: 返回绑定本次工作者输入的 SHA-256 摘要。
        """

        return self._input_digest

    @property
    def canonical_bytes(self) -> bytes:
        """返回构造时一次形成且带 input_digest 的不可变规范字节。

        返回:
            bytes: 返回字段顺序稳定、可直接参与摘要计算的规范字节。
        """

        return self._canonical_bytes

    def _body(self) -> dict[str, object]:
        """构造 input_digest 覆盖的十二字段服务器记录。"""

        return {
            "schema_version": self.schema_version,
            "outbox_ref": self.outbox_ref,
            "operation_ref": self.operation_ref,
            "attempt_count": self.attempt_count,
            "task_code": self.task_code,
            "candidate_lock_digest": self.candidate_lock_digest,
            "version_manifest_digest": self.version_manifest_digest,
            "database_claimed_at": _format_utc(self.database_claimed_at),
            "host_boot_id": self.host_boot_id,
            "preclaim_boottime_ns": str(self.preclaim_boottime_ns),
            "profile_deadline_boottime_ns": str(self.profile_deadline_boottime_ns),
            "task_input": self.task_input_object(),
        }


@dataclass(frozen=True, slots=True)
class OneShotRuntimeObservationV1:
    """broker 对容器、单调 deadline 与唯一任务结果文件的非业务观察。"""

    dispatch_ref: str
    task_code: str
    outbox_ref: str
    attempt_count: int
    container_id: str | None
    producer_artifact_digest: str
    producer_profile_digest: str
    candidate_lock_digest: str
    version_manifest_digest: str
    input_digest: str
    container_lifecycle_state: OneShotContainerLifecycleV1
    database_claimed_at: datetime
    host_boot_id: str
    preclaim_boottime_ns: int
    started_boottime_ns: int | None
    profile_deadline_boottime_ns: int
    deadline_state: OneShotDeadlineStateV1
    started_at: datetime | None
    completed_at: datetime | None
    exit_code: int | None
    producer_result_state: OneShotProducerResultStateV1
    observed_at: datetime

    def __post_init__(self) -> None:
        """核对容器 ID、时间和退出码；ABSENT 保留已核原容器身份。"""

        _require_sha256(self.dispatch_ref, field_name="dispatch_ref")
        _require_stable_id(self.task_code, field_name="task_code")
        _require_uuidv7(self.outbox_ref, field_name="outbox_ref")
        _require_uint(self.attempt_count, maximum=_MAX_UINT32, field_name="attempt_count")
        if not isinstance(self.container_lifecycle_state, OneShotContainerLifecycleV1):
            raise LocalLauncherContractError("container_lifecycle_state 无效")
        needs_container = self.container_lifecycle_state in {
            OneShotContainerLifecycleV1.CREATED,
            OneShotContainerLifecycleV1.RUNNING,
            OneShotContainerLifecycleV1.EXITED,
            OneShotContainerLifecycleV1.ABSENT,
        }
        if needs_container is not (
            isinstance(self.container_id, str) and _CONTAINER_ID_TEXT.fullmatch(self.container_id) is not None
        ):
            raise LocalLauncherContractError("container_id 与生命周期不一致")
        for name in ("producer_artifact_digest", "producer_profile_digest", "candidate_lock_digest",
                     "version_manifest_digest", "input_digest"):
            _require_sha256(getattr(self, name), field_name=name)
        _require_utc(self.database_claimed_at, field_name="database_claimed_at")
        _require_uuid(self.host_boot_id, field_name="host_boot_id")
        preclaim = _require_uint(
            self.preclaim_boottime_ns,
            maximum=_MAX_UINT64,
            field_name="preclaim_boottime_ns",
            allow_zero=True,
        )
        deadline = _require_uint(
            self.profile_deadline_boottime_ns,
            maximum=_MAX_UINT64,
            field_name="profile_deadline_boottime_ns",
            allow_zero=True,
        )
        if deadline <= preclaim:
            raise LocalLauncherContractError("observation deadline 无效")
        if self.started_boottime_ns is not None:
            started_boottime = _require_uint(
                self.started_boottime_ns,
                maximum=_MAX_UINT64,
                field_name="started_boottime_ns",
                allow_zero=True,
            )
            if not preclaim <= started_boottime <= deadline:
                raise LocalLauncherContractError("started_boottime_ns 越界")
        if not isinstance(self.deadline_state, OneShotDeadlineStateV1):
            raise LocalLauncherContractError("deadline_state 无效")
        for name in ("started_at", "completed_at"):
            value = getattr(self, name)
            if value is not None:
                _require_utc(value, field_name=name)
        if self.container_lifecycle_state is OneShotContainerLifecycleV1.EXITED:
            if type(self.exit_code) is not int or not 0 <= self.exit_code <= 255 or self.completed_at is None:
                raise LocalLauncherContractError("exited observation 缺少诊断字段")
        elif self.exit_code is not None:
            raise LocalLauncherContractError("非 exited observation 不得携带退出码")
        if not isinstance(self.producer_result_state, OneShotProducerResultStateV1):
            raise LocalLauncherContractError("producer_result_state 无效")
        _require_utc(self.observed_at, field_name="observed_at")

    def to_json_object(self) -> dict[str, object]:
        """生成不含任务结果字节或业务判断的 RPC 观察对象。

        返回:
            dict[str, object]: 返回只含冻结字段且可直接规范 JSON 编码的对象。
        """

        return {
            "dispatch_ref": self.dispatch_ref,
            "task_code": self.task_code,
            "outbox_ref": self.outbox_ref,
            "attempt_count": self.attempt_count,
            "container_id": self.container_id,
            "producer_artifact_digest": self.producer_artifact_digest,
            "producer_profile_digest": self.producer_profile_digest,
            "candidate_lock_digest": self.candidate_lock_digest,
            "version_manifest_digest": self.version_manifest_digest,
            "input_digest": self.input_digest,
            "container_lifecycle_state": self.container_lifecycle_state.value,
            "database_claimed_at": _format_utc(self.database_claimed_at),
            "host_boot_id": self.host_boot_id,
            "preclaim_boottime_ns": str(self.preclaim_boottime_ns),
            "started_boottime_ns": _optional_uint64_text(self.started_boottime_ns),
            "profile_deadline_boottime_ns": str(self.profile_deadline_boottime_ns),
            "deadline_state": self.deadline_state.value,
            "started_at": _optional_utc_text(self.started_at),
            "completed_at": _optional_utc_text(self.completed_at),
            "exit_code": self.exit_code,
            "producer_result_state": self.producer_result_state.value,
            "observed_at": _format_utc(self.observed_at),
        }


def parse_one_shot_broker_request_v1(payload: bytes, *, maximum_bytes: int = 65_536) -> OneShotBrokerRequestV1:
    """解析 broker frame 并拒绝重复键、未知字段和非规范等价 JSON。

    参数:
        payload（bytes）表示待解析、规范化并做字段闭包校验的原始载荷。
        maximum_bytes（int）表示本次读取或解析绝不允许超过的字节上限。

    返回:
        OneShotBrokerRequestV1: 返回通过动作字段闭包、序号和身份摘要校验的 broker 请求。
    """

    document = _decode_canonical_object(payload, maximum_bytes=maximum_bytes, label="broker request")
    if set(document) != _BROKER_REQUEST_FIELDS:
        raise LocalLauncherContractError("broker request 字段不一致")
    try:
        request = OneShotBrokerRequestV1(
            launcher_invocation_ref=_required_text(document, "launcher_invocation_ref"),
            sequence=_required_int(document, "sequence"),
            action_code=OneShotBrokerActionV1(_required_text(document, "action_code")),
            arguments=_required_mapping(document, "arguments"),
            schema_version=_required_int(document, "schema_version"),
        )
    except (TypeError, ValueError):
        raise LocalLauncherContractError("broker request 字段值无效") from None
    if not hmac.compare_digest(payload, request.canonical_bytes):
        raise LocalLauncherContractError("broker request 不是规范字节")
    return request


def maximum_one_shot_task_input_size_v1(*, task_code: str, task_input: Mapping[str, object]) -> int:
    """计算尚未领取任务的完整宿主一次性任务输入 JSON 的最大字节数；占位字符只计长度，绝不返回或认证任务。

    参数:
        task_code（str）表示已经登记的固定一次性任务代码。
        task_input（Mapping[str, object]）表示传输时必须逐字保留的完整任务载荷。

    返回:
        int: 按 UUID、摘要、UTC 六微秒时间与合法最大整数长度包裹后的总字节上界。
    """
    _require_stable_id(task_code, field_name="task_code")
    sizing = {
        "schema_version": 1,
        "outbox_ref": "x" * 36, "operation_ref": "x" * 36, "attempt_count": _MAX_UINT32,
        "task_code": task_code, "candidate_lock_digest": "x" * 71, "version_manifest_digest": "x" * 71,
        "database_claimed_at": "x" * 27, "host_boot_id": "x" * 36,
        "preclaim_boottime_ns": str(_MAX_UINT64), "profile_deadline_boottime_ns": str(_MAX_UINT64),
        "task_input": dict(task_input), "input_digest": "x" * 71,
    }
    if set(sizing) != _TASK_INPUT_FIELDS:
        raise LocalLauncherContractError("task input sizing fields changed")
    return len(canonical_json_bytes_v1(sizing))


def parse_one_shot_task_input_v1(payload: bytes, *, maximum_bytes: int = 1_048_576) -> OneShotTaskInputV1:
    """从只读 SCM_RIGHTS 文件描述符内容重建并校验任务输入摘要。

    参数:
        payload（bytes）表示待解析、规范化并做字段闭包校验的原始载荷。
        maximum_bytes（int）表示本次读取或解析绝不允许超过的字节上限。

    返回:
        OneShotTaskInputV1: 返回通过任务画像、数据库时间和规范载荷摘要校验的密封输入。
    """

    document = _decode_canonical_object(payload, maximum_bytes=maximum_bytes, label="task input")
    if set(document) != _TASK_INPUT_FIELDS:
        raise LocalLauncherContractError("task input 字段不一致")
    try:
        value = OneShotTaskInputV1(
            outbox_ref=_required_text(document, "outbox_ref"),
            operation_ref=_required_text(document, "operation_ref"),
            attempt_count=_required_int(document, "attempt_count"),
            task_code=_required_text(document, "task_code"),
            candidate_lock_digest=_required_text(document, "candidate_lock_digest"),
            version_manifest_digest=_required_text(document, "version_manifest_digest"),
            database_claimed_at=_parse_utc(_required_text(document, "database_claimed_at")),
            host_boot_id=_required_text(document, "host_boot_id"),
            preclaim_boottime_ns=_parse_uint64_text(document.get("preclaim_boottime_ns")),
            profile_deadline_boottime_ns=_parse_uint64_text(document.get("profile_deadline_boottime_ns")),
            task_input=_required_mapping(document, "task_input"),
            schema_version=_required_int(document, "schema_version"),
        )
        supplied_digest = _required_text(document, "input_digest")
    except (TypeError, ValueError):
        raise LocalLauncherContractError("task input 字段值无效") from None
    if not hmac.compare_digest(supplied_digest, value.input_digest):
        raise LocalLauncherContractError("task input 摘要不一致")
    if not hmac.compare_digest(payload, value.canonical_bytes):
        raise LocalLauncherContractError("task input 不是规范字节")
    return value


def parse_launcher_context_v1(payload: bytes) -> LauncherContextV1:
    """解析固定只读上下文并拒绝重复键、字段值不一致和非规范等价 JSON。

    参数:
        payload（bytes）表示待解析、规范化并做字段闭包校验的原始载荷。

    返回:
        LauncherContextV1: 返回通过命令族、调用身份、版本基线和绑定摘要校验的启动上下文。
    """

    if not isinstance(payload, bytes) or not 0 < len(payload) <= _MAX_CONTEXT_BYTES:
        raise LocalLauncherContractError("launcher context 文件大小无效")
    try:
        document = json.loads(payload.decode("utf-8", errors="strict"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise LocalLauncherContractError("launcher context 不是严格 JSON") from None
    if not isinstance(document, Mapping) or set(document) != _CONTEXT_FIELDS:
        raise LocalLauncherContractError("launcher context 字段集合不一致")
    try:
        command_family = LocalCommandFamilyV1(_required_text(document, "command_family"))
        context = LauncherContextV1(
            invocation_ref=_required_text(document, "invocation_ref"),
            caller_uid=_required_int(document, "caller_uid"),
            storage_capacity_profile=StorageCapacityProfileV1(_required_text(document, "storage_capacity_profile")),
            command_family=command_family,
            invocation_digest=_required_text(document, "invocation_digest"),
            request_digest=_optional_text(document, "request_digest"),
            candidate_lock_digest=_required_text(document, "candidate_lock_digest"),
            version_manifest_digest=_required_text(document, "version_manifest_digest"),
            launcher_binding_record_digest=_required_text(document, "launcher_binding_record_digest"),
            image_build_verification_record_digest=_required_text(document, "image_build_verification_record_digest"),
            image_manifest_digest=_required_text(document, "image_manifest_digest"),
            database_migration_binding_digest=_optional_text(
                document,
                "database_migration_binding_digest",
            ),
            created_at=_parse_utc(_required_text(document, "created_at")),
            expires_at=_parse_utc(_required_text(document, "expires_at")),
            binding_id=_required_text(document, "binding_id"),
            schema_version=_required_int(document, "schema_version"),
        )
    except (TypeError, ValueError):
        raise LocalLauncherContractError("launcher context 字段值无效") from None
    supplied_digest = _required_text(document, "record_digest")
    if not hmac.compare_digest(supplied_digest, context.record_digest):
        raise LocalLauncherContractError("launcher context 摘要不一致")
    if not hmac.compare_digest(payload, context.canonical_bytes):
        raise LocalLauncherContractError("launcher context 不是规范字节")
    return context


def _validate_broker_arguments(action: OneShotBrokerActionV1, arguments: Mapping[str, object]) -> None:
    """按 action 核对字段类型，禁止调用方夹带路径、容器或宿主参数。"""

    if action is OneShotBrokerActionV1.RESOLVE_OPERATION_AUTHORITY:
        _require_uuidv7(arguments.get("operation_ref"), field_name="operation_ref")
        _require_sha256(arguments.get("request_digest"), field_name="request_digest")
        return
    if action is OneShotBrokerActionV1.DEFER_BUILD_WAKE:
        _require_uuidv7(arguments.get("operation_ref"), field_name="operation_ref")
        return
    if action is OneShotBrokerActionV1.ACK_BUILD_WAKE:
        _require_uuidv7(arguments.get("operation_ref"), field_name="operation_ref")
        if arguments.get("operation_state") not in {"succeeded", "failed_retryable", "failed_terminal"}:
            raise LocalLauncherContractError("operation_state 无效")
        return
    if action is OneShotBrokerActionV1.PREFLIGHT:
        try:
            OneShotDispatchModeV1(_required_text(arguments, "dispatch_mode"))
        except ValueError:
            raise LocalLauncherContractError("dispatch_mode 无效") from None
        _require_stable_id(arguments.get("task_code"), field_name="task_code")
        return
    if action is OneShotBrokerActionV1.AUTHORITATIVE_OBSERVE:
        _require_uuidv7(arguments.get("outbox_ref"), field_name="outbox_ref")
        _require_uuidv7(arguments.get("operation_ref"), field_name="operation_ref")
        _require_uint(arguments.get("attempt_count"), maximum=_MAX_UINT32, field_name="attempt_count")
        _require_stable_id(arguments.get("task_code"), field_name="task_code")
        _require_sha256(arguments.get("task_input_digest"), field_name="task_input_digest")
        _require_sha256(arguments.get("producer_profile_digest"), field_name="producer_profile_digest")
        _require_stable_id(
            arguments.get("task_result_profile_id"),
            field_name="task_result_profile_id",
        )
        _require_sha256(
            arguments.get("result_field_names_digest"),
            field_name="result_field_names_digest",
        )
        return
    if action is OneShotBrokerActionV1.VERIFY_CAS_PRODUCER_ABSENCE:
        CasProducerIdentityV1.from_object(arguments.get("inspection"))
        return
    if action is OneShotBrokerActionV1.VERIFY_COMPLETED_CAS_RECLAIM:
        CasReclaimTerminalInspectionV1.from_object(arguments.get("inspection"))
        return
    ticket = arguments.get("dispatch_ticket")
    if not isinstance(ticket, str) or _DISPATCH_TICKET_TEXT.fullmatch(ticket) is None:
        raise LocalLauncherContractError("dispatch_ticket 无效")
    if action is OneShotBrokerActionV1.INSPECT_TASK_RESIDUAL:
        return
    if action is OneShotBrokerActionV1.LAUNCH and set(arguments) == _DIRECT_LAUNCH_ARGUMENT_FIELDS:
        _require_uuidv7(arguments.get("operation_ref"), field_name="operation_ref")
        _require_sha256(arguments.get("input_digest"), field_name="input_digest")
        return
    _require_uint(
        arguments.get("attempt_count"),
        maximum=_MAX_UINT32,
        field_name="attempt_count",
        allow_zero=action is OneShotBrokerActionV1.VERIFY_DELETION_CLAIM,
    )
    _require_uuidv7(arguments.get("outbox_ref"), field_name="outbox_ref")
    if action in {
        OneShotBrokerActionV1.LAUNCH,
        OneShotBrokerActionV1.BIND_TASK_RECONCILE,
        OneShotBrokerActionV1.DIAGNOSE_TASK,
        OneShotBrokerActionV1.VERIFY_DELETION_CLAIM,
    }:
        _require_uuidv7(arguments.get("operation_ref"), field_name="operation_ref")
        _require_sha256(arguments.get("input_digest"), field_name="input_digest")


def _decode_canonical_object(payload: bytes, *, maximum_bytes: int, label: str) -> dict[str, object]:
    """有界解析严格 UTF-8 JSON 对象；规范字节由具体类型重建后复核。"""

    if (
        not isinstance(payload, bytes)
        or type(maximum_bytes) is not int
        or maximum_bytes <= 0
        or not 0 < len(payload) <= maximum_bytes
    ):
        raise LocalLauncherContractError(f"{label} 大小无效")
    try:
        value = json.loads(payload.decode("utf-8", errors="strict"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise LocalLauncherContractError(f"{label} 不是严格 JSON") from None
    if not isinstance(value, dict):
        raise LocalLauncherContractError(f"{label} 不是对象")
    return value


def _required_mapping(document: Mapping[str, object], field_name: str) -> Mapping[str, object]:
    """读取键均为非空文本的 JSON 对象。"""

    value = document.get(field_name)
    if not isinstance(value, Mapping) or any(not isinstance(key, str) or not key for key in value):
        raise LocalLauncherContractError(f"{field_name} 无效")
    return value


def _require_stable_id(value: object, *, field_name: str) -> str:
    """读取不含路径分隔符的固定小写机器标识。"""

    if not isinstance(value, str) or _STABLE_ID_TEXT.fullmatch(value) is None:
        raise LocalLauncherContractError(f"{field_name} 不是 stable id")
    return value


def _require_uint(
    value: object,
    *,
    maximum: int,
    field_name: str,
    allow_zero: bool = False,
) -> int:
    """读取严格 JSON/Python 整数，显式拒绝 bool、负数和上界溢出。"""

    minimum = 0 if allow_zero else 1
    if type(value) is not int or not minimum <= value <= maximum:
        raise LocalLauncherContractError(f"{field_name} 不是允许的无符号整数")
    return value


def _require_uuid(value: object, *, field_name: str) -> str:
    """读取规范小写 UUID；宿主 boot_id 不限制具体版本。"""

    if not isinstance(value, str):
        raise LocalLauncherContractError(f"{field_name} 不是 UUID")
    try:
        parsed = UUID(value)
    except ValueError:
        raise LocalLauncherContractError(f"{field_name} 不是 UUID") from None
    if str(parsed) != value:
        raise LocalLauncherContractError(f"{field_name} 不是规范 UUID")
    return value


def _parse_uint64_text(value: object) -> int:
    """解析无前导零的 uint64 十进制文本。"""

    if not isinstance(value, str) or _UINT64_TEXT.fullmatch(value) is None:
        raise LocalLauncherContractError("uint64 文本无效")
    parsed = int(value)
    if parsed > _MAX_UINT64:
        raise LocalLauncherContractError("uint64 文本溢出")
    return parsed


def _optional_uint64_text(value: int | None) -> str | None:
    """将可选内部单调时钟整数转换为规范十进制文本。"""

    if value is None:
        return None
    return str(_require_uint(value, maximum=_MAX_UINT64, field_name="uint64", allow_zero=True))


def _optional_utc_text(value: datetime | None) -> str | None:
    """将可选 UTC 诊断时间转换为固定文本。"""

    return None if value is None else _format_utc(value)


def _sha256_text(payload: bytes) -> str:
    """返回固定小写 SHA-256 文本。"""

    return "sha256:" + sha256(payload).hexdigest()


def _require_sha256(value: object, *, field_name: str) -> str:
    """返回严格 SHA-256 文本。"""

    if not isinstance(value, str) or _SHA256_TEXT.fullmatch(value) is None:
        raise LocalLauncherContractError(f"{field_name} 不是 SHA-256")
    return value


def _require_uuidv7(value: object, *, field_name: str) -> str:
    """返回规范小写 UUIDv7 文本。"""

    if not isinstance(value, str):
        raise LocalLauncherContractError(f"{field_name} 不是 UUIDv7")
    try:
        parsed = UUID(value)
    except ValueError:
        raise LocalLauncherContractError(f"{field_name} 不是 UUIDv7") from None
    if parsed.version != 7 or str(parsed) != value:
        raise LocalLauncherContractError(f"{field_name} 不是规范 UUIDv7")
    return value


def _require_utc(value: object, *, field_name: str) -> datetime:
    """返回 UTC aware datetime 并拒绝其他时区固定字段集。"""

    if not isinstance(value, datetime) or value.tzinfo is not UTC:
        raise LocalLauncherContractError(f"{field_name} 必须为 UTC")
    return value


def _format_utc(value: datetime) -> str:
    """将已验证时间格式化为固定六位小数 UTC 文本。"""

    return _require_utc(value, field_name="timestamp").strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_utc(value: str) -> datetime:
    """解析固定六位小数 UTC 文本。"""

    if _UTC_TEXT.fullmatch(value) is None:
        raise LocalLauncherContractError("时间格式无效")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """拒绝 JSON 重复键。"""

    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise LocalLauncherContractError("launcher context 包含重复字段")
        result[key] = value
    return result


def _required_text(document: Mapping[str, object], field_name: str) -> str:
    """读取非空文本字段。"""

    value = document.get(field_name)
    if not isinstance(value, str) or not value:
        raise LocalLauncherContractError(f"{field_name} 无效")
    return value


def _optional_text(document: Mapping[str, object], field_name: str) -> str | None:
    """读取 null 或非空文本字段。"""

    value = document.get(field_name)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise LocalLauncherContractError(f"{field_name} 无效")
    return value


def _required_int(document: Mapping[str, object], field_name: str) -> int:
    """读取 JSON integer，显式拒绝 bool。"""

    value = document.get(field_name)
    if type(value) is not int:
        raise LocalLauncherContractError(f"{field_name} 无效")
    return value
