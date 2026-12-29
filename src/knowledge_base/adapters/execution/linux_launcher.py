"""实现 root 本机启动器的稳定文件、验证记录和 Docker 一次性运行边界。

本 adapter 不决定命令权限，也不解析公开 argv。调用者必须提供注册探针的当前重算
结果；缺少探针、验证记录、唯一镜像或 Secret 时均失败关闭，绝不把记录自述当作通过。
"""

from __future__ import annotations

import array
import errno
import hmac
import json
import os
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final, Never, Protocol
from uuid import UUID

if TYPE_CHECKING or os.name == "posix":
    import fcntl
    import grp
    import pwd

from agent_contracts.deployment.oci import (
    ContainerImageIdentityError,
    LocalLinuxAmd64ImageLockV1,
    select_local_immutable_reference_v1,
    verify_local_linux_amd64_image_v1,
)
from agent_contracts.deployment.runtime_layout import (
    CONTAINER_SECRET_ROOT_PATH,
    HOST_BUSCTL_EXECUTABLE_PATH,
    HOST_CONTROL_SECURE_PATH_V1,
    HOST_DOCKER_EXECUTABLE_PATH,
    HOST_PYTHON312_EXECUTABLE_PATH,
    HOST_SUDO_EXECUTABLE_PATH,
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
    KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1,
    KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1,
    KNOWLEDGE_KBCTL_CONTAINER_USER_V1,
    KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH,
    KNOWLEDGE_KBCTL_LAUNCH_PATH,
    KNOWLEDGE_KBCTL_REQUEST_ROOT_PATH,
    KNOWLEDGE_KBCTL_UID_V1,
    KNOWLEDGE_MAINTENANCE_UID_V1,
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1,
    KNOWLEDGE_MODEL_ROOT_PATH,
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    KNOWLEDGE_SERVICE_GID_V1,
    KNOWLEDGE_SERVICE_GROUP_NAME_V1,
    KNOWLEDGE_STATIC_SECRET_ROOT_PATH,
    KNOWLEDGE_TASK_BROKER_ROOT_PATH,
    KNOWLEDGE_TASK_RESULT_ROOT_PATH,
    KNOWLEDGE_VERSION_BASELINE_RUNTIME_PATH,
    SYSTEMD_UNIT_ROOT_PATH,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    require_uuidv7_v1,
)
from agent_contracts.observability.failure_location import write_failure_location_v1
from host_filesystem.file_identity import (
    is_host_absolute_path_v1,
    read_exact_regular_file_v1,
    same_file_snapshot_v1,
    validate_exact_regular_stat_v1,
)
from host_filesystem.trusted_posix_path import (
    TrustedRootDirectoryV1,
    open_trusted_root_parent_v1,
    read_trusted_root_regular_v1,
    verify_trusted_root_directory_v1,
)
from knowledge_base.adapters.execution.container_policy import (
    LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1,
    LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1,
)
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.adapters.execution.root_tmpfs import require_root_tmpfs_directory_v1
from knowledge_base.adapters.filesystem.version_baseline import (
    KnowledgeContractBaselineError,
    read_runtime_version_baseline_record_v1,
)
from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    parse_import_build_worker_input_v1,
)
from knowledge_base.domain.execution.execution_output import AttachedControlOutputV1
from knowledge_base.domain.execution.local_launcher import (
    LAUNCHER_CONTEXT_TARGET_V1,
    LAUNCHER_HOST_BROKER_TARGET_V1,
    LAUNCHER_REQUEST_TARGET_V1,
    LAUNCHER_SERVICE_ENDPOINTS_TARGET_V1,
    LauncherContextV1,
    LocalCommandFamilyV1,
    LocalCommandPlanV1,
    LocalLauncherContractError,
    LocalLauncherFailure,
    ManagementFollowUpV1,
    OneShotBrokerActionV1,
    OneShotBrokerRequestV1,
    OneShotContainerLifecycleV1,
    OneShotDirectTaskTypeV1,
    OneShotDispatchModeV1,
    OneShotPreflightResultV1,
    OneShotProducerResultStateV1,
    OneShotProducerTaskTypeV1,
    OneShotRuntimeObservationV1,
    OneShotTaskInputV1,
    VerifiedRuntimeBindingRecordV1,
    one_shot_dispatch_ref_v1,
    one_shot_launch_argument_fields_v1,
    one_shot_readback_is_ready_v1,
    parse_launcher_context_v1,
    parse_one_shot_broker_request_v1,
    parse_one_shot_producer_task_type_v1,
    parse_one_shot_task_input_v1,
)
from knowledge_base.domain.execution.one_shot_observation import (
    parse_authoritative_observation_record_v1,
    task_result_field_names_digest_v1,
)
from knowledge_base.domain.execution.service_endpoints import ImportProcessingSlotV1
from knowledge_base.domain.execution.task_diagnostic import (
    TASK_DIAGNOSTIC_TYPES_V1,
    TaskDiagnosticRequestV1,
    require_task_diagnostic_observation_v1,
)
from knowledge_base.domain.execution.task_result import require_producer_result_profile_v1
from knowledge_base.domain.foundation.content import TokenizerRuntimeBindingV1
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.cas_reclaim import CasProducerIdentityV1, CasReclaimTerminalInspectionV1
from knowledge_base.domain.governance.control import (
    AdministrativeProcessingKindV1,
    InternalDueTaskSetV1,
    KnowledgeVersionBuildProcessingRequestV1,
    is_direct_root_due_command_v1,
)
from knowledge_base.domain.governance.deletion_claim import DeletionClaimInspectionV1
from knowledge_base.domain.governance.outbox import (
    ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1,
    OutboxTaskTypeV1,
    QdrantControlActionV1,
)
from knowledge_base.domain.import_processing.document_processing_runtime import DocumentProcessingArtifactIdentityV1
from knowledge_base.ports.local_launcher import (
    AuthenticatedLocalCallerV1,
    FrozenOneShotProducerRegistryPort,
    HostCallerFactsV1,
    KbctlContainerSpecV1,
    LauncherWorkspaceV1,
    LocalCallerSourceV1,
    OneShotAuthoritativeObservationSpecV1,
    OneShotBrokerExchangeResultV1,
    OneShotDirectHostLaunchSpecV1,
    OneShotHostLaunchSpecV1,
    OneShotHostObservationQueryV1,
    OneShotHostTaskEnginePort,
    OneShotProducerProfileV1,
    SealedCallerExecKernelPort,
    TaskDiagnosticSpecV1,
    direct_one_shot_server_labels_v1,
    one_shot_server_labels_v1,
)
from runtime_control.docker import (
    DockerBindMountV1,
    DockerClientEnvironmentV1,
    DockerContainerSpecV1,
    DockerEntrypointResolutionV1,
    DockerExecutorFailure,
    DockerNetworkPlanV1,
    DockerTmpfsModeV1,
    DockerTmpfsMountV1,
    DockerTmpfsOptionV1,
    DockerTmpfsTargetV1,
    PosixBoundedDockerExecutorV1,
)

_DOCKER: Final[Path] = Path(HOST_DOCKER_EXECUTABLE_PATH)
_SUDO: Final[Path] = Path(HOST_SUDO_EXECUTABLE_PATH)
_REQUEST_ROOT: Final[Path] = Path(KNOWLEDGE_KBCTL_REQUEST_ROOT_PATH)
_CONTEXT_ROOT: Final[Path] = Path(KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH)
_SECRET_TMPFS_ROOT: Final[Path] = Path(KNOWLEDGE_SECRET_TMPFS_ROOT_PATH)
_STATIC_SECRET_ROOT: Final[Path] = Path(KNOWLEDGE_STATIC_SECRET_ROOT_PATH)
_BASELINE_FILE: Final[Path] = Path(KNOWLEDGE_VERSION_BASELINE_RUNTIME_PATH)
_BROKER_ROOT: Final[Path] = Path(KNOWLEDGE_TASK_BROKER_ROOT_PATH)
_TASK_RESULT_ROOT: Final[Path] = Path(KNOWLEDGE_TASK_RESULT_ROOT_PATH)
_HOST_BOOT_ID_FILE: Final[Path] = Path("/proc/sys/kernel/random/boot_id")
_SECRET_TARGET_ROOT: Final[PurePosixPath] = CONTAINER_SECRET_ROOT_PATH
_SYSTEMCTL: Final[Path] = Path(HOST_SYSTEMCTL_EXECUTABLE_PATH)
_BUSCTL: Final[Path] = Path(HOST_BUSCTL_EXECUTABLE_PATH)
_LAUNCHER_PATH: Final[Path] = Path(KNOWLEDGE_KBCTL_LAUNCH_PATH)
_PYTHON_INTERPRETER: Final[Path] = Path(HOST_PYTHON312_EXECUTABLE_PATH)
_MAINTENANCE_UNIT: Final[str] = (
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + InternalDueTaskSetV1.QDRANT_CONTROL.unit_code + ".service"
)
_EXACT_LAUNCHER_PATH: Final[str] = HOST_CONTROL_SECURE_PATH_V1
_HANDOFF_FD: Final[int] = 3
_HANDOFF_NAME: Final[str] = "lyraflock-kb-launcher-handoff-v1"
_MAX_HANDOFF_BYTES: Final[int] = 4_096
_MAX_EXECUTABLE_BYTES: Final[int] = 134_217_728
_SUDO_OPERATOR_IDENTITY_CODE: Final[str] = "verified_sudo_parent_and_sudo_environment_posix_uid"
_MAINTENANCE_IDENTITY_CODE: Final[str] = (
    f"verified_host_caller_facts_then_uid_{KNOWLEDGE_MAINTENANCE_UID_V1}_gid_{KNOWLEDGE_SERVICE_GID_V1}"
)
_DIRECT_ROOT_IDENTITY_CODE: Final[str] = "verified_direct_root_exact_environment"

_ROOT_UID: Final[int] = 0
_ROOT_GID: Final[int] = 0
_ROOT_DIRECTORY_MODE: Final[int] = 0o700
_REQUEST_MODE: Final[int] = 0o440
_SECRET_MODE: Final[int] = 0o400
_TASK_RESULT_FILE_MODE: Final[int] = 0o400
_TASK_RESULT_DIRECTORY_MODE: Final[int] = 0o700
_BASELINE_MODE: Final[int] = 0o444
_MAX_TASK_RESULT_BYTES: Final[int] = 1_048_576
_MAX_CONTEXT_BYTES: Final[int] = 16_384
_MAX_REQUEST_BYTES: Final[int] = 65_536
_MAX_SECRET_BYTES: Final[int] = 65_536
_MAX_BROKER_FRAME_BYTES: Final[int] = 65_536
_MAX_TASK_INPUT_BYTES: Final[int] = 1_048_576
_BROKER_ACK_TIMEOUT_SECONDS: Final[int] = 5
_BROKER_PREFLIGHT_RESPONSE_BUDGET_SECONDS: Final[int] = 125
_BROKER_LAUNCH_RESPONSE_BUDGET_SECONDS: Final[int] = 245
_BROKER_CONTROL_RESPONSE_BUDGET_SECONDS: Final[int] = 125
_READ_CHUNK: Final[int] = 65_536

_CALLER_HANDOFF_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "caller_kind",
        "launcher_pid",
        "launcher_starttime_ticks",
        "parent_pid",
        "parent_starttime_ticks",
        "parent_executable_device",
        "parent_executable_inode",
        "parent_executable_digest",
        "boot_id",
        "launcher_digest",
        "sudo_uid",
        "sudo_gid",
        "sudo_user",
        "launcher_argv_digest",
        "record_digest",
    }
)

_SHA256_TEXT: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_CONTAINER_ID: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_SAFE_SECRET_ID: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_]{0,127}")
_UUIDV7_TEXT: Final[re.Pattern[str]] = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
_SYSTEMD_PROPERTY_FIELDS_V1: Final[tuple[str, ...]] = (
    "MainPID",
    "ControlGroup",
    "User",
    "Group",
    "SupplementaryGroups",
    "NoNewPrivileges",
    "Environment",
    "EnvironmentFiles",
    "FragmentPath",
    "DropInPaths",
)


class _LauncherExecutableV1(StrEnum):
    DOCKER = "docker"
    SYSTEMCTL = "systemctl"
    BUSCTL = "busctl"


@dataclass(frozen=True, slots=True)
class HostLauncherCommandV1:
    """启动器允许执行的一个固定宿主读取命令。"""

    executable: _LauncherExecutableV1
    binary: Path
    argv: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.binary, Path)
            or not is_host_absolute_path_v1(self.binary)
            or type(self.argv) is not tuple
            or not self.argv
            or self.argv[0] != os.fspath(self.binary)
            or any(
                not item or any(ord(character) < 0x20 or ord(character) == 0x7F for character in item)
                for item in self.argv
            )
        ):
            raise LocalLauncherFailure("launcher_runtime_failed")


def _launcher_docker_command_v1(docker_binary: Path, *arguments: str) -> HostLauncherCommandV1:
    """构造只读镜像清单或镜像身份核对命令。"""

    if (
        not isinstance(docker_binary, Path)
        or not is_host_absolute_path_v1(docker_binary)
        or len(arguments) < 2
        or arguments[0] != "image"
        or arguments[1] not in {"inspect", "ls"}
    ):
        raise LocalLauncherFailure("launcher_runtime_failed")
    return HostLauncherCommandV1(
        _LauncherExecutableV1.DOCKER,
        docker_binary,
        (os.fspath(docker_binary), *arguments),
    )


def _launcher_systemctl_command_v1(
    *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> HostLauncherCommandV1:
    """构造固定 unit 和固定属性集的 systemctl 读取命令。"""

    return HostLauncherCommandV1(
        _LauncherExecutableV1.SYSTEMCTL,
        _SYSTEMCTL,
        (
            os.fspath(_SYSTEMCTL),
            "show",
            (deployment_paths.systemd_unit(_MAINTENANCE_UNIT)),
            "--no-pager",
            *(f"--property={field}" for field in _SYSTEMD_PROPERTY_FIELDS_V1),
        ),
    )


def _launcher_management_start_command_v1(
    unit: str, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> HostLauncherCommandV1:
    """构造唯一允许唤醒的知识后台 systemd 单元命令。"""

    from knowledge_base.domain.governance.control import background_control_units_v1

    fixed_units = {(deployment_paths.systemd_unit(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1)) + item.unit_code + ".service"
                   for item in background_control_units_v1()}
    if unit not in fixed_units:
        prefix = next(
            (
                (deployment_paths.systemd_unit(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1)) + kind.template_unit_code
                for kind in AdministrativeProcessingKindV1
                if unit.startswith(
                    deployment_paths.systemd_unit(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1) + kind.template_unit_code
                )
            ),
            None,
        )
        if prefix is None or not unit.endswith(".service"):
            raise LocalLauncherFailure("management_followup_invalid")
        try:
            require_uuidv7_v1(unit[len(prefix):-len(".service")], field_name="operation_ref")
        except ValueError as error:
            raise LocalLauncherFailure("management_followup_invalid") from error
    return HostLauncherCommandV1(
        _LauncherExecutableV1.SYSTEMCTL,
        _SYSTEMCTL,
        (os.fspath(_SYSTEMCTL), "start", "--no-block", unit),
    )


def _launcher_environment_files_command_v1(
    *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> HostLauncherCommandV1:
    """读取 systemd 的原生空数组；部分 systemctl 版本会省略该空属性的文本行。"""
    return HostLauncherCommandV1(
        _LauncherExecutableV1.BUSCTL, _BUSCTL,
        (str(_BUSCTL), "--json=short", "get-property", "org.freedesktop.systemd1",
         "/org/freedesktop/systemd1/unit/" + "".join(
             char if char.isascii() and char.isalnum() else f"_{ord(char):02x}"
             for char in deployment_paths.systemd_unit(_MAINTENANCE_UNIT)),
         "org.freedesktop.systemd1.Service", "EnvironmentFiles"),
    )


class PosixLauncherContextReaderV1:
    """容器内只读上下文、请求、基线和端点固定挂载，不接受其他来源路径。"""

    def read_build_tokenizer(self) -> bytes:
        """稳定读取本控制调用独占的 0440 分词器绑定，不使用环境或备用路径。

        返回:
            bytes: 固定 UID/GID、单链接与前后身份核验通过的完整绑定。
        """
        return read_exact_regular_file_v1(
            Path(KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH),
            owner_uid=KNOWLEDGE_KBCTL_UID_V1,
            owner_gid=KNOWLEDGE_SERVICE_GID_V1,
            mode=KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1,
            maximum_bytes=_MAX_CONTEXT_BYTES,
        )

    def read_service_endpoints(self) -> bytes:
        """稳定读取 kbctl 同属主的固定 0440 端点文件。

        返回:
            bytes: 通过普通文件、单链接、权限和稳定身份检查的字节。
        """
        return read_exact_regular_file_v1(
            Path(LAUNCHER_SERVICE_ENDPOINTS_TARGET_V1),
            owner_uid=KNOWLEDGE_KBCTL_UID_V1,
            owner_gid=KNOWLEDGE_SERVICE_GID_V1,
            mode=KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1,
            maximum_bytes=_MAX_CONTEXT_BYTES,
        )

    def read_context(self) -> bytes:
        """读取 kbctl UID/GID 拥有的固定 0440 context 单文件。

        返回:
            bytes: 通过身份、大小与稳定读取核验的 context 内容。
        """

        return read_exact_regular_file_v1(
            Path(LAUNCHER_CONTEXT_TARGET_V1),
            owner_uid=KNOWLEDGE_KBCTL_UID_V1,
            owner_gid=KNOWLEDGE_SERVICE_GID_V1,
            mode=KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1,
            maximum_bytes=_MAX_CONTEXT_BYTES,
        )

    def read_request(self) -> bytes:
        """读取行政状态变更唯一允许的固定 0440 请求单文件。

        返回:
            bytes: 通过身份、大小与稳定读取核验的请求内容。
        """

        return read_exact_regular_file_v1(
            Path(LAUNCHER_REQUEST_TARGET_V1),
            owner_uid=KNOWLEDGE_KBCTL_UID_V1,
            owner_gid=KNOWLEDGE_SERVICE_GID_V1,
            mode=_REQUEST_MODE,
            maximum_bytes=_MAX_REQUEST_BYTES,
        )

    def read_baseline(self) -> KnowledgeContractBaselineV1:
        """复用唯一运行版本记录 reader，不从容器直接解析冻结来源。

        返回:
            KnowledgeContractBaselineV1: 已由运行版本真源核验的知识合同基线。
        """

        try:
            return read_runtime_version_baseline_record_v1()
        except (KnowledgeContractBaselineError, ValueError):
            raise LocalLauncherFailure("launcher_binding_unavailable") from None


@dataclass(slots=True)
class _BrokerTicketStateV1:
    """仅存于当前 root 进程的 ticket、profile 与动态实例绑定。"""

    preflight: OneShotPreflightResultV1
    profile: OneShotProducerProfileV1
    expires_boottime_ns: int
    bound_outbox_ref: str | None = None
    bound_attempt_count: int | None = None
    bound_container_id: str | None = None
    bound_launcher_invocation_ref: str | None = None
    task_input: OneShotTaskInputV1 | None = None
    direct_task_input: ImportBuildWorkerInputV1 | None = None
    launch_consumed: bool = False
    terminal_readback_observed: bool = False
    task_diagnostic_request: TaskDiagnosticRequestV1 | None = None
    deletion_claim: DeletionClaimInspectionV1 | None = None


def _ticket_has_complete_instance_binding_v1(ticket: _BrokerTicketStateV1) -> bool:
    """判断 ticket 是否已经绑定唯一旧/新实例的四项宿主身份。"""

    return (
        ticket.bound_outbox_ref is not None
        and ticket.bound_attempt_count is not None
        and ticket.bound_container_id is not None
        and ticket.bound_launcher_invocation_ref is not None
    )


def _ticket_is_unbound_v1(ticket: _BrokerTicketStateV1) -> bool:
    """只接受 reconcile 预检刚创建时的全空绑定，拒绝任何部分恢复。"""

    return (
        ticket.bound_outbox_ref is None
        and ticket.bound_attempt_count is None
        and ticket.bound_container_id is None
        and ticket.bound_launcher_invocation_ref is None
        and ticket.task_input is None
        and ticket.direct_task_input is None
        and not ticket.launch_consumed
    )


@dataclass(frozen=True, slots=True)
class _ProducerResultDescriptorV1:
    """发送给客户端期间仍由 broker 持有并复核的 producer 结果句柄。"""

    descriptor: int
    path: Path
    snapshot: os.stat_result
    directory: Path
    directory_snapshot: os.stat_result
    verify_directory: Callable[[], None]


@dataclass(frozen=True, slots=True)
class _SealedObservationDescriptorV1:
    """发送期间由宿主持有并在 ACK 后复核的只读四 seal memfd。"""

    descriptor: int
    snapshot: os.stat_result


_BrokerResponseDescriptorV1 = _ProducerResultDescriptorV1 | _SealedObservationDescriptorV1


class PosixInvocationScopedTaskBrokerFactoryV1:
    """以固定宿主根、候选 registry 和真实引擎构造同进程 broker。"""

    def __init__(
        self,
        *,
        registry: FrozenOneShotProducerRegistryPort,
        engine_factory: Callable[
            [str, KnowledgeContractBaselineV1, str, str, DocumentProcessingArtifactIdentityV1 | None],
            OneShotHostTaskEnginePort,
        ],
        socket_root: Path = _BROKER_ROOT,
        task_result_root: Path = _TASK_RESULT_ROOT,
        boot_id_file: Path = _HOST_BOOT_ID_FILE,
        boottime_ns: Callable[[], int] | None = None,
        deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    ) -> None:
        """测试只可替换完整绝对根与真实端口 factory，不接收 producer 配置。

        参数:
            registry（FrozenOneShotProducerRegistryPort）表示冻结的一次性任务生产者注册表。
            engine_factory（Callable[
                [str, KnowledgeContractBaselineV1, str, str, DocumentProcessingArtifactIdentityV1 | None],
                OneShotHostTaskEnginePort,
            ]）表示构造宿主任务引擎的固定工厂。
            socket_root（Path）表示 invocation socket 的绝对受管根。
            task_result_root（Path）表示一次性任务结果的绝对受管根。
            boot_id_file（Path）表示宿主 Linux boot ID 文件。
            boottime_ns（Callable[[], int] | None）表示仅供测试替换的启动时钟。
            deployment_paths（DeploymentPathsV1）表示启动前固定且持续持有的部署根，不能由 RPC 改写。
        """

        paths = (socket_root, task_result_root, boot_id_file)
        if any(not isinstance(path, Path) or not is_host_absolute_path_v1(path) for path in paths):
            raise ValueError("broker 宿主路径必须为绝对 Path")
        self._registry = registry
        self._engine_factory = engine_factory
        self._deployment_paths = deployment_paths
        self._socket_root = deployment_paths.host_path(socket_root)
        self._task_result_root = deployment_paths.host_path(task_result_root)
        self._boot_id_file = boot_id_file
        self._boottime_ns = boottime_ns or _clock_boottime_ns_v1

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
        processing_operation_ref: str | None = None,
    ) -> PosixInvocationScopedTaskBrokerV1:
        """为一份知识合同基线创建尚未监听的单 invocation broker。

        参数:
            maintenance_task_set（InternalDueTaskSetV1 | None）表示已认证维护命令选定的唯一任务集合；直接父工作为空。
            launcher_invocation_ref（str）表示唯一 launcher 调用引用。
            command_family（LocalCommandFamilyV1）表示调用允许的本机命令族。
            baseline（KnowledgeContractBaselineV1）表示该调用绑定的知识合同基线。
            project_image_reference（str）表示项目镜像的不可变引用。
            project_image_manifest_digest（str）表示项目镜像的清单摘要。
            document_processing_artifacts（DocumentProcessingArtifactIdentityV1 | None）表示可选的资料处理制品身份。

        返回:
            PosixInvocationScopedTaskBrokerV1: 尚未创建 socket 的调用级 broker。
        """

        engine = self._engine_factory(
            launcher_invocation_ref,
            baseline,
            project_image_reference,
            project_image_manifest_digest,
            document_processing_artifacts,
        )
        return PosixInvocationScopedTaskBrokerV1(
            launcher_invocation_ref=launcher_invocation_ref,
            command_family=command_family,
            baseline=baseline,
            registry=self._registry,
            engine=engine,
            socket_root=self._socket_root,
            task_result_root=self._task_result_root,
            boot_id_file=self._boot_id_file,
            boottime_ns=self._boottime_ns,
            deployment_paths=self._deployment_paths,
            maintenance_task_set=maintenance_task_set,
            processing_operation_ref=processing_operation_ref,
        )


class PosixInvocationScopedTaskBrokerV1:
    """以 AF_UNIX、SO_PEERCRED 和单调序号代理一次 kbctl 调用的宿主任务。"""

    def __init__(
        self,
        *,
        launcher_invocation_ref: str,
        command_family: LocalCommandFamilyV1,
        baseline: KnowledgeContractBaselineV1,
        registry: FrozenOneShotProducerRegistryPort,
        engine: OneShotHostTaskEnginePort,
        socket_root: Path,
        task_result_root: Path,
        boot_id_file: Path,
        boottime_ns: Callable[[], int],
        deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
        maintenance_task_set: InternalDueTaskSetV1 | None = None,
        processing_operation_ref: str | None = None,
    ) -> None:
        """绑定不可由 RPC 改写的 invocation、版本、registry 和引擎端口。

        参数:
            maintenance_task_set（InternalDueTaskSetV1 | None）表示已认证维护命令选定的唯一任务集合；直接父工作为空。
            launcher_invocation_ref（str）表示唯一 launcher 调用引用。
            command_family（LocalCommandFamilyV1）表示允许处理的命令族。
            baseline（KnowledgeContractBaselineV1）表示调用绑定的知识合同基线。
            registry（FrozenOneShotProducerRegistryPort）表示冻结任务生产者注册表。
            engine（OneShotHostTaskEnginePort）表示实际执行一次性任务的宿主引擎。
            socket_root（Path）表示 broker socket 的绝对受管根。
            task_result_root（Path）表示任务结果的绝对受管根。
            boot_id_file（Path）表示宿主 Linux boot ID 文件。
            boottime_ns（Callable[[], int]）表示读取宿主启动时间的时钟。
            deployment_paths（DeploymentPathsV1）表示 factory 传下的同一运行根能力；生产默认保持固定路径。
        """

        if _UUIDV7_TEXT.fullmatch(launcher_invocation_ref) is None:
            raise ValueError("launcher_invocation_ref 无效")
        if command_family not in {
            LocalCommandFamilyV1.INTERNAL_BACKUP_CONTROL,
            LocalCommandFamilyV1.INTERNAL_MAINTENANCE,
            LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING,
            LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING,
        }:
            raise ValueError("broker command_family 无效")
        if not isinstance(baseline, KnowledgeContractBaselineV1):
            raise ValueError("broker baseline 无效")
        self._launcher_invocation_ref = launcher_invocation_ref
        self._command_family = command_family
        if (command_family is LocalCommandFamilyV1.INTERNAL_MAINTENANCE) != isinstance(
            maintenance_task_set, InternalDueTaskSetV1
        ):
            raise ValueError("broker maintenance task set identity")
        self._maintenance_task_set = maintenance_task_set
        if processing_operation_ref is not None and _UUIDV7_TEXT.fullmatch(processing_operation_ref) is None:
            raise ValueError("broker processing operation identity")
        self._processing_operation_ref = processing_operation_ref
        self._processing_marker_generation = (
            engine.read_build_wake_generation(processing_operation_ref)
            if processing_operation_ref is not None else None
        )
        self._baseline = baseline
        self._registry = registry
        self._engine = engine
        self._deployment_paths = deployment_paths
        self._socket_root = deployment_paths.host_path(socket_root)
        self._task_result_root = deployment_paths.host_path(task_result_root)
        self._boot_id_file = boot_id_file
        self._boottime_ns = boottime_ns
        self._directory = self._socket_root / launcher_invocation_ref
        self._socket_path = self._directory / "broker.sock"
        self._socket_guard = ExitStack()
        self._socket_parent_fd: int | None = None
        self._socket_directory_fd: int | None = None
        self._listener: socket.socket | None = None
        self._active_connection: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._kbctl_container_id: str | None = None
        self._peer_pid: int | None = None
        self._next_sequence = 1
        self._tickets: dict[str, _BrokerTicketStateV1] = {}
        self._thread_failure: BaseException | None = None
        self._completed_build_operation_ref: str | None = None
        # 非空值表示该 ticket 已进入 create/start 边界但尚未完成精确清理。
        # 用 ticket 身份而非布尔值，避免另一个 reconcile 清理误消除活动实例的债务。
        self._cleanup_debt_ticket: str | None = None

    @property
    def socket_path(self) -> Path:
        """返回 invocation 目录中的唯一 socket 文件。

        返回:
            Path: 当前调用独占的 broker Unix socket 路径。
        """

        return self._socket_path

    def bind_kbctl_container(self, container_id: str) -> None:
        """启动容器前单次绑定完整 ID，拒绝短 ID、名称或二次换绑。

        参数:
            container_id（str）表示已创建 kbctl 容器的完整标识。
        """

        if _CONTAINER_ID.fullmatch(container_id) is None or self._kbctl_container_id is not None:
            raise LocalLauncherFailure("launcher_broker_binding_failed")
        self._kbctl_container_id = container_id

    @property
    def completed_build_operation_ref(self) -> str | None:
        """只在原构建工作器退出、规范证据发布和全部宿主收尾成功后提供一次调用内的通知。"""

        return self._completed_build_operation_ref

    def __enter__(self) -> PosixInvocationScopedTaskBrokerV1:
        """创建精确目录/socket，并由同一 root 进程启动服务线程。

        返回:
            PosixInvocationScopedTaskBrokerV1: 已监听当前调用 socket 的 broker。
        """

        if os.name != "posix" or os.geteuid() != 0 or not hasattr(socket, "SO_PEERCRED"):
            raise LocalLauncherFailure("launcher_broker_unavailable")
        try:
            self._deployment_paths.require_unchanged()
            _require_exact_directory(self._socket_root, owner_uid=0, owner_gid=KNOWLEDGE_SERVICE_GID_V1, mode=0o750)
            if self._command_family in {
                LocalCommandFamilyV1.INTERNAL_MAINTENANCE, LocalCommandFamilyV1.INTERNAL_BACKUP_CONTROL,
            }:
                # 并行的 outbox 执行器只恢复本队列。独立宿主维护负责 direct 实例。
                self._engine.reconcile_startup(
                    include_direct=self._maintenance_task_set not in {
                        InternalDueTaskSetV1.QDRANT_CONTROL, InternalDueTaskSetV1.DELETION,
                    },
                )
            elif self._processing_operation_ref is not None:
                self._engine.reconcile_direct_operation(self._processing_operation_ref)
            if self._deployment_paths.approved_root is None:
                os.mkdir(self._directory, 0o750)
                os.chown(self._directory, 0, KNOWLEDGE_SERVICE_GID_V1)
                os.chmod(self._directory, 0o750)
                bind_path = os.fspath(self._socket_path)
            else:
                parent, leaf = self._socket_guard.enter_context(
                    self._deployment_paths.open_host_parent(self._directory)
                )
                self._socket_parent_fd = parent
                os.mkdir(leaf, 0o750, dir_fd=parent)
                descriptor = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
                self._socket_directory_fd = descriptor
                os.fchown(descriptor, 0, KNOWLEDGE_SERVICE_GID_V1)
                os.fchmod(descriptor, 0o750)
                # 使用当前进程持有的目录 FD 缩短 sockaddr_un；实际 socket 仍创建在本次运行树。
                bind_path = f"/proc/self/fd/{descriptor}/broker.sock"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._listener = listener
            listener.settimeout(0.25)
            listener.bind(bind_path)
            if self._socket_directory_fd is None:
                os.chown(self._socket_path, 0, KNOWLEDGE_SERVICE_GID_V1)
                os.chmod(self._socket_path, 0o660)
                _require_broker_socket_v1(self._socket_path)
            else:
                os.chown(
                    "broker.sock",
                    0,
                    KNOWLEDGE_SERVICE_GID_V1,
                    dir_fd=self._socket_directory_fd,
                    follow_symlinks=False,
                )
                os.chmod("broker.sock", 0o660, dir_fd=self._socket_directory_fd)
                _require_broker_socket_v1(Path("broker.sock"), directory_fd=self._socket_directory_fd)
            self._deployment_paths.require_unchanged()
            listener.listen(1)
            self._thread = threading.Thread(
                target=self._serve_v1,
                name=f"lyraflock-kb-broker-{self._launcher_invocation_ref}",
                daemon=False,
            )
            self._thread.start()
            return self
        except BaseException as error:
            if self._listener is not None:
                self._listener.close()
                self._listener = None
            self._remove_socket_tree_v1()
            raise LocalLauncherFailure("launcher_broker_unavailable") from error

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: object | None,
    ) -> bool | None:
        """停止新 RPC、监督既有实例，再精确删除本次 socket 与目录。

        参数:
            exception_type（type[BaseException] | None）表示上下文退出时的异常类型。
            exception（BaseException | None）表示上下文退出时的异常实例。
            traceback（object | None）表示上下文退出时的回溯对象。

        返回:
            bool | None: 始终不吞掉调用方异常。
        """

        del exception_type, exception, traceback
        self._completed_build_operation_ref = None
        cleanup_error: BaseException | None = None
        self._stop.set()
        listener = self._listener
        if listener is not None:
            with suppress(OSError):
                listener.close()
        connection = self._active_connection
        if connection is not None:
            with suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                connection.close()
        thread = self._thread
        if thread is not None:
            # 必须等待正在进行的 create/inspect/start 边界结束，再进入宿主监督。
            # 这里不用短 join timeout 制造“清理返回后继续启动容器”的竞态。
            thread.join()
        try:
            self._engine.supervise_after_client_exit()
        except BaseException as error:
            cleanup_error = cleanup_error or error
        try:
            self._remove_socket_tree_v1()
        except BaseException as error:
            cleanup_error = cleanup_error or error
        cleanup_error = cleanup_error or self._thread_failure
        if cleanup_error is not None:
            if isinstance(cleanup_error, LocalLauncherFailure):
                raise cleanup_error
            raise LocalLauncherFailure("launcher_broker_cleanup_failed") from cleanup_error
        for ticket in self._tickets.values():
            task_input = ticket.direct_task_input
            if (task_input is not None and ticket.bound_container_id is not None
                    and task_input.operation_kind is ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD):
                # 控制容器的后续任务观察早于工作器完成；此处仅通知原调度器重新读库。
                # 不根据进程退出推断撤权或发布成功，也不在持控制槽期间启动后续工作。
                self._completed_build_operation_ref = task_input.authority_binding.operation_ref
        return None

    def _serve_v1(self) -> None:
        """只接受一个当前 kbctl peer；客户端断开后不再接受新任务。"""

        listener = self._listener
        if listener is None:
            self._thread_failure = RuntimeError("broker listener 缺失")
            return
        try:
            while not self._stop.is_set():
                try:
                    connection, _address = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    if self._stop.is_set():
                        return
                    raise
                with connection:
                    connection.settimeout(5)
                    self._active_connection = connection
                    self._serve_connection_v1(connection)
                    self._active_connection = None
                return
        except BaseException as error:
            self._thread_failure = error

    def _serve_connection_v1(self, connection: socket.socket) -> None:
        """认证一次内核 peer，并在每个严格递增 RPC 前重查其容器 cgroup。"""

        peer_pid, peer_uid, peer_gid = _peer_credentials_v1(connection)
        if peer_uid != KNOWLEDGE_KBCTL_UID_V1 or peer_gid != KNOWLEDGE_SERVICE_GID_V1:
            raise LocalLauncherFailure("broker_peer_not_permitted")
        if self._peer_pid is not None or self._kbctl_container_id is None:
            raise LocalLauncherFailure("broker_peer_not_permitted")
        self._peer_pid = peer_pid
        while not self._stop.is_set():
            frame = _receive_broker_frame_v1(connection)
            if frame is None:
                return
            payload, descriptors = frame
            request: OneShotBrokerRequestV1 | None = None
            try:
                request = parse_one_shot_broker_request_v1(payload)
                self._authenticate_request_v1(request, peer_pid, peer_uid, peer_gid)
                result, response_descriptor = self._handle_request_v1(request, descriptors)
                _send_broker_response_v1(
                    connection,
                    request=request,
                    result=result,
                    response_descriptor=response_descriptor,
                )
            except LocalLauncherFailure as error:
                write_failure_location_v1(error)
                _send_broker_failure_v1(
                    connection,
                    request=request,
                    launcher_invocation_ref=self._launcher_invocation_ref,
                    failure_code=error.failure_code,
                )
                return
            except (OSError, ValueError, TypeError) as error:
                write_failure_location_v1(error)
                _send_broker_failure_v1(
                    connection,
                    request=request,
                    launcher_invocation_ref=self._launcher_invocation_ref,
                    failure_code="broker_contract_invalid",
                )
                return
            finally:
                # 收到的 FD 始终由这一帧唯一持有。即使 launch 已读取、发送失败或
                # 业务拒绝，也只能在这里关闭一次，避免异常分支二次关闭复用后的 FD。
                for descriptor in descriptors:
                    with suppress(OSError):
                        os.close(descriptor)

    def _authenticate_request_v1(
        self,
        request: OneShotBrokerRequestV1,
        peer_pid: int,
        peer_uid: int,
        peer_gid: int,
    ) -> None:
        """每次 RPC 复核 invocation、精确序号以及 engine 读取的当前 cgroup。"""

        if request.launcher_invocation_ref != self._launcher_invocation_ref or request.sequence != self._next_sequence:
            raise LocalLauncherFailure("broker_request_replayed_or_out_of_order")
        container_id = self._kbctl_container_id
        if container_id is None:
            raise LocalLauncherFailure("broker_peer_not_permitted")
        self._engine.verify_peer(
            peer_pid=peer_pid,
            peer_uid=peer_uid,
            peer_gid=peer_gid,
            kbctl_container_id=container_id,
            launcher_invocation_ref=self._launcher_invocation_ref,
        )
        self._next_sequence += 1

    def _handle_request_v1(
        self,
        request: OneShotBrokerRequestV1,
        descriptors: tuple[int, ...],
    ) -> tuple[Mapping[str, object], _BrokerResponseDescriptorV1 | None]:
        """分派生命周期或独立读回动作，并精确约束 SCM_RIGHTS 数量。"""

        expected_descriptors = (
            1
            if request.action_code
            in {
                OneShotBrokerActionV1.LAUNCH,
                OneShotBrokerActionV1.BIND_TASK_RECONCILE,
                OneShotBrokerActionV1.VERIFY_DELETION_CLAIM,
            }
            else 0
        )
        if len(descriptors) != expected_descriptors:
            raise LocalLauncherFailure("broker_descriptor_count_invalid")
        if request.action_code in {
            OneShotBrokerActionV1.VERIFY_CAS_PRODUCER_ABSENCE,
            OneShotBrokerActionV1.VERIFY_COMPLETED_CAS_RECLAIM,
        }:
            if (
                self._command_family is not LocalCommandFamilyV1.INTERNAL_MAINTENANCE
                or self._maintenance_task_set is not InternalDueTaskSetV1.DELETION
            ):
                raise LocalLauncherFailure("broker_cas_reclaim_not_permitted")
            if request.action_code is OneShotBrokerActionV1.VERIFY_CAS_PRODUCER_ABSENCE:
                producer = CasProducerIdentityV1.from_object(request.arguments["inspection"])
                absent = self._engine.require_cas_producer_absent(producer)
                return {"absence_digest": producer.absence_digest if absent else None}, None
            terminal = CasReclaimTerminalInspectionV1.from_object(request.arguments["inspection"])
            absent = self._engine.require_completed_cas_reclaim_absent(terminal)
            return {
                "outbox_ref": terminal.outbox_ref,
                "token": terminal.slot.token,
                "generation": terminal.slot.generation,
                "absent": absent,
            }, None
        if request.action_code is OneShotBrokerActionV1.RESOLVE_OPERATION_AUTHORITY:
            operation_ref = request.arguments["operation_ref"]
            request_digest = request.arguments["request_digest"]
            if (self._command_family is not LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING
                    or operation_ref != self._processing_operation_ref
                    or not isinstance(operation_ref, str) or not isinstance(request_digest, str)):
                raise LocalLauncherFailure("broker_operation_actor_not_permitted")
            authority = self._engine.resolve_operation_authority(
                operation_ref=operation_ref, request_digest=request_digest,
            )
            return {"authority": None if authority is None else authority.to_json_object()}, None
        if request.action_code is OneShotBrokerActionV1.PREFLIGHT:
            return self._preflight_v1(request), None
        if request.action_code is OneShotBrokerActionV1.INSPECT_TASK_RESIDUAL:
            return self._inspect_task_residual_v1(request)
        if request.action_code is OneShotBrokerActionV1.OBSERVE_APPLICATION_INTERRUPTION:
            return self._observe_application_interruption_v1(request)
        if request.action_code is OneShotBrokerActionV1.VERIFY_DELETION_CLAIM:
            return self._verify_deletion_claim_v1(request, descriptors[0]), None
        if request.action_code is OneShotBrokerActionV1.LAUNCH:
            return self._launch_v1(request, descriptors[0]), None
        if request.action_code is OneShotBrokerActionV1.BIND_TASK_RECONCILE:
            return self._bind_task_reconcile_v1(request, descriptors[0])
        if request.action_code is OneShotBrokerActionV1.DIAGNOSE_TASK:
            return self._diagnose_task_v1(request)
        if request.action_code is OneShotBrokerActionV1.OBSERVE:
            return self._observe_v1(request)
        if request.action_code is OneShotBrokerActionV1.AUTHORITATIVE_OBSERVE:
            return self._authoritative_observe_v1(request)
        if request.action_code is OneShotBrokerActionV1.CLEANUP:
            return self._cleanup_v1(request), None
        if request.action_code is OneShotBrokerActionV1.ACK_BUILD_WAKE:
            # 受信控制容器已先读数据库终态；broker 只认证 peer、绑定操作和
            # 终态枚举，标记仅保证重唤醒，不构成业务成功证明。
            if self._command_family is not LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING:
                raise LocalLauncherFailure("broker_build_wake_ack_not_permitted")
            operation_ref = request.arguments["operation_ref"]
            if (
                not isinstance(operation_ref, str)
                or operation_ref != self._processing_operation_ref
                or request.arguments["operation_state"] not in {"succeeded", "failed_retryable", "failed_terminal"}
            ):
                raise LocalLauncherFailure("broker_build_wake_ack_invalid")
            self._engine.ack_build_wake(
                operation_ref,
                expected_generation=self._processing_marker_generation,
            )
            return {"acknowledged": True}, None
        if request.action_code is OneShotBrokerActionV1.DEFER_BUILD_WAKE:
            if self._command_family is not LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING:
                raise LocalLauncherFailure("broker_build_wake_defer_not_permitted")
            operation_ref = request.arguments["operation_ref"]
            if not isinstance(operation_ref, str) or operation_ref != self._processing_operation_ref:
                raise LocalLauncherFailure("broker_build_wake_defer_invalid")
            self._engine.defer_build_wake(
                operation_ref,
                expected_generation=self._processing_marker_generation,
            )
            return {"deferred": True}, None
        raise LocalLauncherFailure("broker_contract_invalid")

    def _preflight_v1(self, request: OneShotBrokerRequestV1) -> Mapping[str, object]:
        """解析冻结 profile、验证宿主能力，并生成单次 ticket 与可选的
        host_boot_id、preclaim_boottime_ns、profile_deadline_boottime_ns。
        """

        arguments = request.arguments
        try:
            task_type = parse_one_shot_producer_task_type_v1(arguments["task_code"])
        except (LocalLauncherContractError, ValueError):
            raise LocalLauncherFailure("task_profile_unavailable") from None
        allowed_task_types: frozenset[OneShotProducerTaskTypeV1] = (
            frozenset(
                {
                    self._maintenance_task_set.task_type
                }
            )
            if self._command_family is LocalCommandFamilyV1.INTERNAL_MAINTENANCE
            and self._maintenance_task_set is not None
            else frozenset({OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH})
            if self._command_family is LocalCommandFamilyV1.INTERNAL_BACKUP_CONTROL
            else frozenset({OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER})
        )
        if task_type not in allowed_task_types:
            raise LocalLauncherFailure("broker_task_not_permitted")
        dispatch_mode = OneShotDispatchModeV1(str(arguments["dispatch_mode"]))
        if isinstance(task_type, OneShotDirectTaskTypeV1) and dispatch_mode is not OneShotDispatchModeV1.LAUNCH_ONCE:
            raise LocalLauncherFailure("broker_direct_reconcile_forbidden")
        if self._cleanup_debt_ticket is not None and dispatch_mode is OneShotDispatchModeV1.LAUNCH_ONCE:
            raise LocalLauncherFailure("broker_cleanup_debt")
        profile = self._registry.resolve(task_type, baseline=self._baseline)
        try:
            self._engine.preflight(profile, dispatch_mode=dispatch_mode)
        except LocalLauncherFailure:
            raise
        except Exception as error:
            raise LocalLauncherFailure("broker_preflight_failed") from error
        now_boottime_ns = _require_boottime_ns_v1(self._boottime_ns())
        if request.sequence >= 18_446_744_073_709_551_615:
            raise LocalLauncherFailure("broker_sequence_exhausted")
        if dispatch_mode is OneShotDispatchModeV1.LAUNCH_ONCE:
            host_boot_id: str | None = _read_host_boot_id_v1(self._boot_id_file)
            preclaim_boottime_ns: int | None = now_boottime_ns
            deadline_value = now_boottime_ns + (
                profile.maximum_runtime_seconds + ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1
            ) * 1_000_000_000
            if deadline_value > 18_446_744_073_709_551_615:
                raise LocalLauncherFailure("broker_deadline_overflow")
            profile_deadline_boottime_ns: int | None = deadline_value
        else:
            host_boot_id = None
            preclaim_boottime_ns = None
            profile_deadline_boottime_ns = None
        ticket_text = secrets.token_urlsafe(32)
        preflight = OneShotPreflightResultV1(
            dispatch_ticket=ticket_text,
            task_code=task_type.value,
            dispatch_mode=dispatch_mode,
            authenticated_peer_pid=self._peer_pid or 0,
            next_sequence=request.sequence + 1,
            producer_artifact_digest=profile.producer_artifact_digest,
            producer_profile_digest=profile.producer_profile_digest,
            task_result_profile_id=profile.task_result_profile_id,
            candidate_lock_digest=self._baseline.candidate_lock_digest,
            version_manifest_digest=self._baseline.version_manifest_digest,
            profile_runtime_seconds=profile.maximum_runtime_seconds,
            host_boot_id=host_boot_id,
            preclaim_boottime_ns=preclaim_boottime_ns,
            profile_deadline_boottime_ns=profile_deadline_boottime_ns,
        )
        if ticket_text in self._tickets:
            raise LocalLauncherFailure("broker_ticket_collision")
        self._tickets[ticket_text] = _BrokerTicketStateV1(
            preflight=preflight,
            profile=profile,
            expires_boottime_ns=now_boottime_ns + 30 * 1_000_000_000,
        )
        return preflight.to_json_object()

    def _verify_deletion_claim_v1(self, request: OneShotBrokerRequestV1, descriptor: int) -> Mapping[str, object]:
        """只读 FD 绑定同行锁候选；完整宿主观察通过后才保留单次启动许可。"""
        ticket = self._require_ticket_v1(request)
        if (ticket.preflight.dispatch_mode is not OneShotDispatchModeV1.LAUNCH_ONCE
                or ticket.launch_consumed or ticket.deletion_claim is not None):
            raise LocalLauncherFailure("deletion_claim_ticket_invalid")
        inspection = DeletionClaimInspectionV1.from_bytes(_read_broker_input_descriptor_v1(descriptor))
        if (inspection.task_code != ticket.preflight.task_code
                or inspection.outbox_ref != request.arguments["outbox_ref"]
                or inspection.operation_ref != request.arguments["operation_ref"]
                or inspection.attempt_count != request.arguments["attempt_count"]
                or not hmac.compare_digest(inspection.input_digest, str(request.arguments["input_digest"]))):
            raise LocalLauncherFailure("deletion_claim_identity_mismatch")
        self._engine.verify_deletion_claim(inspection, profile=ticket.profile)
        ticket.deletion_claim = inspection
        return {"input_digest": inspection.input_digest}

    def _launch_v1(self, request: OneShotBrokerRequestV1, descriptor: int) -> Mapping[str, object]:
        """稳定读取唯一只读 FD，绑定领取身份后 create/inspect/start 一次。"""

        ticket = self._require_ticket_v1(request)
        if ticket.preflight.dispatch_mode is not OneShotDispatchModeV1.LAUNCH_ONCE or ticket.launch_consumed:
            raise LocalLauncherFailure("broker_launch_forbidden")
        if self._cleanup_debt_ticket is not None:
            raise LocalLauncherFailure("broker_cleanup_debt")
        expected_fields = one_shot_launch_argument_fields_v1(ticket.profile.task_type)
        if set(request.arguments) != expected_fields:
            raise LocalLauncherFailure("broker_contract_invalid")
        payload = _read_broker_input_descriptor_v1(descriptor)
        if ticket.profile.task_type is OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER:
            return self._launch_direct_v1(request, ticket=ticket, payload=payload)
        task_input = parse_one_shot_task_input_v1(payload)
        arguments = request.arguments
        preflight = ticket.preflight
        if not (
            task_input.outbox_ref == arguments["outbox_ref"]
            and task_input.operation_ref == arguments["operation_ref"]
            and task_input.attempt_count == arguments["attempt_count"]
            and hmac.compare_digest(task_input.input_digest, str(arguments["input_digest"]))
            and task_input.task_code == preflight.task_code
            and hmac.compare_digest(task_input.candidate_lock_digest, preflight.candidate_lock_digest)
            and hmac.compare_digest(task_input.version_manifest_digest, preflight.version_manifest_digest)
            and task_input.host_boot_id == preflight.host_boot_id
            and task_input.preclaim_boottime_ns == preflight.preclaim_boottime_ns
            and task_input.profile_deadline_boottime_ns == preflight.profile_deadline_boottime_ns
        ):
            raise LocalLauncherFailure("broker_task_input_identity_mismatch")
        if task_input.task_code in {OutboxTaskTypeV1.DELETION.value, OutboxTaskTypeV1.QDRANT_CONTROL.value}:
            if ticket.deletion_claim is None:
                raise LocalLauncherFailure("deletion_claim_not_verified")
            ticket.deletion_claim.require_task_input(task_input)
        labels = one_shot_server_labels_v1(
            task_input=task_input,
            profile=ticket.profile,
            launcher_invocation_ref=self._launcher_invocation_ref,
        )
        spec = OneShotHostLaunchSpecV1(
            profile=ticket.profile,
            task_input=task_input,
            launcher_invocation_ref=self._launcher_invocation_ref,
            dispatch_ticket=preflight.dispatch_ticket,
            server_labels=labels,
        )
        # 稳定 FD、规范字节和全部领取身份均已复核；在首次可能 create 的调用前
        # 固定 ticket 的任务身份。即使 Docker 返回未知，也不能让该 launch ticket
        # 退化成可恢复任意旧实例的 reconcile ticket。
        ticket.bound_outbox_ref = task_input.outbox_ref
        ticket.bound_attempt_count = task_input.attempt_count
        ticket.bound_launcher_invocation_ref = self._launcher_invocation_ref
        ticket.task_input = task_input
        ticket.launch_consumed = True
        # 从第一次不可逆 create 尝试起拒绝任何后续 launch_once。引擎响应未知时
        # 仍保留这项债务，只有同一 ticket 的精确 cleanup 成功才可解除。
        self._cleanup_debt_ticket = preflight.dispatch_ticket
        try:
            container_id = self._engine.launch(spec)
        except LocalLauncherFailure:
            raise
        except Exception as error:
            raise LocalLauncherFailure("broker_launch_result_unknown") from error
        _require_container_id(container_id)
        ticket.bound_container_id = container_id
        if self._maintenance_task_set is InternalDueTaskSetV1.QDRANT_CONTROL:
            task_fields = task_input.task_input_object()
            action = task_fields.get("action_code")
            if ("attempt_ref" in task_fields and "server_governance_context" not in task_fields and (
                action == QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value or (
                    action == QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value
                    and task_fields.get("terminal_reason_code") == "successful_index_finalization"
                    and task_fields.get("writer_operation_ref") == task_input.operation_ref
                )
            )):
                # 已启动的写凭据工作给原构建一个提前唤醒。处理器仍须读到真实回执才可推进。
                # 启动提示丢失时，正常的完成通知和耐久标记仍负责接续。
                with suppress(OSError, LocalLauncherFailure):
                    start_processing_followup_v1(
                        ManagementFollowUpV1(task_input.operation_ref, AdministrativeProcessingKindV1.BUILD),
                        deployment_paths=self._deployment_paths,
                    )
        return {
            "dispatch_ref": one_shot_dispatch_ref_v1(
                task_input.outbox_ref,
                task_input.attempt_count,
                ticket.profile.producer_profile_digest,
            ),
            "container_id": container_id,
        }

    def _launch_direct_v1(
        self,
        request: OneShotBrokerRequestV1,
        *,
        ticket: _BrokerTicketStateV1,
        payload: bytes,
    ) -> Mapping[str, object]:
        """按 preflight task_code 选择唯一直接输入 parser，启动后交由宿主监督。"""

        try:
            task_input = parse_import_build_worker_input_v1(payload)
        except (KnowledgeContractError, TypeError, ValueError):
            raise LocalLauncherFailure("broker_task_input_identity_mismatch") from None
        arguments = request.arguments
        preflight = ticket.preflight
        expected_operation_kind = {
            LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING: (ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING),
            LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING: (
                ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD
            ),
        }.get(self._command_family)
        if task_input.operation_kind is not expected_operation_kind:
            raise LocalLauncherFailure("broker_direct_operation_not_permitted")
        if (task_input.operation_kind is ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD
                and task_input.authority_binding.operation_ref != self._processing_operation_ref):
            raise LocalLauncherFailure("broker_task_input_identity_mismatch")
        expected_operation_seconds = (
            ticket.profile.maximum_runtime_seconds
            if task_input.operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
            else KnowledgeVersionBuildProcessingRequestV1.MAXIMUM_RUNTIME_SECONDS
        )
        expected_operation_deadline = task_input.preclaim_boottime_ns + expected_operation_seconds * 1_000_000_000
        if not (
            task_input.launcher_invocation_ref == self._launcher_invocation_ref
            and task_input.task_code.value == preflight.task_code
            and task_input.authority_binding.operation_ref == arguments["operation_ref"]
            and hmac.compare_digest(task_input.input_digest, str(arguments["input_digest"]))
            and hmac.compare_digest(task_input.candidate_lock_digest, preflight.candidate_lock_digest)
            and hmac.compare_digest(task_input.version_manifest_digest, preflight.version_manifest_digest)
            and task_input.host_boot_id == preflight.host_boot_id
            and task_input.preclaim_boottime_ns == preflight.preclaim_boottime_ns
            and task_input.profile_deadline_boottime_ns == preflight.profile_deadline_boottime_ns
            and task_input.operation_deadline_boottime_ns == expected_operation_deadline
        ):
            raise LocalLauncherFailure("broker_task_input_identity_mismatch")
        labels = direct_one_shot_server_labels_v1(task_input, profile=ticket.profile)
        spec = OneShotDirectHostLaunchSpecV1(
            profile=ticket.profile,
            task_input=task_input,
            dispatch_ticket=preflight.dispatch_ticket,
            server_labels=labels,
        )
        ticket.bound_launcher_invocation_ref = self._launcher_invocation_ref
        ticket.direct_task_input = task_input
        ticket.launch_consumed = True
        self._cleanup_debt_ticket = preflight.dispatch_ticket
        try:
            container_id = self._engine.launch_direct(spec)
        except LocalLauncherFailure as error:
            if error.failure_code != "broker_launch_result_unknown":
                self._cleanup_debt_ticket = None
            raise
        except Exception:
            raise LocalLauncherFailure("broker_launch_result_unknown") from None
        _require_container_id(container_id)
        ticket.bound_container_id = container_id
        dispatch_ref = (
            "sha256:"
            + sha256(
                canonical_json_bytes_v1(
                    {
                        "task_code": task_input.task_code.value,
                        "operation_ref": task_input.authority_binding.operation_ref,
                        "input_digest": task_input.input_digest,
                        "producer_profile_digest": ticket.profile.producer_profile_digest,
                    }
                )
            ).hexdigest()
        )
        return {"dispatch_ref": dispatch_ref, "container_id": container_id}

    def _observe_application_interruption_v1(
        self, request: OneShotBrokerRequestV1,
    ) -> tuple[Mapping[str, object], _SealedObservationDescriptorV1 | None]:
        """按同一原任务核验终止，必要时收尾超期 CREATED 容器；不信任调用方 reason。"""
        ticket = self._require_ticket_v1(request, allow_expired_bound_instance=True)
        if (ticket.profile.task_type is not OutboxTaskTypeV1.DELETION
                or not _ticket_has_complete_instance_binding_v1(ticket)
                or ticket.bound_outbox_ref != request.arguments["outbox_ref"]
                or ticket.bound_attempt_count != request.arguments["attempt_count"]):
            raise LocalLauncherFailure("application_termination_ticket_invalid")
        query = OneShotHostObservationQueryV1(
            profile=ticket.profile, launcher_invocation_ref=ticket.bound_launcher_invocation_ref or "",
            dispatch_ticket=ticket.preflight.dispatch_ticket, dispatch_mode=ticket.preflight.dispatch_mode,
            outbox_ref=str(request.arguments["outbox_ref"]),
            attempt_count=_broker_argument_int_v1(request.arguments["attempt_count"]),
            bound_container_id=ticket.bound_container_id,
        )
        result = self._engine.observe_application_interruption(query)
        if result is None:
            return {"termination_verified": False}, None
        raw = canonical_json_bytes_v1(result)
        return {"termination_verified": True, "record_digest": "sha256:" + sha256(raw).hexdigest()}, (
            _create_sealed_observation_descriptor_v1(raw)
        )

    def _inspect_task_residual_v1(
        self, request: OneShotBrokerRequestV1,
    ) -> tuple[Mapping[str, object], _SealedObservationDescriptorV1 | None]:
        """只读绑定原任务 owner；数据库是否已采用由现控制进程独立读取，不在宿主猜测。"""
        ticket = self._require_ticket_v1(request)
        if (ticket.preflight.dispatch_mode is not OneShotDispatchModeV1.RECONCILE_ONLY
                or not _ticket_is_unbound_v1(ticket)):
            raise LocalLauncherFailure("one_shot_residual_ticket_invalid")
        residual = self._engine.inspect_task_residual(
            ticket.profile, launcher_invocation_ref=self._launcher_invocation_ref,
            dispatch_ticket=ticket.preflight.dispatch_ticket,
        )
        if residual is None:
            return {"present": False}, None
        original = residual.task_input
        if (original.task_code != ticket.profile.task_type.value
                or _UUIDV7_TEXT.fullmatch(residual.launcher_invocation_ref) is None
                or re.fullmatch(r"[0-9a-f]{64}", residual.producer_container_id) is None):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        ticket.bound_outbox_ref = original.outbox_ref
        ticket.bound_attempt_count = original.attempt_count
        ticket.bound_container_id = residual.producer_container_id
        ticket.bound_launcher_invocation_ref = residual.launcher_invocation_ref
        ticket.task_input = original
        return {"present": True, "input_digest": original.input_digest}, _create_sealed_observation_descriptor_v1(
            original.canonical_bytes,
        )

    def _observe_v1(
        self,
        request: OneShotBrokerRequestV1,
    ) -> tuple[Mapping[str, object], _ProducerResultDescriptorV1 | None]:
        """观察已绑定实例。

        reconcile 首次观察原子恢复旧实例及 host_boot_id、preclaim_boottime_ns、
        profile_deadline_boottime_ns 原值。
        """

        ticket = self._require_ticket_v1(request, allow_expired_bound_instance=True)
        arguments = request.arguments
        outbox_ref = str(arguments["outbox_ref"])
        attempt_count = _broker_argument_int_v1(arguments["attempt_count"])
        dispatch_mode = ticket.preflight.dispatch_mode
        complete_binding = _ticket_has_complete_instance_binding_v1(ticket)
        if dispatch_mode is OneShotDispatchModeV1.LAUNCH_ONCE and not (
            complete_binding and ticket.launch_consumed and ticket.task_input is not None
        ):
            raise LocalLauncherFailure("broker_launch_observation_unbound")
        if dispatch_mode is OneShotDispatchModeV1.RECONCILE_ONLY and not (
            complete_binding or _ticket_is_unbound_v1(ticket)
        ):
            raise LocalLauncherFailure("broker_ticket_instance_mismatch")
        if complete_binding and (ticket.bound_outbox_ref != outbox_ref or ticket.bound_attempt_count != attempt_count):
            raise LocalLauncherFailure("broker_ticket_instance_mismatch")
        query = OneShotHostObservationQueryV1(
            profile=ticket.profile,
            launcher_invocation_ref=ticket.bound_launcher_invocation_ref or self._launcher_invocation_ref,
            dispatch_ticket=ticket.preflight.dispatch_ticket,
            dispatch_mode=ticket.preflight.dispatch_mode,
            outbox_ref=outbox_ref,
            attempt_count=attempt_count,
            bound_container_id=ticket.bound_container_id,
        )
        try:
            result = self._engine.observe(query)
        except LocalLauncherFailure:
            raise
        except Exception:
            raise LocalLauncherFailure("broker_observation_failed") from None
        observation = result.observation
        self._validate_observation_v1(ticket, observation, outbox_ref, attempt_count)
        if _UUIDV7_TEXT.fullmatch(result.recovered_launcher_invocation_ref) is None:
            raise LocalLauncherFailure("broker_launcher_identity_invalid")
        if dispatch_mode is OneShotDispatchModeV1.RECONCILE_ONLY and not complete_binding:
            if observation.container_lifecycle_state is OneShotContainerLifecycleV1.AMBIGUOUS:
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
            if not result.recovered_launcher_invocation_ref or observation.container_id is None:
                raise LocalLauncherFailure("broker_reconcile_identity_missing")
            ticket.bound_outbox_ref = outbox_ref
            ticket.bound_attempt_count = attempt_count
            ticket.bound_container_id = observation.container_id
            ticket.bound_launcher_invocation_ref = result.recovered_launcher_invocation_ref
        elif result.recovered_launcher_invocation_ref != ticket.bound_launcher_invocation_ref:
            raise LocalLauncherFailure("broker_launcher_identity_mismatch")
        producer_result: _ProducerResultDescriptorV1 | None = None
        readback_ready = one_shot_readback_is_ready_v1(
            lifecycle=observation.container_lifecycle_state, deadline=observation.deadline_state,
            result_state=observation.producer_result_state,
            reconcile_only=dispatch_mode is OneShotDispatchModeV1.RECONCILE_ONLY,
            task_type=ticket.profile.task_type,
        )
        ticket.terminal_readback_observed = False
        # 普通生产者在退出前发布，评测宿主在退出并收尾后发布；均满足各自读回条件才交接 FD。
        if readback_ready and observation.producer_result_state is OneShotProducerResultStateV1.PRESENT:
            bound_query = replace(
                query, launcher_invocation_ref=result.recovered_launcher_invocation_ref,
                bound_container_id=observation.container_id,
            )

            def verify_directory() -> None:
                """每次打开及 ACK 后重读原密封输入，核已登记空挂载树；不由目录现状扩大许可。"""
                task_input = self._engine.load_verified_task_input(bound_query)
                if (task_input.outbox_ref != outbox_ref or task_input.attempt_count != attempt_count
                        or task_input.task_code != ticket.profile.task_type.value):
                    raise LocalLauncherFailure("broker_producer_result_task_mismatch")

            producer_result = _open_broker_producer_result_v1(
                self._task_result_root, outbox_ref, verify_directory=verify_directory,
            )
        ticket.terminal_readback_observed = readback_ready
        result_object: dict[str, object] = {
            "observation": observation.to_json_object(),
            "recovered_launcher_invocation_ref": result.recovered_launcher_invocation_ref,
        }
        return result_object, producer_result

    def _bind_task_reconcile_v1(
        self,
        request: OneShotBrokerRequestV1,
        input_fd: int,
    ) -> tuple[Mapping[str, object], _BrokerResponseDescriptorV1 | None]:
        """优先恢复原 owner；明确缺失时只在原行锁内证明无 producer，不执行远端工具。"""
        ticket = self._require_ticket_v1(request)
        if (
            ticket.profile.task_type not in TASK_DIAGNOSTIC_TYPES_V1
            or ticket.preflight.dispatch_mode is not OneShotDispatchModeV1.RECONCILE_ONLY
            or not _ticket_is_unbound_v1(ticket)
            or ticket.task_diagnostic_request is not None
        ):
            raise LocalLauncherFailure("task_diagnostic_ticket_invalid")
        original = TaskDiagnosticRequestV1.from_bytes(_read_broker_input_descriptor_v1(input_fd))
        if (
            original.task_type is not ticket.profile.task_type
            or original.outbox_ref != request.arguments["outbox_ref"]
            or original.operation_ref != request.arguments["operation_ref"]
            or original.attempt_count != request.arguments["attempt_count"]
            or original.input_digest != request.arguments["input_digest"]
        ):
            raise LocalLauncherFailure("task_diagnostic_input_mismatch")
        try:
            return self._observe_v1(request)
        except LocalLauncherFailure as error:
            if error.failure_code != "broker_reconcile_identity_missing":
                raise
        spec = TaskDiagnosticSpecV1(ticket.profile, original, self._launcher_invocation_ref)
        self._engine.require_task_producer_absent(spec)
        ticket.task_diagnostic_request = original
        return {"diagnostic_ready": True, "input_digest": original.input_digest}, None

    def _diagnose_task_v1(
        self,
        request: OneShotBrokerRequestV1,
    ) -> tuple[Mapping[str, object], _SealedObservationDescriptorV1]:
        """只消费同票据原身份，返回独立当前诊断，不使用旧 producer 结果协议。"""
        ticket = self._require_ticket_v1(request)
        original = ticket.task_diagnostic_request
        if (
            original is None
            or ticket.profile.task_type is not original.task_type
            or ticket.preflight.dispatch_mode is not OneShotDispatchModeV1.RECONCILE_ONLY
            or not _ticket_is_unbound_v1(ticket)
            or original.outbox_ref != request.arguments["outbox_ref"]
            or original.operation_ref != request.arguments["operation_ref"]
            or original.attempt_count != request.arguments["attempt_count"]
            or original.input_digest != request.arguments["input_digest"]
        ):
            raise LocalLauncherFailure("task_diagnostic_ticket_invalid")
        observed = self._engine.diagnose_task(
            TaskDiagnosticSpecV1(ticket.profile, original, self._launcher_invocation_ref)
        )
        value = json.loads(observed.canonical_record_bytes)
        identity = value.get("diagnostic_identity") if isinstance(value, dict) else None
        if not isinstance(identity, Mapping):
            raise LocalLauncherFailure("task_diagnostic_result_invalid")
        require_task_diagnostic_observation_v1(observed.canonical_record_bytes, request=original, identity=identity)
        result = {
            "diagnostic_identity": dict(identity),
            "record_digest": "sha256:" + sha256(observed.canonical_record_bytes).hexdigest(),
        }
        descriptor = _create_sealed_observation_descriptor_v1(observed.canonical_record_bytes)
        self._tickets.pop(str(request.arguments["dispatch_ticket"]))
        return result, descriptor

    def _authoritative_observe_v1(
        self,
        request: OneShotBrokerRequestV1,
    ) -> tuple[Mapping[str, object], _SealedObservationDescriptorV1]:
        """从唯一完成 ticket 重读持久输入，并启动独立只读外部状态观察。"""

        arguments = request.arguments
        candidates = [
            ticket
            for ticket in self._tickets.values()
            if ticket.terminal_readback_observed
            and ticket.bound_outbox_ref == arguments["outbox_ref"]
            and ticket.bound_attempt_count == arguments["attempt_count"]
            and ticket.profile.task_type.value == arguments["task_code"]
            and ticket.profile.task_result_profile_id == arguments["task_result_profile_id"]
            and hmac.compare_digest(
                ticket.profile.producer_profile_digest,
                str(arguments["producer_profile_digest"]),
            )
        ]
        if len(candidates) != 1:
            raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")
        ticket = candidates[0]
        if not _ticket_has_complete_instance_binding_v1(ticket):
            raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")
        query = OneShotHostObservationQueryV1(
            profile=ticket.profile,
            launcher_invocation_ref=ticket.bound_launcher_invocation_ref or self._launcher_invocation_ref,
            dispatch_ticket=ticket.preflight.dispatch_ticket,
            dispatch_mode=ticket.preflight.dispatch_mode,
            outbox_ref=str(arguments["outbox_ref"]),
            attempt_count=_broker_argument_int_v1(arguments["attempt_count"]),
            bound_container_id=ticket.bound_container_id,
        )
        try:
            task_input = self._engine.load_verified_task_input(query)
        except LocalLauncherFailure:
            raise
        except Exception as error:
            write_failure_location_v1(error)
            raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch") from None
        if not (
            task_input.operation_ref == arguments["operation_ref"]
            and hmac.compare_digest(task_input.input_digest, str(arguments["task_input_digest"]))
        ):
            raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")
        result_field_names = _registered_result_field_names_v1(ticket.profile, task_input)
        if not hmac.compare_digest(
            task_result_field_names_digest_v1(result_field_names),
            str(arguments["result_field_names_digest"]),
        ):
            raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")
        broker_identity = dict(arguments)
        spec = OneShotAuthoritativeObservationSpecV1(
            profile=ticket.profile,
            task_input=task_input,
            result_field_names=result_field_names,
            broker_identity=broker_identity,
            dispatch_mode=ticket.preflight.dispatch_mode,
        )
        try:
            observation = self._engine.authoritative_observe(spec)
            _result_fields, record_digest, _persistence = parse_authoritative_observation_record_v1(
                observation.canonical_record_bytes,
                broker_identity=broker_identity,
                result_field_names=result_field_names,
            )
            descriptor = _create_sealed_observation_descriptor_v1(observation.canonical_record_bytes)
        except LocalLauncherFailure:
            raise
        except Exception as error:
            write_failure_location_v1(error)
            raise LocalLauncherFailure("task_authoritative_observation_failed") from None
        return {**broker_identity, "record_digest": record_digest}, descriptor

    def _cleanup_v1(self, request: OneShotBrokerRequestV1) -> Mapping[str, object]:
        """只对 ticket 已绑定的精确实例执行两阶段最终清理。"""

        ticket = self._require_ticket_v1(request, allow_expired_bound_instance=True)
        arguments = request.arguments
        if not _ticket_has_complete_instance_binding_v1(ticket) or (
            ticket.preflight.dispatch_mode is OneShotDispatchModeV1.LAUNCH_ONCE
            and (not ticket.launch_consumed or ticket.task_input is None)
        ):
            raise LocalLauncherFailure("broker_cleanup_identity_missing")
        if (
            ticket.bound_outbox_ref != arguments["outbox_ref"]
            or ticket.bound_attempt_count != arguments["attempt_count"]
        ):
            raise LocalLauncherFailure("broker_ticket_instance_mismatch")
        query = OneShotHostObservationQueryV1(
            profile=ticket.profile,
            launcher_invocation_ref=ticket.bound_launcher_invocation_ref or self._launcher_invocation_ref,
            dispatch_ticket=ticket.preflight.dispatch_ticket,
            dispatch_mode=ticket.preflight.dispatch_mode,
            outbox_ref=str(arguments["outbox_ref"]),
            attempt_count=_broker_argument_int_v1(arguments["attempt_count"]),
            bound_container_id=ticket.bound_container_id,
        )
        try:
            retirement = self._engine.cleanup(query, result_adopted=True)
        except LocalLauncherFailure:
            self._cleanup_debt_ticket = self._cleanup_debt_ticket or ticket.preflight.dispatch_ticket
            raise
        except Exception:
            self._cleanup_debt_ticket = self._cleanup_debt_ticket or ticket.preflight.dispatch_ticket
            raise LocalLauncherFailure("broker_cleanup_failed") from None
        if self._cleanup_debt_ticket == ticket.preflight.dispatch_ticket:
            self._cleanup_debt_ticket = None
        del self._tickets[ticket.preflight.dispatch_ticket]
        return {"cleaned": True} if retirement is None else {"cleaned": True, "retired_build": retirement.to_object()}

    def _require_ticket_v1(
        self,
        request: OneShotBrokerRequestV1,
        *,
        allow_expired_bound_instance: bool = False,
    ) -> _BrokerTicketStateV1:
        """按 ticket、peer、sequence 与 TTL 取状态；仅已绑定实例可越过 TTL。"""

        ticket_text = request.arguments.get("dispatch_ticket")
        ticket = self._tickets.get(str(ticket_text))
        if ticket is None or ticket.preflight.authenticated_peer_pid != self._peer_pid:
            raise LocalLauncherFailure("broker_ticket_invalid")
        if ticket.preflight.next_sequence > request.sequence:
            raise LocalLauncherFailure("broker_ticket_sequence_invalid")
        expired = _require_boottime_ns_v1(self._boottime_ns()) > ticket.expires_boottime_ns
        if expired and not (allow_expired_bound_instance and _ticket_has_complete_instance_binding_v1(ticket)):
            raise LocalLauncherFailure("broker_preflight_expired")
        return ticket

    @staticmethod
    def _validate_observation_v1(
        ticket: _BrokerTicketStateV1,
        observation: OneShotRuntimeObservationV1,
        outbox_ref: str,
        attempt_count: int,
    ) -> None:
        """拒绝引擎把其他任务或 profile 的 host_boot_id、preclaim_boottime_ns、
        profile_deadline_boottime_ns 写入当前 ticket。
        """

        if not (
            observation.outbox_ref == outbox_ref
            and observation.attempt_count == attempt_count
            and observation.task_code == ticket.profile.task_type.value
            and hmac.compare_digest(
                observation.producer_artifact_digest,
                ticket.profile.producer_artifact_digest,
            )
            and hmac.compare_digest(
                observation.producer_profile_digest,
                ticket.profile.producer_profile_digest,
            )
        ):
            raise LocalLauncherFailure("broker_observation_identity_mismatch")
        task_input = ticket.task_input
        if task_input is not None and (
            observation.database_claimed_at != task_input.database_claimed_at
            or observation.host_boot_id != task_input.host_boot_id
            or observation.preclaim_boottime_ns != task_input.preclaim_boottime_ns
            or observation.profile_deadline_boottime_ns != task_input.profile_deadline_boottime_ns
        ):
            raise LocalLauncherFailure("broker_observation_anchor_mismatch")

    def _remove_socket_tree_v1(self) -> None:
        """只删除本 invocation 的精确 socket 与空目录，不使用通配或名称查询。"""

        if self._socket_path.parent != self._directory or self._directory.parent != self._socket_root:
            raise OSError("broker cleanup target mismatch")
        if self._deployment_paths.approved_root is None:
            with suppress(FileNotFoundError):
                os.unlink(self._socket_path)
            with suppress(FileNotFoundError):
                os.rmdir(self._directory)
            return
        descriptor = self._socket_directory_fd
        parent = self._socket_parent_fd
        try:
            if descriptor is not None and parent is not None:
                named = os.stat(self._directory.name, dir_fd=parent, follow_symlinks=False)
                if not os.path.samestat(named, os.fstat(descriptor)):
                    raise OSError("broker cleanup directory changed")
                with suppress(FileNotFoundError):
                    os.unlink("broker.sock", dir_fd=descriptor)
                os.rmdir(self._directory.name, dir_fd=parent)
        finally:
            if descriptor is not None:
                os.close(descriptor)
                self._socket_directory_fd = None
            self._socket_parent_fd = None
            self._socket_guard.close()


def _clock_boottime_ns_v1() -> int:
    """读取 Linux `CLOCK_BOOTTIME`，睡眠时间也计入任务 deadline。"""

    if os.name != "posix" or not hasattr(time, "CLOCK_BOOTTIME"):
        raise LocalLauncherFailure("broker_monotonic_clock_unavailable")
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


def _broker_argument_int_v1(value: object) -> int:
    """读取领域请求已验证过的严格整数，并为适配器保持显式类型边界。"""

    if type(value) is not int:
        raise LocalLauncherFailure("broker_contract_invalid")
    return value


def _require_boottime_ns_v1(value: object) -> int:
    """拒绝 bool、负值和 uint64 溢出的宿主单调时钟结果。"""

    if type(value) is not int or not 0 <= value <= 18_446_744_073_709_551_615:
        raise LocalLauncherFailure("broker_monotonic_clock_invalid")
    return value


def _read_host_boot_id_v1(path: Path) -> str:
    """稳定读取内核 boot_id，禁止环境或 RPC 提供启动身份。"""

    descriptor = os.open(path, os.O_RDONLY | int(getattr(os, "O_NOFOLLOW", 0)) | os.O_CLOEXEC)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or stat.S_IMODE(before.st_mode) != 0o444:
            raise OSError("boot id identity")
        raw = os.read(descriptor, 129)
        after = os.fstat(descriptor)
        if not 0 < len(raw) <= 128 or not same_file_snapshot_v1(before, after):
            raise OSError("boot id changed")
    finally:
        os.close(descriptor)
    value = raw.decode("ascii", errors="strict").strip()
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError):
        raise LocalLauncherFailure("broker_boot_identity_unavailable") from None
    if str(parsed) != value:
        raise LocalLauncherFailure("broker_boot_identity_unavailable")
    return value


def _require_broker_socket_v1(path: Path, *, directory_fd: int | None = None) -> None:
    """核对 invocation socket 的 root、服务组和 0660 身份。"""

    value = os.stat(path, dir_fd=directory_fd, follow_symlinks=False)
    if (
        not stat.S_ISSOCK(value.st_mode)
        or value.st_uid != 0
        or value.st_gid != KNOWLEDGE_SERVICE_GID_V1
        or stat.S_IMODE(value.st_mode) != 0o660
    ):
        raise OSError("broker socket identity")


def _peer_credentials_v1(connection: socket.socket) -> tuple[int, int, int]:
    """只从 Linux `SO_PEERCRED` 读取 PID/UID/GID，不信任请求自述。"""

    try:
        raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid, uid, gid = struct.unpack("3i", raw)
    except (OSError, struct.error, AttributeError):
        raise LocalLauncherFailure("broker_peer_not_permitted") from None
    if pid <= 0 or uid < 0 or gid < 0:
        raise LocalLauncherFailure("broker_peer_not_permitted")
    return pid, uid, gid


def _receive_broker_frame_v1(
    connection: socket.socket,
    *,
    monotonic_deadline: float | None = None,
) -> tuple[bytes, tuple[int, ...]] | None:
    """严格接收 frame/SCM_RIGHTS，并在解析失败时关闭内核已安装的全部 FD。"""

    ancillary_size = socket.CMSG_SPACE(array.array("i", [0, 0]).itemsize * 2)
    descriptors: list[int] = []
    ownership_transferred = False
    try:
        try:
            _apply_broker_socket_deadline_v1(connection, monotonic_deadline)
            first, ancillary, flags, _address = connection.recvmsg(
                _MAX_BROKER_FRAME_BYTES + 4,
                ancillary_size,
                getattr(socket, "MSG_CMSG_CLOEXEC", 0),
            )
        except TimeoutError:
            raise LocalLauncherFailure("broker_rpc_timeout") from None
        # SCM_RIGHTS 一旦到达 recvmsg，FD 已安装到本进程。必须先登记所有
        # 完整整数，再判断截断或后续 frame，才能在每个拒绝分支可靠回收。
        for level, kind, data in ancillary:
            if level != socket.SOL_SOCKET or kind != socket.SCM_RIGHTS:
                raise LocalLauncherFailure("broker_ancillary_invalid")
            values = array.array("i")
            usable = len(data) - (len(data) % values.itemsize)
            if usable:
                values.frombytes(data[:usable])
                descriptors.extend(values.tolist())
            if not data or usable != len(data):
                raise LocalLauncherFailure("broker_ancillary_invalid")
        if os.name != "posix" or any(
            descriptor < 0 or not (fcntl.fcntl(descriptor, fcntl.F_GETFD) & fcntl.FD_CLOEXEC)
            for descriptor in descriptors
        ):
            raise LocalLauncherFailure("broker_ancillary_invalid")
        if flags & (getattr(socket, "MSG_CTRUNC", 0) | getattr(socket, "MSG_TRUNC", 0)):
            raise LocalLauncherFailure("broker_frame_truncated")
        if not first:
            if descriptors:
                raise LocalLauncherFailure("broker_ancillary_invalid")
            ownership_transferred = True
            return None
        buffer = bytearray(first)
        while len(buffer) < 4:
            _apply_broker_socket_deadline_v1(connection, monotonic_deadline)
            chunk = connection.recv(4 - len(buffer))
            if not chunk:
                raise LocalLauncherFailure("broker_frame_truncated")
            buffer.extend(chunk)
        length = int.from_bytes(buffer[:4], "big")
        if not 0 < length <= _MAX_BROKER_FRAME_BYTES or len(buffer) > length + 4:
            raise LocalLauncherFailure("broker_frame_length_invalid")
        while len(buffer) < length + 4:
            _apply_broker_socket_deadline_v1(connection, monotonic_deadline)
            chunk = connection.recv(length + 4 - len(buffer))
            if not chunk:
                raise LocalLauncherFailure("broker_frame_truncated")
            buffer.extend(chunk)
        ownership_transferred = True
        return bytes(buffer[4:]), tuple(descriptors)
    finally:
        if not ownership_transferred:
            for descriptor in descriptors:
                with suppress(OSError):
                    os.close(descriptor)


def _apply_broker_socket_deadline_v1(
    connection: socket.socket,
    monotonic_deadline: float | None,
) -> None:
    """把同一 RPC 的绝对单调时间预算应用到每次内核读取。"""

    if monotonic_deadline is None:
        return
    remaining = monotonic_deadline - time.monotonic()
    if remaining <= 0:
        raise LocalLauncherFailure("broker_rpc_timeout")
    connection.settimeout(remaining)


def _send_broker_response_v1(
    connection: socket.socket,
    *,
    request: OneShotBrokerRequestV1,
    result: Mapping[str, object],
    response_descriptor: _BrokerResponseDescriptorV1 | None,
) -> None:
    """发送规范成功响应；可选只读描述符在消费确认前保持打开。"""

    payload = canonical_json_bytes_v1(
        {
            "schema_version": 1,
            "launcher_invocation_ref": request.launcher_invocation_ref,
            "sequence": request.sequence,
            "action_code": request.action_code.value,
            "outcome": "succeeded",
            "result": dict(result),
            "failure_code": None,
        }
    )
    frame = len(payload).to_bytes(4, "big") + payload
    if response_descriptor is None:
        connection.sendall(frame)
        return
    try:
        rights = array.array("i", [response_descriptor.descriptor]).tobytes()
        sent = connection.sendmsg([frame], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)])
        if sent < len(frame):
            connection.sendall(frame[sent:])
        previous_timeout = connection.gettimeout()
        connection.settimeout(_BROKER_ACK_TIMEOUT_SECONDS)
        try:
            try:
                acknowledged = connection.recv(1)
            except OSError:
                raise LocalLauncherFailure("broker_response_descriptor_ack_missing") from None
            if acknowledged != b"\x06":
                raise LocalLauncherFailure("broker_response_descriptor_ack_missing")
        finally:
            connection.settimeout(previous_timeout)
        if isinstance(response_descriptor, _ProducerResultDescriptorV1):
            _verify_producer_result_descriptor_v1(response_descriptor)
        else:
            _verify_sealed_observation_descriptor_v1(response_descriptor)
    finally:
        os.close(response_descriptor.descriptor)


def _send_broker_failure_v1(
    connection: socket.socket,
    *,
    request: OneShotBrokerRequestV1 | None,
    launcher_invocation_ref: str,
    failure_code: str,
) -> None:
    """只返回稳定失败代码，不回显路径、参数、PID、label 或 Secret。"""

    sequence = request.sequence if request is not None else 0
    action_code = request.action_code.value if request is not None else "invalid"
    payload = canonical_json_bytes_v1(
        {
            "schema_version": 1,
            "launcher_invocation_ref": launcher_invocation_ref,
            "sequence": sequence,
            "action_code": action_code,
            "outcome": "failed",
            "result": None,
            "failure_code": failure_code,
        }
    )
    with suppress(OSError):
        connection.sendall(len(payload).to_bytes(4, "big") + payload)


def _read_broker_input_descriptor_v1(descriptor: int) -> bytes:
    """稳定有界读取一个 O_RDONLY 普通文件描述符，不信任其原路径或描述符数字。"""

    if os.name != "posix":
        raise LocalLauncherFailure("broker_descriptor_invalid")
    access_mode = fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE
    before = os.fstat(descriptor)
    anonymous_sealed = before.st_nlink == 0 and fcntl.fcntl(descriptor, fcntl.F_GET_SEALS) == (
        fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE
    )
    if (
        access_mode != os.O_RDONLY
        or not stat.S_ISREG(before.st_mode)
        or (before.st_nlink != 1 and not anonymous_sealed)
        or not 0 < before.st_size <= _MAX_TASK_INPUT_BYTES
    ):
        raise LocalLauncherFailure("broker_descriptor_invalid")
    chunks: list[bytes] = []
    offset = 0
    while offset < before.st_size:
        chunk = os.pread(descriptor, min(_READ_CHUNK, before.st_size - offset), offset)
        if not chunk:
            raise LocalLauncherFailure("broker_descriptor_invalid")
        chunks.append(chunk)
        offset += len(chunk)
    after = os.fstat(descriptor)
    if not same_file_snapshot_v1(before, after):
        raise LocalLauncherFailure("broker_descriptor_changed")
    return b"".join(chunks)


def _open_broker_producer_result_v1(
    task_result_root: Path, outbox_ref: str, *, verify_directory: Callable[[], None],
) -> _ProducerResultDescriptorV1:
    """按原任务完整挂载树、所有者和权限打开结果，并保持到消费确认后复核。"""

    if _UUIDV7_TEXT.fullmatch(outbox_ref) is None:
        raise LocalLauncherFailure("broker_producer_result_invalid")
    directory = task_result_root / outbox_ref
    path = directory / "result.json"
    try:
        verify_directory()
        directory_snapshot = os.lstat(directory)
        if (
            not stat.S_ISDIR(directory_snapshot.st_mode)
            or stat.S_IMODE(directory_snapshot.st_mode) != _TASK_RESULT_DIRECTORY_MODE
        ):
            raise OSError("producer result directory identity")
        descriptor = os.open(
            path,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        )
    except (OSError, ValueError):
        raise LocalLauncherFailure("broker_producer_result_invalid") from None
    try:
        verify_directory()
        snapshot = os.fstat(descriptor)
        if (
            not stat.S_ISREG(snapshot.st_mode)
            or snapshot.st_nlink != 1
            or stat.S_IMODE(snapshot.st_mode) != _TASK_RESULT_FILE_MODE
            or snapshot.st_uid != directory_snapshot.st_uid
            or snapshot.st_gid != directory_snapshot.st_gid
            or not 0 < snapshot.st_size <= _MAX_TASK_RESULT_BYTES
            or not same_file_snapshot_v1(directory_snapshot, os.lstat(directory))
        ):
            raise OSError("producer result identity")
        return _ProducerResultDescriptorV1(
            descriptor,
            path,
            snapshot,
            directory,
            directory_snapshot,
            verify_directory,
        )
    except BaseException:
        os.close(descriptor)
        raise LocalLauncherFailure("broker_producer_result_invalid") from None


def _verify_producer_result_descriptor_v1(producer_result: _ProducerResultDescriptorV1) -> None:
    """消费后复核打开句柄与固定名字仍指向同一未改写 inode。"""

    opened = os.fstat(producer_result.descriptor)
    named = os.lstat(producer_result.path)
    producer_result.verify_directory()
    if not (
        same_file_snapshot_v1(producer_result.snapshot, opened)
        and same_file_snapshot_v1(opened, named)
        and os.path.samestat(opened, named)
        and same_file_snapshot_v1(
            producer_result.directory_snapshot,
            os.lstat(producer_result.directory),
        )
    ):
        raise LocalLauncherFailure("broker_producer_result_changed")


def _registered_result_field_names_v1(
    profile: OneShotProducerProfileV1, task_input: OneShotTaskInputV1,
) -> tuple[str, ...]:
    """核对安装合同的通用结果，再从共享领域定义选择原任务的完整结果变体。"""
    try:
        task_type = profile.task_type
        if not isinstance(task_type, OutboxTaskTypeV1):
            raise ValueError("direct worker has no result.json profile")
        base = require_producer_result_profile_v1(task_type)
        locked = json.loads(profile.locked_profile_canonical_bytes)
        result_profile = locked["producer_result_profile"]
        if (profile.task_result_profile_id != base.profile_id
                or task_input.task_code != task_type.value
                or not isinstance(result_profile, Mapping)
                or result_profile.get("task_code") != task_type.value
                or result_profile.get("result_fields") != {
                    item.field_name: item.field_type.value for item in base.result_fields
                }):
            raise ValueError("producer result profile")
        selected = require_producer_result_profile_v1(task_type, task_input=task_input.task_input_object())
        return tuple(sorted(selected.result_field_names))
    except (KeyError, TypeError, ValueError):
        raise LocalLauncherFailure("task_authoritative_observation_profile_invalid") from None


def _create_sealed_observation_descriptor_v1(raw: bytes) -> _SealedObservationDescriptorV1:
    """把已验证规范记录写入匿名 memfd，四 seal 后只保留 O_RDONLY 句柄。"""

    if (
        os.name != "posix"
        or not isinstance(raw, bytes)
        or not 0 < len(raw) <= _MAX_TASK_RESULT_BYTES
        or not hasattr(os, "memfd_create")
    ):
        raise LocalLauncherFailure("task_authoritative_observation_descriptor_invalid")
    writable = os.memfd_create(
        "lyraflock-kb-qdrant-observation-v1",
        flags=os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING,
    )
    readonly: int | None = None
    try:
        os.fchmod(writable, 0o400)
        offset = 0
        while offset < len(raw):
            written = os.write(writable, raw[offset:])
            if written <= 0:
                raise OSError("observation short write")
            offset += written
        os.fsync(writable)
        required_seals = fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE
        fcntl.fcntl(writable, fcntl.F_ADD_SEALS, required_seals)
        readonly = os.open(
            f"/proc/self/fd/{writable}",
            os.O_RDONLY | os.O_CLOEXEC,
        )
        snapshot = os.fstat(readonly)
        if (
            (fcntl.fcntl(readonly, fcntl.F_GETFL) & os.O_ACCMODE) != os.O_RDONLY
            or fcntl.fcntl(readonly, fcntl.F_GET_SEALS) != required_seals
            or not stat.S_ISREG(snapshot.st_mode)
            or snapshot.st_nlink != 0
            or snapshot.st_size != len(raw)
        ):
            raise OSError("sealed observation identity")
        result = _SealedObservationDescriptorV1(descriptor=readonly, snapshot=snapshot)
        readonly = None
        return result
    except (OSError, ValueError):
        raise LocalLauncherFailure("task_authoritative_observation_descriptor_invalid") from None
    finally:
        with suppress(OSError):
            os.close(writable)
        if readonly is not None:
            with suppress(OSError):
                os.close(readonly)


def _verify_sealed_observation_descriptor_v1(
    observation: _SealedObservationDescriptorV1,
) -> None:
    """客户端 ACK 后证明宿主保留句柄仍是同一只读四 seal 匿名 inode。"""

    required_seals = fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE
    current = os.fstat(observation.descriptor)
    if (
        os.name != "posix"
        or not same_file_snapshot_v1(observation.snapshot, current)
        or current.st_nlink != 0
        or (fcntl.fcntl(observation.descriptor, fcntl.F_GETFL) & os.O_ACCMODE) != os.O_RDONLY
        or fcntl.fcntl(observation.descriptor, fcntl.F_GET_SEALS) != required_seals
    ):
        raise LocalLauncherFailure("task_authoritative_observation_descriptor_changed")


class PosixOneShotBrokerClientTransportV1:
    """容器内只连接固定 Unix socket，并以 sendmsg/recvmsg 交换规范 RPC 与 FD。"""

    def __init__(self, *, socket_path: Path = Path(LAUNCHER_HOST_BROKER_TARGET_V1)) -> None:
        """测试可替换完整绝对 socket；生产零参数路径不可由 argv 或环境改变。

        参数:
            socket_path（Path）表示一次调用独占的 broker Unix socket 路径。
        """

        if not isinstance(socket_path, Path) or not is_host_absolute_path_v1(socket_path):
            raise ValueError("broker socket_path 必须为绝对 Path")
        self._socket_path = socket_path
        self._connection: socket.socket | None = None
        self._connected_once = False
        self._response_descriptor_ack_pending = False

    def exchange(
        self,
        request: OneShotBrokerRequestV1,
        *,
        input_fd: int | None = None,
    ) -> OneShotBrokerExchangeResultV1:
        """发送固定请求；launch 和访问诊断绑定各带一个 FD，其余动作不带 FD。

        参数:
            request（OneShotBrokerRequestV1）表示已类型化的一次性任务请求。
            input_fd（int | None）表示启动输入或原访问记录的唯一只读描述符。

        返回:
            OneShotBrokerExchangeResultV1: broker 返回的响应和可选结果描述符。
        """

        if self._response_descriptor_ack_pending:
            raise LocalLauncherFailure("broker_response_descriptor_ack_pending")
        expects_fd = request.action_code in {
            OneShotBrokerActionV1.LAUNCH,
            OneShotBrokerActionV1.BIND_TASK_RECONCILE,
            OneShotBrokerActionV1.VERIFY_DELETION_CLAIM,
        }
        if expects_fd is not (type(input_fd) is int and input_fd >= 0):
            raise LocalLauncherFailure("broker_descriptor_count_invalid")
        connection = self._connect_v1()
        response_budget_seconds = {
            OneShotBrokerActionV1.PREFLIGHT: _BROKER_PREFLIGHT_RESPONSE_BUDGET_SECONDS,
            OneShotBrokerActionV1.LAUNCH: _BROKER_LAUNCH_RESPONSE_BUDGET_SECONDS,
            OneShotBrokerActionV1.DIAGNOSE_TASK: 1200,
        }.get(request.action_code, _BROKER_CONTROL_RESPONSE_BUDGET_SECONDS)
        monotonic_deadline = time.monotonic() + response_budget_seconds
        payload = request.canonical_bytes
        frame = len(payload).to_bytes(4, "big") + payload
        received_descriptors: tuple[int, ...] = ()
        try:
            _apply_broker_socket_deadline_v1(connection, monotonic_deadline)
            if input_fd is None:
                connection.sendall(frame)
            else:
                rights = array.array("i", [input_fd]).tobytes()
                sent = connection.sendmsg([frame], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)])
                if sent < len(frame):
                    _apply_broker_socket_deadline_v1(connection, monotonic_deadline)
                    connection.sendall(frame[sent:])
            received = _receive_broker_frame_v1(connection, monotonic_deadline=monotonic_deadline)
            if received is None:
                raise LocalLauncherFailure("broker_connection_closed")
            response_payload, descriptors = received
            received_descriptors = descriptors
            result = _parse_broker_response_v1(response_payload, request=request)
            descriptor_actions = {
                OneShotBrokerActionV1.INSPECT_TASK_RESIDUAL,
                OneShotBrokerActionV1.OBSERVE_APPLICATION_INTERRUPTION,
                OneShotBrokerActionV1.OBSERVE,
                OneShotBrokerActionV1.AUTHORITATIVE_OBSERVE,
                OneShotBrokerActionV1.BIND_TASK_RECONCILE,
                OneShotBrokerActionV1.DIAGNOSE_TASK,
            }
            if len(descriptors) > 1 or (descriptors and request.action_code not in descriptor_actions):
                raise LocalLauncherFailure("broker_descriptor_count_invalid")
            response_descriptor_fd = descriptors[0] if descriptors else None
            self._response_descriptor_ack_pending = response_descriptor_fd is not None
            received_descriptors = ()
            return OneShotBrokerExchangeResultV1(
                result=result,
                response_descriptor_fd=response_descriptor_fd,
            )
        except BaseException:
            for descriptor in received_descriptors:
                with suppress(OSError):
                    os.close(descriptor)
            self.close()
            raise

    def acknowledge_response_descriptor(self) -> None:
        """发送一个无 payload ACK，使宿主复核并关闭其同 inode 句柄。"""

        connection = self._connection
        if connection is None or not self._response_descriptor_ack_pending:
            raise LocalLauncherFailure("broker_response_descriptor_ack_invalid")
        try:
            connection.sendall(b"\x06")
        except OSError:
            self.close()
            raise LocalLauncherFailure("broker_response_descriptor_ack_failed") from None
        self._response_descriptor_ack_pending = False

    def close(self) -> None:
        """关闭唯一连接；未确认响应描述符时让宿主失败关闭本次会话。"""

        connection = self._connection
        self._connection = None
        self._response_descriptor_ack_pending = False
        if connection is not None:
            with suppress(OSError):
                connection.close()

    def _connect_v1(self) -> socket.socket:
        """只建立 AF_UNIX stream，不读取代理、HTTP 或环境变量。"""

        if self._connection is None and self._connected_once:
            raise LocalLauncherFailure("broker_connection_closed")
        if os.name != "posix":
            raise LocalLauncherFailure("broker_transport_unavailable")
        if self._connection is None:
            # 宿主每 invocation 只接一个 peer；关闭后重新连接会进入无人 accept 的监听队列。
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.settimeout(5)
            try:
                connection.connect(os.fspath(self._socket_path))
            except OSError:
                connection.close()
                raise LocalLauncherFailure("broker_transport_unavailable") from None
            self._connection = connection
            self._connected_once = True
        return self._connection


def _parse_broker_response_v1(
    payload: bytes,
    *,
    request: OneShotBrokerRequestV1,
) -> Mapping[str, object]:
    """严格解析与请求身份相同的 broker 响应，失败只返回稳定代码。"""

    document = _decode_unique_object(payload)
    expected_fields = {
        "schema_version",
        "launcher_invocation_ref",
        "sequence",
        "action_code",
        "outcome",
        "result",
        "failure_code",
    }
    if (
        set(document) != expected_fields
        or type(document.get("schema_version")) is not int
        or document.get("schema_version") != 1
        or document.get("launcher_invocation_ref") != request.launcher_invocation_ref
        or type(document.get("sequence")) is not int
        or document.get("sequence") != request.sequence
        or document.get("action_code") != request.action_code.value
        or not hmac.compare_digest(payload, canonical_json_bytes_v1(document))
    ):
        raise LocalLauncherFailure("broker_response_identity_invalid")
    if document.get("outcome") == "failed":
        failure_code = document.get("failure_code")
        if (
            not isinstance(failure_code, str)
            or re.fullmatch(r"[a-z][a-z0-9_.:-]{0,127}", failure_code) is None
            or document.get("result") is not None
        ):
            raise LocalLauncherFailure("broker_response_identity_invalid")
        raise LocalLauncherFailure(failure_code)
    result = document.get("result")
    if document.get("outcome") != "succeeded" or document.get("failure_code") is not None:
        raise LocalLauncherFailure("broker_response_identity_invalid")
    if not isinstance(result, Mapping):
        raise LocalLauncherFailure("broker_response_identity_invalid")
    return dict(result)


class PosixSealedCallerExecKernelV1:
    """执行固定 FD3 memfd 密封与同 PID launcher execve。"""

    def __init__(self, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1) -> None:
        self._deployment_paths = deployment_paths

    def exec_same_process_with_sealed_record(
        self,
        *,
        record: Mapping[str, object],
        launcher_argv: tuple[str, ...],
    ) -> Never:
        """执行唯一 POSIX 实现；成功的 ``execve`` 不会返回。"""

        _exec_with_caller_handoff_v1(
            handoff=record, exact_argv=launcher_argv, deployment_paths=self._deployment_paths,
        )
        raise OSError("launcher execve unexpectedly returned")


class PosixSealedCallerAuthenticatorV1:
    """以来源专属 sealed memfd 在精确环境 exec 前后绑定本次调用者。

    该适配器只处理 launcher 身份，不读取候选、不执行 binding probe，也不接触
    Docker、数据库或 Secret。固定 FD 已存在时只能走第二阶段；任何错误均直接拒绝，
    不会关闭 FD 后重新尝试第一阶段。
    """

    def __init__(
        self, *, exec_kernel: SealedCallerExecKernelPort | None = None,
        deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    ) -> None:
        """允许纯单测替换唯一不可移植动作，不允许替换身份观察或协议常量。

        参数:
            exec_kernel（SealedCallerExecKernelPort | None）表示仅供测试替换的同 PID 执行端口。
        """

        self._deployment_paths = deployment_paths
        self._exec_kernel = (
            PosixSealedCallerExecKernelV1(deployment_paths=deployment_paths) if exec_kernel is None else exec_kernel
        )

    def authenticate_or_exec(
        self,
        *,
        command_family: LocalCommandFamilyV1,
        arguments: tuple[str, ...],
    ) -> AuthenticatedLocalCallerV1:
        """消费一次 handoff；缺少 handoff 时认证来源并以同一 PID 干净执行。

        参数:
            command_family（LocalCommandFamilyV1）表示当前入口声明的本机命令族。
            arguments（tuple[str, ...]）表示同 PID 重执行时保留的静态参数。

        返回:
            AuthenticatedLocalCallerV1: 已封存且只能消费一次的调用者身份。
        """

        try:
            if os.name != "posix" or not isinstance(command_family, LocalCommandFamilyV1):
                raise OSError("unsupported launcher host")
            source = _caller_source_for_family_v1(command_family, arguments=arguments)
            exact_argv = (os.fspath(self._deployment_paths.host_path(_LAUNCHER_PATH)), *arguments)
            _require_launcher_argv_v1(exact_argv, deployment_paths=self._deployment_paths)
            if _handoff_fd_present_v1():
                return _consume_caller_handoff_v1(
                    expected_source=source,
                    exact_argv=exact_argv,
                    deployment_paths=self._deployment_paths,
                )
            handoff = _build_caller_handoff_v1(
                source=source,
                exact_argv=exact_argv,
                deployment_paths=self._deployment_paths,
            )
            self._exec_kernel.exec_same_process_with_sealed_record(
                record=handoff,
                launcher_argv=exact_argv,
            )
        except LocalLauncherFailure:
            raise
        except (KeyError, OSError, RuntimeError, subprocess.SubprocessError, ValueError):
            raise LocalLauncherFailure("caller_not_permitted") from None
        raise LocalLauncherFailure("caller_not_permitted")


def start_task_followup_v1(
    task_type: OutboxTaskTypeV1, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> None:
    """数据库阳性任务事实只映射到已安装固定后台服务；不接受任意 unit 或路径。"""
    from knowledge_base.domain.governance.control import background_control_units_v1

    selected = next((item for item in background_control_units_v1() if item.task_type is task_type), None)
    if selected is None:
        raise LocalLauncherFailure("management_followup_invalid")
    _require_physical_root_v1()
    try:
        _require_followup_service_v1(task_type, deployment_paths=deployment_paths)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise LocalLauncherFailure("management_followup_unavailable") from None
    _start_followup_unit_v1(
        (deployment_paths.systemd_unit(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1)) + selected.unit_code + ".service",
        deployment_paths=deployment_paths,
    )


def _require_followup_service_v1(
    task_type: OutboxTaskTypeV1, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> None:
    """在唤醒时核实际加载的同一固定服务，不复用较早调用中的观察结果。"""
    from knowledge_base.adapters.execution.launcher_host_observation import observe_loaded_control_units_v1

    observe_loaded_control_units_v1(task_types=(task_type,), deployment_paths=deployment_paths)


def start_processing_followup_v1(
    follow_up: ManagementFollowUpV1, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> None:
    """唤醒已类型化导入/构建操作对应的唯一模板单元。"""

    if not isinstance(follow_up, ManagementFollowUpV1):
        raise LocalLauncherFailure("management_followup_invalid")
    _require_physical_root_v1()
    unit = (
        (deployment_paths.systemd_unit(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1))
        + follow_up.processing_kind.template_unit_code
        + follow_up.operation_ref
        + ".service"
    )
    _start_followup_unit_v1(unit, deployment_paths=deployment_paths)


def _start_followup_unit_v1(unit: str, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1) -> None:
    """只启动调用方已由封闭合同选择出的 systemd 单元。"""

    command = _launcher_management_start_command_v1(unit, deployment_paths=deployment_paths)
    try:
        subprocess.run(
            command.argv,
            check=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={"PATH": _EXACT_LAUNCHER_PATH, "LANG": "C.UTF-8", "TZ": "UTC"},
        )
    except (OSError, subprocess.SubprocessError):
        raise LocalLauncherFailure("management_followup_unavailable") from None


@contextmanager
def hold_control_container_slot_v1(
    deployment_paths: DeploymentPathsV1, plan: LocalCommandPlanV1,
) -> Iterator[ImportProcessingSlotV1 | None]:
    """为已认证的命令租用固定地址。备份和迁移持有宿主独占锁。"""
    deployment_paths.require_unchanged()
    root = deployment_paths.host_path(_CONTEXT_ROOT)
    # outbox 槽串行保护后台写入及其维护地址。导入可同时取得另一个控制地址。
    shared = (plan.uses_import_control_slot
              or plan.command_family in {LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING,
                                         LocalCommandFamilyV1.ADMINISTRATIVE_OBSERVATION}
              or plan.management_follow_up is not None and plan.management_follow_up.processing_kind
              is AdministrativeProcessingKindV1.IMPORT
              or plan.internal_task_set is InternalDueTaskSetV1.QDRANT_CONTROL)
    with ExitStack() as owned:
        parent, _ = owned.enter_context(open_trusted_root_parent_v1(
            root / "sentinel", approved_root=deployment_paths.approved_root,
        ))
        if stat.S_IMODE(os.fstat(parent.descriptor).st_mode) != 0o700:
            raise LocalLauncherFailure("launcher_context_root_invalid")
        if not shared:
            # 所有运行中的共享命令都持有父锁。独占命令无需再等待子地址，避免锁顺序反转。
            fcntl.flock(parent.descriptor, fcntl.LOCK_EX)
            verify_trusted_root_directory_v1(parent)
            deployment_paths.require_unchanged()
            yield None
            return
        # 只在建立固定锁目录及实际执行时持共享锁，地址排队者不延长正在执行的导入租约。
        fcntl.flock(parent.descriptor, fcntl.LOCK_SH)
        outbox = None
        if plan.command_family in {
            LocalCommandFamilyV1.INTERNAL_MAINTENANCE, LocalCommandFamilyV1.INTERNAL_BACKUP_CONTROL,
        }:
            # 维护领取同时需要待办锁和固定地址。任一地址忙时让其他可执行的维护继续。
            # 与导入共用地址的删除协调器也必须持有待办锁。
            with suppress(FileExistsError):
                os.mkdir("outbox-slot", mode=0o700, dir_fd=parent.descriptor)
            outbox, _ = owned.enter_context(open_trusted_root_parent_v1(
                root / "outbox-slot" / "sentinel", approved_root=deployment_paths.approved_root,
            ))
            if stat.S_IMODE(os.fstat(outbox.descriptor).st_mode) != 0o700:
                raise LocalLauncherFailure("launcher_context_root_invalid")
        slots: tuple[ImportProcessingSlotV1 | None, ...] = (
            tuple(ImportProcessingSlotV1) if plan.uses_import_control_slot else (None,)
        )
        candidates = []
        for slot in slots:
            # Qdrant 控制与 PostgreSQL 清理子进程共用受 outbox 槽保护的维护地址。
            if plan.internal_task_set is InternalDueTaskSetV1.QDRANT_CONTROL:
                name = "maintenance-slot"
            else:
                name = "control-slot" if slot is None else f"import-slot-{slot.value}"
            with suppress(FileExistsError):
                os.mkdir(name, mode=0o700, dir_fd=parent.descriptor)
            directory, _ = owned.enter_context(open_trusted_root_parent_v1(
                root / name / "sentinel", approved_root=deployment_paths.approved_root,
            ))
            if stat.S_IMODE(os.fstat(directory.descriptor).st_mode) != 0o700:
                raise LocalLauncherFailure("launcher_context_root_invalid")
            candidates.append((slot, directory))
        fcntl.flock(parent.descriptor, fcntl.LOCK_UN)
        slot, directory = _acquire_control_address_v1(candidates, outbox)
        fcntl.flock(parent.descriptor, fcntl.LOCK_SH)
        if outbox is not None:
            verify_trusted_root_directory_v1(outbox)
        verify_trusted_root_directory_v1(parent)
        verify_trusted_root_directory_v1(directory)
        deployment_paths.require_unchanged()
        yield slot


def _acquire_control_address_v1(
    candidates: list[tuple[ImportProcessingSlotV1 | None, TrustedRootDirectoryV1]],
    outbox: TrustedRootDirectoryV1 | None,
) -> tuple[ImportProcessingSlotV1 | None, TrustedRootDirectoryV1]:
    """仅同时取得所需锁后运行。等待空地址不占用待办锁，运行期间仍独占它。"""
    if outbox is None and len(candidates) == 1:
        slot, directory = candidates[0]
        fcntl.flock(directory.descriptor, fcntl.LOCK_EX)
        return slot, directory
    while True:
        if outbox is not None:
            fcntl.flock(outbox.descriptor, fcntl.LOCK_EX)
        for slot, directory in candidates:
            try:
                fcntl.flock(directory.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            return slot, directory
        if outbox is not None:
            fcntl.flock(outbox.descriptor, fcntl.LOCK_UN)
        time.sleep(0.1)


class LauncherBindingVerifier(Protocol):
    """部署入口复核自己的运行身份及当前知识制品。"""

    def verify(
        self, binding_id: str, *, baseline: KnowledgeContractBaselineV1, observed_at: datetime,
    ) -> VerifiedRuntimeBindingRecordV1: ...


class PosixDockerLauncherRuntimeV1:
    """在固定 Linux 路径上暂存单文件并按精确 Docker profile 启动 kbctl。"""

    def __init__(
        self,
        *,
        binding_verifier: LauncherBindingVerifier,
        docker_binary: Path = _DOCKER,
        request_root: Path = _REQUEST_ROOT,
        context_root: Path = _CONTEXT_ROOT,
        secret_tmpfs_root: Path = _SECRET_TMPFS_ROOT,
        static_secret_root: Path = _STATIC_SECRET_ROOT,
        deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
        authenticated_caller: AuthenticatedLocalCallerV1 | None = None,
        docker_executor: PosixBoundedDockerExecutorV1 | None = None,
        build_tokenizer_resolver: Callable[[KnowledgeContractBaselineV1], TokenizerRuntimeBindingV1] | None = None,
    ) -> None:
        """允许测试替换完整绝对根；调用身份只能由 bootstrap 显式注入。

        参数:
            binding_verifier（LauncherBindingVerifier）表示对应部署方式的运行绑定核验器。
            docker_binary（Path）表示绝对 Docker CLI 路径。
            request_root（Path）表示行政请求的受管宿主根。
            context_root（Path）表示 launcher context 的受管宿主根。
            secret_tmpfs_root（Path）表示本次任务专用且结束后清理的 secret 工作目录根。
            static_secret_root（Path）表示只读静态 secret 根。
            deployment_paths（DeploymentPathsV1）表示部署方固定的宿主映射，容器目标与资源配置不变。
            authenticated_caller（AuthenticatedLocalCallerV1 | None）表示 bootstrap 注入的一次调用者身份。
            docker_executor（PosixBoundedDockerExecutorV1 | None）表示可选的已约束 Docker 执行器。
            build_tokenizer_resolver（Callable[[KnowledgeContractBaselineV1], TokenizerRuntimeBindingV1] | None）表示
                从同一已验证候选基线解析当前锁定分词器身份的可选工厂，仅最终构建核验使用。
        """

        roots = (docker_binary, request_root, context_root, secret_tmpfs_root, static_secret_root)
        if any(not isinstance(path, Path) or not is_host_absolute_path_v1(path) for path in roots):
            raise ValueError("Linux launcher 路径必须为绝对 Path")
        if docker_executor is not None and (
            not isinstance(docker_executor, PosixBoundedDockerExecutorV1)
            or docker_executor.docker_binary_v1 != docker_binary
            or docker_executor.client_environment_v1 is not DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET
        ):
            raise ValueError("Docker executor 无效")
        self._binding_verifier = binding_verifier
        self._docker = docker_binary
        self._docker_executor = docker_executor or PosixBoundedDockerExecutorV1(
            docker_binary=docker_binary,
            client_environment=DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET,
        )
        self._request_root = deployment_paths.host_path(request_root)
        self._context_root = deployment_paths.host_path(context_root)
        self._secret_tmpfs_root = deployment_paths.host_path(secret_tmpfs_root)
        self._static_secret_root = deployment_paths.host_path(static_secret_root)
        self._deployment_paths = deployment_paths
        self._baseline_file = deployment_paths.host_path(_BASELINE_FILE)
        self._authenticated_caller = authenticated_caller
        self._build_tokenizer_resolver = build_tokenizer_resolver

    def require_import_capacity(self) -> None:
        """在校验运行制品、准备容器之前核对本实例的磁盘与显存。"""
        from knowledge_base.adapters.execution.storage_capacity import require_online_import_capacity_v1

        require_online_import_capacity_v1(self._deployment_paths)

    def identify_caller(self) -> AuthenticatedLocalCallerV1:
        """返回已消费身份；缺少 bootstrap 注入时拒绝且不重新观察宿主。

        返回:
            AuthenticatedLocalCallerV1: bootstrap 已认证并注入的调用者身份。
        """

        caller = self._authenticated_caller
        if not isinstance(caller, AuthenticatedLocalCallerV1):
            raise LocalLauncherFailure("caller_not_permitted")
        return caller

    def verify_binding(
        self,
        binding_id: str,
        *,
        baseline: KnowledgeContractBaselineV1,
        observed_at: datetime,
    ) -> VerifiedRuntimeBindingRecordV1:
        """委托唯一验证记录核验器重跑该 binding 的注册探针。

        参数:
            binding_id（str）表示待复核的运行绑定标识。
            baseline（KnowledgeContractBaselineV1）表示当前知识合同基线。
            observed_at（datetime）表示调用方观察绑定的 UTC 时刻。

        返回:
            VerifiedRuntimeBindingRecordV1: 探针与记录一致后的运行绑定。
        """

        return self._binding_verifier.verify(binding_id, baseline=baseline, observed_at=observed_at)

    def stage_workspace(
        self,
        *,
        plan: LocalCommandPlanV1,
        context: LauncherContextV1,
        secret_id: str,
    ) -> LauncherWorkspaceV1:
        """在三个 root tmpfs 根下创建同 invocation 独占目录和最小只读文件。

        参数:
            plan（LocalCommandPlanV1）表示当前 launcher 调用的类型化执行计划。
            context（LauncherContextV1）表示需写入只读文件的调用上下文。
            secret_id（str）表示静态 secret 根中的精确文件标识。

        返回:
            LauncherWorkspaceV1: 已创建且身份受管的三类工作路径。
        """

        if _SAFE_SECRET_ID.fullmatch(secret_id) is None:
            raise LocalLauncherFailure("launcher_secret_unavailable")
        request_dir = self._request_root / context.invocation_ref
        context_dir = self._context_root / context.invocation_ref
        secret_dir = self._secret_tmpfs_root / context.invocation_ref
        request_file = (
            request_dir / LAUNCHER_REQUEST_TARGET_V1.name if plan.administrative_request_bytes is not None else None
        )
        context_file = context_dir / LAUNCHER_CONTEXT_TARGET_V1.name
        secret_file = secret_dir / secret_id
        tokenizer_binding = None
        tokenizer_bytes = None
        if plan.arguments[:2] == ("internal", "process-knowledge-version-build"):
            from knowledge_base.adapters.query.tokenizer_runtime_binding import (
                control_tokenizer_runtime_binding_bytes_v1,
            )
            from knowledge_base.domain.foundation.version import selected_knowledge_base_contract_version_v1

            if self._build_tokenizer_resolver is None:
                raise LocalLauncherFailure("tokenizer_runtime_identity_unavailable")
            tokenizer_binding = self._build_tokenizer_resolver(KnowledgeContractBaselineV1(
                document_version=selected_knowledge_base_contract_version_v1(),
                candidate_lock_digest=context.candidate_lock_digest,
                version_manifest_digest=context.version_manifest_digest,
            ))
            if not isinstance(tokenizer_binding, TokenizerRuntimeBindingV1):
                raise LocalLauncherFailure("tokenizer_runtime_identity_unavailable")
            tokenizer_bytes = control_tokenizer_runtime_binding_bytes_v1(tokenizer_binding, context=context)
        workspace = LauncherWorkspaceV1(
            invocation_ref=context.invocation_ref,
            request_file=request_file,
            context_file=context_file,
            baseline_file=self._baseline_file,
            secret_file=secret_file,
            secret_target=_SECRET_TARGET_ROOT / secret_id,
            build_tokenizer_binding=tokenizer_binding,
        )
        created_dirs: list[Path] = []
        created_files: list[Path] = []
        failure_code = "launcher_workspace_unavailable"
        try:
            self._deployment_paths.require_unchanged()
            for root in (self._request_root, self._context_root, self._secret_tmpfs_root):
                if self._deployment_paths.approved_root is not None:
                    with open_trusted_root_parent_v1(
                        root / "sentinel",
                        approved_root=self._deployment_paths.approved_root,
                    ):
                        pass
                require_root_tmpfs_directory_v1(root)
            self._deployment_paths.require_unchanged()
            _require_exact_file(self._baseline_file, owner_uid=0, owner_gid=0, mode=_BASELINE_MODE)
            directories = [context_dir, secret_dir]
            if request_file is not None:
                directories.insert(0, request_dir)
            for directory in directories:
                if self._deployment_paths.approved_root is None:
                    os.mkdir(directory, _ROOT_DIRECTORY_MODE)
                else:
                    with self._deployment_paths.open_host_parent(directory) as (parent, leaf):
                        os.mkdir(leaf, _ROOT_DIRECTORY_MODE, dir_fd=parent)
                created_dirs.append(directory)
                _require_exact_directory(directory, owner_uid=0, owner_gid=0, mode=_ROOT_DIRECTORY_MODE)
            if request_file is not None and plan.administrative_request_bytes is not None:
                _write_create_new(
                    request_file,
                    plan.administrative_request_bytes,
                    owner_uid=KNOWLEDGE_KBCTL_UID_V1,
                    owner_gid=KNOWLEDGE_SERVICE_GID_V1,
                    mode=_REQUEST_MODE,
                    deployment_paths=self._deployment_paths,
                )
                created_files.append(request_file)
            _write_create_new(
                context_file,
                context.canonical_bytes,
                owner_uid=KNOWLEDGE_KBCTL_UID_V1,
                owner_gid=KNOWLEDGE_SERVICE_GID_V1,
                mode=KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1,
                deployment_paths=self._deployment_paths,
            )
            created_files.append(context_file)
            from knowledge_base.adapters.execution.knowledge_service_endpoints_runtime import (
                control_service_endpoints_binding_bytes_v1,
            )

            _write_create_new(
                workspace.service_endpoints_file,
                control_service_endpoints_binding_bytes_v1(
                    self._deployment_paths.service_endpoints,
                    context=context,
                ),
                owner_uid=KNOWLEDGE_KBCTL_UID_V1,
                owner_gid=KNOWLEDGE_SERVICE_GID_V1,
                mode=KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1,
                deployment_paths=self._deployment_paths,
            )
            created_files.append(workspace.service_endpoints_file)
            if tokenizer_bytes is not None:
                _write_create_new(
                    workspace.build_tokenizer_file,
                    tokenizer_bytes,
                    owner_uid=KNOWLEDGE_KBCTL_UID_V1,
                    owner_gid=KNOWLEDGE_SERVICE_GID_V1,
                    mode=KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1,
                    deployment_paths=self._deployment_paths,
                )
                created_files.append(workspace.build_tokenizer_file)
            source_secret = self._static_secret_root / secret_id
            failure_code = "launcher_secret_unavailable"
            if self._deployment_paths.approved_root is None:
                secret_bytes = read_exact_regular_file_v1(
                    source_secret,
                    owner_uid=_ROOT_UID,
                    owner_gid=_ROOT_GID,
                    mode=_SECRET_MODE,
                    maximum_bytes=_MAX_SECRET_BYTES,
                )
            else:
                secret_bytes = read_trusted_root_regular_v1(
                    source_secret,
                    mode=_SECRET_MODE,
                    maximum_bytes=_MAX_SECRET_BYTES,
                    approved_root=self._deployment_paths.approved_root,
                )
            if not secret_bytes:
                raise OSError("empty secret")
            _write_create_new(
                secret_file,
                secret_bytes,
                owner_uid=KNOWLEDGE_KBCTL_UID_V1,
                owner_gid=KNOWLEDGE_SERVICE_GID_V1,
                mode=_SECRET_MODE,
                deployment_paths=self._deployment_paths,
            )
            created_files.append(secret_file)
            failure_code = "launcher_workspace_unavailable"
            self._deployment_paths.require_unchanged()
            return workspace
        except (OSError, ValueError):
            _cleanup_workspace_files(
                file_paths=tuple(created_files),
                created_dirs=tuple(created_dirs),
                deployment_paths=self._deployment_paths,
            )
            raise LocalLauncherFailure(failure_code) from None

    def resolve_image_reference(self, manifest_digest: str) -> str:
        """从本机 RepoDigests 稳定选择匹配的 `repository@manifest`，不接收 tag。

        参数:
            manifest_digest（str）表示知识合同基线要求的镜像清单摘要。

        返回:
            str: 本机匹配该摘要并通过实际镜像核验的稳定不可变引用。
        """

        _require_sha256(manifest_digest)
        result = _run_checked(
            _launcher_docker_command_v1(
                self._docker,
                "image",
                "ls",
                "--all",
                "--digests",
                "--no-trunc",
                "--format",
                "{{json .}}",
            ),
            timeout_seconds=30,
        )
        try:
            reference = select_local_immutable_reference_v1(manifest_digest, result.stdout)
        except ContainerImageIdentityError:
            raise LocalLauncherFailure("launcher_image_unavailable") from None
        inspect = _run_checked(
            _launcher_docker_command_v1(self._docker, "image", "inspect", reference),
            timeout_seconds=30,
        )
        try:
            lock = LocalLinuxAmd64ImageLockV1(
                immutable_reference=reference,
                linux_amd64_manifest_digest=manifest_digest,
            )
            verify_local_linux_amd64_image_v1(lock, inspect.stdout)
        except ContainerImageIdentityError:
            raise LocalLauncherFailure("launcher_image_unavailable") from None
        return reference

    def create_container(self, spec: KbctlContainerSpecV1) -> str:
        """把冻结 kbctl profile 收窄到共享 Docker 规格并创建、回读。

        参数:
            spec（KbctlContainerSpecV1）表示冻结的 kbctl 容器规格。

        返回:
            str: 创建并完成 profile 复核的完整容器标识。
        """

        self._deployment_paths.require_unchanged()
        docker_spec = _kbctl_docker_container_spec_v1(spec, deployment_paths=self._deployment_paths)
        try:
            self._docker_executor.require_image_volume_targets_covered(docker_spec)
        except DockerExecutorFailure as error:
            raise _launcher_create_failure_v1(error) from None
        try:
            container_id = self._docker_executor.create(docker_spec)
        except BaseException as error:
            try:
                _remove_owned_kbctl_containers_v1(self._docker_executor, docker_spec)
            except BaseException as cleanup_error:
                raise LocalLauncherFailure("launcher_cleanup_failed") from cleanup_error
            if isinstance(error, DockerExecutorFailure):
                raise _launcher_create_failure_v1(error) from None
            raise
        try:
            self._docker_executor.verify_created(container_id, docker_spec)
        except BaseException as primary_error:
            try:
                removed = self._docker_executor.remove_and_require_absent(container_id)
            except BaseException as cleanup_error:
                raise LocalLauncherFailure("launcher_cleanup_failed") from cleanup_error
            if not removed:
                raise LocalLauncherFailure("launcher_cleanup_failed") from primary_error
            if isinstance(primary_error, DockerExecutorFailure):
                raise _launcher_verify_failure_v1(primary_error) from None
            raise
        return container_id

    def start_container(self, container_id: str, *, spec: KbctlContainerSpecV1) -> AttachedControlOutputV1:
        """附着固定 ID，有界捕获 stdout 供应用核验私有执行结果对象，stderr 保持原通道。

        参数:
            container_id（str）表示待启动的完整容器标识。
            spec（KbctlContainerSpecV1）表示创建时的原计划，业务期限和收尾预算均由它确定。

        返回:
            AttachedControlOutputV1: Docker 退出码和未经换行转换的完整 stdout 字节。
        """

        _require_container_id(container_id)
        _validate_container_spec(spec, deployment_paths=self._deployment_paths)
        try:
            output = self._docker_executor.start_attached(
                container_id,
                timeout_seconds=spec.maximum_runtime_seconds,
            )
            return AttachedControlOutputV1(output.returncode, output.stdout.encode("utf-8"))
        except DockerExecutorFailure as error:
            if error.failure_code == "container_attached_start_timeout":
                raise LocalLauncherFailure("launcher_timeout") from None
            raise LocalLauncherFailure("launcher_container_start_failed") from None

    def remove_container(self, container_id: str) -> None:
        """只按已记录的 64 位 ID 强制删除，不使用名称、label 查询或通配符。

        参数:
            container_id（str）表示待删除的完整容器标识。
        """

        _require_container_id(container_id)
        try:
            removed = self._docker_executor.remove_and_require_absent(container_id)
        except DockerExecutorFailure:
            raise LocalLauncherFailure("launcher_cleanup_failed") from None
        if not removed:
            raise LocalLauncherFailure("launcher_cleanup_failed")

    def cleanup_workspace(self, workspace: LauncherWorkspaceV1) -> None:
        """逐个核对 invocation 路径后清理已知文件与三个精确空目录。

        参数:
            workspace（LauncherWorkspaceV1）表示本次调用创建的精确工作路径集合。
        """

        self._deployment_paths.require_unchanged()
        _validate_workspace_roots(
            workspace,
            request_root=self._request_root,
            context_root=self._context_root,
            secret_root=self._secret_tmpfs_root,
        )
        _cleanup_workspace_files(
            file_paths=tuple(
                path
                for path in (
                    workspace.request_file,
                    workspace.context_file,
                    workspace.service_endpoints_file,
                    workspace.build_tokenizer_file if workspace.build_tokenizer_binding is not None else None,
                    workspace.secret_file,
                )
                if path is not None
            ),
            created_dirs=(
                self._request_root / workspace.invocation_ref,
                self._context_root / workspace.invocation_ref,
                self._secret_tmpfs_root / workspace.invocation_ref,
            ),
            deployment_paths=self._deployment_paths,
        )


def _caller_source_for_family_v1(
    command_family: LocalCommandFamilyV1, *, arguments: tuple[str, ...] = ()
) -> LocalCallerSourceV1:
    """把已解析命令族绑定到唯一身份来源，不提供失败后的替代分支。"""

    if command_family in {
        LocalCommandFamilyV1.ADMINISTRATIVE_STATE_CHANGE,
        LocalCommandFamilyV1.ADMINISTRATIVE_OBSERVATION,
    }:
        return LocalCallerSourceV1.SUDO_OPERATOR
    if command_family is LocalCommandFamilyV1.INTERNAL_MAINTENANCE:
        if is_direct_root_due_command_v1(arguments):
            return LocalCallerSourceV1.DIRECT_ROOT
        return LocalCallerSourceV1.SYSTEMD_MAINTENANCE
    if command_family in {
        LocalCommandFamilyV1.DATABASE_MIGRATION,
        LocalCommandFamilyV1.INTERNAL_BACKUP_CONTROL,
        LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING,
        LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING,
    }:
        return LocalCallerSourceV1.DIRECT_ROOT
    raise ValueError("unsupported command family")


def _handoff_fd_present_v1() -> bool:
    """区分首次进入和第二阶段；非 EBADF 错误不能被当作 FD 缺失。"""

    try:
        os.fstat(_HANDOFF_FD)
    except OSError as error:
        if error.errno == errno.EBADF:
            return False
        raise
    return True


def _build_caller_handoff_v1(
    *,
    source: LocalCallerSourceV1,
    exact_argv: tuple[str, ...],
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> dict[str, object]:
    """在物理 root 进程中生成来源专属、字段完整且无额外字段的 handoff。"""

    _require_physical_root_v1()
    launcher_pid = os.getpid()
    launcher_starttime = _read_process_starttime_v1(launcher_pid)
    parent_pid = os.getppid()
    parent_starttime = _read_process_starttime_v1(parent_pid)
    _require_launcher_argv_v1(exact_argv, deployment_paths=deployment_paths)
    parent_device, parent_inode, parent_digest = _digest_executable_v1(
        Path(f"/proc/{parent_pid}/exe"),
        no_follow=False,
    )
    common: dict[str, object] = {
        "schema_version": 1,
        "caller_kind": source.value,
        "launcher_pid": launcher_pid,
        "launcher_starttime_ticks": str(launcher_starttime),
        "parent_pid": parent_pid,
        "parent_starttime_ticks": str(parent_starttime),
        "parent_executable_device": str(parent_device),
        "parent_executable_inode": str(parent_inode),
        "parent_executable_digest": parent_digest,
        "boot_id": _read_host_boot_id_v1(_HOST_BOOT_ID_FILE),
        "launcher_digest": _digest_executable_v1((deployment_paths.host_path(_LAUNCHER_PATH)), no_follow=True)[2],
        "sudo_uid": None,
        "sudo_gid": None,
        "sudo_user": None,
        "launcher_argv_digest": _canonical_digest_v1({"launcher_argv": list(exact_argv)}),
    }
    if source is LocalCallerSourceV1.SUDO_OPERATOR:
        common.update(_sudo_operator_handoff_fields_v1(parent_pid=parent_pid, deployment_paths=deployment_paths))
    elif source is LocalCallerSourceV1.SYSTEMD_MAINTENANCE:
        _require_no_sudo_entries_v1(_read_initial_environment_entries_v1())
        os.setgroups([])
        _verify_systemd_launcher_invocation_v1(exact_argv=exact_argv, deployment_paths=deployment_paths)
    else:
        _require_no_sudo_entries_v1(_read_initial_environment_entries_v1())
        root_account = pwd.getpwuid(0)
        if root_account.pw_name != "root" or root_account.pw_gid != 0:
            raise ValueError("root account identity")
    common["record_digest"] = _canonical_digest_v1(common)
    if set(common) != _CALLER_HANDOFF_FIELDS:
        raise ValueError("handoff field mismatch")
    if (
        os.getpid() != launcher_pid
        or _read_process_starttime_v1(launcher_pid) != launcher_starttime
        or os.getppid() != parent_pid
        or _read_process_starttime_v1(parent_pid) != parent_starttime
        or _digest_executable_v1(Path(f"/proc/{parent_pid}/exe"), no_follow=False)
        != (parent_device, parent_inode, parent_digest)
    ):
        raise OSError("process identity changed")
    return common


def _sudo_operator_handoff_fields_v1(
    *, parent_pid: int, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> dict[str, object]:
    """读取原始 SUDO 三元组，并与固定 sudo、passwd 和组目录双向核对。"""

    environment = _read_initial_environment_entries_v1()
    raw_uid = _unique_environment_value_v1(environment, "SUDO_UID")
    raw_gid = _unique_environment_value_v1(environment, "SUDO_GID")
    caller_user = _unique_environment_value_v1(environment, "SUDO_USER")
    if not (
        raw_uid.isascii()
        and raw_uid.isdecimal()
        and raw_gid.isascii()
        and raw_gid.isdecimal()
        and caller_user
        and "\x00" not in caller_user
    ):
        raise ValueError("sudo identity format")
    caller_uid = int(raw_uid)
    caller_gid = int(raw_gid)
    if not (0 < caller_uid <= 4_294_967_294 and 0 < caller_gid <= 4_294_967_294):
        raise ValueError("sudo identity range")

    parent_starttime = _read_process_starttime_v1(parent_pid)
    parent_device, parent_inode, parent_digest = _digest_executable_v1(
        Path(f"/proc/{parent_pid}/exe"),
        no_follow=False,
    )
    sudo_device, sudo_inode, sudo_digest = _digest_executable_v1(_SUDO, no_follow=True)
    if (parent_device, parent_inode, parent_digest) != (sudo_device, sudo_inode, sudo_digest):
        raise ValueError("sudo executable identity")
    _require_sudo_parent_credentials_v1(parent_pid, caller_uid=caller_uid, caller_gid=caller_gid)
    _sudo_account_group_digest_v1(
        caller_uid=caller_uid,
        caller_gid=caller_gid,
        caller_user=caller_user,
    deployment_paths=deployment_paths)
    if _read_process_starttime_v1(parent_pid) != parent_starttime or _digest_executable_v1(
        Path(f"/proc/{parent_pid}/exe"), no_follow=False
    ) != (parent_device, parent_inode, parent_digest):
        raise OSError("sudo parent changed")
    return {
        "sudo_uid": caller_uid,
        "sudo_gid": caller_gid,
        "sudo_user": caller_user,
    }


def _consume_caller_handoff_v1(
    *,
    expected_source: LocalCallerSourceV1,
    exact_argv: tuple[str, ...],
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> AuthenticatedLocalCallerV1:
    """稳定读取并关闭固定 FD，随后重新核对本次进程、父进程和调用来源字段。"""

    try:
        os.set_inheritable(_HANDOFF_FD, False)
        raw = _read_sealed_handoff_v1(_HANDOFF_FD)
        document = _parse_caller_handoff_record_v1(raw, expected_source=expected_source)
    finally:
        os.close(_HANDOFF_FD)

    _require_physical_root_v1()
    _require_exact_stage_two_environment_v1()
    _require_no_extra_descriptors_v1()
    _require_launcher_argv_v1(exact_argv, deployment_paths=deployment_paths)
    _require_common_handoff_identity_v1(document=document, exact_argv=exact_argv, deployment_paths=deployment_paths)

    if expected_source is LocalCallerSourceV1.SUDO_OPERATOR:
        caller_uid = _strict_uint32_v1(document.get("sudo_uid"), allow_zero=False)
        caller_gid = _strict_uint32_v1(document.get("sudo_gid"), allow_zero=False)
        caller_user = document.get("sudo_user")
        if not isinstance(caller_user, str) or not caller_user:
            raise ValueError("sudo user")
        parent_pid = _strict_positive_int_v1(document.get("parent_pid"))
        parent_starttime = _strict_uint64_decimal_string_v1(document.get("parent_starttime_ticks"))
        sealed_parent_identity = (
            _strict_uint64_decimal_string_v1(document.get("parent_executable_device")),
            _strict_uint64_decimal_string_v1(document.get("parent_executable_inode")),
            _required_sha256(document, "parent_executable_digest"),
        )
        parent_identity = _digest_executable_v1(Path(f"/proc/{parent_pid}/exe"), no_follow=False)
        if parent_identity != sealed_parent_identity:
            raise ValueError("sudo executable changed")
        _require_sudo_parent_credentials_v1(parent_pid, caller_uid=caller_uid, caller_gid=caller_gid)
        _sudo_account_group_digest_v1(
            caller_uid=caller_uid,
            caller_gid=caller_gid,
            caller_user=caller_user,
        deployment_paths=deployment_paths)
        if (
            os.getppid() != parent_pid
            or _read_process_starttime_v1(parent_pid) != parent_starttime
            or _digest_executable_v1(Path(f"/proc/{parent_pid}/exe"), no_follow=False) != sealed_parent_identity
        ):
            raise OSError("sudo parent changed")
        return AuthenticatedLocalCallerV1(
            source_code=expected_source,
            caller_uid=caller_uid,
            caller_gid=caller_gid,
            identity_code=_SUDO_OPERATOR_IDENTITY_CODE,
            facts_digest=_required_sha256(document, "record_digest"),
        )
    if expected_source is LocalCallerSourceV1.SYSTEMD_MAINTENANCE:
        if any(document.get(field) is not None for field in ("sudo_uid", "sudo_gid", "sudo_user")):
            raise ValueError("maintenance sudo fields")
        facts = _read_systemd_host_caller_facts_v1(exact_argv=exact_argv, deployment_paths=deployment_paths)
        facts_digest = _host_caller_facts_digest_v1(facts)
        return AuthenticatedLocalCallerV1(
            source_code=expected_source,
            caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
            caller_gid=KNOWLEDGE_SERVICE_GID_V1,
            identity_code=_MAINTENANCE_IDENTITY_CODE,
            facts_digest=facts_digest,
        )
    if any(document.get(field) is not None for field in ("sudo_uid", "sudo_gid", "sudo_user")):
        raise ValueError("direct root sudo fields")
    _require_no_sudo_entries_v1(_read_initial_environment_entries_v1())
    return AuthenticatedLocalCallerV1(
        source_code=expected_source,
        caller_uid=0,
        caller_gid=0,
        identity_code=_DIRECT_ROOT_IDENTITY_CODE,
        facts_digest=_required_sha256(document, "record_digest"),
    )


def _parse_caller_handoff_record_v1(
    payload: bytes,
    *,
    expected_source: LocalCallerSourceV1,
) -> dict[str, object]:
    """解析 caller handoff schema v1 精确字段，并复算传输完整性摘要与可空规则。"""

    document = _decode_unique_object(payload)
    if not hmac.compare_digest(payload, canonical_json_bytes_v1(document)):
        raise ValueError("handoff not canonical")
    if (
        set(document) != _CALLER_HANDOFF_FIELDS
        or type(document.get("schema_version")) is not int
        or document.get("schema_version") != 1
        or document.get("caller_kind") != expected_source.value
    ):
        raise ValueError("handoff identity")
    body = {key: value for key, value in document.items() if key != "record_digest"}
    if not hmac.compare_digest(
        _required_sha256(document, "record_digest"),
        _canonical_digest_v1(body),
    ):
        raise ValueError("handoff record digest")
    sudo_values = tuple(document.get(field) for field in ("sudo_uid", "sudo_gid", "sudo_user"))
    if expected_source is LocalCallerSourceV1.SUDO_OPERATOR:
        if any(value is None for value in sudo_values):
            raise ValueError("sudo handoff fields")
    elif any(value is not None for value in sudo_values):
        raise ValueError("non-sudo handoff fields")
    _strict_positive_int_v1(document.get("launcher_pid"))
    _strict_positive_int_v1(document.get("parent_pid"))
    for field in (
        "launcher_starttime_ticks",
        "parent_starttime_ticks",
        "parent_executable_device",
        "parent_executable_inode",
    ):
        _strict_uint64_decimal_string_v1(document.get(field))
    return document


def _exec_with_caller_handoff_v1(
    *,
    handoff: Mapping[str, object],
    exact_argv: tuple[str, ...],
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """创建 root-owned sealed memfd，关闭额外 FD 后只带 PATH 同 PID exec。"""

    if _handoff_fd_present_v1():
        raise OSError("handoff fd already present")
    allow_sealing = int(getattr(os, "MFD_ALLOW_SEALING", 0))
    close_on_exec = int(getattr(os, "MFD_CLOEXEC", 0))
    if not hasattr(os, "memfd_create") or not allow_sealing:
        raise OSError("memfd sealing unavailable")
    descriptor = os.memfd_create(_HANDOFF_NAME, allow_sealing | close_on_exec)
    fixed_descriptor_open = False
    try:
        if descriptor != _HANDOFF_FD:
            os.dup2(descriptor, _HANDOFF_FD, inheritable=False)
            os.close(descriptor)
            descriptor = _HANDOFF_FD
        fixed_descriptor_open = True
        payload = canonical_json_bytes_v1(dict(handoff))
        if not 0 < len(payload) <= _MAX_HANDOFF_BYTES:
            raise OSError("handoff size")
        _write_all_v1(descriptor, payload)
        os.fchown(descriptor, 0, 0)
        os.fchmod(descriptor, 0o400)
        os.lseek(descriptor, 0, os.SEEK_SET)
        seals = _required_memfd_seals_v1()
        fcntl.fcntl(descriptor, fcntl.F_ADD_SEALS, seals)
        if fcntl.fcntl(descriptor, fcntl.F_GET_SEALS) != seals:
            raise OSError("handoff seals")
        _require_handoff_stat_v1(os.fstat(descriptor), payload_size=len(payload))
        _close_inherited_descriptors_v1(keep=frozenset({0, 1, 2, _HANDOFF_FD}))
        os.set_inheritable(descriptor, True)
        os.execve(
            os.fspath(deployment_paths.host_path(_LAUNCHER_PATH)),
            exact_argv,
            {"PATH": _EXACT_LAUNCHER_PATH},
        )
    finally:
        if fixed_descriptor_open:
            with suppress(OSError):
                os.close(_HANDOFF_FD)
        elif descriptor >= 0:
            with suppress(OSError):
                os.close(descriptor)


def _read_sealed_handoff_v1(descriptor: int) -> bytes:
    """验证 memfd 的 owner、mode、nlink、容量与精确四项 seals 后有界读取。"""

    before = os.fstat(descriptor)
    _require_handoff_stat_v1(before, payload_size=before.st_size)
    if fcntl.fcntl(descriptor, fcntl.F_GET_SEALS) != _required_memfd_seals_v1():
        raise OSError("handoff seals")
    link_target = os.readlink(f"/proc/self/fd/{descriptor}")
    if not link_target.startswith(f"/memfd:{_HANDOFF_NAME}"):
        raise OSError("handoff descriptor kind")
    chunks: list[bytes] = []
    offset = 0
    while offset < before.st_size:
        chunk = os.pread(descriptor, min(_READ_CHUNK, before.st_size - offset), offset)
        if not chunk:
            raise OSError("handoff truncated")
        chunks.append(chunk)
        offset += len(chunk)
    after = os.fstat(descriptor)
    if not same_file_snapshot_v1(before, after):
        raise OSError("handoff changed")
    return b"".join(chunks)


def _require_handoff_stat_v1(value: os.stat_result, *, payload_size: int) -> None:
    """核对固定 handoff 只能是本 root 进程创建的匿名只读普通 inode。"""

    if (
        not stat.S_ISREG(value.st_mode)
        or value.st_uid != 0
        or value.st_gid != 0
        or stat.S_IMODE(value.st_mode) != 0o400
        or value.st_nlink != 0
        or not 0 < payload_size == value.st_size <= _MAX_HANDOFF_BYTES
    ):
        raise OSError("handoff stat")


def _required_memfd_seals_v1() -> int:
    """返回 handoff 唯一允许的四项不可变 seal。"""

    values = (fcntl.F_SEAL_WRITE, fcntl.F_SEAL_GROW, fcntl.F_SEAL_SHRINK, fcntl.F_SEAL_SEAL)
    if any(type(value) is not int for value in values):
        raise OSError("memfd seals unavailable")
    return sum(values)


def _require_common_handoff_identity_v1(
    *,
    document: Mapping[str, object],
    exact_argv: tuple[str, ...],
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """复核 exec 不应改变的 PID、starttime、父进程、boot_id、argv 和制品摘要。"""

    launcher_pid = _strict_positive_int_v1(document.get("launcher_pid"))
    parent_pid = _strict_positive_int_v1(document.get("parent_pid"))
    if (
        launcher_pid != os.getpid()
        or _strict_uint64_decimal_string_v1(document.get("launcher_starttime_ticks"))
        != _read_process_starttime_v1(launcher_pid)
        or parent_pid != os.getppid()
        or _strict_uint64_decimal_string_v1(document.get("parent_starttime_ticks"))
        != _read_process_starttime_v1(parent_pid)
        or _digest_executable_v1(Path(f"/proc/{parent_pid}/exe"), no_follow=False)
        != (
            _strict_uint64_decimal_string_v1(document.get("parent_executable_device")),
            _strict_uint64_decimal_string_v1(document.get("parent_executable_inode")),
            _required_sha256(document, "parent_executable_digest"),
        )
        or not hmac.compare_digest(
            _required_sha256(document, "launcher_digest"),
            _digest_executable_v1((deployment_paths.host_path(_LAUNCHER_PATH)), no_follow=True)[2],
        )
        or document.get("boot_id") != _read_host_boot_id_v1(_HOST_BOOT_ID_FILE)
        or not hmac.compare_digest(
            _required_sha256(document, "launcher_argv_digest"),
            _canonical_digest_v1({"launcher_argv": list(exact_argv)}),
        )
    ):
        raise ValueError("handoff process identity")


def _verify_systemd_launcher_invocation_v1(
    *, exact_argv: tuple[str, ...], deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> None:
    """在 exec 前后都核对当前 MainPID、systemd、proc 身份和固定 unit 文件。"""

    pid = os.getpid()
    parent_pid = os.getppid()
    if parent_pid != 1:
        raise ValueError("service manager parent")
    starttime = _read_process_starttime_v1(pid)
    parent_starttime = _read_process_starttime_v1(parent_pid)
    first_properties = _read_systemd_properties_v1(deployment_paths=deployment_paths)
    unit_environment_assignments = _read_unit_environment_assignments_v1(deployment_paths=deployment_paths)
    status = _read_process_status_v1(pid)
    parent_status = _read_process_status_v1(parent_pid)
    _require_launcher_argv_v1(exact_argv, deployment_paths=deployment_paths)
    if _read_cgroup_paths_v1(pid) != (("/system.slice/" + deployment_paths.systemd_unit(_MAINTENANCE_UNIT)),):
        raise ValueError("maintenance cgroup")
    uid_values = _status_integer_values_v1(status, "Uid", expected_count=4)
    gid_values = _status_integer_values_v1(status, "Gid", expected_count=4)
    groups = _status_integer_values_v1(status, "Groups", expected_count=None)
    parent_uids = _status_integer_values_v1(parent_status, "Uid", expected_count=4)
    if (
        uid_values != (0, 0, 0, 0)
        or gid_values != (0, 0, 0, 0)
        or groups
        or unit_environment_assignments
        or status.get("NoNewPrivs") != "1"
        or parent_uids != (0, 0, 0, 0)
        or first_properties
        != {
            "MainPID": str(pid),
            "ControlGroup": ("/system.slice/" + deployment_paths.systemd_unit(_MAINTENANCE_UNIT)),
            "User": "root",
            "Group": "root",
            "SupplementaryGroups": "",
            "NoNewPrivileges": "yes",
            "Environment": "",
            "EnvironmentFiles": "",
            "FragmentPath": str(SYSTEMD_UNIT_ROOT_PATH / (deployment_paths.systemd_unit(_MAINTENANCE_UNIT))),
            "DropInPaths": "",
        }
    ):
        raise ValueError("maintenance process facts")
    second_properties = _read_systemd_properties_v1(deployment_paths=deployment_paths)
    if (
        second_properties != first_properties
        or _read_process_starttime_v1(pid) != starttime
        or _read_process_starttime_v1(parent_pid) != parent_starttime
    ):
        raise OSError("maintenance facts changed")


def _read_systemd_host_caller_facts_v1(
    *, exact_argv: tuple[str, ...], deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> HostCallerFactsV1:
    """仅在干净 exec 后把 `/proc` 环境与 systemd 读取结果核对并形成十二个调用身份字段。"""

    outer_environment = _read_initial_environment_entries_v1()
    if outer_environment != (f"PATH={_EXACT_LAUNCHER_PATH}",):
        raise ValueError("outer environment contract")
    _verify_systemd_launcher_invocation_v1(exact_argv=exact_argv, deployment_paths=deployment_paths)
    return HostCallerFactsV1(
        systemd_unit_name=(deployment_paths.systemd_unit(_MAINTENANCE_UNIT)),
        systemd_cgroup_path=("/system.slice/" + deployment_paths.systemd_unit(_MAINTENANCE_UNIT)),
        service_manager_parent_uid=0,
        service_manager_provenance="systemd_unit_main_pid_cgroup_and_parent_readback",
        physical_uid=0,
        physical_gid=0,
        effective_process_supplementary_gids=(),
        no_new_privileges=True,
        systemd_environment_property="",
        unit_environment_assignments=(),
        outer_kbctl_environment=outer_environment,
        launcher_argv=exact_argv,
    )


def _read_systemd_properties_v1(
    *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> dict[str, str]:
    """以固定 systemctl argv 和精确 PATH 读取本 unit 的 invocation 必要属性。"""

    fields = _SYSTEMD_PROPERTY_FIELDS_V1
    completed = _run_checked(
        _launcher_systemctl_command_v1(deployment_paths=deployment_paths), timeout_seconds=5,
        deployment_paths=deployment_paths,
    )
    result: dict[str, str] = {}
    for line in completed.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator != "=" or key not in fields or key in result:
            raise ValueError("systemd property output")
        result[key] = value
    if set(result) == set(fields) - {"EnvironmentFiles"}:
        # 缺失不等于为空。仅明确读取到类型正确的空数组时补回同一个实际属性。
        observed = _run_checked(
            _launcher_environment_files_command_v1(deployment_paths=deployment_paths), timeout_seconds=5,
            deployment_paths=deployment_paths,
        )
        if observed.stderr or json.loads(observed.stdout) != {"type": "a(sb)", "data": []}:
            raise ValueError("systemd environment files unavailable or configured")
        result["EnvironmentFiles"] = ""
    if set(result) != set(fields) or completed.stderr:
        raise ValueError("systemd property set")
    return result


def _read_unit_environment_assignments_v1(
    *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> tuple[str, ...]:
    """从固定 root-owned unit 文件解析 Environment/EnvironmentFile 指令并要求为空。"""

    payload = read_exact_regular_file_v1(
        Path(SYSTEMD_UNIT_ROOT_PATH) / (deployment_paths.systemd_unit(_MAINTENANCE_UNIT)),
        owner_uid=0,
        owner_gid=0,
        mode=0o644,
        maximum_bytes=65_536,
    )
    assignments: list[str] = []
    for raw_line in payload.decode("utf-8", errors="strict").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")) or line.startswith("["):
            continue
        key, separator, value = line.partition("=")
        if separator == "=" and key.strip() in {"Environment", "EnvironmentFile"}:
            assignments.append(f"{key.strip()}={value}")
    return tuple(assignments)


def _host_caller_facts_digest_v1(facts: HostCallerFactsV1) -> str:
    """按冻结字段名显式固定 maintenance 的十二个调用身份字段，避免 dataclass 演进静默加入摘要。"""

    return _canonical_digest_v1(
        {
            "systemd_unit_name": facts.systemd_unit_name,
            "systemd_cgroup_path": facts.systemd_cgroup_path,
            "service_manager_parent_uid": facts.service_manager_parent_uid,
            "service_manager_provenance": facts.service_manager_provenance,
            "physical_uid": facts.physical_uid,
            "physical_gid": facts.physical_gid,
            "effective_process_supplementary_gids": list(facts.effective_process_supplementary_gids),
            "no_new_privileges": facts.no_new_privileges,
            "systemd_environment_property": facts.systemd_environment_property,
            "unit_environment_assignments": list(facts.unit_environment_assignments),
            "outer_kbctl_environment": list(facts.outer_kbctl_environment),
            "launcher_argv": list(facts.launcher_argv),
        }
    )


def _canonical_digest_v1(value: Mapping[str, object]) -> str:
    """返回规范 JSON 字节的 SHA-256 文本。"""

    return "sha256:" + sha256(canonical_json_bytes_v1(value)).hexdigest()


def _require_physical_root_v1() -> None:
    """要求真实、有效、saved UID/GID 均为物理 root；UID10034 必然被拒绝。"""

    if not hasattr(os, "getresuid") or not hasattr(os, "getresgid"):
        raise OSError("resuid unavailable")
    if os.getresuid() != (0, 0, 0) or os.getresgid() != (0, 0, 0):
        raise ValueError("physical root required")


def _require_launcher_argv_v1(
    exact_argv: tuple[str, ...], *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> None:
    """核对逻辑 argv 及 Linux shebang 展开后的真实 proc cmdline。"""

    expected_process_argv = (
        os.fspath(deployment_paths.host_path(_PYTHON_INTERPRETER)),
        KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1,
        *exact_argv,
    )

    if (
        not exact_argv
        or exact_argv[0] != os.fspath(deployment_paths.host_path(_LAUNCHER_PATH))
        or any(not isinstance(value, str) or not value or "\x00" in value for value in exact_argv)
        or tuple(sys.argv) != exact_argv
        or _read_proc_nul_text_v1(Path("/proc/self/cmdline"), maximum_bytes=65_536) != expected_process_argv
    ):
        raise ValueError("launcher argv")


def _require_exact_stage_two_environment_v1() -> None:
    """只接受最后一次 execve 建立的一项 PATH，不信任已合并的 ``os.environ``。"""

    entries = _read_initial_environment_entries_v1()
    if entries != (f"PATH={_EXACT_LAUNCHER_PATH}",):
        raise ValueError("launcher environment")


def _read_initial_environment_entries_v1() -> tuple[str, ...]:
    """直接读取 proc 初始环境，保留顺序与重复键。"""

    return _read_proc_nul_text_v1(Path("/proc/self/environ"), maximum_bytes=65_536)


def _unique_environment_value_v1(entries: tuple[str, ...], key: str) -> str:
    """要求一个初始环境键恰好出现一次。"""

    matches = [entry.partition("=") for entry in entries if entry.partition("=")[0] == key]
    if len(matches) != 1 or matches[0][1] != "=":
        raise ValueError("environment identity multiplicity")
    return matches[0][2]


def _require_no_sudo_entries_v1(entries: tuple[str, ...]) -> None:
    """root/systemd 路径不得携带任一 SUDO 身份键。"""

    keys = {entry.partition("=")[0] for entry in entries}
    if keys.intersection({"SUDO_UID", "SUDO_GID", "SUDO_USER"}):
        raise ValueError("sudo identity forbidden")


def _read_proc_nul_text_v1(path: Path, *, maximum_bytes: int) -> tuple[str, ...]:
    """有界读取 NUL 结尾的 proc 字节，并以严格 UTF-8 保留每一项。"""

    payload = _read_proc_payload_v1(path, maximum_bytes=maximum_bytes)
    if not payload or not payload.endswith(b"\x00"):
        raise OSError("proc nul payload")
    parts = payload[:-1].split(b"\x00")
    if any(not part for part in parts):
        raise ValueError("empty proc field")
    return tuple(part.decode("utf-8", errors="strict") for part in parts)


def _read_proc_payload_v1(path: Path, *, maximum_bytes: int) -> bytes:
    """通过稳定打开句柄读取一份有界 proc 伪文件。"""

    descriptor = os.open(path, os.O_RDONLY | int(getattr(os, "O_NOFOLLOW", 0)) | os.O_CLOEXEC)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise OSError("proc file type")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, min(_READ_CHUNK, maximum_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > maximum_bytes:
                raise OSError("proc file size")
            chunks.append(chunk)
        after = os.fstat(descriptor)
        if not same_file_snapshot_v1(before, after):
            raise OSError("proc file changed")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _read_process_starttime_v1(pid: int) -> int:
    """从 proc stat 的固定字段读取 PID 复用保护所需 starttime ticks。"""

    if type(pid) is not int or pid <= 0:
        raise ValueError("pid")
    payload = _read_proc_payload_v1(Path(f"/proc/{pid}/stat"), maximum_bytes=16_384)
    closing = payload.rfind(b")")
    if closing <= 0:
        raise ValueError("proc stat")
    fields = payload[closing + 2 :].split()
    if len(fields) <= 19 or not fields[19].isascii() or not fields[19].isdigit():
        raise ValueError("proc starttime")
    value = int(fields[19])
    if value <= 0:
        raise ValueError("proc starttime")
    return value


def _read_process_status_v1(pid: int) -> dict[str, str]:
    """解析 proc status 的唯一键值，拒绝重复字段。"""

    payload = _read_proc_payload_v1(Path(f"/proc/{pid}/status"), maximum_bytes=65_536)
    result: dict[str, str] = {}
    for raw_line in payload.decode("ascii", errors="strict").splitlines():
        key, separator, value = raw_line.partition(":")
        if separator != ":" or not key or key in result:
            raise ValueError("proc status")
        result[key] = value.strip()
    return result


def _status_integer_values_v1(
    status: Mapping[str, str],
    field: str,
    *,
    expected_count: int | None,
) -> tuple[int, ...]:
    """解析 status 的十进制整数列表并选择是否约束元素数量。"""

    raw = status.get(field)
    if raw is None:
        raise ValueError("proc status field")
    parts = raw.split()
    if expected_count is not None and len(parts) != expected_count:
        raise ValueError("proc status count")
    if any(not part.isascii() or not part.isdecimal() for part in parts):
        raise ValueError("proc status integer")
    return tuple(int(part) for part in parts)


def _read_cgroup_paths_v1(pid: int) -> tuple[str, ...]:
    """要求当前进程在所有层级只归属锁定的 maintenance cgroup。"""

    payload = _read_proc_payload_v1(Path(f"/proc/{pid}/cgroup"), maximum_bytes=65_536)
    paths: set[str] = set()
    for line in payload.decode("ascii", errors="strict").splitlines():
        fields = line.split(":", 2)
        if len(fields) != 3 or not fields[2].startswith("/"):
            raise ValueError("proc cgroup")
        paths.add(fields[2])
    if not paths:
        raise ValueError("proc cgroup empty")
    return tuple(sorted(paths))


def _digest_executable_v1(path: Path, *, no_follow: bool) -> tuple[int, int, str]:
    """稳定读取 root-owned 不可被 group/other 写的普通可执行文件身份与摘要。"""

    flags = os.O_RDONLY | os.O_CLOEXEC
    if no_follow:
        flags |= int(getattr(os, "O_NOFOLLOW", 0))
    descriptor = os.open(path, flags)
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != 0
            or before.st_gid != 0
            or before.st_mode & 0o022
            or not before.st_mode & 0o111
            or not 0 < before.st_size <= _MAX_EXECUTABLE_BYTES
        ):
            raise OSError("executable identity")
        digest = sha256()
        offset = 0
        while offset < before.st_size:
            chunk = os.pread(descriptor, min(_READ_CHUNK, before.st_size - offset), offset)
            if not chunk:
                raise OSError("executable truncated")
            digest.update(chunk)
            offset += len(chunk)
        after = os.fstat(descriptor)
        if not same_file_snapshot_v1(before, after):
            raise OSError("executable changed")
        return before.st_dev, before.st_ino, "sha256:" + digest.hexdigest()
    finally:
        os.close(descriptor)


def _require_sudo_parent_credentials_v1(parent_pid: int, *, caller_uid: int, caller_gid: int) -> None:
    """证明父进程是 root 权限 sudo 实例；real UID/GID 只作一致性附加检查。"""

    status = _read_process_status_v1(parent_pid)
    uid_values = _status_integer_values_v1(status, "Uid", expected_count=4)
    gid_values = _status_integer_values_v1(status, "Gid", expected_count=4)
    if (
        uid_values[1:] != (0, 0, 0)
        or gid_values[1:] != (0, 0, 0)
        or uid_values[0] not in {0, caller_uid}
        or gid_values[0] not in {0, caller_gid}
    ):
        raise ValueError("sudo parent credentials")


def _sudo_account_group_digest_v1(
    *,
    caller_uid: int,
    caller_gid: int,
    caller_user: str,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> str:
    """交叉核对 passwd/name/primary gid 与 operator、service、docker 组成员关系。"""

    by_uid = pwd.getpwuid(caller_uid)
    by_name = pwd.getpwnam(caller_user)
    if (
        by_uid.pw_name != caller_user
        or by_name.pw_uid != caller_uid
        or by_uid.pw_uid != by_name.pw_uid
        or by_uid.pw_gid != caller_gid
        or by_name.pw_gid != caller_gid
    ):
        raise ValueError("sudo passwd identity")
    groups = tuple(sorted(set(os.getgrouplist(caller_user, caller_gid))))
    operator_group = grp.getgrnam(deployment_paths.operator_group)
    service_group = grp.getgrnam(KNOWLEDGE_SERVICE_GROUP_NAME_V1)
    operator_gid = operator_group.gr_gid
    service_gid = service_group.gr_gid
    if (
        operator_gid != (deployment_paths.operator_gid)
        or grp.getgrgid(deployment_paths.operator_gid).gr_name != operator_group.gr_name
        or service_gid != KNOWLEDGE_SERVICE_GID_V1
        or grp.getgrgid(KNOWLEDGE_SERVICE_GID_V1).gr_name != service_group.gr_name
    ):
        raise ValueError("launcher group identity")
    try:
        docker_gid: int | None = grp.getgrnam("docker").gr_gid
    except KeyError:
        docker_gid = None
    if operator_gid not in groups or service_gid in groups or (docker_gid is not None and docker_gid in groups):
        raise ValueError("sudo group identity")
    return _canonical_digest_v1(
        {
            "caller_uid": caller_uid,
            "caller_gid": caller_gid,
            "caller_user": caller_user,
            "group_ids": list(groups),
            "operator_group_gid": operator_gid,
            "service_group_gid": service_gid,
            "docker_group_gid": docker_gid,
        }
    )


def _write_all_v1(descriptor: int, payload: bytes) -> None:
    """处理短写，确保规范 handoff 字节完整进入同一 memfd。"""

    offset = 0
    while offset < len(payload):
        written = os.write(descriptor, payload[offset:])
        if written <= 0:
            raise OSError("handoff write")
        offset += written


def _close_inherited_descriptors_v1(*, keep: frozenset[int]) -> None:
    """在 exec 前关闭除标准流和固定 handoff 之外的全部当前描述符。"""

    descriptors = tuple(int(name) for name in os.listdir("/proc/self/fd") if name.isascii() and name.isdecimal())
    for descriptor in descriptors:
        if descriptor not in keep:
            with suppress(OSError):
                os.close(descriptor)


def _require_no_extra_descriptors_v1() -> None:
    """确认第二阶段没有继承 handoff 之外的隐藏能力；handoff 此时已关闭。"""

    descriptors: set[int] = set()
    for name in os.listdir("/proc/self/fd"):
        if not name.isascii() or not name.isdecimal():
            continue
        descriptor = int(name)
        try:
            os.fstat(descriptor)
        except OSError as error:
            if error.errno == errno.EBADF:
                continue
            raise
        descriptors.add(descriptor)
    if not descriptors.issubset({0, 1, 2}):
        raise ValueError("unexpected inherited descriptor")


def _strict_positive_int_v1(value: object) -> int:
    """读取不接受 bool 的正整数。"""

    if type(value) is not int or value <= 0:
        raise ValueError("positive integer")
    return value


def _strict_uint64_decimal_string_v1(value: object) -> int:
    """解析无前导零的 uint64 十进制字符串，避免 RFC8785 安全整数截断。"""

    if (
        not isinstance(value, str)
        or not value
        or not value.isascii()
        or not value.isdecimal()
        or (len(value) > 1 and value.startswith("0"))
    ):
        raise ValueError("uint64 decimal string")
    parsed = int(value)
    if parsed > 18_446_744_073_709_551_615:
        raise ValueError("uint64 decimal string")
    return parsed


def _strict_uint32_v1(value: object, *, allow_zero: bool) -> int:
    """读取 Linux 账号合同允许的 uint32 范围。"""

    minimum = 0 if allow_zero else 1
    if type(value) is not int or not minimum <= value <= 4_294_967_294:
        raise ValueError("uid/gid range")
    return value


def _run_checked(
    command: HostLauncherCommandV1, *, timeout_seconds: int,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> subprocess.CompletedProcess[str]:
    """按同一实例复核固定 argv，再以无 shell 和有界时间执行；不替换调用方选择的资源。"""

    if not isinstance(command, HostLauncherCommandV1):
        raise LocalLauncherFailure("launcher_runtime_failed")
    if command.executable is _LauncherExecutableV1.DOCKER:
        verified_command = _launcher_docker_command_v1(command.binary, *command.argv[1:])
    elif command.executable is _LauncherExecutableV1.SYSTEMCTL:
        verified_command = _launcher_systemctl_command_v1(deployment_paths=deployment_paths)
    elif command.executable is _LauncherExecutableV1.BUSCTL:
        verified_command = _launcher_environment_files_command_v1(deployment_paths=deployment_paths)
    else:
        raise LocalLauncherFailure("launcher_runtime_failed")
    if verified_command != command:
        raise LocalLauncherFailure("launcher_runtime_failed")
    try:
        return subprocess.run(  # noqa: S603 - 调用方只传固定二进制与已校验安全标识
            verified_command.argv,
            check=True,
            capture_output=True,
            close_fds=True,
            text=True,
            encoding="utf-8",
            errors="strict",
            timeout=timeout_seconds,
            env={"PATH": _EXACT_LAUNCHER_PATH},
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise LocalLauncherFailure("launcher_runtime_failed") from None


def _validate_container_spec(
    spec: KbctlContainerSpecV1,
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """拒绝调用方通过同名 DTO 改写任何冻结 Docker profile 字段。"""

    expected_name = "lyraflock-kb-kbctl-" + spec.invocation_ref.replace("-", "")
    endpoints = deployment_paths.service_endpoints
    uses_slot = isinstance(spec.plan, LocalCommandPlanV1) and spec.plan.uses_import_control_slot
    if uses_slot:
        expected_networks = tuple(endpoints.import_network_addresses(slot)[0] for slot in ImportProcessingSlotV1)
    elif (isinstance(spec.plan, LocalCommandPlanV1)
          and spec.plan.internal_task_set is InternalDueTaskSetV1.QDRANT_CONTROL):
        expected_networks = (endpoints.postgres_deletion_network_address,)
    else:
        expected_networks = (endpoints.control_container_network_address,)
    if not (
        _SHA256_TEXT.fullmatch(spec.image_manifest_digest)
        and spec.image_reference.endswith("@" + spec.image_manifest_digest)
        and spec.container_name == expected_name
        and (spec.network_name, spec.network_address) in expected_networks
        and spec.user == KNOWLEDGE_KBCTL_CONTAINER_USER_V1
        and spec.cpu_limit == "1"
        and spec.memory_limit == "1GiB"
        and spec.pids_limit == 128
        and spec.temporary_storage_size_mib == 256
        and isinstance(spec.plan, LocalCommandPlanV1)
        and spec.arguments
        and type(spec.canonical_evidence_read_only) is bool
        and spec.canonical_evidence_read_only
        == (spec.arguments[:2] == ("internal", "process-knowledge-version-build"))
        and spec.canonical_evidence_read_only
        == isinstance(spec.workspace.build_tokenizer_binding, TokenizerRuntimeBindingV1)
        and (
            spec.broker_socket is None
            or spec.broker_socket == deployment_paths.host_path(_BROKER_ROOT) / spec.invocation_ref / "broker.sock"
        )
    ):
        raise LocalLauncherFailure("launcher_container_profile_mismatch")


def _kbctl_docker_container_spec_v1(
    spec: KbctlContainerSpecV1,
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> DockerContainerSpecV1:
    """把 kbctl 专属身份和挂载探针映射为中立 Docker 规格。"""

    _validate_container_spec(spec, deployment_paths=deployment_paths)
    if spec.broker_socket is not None:
        _require_broker_socket_v1(spec.broker_socket)
    labels = {
        "com.lyraflock-kb.invocation-ref": spec.invocation_ref,
        "com.lyraflock-kb.resource-owner": "kbctl-launcher-v1",
    }
    try:
        mounts = [
            DockerBindMountV1(spec.workspace.context_file, str(LAUNCHER_CONTEXT_TARGET_V1), False),
            DockerBindMountV1(spec.workspace.service_endpoints_file, str(LAUNCHER_SERVICE_ENDPOINTS_TARGET_V1), False),
            DockerBindMountV1(spec.workspace.baseline_file, str(KNOWLEDGE_VERSION_BASELINE_RUNTIME_PATH), False),
            DockerBindMountV1(spec.workspace.secret_file, str(spec.workspace.secret_target), False),
        ]
        if spec.workspace.request_file is not None:
            mounts.append(DockerBindMountV1(spec.workspace.request_file, str(LAUNCHER_REQUEST_TARGET_V1), False))
        if spec.broker_socket is not None:
            mounts.append(DockerBindMountV1(spec.broker_socket, str(LAUNCHER_HOST_BROKER_TARGET_V1), True))
        if spec.canonical_evidence_read_only:
            from knowledge_base.adapters.filesystem.canonical_evidence import canonical_evidence_mount_source_v1

            source = canonical_evidence_mount_source_v1(deployment_paths=deployment_paths)
            mounts.append(DockerBindMountV1(source, str(KNOWLEDGE_CANONICAL_ROOT_PATH), writable=False))
            from knowledge_base.adapters.query.tokenizer_runtime_binding import (
                parse_control_tokenizer_runtime_binding_v1,
            )

            binding = spec.workspace.build_tokenizer_binding
            if not isinstance(binding, TokenizerRuntimeBindingV1):
                raise LocalLauncherFailure("tokenizer_runtime_identity_unavailable")
            model_root = deployment_paths.host_path(
                Path(KNOWLEDGE_MODEL_ROOT_PATH) / binding.identity.component_id / binding.identity.revision
            )
            model_guard = (
                deployment_paths.open_host_parent(model_root / "sentinel")
                if deployment_paths.approved_root is not None
                else open_trusted_root_parent_v1(model_root / "sentinel")
            )
            with model_guard:
                pass
            context = parse_launcher_context_v1(
                read_exact_regular_file_v1(
                    spec.workspace.context_file,
                    owner_uid=KNOWLEDGE_KBCTL_UID_V1,
                    owner_gid=KNOWLEDGE_SERVICE_GID_V1,
                    mode=KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1,
                    maximum_bytes=_MAX_CONTEXT_BYTES,
                )
            )
            actual_binding = parse_control_tokenizer_runtime_binding_v1(
                read_exact_regular_file_v1(
                    spec.workspace.build_tokenizer_file,
                    owner_uid=KNOWLEDGE_KBCTL_UID_V1,
                    owner_gid=KNOWLEDGE_SERVICE_GID_V1,
                    mode=KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1,
                    maximum_bytes=_MAX_CONTEXT_BYTES,
                ),
                context=context,
            )
            if context.invocation_ref != spec.invocation_ref or actual_binding != binding:
                raise LocalLauncherFailure("tokenizer_runtime_identity_unavailable")
            mounts.extend(
                (
                    DockerBindMountV1(model_root, binding.container_root, writable=False),
                    DockerBindMountV1(
                        spec.workspace.build_tokenizer_file,
                        str(KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH),
                        writable=False,
                    ),
                )
            )
        return DockerContainerSpecV1(
            image_reference=spec.image_reference,
            entrypoint=("kbctl", *spec.arguments),
            uid=KNOWLEDGE_KBCTL_UID_V1,
            gid=KNOWLEDGE_SERVICE_GID_V1,
            cpu_limit=spec.cpu_limit,
            memory_limit=spec.memory_limit,
            pids_limit=spec.pids_limit,
            tmpfs_mounts=(
                DockerTmpfsMountV1(
                    target=DockerTmpfsTargetV1.TEMPORARY,
                    size_mib=spec.temporary_storage_size_mib,
                    uid=KNOWLEDGE_KBCTL_UID_V1,
                    gid=KNOWLEDGE_SERVICE_GID_V1,
                    mode=DockerTmpfsModeV1.OWNER_ONLY,
                    options=(
                        DockerTmpfsOptionV1.NODEV,
                        DockerTmpfsOptionV1.NOEXEC,
                        DockerTmpfsOptionV1.NOSUID,
                    ),
                ),
            ),
            labels=labels,
            managed_label_fields=frozenset(labels),
            mounts=tuple(mounts),
            environment=(),
            single_environment_keys=frozenset(),
            forbidden_environment_keys=frozenset(),
            network_plan=DockerNetworkPlanV1.static_addresses_v1(((spec.network_name, spec.network_address),)),
            container_name=spec.container_name,
            entrypoint_resolution=DockerEntrypointResolutionV1.IMAGE_PATH,
            exclusive_label_namespaces=LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1,
            inherited_image_label_fields=LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1,
        )
    except (TypeError, ValueError):
        raise LocalLauncherFailure("launcher_container_profile_mismatch") from None


def _launcher_create_failure_v1(error: DockerExecutorFailure) -> LocalLauncherFailure:
    """保持既有 launcher create 机器失败码。"""

    failure_code = {
        "container_create_result_invalid": "launcher_container_create_failed",
        "container_identity_invalid": "launcher_container_create_failed",
        "container_profile_mismatch": "launcher_container_profile_mismatch",
        "container_spec_invalid": "launcher_container_profile_mismatch",
    }.get(error.failure_code, "launcher_runtime_failed")
    return LocalLauncherFailure(failure_code)


def _remove_owned_kbctl_containers_v1(
    executor: PosixBoundedDockerExecutorV1,
    spec: DockerContainerSpecV1,
) -> None:
    """create 回执未知时只按镜像和两项 owner 标签恢复、删除。"""

    container_ids = executor.find_owned_container_ids(
        image_reference=spec.image_reference,
        labels=spec.labels,
    )
    for container_id in container_ids:
        if not executor.remove_and_require_absent(container_id):
            raise DockerExecutorFailure("command_cleanup_failed")


def _launcher_verify_failure_v1(error: DockerExecutorFailure) -> LocalLauncherFailure:
    """将共享 inspect 结果转换为 launcher 定义的失败结果。"""

    failure_code = (
        "launcher_container_profile_mismatch"
        if error.failure_code in {"container_profile_mismatch", "container_spec_invalid"}
        else "launcher_runtime_failed"
    )
    return LocalLauncherFailure(failure_code)


def _write_create_new(
    path: Path,
    payload: bytes,
    *,
    owner_uid: int,
    owner_gid: int,
    mode: int,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """通过固定根或已批准运行根的父 FD 创建精确文件。"""

    if deployment_paths.approved_root is None:
        _write_create_new_at_v1(path, payload, owner_uid=owner_uid, owner_gid=owner_gid, mode=mode)
    else:
        with ExitStack() as guard:
            parent, leaf = guard.enter_context(deployment_paths.open_host_parent(path))
            owned_parent = os.dup(parent)
            try:
                _write_create_new_at_v1(
                    Path(leaf),
                    payload,
                    owner_uid=owner_uid,
                    owner_gid=owner_gid,
                    mode=mode,
                    parent_fd=owned_parent,
                    verify_completed=guard.close,
                )
            finally:
                os.close(owned_parent)


def _write_create_new_at_v1(
    path: Path,
    payload: bytes,
    *,
    owner_uid: int,
    owner_gid: int,
    mode: int,
    parent_fd: int | None = None,
    verify_completed: Callable[[], None] | None = None,
) -> None:
    """单次 write/fsync 后切换为精确只读 owner/mode，失败时只清理本路径。"""

    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | vars(os).get("O_CLOEXEC", 0),
        0o600,
        dir_fd=parent_fd,
    )
    created: os.stat_result | None = None
    try:
        try:
            created = os.fstat(descriptor)
            written = os.write(descriptor, payload)
            if written != len(payload):
                raise OSError("short write")
            os.fchown(descriptor, owner_uid, owner_gid)
            os.fchmod(descriptor, mode)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if parent_fd is None:
            _require_exact_file(path, owner_uid=owner_uid, owner_gid=owner_gid, mode=mode)
        else:
            validate_exact_regular_stat_v1(
                os.stat(path, dir_fd=parent_fd, follow_symlinks=False),
                owner_uid=owner_uid,
                owner_gid=owner_gid,
                mode=mode,
            )
        if verify_completed is not None:
            verify_completed()
    except BaseException:
        if created is not None:
            try:
                named = os.stat(path, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if (named.st_dev, named.st_ino) == (created.st_dev, created.st_ino):
                    os.unlink(path, dir_fd=parent_fd)
        raise


def _require_exact_directory(path: Path, *, owner_uid: int, owner_gid: int, mode: int) -> None:
    """核对无符号链接目录的 owner、gid 和权限。"""

    value = os.lstat(path)
    if not stat.S_ISDIR(value.st_mode) or value.st_uid != owner_uid or value.st_gid != owner_gid:
        raise OSError("directory identity")
    if stat.S_IMODE(value.st_mode) != mode:
        raise OSError("directory mode")


def _require_exact_file(path: Path, *, owner_uid: int, owner_gid: int, mode: int) -> None:
    """核对命名单链接普通文件身份。"""

    validate_exact_regular_stat_v1(os.lstat(path), owner_uid=owner_uid, owner_gid=owner_gid, mode=mode)


def _cleanup_workspace_files(
    *,
    file_paths: tuple[Path, ...],
    created_dirs: tuple[Path, ...],
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """只删除本次已成功 create-new 的文件和已成功创建的精确目录。"""

    first_error: OSError | None = None
    for path in file_paths:
        try:
            if deployment_paths.approved_root is None:
                os.unlink(path)
            else:
                with deployment_paths.open_host_parent(path) as (parent, leaf):
                    os.unlink(leaf, dir_fd=parent)
        except FileNotFoundError:
            continue
        except OSError as error:
            if first_error is None:
                first_error = error
    for directory in reversed(created_dirs):
        try:
            if deployment_paths.approved_root is None:
                os.rmdir(directory)
            else:
                with deployment_paths.open_host_parent(directory) as (parent, leaf):
                    os.rmdir(leaf, dir_fd=parent)
        except FileNotFoundError:
            continue
        except OSError as error:
            if first_error is None:
                first_error = error
    if first_error is not None:
        raise first_error


def _validate_workspace_roots(
    workspace: LauncherWorkspaceV1,
    *,
    request_root: Path,
    context_root: Path,
    secret_root: Path,
) -> None:
    """确保清理目标严格位于三份固定根的单层 invocation 目录。"""

    expected_request = request_root / workspace.invocation_ref / LAUNCHER_REQUEST_TARGET_V1.name
    expected_context = context_root / workspace.invocation_ref / LAUNCHER_CONTEXT_TARGET_V1.name
    expected_secret = secret_root / workspace.invocation_ref / workspace.secret_file.name
    if workspace.request_file not in {None, expected_request}:
        raise LocalLauncherFailure("launcher_cleanup_failed")
    if workspace.context_file != expected_context or workspace.secret_file != expected_secret:
        raise LocalLauncherFailure("launcher_cleanup_failed")


def _decode_unique_object(payload: bytes) -> dict[str, object]:
    """解析严格 UTF-8 JSON 对象并拒绝重复字段。"""

    def hook(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate field")
            result[key] = value
        return result

    value = json.loads(payload.decode("utf-8", errors="strict"), object_pairs_hook=hook)
    if not isinstance(value, dict):
        raise ValueError("not object")
    return value


def _required_sha256(document: Mapping[str, object], field_name: str) -> str:
    """读取严格 SHA-256 字段。"""

    value = document.get(field_name)
    return _require_sha256(value)


def _require_sha256(value: object) -> str:
    """返回固定小写 SHA-256 文本。"""

    if not isinstance(value, str) or _SHA256_TEXT.fullmatch(value) is None:
        raise ValueError("invalid sha256")
    return value


def _require_container_id(value: str) -> str:
    """拒绝名称、短 ID、filter 或其他 Docker 资源选择表达式。"""

    if not isinstance(value, str) or _CONTAINER_ID.fullmatch(value) is None:
        raise LocalLauncherFailure("launcher_cleanup_failed")
    return value


__all__ = [
    "PosixDockerLauncherRuntimeV1",
    "PosixInvocationScopedTaskBrokerFactoryV1",
    "PosixInvocationScopedTaskBrokerV1",
    "PosixLauncherContextReaderV1",
    "PosixOneShotBrokerClientTransportV1",
    "PosixSealedCallerAuthenticatorV1",
    "hold_control_container_slot_v1",
    "start_task_followup_v1",
    "start_processing_followup_v1",
]
