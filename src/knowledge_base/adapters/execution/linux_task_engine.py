"""实现 root broker 独占的 Docker 生命周期、恢复记录和精确清理边界。"""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from tempfile import TemporaryFile
from threading import Thread
from types import MappingProxyType
from typing import BinaryIO, Final
from uuid import UUID

from agent_contracts.deployment.native_application import (
    NativeApplicationProcessesV1,
    NativeApplicationRuntimeBindingV1,
)
from agent_contracts.deployment.oci import (
    ContainerImageIdentityError,
    LocalLinuxAmd64ImageLockV1,
    verify_local_linux_amd64_image_v1,
)
from agent_contracts.deployment.runtime_layout import (
    APPLICATION_EVALUATION_POSTGRES_SECRET_ID,
    CONTAINER_APPLICATION_ROOT,
    CONTAINER_SECRET_ROOT_PATH,
    EVALUATION_EXECUTION_GID_V1,
    EVALUATION_EXECUTION_UID_V1,
    HOST_DOCKER_EXECUTABLE_PATH,
    KNOWLEDGE_ACCESS_CHANGE_TASK_ROOT_PATH,
    KNOWLEDGE_APPLICATION_HOST_OBSERVATION_PATH,
    KNOWLEDGE_APPLICATION_PRODUCER_RESULT_PATH,
    KNOWLEDGE_AUTHORITATIVE_OBSERVATION_REQUEST_PATH,
    KNOWLEDGE_BUILD_STAGING_ROOT_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_CAS_ROOT_PATH,
    KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH,
    KNOWLEDGE_DOCUMENT_PROCESSING_RUNTIME_BINDING_PATH,
    KNOWLEDGE_EMBEDDING_INSTANCE_PATH,
    KNOWLEDGE_IMPORT_BUILD_TASK_INPUT_PATH,
    KNOWLEDGE_INBOX_ROOT_PATH,
    KNOWLEDGE_KBCTL_UID_V1,
    KNOWLEDGE_ONE_SHOT_INPUT_PATH,
    KNOWLEDGE_PRODUCED_SECRET_ROOT_PATH,
    KNOWLEDGE_PRODUCER_CONTEXT_PATH,
    KNOWLEDGE_QDRANT_TASK_ROOT_PATH,
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    KNOWLEDGE_SERVICE_GID_V1,
    KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH,
    KNOWLEDGE_STATIC_SECRET_ROOT_PATH,
    KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH,
    KNOWLEDGE_TASK_INPUT_ROOT_PATH,
    KNOWLEDGE_TASK_RESULT_ROOT_PATH,
    KNOWLEDGE_VERSION_BASELINE_RUNTIME_PATH,
    LOCAL_STATE_PATH,
    OPERATION_LOCK_RUNTIME_TARGET,
    RUNTIME_UID,
    TASK_MODEL_CREDENTIAL_ID,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.observability.failure_location import is_failure_location_record_v1, is_task_failure_receipt_v1
from agent_contracts.observability.retained_streams import MAX_OBSERVATION_BYTES, observation_header
from agent_contracts.runtime.credentials import SensitiveCredential
from host_filesystem.file_identity import (
    is_host_absolute_path_v1,
    same_file_snapshot_v1,
)
from host_filesystem.trusted_posix_path import open_trusted_root_parent_v1
from knowledge_base.adapters.build import build_wake as _build_wake
from knowledge_base.adapters.embedding_instance import deployment_record_v1
from knowledge_base.adapters.evaluation.execution_host import evaluation_create_command_v1
from knowledge_base.adapters.evaluation.host_control import (
    finish_unstarted_evaluation_run_v1,
    observe_installed_evaluation_run_v1,
    read_finished_evaluation_run_v1,
    require_installed_evaluation_control_v1,
)
from knowledge_base.adapters.evaluation.host_execution import (
    PosixEvaluationExecutionV1,
    form_exited_evaluation_receipt_v1,
    form_unstarted_evaluation_receipt_v1,
    read_evaluation_container_observation_v1,
    require_evaluation_run_exit_v1,
)
from knowledge_base.adapters.evaluation.postgres_lifecycle import (
    require_registered_evaluation_postgres_secret as require_registered_evaluation_postgres_secret,
)
from knowledge_base.adapters.execution import task_profiles as _profiles
from knowledge_base.adapters.execution import task_records as _records
from knowledge_base.adapters.execution import task_runtime_files as _task_files
from knowledge_base.adapters.execution.container_policy import (
    LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1,
    LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1,
)
from knowledge_base.adapters.execution.content_task_broker_process import (
    ContentTaskBrokerNestedContainerOwnerV1,
    ContentTaskBrokerProcessFactoryV1,
    ContentTaskBrokerProcessHandleV1,
    PosixContentTaskBrokerProcessFactoryV1,
    reconcile_content_task_broker_operation_root_v1,
    verify_content_task_broker_mount_source_v1,
    verify_content_task_broker_operation_root_v1,
)
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.adapters.execution.knowledge_service_endpoints_runtime import (
    knowledge_service_endpoints_binding_bytes_v1,
)
from knowledge_base.adapters.execution.one_shot_docker_drivers import (
    OneShotDockerProducerDriverV1,
    registered_one_shot_docker_drivers_v1,
)
from knowledge_base.adapters.execution.storage_capacity import PosixHostDataStorageCapacityV1
from knowledge_base.adapters.filesystem.deletion_target import (
    LocalDeletionTargetSnapshotV1,
    observe_bound_local_target_absence_v1,
    open_local_deletion_target_v1,
)
from knowledge_base.adapters.governance.application_binding import (
    BoundApplicationRuntimeV1,
    open_application_runtime_binding_v1,
)
from knowledge_base.adapters.governance.application_interruption import require_application_interruption_v1
from knowledge_base.adapters.governance.application_lifecycle import (
    ApplicationContainersV1,
    ApplicationProcessesV1,
    inspect_bound_application_v1,
)
from knowledge_base.adapters.governance.application_maintenance_context import (
    WorkbenchDataOwnerV1,
    application_producer_context_v1,
    observe_application_external_inventory_v1,
    read_application_context_v1,
    require_application_producer_context_v1,
)
from knowledge_base.adapters.governance.application_transition import (
    open_application_maintenance_lock_v1,
    require_application_maintenance_lock_v1,
)
from knowledge_base.adapters.governance.native_application_control import native_request_v1, require_native_identity_v1
from knowledge_base.adapters.governance.sftp_binding import read_knowledge_sftp_binding_v1
from knowledge_base.adapters.qdrant.protocol import (
    QdrantCredentialError,
    consume_qdrant_writer_jwt_handoff_v1,
    decode_jwt_object,
)
from knowledge_base.adapters.query.tokenizer_runtime_binding import (
    TOKENIZER_RUNTIME_BINDING_PATH_V1,
    tokenizer_runtime_binding_bytes_v1,
)
from knowledge_base.domain.build.build_broker import (
    IMPORT_BUILD_WORKER_GID_V1,
    IMPORT_BUILD_WORKER_UID_V1,
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    ImportPackageIdentityContextBindingV1,
    KnowledgeBuildIdentityContextBindingV1,
    parse_import_build_worker_input_v1,
)
from knowledge_base.domain.execution.local_launcher import (
    LAUNCHER_SERVICE_ENDPOINTS_TARGET_V1,
    LocalLauncherFailure,
    OneShotContainerLifecycleV1,
    OneShotDeadlineStateV1,
    OneShotDirectTaskTypeV1,
    OneShotDispatchModeV1,
    OneShotProducerResultStateV1,
    OneShotProducerTaskTypeV1,
    OneShotRuntimeObservationV1,
    OneShotTaskInputV1,
    one_shot_dispatch_ref_v1,
    one_shot_readback_is_ready_v1,
    parse_one_shot_task_input_v1,
)
from knowledge_base.domain.execution.one_shot_observation import encode_producer_result_record_v1
from knowledge_base.domain.execution.service_endpoints import (
    ImportProcessingSlotV1,
    KnowledgeServiceEndpointsV1,
    resolve_knowledge_service_endpoints_from_qdrant_control_network_v1,
    resolve_knowledge_service_endpoints_v1,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1, StorageCapacityUnavailable
from knowledge_base.domain.execution.task_diagnostic import (
    TaskDiagnosticRequestV1,
    require_task_diagnostic_execution_v1,
    require_task_diagnostic_observation_v1,
    task_diagnostic_profile_v1,
)
from knowledge_base.domain.foundation.cas_space import canonical_space_cas_leaf_v1
from knowledge_base.domain.foundation.collection_identity import RETRIEVAL_COLLECTION, credential_collection_ref
from knowledge_base.domain.foundation.content import TokenizerRuntimeBindingV1
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.cas_reclaim import (
    CasProducerIdentityV1,
    CasPublicationDeletionBindingV1,
    CasReclaimTerminalInspectionV1,
)
from knowledge_base.domain.governance.deletion import (
    BuildRetirementObservationV1,
    LocalDeletionBindingV1,
    deletion_profile_leaf_v1,
    local_deletion_binding_v1,
)
from knowledge_base.domain.governance.deletion_claim import DeletionClaimInspectionV1
from knowledge_base.domain.governance.governed_deletion import (
    ApplicationMaintenanceWindowV1,
    GovernedApplicationDeletionBindingV1,
    GovernedContentDeletionBindingV1,
)
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.outbox import (
    ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1,
    QDRANT_SNAPSHOT_TASK_GID_V1,
    QDRANT_SNAPSHOT_TASK_UID_V1,
    OutboxTaskTypeV1,
    QdrantControlActionV1,
    parse_outbox_utc_timestamp_v1,
)
from knowledge_base.domain.governance.sftp_binding import (
    KnowledgeSftpBindingV1,
)
from knowledge_base.domain.import_processing.document_processing_runtime import DocumentProcessingArtifactIdentityV1
from knowledge_base.evaluation.ending import EvaluationExecutionReceiptV1
from knowledge_base.ports.local_launcher import (
    DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1,
    ONE_SHOT_SERVER_LABEL_FIELDS_V1,
    AuthorityLookup,
    OneShotAuthoritativeObservationResultV1,
    OneShotAuthoritativeObservationSpecV1,
    OneShotDirectHostLaunchSpecV1,
    OneShotHostLaunchSpecV1,
    OneShotHostObservationQueryV1,
    OneShotHostObservationResultV1,
    OneShotProducerProfileV1,
    OneShotTaskResidualV1,
    TaskDiagnosticSpecV1,
    one_shot_server_labels_v1,
)
from knowledge_base.ports.storage_capacity import StorageCapacityObservationPort
from runtime_control.container_identity import is_full_docker_container_id_v1, validate_broker_peer_cgroup_v1
from runtime_control.docker import (
    DockerBindMountV1,
    DockerContainerLifecycleV1,
    DockerContainerSpecV1,
    DockerExecutorFailure,
    DockerNetworkModeV1,
    DockerNetworkPlanV1,
    PosixBoundedDockerExecutorV1,
)

_DOCKER: Final[Path] = Path(HOST_DOCKER_EXECUTABLE_PATH)
_TASK_INPUT_ROOT: Final[Path] = Path(KNOWLEDGE_TASK_INPUT_ROOT_PATH)
_TASK_RESULT_ROOT: Final[Path] = Path(KNOWLEDGE_TASK_RESULT_ROOT_PATH)
_TASK_STATE_ROOT: Final[Path] = Path(KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH)
_TASK_SECRET_ROOT: Final[Path] = Path(KNOWLEDGE_SECRET_TMPFS_ROOT_PATH)
_STATIC_SECRET_ROOT: Final[Path] = Path(KNOWLEDGE_STATIC_SECRET_ROOT_PATH)
_CONTENT_TASK_BROKER_ROOT: Final[Path] = Path(KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH)
_PROC_ROOT: Final[Path] = Path("/proc")
_BOOT_ID_FILE: Final[Path] = Path("/proc/sys/kernel/random/boot_id")
_INPUT_TARGET: Final[str] = str(KNOWLEDGE_ONE_SHOT_INPUT_PATH)
_DIRECT_INPUT_TARGET: Final[str] = str(KNOWLEDGE_IMPORT_BUILD_TASK_INPUT_PATH)
_VERSION_BASELINE_TARGET: Final[str] = str(KNOWLEDGE_VERSION_BASELINE_RUNTIME_PATH)
_SERVICE_ENDPOINTS_TARGET: Final[str] = str(LAUNCHER_SERVICE_ENDPOINTS_TARGET_V1)
_DOCUMENT_PROCESSING_RUNTIME_TARGET: Final[str] = str(KNOWLEDGE_DOCUMENT_PROCESSING_RUNTIME_BINDING_PATH)
_PRODUCER_CONTEXT_TARGET: Final[str] = str(KNOWLEDGE_PRODUCER_CONTEXT_PATH)
_PRODUCED_SECRET_TARGET: Final[str] = str(KNOWLEDGE_PRODUCED_SECRET_ROOT_PATH)
_ONE_SHOT_RESULT_DIRECTORY_TARGET: Final[str] = str(KNOWLEDGE_TASK_RESULT_ROOT_PATH)
_QDRANT_WRITER_PROBE_SECRET_ID: Final[str] = "qdrant_writer_revocation_probe_jwt"
_QDRANT_OBSERVER_SECRET_ID: Final[str] = "qdrant_authoritative_observer_jwt"
_MAXIMUM_QDRANT_SECRET_BYTES: Final[int] = 8_192
_DIRECT_RECOVERY_RECORD_PREFIX_V1: Final[str] = "direct-"
_DIRECT_RECOVERY_RECORD_SUFFIX_V1: Final[str] = ".json"
_DIRECT_RECOVERY_CONTAINER_ID_SUFFIX_V1: Final[str] = ".container-id"
_PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1: Final[str] = ".container-id"
_PRODUCER_CREATE_INTENT_SUFFIX_V1: Final[str] = ".create-intent"
_AUTHORITATIVE_OBSERVER_OWNER_PREFIX_V1: Final[str] = "authoritative-observer-"
_AUTHORITATIVE_OBSERVER_OWNER_SUFFIX_V1: Final[str] = ".json"
_AUTHORITATIVE_OBSERVER_CONTAINER_ID_SUFFIX_V1: Final[str] = ".container-id"
_AUTHORITATIVE_OBSERVER_CREATE_INTENT_SUFFIX_V1: Final[str] = ".create-intent"


@dataclass(slots=True)
class _EngineInstanceV1:
    """root 内存中记录本次创建的唯一动态实例与宿主固定字段。"""

    task_identity: _records.EngineTaskIdentityV1
    profile: OneShotProducerProfileV1
    launcher_invocation_ref: str
    container_id: str
    image_reference: str
    started_boottime_ns: int | None
    started_at: datetime | None
    input_path: Path
    input_directory: Path
    result_directory: Path
    request_path: Path | None
    secret_ids: tuple[str, ...]
    producer_context_path: Path | None = None
    produced_secret_directory: Path | None = None
    produced_secret_ids: tuple[str, ...] = ()
    action_code: str | None = None
    evaluation: PosixEvaluationExecutionV1 | None = None


@dataclass(slots=True)
class _DirectEngineInstanceV1:
    """宿主监督直接父工作的精确容器、deadline 与临时文件。"""

    task_input: ImportBuildWorkerInputV1
    profile: OneShotProducerProfileV1
    container_id: str
    runtime_directory: Path
    runtime_files: tuple[Path, ...]
    recovery_record_path: Path
    recovery_container_id_path: Path
    recovery_lock: _task_files.OwnedFileDescriptorV1 | None = None
    content_task_broker: ContentTaskBrokerProcessHandleV1 | None = None


@dataclass(slots=True)
class _DirectRecoveryStateV1:
    """保存已验真的账本、可选完整 ID，以及 debt 期间持续持有的锁。"""

    record: _records.DirectRecoveryRecordV1
    record_path: Path
    container_id_path: Path
    container_id: str | None
    owner_live: bool
    recovery_lock: _task_files.OwnedFileDescriptorV1 | None


@dataclass(frozen=True, slots=True)
class _DirectContainerCandidateV1:
    """保存 Docker 回读的完整 ID、不可变镜像和冻结 direct labels。"""

    container_id: str
    image_reference: str
    server_labels: Mapping[str, str]


class _DirectRecoveryRecordCleanupFailureV1(LocalLauncherFailure):
    """区分最终 owner 名称尚在与已移除但目录同步失败。"""

    def __init__(self, *, record_retired: bool) -> None:
        super().__init__("broker_runtime_cleanup_failed")
        self.record_retired = record_retired


class PosixDockerOneShotHostTaskEngineV1:
    """只按冻结 profile/driver 操作完整 Docker ID，不接收 RPC 自由配置。"""

    def __init__(
        self,
        *,
        launcher_invocation_ref: str,
        version_baseline: KnowledgeContractBaselineV1,
        project_image_reference: str,
        project_image_manifest_digest: str,
        document_processing_artifacts: DocumentProcessingArtifactIdentityV1 | None = None,
        tokenizer_binding: TokenizerRuntimeBindingV1 | None = None,
        drivers: Mapping[OneShotProducerTaskTypeV1, OneShotDockerProducerDriverV1] | None = None,
        docker_binary: Path = _DOCKER,
        task_input_root: Path = _TASK_INPUT_ROOT,
        task_result_root: Path = _TASK_RESULT_ROOT,
        task_state_root: Path = _TASK_STATE_ROOT,
        task_secret_root: Path = _TASK_SECRET_ROOT,
        static_secret_root: Path = _STATIC_SECRET_ROOT,
        content_task_broker_root: Path = _CONTENT_TASK_BROKER_ROOT,
        deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
        service_endpoints: KnowledgeServiceEndpointsV1 | None = None,
        proc_root: Path = _PROC_ROOT,
        boot_id_file: Path = _BOOT_ID_FILE,
        boottime_ns: Callable[[], int] | None = None,
        clock: Callable[[], datetime] | None = None,
        command_runner: Callable[[Sequence[str], int, bool], subprocess.CompletedProcess[str]] | None = None,
        import_package_ref_resolver: Callable[[str, str], str] | None = None,
        content_task_broker_process_factory: ContentTaskBrokerProcessFactoryV1 | None = None,
        content_broker_executable: Path | None = None,
        authority_lookup: AuthorityLookup | None = None,
        workbench_data_owner: WorkbenchDataOwnerV1 | None = None,
        storage_capacity: StorageCapacityObservationPort | None = None,
        storage_capacity_profile: StorageCapacityProfileV1 = StorageCapacityProfileV1.PRODUCTION,
        import_slot: ImportProcessingSlotV1 | None = None,
    ) -> None:
        """绑定 invocation、已验证基线、项目镜像和受管 capability registry。

        参数:
            launcher_invocation_ref（str）表示当前 root launcher 启动实例的规范 UUIDv7。
            version_baseline（KnowledgeContractBaselineV1）表示所有工作输入必须重绑的知识合同基线身份。
            project_image_reference（str）表示已验证项目镜像的不可变 repository@digest 引用。
            project_image_manifest_digest（str）表示项目镜像 linux/amd64 manifest 的 SHA-256 摘要。
            document_processing_artifacts（DocumentProcessingArtifactIdentityV1 | None）表示资料处理父工作需要的
                解析器、扫描器和项目制品闭集；不运行资料处理时可为空。
            tokenizer_binding（TokenizerRuntimeBindingV1 | None）表示同一受信候选解析的分词器身份；
                知识版本构建必须提供，资料导入和其他任务不读取模型。
            drivers（Mapping[OneShotProducerTaskTypeV1, OneShotDockerProducerDriverV1] | None）表示任务类型到
                固定容器入口的登记；为空时使用生产登记。
            docker_binary（Path）表示已由环境探针核对的 Docker CLI 绝对路径。
            deployment_paths（DeploymentPathsV1）表示启动前固定的宿主路径映射；容器目标仍来自原任务 profile。
            service_endpoints（KnowledgeServiceEndpointsV1 | None）表示组合根共用的端点，必须与部署能力一致。
            storage_capacity（StorageCapacityObservationPort | None）表示实际 data 文件系统的容量；
                省略时绑定生产或批准隔离 data 根。
            storage_capacity_profile（StorageCapacityProfileV1）表示 root 安装策略，必须与密封工作输入一致。
            task_input_root（Path）表示只保存密封工作输入与固定运行绑定的宿主绝对目录。
            task_result_root（Path）表示只保存当前工作结果的宿主绝对目录。
            task_state_root（Path）表示恢复 owner、完整容器 ID 与 create intent 的宿主绝对目录。
            task_secret_root（Path）表示任务私有临时凭据的宿主绝对目录。
            static_secret_root（Path）表示只读静态服务凭据的宿主绝对目录。
            content_task_broker_root（Path）表示每次资料处理 broker 的 create-new 运行根目录。
            proc_root（Path）表示核对 peer、owner 和进程启动时间使用的 procfs 根。
            boot_id_file（Path）表示核对宿主启动身份使用的只读 boot ID 文件。
            boottime_ns（Callable[[], int] | None）表示包含挂起时段的单调纳秒时钟；为空时用生产时钟。
            clock（Callable[[], datetime] | None）表示形成外部观察时间的 UTC 时钟；为空时用系统 UTC。
            command_runner（Callable[[Sequence[str], int, bool], subprocess.CompletedProcess[str]] | None）表示
                隔离测试可注入的 Docker 命令执行器；为空时使用受限生产执行器。
            import_package_ref_resolver（Callable[[str, str], str] | None）表示从空间和清单摘要解析唯一资料包的
                能力；为空时使用固定 inbox 适配器。
            content_task_broker_process_factory（ContentTaskBrokerProcessFactoryV1 | None）表示创建并监督资料处理
                broker 子进程的工厂；为空时使用生产 POSIX 实现。
        """

        paths = (
            docker_binary,
            task_input_root,
            task_result_root,
            task_state_root,
            task_secret_root,
            static_secret_root,
            content_task_broker_root,
            proc_root,
            boot_id_file,
        )
        if (
            not _records._is_uuidv7_v1(launcher_invocation_ref)
            or not isinstance(version_baseline, KnowledgeContractBaselineV1)
            or not project_image_reference.endswith("@" + project_image_manifest_digest)
            or _records._SHA256.fullmatch(project_image_manifest_digest) is None
            or document_processing_artifacts is not None
            and not isinstance(document_processing_artifacts, DocumentProcessingArtifactIdentityV1)
            or isinstance(document_processing_artifacts, DocumentProcessingArtifactIdentityV1)
            and document_processing_artifacts.project_image_manifest_digest != project_image_manifest_digest
            or tokenizer_binding is not None
            and not isinstance(tokenizer_binding, TokenizerRuntimeBindingV1)
            or any(not isinstance(path, Path) or not is_host_absolute_path_v1(path) for path in paths)
        ):
            raise ValueError("one-shot Docker engine 配置无效")
        selected = registered_one_shot_docker_drivers_v1() if drivers is None else drivers
        if not isinstance(selected, Mapping) or any(key is not value.task_type for key, value in selected.items()):
            raise ValueError("one-shot driver registry 无效")
        self._launcher_invocation_ref = launcher_invocation_ref
        self._baseline = version_baseline
        self._project_image_reference = project_image_reference
        self._project_image_manifest_digest = project_image_manifest_digest
        self._document_processing_artifacts = document_processing_artifacts
        self._tokenizer_binding = tokenizer_binding
        self._docker = docker_binary
        self._docker_executor = PosixBoundedDockerExecutorV1(
            docker_binary=docker_binary,
            command_runner=command_runner,
        )
        self._task_input_root = deployment_paths.host_path(task_input_root)
        self._task_result_root = deployment_paths.host_path(task_result_root)
        self._task_state_root = deployment_paths.host_path(task_state_root)
        self._task_secret_root = deployment_paths.host_path(task_secret_root)
        self._static_secret_root = deployment_paths.host_path(static_secret_root)
        self._content_task_broker_root = deployment_paths.host_path(content_task_broker_root)
        self._deployment_paths = deployment_paths
        expected_endpoints = deployment_paths.service_endpoints
        if service_endpoints is not None and (
            not isinstance(service_endpoints, KnowledgeServiceEndpointsV1) or service_endpoints != expected_endpoints
        ):
            raise ValueError("one-shot endpoints deployment mismatch")
        self._service_endpoints = expected_endpoints if service_endpoints is None else service_endpoints
        self._profile_resolver = _profiles.TaskProfileResolverV1(
            import_slot=import_slot,
            project_image_reference=project_image_reference, drivers=MappingProxyType(dict(selected)),
            service_endpoints=self._service_endpoints, read_application_identity=self._application_identity_v1,
            read_sftp_binding=lambda: read_knowledge_sftp_binding_v1(deployment_paths=self._deployment_paths),
        )
        if not isinstance(storage_capacity_profile, StorageCapacityProfileV1):
            raise ValueError("storage_capacity_profile_invalid")
        self._storage_capacity_profile = storage_capacity_profile
        self._storage_capacity = (
            PosixHostDataStorageCapacityV1(deployment_paths=deployment_paths, profile=storage_capacity_profile)
            if storage_capacity is None
            else storage_capacity
        )
        self._proc_root = proc_root
        self._authority_lookup = authority_lookup
        self._workbench_data_owner = workbench_data_owner
        self._boot_id_file = boot_id_file
        self._boottime_ns = boottime_ns or _clock_boottime_ns_v1
        self._clock = clock or _utc_now_v1
        if content_task_broker_process_factory is None:
            selected_content_broker_factory: ContentTaskBrokerProcessFactoryV1 = PosixContentTaskBrokerProcessFactoryV1(
                runtime_root=self._content_task_broker_root,
                deployment_paths=self._deployment_paths,
                boottime_ns=self._boottime_ns,
                nested_container_recovery=self._recover_nested_content_task_container_v1,
                broker_executable=content_broker_executable, authority_lookup=authority_lookup,
            )
        elif callable(getattr(content_task_broker_process_factory, "start", None)) and isinstance(
            getattr(content_task_broker_process_factory, "runtime_root", None), Path
        ):
            selected_content_broker_factory = content_task_broker_process_factory
        else:
            raise ValueError("content task broker process factory 无效")
        if selected_content_broker_factory.runtime_root != self._content_task_broker_root:
            raise ValueError("content task broker runtime root 不一致")
        self._content_task_broker_process_factory = selected_content_broker_factory
        self._import_package_ref_resolver: Callable[[str, str], str]
        if import_package_ref_resolver is None:
            from knowledge_base.adapters.filesystem.import_inbox import PosixImportInbox

            inbox = PosixImportInbox(root=deployment_paths.host_path(Path(KNOWLEDGE_INBOX_ROOT_PATH)))
            self._import_package_ref_resolver = lambda space_ref, manifest_digest: inbox.resolve_unique_package_ref(
                space_ref=space_ref,
                manifest_digest=manifest_digest,
            )
        elif callable(import_package_ref_resolver):
            self._import_package_ref_resolver = import_package_ref_resolver
        else:
            raise ValueError("import package ref resolver 无效")
        self._application_maintenance_lock: _task_files.OwnedFileDescriptorV1 | None = None
        self._application_claim_inspection: DeletionClaimInspectionV1 | None = None
        self._application_startup_active = False
        self._instances: dict[str, _EngineInstanceV1] = {}
        self._direct_instances: dict[str, _DirectEngineInstanceV1] = {}

    def reconcile_startup(self, *, include_direct: bool = True) -> None:
        """维护入口对账 outbox，在与文件处理互斥的宿主维护周期内一并恢复直接任务。"""

        self._deployment_paths.require_unchanged()

        # 普通任务 startup 不等待应用维护；未取得应用目录锁时仅保留其 producer/observer。
        already_held = self._application_maintenance_lock is not None
        self._application_startup_active = True
        try:
            self._reconcile_producer_owners_v1()
            self._cleanup_orphan_producer_sidecars_v1()
            self._reconcile_authoritative_observers_v1()
            if include_direct:
                self._reconcile_direct_orphans_v1()
        finally:
            self._application_startup_active = False
            if not already_held:
                self._release_application_lock_v1()

    def verify_peer(
        self,
        *,
        peer_pid: int,
        peer_uid: int,
        peer_gid: int,
        kbctl_container_id: str,
        launcher_invocation_ref: str,
    ) -> None:
        """从 `/proc/<pid>/cgroup` 证明当期 peer 仍属于精确 kbctl 容器。

        参数:
            peer_pid（int）表示 Unix peer credentials 提供的当前客户端进程 ID。
            peer_uid（int）表示客户端必须逐字匹配的 kbctl 容器 UID。
            peer_gid（int）表示客户端必须逐字匹配的知识库服务 GID。
            kbctl_container_id（str）表示父 broker 已绑定的 64 位小写 Docker 容器 ID。
            launcher_invocation_ref（str）表示客户端必须回显的当前 launcher 调用引用。
        """

        self._deployment_paths.require_unchanged()

        if (
            type(peer_pid) is not int
            or peer_pid <= 0
            or peer_uid != KNOWLEDGE_KBCTL_UID_V1
            or peer_gid != KNOWLEDGE_SERVICE_GID_V1
            or not is_full_docker_container_id_v1(kbctl_container_id)
            or launcher_invocation_ref != self._launcher_invocation_ref
        ):
            raise LocalLauncherFailure("broker_peer_not_permitted")
        try:
            payload = _read_bounded_proc_file_v1(self._proc_root / str(peer_pid) / "cgroup")
            validate_broker_peer_cgroup_v1(payload.decode("ascii"), container_id=kbctl_container_id)
        except (OSError, ValueError):
            raise LocalLauncherFailure("broker_peer_not_permitted") from None

    def preflight(
        self, profile: OneShotProducerProfileV1, *,
        dispatch_mode: OneShotDispatchModeV1 = OneShotDispatchModeV1.LAUNCH_ONCE,
    ) -> None:
        """按原票据用途核能力；旧任务对账不依赖新生产者的输入、镜像或网络。

        参数:
            profile（OneShotProducerProfileV1）表示数据库领取前需要证明可执行性的冻结 producer 配置。
            dispatch_mode（OneShotDispatchModeV1）表示启动新任务或只对账原任务，不从文件现状推定。
        """

        self._deployment_paths.require_unchanged()

        if type(dispatch_mode) is not OneShotDispatchModeV1:
            raise LocalLauncherFailure("task_dispatch_mode_invalid")
        if dispatch_mode is OneShotDispatchModeV1.RECONCILE_ONLY:
            self._verify_observation_capability_v1(profile)
            return
        if profile.task_type is OutboxTaskTypeV1.DELETION:
            # 删除候选尚未交付，先核共用宿主能力；具体权限叶在同一行锁内核验后才允许领取。
            self._verify_engine_capability_v1(profile)
        else:
            self._preflight_resolved_v1(profile, self._profile_resolver.resolve(profile))

    def _preflight_resolved_v1(
        self,
        profile: OneShotProducerProfileV1,
        resolved: _profiles.ResolvedProducerV1,
    ) -> None:
        """领取前复核冻结 profile 的静态输入；任务生成的临时路径仍在 create 前核验。"""

        self._verify_engine_capability_v1(profile)
        if profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION:
            from knowledge_base.adapters.filesystem.evaluation_verification import (
                require_host_evaluation_calibration_v1,
            )

            try:
                require_host_evaluation_calibration_v1(
                    self._deployment_paths, artifact_digest=resolved.image_reference.rpartition("@")[2],
                )
            except (OSError, ValueError) as error:
                raise LocalLauncherFailure("evaluation_calibration_required") from error
        for source, _target, _writable in self._configured_mounts_v1(resolved, values=None):
            try:
                _task_files._verify_root_anchored_mount_source_v1(source, deployment_paths=self._deployment_paths)
            except OSError as error:
                raise LocalLauncherFailure(f"task_mount_capability_unavailable:{profile.task_type.value}") from error
        if profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION:
            if self._deployment_paths.approved_root is None:
                raise LocalLauncherFailure("evaluation_control_authority_unavailable")
            require_installed_evaluation_control_v1(self._deployment_paths)
            for secret in resolved.consumed_secret_profiles:
                raw = self._read_consumed_static_secret_v1(secret, resolved)
                raw[:] = b"\x00" * len(raw)
        self._verify_image_v1(resolved.image_reference)
        if resolved.sftp_binding is not None:
            _require_access_change_host_memory_v1()
            resolved.sftp_binding.require_known_hosts(
                _task_files._read_root_file_v1(
                    self._static_secret_root / "sftp_known_hosts",
                    0o444,
                    16_384,
                    deployment_paths=self._deployment_paths,
                )
            )
        if resolved.deletion_leaf == "postgres":
            _task_files._read_root_file_v1(
                self._static_secret_root / "postgres_control_service_credentials",
                0o400,
                65_536,
                deployment_paths=self._deployment_paths,
            )
        try:
            available = self._docker_executor.verify_networks(
                DockerNetworkPlanV1.none_v1()
                if resolved.deletion_leaf in {"local", "application"}
                else DockerNetworkPlanV1.static_addresses_v1(_all_network_addresses_v1(resolved))
            )
        except DockerExecutorFailure as error:
            raise _local_docker_failure_v1(error) from None
        except (TypeError, ValueError):
            available = False
        if not available:
            raise LocalLauncherFailure(f"task_network_capability_unavailable:{profile.task_type.value}")

    def _configured_mounts_v1(
        self, resolved: _profiles.ResolvedProducerV1, *, values: Mapping[str, str] | None,
    ) -> tuple[tuple[Path, str, bool], ...]:
        """预检与启动消费同一挂载声明；无任务身份时只投影不含占位符的静态来源。"""
        mounts: list[tuple[Path, str, bool]] = []
        for writable, targets in ((False, resolved.read_only_mounts), (True, resolved.read_write_mounts)):
            for target in targets:
                source = (str(resolved.evaluation_mount_sources[target])
                          if not writable and resolved.evaluation_mount_sources is not None else target)
                if values is None and _profiles._PLACEHOLDER.search(source + target):
                    continue
                bindings = {} if values is None else values
                host = Path(_resolve_mount_path_v1(source, bindings))
                if writable or resolved.evaluation_mount_sources is None:
                    host = self._deployment_paths.host_path(host)
                mounts.append((host, _resolve_mount_path_v1(target, bindings), writable))
        return tuple(mounts)

    def launch(self, spec: OneShotHostLaunchSpecV1) -> str:
        """生成 create-new 固定字段、执行 Docker create/inspect/start，并原子记录恢复身份。

        参数:
            spec（OneShotHostLaunchSpecV1）表示绑定任务输入、producer profile、标签和 launcher 身份的启动规格。

        返回:
            str: 已启动且写入恢复账本的 64 位小写 Docker 容器 ID。
        """

        self._deployment_paths.require_unchanged()

        if spec.launcher_invocation_ref != self._launcher_invocation_ref:
            raise LocalLauncherFailure("broker_task_input_identity_mismatch")
        resolved = self._resolve_task_profile_v1(spec.profile, spec.task_input)
        self._preflight_resolved_v1(spec.profile, resolved)
        task_input = spec.task_input
        execution_docker = (self._application_execution_docker_v1(task_input)
                            if resolved.deletion_leaf == "application" else None)
        _require_registered_action_v1(task_input, allowed_action_codes=resolved.allowed_action_codes)
        if resolved.deletion_leaf == "application":
            self._require_application_task_lock_v1(allowed_outbox_ref=None)
            if self._application_claim_inspection is None:
                raise LocalLauncherFailure("application_deletion_preclaim_missing")
            self._application_claim_inspection.require_task_input(task_input)
        if task_input.outbox_ref in self._instances:
            raise LocalLauncherFailure("broker_duplicate_active_instance")
        task_identity = _records.EngineTaskIdentityV1.from_task_input(task_input)
        input_directory = self._task_input_root / task_input.outbox_ref
        input_path = input_directory / "input.json"
        producer_context_path = input_directory / "producer-context.json"
        result_directory = self._task_result_root / task_input.outbox_ref
        request_path = self._producer_request_path_v1(
            task_input.outbox_ref, resolved, task_code=task_input.task_code,
        )
        staged_secret_ids = resolved.secret_ids
        action_value = task_input.task_input_object().get("action_code")
        action_code = action_value if isinstance(action_value, str) else None
        if action_code == QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value:
            staged_secret_ids = (*staged_secret_ids, _QDRANT_WRITER_PROBE_SECRET_ID)
        produced_secret_ids = tuple(profile.secret_id for profile in resolved.produced_secret_profiles)
        produced_secret_directory = _produced_secret_directory_v1(
            task_input,
            resolved,
            task_secret_root=self._task_secret_root,
        )
        container_id: str | None = None
        instance: _EngineInstanceV1 | None = None
        recovery_owner_created = False
        create_attempted = False
        deletion_guard = ExitStack()
        deletion_parent: Path | None = None
        deletion_snapshot: LocalDeletionTargetSnapshotV1 | None = None
        deletion_lifecycle: Mapping[str, object] | None = None
        application: BoundApplicationRuntimeV1 | None = None
        application_containers: ApplicationProcessesV1 | None = None
        application_context: Mapping[str, object] | None = None
        application_observation_path = input_directory / "application-host-observation.json"
        self._require_producer_runtime_absent_v1(
            task_identity,
            request_path=request_path,
            produced_secret_directory=produced_secret_directory,
        )
        try:
            if resolved.deletion_leaf == "application":
                application = deletion_guard.enter_context(open_application_runtime_binding_v1(self._deployment_paths))
                application_containers = inspect_bound_application_v1(
                    application, deployment_paths=self._deployment_paths,
                    docker=execution_docker or self._docker_executor,
                )
                if (application_containers.backend.status, application_containers.gateway.status) != (
                    "running", "running",
                ):
                    raise LocalLauncherFailure("application_deletion_runtime_not_running")
                application_context = application_producer_context_v1(application, application_containers)
            if resolved.deletion_leaf == "local":
                deletion_binding = local_deletion_binding_v1(task_input)
                deletion_lifecycle = self._local_deletion_host_lifecycle_v1(task_input, deletion_binding)
                if deletion_binding.target_kind != "cache":
                    deletion_parent, _parent_fd, deletion_snapshot = deletion_guard.enter_context(
                        open_local_deletion_target_v1(deletion_binding, deployment_paths=self._deployment_paths)
                    )
            # owner 是本次 regular producer 的首个持久副作用。后续任一
            # runtime create-new/chown 失败都可只凭这个闭集计划精确回收。
            self._write_recovery_record_v1(
                task_identity,
                spec.profile,
                resolved=resolved,
                launcher_invocation_ref=self._launcher_invocation_ref,
                action_code=action_code,
                secret_ids=staged_secret_ids,
                produced_secret_ids=produced_secret_ids,
                has_produced_secret_directory=produced_secret_directory is not None,
                has_request_file=request_path is not None,
            )
            recovery_owner_created = True
            input_path, input_directory = self._write_task_input_file_v1(task_input)
            producer_context_path = self._write_producer_context_file_v1(
                task_input,
                spec.profile,
                resolved,
                deletion_target=None if deletion_snapshot is None else deletion_snapshot.to_object(),
                deletion_lifecycle=deletion_lifecycle,
                application_context=application_context,
            )
            result_directory = self._create_producer_result_directory_v1(task_input, resolved)
            mounts: list[tuple[Path, str, bool]] = [
                (input_path, _INPUT_TARGET, False),
                (producer_context_path, _PRODUCER_CONTEXT_TARGET, False),
                (result_directory, _ONE_SHOT_RESULT_DIRECTORY_TARGET, True),
            ]
            if spec.profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION:
                # 评测只消费原 stdin 和本机控制通道，不挂载可写结果目录或整份任务载荷。
                mounts.clear()
            if application is not None:
                # 容器仅创建尚未执行；原完整 ID 落账并核验应用运行身份后，才原位写入真实观察。
                _task_files._write_create_new_v1(
                    application_observation_path, b"", 0o444, deployment_paths=self._deployment_paths,
                )
                mounts.extend(_application_maintenance_mounts_v1(application, application_observation_path))
            if deletion_parent is not None:
                mounts.append(
                    (
                        deletion_parent,
                        "/target-parent",
                        deletion_binding.target_kind != "task_workspace"
                        and deletion_snapshot is not None
                        and deletion_snapshot.target_inode is not None,
                    )
                )
            written_request_path = self._write_registered_request_file_v1(task_input, resolved)
            if written_request_path != request_path:
                raise LocalLauncherFailure("task_request_mount_invalid")
            if request_path is not None and resolved.request_mount is not None:
                mounts.append(
                    (
                        request_path,
                        _resolve_mount_path_v1(
                            str(resolved.request_mount["container_target"]), _placeholder_values_v1(task_input)
                        ),
                        False,
                    )
                )
            consumed_secret_paths = self._copy_consumed_secret_files_v1(task_input, resolved)
            if spec.profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION:
                _task_files._mkdir_exact_v1(self._task_secret_root / task_input.outbox_ref / "control", 0o755,
                                deployment_paths=self._deployment_paths)
            for profile, source in zip(
                resolved.consumed_secret_profiles,
                consumed_secret_paths,
                strict=True,
            ):
                mounts.append((source, profile.container_path, False))
            if action_code == QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value:
                writer_secret = self._copy_probe_secret_file_v1(
                    source=(self._task_secret_root / _writer_secret_operation_ref_v1(task_input)
                            / _profiles._QDRANT_WRITER_SECRET_ID),
                    source_uid=IMPORT_BUILD_WORKER_UID_V1,
                    source_gid=IMPORT_BUILD_WORKER_GID_V1,
                    target=self._task_secret_root / task_input.outbox_ref / _QDRANT_WRITER_PROBE_SECRET_ID,
                    producer_uid=resolved.uid,
                    producer_gid=resolved.gid,
                )
                mounts.append((writer_secret, str(CONTAINER_SECRET_ROOT_PATH / "qdrant_writer_jwt"), False))
            written_produced_secret_directory = self._create_produced_secret_directory_v1(
                task_input,
                resolved,
            )
            if written_produced_secret_directory != produced_secret_directory:
                raise LocalLauncherFailure("task_secret_capability_unavailable")
            if produced_secret_directory is not None:
                mounts.append((produced_secret_directory, _PRODUCED_SECRET_TARGET, True))
            values = _placeholder_values_v1(task_input)
            mounts.extend(self._configured_mounts_v1(resolved, values=values))
            for source, _target, _writable in mounts:
                try:
                    if source == deletion_parent or (application is not None and source in {
                        application.volume_path, application.operation_lock_path,
                    }):
                        # 删除父已由尚未退出的目标 FD 能力逐层验真；CAS 子链属于固定工作器。
                        continue
                    _task_files._verify_root_anchored_mount_source_v1(
                        source,
                        deployment_paths=self._deployment_paths,
                    )
                except OSError:
                    raise LocalLauncherFailure(
                        f"task_mount_capability_unavailable:{spec.profile.task_type.value}"
                    ) from None
            if spec.profile.task_type is not OutboxTaskTypeV1.RELEASE_EVALUATION:
                _require_result_mount_v1(result_directory, mounts)
            if execution_docker is None:
                command = self._create_command_v1(spec, resolved, mounts)
            else:
                docker_spec = self._docker_container_spec_v1(spec, resolved, mounts)
                execution_docker.require_image_volume_targets_covered(docker_spec)
                command = execution_docker.create_command(docker_spec)
            # intent 只在全部 runtime 已落盘且紧邻 Docker create 时发布。
            # 因而 owner 无 intent 永远不授权任何 Docker 查询或删除。
            self._publish_producer_create_intent_v1(task_input.outbox_ref)
            create_attempted = True
            created = (self._run if execution_docker is None else execution_docker.run)(command, 30, True)
            created_container_id = created.stdout.strip()
            if not is_full_docker_container_id_v1(created_container_id):
                raise LocalLauncherFailure("broker_container_create_invalid")
            container_id = created_container_id
            instance = _EngineInstanceV1(
                task_identity=task_identity,
                profile=spec.profile,
                launcher_invocation_ref=self._launcher_invocation_ref,
                container_id=container_id,
                image_reference=resolved.image_reference,
                started_boottime_ns=None,
                started_at=None,
                input_path=input_path,
                producer_context_path=producer_context_path,
                input_directory=input_directory,
                result_directory=result_directory,
                request_path=request_path,
                secret_ids=staged_secret_ids,
                produced_secret_directory=produced_secret_directory,
                produced_secret_ids=produced_secret_ids,
                action_code=action_code,
            )
            self._publish_producer_container_id_v1(task_input.outbox_ref, container_id)
            self._connect_secondary_networks_v1(container_id, _network_plan_for_spec_v1(spec, resolved))
            if spec.profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION:
                # 完整 created 核验由评测监督器执行，随后才允许启动并交付 stdin。
                pass
            elif execution_docker is None:
                self._verify_created_v1(container_id, spec, resolved, mounts)
            else:
                self._verify_created_v1(container_id, spec, resolved, mounts, execution_docker=execution_docker)
            if application is not None:
                if application_context is None or application_containers is None:
                    raise LocalLauncherFailure("application_deletion_context_missing")
                if isinstance(application.installation, NativeApplicationRuntimeBindingV1):
                    native_request_v1(application, "purge-uploads", payload={
                        "task_input": json.loads(task_input.canonical_bytes),
                        "original_processes": application_context["application_service_binding"],
                    }, seconds=min(30, math.ceil(self._application_remaining_seconds_v1(task_input))))
                _capture_application_observation(
                    application_observation_path, task_input, binding=application, original_context=application_context,
                    deployment_paths=self._deployment_paths, docker=execution_docker or self._docker_executor,
                    observed_at=self._clock(), workbench_owner=self._workbench_data_owner,
                )
            deletion_guard.close()
            if spec.profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION:
                original_instance = instance
                instance.evaluation = PosixEvaluationExecutionV1(
                    task=task_input, paths=self._deployment_paths, executor=self._docker_executor,
                    spec=self._docker_container_spec_v1(spec, resolved, mounts), container_id=container_id,
                    control_directory=self._task_secret_root / task_input.outbox_ref / "control",
                    implementation_artifact_digest=self._project_image_manifest_digest,
                    cleanup_secrets=lambda: _cleanup_secret_directory_v1(
                        self._task_secret_root / task_input.outbox_ref, secret_ids=staged_secret_ids,
                        owner_uid=resolved.uid, owner_gid=resolved.gid, deployment_paths=self._deployment_paths,
                    ),
                    publish=lambda receipt: self._publish_evaluation_execution_v1(
                        original_instance, task_input, receipt,
                    ),
                )
                instance.evaluation.start()
            elif execution_docker is None:
                self._start_container_v1(container_id)
            else:
                execution_docker.start(container_id)
            instance.started_boottime_ns = _records._require_uint64_v1(self._boottime_ns())
            instance.started_at = _records._require_utc_v1(self._clock())
            self._instances[task_input.outbox_ref] = instance
            return container_id
        except BaseException as error:
            if create_attempted:
                # create/start 已交给 Docker 后，回包丢失不能证明业务副作用未发生。
                # 保留原容器、输入、凭据与 owner，由监督退出和独立观察决定后续清理。
                if instance is not None:
                    self._instances.setdefault(task_input.outbox_ref, instance)
                raise LocalLauncherFailure("broker_launch_result_unknown") from error
            _remove_task_runtime_files_v1(
                input_path,
                producer_context_path,
                input_directory,
                request_path,
                result_directory,
                task_input=task_input,
                secret_directory=self._task_secret_root / task_input.outbox_ref,
                secret_ids=staged_secret_ids,
                secret_owner_uid=resolved.uid,
                secret_owner_gid=resolved.gid,
                produced_secret_directory=produced_secret_directory,
                produced_secret_ids=produced_secret_ids,
                keep_result=False,
                deployment_paths=self._deployment_paths,
            )
            if recovery_owner_created:
                self._cleanup_producer_recovery_owner_v1(task_input.outbox_ref)
            raise
        finally:
            deletion_guard.close()

    def _publish_evaluation_execution_v1(
        self, instance: _EngineInstanceV1, task: OneShotTaskInputV1, receipt: EvaluationExecutionReceiptV1,
    ) -> None:
        """原宿主发布执行或准备失败回执；评测进程不挂载结果目录，质量判定由控制库另行完成。"""
        self._require_producer_recovery_owner_v1(instance, allow_absent=False)
        result = _evaluation_receipt_result_v1(receipt)
        payload = encode_producer_result_record_v1(task=task,
            artifact_digest=instance.profile.producer_artifact_digest,
            result_profile_id=instance.profile.task_result_profile_id,
            # 任务结果记录宿主原任务的开始；进程从未启动时，执行回执仍保持 started_at=null。
            started_at=(receipt.started_at or task.database_claimed_at).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            completed_at=receipt.finished_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            result=result, outcome="succeeded", execution_receipt=receipt.canonical_bytes())
        _task_files._publish_create_new_v1(instance.result_directory / "result.json", payload, 0o400,
                               deployment_paths=self._deployment_paths)

    def _finish_unstarted_evaluation_v1(
        self, instance: _EngineInstanceV1, query: OneShotHostObservationQueryV1,
    ) -> None:
        """结束准备失败的原空运行；恢复先证明原监督者已失败退休或原 launcher 消失，不启动第二个生产者。"""
        self._require_producer_recovery_owner_v1(instance, allow_absent=False)
        original_query = replace(query, launcher_invocation_ref=instance.launcher_invocation_ref,
                                 bound_container_id=instance.container_id)
        task = self._load_verified_instance_input_v1(original_query, instance)
        self._require_evaluation_host_retired_v1(instance, query)
        actual = read_evaluation_container_observation_v1(self._docker_executor, instance.container_id)
        if actual.started_at is not None:
            raise LocalLauncherFailure("evaluation_unstarted_run_conflict")
        artifact = instance.image_reference.rpartition("@")[2]
        result = asyncio.run(finish_unstarted_evaluation_run_v1(task, self._deployment_paths, artifact))
        receipt = form_unstarted_evaluation_receipt_v1(result, actual, task=task, artifact_digest=artifact,
            environment_profile="isolated_test" if self._deployment_paths.approved_root is not None else "production")
        self._complete_recovered_evaluation_v1(instance, task, result, receipt)

    def _require_evaluation_host_retired_v1(
        self, instance: _EngineInstanceV1, query: OneShotHostObservationQueryV1,
    ) -> None:
        """恢复仅接续已失败退休的监督者，或已证明消失的原 launcher；不与正常回执发布竞争。"""
        if instance.evaluation is None:
            if (query.dispatch_mode is not OneShotDispatchModeV1.RECONCILE_ONLY
                    or instance.launcher_invocation_ref == self._launcher_invocation_ref):
                raise LocalLauncherFailure("evaluation_original_host_not_retired")
            parents = self._run(
                (
                    str(self._docker),
                    "ps",
                    "--all",
                    "--no-trunc",
                    "--filter",
                    "label=com.lyraflock-kb.resource-owner=kbctl-launcher-v1",
                    "--filter",
                    f"label=com.lyraflock-kb.invocation-ref={instance.launcher_invocation_ref}",
                    "--format",
                    "{{.ID}}",
                ),
                30,
                True,
            )
            if parents.returncode != 0 or parents.stderr or parents.stdout.strip():
                raise LocalLauncherFailure("evaluation_original_host_not_retired")
        elif not instance.evaluation.finished.is_set() or instance.evaluation.failure_code is None:
            raise LocalLauncherFailure("evaluation_original_host_not_retired")
        else:
            instance.evaluation.close()

    def _recover_exited_evaluation_v1(
        self, instance: _EngineInstanceV1, query: OneShotHostObservationQueryV1,
    ) -> None:
        """原容器已退出但回执未落盘时，只读原 PG 结束事实并清理原资源，不重新执行轴。"""
        self._require_producer_recovery_owner_v1(instance, allow_absent=False)
        self._require_evaluation_host_retired_v1(instance, query)
        original_query = replace(query, launcher_invocation_ref=instance.launcher_invocation_ref,
                                 bound_container_id=instance.container_id)
        task = self._load_verified_instance_input_v1(original_query, instance)
        actual = read_evaluation_container_observation_v1(self._docker_executor, instance.container_id)
        artifact = instance.image_reference.rpartition("@")[2]
        result = asyncio.run(read_finished_evaluation_run_v1(task, self._deployment_paths, artifact))
        receipt = form_exited_evaluation_receipt_v1(result, actual, task=task, artifact_digest=artifact,
            environment_profile="isolated_test" if self._deployment_paths.approved_root is not None else "production")
        self._complete_recovered_evaluation_v1(instance, task, result, receipt)

    def _complete_recovered_evaluation_v1(
        self, instance: _EngineInstanceV1, task: OneShotTaskInputV1, result: Mapping[str, object],
        receipt: EvaluationExecutionReceiptV1,
    ) -> None:
        """核原 full ID，清理并证明凭据缺席后才发布；回执沿原身份独占落盘。"""
        metadata = result["metadata"]
        assert isinstance(metadata, dict)
        require_evaluation_run_exit_v1(metadata, receipt,
            read_evaluation_container_observation_v1(self._docker_executor, instance.container_id))
        resolved = self._resolve_task_profile_v1(instance.profile, task)
        _cleanup_secret_directory_v1(self._task_secret_root / task.outbox_ref, secret_ids=instance.secret_ids,
            owner_uid=resolved.uid, owner_gid=resolved.gid, deployment_paths=self._deployment_paths)
        try:
            os.lstat(self._task_secret_root / task.outbox_ref)
        except FileNotFoundError:
            pass
        else:
            raise LocalLauncherFailure("evaluation_secret_cleanup_incomplete")
        require_evaluation_run_exit_v1(metadata, receipt,
            read_evaluation_container_observation_v1(self._docker_executor, instance.container_id))
        from knowledge_base.adapters.evaluation.postgres_lifecycle import finish_interrupted_evaluation_postgres

        finish_interrupted_evaluation_postgres(self._deployment_paths, instance.container_id)
        self._publish_evaluation_execution_v1(instance, task, receipt)

    def _authoritative_observe_evaluation_v1(
        self, spec: OneShotAuthoritativeObservationSpecV1,
    ) -> OneShotAuthoritativeObservationResultV1:
        """独立核原容器执行状态、控制库与凭据清理；不从生产者的结果字段推导成功。"""
        task = spec.task_input
        instance = self._instances.get(task.outbox_ref)
        if instance is None:
            raise LocalLauncherFailure("broker_reconcile_identity_missing")
        self._require_producer_recovery_owner_v1(instance, allow_absent=False)
        document = json.loads(_task_files._read_root_file_v1(instance.result_directory / "result.json", 0o400, 65_536,
                                               deployment_paths=self._deployment_paths))
        if document.get("input_digest") != task.input_digest or not isinstance(document.get("execution_receipt"), dict):
            raise LocalLauncherFailure("evaluation_execution_receipt_conflict")
        receipt = EvaluationExecutionReceiptV1.from_canonical_bytes(
            canonical_json_bytes_v1(document["execution_receipt"]),
        )
        if receipt.run_ref != task.outbox_ref or receipt.definition_digest != task.task_input_object().get(
            "evaluation_definition_digest",
        ):
            raise LocalLauncherFailure("evaluation_execution_receipt_conflict")
        metadata = asyncio.run(observe_installed_evaluation_run_v1(
            task, self._deployment_paths, instance.image_reference.rpartition("@")[2],
        ))
        actual = read_evaluation_container_observation_v1(self._docker_executor, instance.container_id)
        require_evaluation_run_exit_v1(metadata, receipt, actual)
        try:
            os.lstat(self._task_secret_root / task.outbox_ref)
        except FileNotFoundError:
            pass
        else:
            raise LocalLauncherFailure("evaluation_secret_cleanup_incomplete")
        result = _evaluation_receipt_result_v1(receipt)
        if tuple(result) != spec.result_field_names:
            raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")
        return self._host_observation_v1(spec, result, persistence=json.loads(receipt.canonical_bytes()))

    def _host_observation_v1(
        self, spec: OneShotAuthoritativeObservationSpecV1, result: Mapping[str, object], *,
        persistence: object | None = None,
    ) -> OneShotAuthoritativeObservationResultV1:
        """封装宿主独立读到的精确结果，沿原 broker 身份和结果字段合同交付。"""
        if set(result) != set(spec.result_field_names):
            raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")
        body = {"schema_version": 1,
                **{key: value for key, value in spec.broker_identity.items() if key != "result_field_names_digest"},
                "result_fields": result, "observed_at": self._clock().strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
        if persistence is not None:
            body["verified_persistence"] = persistence
        body["record_digest"] = "sha256:" + hashlib.sha256(canonical_json_bytes_v1(body)).hexdigest()
        return OneShotAuthoritativeObservationResultV1(canonical_record_bytes=canonical_json_bytes_v1(body))

    def _observe_local_cleanup_v1(
        self, spec: OneShotAuthoritativeObservationSpecV1, instance: _EngineInstanceV1,
    ) -> OneShotAuthoritativeObservationResultV1:
        """在原生产者退出后，以原封存身份重开父目录，从宿主独立核实目标缺席。"""
        task = spec.task_input
        binding = local_deletion_binding_v1(task)
        context = json.loads(_task_files._read_root_file_v1(
            instance.producer_context_path or instance.input_directory / "producer-context.json",
            0o444, 65536, deployment_paths=self._deployment_paths,
        ))
        lifecycle = self._local_deletion_host_lifecycle_v1(task, binding)
        if context.get("deletion_host_lifecycle") != lifecycle:
            raise LocalLauncherFailure("local_deletion_host_lifecycle_changed")
        original = LocalDeletionTargetSnapshotV1.from_object(context.get("deletion_target"))
        with open_local_deletion_target_v1(binding, deployment_paths=self._deployment_paths) as (_, parent, current):
            if (current.parent_device, current.parent_inode, current.leaf) != (
                original.parent_device, original.parent_inode, original.leaf,
            ):
                raise LocalLauncherFailure("local_deletion_parent_changed")
            result = observe_bound_local_target_absence_v1(parent, original, binding, host_lifecycle=lifecycle)
        return self._host_observation_v1(spec, result)

    def _local_deletion_host_lifecycle_v1(
        self,
        task_input: OneShotTaskInputV1,
        binding: LocalDeletionBindingV1 | GovernedContentDeletionBindingV1 | CasPublicationDeletionBindingV1,
    ) -> Mapping[str, object]:
        """独立证明同 boot 父 owner 已退休且所有状态的该操作父容器均不存在；不伪造历史 full ID。"""
        if _read_boot_id_v1(self._boot_id_file) != task_input.host_boot_id:
            raise LocalLauncherFailure("local_deletion_host_boot_changed")
        if isinstance(binding, CasPublicationDeletionBindingV1):
            if not self.require_cas_producer_absent(binding.producer):
                raise LocalLauncherFailure("cas_producer_absence_pending")
            return binding.host_lifecycle(task_input.host_boot_id)
        if isinstance(binding, GovernedContentDeletionBindingV1):
            return self._governed_deletion_host_lifecycle_v1(task_input, binding)
        self._require_retired_build_parent_v1(binding.build_operation_ref)
        return {
            "source_code": "current_host_managed_parent_absence",
            "host_boot_id": task_input.host_boot_id,
            "build_operation_ref": binding.build_operation_ref,
            "task_code": OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER.value,
            "direct_owner_retired": True,
            "all_parent_containers_absent": True,
        }

    def _require_retired_build_parent_v1(self, operation_ref: str) -> None:
        """核对原构建的宿主恢复记录、完整容器清单和固定部署根。"""
        for path in (
            self._direct_recovery_record_path_v1(operation_ref),
            self._direct_recovery_container_id_path_v1(operation_ref),
        ):
            try:
                _task_files._read_root_file_v1(path, 0o400, 65_536, deployment_paths=self._deployment_paths)
            except FileNotFoundError:
                pass
            else:
                raise LocalLauncherFailure("local_deletion_direct_owner_not_retired")
        observed = self._run(
            (
                str(self._docker),
                "ps",
                "--all",
                "--no-trunc",
                "--filter",
                "label=task_code=kb-import-build-worker",
                "--filter",
                f"label=operation_ref={operation_ref}",
                "--format",
                "{{.ID}}",
            ),
            30,
            False,
        )
        if observed.returncode != 0 or observed.stderr or observed.stdout.strip():
            raise LocalLauncherFailure("local_deletion_direct_container_not_absent")
        self._deployment_paths.require_unchanged()

    def verify_deletion_claim(
        self, inspection: DeletionClaimInspectionV1, *, profile: OneShotProducerProfileV1,
    ) -> None:
        """同数据库空间行锁内复核真实父消费者，原未知工作未消失时拒绝领取。

        参数:
            inspection（DeletionClaimInspectionV1）表示受控 inspect_next 锁定的义务候选。
            profile（OneShotProducerProfileV1）表示同一次票据已冻结的任务配置。
        """
        self._deployment_paths.require_unchanged()
        if profile.task_type.value != inspection.task_code:
            raise LocalLauncherFailure("deletion_claim_identity_mismatch")
        payload = inspection.payload()
        claim_context = payload.get("server_claim_context")
        if profile.task_type is OutboxTaskTypeV1.DELETION:
            from knowledge_base.domain.governance.deletion import deletion_target_profile_leaf_v1

            leaf = deletion_target_profile_leaf_v1(
                payload.get("target_kind"), governed=inspection.requires_space_parent_absence,
            )
            self._preflight_resolved_v1(profile, self._profile_resolver.resolve(profile, deletion_leaf=leaf))
            if (leaf == "local" and isinstance(claim_context, Mapping)
                    and claim_context.get("trigger_object_kind") == "build_attempt"):
                self._require_retired_build_parent_v1(inspection.operation_ref)
        if isinstance(claim_context, Mapping) and claim_context.get("trigger_object_kind") == "cas_publication":
            self._require_original_operation_absent_v1(inspection.operation_ref)
        if inspection.requires_space_parent_absence:
            if inspection.space_ref is None:
                raise LocalLauncherFailure("deletion_claim_space_missing")
            self._require_space_parent_absence_v1(inspection.space_ref)
            if inspection.payload().get("target_kind") in {"cache", "grounded_answer"}:
                self._require_application_task_lock_v1(allowed_outbox_ref=None)
                self._application_claim_inspection = inspection
                with open_application_runtime_binding_v1(self._deployment_paths) as application:
                    observed = inspect_bound_application_v1(
                        application,
                        deployment_paths=self._deployment_paths,
                        docker=self._docker_executor,
                    )
                    if observed.backend.status != "running" or observed.gateway.status != "running":
                        raise LocalLauncherFailure("application_deletion_claim_runtime_not_running")
        self._deployment_paths.require_unchanged()

    def _try_acquire_application_lock_v1(self) -> bool:
        """尝试在应用状态目录上取得非阻塞内核锁。"""
        if self._application_maintenance_lock is not None:
            require_application_maintenance_lock_v1(
                self._application_maintenance_lock, self._task_state_root, self._deployment_paths,
            )
            return True
        self._application_maintenance_lock = open_application_maintenance_lock_v1(
            self._task_state_root, self._deployment_paths,
        )
        return self._application_maintenance_lock is not None

    def _release_application_lock_v1(self) -> None:
        """本次监督结束释放内核锁；原持久 owner 的未完成事实仍阻止新领取。"""
        if self._application_maintenance_lock is not None:
            self._application_maintenance_lock.close()
            self._application_maintenance_lock = None
        self._application_claim_inspection = None

    def _require_application_task_lock_v1(self, *, allowed_outbox_ref: str | None) -> None:
        """新领取不允许任何旧应用 owner；对账仅允许重新认证原 outbox 后的同一记录。"""
        for identity, _ in self._application_owner_records_v1():
            if identity.outbox_ref != allowed_outbox_ref:
                raise LocalLauncherFailure("application_deletion_previous_result_unknown")

    def _application_owner_records_v1(self) -> tuple[tuple[_records.EngineTaskIdentityV1, Mapping[str, object]], ...]:
        """同一稳定目录 FD 锁内读取完整 owner 闭集，不从 SQL 或自由路径反推本地身份。"""
        if not self._try_acquire_application_lock_v1():
            raise LocalLauncherFailure("application_deletion_runtime_busy")
        held = self._application_maintenance_lock
        if held is None or held.value is None:
            raise LocalLauncherFailure("application_deletion_runtime_busy")
        records: list[tuple[_records.EngineTaskIdentityV1, Mapping[str, object]]] = []
        for name in sorted(os.listdir(held.value)):
            if name.endswith(".cleanup.json"):
                receipt = self._read_adopted_cleanup_v1(name.removesuffix(".cleanup.json"))
                if (receipt is not None and receipt.task_input.task_code == OutboxTaskTypeV1.DELETION.value
                        and self._is_application_record_v1(receipt.producer_record)):
                    records.append(
                        (_records.EngineTaskIdentityV1.from_task_input(receipt.task_input), receipt.producer_record)
                    )
                continue
            if not name.endswith(".json") or not _records._is_uuidv7_v1(name.removesuffix(".json")):
                continue
            raw = _task_files._read_root_file_v1(
                self._task_state_root / name, 0o400, 65_536, deployment_paths=self._deployment_paths,
            )
            record = json.loads(raw)
            if not isinstance(record, Mapping) or raw != canonical_json_bytes_v1(record):
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
            identity = _records.require_producer_owner_envelope_v1(record)
            if identity.outbox_ref + ".json" != name:
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
            if identity.task_code == OutboxTaskTypeV1.DELETION.value and self._is_application_record_v1(record):
                records.append((identity, record))
        require_application_maintenance_lock_v1(held, self._task_state_root, self._deployment_paths)
        unique: dict[str, tuple[_records.EngineTaskIdentityV1, Mapping[str, object]]] = {}
        for identity, record in records:
            if identity.outbox_ref in unique and unique[identity.outbox_ref] != (identity, record):
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
            unique[identity.outbox_ref] = (identity, record)
        return tuple(unique[key] for key in sorted(unique))

    def inspect_task_residual(
        self, profile: OneShotProducerProfileV1, *, launcher_invocation_ref: str, dispatch_ticket: str,
    ) -> OneShotTaskResidualV1 | None:
        """优先恢复已采用的清理记录，再只读最早的原 owner；数据库终态由控制进程确认。

        参数:
            profile（OneShotProducerProfileV1）表示待检查的任务类型，必须支持原任务残留恢复。
            launcher_invocation_ref（str）表示本次启动器调用引用，用于查询并复核原执行身份。
            dispatch_ticket（str）表示本次恢复的调度票据，绑定宿主观察查询。

        返回:
            OneShotTaskResidualV1 | None: 最早匹配的已核验残留，包含原输入、容器和启动器身份；
            没有记录时返回 None。发现身份冲突时抛出 LocalLauncherFailure，不跳过冲突记录。
        """
        if profile.task_type not in {
            OutboxTaskTypeV1.DELETION, OutboxTaskTypeV1.QDRANT_CONTROL, OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,
            OutboxTaskTypeV1.RELEASE_EVALUATION,
        }:
            raise LocalLauncherFailure("one_shot_residual_profile_invalid")
        self._deployment_paths.require_unchanged()
        try:
            names = sorted(os.listdir(self._task_state_root))
        except FileNotFoundError:
            return None
        for name in names:
            if not name.endswith(".cleanup.json"):
                continue
            receipt = self._read_adopted_cleanup_v1(name.removesuffix(".cleanup.json"))
            if receipt is None or receipt.task_input.task_code != profile.task_type.value:
                continue
            original = receipt.task_input
            query = OneShotHostObservationQueryV1(
                profile=profile, launcher_invocation_ref=str(receipt.producer_record["launcher_invocation_ref"]),
                dispatch_ticket=dispatch_ticket, dispatch_mode=OneShotDispatchModeV1.RECONCILE_ONLY,
                outbox_ref=original.outbox_ref, attempt_count=original.attempt_count,
                bound_container_id=receipt.container_id,
            )
            instance = self._instance_from_record_v1(receipt.producer_record, query, container_id=receipt.container_id)
            self._instances[original.outbox_ref] = instance
            return OneShotTaskResidualV1(original, instance.container_id, instance.launcher_invocation_ref)
        for name in names:
            if not name.endswith(".json") or not _records._is_uuidv7_v1(name.removesuffix(".json")):
                continue
            raw = _task_files._read_root_file_v1(
                self._task_state_root / name, 0o400, 65_536, deployment_paths=self._deployment_paths,
            )
            record = json.loads(raw)
            if not isinstance(record, Mapping) or raw != canonical_json_bytes_v1(record):
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
            identity = _records.require_producer_owner_envelope_v1(record)
            if identity.outbox_ref + ".json" != name:
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
            if identity.task_code != profile.task_type.value:
                continue
            raw_id = _task_files._read_root_file_v1(
                self._task_state_root / (identity.outbox_ref + _PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1),
                0o400, 128, deployment_paths=self._deployment_paths,
            )
            container_id = _records._parse_container_id_sidecar_v1(raw_id)
            query = OneShotHostObservationQueryV1(
                profile=profile, launcher_invocation_ref=launcher_invocation_ref, dispatch_ticket=dispatch_ticket,
                dispatch_mode=OneShotDispatchModeV1.RECONCILE_ONLY, outbox_ref=identity.outbox_ref,
                attempt_count=identity.attempt_count, bound_container_id=None,
            )
            recovered = self._recover_instance_v1(query)
            if recovered is None or recovered.container_id != container_id:
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
            original_query = replace(query, launcher_invocation_ref=recovered.launcher_invocation_ref,
                                     bound_container_id=container_id)
            task_input = self._load_verified_instance_input_v1(original_query, recovered)
            self._require_producer_recovery_owner_v1(recovered, allow_absent=True)
            self._instances[identity.outbox_ref] = recovered
            return OneShotTaskResidualV1(task_input, container_id, recovered.launcher_invocation_ref)
        return None

    def observe_application_interruption(self, query: OneShotHostObservationQueryV1) -> Mapping[str, object] | None:
        """核验原维护终止及应用身份；超期 CREATED 容器只按原 owner 精确收尾。

        参数:
            query（OneShotHostObservationQueryV1）表示当前 ticket 已绑定的原维护任务。

        返回:
            Mapping[str, object] | None: 同一原任务的固定终止记录；原工作器仍运行或尚无失败事实时为空。
        """
        original = self.load_verified_task_input(query)
        binding = GovernedApplicationDeletionBindingV1.from_task_input(original)
        instance = self._instances[query.outbox_ref]
        self._require_application_task_lock_v1(allowed_outbox_ref=query.outbox_ref)
        self._require_producer_recovery_owner_v1(instance, allow_absent=True)
        now = _records._require_utc_v1(self._clock())
        current_boot = _read_boot_id_v1(self._boot_id_file)
        observed_boottime = self._boottime_ns()
        if (current_boot != original.host_boot_id or type(observed_boottime) is not int
                or not original.preclaim_boottime_ns <= observed_boottime <= (1 << 64) - 1
                or now < original.database_claimed_at):
            raise LocalLauncherFailure("application_termination_boot_unverified")
        lifecycle_snapshot = self._inspect_lifecycle_v1(instance.container_id)
        lifecycle, _started, _completed, exit_code = lifecycle_snapshot
        window = ApplicationMaintenanceWindowV1.from_task_input(original)
        deadline_exhausted = now >= window.expires_at or observed_boottime >= window.expires_boottime_ns
        if lifecycle is OneShotContainerLifecycleV1.CREATED and deadline_exhausted:
            # 原启动器在 start 前退出时，只允许原任务对账在截止后接管未运行的容器。
            if (query.dispatch_mode is not OneShotDispatchModeV1.RECONCILE_ONLY
                    or _started is not None or _completed is not None
                    or _producer_result_state_v1(instance.result_directory / "result.json")
                    is not OneShotProducerResultStateV1.ABSENT):
                raise LocalLauncherFailure("application_termination_executor_set_unverified")
            self._require_producer_recovery_owner_v1(instance, allow_absent=False)
            if self._inspect_lifecycle_v1(instance.container_id) != lifecycle_snapshot:
                raise LocalLauncherFailure("application_termination_executor_changed")
            original_set = self._run((
                str(self._docker), "ps", "--all", "--no-trunc",
                "--filter", f"label=outbox_ref={original.outbox_ref}",
                "--filter", f"label=attempt_count={original.attempt_count}", "--format", "{{.ID}}",
            ), 30, False)
            if (original_set.returncode != 0 or original_set.stderr
                    or original_set.stdout.splitlines() != [instance.container_id]):
                raise LocalLauncherFailure("application_termination_executor_set_unverified")
            if not self._docker_executor.remove_unstarted_and_require_absent(instance.container_id):
                raise LocalLauncherFailure("application_termination_executor_set_unverified")
            lifecycle_snapshot = self._inspect_lifecycle_v1(instance.container_id)
            if lifecycle_snapshot != (OneShotContainerLifecycleV1.ABSENT, None, None, None):
                raise LocalLauncherFailure("application_termination_executor_set_unverified")
            completed_at = _records._require_utc_v1(self._clock())
            completed_boottime = self._boottime_ns()
            if (_read_boot_id_v1(self._boot_id_file) != current_boot or completed_at < now
                    or type(completed_boottime) is not int
                    or not observed_boottime <= completed_boottime <= (1 << 64) - 1):
                raise LocalLauncherFailure("application_termination_boot_unverified")
            now, observed_boottime = completed_at, completed_boottime
            lifecycle, _started, _completed, exit_code = lifecycle_snapshot
        if lifecycle not in {OneShotContainerLifecycleV1.EXITED, OneShotContainerLifecycleV1.ABSENT}:
            return None
        if deadline_exhausted:
            reason = "deadline_exhausted"
        elif lifecycle is OneShotContainerLifecycleV1.EXITED and type(exit_code) is int and exit_code != 0:
            reason = "producer_failed"
        else:
            return None
        listed = self._run((
            str(self._docker), "ps", "--all", "--no-trunc", "--filter", f"label=outbox_ref={original.outbox_ref}",
            "--filter", f"label=attempt_count={original.attempt_count}", "--format", "{{.ID}}",
        ), 30, False)
        allowed_ids = [instance.container_id] if lifecycle is OneShotContainerLifecycleV1.EXITED else []
        if listed.returncode != 0 or listed.stderr or listed.stdout.splitlines() != allowed_ids:
            raise LocalLauncherFailure("application_termination_executor_set_unverified")
        context = json.loads(_task_files._read_root_file_v1(
            instance.producer_context_path or instance.input_directory / "producer-context.json",
            0o444, 65_536, deployment_paths=self._deployment_paths,
        ))
        with open_application_runtime_binding_v1(self._deployment_paths) as application:
            expected = require_application_producer_context_v1(
                read_application_context_v1(context), binding=application,
            )
            observed = inspect_bound_application_v1(
                application, deployment_paths=self._deployment_paths, docker=self._docker_executor,
            )
            # 中断仅核原应用运行身份；维护任务不拥有应用启停权限。
            if isinstance(expected, NativeApplicationProcessesV1):
                if not isinstance(observed, NativeApplicationProcessesV1):
                    raise LocalLauncherFailure("application_termination_instance_identity_unverified")
                require_native_identity_v1(expected, observed)
                identities = {
                    "backend_service_unit": expected.backend.service_unit,
                    "gateway_service_unit": expected.gateway.service_unit,
                    "backend_invocation_id": expected.backend.invocation_id,
                    "gateway_invocation_id": expected.gateway.invocation_id,
                }
            elif not isinstance(observed, ApplicationContainersV1) or (
                observed.backend.status not in {"running", "exited"}
                or observed.gateway.status not in {"running", "exited"}
                or replace(
                    observed,
                    backend=replace(observed.backend, status="exited", process_id=0),
                    gateway=replace(observed.gateway, status="exited", process_id=0),
                ) != expected
            ):
                raise LocalLauncherFailure("application_termination_instance_identity_unverified")
            else:
                identities = {"backend_container_id": observed.backend.container_id,
                              "gateway_container_id": observed.gateway.container_id}
            result: dict[str, object] = {
                "terminated_incomplete": True, "reconcile_only": True,
                "termination_kind": reason, "producer_exit_code": exit_code,
                "outbox_ref": original.outbox_ref, "obligation_ref": binding.obligation_ref,
                "task_input_digest": original.input_digest, "host_boot_id": original.host_boot_id,
                "producer_container_id": instance.container_id,
                **identities,
                "backend_state": observed.backend.status, "gateway_state": observed.gateway.status,
                "application_installation_digest": application.installation_digest,
                "observed_at": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "elapsed_boottime_ns": str(observed_boottime - original.preclaim_boottime_ns),
            }
            self._require_producer_recovery_owner_v1(instance, allow_absent=True)
            if self._inspect_lifecycle_v1(instance.container_id) != lifecycle_snapshot:
                raise LocalLauncherFailure("application_termination_executor_changed")
            if inspect_bound_application_v1(
                application, deployment_paths=self._deployment_paths, docker=self._docker_executor,
            ) != observed:
                raise LocalLauncherFailure("application_termination_instance_identity_unverified")
        if _read_boot_id_v1(self._boot_id_file) != current_boot:
            raise LocalLauncherFailure("application_termination_boot_unverified")
        require_application_interruption_v1(result, original)
        return result

    def _governed_deletion_host_lifecycle_v1(
        self, task_input: OneShotTaskInputV1, binding: GovernedContentDeletionBindingV1,
    ) -> Mapping[str, object]:
        """逐项回读 direct 账本及全部状态容器；空间身份只从原密封输入取得。

        数据库治理义务 running 与同空间导入/构建领取互斥，宿主仍独立检查其实际残留。
        全局备份捕获会读取 live CAS，因此其容器尚存时也不能清理输入。
        """
        self._require_space_parent_absence_v1(binding.space_ref)
        return {
            "source_code": "current_host_space_parent_absence",
            "host_boot_id": task_input.host_boot_id,
            "space_ref": binding.space_ref,
            "governance_operation_ref": binding.governance_operation_ref,
            "direct_owners_absent": True,
            "all_parent_containers_absent": True,
            "live_backup_capture_absent": True,
        }

    def _require_space_parent_absence_v1(self, space_ref: str) -> None:
        """复用同一实际 direct 账本、完整容器身份及 live CAS 备份读取边界。"""
        states = self._read_direct_recovery_states_v1()
        try:
            for state in states:
                self._require_other_space_direct_input_v1(state.record.server_labels, space_ref)
        finally:
            with ExitStack() as locks:
                for state in states:
                    if state.recovery_lock is not None:
                        locks.callback(state.recovery_lock.close)
        for candidate in self._list_direct_container_candidates_v1():
            self._require_other_space_direct_input_v1(candidate.server_labels, space_ref)
        backup = self._run(
            (str(self._docker), "ps", "--all", "--no-trunc", "--filter",
             "label=task_code=kb-backup-once", "--format", "{{.ID}}"), 30, False,
        )
        if backup.returncode != 0 or backup.stderr or backup.stdout.strip():
            raise LocalLauncherFailure("governed_deletion_backup_capture_not_absent")
        self._deployment_paths.require_unchanged()

    def _require_other_space_direct_input_v1(self, labels: Mapping[str, str], space_ref: str) -> None:
        """以 root 账本或实际容器中的摘要回核原输入；不能证明别的空间就拒绝删除。"""
        try:
            original, _resolved = self._read_direct_recovery_input_v1(labels)
            if original.authority_binding.space_ref == space_ref:
                raise ValueError("direct space still held")
        except (LocalLauncherFailure, OSError, TypeError, ValueError):
            raise LocalLauncherFailure("governed_deletion_space_parent_not_absent") from None

    def _read_direct_recovery_input_v1(
        self, labels: Mapping[str, str],
    ) -> tuple[ImportBuildWorkerInputV1, _profiles.ResolvedProducerV1]:
        """按同一固定文件名及实际工作器身份回读，与原宿主摘要核对。

        原输入摘要覆盖完整消息；安装新制品不改写旧操作的制品身份，也不重跑旧工作器。
        """
        from knowledge_base.adapters.execution.linux_launcher_proofs import CandidateLockedOneShotProducerRegistryV1

        path = self._task_input_root / labels["operation_ref"] / Path(_DIRECT_INPUT_TARGET).name
        path.lstat()
        profile = CandidateLockedOneShotProducerRegistryV1(deployment_paths=self._deployment_paths).resolve(
            OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER, baseline=self._baseline,
        )
        resolved = self._profile_resolver.resolve(profile)
        payload = _task_files._read_owned_file_v1(
            path, owner_uid=resolved.uid, owner_gid=resolved.gid, mode=0o400, maximum_bytes=1_048_576,
            deployment_paths=self._deployment_paths,
        )
        original = parse_import_build_worker_input_v1(payload)
        if (original.input_digest != labels["input_digest"]
                or original.authority_binding.operation_ref != labels["operation_ref"]
                or original.host_boot_id != labels["host_boot_id"]):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        return original, resolved

    def resolve_operation_authority(
        self, *, operation_ref: str, request_digest: str
    ) -> ManagementAccessContextV1 | None:
        """原调用已认证并绑定操作；仅向固定认证适配器询问当前权限。"""
        from knowledge_base.adapters.governance.operation_authority import resolve_operation_authority_v1

        if self._authority_lookup is not None:
            return self._authority_lookup(operation_ref, request_digest, 5.0)
        return resolve_operation_authority_v1(
            deployment_paths=self._deployment_paths, operation_ref=operation_ref, request_digest=request_digest,
        )

    def launch_direct(self, spec: OneShotDirectHostLaunchSpecV1) -> str:
        """启动直接父工作；只保留宿主监督所需的精确容器与临时文件。

        参数:
            spec（OneShotDirectHostLaunchSpecV1）表示密封父工作输入、固定 profile 和宿主标签组成的启动规格。

        返回:
            str: 已启动且与直接工作恢复 owner 绑定的 64 位小写 Docker 容器 ID。
        """

        self._deployment_paths.require_unchanged()

        task_input = spec.task_input
        operation_ref = task_input.authority_binding.operation_ref
        if (
            task_input.launcher_invocation_ref != self._launcher_invocation_ref
            or task_input.storage_capacity_profile is not self._storage_capacity_profile
            or task_input.task_code is not OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER
            or task_input.candidate_lock_digest != self._baseline.candidate_lock_digest
            or task_input.version_manifest_digest != self._baseline.version_manifest_digest
            or _read_boot_id_v1(self._boot_id_file) != task_input.host_boot_id
            or _records._require_uint64_v1(self._boottime_ns()) >= task_input.operation_deadline_boottime_ns
        ):
            raise LocalLauncherFailure("broker_task_input_identity_mismatch")
        if operation_ref in self._direct_instances:
            raise LocalLauncherFailure("broker_duplicate_active_instance")
        import_package_processing = task_input.operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
        if import_package_processing and self._document_processing_artifacts is None:
            raise LocalLauncherFailure("document_processing_runtime_identity_unavailable")
        if not import_package_processing and self._tokenizer_binding is None:
            raise LocalLauncherFailure("tokenizer_runtime_identity_unavailable")
        resolved = self._profile_resolver.resolve(spec.profile)
        self._preflight_resolved_v1(spec.profile, resolved)
        if task_input.operation_kind.value not in resolved.allowed_action_codes:
            raise LocalLauncherFailure("task_action_unregistered")
        try:
            capacity = self._storage_capacity.observe_capacity()
            if import_package_processing:
                capacity.require_new_import()
            else:
                capacity.require_persistent_write()
        except StorageCapacityUnavailable as error:
            raise LocalLauncherFailure(str(error)) from error
        effective_network_addresses = _network_addresses_for_spec_v1(spec, resolved)
        if isinstance(task_input.authority_binding, ImportPackageIdentityContextBindingV1):
            self._require_import_retry_previous_absent_v1(task_input.authority_binding)
        runtime_directory = self._task_input_root / operation_ref
        try:
            os.lstat(runtime_directory)
        except FileNotFoundError:
            pass
        except OSError:
            raise LocalLauncherFailure("task_mount_capability_unavailable") from None
        else:
            raise LocalLauncherFailure("broker_runtime_path_exists")
        if import_package_processing:
            broker_operation_directory = self._content_task_broker_root / operation_ref
            try:
                os.lstat(broker_operation_directory)
            except FileNotFoundError:
                pass
            except OSError:
                raise LocalLauncherFailure("content_task_broker_operation_identity_invalid") from None
            else:
                # 账本发布前证明 broker operation 名称尚不存在，使账本成为
                # 本次后续 create-new 目录的唯一恢复授权，而非接管旧目录。
                raise LocalLauncherFailure("content_task_broker_operation_identity_invalid")
        runtime_file_names = _direct_runtime_file_names_v1(task_input, resolved)
        planned_runtime_files = tuple(runtime_directory / name for name in runtime_file_names)
        runtime_files: list[Path] = []
        runtime_directory_created = False
        recovery_record_path = self._direct_recovery_record_path_v1(operation_ref)
        recovery_container_id_path = self._direct_recovery_container_id_path_v1(operation_ref)
        self._require_direct_launch_scope_clear_v1(task_input, recovery_record_path, recovery_container_id_path)
        recovery_record_created = False
        recovery_lock: _task_files.OwnedFileDescriptorV1 | None = None
        recovery_record: _records.DirectRecoveryRecordV1 | None = None
        container_id: str | None = None
        create_attempted = False
        content_task_broker: ContentTaskBrokerProcessHandleV1 | None = None
        try:
            owner_pid, owner_starttime_ticks = self._current_process_identity_v1()
            recovery_record = _records.DirectRecoveryRecordV1(
                operation_ref=operation_ref,
                launcher_invocation_ref=self._launcher_invocation_ref,
                host_boot_id=task_input.host_boot_id,
                owner_pid=owner_pid,
                owner_starttime_ticks=owner_starttime_ticks,
                image_reference=resolved.image_reference,
                operation_kind=task_input.operation_kind,
                server_labels=spec.server_labels,
                runtime_file_names=runtime_file_names,
            )
            recovery_lock = _task_files._publish_locked_direct_recovery_record_v1(
                recovery_record_path,
                recovery_record.canonical_bytes,
                deployment_paths=self._deployment_paths,
            )
            recovery_record_created = True
            self._prepare_direct_storage_v1(task_input, resolved)
            if import_package_processing:
                content_task_broker = self._content_task_broker_process_factory.start(task_input)
                if (
                    type(content_task_broker.pid) is not int
                    or content_task_broker.pid <= 1
                    or content_task_broker.operation_directory != self._content_task_broker_root / operation_ref
                ):
                    raise LocalLauncherFailure("content_task_broker_process_identity_invalid")
                content_task_broker.require_task_input(task_input)
                content_task_broker.wait_until_ready()
            try:
                _task_files._mkdir_exact_v1(
                    runtime_directory,
                    0o700,
                    deployment_paths=self._deployment_paths,
                )
            except LocalLauncherFailure as error:
                # helper 只有在创建后的目录无法精确回滚时才返回 cleanup debt；
                # 此时必须保留前置账本，并让统一清理再次处理该精确目录。
                runtime_directory_created = error.failure_code == "broker_runtime_cleanup_failed"
                raise
            else:
                runtime_directory_created = True
            input_path = runtime_directory / Path(_DIRECT_INPUT_TARGET).name
            _task_files._write_create_new_v1(
                input_path,
                task_input.canonical_bytes,
                0o400,
                deployment_paths=self._deployment_paths,
            )
            runtime_files.append(input_path)
            os.chown(input_path, resolved.uid, resolved.gid)
            _require_secret_file_v1(input_path, owner_uid=resolved.uid, owner_gid=resolved.gid)
            baseline_path = runtime_directory / "version-baseline.json"
            _task_files._write_create_new_v1(
                baseline_path,
                self._baseline.runtime_bytes,
                0o444,
                deployment_paths=self._deployment_paths,
            )
            runtime_files.append(baseline_path)
            endpoints = resolve_knowledge_service_endpoints_v1(
                tuple(f"{network}:{address}" for network, address in _all_network_addresses_v1(resolved)),
                expected=self._deployment_paths.service_endpoints,
            )
            endpoints_path = runtime_directory / "knowledge-service-endpoints.json"
            _task_files._write_create_new_v1(
                endpoints_path,
                knowledge_service_endpoints_binding_bytes_v1(
                    endpoints,
                    task_input=task_input,
                    worker_profile_digest=spec.profile.producer_profile_digest,
                ),
                0o400,
                deployment_paths=self._deployment_paths,
            )
            runtime_files.append(endpoints_path)
            os.chown(endpoints_path, resolved.uid, resolved.gid)
            _require_secret_file_v1(endpoints_path, owner_uid=resolved.uid, owner_gid=resolved.gid)
            mounts: list[tuple[Path, str, bool]] = [
                (input_path, _DIRECT_INPUT_TARGET, False),
                (baseline_path, _VERSION_BASELINE_TARGET, False),
                (endpoints_path, _SERVICE_ENDPOINTS_TARGET, False),
            ]
            if import_package_processing and self._document_processing_artifacts is not None:
                runtime_binding = self._document_processing_artifacts.bind(task_input)
                runtime_binding_path = runtime_directory / "document-processing-runtime-binding.json"
                _task_files._write_create_new_v1(
                    runtime_binding_path,
                    runtime_binding.canonical_bytes,
                    0o400,
                    deployment_paths=self._deployment_paths,
                )
                runtime_files.append(runtime_binding_path)
                os.chown(runtime_binding_path, resolved.uid, resolved.gid)
                _require_secret_file_v1(
                    runtime_binding_path,
                    owner_uid=resolved.uid,
                    owner_gid=resolved.gid,
                )
                if not hmac.compare_digest(
                    _task_files._read_owned_file_v1(
                        runtime_binding_path,
                        owner_uid=resolved.uid,
                        owner_gid=resolved.gid,
                        mode=0o400,
                        maximum_bytes=65_536,
                        deployment_paths=self._deployment_paths,
                    ),
                    runtime_binding.canonical_bytes,
                ):
                    raise LocalLauncherFailure("document_processing_runtime_identity_invalid")
                mounts.append(
                    (
                        runtime_binding_path,
                        _DOCUMENT_PROCESSING_RUNTIME_TARGET,
                        False,
                    )
                )
            if not import_package_processing and self._tokenizer_binding is not None:
                tokenizer_path = runtime_directory / TOKENIZER_RUNTIME_BINDING_PATH_V1.name
                tokenizer_bytes = tokenizer_runtime_binding_bytes_v1(
                    self._tokenizer_binding,
                    task_input=task_input,
                    worker_profile_digest=spec.profile.producer_profile_digest,
                )
                _task_files._write_create_new_v1(
                    tokenizer_path,
                    tokenizer_bytes,
                    0o400,
                    deployment_paths=self._deployment_paths,
                )
                runtime_files.append(tokenizer_path)
                os.chown(tokenizer_path, resolved.uid, resolved.gid)
                if not hmac.compare_digest(
                    _task_files._read_owned_file_v1(
                        tokenizer_path,
                        owner_uid=resolved.uid,
                        owner_gid=resolved.gid,
                        mode=0o400,
                        maximum_bytes=65_536,
                        deployment_paths=self._deployment_paths,
                    ),
                    tokenizer_bytes,
                ):
                    raise LocalLauncherFailure("tokenizer_runtime_identity_invalid")
                mounts.append((tokenizer_path, TOKENIZER_RUNTIME_BINDING_PATH_V1.as_posix(), False))
            mounts.extend(self._stage_direct_secrets_v1(task_input, resolved, runtime_directory, runtime_files))
            if tuple(path.name for path in runtime_files) != runtime_file_names:
                raise LocalLauncherFailure("broker_runtime_file_identity_invalid")
            mounts.extend(self._direct_service_mounts_v1(task_input, resolved))
            declared_content_broker_sources = self._content_task_broker_mount_sources_v1(task_input)
            mounted_sources = {source for source, _target, _writable in mounts}
            content_broker_sources = {
                source: source_kind
                for source, source_kind in declared_content_broker_sources.items()
                if source in mounted_sources
            }
            if content_broker_sources:
                verify_content_task_broker_operation_root_v1(
                    self._content_task_broker_root,
                    operation_ref=operation_ref,
                )
            mount_source_snapshots: list[tuple[Path, os.stat_result]] = []
            for source, _target, _writable in mounts:
                content_source_kind = content_broker_sources.get(source)
                if content_source_kind is None:
                    _task_files._verify_root_anchored_mount_source_v1(
                        source,
                        deployment_paths=self._deployment_paths,
                    )
                else:
                    verify_content_task_broker_mount_source_v1(
                        source,
                        source_kind=content_source_kind,
                    )
                mount_source_snapshots.append((source, os.lstat(source)))
            command = self._create_command_v1(spec, resolved, mounts)
            create_attempted = True
            created = self._run(command, 30, True)
            raw_container_id = created.stdout.strip()
            if not is_full_docker_container_id_v1(raw_container_id):
                raise LocalLauncherFailure("broker_container_create_invalid")
            container_id = raw_container_id
            _task_files._publish_create_new_v1(
                recovery_container_id_path,
                (container_id + "\n").encode("ascii"),
                0o400,
                deployment_paths=self._deployment_paths,
            )
            self._require_bound_direct_recovery_container_id_v1(
                recovery_container_id_path, container_id, deployment_paths=self._deployment_paths
            )
            # Docker CLI 只接受宿主路径：create 前后复核同一 inode/元数据，随后
            # inspect 精确 Source/Destination；worker 仍会用 manifest 与稳定 dirfd 二次验真。
            for source, snapshot in mount_source_snapshots:
                content_source_kind = content_broker_sources.get(source)
                if content_source_kind is None:
                    _task_files._verify_root_anchored_mount_source_v1(
                        source,
                        deployment_paths=self._deployment_paths,
                    )
                else:
                    verify_content_task_broker_mount_source_v1(
                        source,
                        source_kind=content_source_kind,
                    )
                if not same_file_snapshot_v1(snapshot, os.lstat(source)):
                    raise LocalLauncherFailure("task_mount_source_changed_during_create")
            self._connect_secondary_networks_v1(
                container_id, _network_plan_for_spec_v1(spec, resolved, addresses=effective_network_addresses),
            )
            self._verify_created_v1(
                container_id,
                spec,
                resolved,
                mounts,
                expected_network_addresses=effective_network_addresses,
            )
            if content_task_broker is not None:
                content_task_broker.acknowledge_parent(
                    container_id=container_id,
                    image_manifest_digest=self._project_image_manifest_digest,
                )
            self._direct_instances[operation_ref] = _DirectEngineInstanceV1(
                task_input=task_input,
                profile=spec.profile,
                container_id=container_id,
                runtime_directory=runtime_directory,
                runtime_files=planned_runtime_files,
                recovery_record_path=recovery_record_path,
                recovery_container_id_path=recovery_container_id_path,
                recovery_lock=recovery_lock,
                content_task_broker=content_task_broker,
            )
            self._start_container_v1(container_id)
            return container_id
        except BaseException as error:
            self._direct_instances.pop(operation_ref, None)
            container_removal_error: BaseException | None = None
            if create_attempted and container_id is None:
                try:
                    container_removed = self._recover_and_remove_direct_create_unknown_v1(
                        spec=spec,
                        resolved=resolved,
                        mounts=mounts,
                        recovery_container_id_path=recovery_container_id_path,
                    )
                except BaseException as removal_error:
                    container_removed = False
                    container_removal_error = removal_error
            elif container_id is None:
                container_removed = True
            else:
                try:
                    self._require_bound_direct_recovery_container_id_v1(
                        recovery_container_id_path, container_id, deployment_paths=self._deployment_paths
                    )
                    container_removed = self._remove_container_and_require_absent_v1(container_id)
                except BaseException as removal_error:
                    container_removed = False
                    container_removal_error = removal_error
            broker_close_error: LocalLauncherFailure | None = None
            try:
                self._close_content_task_broker_v1(content_task_broker, require_clean_exit=False)
            except LocalLauncherFailure as close_error:
                broker_close_error = close_error
            if not container_removed:
                raise LocalLauncherFailure("broker_launch_result_unknown") from (container_removal_error or error)
            if broker_close_error is not None:
                raise broker_close_error from error
            self._cleanup_direct_runtime_v1(
                runtime_directory,
                planned_runtime_files if runtime_directory_created else tuple(runtime_files),
                remove_directory=runtime_directory_created,
                deployment_paths=self._deployment_paths,
            )
            if import_package_processing and recovery_record_created and recovery_record is not None:
                # factory.start 可能已 spawn 后因自身清理债务抛错而尚未把
                # handle 移交给本层；只有再次证明 broker 根 absent/已精确
                # 清理，才可退休唯一 direct 主账本。
                reconcile_content_task_broker_operation_root_v1(
                    self._content_task_broker_root,
                    _records._direct_recovery_import_identity_v1(recovery_record),
                    self._recover_nested_content_task_container_v1,
                    deployment_paths=self._deployment_paths,
                )
            if recovery_record_created:
                self._cleanup_direct_recovery_record_v1(
                    recovery_record_path, recovery_container_id_path, deployment_paths=self._deployment_paths
                )
            if create_attempted and container_id is None:
                raise LocalLauncherFailure("broker_launch_result_unknown") from error
            if not create_attempted and not isinstance(error, LocalLauncherFailure):
                if isinstance(error, OSError):
                    raise LocalLauncherFailure("task_mount_capability_unavailable") from error
                if isinstance(error, TypeError | ValueError):
                    raise LocalLauncherFailure("task_profile_unavailable") from error
            raise
        finally:
            current_instance = self._direct_instances.get(operation_ref)
            if recovery_lock is not None and (
                current_instance is None or current_instance.recovery_lock is not recovery_lock
            ):
                recovery_lock.close()

    def _require_direct_launch_scope_clear_v1(
        self, task_input: ImportBuildWorkerInputV1, owner_path: Path, container_id_path: Path,
    ) -> None:
        """只读本操作的 owner、父子容器和构建尝试挂载。相关状态不明时交由宿主维护。"""
        binding = task_input.authority_binding
        for path in (owner_path, container_id_path):
            try:
                os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError:
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        filters = [
            f"label=operation_ref={binding.operation_ref}",
            f"label=com.lyraflock-kb.operation-ref={binding.operation_ref}",
        ]
        if isinstance(binding, KnowledgeBuildIdentityContextBindingV1):
            filters.append(f"volume={KNOWLEDGE_BUILD_STAGING_ROOT_PATH}/{binding.attempt_ref}")
        for selector in filters:
            self._require_no_matching_containers_v1((selector,), "broker_reconcile_identity_ambiguous")

    def _recover_and_remove_direct_create_unknown_v1(
        self,
        *,
        spec: OneShotDirectHostLaunchSpecV1,
        resolved: _profiles.ResolvedProducerV1,
        mounts: Sequence[tuple[Path, str, bool]],
        recovery_container_id_path: Path,
    ) -> bool:
        """create 响应不可信时只按完整 direct labels 恢复唯一容器并证明删除。"""

        listed = self._run(
            (
                str(self._docker),
                "ps",
                "--all",
                "--no-trunc",
                *(
                    argument
                    for key in sorted(DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1)
                    for argument in ("--filter", f"label={key}={spec.server_labels[key]}")
                ),
                "--format",
                "{{.ID}}",
            ),
            30,
            False,
        )
        ids = listed.stdout.splitlines() if listed.returncode == 0 else []
        if len(ids) != 1 or not is_full_docker_container_id_v1(ids[0]):
            return False
        try:
            # docker create 只会连接首个网络；未获得 ID 时不得继续连接其他网络。
            self._verify_created_v1(
                ids[0],
                spec,
                resolved,
                mounts,
                expected_network_addresses=_network_addresses_for_spec_v1(spec, resolved)[:1],
            )
        except LocalLauncherFailure:
            return False
        _task_files._publish_create_new_v1(
            recovery_container_id_path,
            (ids[0] + "\n").encode("ascii"),
            0o400,
            deployment_paths=self._deployment_paths,
        )
        self._require_bound_direct_recovery_container_id_v1(
            recovery_container_id_path, ids[0], deployment_paths=self._deployment_paths
        )
        return self._remove_container_and_require_absent_v1(ids[0])

    def reconcile_direct_operation(self, operation_ref: str) -> None:
        """接续时只核对此操作留下的账本、密封输入和容器。"""
        if not _records._is_uuidv7_v1(operation_ref):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        self._deployment_paths.require_unchanged()
        if (self._direct_recovery_record_path_v1(operation_ref).exists()
                or self._direct_recovery_container_id_path_v1(operation_ref).exists()):
            self._reconcile_direct_orphans_v1(operation_ref)

    def _reconcile_direct_orphans_v1(self, operation_ref: str | None = None) -> None:
        """只按不可变账本、冻结 direct labels 与完整 ID 回收失去 owner 的容器。"""

        states: tuple[_DirectRecoveryStateV1, ...] = ()
        try:
            # 没有 direct owner 时不应为 regular producer 的启动恢复读取
            # /proc boot_id。只有遇到仍被其他进程持锁的 direct owner，才
            # 需要该事实来排除 PID 复用。
            states = self._read_direct_recovery_states_v1(operation_ref)
            candidates = self._list_direct_container_candidates_v1(operation_ref)
            matched_candidate_ids: set[str] = set()
            for state in states:
                matches = tuple(
                    candidate
                    for candidate in candidates
                    if candidate.image_reference == state.record.image_reference
                    and dict(candidate.server_labels) == dict(state.record.server_labels)
                )
                if len(matches) > 1:
                    raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
                candidate = matches[0] if matches else None
                if candidate is not None:
                    matched_candidate_ids.add(candidate.container_id)
                if state.container_id is not None:
                    if candidate is not None and candidate.container_id != state.container_id:
                        raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
                    if candidate is None and not self._direct_container_is_absent_v1(state.container_id):
                        raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
                if state.owner_live:
                    continue
                if state.recovery_lock is None:
                    raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
                runtime_directory = self._task_input_root / state.record.operation_ref
                # create 前已持久发布输入，原输入仍在时，空 ps 无法证明 create 已终止。
                if (
                    state.container_id is None
                    and candidate is None
                    and _task_files._read_runtime_directory_or_sync_absence_v1(
                        runtime_directory, deployment_paths=self._deployment_paths,
                    ) is not None
                ):
                    raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
                recovered_container_id = state.container_id
                if recovered_container_id is None and candidate is not None:
                    recovered_container_id = candidate.container_id
                    _task_files._publish_create_new_v1(
                        state.container_id_path,
                        (recovered_container_id + "\n").encode("ascii"),
                        0o400,
                        deployment_paths=self._deployment_paths,
                    )
                    self._require_bound_direct_recovery_container_id_v1(
                        state.container_id_path, recovered_container_id, deployment_paths=self._deployment_paths
                    )
                    state.container_id = recovered_container_id
                if recovered_container_id is not None and not self._remove_container_and_require_absent_v1(
                    recovered_container_id
                ):
                    raise LocalLauncherFailure("broker_cleanup_failed")
                published_attempt = self._recover_direct_publication_v1(state.record)
                self._cleanup_direct_runtime_v1(
                    runtime_directory,
                    tuple(runtime_directory / name for name in state.record.runtime_file_names),
                    remove_directory=True,
                    deployment_paths=self._deployment_paths,
                )
                if state.record.operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING:
                    reconcile_content_task_broker_operation_root_v1(
                        self._content_task_broker_root,
                        _records._direct_recovery_import_identity_v1(state.record),
                        self._recover_nested_content_task_container_v1,
                        deployment_paths=self._deployment_paths,
                    )
                self._cleanup_direct_recovery_record_v1(
                    state.record_path, state.container_id_path, deployment_paths=self._deployment_paths
                )
                if published_attempt is not None:
                    self._retire_empty_build_workspace_v1(published_attempt)

            unmatched = tuple(
                candidate for candidate in candidates if candidate.container_id not in matched_candidate_ids
            )
            grouped: dict[tuple[tuple[str, str], ...], list[_DirectContainerCandidateV1]] = {}
            for candidate in unmatched:
                grouped.setdefault(tuple(sorted(candidate.server_labels.items())), []).append(candidate)
            if any(len(group) != 1 for group in grouped.values()) or unmatched:
                # boot 差异不能证明删除所有权；无可信 root 账本的候选一律保留并失败关闭。
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        except LocalLauncherFailure:
            raise
        except (OSError, TypeError, ValueError):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
        finally:
            for state in states:
                if state.recovery_lock is not None:
                    state.recovery_lock.close()

    def _recover_direct_publication_v1(self, record: _records.DirectRecoveryRecordV1) -> str | None:
        """原父进程与容器均已停止后，封存原尝试的既有正文，再允许退休原输入。

        读取原输入及 root 账本中的同一身份，不重跑工作器，也不判断业务成功。
        版本采用仍由控制事务核对成功结果、完整清单及当前授权；失败构建的删除义务覆盖此目录。
        """
        if record.operation_kind is not ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD:
            return None
        from knowledge_base.adapters.filesystem.canonical_evidence import publish_canonical_evidence_v1

        try:
            original, resolved = self._read_direct_recovery_input_v1(record.server_labels)
        except FileNotFoundError:
            return None
        binding = original.authority_binding
        if (not isinstance(binding, KnowledgeBuildIdentityContextBindingV1)
                or original.operation_kind is not record.operation_kind
                or binding.operation_ref != record.operation_ref):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        stage = Path(KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH) / binding.attempt_ref / "canonical"
        published = Path(KNOWLEDGE_CANONICAL_ROOT_PATH) / binding.space_ref / binding.knowledge_version_ref
        if not any(self._deployment_paths.host_path(path).exists() for path in (stage, published)):
            return None

        publish_canonical_evidence_v1(
            binding=binding, worker_owner=(resolved.uid, resolved.gid), deployment_paths=self._deployment_paths,
        )
        return binding.attempt_ref

    def _retire_empty_build_workspace_v1(self, attempt_ref: str) -> None:
        """发布已验证且原 owner 已退休后，移除同一尝试的空工作目录。"""
        if not _records._is_uuidv7_v1(attempt_ref):
            raise LocalLauncherFailure("build_retirement_identity_invalid")
        workspace = Path(KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH) / attempt_ref
        try:
            _task_files._rmdir_deployment_directory_v1(
                self._deployment_paths.host_path(workspace), deployment_paths=self._deployment_paths, durable=True,
            )
        except OSError as error:
            if error.errno not in {errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST}:
                raise

    def _read_direct_recovery_states_v1(self, selected: str | None = None) -> tuple[_DirectRecoveryStateV1, ...]:
        """锁住 cleanup debt 并从同一 FD 读取；活动 owner 只读不接管。"""

        states: list[_DirectRecoveryStateV1] = []
        sidecar_operations: set[str] = set()
        current_boot_id: str | None = None
        try:
            if selected is None:
                paths = sorted(self._task_state_root.iterdir(), key=lambda item: item.name)
            else:
                paths = []
                for name in (self._direct_recovery_record_path_v1(selected),
                             self._direct_recovery_container_id_path_v1(selected)):
                    try:
                        name.lstat()
                    except FileNotFoundError:
                        continue
                    paths.append(name)
            for path in paths:
                if not path.name.startswith(_DIRECT_RECOVERY_RECORD_PREFIX_V1):
                    continue
                if path.name.endswith(_DIRECT_RECOVERY_CONTAINER_ID_SUFFIX_V1):
                    operation_ref = path.name.removeprefix(_DIRECT_RECOVERY_RECORD_PREFIX_V1).removesuffix(
                        _DIRECT_RECOVERY_CONTAINER_ID_SUFFIX_V1
                    )
                    if not _records._is_uuidv7_v1(operation_ref):
                        raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
                    sidecar_operations.add(operation_ref)
                    continue
                if not path.name.endswith(_DIRECT_RECOVERY_RECORD_SUFFIX_V1):
                    raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
                operation_ref = path.name.removeprefix(_DIRECT_RECOVERY_RECORD_PREFIX_V1).removesuffix(
                    _DIRECT_RECOVERY_RECORD_SUFFIX_V1
                )
                record_owner: _task_files.OwnedFileDescriptorV1 | None = None
                recovery_lock: _task_files.OwnedFileDescriptorV1 | None = None
                try:
                    payload, record_owner, lock_acquired = _task_files._open_direct_recovery_record_v1(
                        path, deployment_paths=self._deployment_paths
                    )
                    record = _records._parse_direct_recovery_record_v1(payload)
                    if record.operation_ref != operation_ref:
                        raise ValueError("operation ref")
                    if lock_acquired:
                        recovery_lock = record_owner
                        record_owner = None
                        owner_live = False
                    else:
                        if current_boot_id is None:
                            current_boot_id = _read_boot_id_v1(self._boot_id_file)
                        owner_live = self._direct_recovery_owner_live_v1(
                            record,
                            current_boot_id=current_boot_id,
                        )
                        if not owner_live:
                            raise ValueError("locked owner identity")
                except (OSError, TypeError, ValueError):
                    raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
                finally:
                    if record_owner is not None:
                        record_owner.close()
                try:
                    container_id_path = self._direct_recovery_container_id_path_v1(operation_ref)
                    container_id: str | None = None
                    try:
                        raw_container_id = _task_files._read_root_file_v1(
                            container_id_path, 0o400, 128, deployment_paths=self._deployment_paths
                        )
                    except FileNotFoundError:
                        pass
                    except OSError:
                        raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
                    else:
                        try:
                            decoded = raw_container_id.decode("ascii")
                        except UnicodeDecodeError:
                            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
                        if not decoded.endswith("\n") or decoded.count("\n") != 1:
                            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
                        container_id = decoded.removesuffix("\n")
                        if not is_full_docker_container_id_v1(container_id):
                            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
                    states.append(
                        _DirectRecoveryStateV1(
                            record=record,
                            record_path=path,
                            container_id_path=container_id_path,
                            container_id=container_id,
                            owner_live=owner_live,
                            recovery_lock=recovery_lock,
                        )
                    )
                    recovery_lock = None
                finally:
                    if recovery_lock is not None:
                        recovery_lock.close()
            recorded_operations = {state.record.operation_ref for state in states}
            for operation_ref in sorted(sidecar_operations - recorded_operations):
                # owner-first 退休若在第二次 unlink 前中断，只剩合法 sidecar；
                # 此分支仅回收磁盘尾债，绝不把 sidecar 当 Docker 删除授权。
                sidecar_path = self._direct_recovery_container_id_path_v1(operation_ref)
                try:
                    _records._parse_container_id_sidecar_v1(
                        _task_files._read_root_file_v1(sidecar_path, 0o400, 128,
                            deployment_paths=self._deployment_paths)
                    )
                    _task_files._unlink_deployment_file_v1(
                        sidecar_path, deployment_paths=self._deployment_paths, durable=True,
                    )
                except (OSError, ValueError):
                    raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
            return tuple(states)
        except BaseException:
            for state in states:
                if state.recovery_lock is not None:
                    state.recovery_lock.close()
            raise

    def _list_direct_container_candidates_v1(
        self, operation_ref: str | None = None
    ) -> tuple[_DirectContainerCandidateV1, ...]:
        """只枚举同时具有全部冻结 direct label 字段的完整 Docker ID。"""

        command = [str(self._docker), "ps", "--all", "--no-trunc"]
        if operation_ref is not None:
            command.extend(("--filter", f"label=operation_ref={operation_ref}"))
        for key in sorted(DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1):
            command.extend(("--filter", f"label={key}"))
        command.extend(
            (
                "--filter",
                f"label=task_code={OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER.value}",
                "--format",
                "{{.ID}}",
            )
        )
        listed = self._run(tuple(command), 30, False)
        rows = tuple(row for row in listed.stdout.splitlines() if row)
        if (
            listed.returncode != 0
            or listed.stderr
            or len(rows) != len(set(rows))
            or any(not is_full_docker_container_id_v1(row) for row in rows)
        ):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        candidates = []
        for container_id in sorted(rows):
            candidate = self._read_direct_container_candidate_v1(container_id)
            if candidate is not None:
                candidates.append(candidate)
        return tuple(candidates)

    def _read_direct_container_candidate_v1(self, container_id: str) -> _DirectContainerCandidateV1 | None:
        """复核候选的镜像和标签。并行任务可能已回收容器，此时按完整 ID 重新证明缺席。"""

        inspected = self._run((str(self._docker), "inspect", container_id), 30, False)
        if inspected.returncode != 0:
            if self._direct_container_is_absent_v1(container_id):
                return None
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        try:
            row = json.loads(inspected.stdout)[0]
            config = row["Config"]
            raw_labels = config["Labels"]
            if (
                inspected.stderr
                or row.get("Id") != container_id
                or not isinstance(raw_labels, Mapping)
                or not isinstance(config.get("Image"), str)
            ):
                raise ValueError("identity")
            labels = {key: raw_labels.get(key) for key in DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1}
            normalized = _records._validate_direct_server_labels_v1(labels)
            image_reference = str(config["Image"])
            # 两种摘要标识不同对象；上层恢复按原账本分别核对镜像及完整 labels。
            if _records._SHA256.fullmatch(image_reference.rpartition("@")[2]) is None:
                raise ValueError("image")
            return _DirectContainerCandidateV1(
                container_id=container_id,
                image_reference=image_reference,
                server_labels=normalized,
            )
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None

    def _direct_container_is_absent_v1(self, container_id: str) -> bool:
        """以完整 ID 清单读取区分已不存在与身份漂移。"""

        observed = self._run(
            (
                str(self._docker),
                "ps",
                "--all",
                "--no-trunc",
                "--filter",
                f"id={container_id}",
                "--format",
                "{{.ID}}",
            ),
            30,
            False,
        )
        rows = tuple(row for row in observed.stdout.splitlines() if row)
        if observed.returncode != 0 or observed.stderr or rows not in {(), (container_id,)}:
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        return not rows

    def _current_process_identity_v1(self) -> tuple[int, int]:
        """读取当前 launcher PID/starttime，防止 PID 复用把 orphan 误判为活动任务。"""

        pid = os.getpid()
        try:
            return pid, _read_process_starttime_ticks_v1(self._proc_root, pid)
        except (OSError, ValueError):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None

    def _direct_recovery_owner_live_v1(
        self,
        record: _records.DirectRecoveryRecordV1,
        *,
        current_boot_id: str,
    ) -> bool:
        """仅校验已证明持锁进程声明的 boot/PID/starttime。"""

        if record.host_boot_id != current_boot_id:
            return False
        try:
            observed = _read_process_starttime_ticks_v1(self._proc_root, record.owner_pid)
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
        return observed == record.owner_starttime_ticks

    def require_cas_producer_absent(self, producer: CasProducerIdentityV1) -> bool:
        """只核冻结原生产者停止，claim 过期或数据库失败不能代替此宿主证明。"""
        self._deployment_paths.require_unchanged()
        try:
            self._require_original_operation_absent_v1(producer.operation_ref)
        except LocalLauncherFailure as exc:
            if str(exc) in {"import_retry_previous_runtime_present", "import_retry_previous_container_present"}:
                return False
            raise
        return True

    def require_completed_cas_reclaim_absent(self, inspection: CasReclaimTerminalInspectionV1) -> bool:
        """PG 采用后立即核原 outbox 的全部残留，冷重启不依赖旧 ticket 或年龄。"""
        self._deployment_paths.require_unchanged()
        reference = inspection.outbox_ref
        if reference in self._instances:
            return False
        try:
            self._require_exact_runtime_absence_v1(
                (
                    self._task_state_root / (reference + ".json"),
                    self._task_state_root / (reference + ".cleanup.json"),
                    self._task_state_root / (reference + _PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1),
                    self._producer_create_intent_path_v1(reference),
                    self._task_input_root / reference,
                    self._task_result_root / reference,
                    self._task_secret_root / reference,
                ),
                ((("outbox_ref", reference),),),
            )
            self._deployment_paths.require_unchanged()
        except LocalLauncherFailure as exc:
            if str(exc) in {"import_retry_previous_runtime_present", "import_retry_previous_container_present"}:
                return False
            raise
        return True

    def _require_import_retry_previous_absent_v1(self, binding: ImportPackageIdentityContextBindingV1) -> None:
        """原失败操作缺席后才允许新导入父启动；保持原重试身份规则。"""
        if binding.retry_previous_operation_ref is not None:
            self._require_original_operation_absent_v1(binding.retry_previous_operation_ref)

    def _require_original_operation_absent_v1(self, previous: str) -> None:
        """共用原 operation 的账本、输入、内容 broker 和两种容器 label 精确缺席核心。"""
        paths = (
            self._direct_recovery_record_path_v1(previous),
            self._direct_recovery_container_id_path_v1(previous),
            self._task_input_root / previous,
            self._content_task_broker_root / previous,
        )
        self._require_exact_runtime_absence_v1(
            paths,
            (
                (("task_code", OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER.value), ("operation_ref", previous)),
                (("com.lyraflock-kb.operation-ref", previous),),
            ),
        )

    def _require_exact_runtime_absence_v1(
        self, paths: tuple[Path, ...], label_groups: tuple[tuple[tuple[str, str], ...], ...]
    ) -> None:
        """前后锚定每个父 FD 并查询全部状态容器；不扫描目录，不删除任何残留。"""
        try:
            with ExitStack() as guard:
                parents: list[tuple[Path, int, os.stat_result, str]] = []
                for path in paths:
                    if self._deployment_paths.approved_root is not None:
                        parent, leaf = guard.enter_context(self._deployment_paths.open_host_parent(path))
                    else:
                        _task_files._verify_root_anchored_mount_source_v1(path.parent)
                        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                        guard.callback(os.close, parent)
                        leaf = path.name
                    snapshot = os.fstat(parent)
                    if not os.path.samestat(snapshot, os.stat(path.parent, follow_symlinks=False)):
                        raise LocalLauncherFailure("import_retry_previous_runtime_identity_changed")
                    parents.append((path.parent, parent, snapshot, leaf))
                    try:
                        os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        raise LocalLauncherFailure("import_retry_previous_runtime_present")
                for labels in label_groups:
                    self._require_no_matching_containers_v1(
                        tuple(f"label={label}={reference}" for label, reference in labels),
                        "import_retry_previous_container_present",
                    )
                for path, parent, snapshot, leaf in parents:
                    for observed in (os.fstat(parent), os.stat(path, follow_symlinks=False)):
                        if not os.path.samestat(snapshot, observed) or (
                            snapshot.st_uid,
                            snapshot.st_gid,
                            snapshot.st_mode,
                        ) != (observed.st_uid, observed.st_gid, observed.st_mode):
                            raise LocalLauncherFailure("import_retry_previous_runtime_identity_changed")
                    try:
                        os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    raise LocalLauncherFailure("import_retry_previous_runtime_present")
            self._deployment_paths.require_unchanged()
        except OSError:
            raise LocalLauncherFailure("import_retry_previous_runtime_unverifiable") from None

    def _require_no_matching_containers_v1(self, filters: tuple[str, ...], failure_code: str) -> None:
        """只接受 Docker 对指定资源的全部状态查询成功且无匹配的回执。"""
        observed = self._run(
            (str(self._docker), "ps", "--all", "--no-trunc",
             *(arg for selector in filters for arg in ("--filter", selector)), "--format", "{{.ID}}"),
            30, False,
        )
        if observed.returncode != 0 or observed.stderr or observed.stdout.strip():
            raise LocalLauncherFailure(failure_code)

    def _direct_recovery_record_path_v1(self, operation_ref: str) -> Path:
        if not _records._is_uuidv7_v1(operation_ref):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        return self._task_state_root / (
            _DIRECT_RECOVERY_RECORD_PREFIX_V1 + operation_ref + _DIRECT_RECOVERY_RECORD_SUFFIX_V1
        )

    def _direct_recovery_container_id_path_v1(self, operation_ref: str) -> Path:
        return self._task_state_root / (
            _DIRECT_RECOVERY_RECORD_PREFIX_V1 + operation_ref + _DIRECT_RECOVERY_CONTAINER_ID_SUFFIX_V1
        )

    @staticmethod
    def _require_bound_direct_recovery_container_id_v1(
        path: Path, container_id: str, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
    ) -> None:
        """只有最终 sidecar 已按完整身份回读为同一 ID，才开放 destructive remove。"""

        if not is_full_docker_container_id_v1(container_id):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        if deployment_paths.approved_root is not None:
            try:
                raw = _task_files._read_root_file_v1(path, 0o400, 128, deployment_paths=deployment_paths)
                if not hmac.compare_digest(raw, (container_id + "\n").encode("ascii")):
                    raise OSError("direct recovery container id changed")
                return
            except OSError:
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
        descriptor: int | None = None
        try:
            descriptor = os.open(
                path,
                os.O_RDONLY | _task_files._O_CLOEXEC_V1 | int(getattr(os, "O_NOFOLLOW", 0)),
            )
            before = os.fstat(descriptor)
            expected = (container_id + "\n").encode("ascii")
            _task_files._require_published_file_descriptor_v1(
                before,
                mode=0o400,
                payload_size=len(expected),
            )
            raw = _task_files._read_exact_descriptor_v1(descriptor, before.st_size)
            after = os.fstat(descriptor)
            named = os.lstat(path)
            if (
                not same_file_snapshot_v1(before, after)
                or (named.st_dev, named.st_ino) != (after.st_dev, after.st_ino)
                or not hmac.compare_digest(raw, expected)
            ):
                raise OSError("direct recovery container id changed")
        except OSError:
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
        finally:
            _task_files._close_descriptor_v1(descriptor)

    @staticmethod
    def _cleanup_direct_recovery_record_v1(
        record_path: Path,
        container_id_path: Path,
        *,
        deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    ) -> None:
        """按 owner→sidecar 退休；owner 消失后的 sidecar 只能作为磁盘尾债。"""

        try:
            _task_files._retire_owner_then_sidecar_v1(record_path, container_id_path, deployment_paths=deployment_paths)
        except _task_files.TwoFileOwnerRetirementFailureV1 as error:
            raise _DirectRecoveryRecordCleanupFailureV1(record_retired=error.owner_retired) from error

    def _cleanup_orphan_producer_sidecars_v1(self) -> bool:
        """startup 只删除 owner 已缺失的规范 producer sidecar，不查询或删除 Docker。"""

        tail_cleaned = False
        try:
            for path in sorted(self._task_state_root.iterdir(), key=lambda item: item.name):
                if not path.name.endswith(_PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1):
                    continue
                outbox_ref = path.name.removesuffix(_PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1)
                if not _records._is_uuidv7_v1(outbox_ref):
                    continue
                owner_path = self._task_state_root / f"{outbox_ref}.json"
                try:
                    os.lstat(owner_path)
                except FileNotFoundError:
                    # create intent 表示 daemon 已收到 create 的可能性；owner
                    # 遗失时，full-ID sidecar 仍是唯一可用于恢复的精确事实，
                    # 不能把它误当成普通退休尾债删除。
                    if self._producer_create_intent_exists_v1(outbox_ref):
                        raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
                    _records._parse_container_id_sidecar_v1(
                        _task_files._read_root_file_v1(path, 0o400, 128, deployment_paths=self._deployment_paths)
                    )
                    _task_files._unlink_deployment_file_v1(
                        path, deployment_paths=self._deployment_paths, durable=True,
                    )
                    tail_cleaned = True
                except OSError:
                    raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
        except LocalLauncherFailure:
            raise
        except (OSError, ValueError):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
        return tail_cleaned

    def _reconcile_producer_owners_v1(self) -> None:
        """startup 接管 regular owner；只有 durable intent 才允许查询 Docker。"""

        try:
            entries = tuple(sorted(self._task_state_root.iterdir(), key=lambda item: item.name))
        except OSError:
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
        owner_refs: set[str] = set()
        for path in entries:
            if not path.name.endswith(".json"):
                continue
            outbox_ref = path.name.removesuffix(".json")
            if not _records._is_uuidv7_v1(outbox_ref):
                continue
            try:
                raw = _task_files._read_root_file_v1(path, 0o400, 65_536, deployment_paths=self._deployment_paths)
                parsed = json.loads(raw)
                if not isinstance(parsed, Mapping):
                    raise ValueError("producer owner")
                record = dict(parsed)
                if not hmac.compare_digest(raw, canonical_json_bytes_v1(record)):
                    raise ValueError("producer owner canonical bytes")
                task_identity = _records.require_producer_owner_envelope_v1(record)
                if task_identity.outbox_ref != outbox_ref:
                    raise ValueError("producer owner filename identity")
            except LocalLauncherFailure:
                raise
            except (OSError, TypeError, ValueError):
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
            owner_refs.add(outbox_ref)
            if self._read_adopted_cleanup_v1(outbox_ref) is not None:
                # 已采用清理可能已删除输入；由控制面重新核终态后消费清理记录，不退回执行恢复。
                continue
            if (task_identity.task_code == OutboxTaskTypeV1.DELETION.value and self._is_application_record_v1(record)
                    and not self._try_acquire_application_lock_v1()):
                continue
            intent_exists = self._producer_create_intent_exists_v1(outbox_ref)
            sidecar_path = self._task_state_root / (
                outbox_ref + _PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1
            )
            try:
                raw_container_id = _task_files._read_root_file_v1(sidecar_path, 0o400, 128,
                    deployment_paths=self._deployment_paths)
            except FileNotFoundError:
                raw_container_id = None
            except OSError:
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
            if raw_container_id is None and not intent_exists:
                # create 尚未获得授权；只按 owner 自包含闭集删除可能部分创建的
                # runtime，整个分支不得调用任何 Docker API。
                self._cleanup_producer_runtime_from_record_v1(record, keep_result=False)
                self._cleanup_producer_recovery_owner_v1(outbox_ref)
                continue
            if raw_container_id is None:
                try:
                    candidates = self._docker_executor.find_owned_container_ids(
                        image_reference=_records._record_text_v1(record, "image_reference"),
                        labels=_records._producer_labels_from_recovery_record_v1(record),
                    )
                except DockerExecutorFailure as error:
                    raise _local_docker_failure_v1(error) from None
                if len(candidates) != 1:
                    raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
                container_id = candidates[0]
                self._publish_producer_container_id_v1(outbox_ref, container_id)
                allow_absent = False
            else:
                try:
                    container_id = _records._parse_container_id_sidecar_v1(raw_container_id)
                except ValueError:
                    raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
                allow_absent = True
            self._verify_recovered_labels_v1(
                container_id,
                {**record, "producer_container_id": container_id},
                image_reference=_records._record_text_v1(record, "image_reference"),
                allow_absent=allow_absent,
            )
        for path in entries:
            if not path.name.endswith(_PRODUCER_CREATE_INTENT_SUFFIX_V1):
                continue
            outbox_ref = path.name.removesuffix(_PRODUCER_CREATE_INTENT_SUFFIX_V1)
            if not _records._is_uuidv7_v1(outbox_ref):
                continue
            if outbox_ref not in owner_refs:
                # intent 证明 create 可能已发生；没有 owner 时不能猜测容器或
                # runtime 身份，也不能把它当作普通尾债静默移除。
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")

    def _cleanup_producer_runtime_from_record_v1(
        self,
        record: Mapping[str, object],
        *,
        keep_result: bool,
    ) -> None:
        """只按 producer owner 的固定闭集幂等回收部分创建的 runtime。"""

        task_identity = _records.require_producer_owner_envelope_v1(record)
        producer_uid = _records._strict_int_v1(
            record.get("producer_uid"),
            "producer_uid",
            allow_zero=task_identity.task_code == OutboxTaskTypeV1.DELETION.value,
        )
        producer_gid = _records._strict_int_v1(
            record.get("producer_gid"),
            "producer_gid",
            allow_zero=task_identity.task_code == OutboxTaskTypeV1.DELETION.value,
        )
        request_path = (
            self._task_input_root.parent
            / _request_directory_name_v1(task_identity.task_code)
            / task_identity.outbox_ref
            / "request.json"
            if record.get("has_request_file") is True
            else None
        )
        produced_secret_directory = (
            self._task_secret_root / task_identity.operation_ref
            if record.get("has_produced_secret_directory") is True
            else None
        )
        _remove_task_runtime_files_v1(
            self._task_input_root / task_identity.outbox_ref / "input.json",
            self._task_input_root / task_identity.outbox_ref / "producer-context.json",
            self._task_input_root / task_identity.outbox_ref,
            request_path,
            self._task_result_root / task_identity.outbox_ref,
            task_input=_read_retiring_task_input_v1(
                self._task_input_root / task_identity.outbox_ref / "input.json", task_identity,
                deployment_paths=self._deployment_paths,
            ),
            secret_directory=self._task_secret_root / task_identity.outbox_ref,
            secret_ids=_records._recovery_identifier_tuple_v1(record, "secret_ids"),
            secret_owner_uid=producer_uid,
            secret_owner_gid=producer_gid,
            produced_secret_directory=produced_secret_directory,
            produced_secret_ids=_records._recovery_identifier_tuple_v1(record, "produced_secret_ids"),
            keep_result=keep_result,
            deployment_paths=self._deployment_paths,
        )

    def _stage_direct_secrets_v1(
        self,
        task_input: ImportBuildWorkerInputV1,
        resolved: _profiles.ResolvedProducerV1,
        runtime_directory: Path,
        runtime_files: list[Path],
    ) -> tuple[tuple[Path, str, bool], ...]:
        """把两类登记 Secret 稳定复制到本次父工作私有目录。"""

        values = _direct_placeholder_values_v1(task_input)
        mounts: list[tuple[Path, str, bool]] = []
        for profile in resolved.consumed_secret_profiles:
            if (
                profile.secret_id == _profiles._QDRANT_WRITER_SECRET_ID
                and task_input.operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
            ):
                continue
            source = self._deployment_paths.host_path(Path(_resolve_mount_path_v1(profile.host_path, values)))
            if profile.storage_class == "host_static":
                owner_uid = owner_gid = 0
            elif profile.storage_class == "operation_scoped_tmpfs":
                owner_uid, owner_gid = resolved.uid, resolved.gid
            else:
                raise LocalLauncherFailure("task_secret_capability_unavailable")
            raw = bytearray(
                _task_files._read_owned_file_v1(
                    source,
                    owner_uid=owner_uid,
                    owner_gid=owner_gid,
                    mode=0o400,
                    maximum_bytes=65_536,
                    deployment_paths=self._deployment_paths,
                )
            )
            target = runtime_directory / f"secret-{profile.secret_id}"
            try:
                _task_files._write_create_new_v1(
                    target,
                    bytes(raw),
                    0o400,
                    deployment_paths=self._deployment_paths,
                )
                runtime_files.append(target)
                os.chown(target, resolved.uid, resolved.gid)
                _require_secret_file_v1(target, owner_uid=resolved.uid, owner_gid=resolved.gid)
            finally:
                raw[:] = b"\x00" * len(raw)
            mounts.append((target, profile.container_path, False))
        return tuple(mounts)

    def _prepare_direct_storage_v1(
        self, task_input: ImportBuildWorkerInputV1, resolved: _profiles.ResolvedProducerV1,
    ) -> None:
        """在容器启动前创建本空间存储与本次构建目录，不要求操作者手工初始化空间文件夹。"""
        authority = task_input.authority_binding
        space_cas = Path(KNOWLEDGE_CAS_ROOT_PATH) / canonical_space_cas_leaf_v1(authority.space_ref)
        selected = [space_cas]
        if isinstance(authority, KnowledgeBuildIdentityContextBindingV1):
            selected.append(Path(KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH) / authority.attempt_ref)
        for logical in selected:
            path = self._deployment_paths.host_path(logical)
            _task_files._verify_root_anchored_mount_source_v1(path.parent, deployment_paths=self._deployment_paths)
            _task_files._require_root_directory_v1(path.parent, mode=0o700)
            try:
                _task_files._mkdir_exact_v1(path, 0o700, deployment_paths=self._deployment_paths)
            except LocalLauncherFailure as error:
                # 空间 CAS 以内容摘要并发发布。一次构建尝试独占暂存目录，未知旧目录留给退役流程。
                if logical != space_cas or error.failure_code != "broker_runtime_path_exists":
                    raise
            else:
                os.chown(path, resolved.uid, resolved.gid)
            _require_directory_v1(path, owner_uid=resolved.uid, owner_gid=resolved.gid, mode=0o700)

    def _direct_service_mounts_v1(
        self,
        task_input: ImportBuildWorkerInputV1,
        resolved: _profiles.ResolvedProducerV1,
    ) -> tuple[tuple[Path, str, bool], ...]:
        """从已解析闭集只选择当前操作需要的精确 service mount。"""

        if resolved.direct_mounts != _profiles._DIRECT_MOUNT_CONTRACTS_V1:
            raise LocalLauncherFailure("task_mount_capability_invalid")
        import_package_ref: str | None = None
        import_package_processing = task_input.operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
        if import_package_processing:
            binding = task_input.authority_binding
            if not isinstance(binding, ImportPackageIdentityContextBindingV1):
                raise LocalLauncherFailure("task_mount_capability_unavailable")
            try:
                import_package_ref = self._import_package_ref_resolver(
                    binding.space_ref,
                    binding.manifest_digest,
                )
            except LocalLauncherFailure:
                raise
            except (OSError, RuntimeError, TypeError, ValueError):
                raise LocalLauncherFailure("import_package_mount_unavailable") from None
            if not _records._is_uuidv7_v1(import_package_ref):
                raise LocalLauncherFailure("import_package_mount_unavailable")
        values = _direct_placeholder_values_v1(task_input, import_package_ref=import_package_ref)
        content_broker_sources = self._content_task_broker_mount_sources_v1(task_input)
        mounts: list[tuple[Path, str, bool]] = []
        selected_codes: list[str] = []
        for declared in resolved.direct_mounts:
            if declared.host_source_root_ref is not None:
                if not import_package_processing:
                    continue
                relative_path = declared.host_source_relative_path
                if not isinstance(relative_path, str):
                    raise LocalLauncherFailure("task_mount_capability_invalid")
                source = self._content_task_broker_root / task_input.authority_binding.operation_ref / relative_path
                if content_broker_sources.get(source) != declared.mount_code:
                    raise LocalLauncherFailure("task_mount_capability_invalid")
                target = declared.container_target
            else:
                source_template = declared.host_source
                if not isinstance(source_template, str):
                    raise LocalLauncherFailure("task_mount_capability_invalid")
                if declared.mount_code == "build_attempt_staging" and import_package_processing:
                    continue
                if declared.mount_code == "import_package_inbox" and not import_package_processing:
                    continue
                placeholders = set(_profiles._PLACEHOLDER.findall(source_template + declared.container_target))
                if not placeholders or not placeholders.issubset(values):
                    raise LocalLauncherFailure("task_mount_capability_unavailable")
                source = self._deployment_paths.host_path(Path(_resolve_mount_path_v1(source_template, values)))
                target = _resolve_mount_path_v1(declared.container_target, values)
            mounts.append((source, target, not declared.read_only))
            selected_codes.append(declared.mount_code)
        expected_codes = (
            [
                "content_task_broker_socket",
                "document_parser_socket_root",
                "import_operation_identity",
                "import_package_inbox",
                "space_cas",
            ]
            if import_package_processing
            else ["build_attempt_staging", "space_cas"]
        )
        if selected_codes != expected_codes or len(mounts) != len(expected_codes):
            raise LocalLauncherFailure("task_mount_capability_invalid")
        if not import_package_processing:
            model_mount = resolved.tokenizer_model_mount
            if (
                model_mount is None
                or self._tokenizer_binding is None
                or model_mount.container_target != self._tokenizer_binding.container_root
                or not isinstance(model_mount.host_source, str)
            ):
                raise LocalLauncherFailure("tokenizer_model_mount_unavailable")
            mounts.append(
                (
                    self._deployment_paths.host_path(Path(model_mount.host_source)),
                    model_mount.container_target,
                    False,
                )
            )
            # 只有构建索引的进程需要读取选定的向量身份，解包进程不需要。
            if deployment_record_v1(self._deployment_paths) is not None:
                for logical in (KNOWLEDGE_CANDIDATE_LOCK_PATH, KNOWLEDGE_EMBEDDING_INSTANCE_PATH):
                    mounts.append((self._deployment_paths.host_path(Path(logical)), str(logical), False))
        return tuple(mounts)

    def _content_task_broker_mount_sources_v1(
        self,
        task_input: ImportBuildWorkerInputV1,
    ) -> Mapping[Path, str]:
        """按受管运行根和当前 operation 形成三项不可扩展的宿主 source。"""

        if task_input.operation_kind is not ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING:
            return MappingProxyType({})
        operation_directory = self._content_task_broker_root / task_input.authority_binding.operation_ref
        return MappingProxyType(
            {
                operation_directory / "broker.sock": "content_task_broker_socket",
                operation_directory / "document-parser": "document_parser_socket_root",
                operation_directory / "operation-identity.json": "import_operation_identity",
            }
        )

    @staticmethod
    def _close_content_task_broker_v1(
        handle: ContentTaskBrokerProcessHandleV1 | None,
        *,
        require_clean_exit: bool,
    ) -> None:
        """关闭唯一 FD4、回收 PID 并证明操作目录已清；失败路径不要求退出码为零。"""

        if handle is None:
            return
        try:
            exit_code = handle.close_and_reap()
        except BaseException as error:
            raise LocalLauncherFailure("content_task_broker_cleanup_failed") from error
        if type(exit_code) is not int or require_clean_exit and exit_code != 0:
            raise LocalLauncherFailure("content_task_broker_process_failed")

    @staticmethod
    def _cleanup_direct_runtime_v1(
        directory: Path,
        files: tuple[Path, ...],
        *,
        remove_directory: bool,
        deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    ) -> None:
        """精确清理并同步本次 direct 运行输入；整目录只同步父层一次，失败不授权账本退休。"""

        if remove_directory:
            try:
                if _task_files._read_runtime_directory_or_sync_absence_v1(
                    directory, deployment_paths=deployment_paths,
                ) is None:
                    return
            except OSError as error:
                raise LocalLauncherFailure("broker_runtime_cleanup_failed") from error
        first_error: OSError | None = None
        for path in reversed(files):
            try:
                _task_files._unlink_deployment_file_v1(
                    path, missing_ok=True, deployment_paths=deployment_paths, durable=not remove_directory,
                )
            except FileNotFoundError:
                continue
            except OSError as error:
                if first_error is None:
                    first_error = error
        if remove_directory:
            try:
                _task_files._rmdir_deployment_directory_v1(
                    directory, deployment_paths=deployment_paths, durable=True,
                )
            except FileNotFoundError:
                pass
            except OSError as error:
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise LocalLauncherFailure("broker_runtime_cleanup_failed") from first_error

    def observe(self, query: OneShotHostObservationQueryV1) -> OneShotHostObservationResultV1:
        """按原身份读取容器与结果；空评测受控收尾，已退出运行沿原结束事实恢复缺失回执。

        参数:
            query（OneShotHostObservationQueryV1）表示任务引用、尝试号、profile 和已知容器身份组成的查询。

        返回:
            OneShotHostObservationResultV1: 与恢复账本和真实 Docker 状态一致的单次运行观察。
        """

        self._deployment_paths.require_unchanged()

        instance = self._instances.get(query.outbox_ref)
        if instance is None:
            instance = self._recover_instance_v1(query)
        if instance is None:
            raise LocalLauncherFailure("broker_reconcile_identity_missing")
        if (
            instance.profile.task_type is not query.profile.task_type
            or instance.task_identity.attempt_count != query.attempt_count
            or query.bound_container_id not in {None, instance.container_id}
        ):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        evaluation_failed = (instance.evaluation is not None and instance.evaluation.finished.is_set()
                             and instance.evaluation.failure_code is not None)
        application_input = self._application_instance_input_v1(instance)
        deadline_state = self._instance_deadline_state_v1(instance)
        if application_input is not None and deadline_state is OneShotDeadlineStateV1.BEFORE_DEADLINE:
            lifecycle, started_at, completed_at, exit_code = self._inspect_lifecycle_v1(
                instance.container_id, execution_docker=self._application_execution_docker_v1(application_input),
            )
        else:
            # 到期后的读取只供终止对账；原任务不会取得新的执行预算。
            lifecycle, started_at, completed_at, exit_code = self._inspect_lifecycle_v1(instance.container_id)
        if (application_input is None and query.dispatch_mode is OneShotDispatchModeV1.LAUNCH_ONCE
                and instance.profile.task_type in {OutboxTaskTypeV1.DELETION, OutboxTaskTypeV1.QDRANT_CONTROL}
                and lifecycle is OneShotContainerLifecycleV1.RUNNING
                and deadline_state is OneShotDeadlineStateV1.BEFORE_DEADLINE
                and instance.task_identity.profile_deadline_boottime_ns - self._boottime_ns() >= 1_000_000_000):
            # 短控制任务常在两次 broker 观察之间退出。等待同一 CID 的退出事件，最终仍采信独立生命周期读数。
            try:
                self._docker_executor.wait_for_exit(instance.container_id, timeout_seconds=1)
            except DockerExecutorFailure as error:
                if error.failure_code not in {"runtime_unavailable", "command_deadline_exhausted"}:
                    raise
            lifecycle, started_at, completed_at, exit_code = self._inspect_lifecycle_v1(instance.container_id)
            deadline_state = self._instance_deadline_state_v1(instance)
        if (instance.profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION
                and lifecycle is OneShotContainerLifecycleV1.CREATED
                and _producer_result_state_v1(instance.result_directory / "result.json")
                is OneShotProducerResultStateV1.ABSENT
                and (evaluation_failed or instance.evaluation is None)):
            self._finish_unstarted_evaluation_v1(instance, query)
        elif (instance.profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION
              and lifecycle is OneShotContainerLifecycleV1.EXITED
              and _producer_result_state_v1(instance.result_directory / "result.json")
              is OneShotProducerResultStateV1.ABSENT
              and (evaluation_failed or instance.evaluation is None)):
            self._recover_exited_evaluation_v1(instance, query)
        elif (evaluation_failed and _producer_result_state_v1(instance.result_directory / "result.json")
              is not OneShotProducerResultStateV1.PRESENT):
            # 已开始执行但收尾未知时立即交还原任务对账，不继续报告正常等待。
            assert instance.evaluation is not None and instance.evaluation.failure_code is not None
            raise LocalLauncherFailure(instance.evaluation.failure_code)
        if lifecycle is OneShotContainerLifecycleV1.EXITED and exit_code == 0:
            self._finalize_qdrant_secret_transition_v1(instance)
        deadline_state = self._instance_deadline_state_v1(instance)
        producer_result_state = _producer_result_state_v1(instance.result_directory / "result.json")
        observation = OneShotRuntimeObservationV1(
            dispatch_ref=one_shot_dispatch_ref_v1(
                instance.task_identity.outbox_ref,
                instance.task_identity.attempt_count,
                instance.profile.producer_profile_digest,
            ),
            task_code=instance.profile.task_type.value,
            outbox_ref=instance.task_identity.outbox_ref,
            attempt_count=instance.task_identity.attempt_count,
            container_id=(
                instance.container_id
                if lifecycle
                in {
                    OneShotContainerLifecycleV1.CREATED,
                    OneShotContainerLifecycleV1.RUNNING,
                    OneShotContainerLifecycleV1.EXITED,
                    OneShotContainerLifecycleV1.ABSENT,
                }
                else None
            ),
            producer_artifact_digest=instance.profile.producer_artifact_digest,
            producer_profile_digest=instance.profile.producer_profile_digest,
            candidate_lock_digest=instance.task_identity.candidate_lock_digest,
            version_manifest_digest=instance.task_identity.version_manifest_digest,
            input_digest=instance.task_identity.input_digest,
            container_lifecycle_state=lifecycle,
            database_claimed_at=instance.task_identity.database_claimed_at,
            host_boot_id=instance.task_identity.host_boot_id,
            preclaim_boottime_ns=instance.task_identity.preclaim_boottime_ns,
            started_boottime_ns=instance.started_boottime_ns,
            profile_deadline_boottime_ns=instance.task_identity.profile_deadline_boottime_ns,
            deadline_state=deadline_state,
            started_at=started_at or instance.started_at,
            completed_at=completed_at,
            exit_code=exit_code,
            producer_result_state=producer_result_state,
            observed_at=_records._require_utc_v1(self._clock()),
        )
        return OneShotHostObservationResultV1(
            observation=observation,
            recovered_launcher_invocation_ref=instance.launcher_invocation_ref,
        )

    def load_verified_task_input(self, query: OneShotHostObservationQueryV1) -> OneShotTaskInputV1:
        """从稳定 input 与已验证恢复记录重读原领取输入，禁止依赖进程内缓存。

        参数:
            query（OneShotHostObservationQueryV1）表示定位唯一 producer 实例及预期 profile 的观察查询。

        返回:
            OneShotTaskInputV1: 与恢复记录、producer context、尝试号和容器身份重新绑定的原任务输入。
        """

        self._deployment_paths.require_unchanged()

        instance = self._instances.get(query.outbox_ref) or self._recover_instance_v1(query)
        if instance is None:
            raise LocalLauncherFailure("broker_reconcile_identity_missing")
        self._instances.setdefault(query.outbox_ref, instance)
        return self._load_verified_instance_input_v1(query, instance)

    def _load_verified_instance_input_v1(
        self, query: OneShotHostObservationQueryV1, instance: _EngineInstanceV1,
    ) -> OneShotTaskInputV1:
        """重用完整密封输入、context 和结果挂载核验；恢复时不先缓存尚未验证的实例。"""
        try:
            task_input = _read_stored_task_input_v1(instance.input_path, deployment_paths=self._deployment_paths)
            resolved = self._resolve_task_profile_v1(query.profile, task_input)
            observed_context = json.loads(
                _task_files._read_root_file_v1(
                    instance.producer_context_path or instance.input_directory / "producer-context.json",
                    0o444,
                    65_536,
                    deployment_paths=self._deployment_paths,
                )
            )
            if resolved.deletion_leaf == "local":
                binding = local_deletion_binding_v1(task_input)
                lifecycle = self._local_deletion_host_lifecycle_v1(task_input, binding)
                target = observed_context.get("deletion_target")
                if binding.target_kind == "cache":
                    if target is not None:
                        raise ValueError("cache target path forbidden")
                else:
                    LocalDeletionTargetSnapshotV1.from_object(target)
                extra_context = {"deletion_target": target, "deletion_host_lifecycle": lifecycle}
            elif resolved.deletion_leaf == "postgres":
                extra_context = {
                    "postgres_endpoints": _profiles._postgres_deletion_endpoints_v1(resolved).to_json_object()
                }
            elif resolved.deletion_leaf == "application":
                with open_application_runtime_binding_v1(self._deployment_paths) as application:
                    extra_context = dict(read_application_context_v1(observed_context))
                    require_application_producer_context_v1(extra_context, binding=application)
            elif resolved.sftp_binding is not None:
                extra_context = _access_change_context_v1(task_input, resolved)
            elif query.profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION:
                extra_context = {}
            else:
                extra_context = {"qdrant_upstream": _qdrant_upstream_binding_v1(resolved)}
            expected_context = canonical_json_bytes_v1(
                {
                    "schema_version": 1,
                    "producer_artifact_digest": query.profile.producer_artifact_digest,
                    "producer_profile_digest": query.profile.producer_profile_digest,
                    "task_result_profile_id": query.profile.task_result_profile_id,
                    **extra_context,
                }
            )
            if not hmac.compare_digest(
                _task_files._read_root_file_v1(
                    instance.producer_context_path or instance.input_directory / "producer-context.json",
                    0o444,
                    65_536,
                    deployment_paths=self._deployment_paths,
                ),
                expected_context,
            ):
                raise ValueError("producer context")
        except (OSError, ValueError):
            raise LocalLauncherFailure("broker_task_input_identity_mismatch") from None
        if (
            _records.EngineTaskIdentityV1.from_task_input(task_input) != instance.task_identity
            or instance.profile.task_type is not query.profile.task_type
            or not hmac.compare_digest(
                instance.profile.producer_profile_digest,
                query.profile.producer_profile_digest,
            )
            or not hmac.compare_digest(
                instance.profile.producer_artifact_digest,
                query.profile.producer_artifact_digest,
            )
            or query.attempt_count != task_input.attempt_count
            or query.bound_container_id not in {None, instance.container_id}
            or query.launcher_invocation_ref != instance.launcher_invocation_ref
        ):
            raise LocalLauncherFailure("broker_task_input_identity_mismatch")
        if _producer_result_state_v1(instance.result_directory / "result.json") is OneShotProducerResultStateV1.PRESENT:
            _require_result_directory_v1(
                instance.result_directory,
                owner_pairs=frozenset({(0, 0), (resolved.uid, resolved.gid)}), result_name="result.json",
                deployment_paths=self._deployment_paths,
            )
        return task_input

    def _authoritative_observer_paths_v1(
        self,
        observer_ref: str,
    ) -> tuple[Path, Path, Path]:
        """只由固定前缀与受限 observer_ref 派生三项状态文件。"""

        if _records._AUTHORITATIVE_OBSERVER_REF_V1.fullmatch(observer_ref) is None:
            raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")
        base = _AUTHORITATIVE_OBSERVER_OWNER_PREFIX_V1 + observer_ref
        return (
            self._task_state_root / (base + _AUTHORITATIVE_OBSERVER_OWNER_SUFFIX_V1),
            self._task_state_root / (base + _AUTHORITATIVE_OBSERVER_CONTAINER_ID_SUFFIX_V1),
            self._task_state_root / (base + _AUTHORITATIVE_OBSERVER_CREATE_INTENT_SUFFIX_V1),
        )

    def _authoritative_observer_docker_spec_v1(
        self,
        *,
        task_input: OneShotTaskInputV1,
        profile: OneShotProducerProfileV1,
        launcher_invocation_ref: str,
        observer_ref: str,
        resolved: _profiles.ResolvedProducerV1,
        mounts: Sequence[tuple[Path, str, bool]],
    ) -> DockerContainerSpecV1:
        """沿用已核验的能力配置构造 observer；目标只读挂载，初始网络为 none。"""

        producer_labels = dict(
            one_shot_server_labels_v1(
                task_input,
                profile=profile,
                launcher_invocation_ref=launcher_invocation_ref,
            )
        )
        labels = {**producer_labels, _records._AUTHORITATIVE_OBSERVER_LABEL_KEY_V1: observer_ref}
        try:
            return DockerContainerSpecV1(
                image_reference=resolved.image_reference,
                entrypoint=resolved.entrypoint,
                uid=resolved.uid,
                gid=resolved.gid,
                cpu_limit=resolved.cpu_limit,
                memory_limit=resolved.memory_limit,
                pids_limit=resolved.pids_limit,
                tmpfs_mounts=resolved.tmpfs_mounts,
                labels=labels,
                managed_label_fields=frozenset(labels),
                mounts=tuple(
                    DockerBindMountV1(source=source, target=target, writable=writable)
                    for source, target, writable in mounts
                ),
                environment=(("NVIDIA_VISIBLE_DEVICES", "void"), *resolved.environment),
                single_environment_keys=frozenset({"NVIDIA_VISIBLE_DEVICES"}),
                forbidden_environment_keys=(_profiles._RESERVED_GPU_ENVIRONMENT_KEYS - {"NVIDIA_VISIBLE_DEVICES"}),
                network_plan=DockerNetworkPlanV1(mode=DockerNetworkModeV1.NONE),
                added_capabilities=resolved.added_capabilities,
                exclusive_label_namespaces=LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1,
                inherited_image_label_fields=LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1,
            )
        except (TypeError, ValueError):
            raise LocalLauncherFailure("broker_container_profile_mismatch") from None

    def _publish_authoritative_observer_container_id_v1(
        self,
        owner: _records.AuthoritativeObserverOwnerV1 | _records.TaskDiagnosticOwnerV1,
        container_id: str,
    ) -> None:
        """在 observer 任一网络副作用或 rm 前原子绑定完整 ID。"""

        _owner_path, sidecar_path, _intent_path = self._authoritative_observer_paths_v1(
            owner.observer_ref
        )
        _task_files._publish_create_new_v1(
            sidecar_path,
            (container_id + "\n").encode("ascii"),
            0o400,
            deployment_paths=self._deployment_paths,
        )
        self._require_bound_direct_recovery_container_id_v1(
            sidecar_path, container_id, deployment_paths=self._deployment_paths
        )

    def _connect_authoritative_observer_networks_v1(
        self,
        owner: _records.AuthoritativeObserverOwnerV1 | _records.TaskDiagnosticOwnerV1,
        container_id: str,
    ) -> None:
        """producer 已完全断网后，把全部冻结地址逐项连接给 network=none observer。"""

        for network_name, address in owner.network_addresses:
            self._run(
                (
                    str(self._docker),
                    "network",
                    "connect",
                    "--ip",
                    address,
                    network_name,
                    container_id,
                ),
                30,
                True,
            )

    def _verify_authoritative_observer_container_v1(
        self,
        owner: _records.AuthoritativeObserverOwnerV1 | _records.TaskDiagnosticOwnerV1,
        container_id: str,
        *,
        allow_absent: bool,
        execution_docker: PosixBoundedDockerExecutorV1 | None = None,
    ) -> bool:
        """反向核对 observer full ID/image/专属 labels；可选接受独立 absent 证明。"""

        docker = self._docker_executor if execution_docker is None else execution_docker
        try:
            docker.verify_owned_container_identity(
                container_id,
                image_reference=owner.observer_image_reference,
                labels=owner.observer_labels,
                exclusive_label_namespaces=LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1,
                inherited_image_label_fields=LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1,
            )
            return True
        except DockerExecutorFailure as error:
            if (
                allow_absent
                and error.failure_code == "container_owner_lookup_unavailable"
                and docker.is_container_absent(container_id)
            ):
                return False
            raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed") from error

    def _observer_create_intent_exists_v1(
        self,
        owner: _records.AuthoritativeObserverOwnerV1 | _records.TaskDiagnosticOwnerV1,
        intent_path: Path,
    ) -> bool:
        """区分尚未调用 create 的 planned owner 与 create 结果未知状态。"""

        expected = canonical_json_bytes_v1(
            {"schema_version": 1, "observer_ref": owner.observer_ref, "phase": "create_intent"}
        )
        try:
            actual = _task_files._read_root_file_v1(intent_path, 0o400, 512, deployment_paths=self._deployment_paths)
        except FileNotFoundError:
            return False
        except OSError:
            raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed") from None
        if not hmac.compare_digest(actual, expected):
            raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed")
        return True

    def _cleanup_authoritative_observer_runtime_v1(
        self,
        owner: _records.AuthoritativeObserverOwnerV1 | _records.TaskDiagnosticOwnerV1,
    ) -> None:
        """幂等删除 observer 固定叶并要求请求/结果目录精确为空。"""

        stem = f".qdrant-observe-{owner.outbox_ref}-{owner.observer_ref}"
        request_directory = self._task_input_root / stem
        result_directory = self._task_result_root / stem
        diagnostic = isinstance(owner, _records.TaskDiagnosticOwnerV1)
        original = None if isinstance(owner, _records.TaskDiagnosticOwnerV1) else _read_retiring_task_input_v1(
            self._task_input_root / owner.outbox_ref / "input.json",
            _records._task_identity_from_record_v1(owner.producer_labels), deployment_paths=self._deployment_paths,
        )
        _require_result_directory_v1(
            result_directory,
            owner_pairs=frozenset({(0, 0), (owner.observer_uid, owner.observer_gid)}),
            result_name="authoritative-observation.json", missing_ok=True, deployment_paths=self._deployment_paths,
        )
        probe_secret_id = {
            QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value: _profiles._QDRANT_WRITER_SECRET_ID,
            QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value: _profiles._QDRANT_WRITER_SECRET_ID,
            QdrantControlActionV1.SNAPSHOT_CREDENTIAL_ISSUE.value: _profiles._QDRANT_SNAPSHOT_SECRET_ID,
        }.get("" if isinstance(owner, _records.TaskDiagnosticOwnerV1) else owner.action_code)
        request_members = [("request.json", frozenset({(0, 0)}), 0o444)]
        if _task_additional_input_names_v1(original):
            request_members.extend([
                ("application-host-observation.json", frozenset({(0, 0)}), 0o444),
                ("application-producer-result.json", frozenset({(0, 0)}), 0o444),
            ])
        if (
            isinstance(owner, _records.TaskDiagnosticOwnerV1)
            or owner.producer_labels.get("task_code") == OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH.value
        ):
            request_members.append(("producer-context.json", frozenset({(0, 0)}), 0o444))
        if probe_secret_id is not None:
            request_members.append(
                (
                    probe_secret_id,
                    frozenset({(0, 0), (owner.observer_uid, owner.observer_gid)}),
                    0o400,
                )
            )
        _cleanup_exact_observer_directory_v1(
            request_directory,
            owner_pairs=frozenset({(0, 0)}),
            members=tuple(request_members),
            deployment_paths=self._deployment_paths,
        )
        _cleanup_exact_observer_directory_v1(
            result_directory,
            owner_pairs=frozenset({(0, 0), (owner.observer_uid, owner.observer_gid)}),
            members=(
                (
                    "authoritative-observation.json",
                    frozenset({(owner.observer_uid, owner.observer_gid)}),
                    0o400,
                ),
            ),
            deployment_paths=self._deployment_paths,
        )
        if diagnostic:
            _cleanup_secret_directory_v1(
                self._task_secret_root / stem,
                secret_ids=(
                    "access_change_restic_repository_password",
                    "access_change_sftp_private_key",
                    "sftp_known_hosts",
                ) if owner.observer_labels["original_task_code"] == OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH.value
                else (_QDRANT_OBSERVER_SECRET_ID,),
                owner_uid=owner.observer_uid,
                owner_gid=owner.observer_gid,
                deployment_paths=self._deployment_paths,
            )
            return
        observer_secret = self._task_secret_root / owner.outbox_ref / _QDRANT_OBSERVER_SECRET_ID
        _unlink_exact_runtime_file_v1(
            observer_secret,
            owner_pairs=frozenset({(0, 0), (owner.observer_uid, owner.observer_gid)}),
            mode=0o400,
            deployment_paths=self._deployment_paths,
        )
        try:
            _task_files._fsync_directory_path_v1(observer_secret.parent)
        except FileNotFoundError:
            pass
        except OSError:
            raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed") from None

    def _restore_authoritative_producer_networks_v1(
        self,
        owner: _records.AuthoritativeObserverOwnerV1 | _records.TaskDiagnosticOwnerV1,
    ) -> None:
        """只补缺失且同 IP 的冻结网络；额外网络或错 IP 均失败关闭。"""

        if isinstance(owner, _records.TaskDiagnosticOwnerV1):
            return

        different_images = owner.producer_image_reference != owner.observer_image_reference
        if different_images:
            self._require_authoritative_original_producer_v1(owner)
        self._verify_recovered_labels_v1(
            owner.producer_container_id,
            owner.producer_labels,
            image_reference=owner.producer_image_reference,
            allow_absent=False,
            verify_original_image=different_images,
        )
        if not owner.network_addresses:
            _require_container_networks_v1(self._run, docker=self._docker,
                container_id=owner.producer_container_id, expected=(),
                lifecycle=DockerContainerLifecycleV1.EXITED, native_none=True)
            return
        expected = dict(owner.network_addresses)
        current = _read_container_networks_v1(
            self._run,
            docker=self._docker,
            container_id=owner.producer_container_id,
            lifecycle=DockerContainerLifecycleV1.EXITED,
        )
        if any(name not in expected or expected[name] != address for name, address in current.items()):
            raise LocalLauncherFailure("task_authoritative_observation_network_restore_failed")
        for network_name, address in owner.network_addresses:
            if network_name in current:
                continue
            self._run(
                (
                    str(self._docker),
                    "network",
                    "connect",
                    "--ip",
                    address,
                    network_name,
                    owner.producer_container_id,
                ),
                30,
                True,
            )
        if _read_container_networks_v1(
            self._run,
            docker=self._docker,
            container_id=owner.producer_container_id,
            lifecycle=DockerContainerLifecycleV1.EXITED,
        ) != expected:
            raise LocalLauncherFailure("task_authoritative_observation_network_restore_failed")

    def _require_authoritative_original_producer_v1(self, owner: _records.AuthoritativeObserverOwnerV1) -> None:
        """新 observer 只继承原 root producer 账本和连续 full ID，不从其自身标签重建旧授权。"""
        try:
            raw = _task_files._read_root_file_v1(
                self._task_state_root / f"{owner.outbox_ref}.json", 0o400, 65_536,
                deployment_paths=self._deployment_paths,
            )
            record = json.loads(raw)
            if not isinstance(record, Mapping) or canonical_json_bytes_v1(record) != raw:
                raise ValueError("original producer owner")
            identity = _records.require_producer_owner_envelope_v1(record)
            if (
                record.get("image_reference") != owner.producer_image_reference
                or _records._producer_labels_from_recovery_record_v1(record) != dict(owner.producer_labels)
            ):
                raise ValueError("original producer identity")
            self._require_bound_direct_recovery_container_id_v1(
                self._task_state_root / (owner.outbox_ref + _PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1),
                owner.producer_container_id, deployment_paths=self._deployment_paths,
            )
            task_input = _read_stored_task_input_v1(
                self._task_input_root / owner.outbox_ref / "input.json", deployment_paths=self._deployment_paths,
            )
            if _records.EngineTaskIdentityV1.from_task_input(task_input) != identity:
                raise ValueError("original producer input")
        except (OSError, TypeError, ValueError):
            raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed") from None

    def _recover_authoritative_observer_v1(
        self,
        owner: _records.AuthoritativeObserverOwnerV1 | _records.TaskDiagnosticOwnerV1,
    ) -> None:
        """按 durable owner/ID 删除 observer、恢复 producer 网络并最后退休账本。"""

        owner_path, sidecar_path, intent_path = self._authoritative_observer_paths_v1(
            owner.observer_ref
        )
        intent_exists = self._observer_create_intent_exists_v1(owner, intent_path)
        container_id: str | None = None
        try:
            container_id = _records._parse_container_id_sidecar_v1(
                _task_files._read_root_file_v1(sidecar_path, 0o400, 128, deployment_paths=self._deployment_paths)
            )
        except FileNotFoundError:
            if intent_exists:
                try:
                    candidates = self._docker_executor.find_owned_container_ids(
                        image_reference=owner.observer_image_reference,
                        labels=owner.observer_labels,
                    )
                except DockerExecutorFailure as error:
                    raise LocalLauncherFailure(
                        "task_authoritative_observation_cleanup_failed"
                    ) from error
                if len(candidates) != 1:
                    raise LocalLauncherFailure(
                        "task_authoritative_observation_cleanup_failed"
                    ) from None
                container_id = candidates[0]
                self._publish_authoritative_observer_container_id_v1(owner, container_id)
        except (OSError, ValueError):
            raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed") from None
        if container_id is not None:
            self._require_bound_direct_recovery_container_id_v1(
                sidecar_path, container_id, deployment_paths=self._deployment_paths
            )
            present = self._verify_authoritative_observer_container_v1(
                owner,
                container_id,
                allow_absent=True,
            )
            if present and not self._remove_container_and_require_absent_v1(container_id):
                raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed")
        self._restore_authoritative_producer_networks_v1(owner)
        self._cleanup_authoritative_observer_runtime_v1(owner)
        try:
            _task_files._unlink_deployment_file_v1(
                intent_path, missing_ok=True, deployment_paths=self._deployment_paths, durable=True,
            )
        except OSError:
            raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed") from None
        try:
            _task_files._retire_owner_then_sidecar_v1(owner_path, sidecar_path, deployment_paths=self._deployment_paths)
        except _task_files.TwoFileOwnerRetirementFailureV1:
            raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed") from None

    def _reconcile_authoritative_observers_v1(self) -> bool:
        """startup/下一次调用接管 dead observer owner；孤 sidecar 仅按尾债删除。"""

        owners: dict[str, Path] = {}
        sidecars: dict[str, Path] = {}
        intents: dict[str, Path] = {}
        tail_cleaned = False
        try:
            for path in sorted(self._task_state_root.iterdir(), key=lambda item: item.name):
                if not path.name.startswith(_AUTHORITATIVE_OBSERVER_OWNER_PREFIX_V1):
                    continue
                remainder = path.name.removeprefix(_AUTHORITATIVE_OBSERVER_OWNER_PREFIX_V1)
                selected: dict[str, Path]
                if remainder.endswith(_AUTHORITATIVE_OBSERVER_CONTAINER_ID_SUFFIX_V1):
                    observer_ref = remainder.removesuffix(
                        _AUTHORITATIVE_OBSERVER_CONTAINER_ID_SUFFIX_V1
                    )
                    selected = sidecars
                elif remainder.endswith(_AUTHORITATIVE_OBSERVER_CREATE_INTENT_SUFFIX_V1):
                    observer_ref = remainder.removesuffix(
                        _AUTHORITATIVE_OBSERVER_CREATE_INTENT_SUFFIX_V1
                    )
                    selected = intents
                elif remainder.endswith(_AUTHORITATIVE_OBSERVER_OWNER_SUFFIX_V1):
                    observer_ref = remainder.removesuffix(_AUTHORITATIVE_OBSERVER_OWNER_SUFFIX_V1)
                    selected = owners
                else:
                    raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed")
                if (
                    _records._AUTHORITATIVE_OBSERVER_REF_V1.fullmatch(observer_ref) is None
                    or observer_ref in selected
                ):
                    raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed")
                selected[observer_ref] = path
            if not set(intents).issubset(owners):
                raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed")
            for observer_ref in sorted(set(sidecars) - set(owners)):
                _records._parse_container_id_sidecar_v1(
                    _task_files._read_root_file_v1(sidecars[observer_ref], 0o400, 128,
                        deployment_paths=self._deployment_paths)
                )
                _task_files._unlink_deployment_file_v1(
                    sidecars[observer_ref], deployment_paths=self._deployment_paths, durable=True,
                )
                tail_cleaned = True
            if not owners:
                return tail_cleaned
            current_boot_id = _read_boot_id_v1(self._boot_id_file)
            for observer_ref, owner_path in sorted(owners.items()):
                record_owner: _task_files.OwnedFileDescriptorV1 | None = None
                try:
                    payload, record_owner, lock_acquired = _task_files._open_direct_recovery_record_v1(
                        owner_path, deployment_paths=self._deployment_paths
                    )
                    document = json.loads(payload)
                    native_owner = (self._application_identity_v1() if isinstance(document, Mapping)
                                    and document.get("network_addresses") == []
                                    and document.get("observer_uid") not in {0, RUNTIME_UID} else None)
                    owner = _records._parse_authoritative_observer_owner_v1(
                        payload, application_owner=native_owner,
                        service_endpoints=self._deployment_paths.service_endpoints,
                    )
                    if owner.observer_ref != observer_ref:
                        raise ValueError("observer ref")
                    if (not owner.network_addresses and owner.observer_uid != 0
                            and self._application_maintenance_lock is None
                            and (not self._application_startup_active or not self._try_acquire_application_lock_v1())):
                        continue
                    if not lock_acquired:
                        if not self._authoritative_observer_owner_live_v1(
                            owner,
                            current_boot_id=current_boot_id,
                        ):
                            raise ValueError("locked observer owner")
                        continue
                    self._recover_authoritative_observer_v1(owner)
                finally:
                    if record_owner is not None:
                        record_owner.close()
        except LocalLauncherFailure:
            raise
        except (OSError, TypeError, ValueError):
            raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed") from None
        return tail_cleaned

    def _authoritative_observer_owner_live_v1(
        self,
        owner: _records.AuthoritativeObserverOwnerV1 | _records.TaskDiagnosticOwnerV1,
        *,
        current_boot_id: str,
    ) -> bool:
        """只以 boot/PID/starttime 解释未取得的 observer owner 锁。"""

        if owner.host_boot_id != current_boot_id:
            return False
        try:
            return (
                _read_process_starttime_ticks_v1(self._proc_root, owner.owner_pid)
                == owner.owner_starttime_ticks
            )
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed") from None

    def require_task_producer_absent(self, spec: TaskDiagnosticSpecV1) -> None:
        """只读核原 owner、固定 runtime 和原任务全部状态容器；任何候选均阻断且不删除。

        参数:
            spec（TaskDiagnosticSpecV1）表示行锁内原任务与当前冻结 profile。
        """
        self._deployment_paths.require_unchanged()
        if (
            not isinstance(spec, TaskDiagnosticSpecV1)
            or spec.profile.task_type is not spec.request.task_type
        ):
            raise LocalLauncherFailure("task_diagnostic_profile_invalid")
        request = spec.request
        _require_task_diagnostic_profile_v1(spec.profile)
        minimum_age = spec.profile.maximum_runtime_seconds + ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1
        if (_records._require_utc_v1(self._clock()) - request.database_claimed_at).total_seconds() < minimum_age:
            raise LocalLauncherFailure("broker_reconcile_deadline_not_reached")
        resolved = self._profile_resolver.resolve(spec.profile)
        self._preflight_resolved_v1(spec.profile, resolved)
        if request.outbox_ref in self._instances:
            raise LocalLauncherFailure("task_diagnostic_original_producer_present")
        root = self._task_input_root.parent
        request_path = self._producer_request_path_v1(
            request.outbox_ref, resolved, task_code=request.task_type.value,
        )
        paths = [
            self._task_state_root / (request.outbox_ref + ".json"),
            self._task_state_root / (request.outbox_ref + _PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1),
            self._producer_create_intent_path_v1(request.outbox_ref),
            self._task_input_root / request.outbox_ref,
            self._task_result_root / request.outbox_ref,
            self._task_secret_root / request.outbox_ref,
        ]
        if request_path is not None:
            paths.append(request_path.parent)
        with ExitStack() as guard:
            if self._deployment_paths.approved_root is not None:
                parent, _leaf = guard.enter_context(
                    self._deployment_paths.open_host_parent(root / ".diagnostic-root-anchor")
                )
            else:
                _task_files._verify_root_anchored_mount_source_v1(root, deployment_paths=self._deployment_paths)
                parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                guard.callback(os.close, parent)
            root_snapshot = os.fstat(parent)
            opened_parents: list[tuple[int, str, int, os.stat_result]] = []
            absent_names: list[tuple[int, str]] = []
            for path in paths:
                descriptor = parent
                parts = path.relative_to(root).parts
                for index, part in enumerate(parts):
                    try:
                        named = os.stat(part, dir_fd=descriptor, follow_symlinks=False)
                    except FileNotFoundError:
                        absent_names.append((descriptor, part))
                        break
                    if index == len(parts) - 1:
                        raise LocalLauncherFailure("task_diagnostic_original_runtime_present")
                    child = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=descriptor
                    )
                    guard.callback(os.close, child)
                    actual = os.fstat(child)
                    if not os.path.samestat(named, actual) or actual.st_uid != 0 or actual.st_mode & 0o022:
                        raise LocalLauncherFailure("task_diagnostic_original_runtime_invalid")
                    opened_parents.append((descriptor, part, child, actual))
                    descriptor = child
            listed = self._run(
                (
                    str(self._docker),
                    "ps",
                    "--all",
                    "--no-trunc",
                    "--filter",
                    f"label=outbox_ref={request.outbox_ref}",
                    "--format",
                    "{{.ID}}",
                ),
                30,
                False,
            )
            if listed.returncode != 0 or listed.stdout or listed.stderr:
                raise LocalLauncherFailure("task_diagnostic_original_producer_present")
            for parent_fd, part, child_fd, expected in opened_parents:
                if not os.path.samestat(expected, os.fstat(child_fd)) or not os.path.samestat(
                    expected, os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
                ):
                    raise LocalLauncherFailure("task_diagnostic_runtime_root_changed")
            for parent_fd, part in absent_names:
                try:
                    os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise LocalLauncherFailure("task_diagnostic_original_runtime_present")
            if not os.path.samestat(root_snapshot, os.stat(root, follow_symlinks=False)):
                raise LocalLauncherFailure("task_diagnostic_runtime_root_changed")
        self._deployment_paths.require_unchanged()

    def diagnose_task(self, spec: TaskDiagnosticSpecV1) -> OneShotAuthoritativeObservationResultV1:
        """以当前独立 owner 启动只读诊断，完成精确回收后再次证明原 producer 不存在。

        参数:
            spec（TaskDiagnosticSpecV1）表示已提交原对账领取绑定的访问记录及 profile。

        返回:
            OneShotAuthoritativeObservationResultV1: 新诊断身份下原记录存在或不存在的规范观察。
        """
        self._reconcile_authoritative_observers_v1()
        self.require_task_producer_absent(spec)
        resolved = self._profile_resolver.resolve(spec.profile)
        if (spec.request.task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH and resolved.sftp_binding is None):
            raise LocalLauncherFailure("task_diagnostic_profile_invalid")
        request = spec.request
        runtime_seconds = resolved.maximum_runtime_seconds
        observer_ref = secrets.token_hex(16)
        host_boot_id = _read_boot_id_v1(self._boot_id_file)
        started_ns = _records._require_uint64_v1(self._boottime_ns())
        identity = require_task_diagnostic_execution_v1(
            {
                "diagnostic_ref": observer_ref,
                "request_digest": request.input_digest,
                "host_boot_id": host_boot_id,
                "started_boottime_ns": str(started_ns),
                "deadline_boottime_ns": str(started_ns + runtime_seconds * 1_000_000_000),
            },
            request=request,
        )
        owner_pid, owner_starttime = self._current_process_identity_v1()
        labels = {
            "outbox_ref": request.outbox_ref,
            "operation_ref": request.operation_ref,
            "attempt_count": str(request.attempt_count),
            "launcher_invocation_ref": spec.launcher_invocation_ref,
            "host_boot_id": host_boot_id,
            "task_code": "kb-task-diagnostic",
            "original_task_code": request.task_type.value,
            "candidate_lock_digest": self._baseline.candidate_lock_digest,
            "version_manifest_digest": self._baseline.version_manifest_digest,
            "producer_artifact_digest": spec.profile.producer_artifact_digest,
            "producer_profile_digest": spec.profile.producer_profile_digest,
            "diagnostic_request_digest": request.input_digest,
            _records._AUTHORITATIVE_OBSERVER_LABEL_KEY_V1: observer_ref,
        }
        owner = _records.TaskDiagnosticOwnerV1(
            observer_ref,
            request.outbox_ref,
            request.operation_ref,
            request.attempt_count,
            spec.launcher_invocation_ref,
            host_boot_id,
            owner_pid,
            owner_starttime,
            resolved.image_reference,
            labels,
            resolved.network_addresses,
            resolved.uid,
            resolved.gid,
        )
        stem = f".qdrant-observe-{request.outbox_ref}-{observer_ref}"
        directory, result_directory = self._task_input_root / stem, self._task_result_root / stem
        owner_path, _sidecar, intent_path = self._authoritative_observer_paths_v1(observer_ref)
        owner_lock: _task_files.OwnedFileDescriptorV1 | None = None
        owner_published = False
        raw: bytes | None = None
        try:
            owner_lock = _task_files._publish_locked_direct_recovery_record_v1(
                owner_path, owner.canonical_bytes, deployment_paths=self._deployment_paths
            )
            owner_published = True
            _task_files._mkdir_exact_v1(directory, 0o700, deployment_paths=self._deployment_paths)
            _task_files._mkdir_exact_v1(result_directory, 0o700, deployment_paths=self._deployment_paths)
            with _open_task_diagnostic_directory_v1(
                result_directory, owner_uid=0, owner_gid=0, deployment_paths=self._deployment_paths
            ) as result_fd:
                os.fchown(result_fd, resolved.uid, resolved.gid)
            _task_files._write_create_new_v1(
                directory / "request.json", request.canonical_bytes, 0o444, deployment_paths=self._deployment_paths
            )
            context = canonical_json_bytes_v1(
                {
                    "schema_version": 1,
                    "producer_artifact_digest": spec.profile.producer_artifact_digest,
                    "producer_profile_digest": spec.profile.producer_profile_digest,
                    "task_result_profile_id": spec.profile.task_result_profile_id,
                    **({"sftp_binding": resolved.sftp_binding.to_json_object()}
                       if resolved.sftp_binding is not None
                       else {"qdrant_upstream": _qdrant_upstream_binding_v1(resolved)}),
                    "diagnostic_identity": identity,
                }
            )
            _task_files._write_create_new_v1(
                directory / "producer-context.json", context, 0o444, deployment_paths=self._deployment_paths
            )
            mounts = [
                DockerBindMountV1(source=directory / "request.json", target=_INPUT_TARGET, writable=False),
                DockerBindMountV1(
                    source=directory / "producer-context.json", target=_PRODUCER_CONTEXT_TARGET, writable=False
                ),
                DockerBindMountV1(source=result_directory, target=_ONE_SHOT_RESULT_DIRECTORY_TARGET, writable=True),
            ]
            if request.task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH:
                secrets_paths = self._copy_consumed_secret_files_v1(request, resolved, diagnostic_ref=observer_ref)
                for secret, path in zip(resolved.consumed_secret_profiles, secrets_paths, strict=True):
                    mounts.append(DockerBindMountV1(source=path, target=secret.container_path, writable=False))
            else:
                secret_directory = self._task_secret_root / stem
                _task_files._mkdir_exact_v1(secret_directory, 0o700, deployment_paths=self._deployment_paths)
                token_path = self._write_qdrant_observer_token_file_v1(
                    request, resolved=resolved, diagnostic_ref=observer_ref,
                )
                mounts.append(
                    DockerBindMountV1(
                        source=token_path,
                        target=str(CONTAINER_SECRET_ROOT_PATH / _QDRANT_OBSERVER_SECRET_ID),
                        writable=False,
                    )
                )
            for mount in mounts:
                _task_files._verify_root_anchored_mount_source_v1(mount.source, deployment_paths=self._deployment_paths)
            docker_spec = DockerContainerSpecV1(
                image_reference=resolved.image_reference,
                entrypoint=(*resolved.entrypoint, "--diagnose-task"),
                uid=resolved.uid,
                gid=resolved.gid,
                cpu_limit=resolved.cpu_limit,
                memory_limit=resolved.memory_limit,
                pids_limit=resolved.pids_limit,
                tmpfs_mounts=resolved.tmpfs_mounts,
                labels=labels,
                managed_label_fields=frozenset(labels),
                mounts=tuple(mounts),
                environment=(("NVIDIA_VISIBLE_DEVICES", "void"), *resolved.environment),
                single_environment_keys=frozenset({"NVIDIA_VISIBLE_DEVICES"}),
                forbidden_environment_keys=_profiles._RESERVED_GPU_ENVIRONMENT_KEYS - {"NVIDIA_VISIBLE_DEVICES"},
                network_plan=DockerNetworkPlanV1.none_v1(),
                exclusive_label_namespaces=LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1,
                inherited_image_label_fields=LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1,
            )
            _require_result_mount_v1(
                result_directory, tuple((mount.source, mount.target, mount.writable) for mount in mounts),
            )
            self._docker_executor.require_image_volume_targets_covered(docker_spec)
            intent = canonical_json_bytes_v1(
                {"schema_version": 1, "observer_ref": observer_ref, "phase": "create_intent"}
            )
            _task_files._publish_create_new_v1(intent_path, intent, 0o400, deployment_paths=self._deployment_paths)
            if _task_files._read_root_file_v1(intent_path, 0o400, 512,
                deployment_paths=self._deployment_paths) != intent:
                raise LocalLauncherFailure("task_diagnostic_create_intent_changed")
            container_id = self._docker_executor.create(docker_spec)
            self._publish_authoritative_observer_container_id_v1(owner, container_id)
            self._docker_executor.verify_created(container_id, docker_spec)
            self._run((str(self._docker), "network", "disconnect", "none", container_id), 30, True)
            _require_container_networks_v1(
                self._run,
                docker=self._docker,
                container_id=container_id,
                expected=(),
                lifecycle=DockerContainerLifecycleV1.CREATED,
            )
            self._connect_authoritative_observer_networks_v1(owner, container_id)
            _require_container_networks_v1(
                self._run,
                docker=self._docker,
                container_id=container_id,
                expected=owner.network_addresses,
                lifecycle=DockerContainerLifecycleV1.CREATED,
            )
            self._verify_authoritative_observer_container_v1(owner, container_id, allow_absent=False)
            remaining = (started_ns + runtime_seconds * 1_000_000_000 - self._boottime_ns()) // 1_000_000_000
            if remaining <= 0:
                raise LocalLauncherFailure("task_diagnostic_deadline_reached")
            completed = self._run(
                (str(self._docker), "start", "--attach", container_id), min(runtime_seconds, remaining), False,
            )
            if completed.returncode != 0 or completed.stdout or completed.stderr:
                raise LocalLauncherFailure("task_diagnostic_observation_failed")
            lifecycle, _start, _completed, exit_code = self._inspect_lifecycle_v1(container_id)
            if lifecycle is not OneShotContainerLifecycleV1.EXITED or exit_code != 0:
                raise LocalLauncherFailure("task_diagnostic_observation_failed")
            _require_container_networks_v1(
                self._run,
                docker=self._docker,
                container_id=container_id,
                expected=owner.network_addresses,
                lifecycle=DockerContainerLifecycleV1.EXITED,
            )
            with _open_task_diagnostic_directory_v1(
                result_directory, owner_uid=resolved.uid, owner_gid=resolved.gid,
                deployment_paths=self._deployment_paths,
            ) as result_fd:
                raw = _task_files._read_owned_file_v1(
                    result_directory / "authoritative-observation.json",
                    owner_uid=resolved.uid,
                    owner_gid=resolved.gid,
                    mode=0o400,
                    maximum_bytes=1_048_576,
                    deployment_paths=self._deployment_paths,
                )
                _require_result_directory_v1(
                    result_directory,
                    owner_pairs=frozenset({(resolved.uid, resolved.gid)}),
                    result_name="authoritative-observation.json",
                    deployment_paths=self._deployment_paths,
                )
            require_task_diagnostic_observation_v1(raw, request=request, identity=identity)
        finally:
            try:
                if owner_published:
                    self._recover_authoritative_observer_v1(owner)
            finally:
                if owner_lock is not None:
                    owner_lock.close()
        self.require_task_producer_absent(spec)
        if (
            raw is None
            or _read_boot_id_v1(self._boot_id_file) != host_boot_id
            or self._boottime_ns() >= started_ns + runtime_seconds * 1_000_000_000
        ):
            raise LocalLauncherFailure("task_diagnostic_observation_expired")
        return OneShotAuthoritativeObservationResultV1(raw)

    def authoritative_observe(
        self,
        spec: OneShotAuthoritativeObservationSpecV1,
    ) -> OneShotAuthoritativeObservationResultV1:
        """启动同制品、独立结果目录的只读 Qdrant observer；业务实现见后续私有方法。

        参数:
            spec（OneShotAuthoritativeObservationSpecV1）表示原任务、producer profile 和 broker 回显身份组成的
                独立读回规格。

        返回:
            OneShotAuthoritativeObservationResultV1: 从隔离 observer 结果目录稳定读取的规范权威观察记录。
        """

        self._deployment_paths.require_unchanged()

        return self._authoritative_observe_registered_v1(spec)

    def _authoritative_observe_registered_v1(
        self,
        spec: OneShotAuthoritativeObservationSpecV1,
    ) -> OneShotAuthoritativeObservationResultV1:
        """以独立 owner 启动 network=none observer；full ID 落账后才切换生产网络。"""

        task_input = spec.task_input
        is_deletion = spec.profile.task_type is OutboxTaskTypeV1.DELETION
        is_access_change = spec.profile.task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH
        deletion_guard = ExitStack()
        deletion_parent: Path | None = None
        application: BoundApplicationRuntimeV1 | None = None
        if (
            not isinstance(spec, OneShotAuthoritativeObservationSpecV1)
            or spec.profile.task_type
            not in {
                OutboxTaskTypeV1.QDRANT_CONTROL,
                OutboxTaskTypeV1.DELETION,
                OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,
                OutboxTaskTypeV1.RELEASE_EVALUATION,
            }
            or task_input.task_code != spec.profile.task_type.value
            or spec.broker_identity.get("outbox_ref") != task_input.outbox_ref
            or spec.broker_identity.get("operation_ref") != task_input.operation_ref
            or spec.broker_identity.get("attempt_count") != task_input.attempt_count
            or spec.broker_identity.get("task_input_digest") != task_input.input_digest
            or spec.broker_identity.get("producer_profile_digest") != spec.profile.producer_profile_digest
            or spec.broker_identity.get("task_result_profile_id") != spec.profile.task_result_profile_id
        ):
            raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")
        if spec.profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION:
            return self._authoritative_observe_evaluation_v1(spec)
        resolved = self._resolve_task_profile_v1(spec.profile, task_input)
        self._preflight_resolved_v1(spec.profile, resolved)
        execution_docker = (self._application_execution_docker_v1(task_input)
                            if resolved.deletion_leaf == "application" else self._docker_executor)
        execution_run = self._run if execution_docker is self._docker_executor else execution_docker.run
        _require_registered_action_v1(task_input, allowed_action_codes=resolved.allowed_action_codes)
        self._reconcile_authoritative_observers_v1()
        instance = self._instances.get(task_input.outbox_ref)
        if instance is None:
            raise LocalLauncherFailure("broker_reconcile_identity_missing")
        self._require_producer_recovery_owner_v1(
            instance, allow_absent=False,
            **({"execution_docker": execution_docker} if resolved.deletion_leaf == "application" else {}),
        )
        lifecycle, _started, _completed, exit_code = self._inspect_lifecycle_v1(
            instance.container_id,
            **({"execution_docker": execution_docker} if resolved.deletion_leaf == "application" else {}),
        )
        result_state = _producer_result_state_v1(instance.result_directory / "result.json")
        if not one_shot_readback_is_ready_v1(
            lifecycle=lifecycle, deadline=self._instance_deadline_state_v1(instance),
            result_state=result_state, reconcile_only=spec.dispatch_mode is OneShotDispatchModeV1.RECONCILE_ONLY,
            task_type=spec.profile.task_type,
        ) or (
            resolved.deletion_leaf == "application"
            and (exit_code != 0 or result_state is not OneShotProducerResultStateV1.PRESENT)
        ):
            raise LocalLauncherFailure("task_authoritative_observation_not_ready")
        # 签发恢复仍须验证原 JWT 并完成固定消费者交接；不能仅根据远端 marker 判成功。
        if spec.profile.task_type is OutboxTaskTypeV1.QDRANT_CONTROL:
            self._finalize_qdrant_secret_transition_v1(instance)

        _require_container_networks_v1(
            execution_run,
            docker=self._docker,
            container_id=instance.container_id,
            expected=resolved.network_addresses,
            native_none=resolved.deletion_leaf in {"local", "application"},
            lifecycle=DockerContainerLifecycleV1.EXITED,
        )
        payload = task_input.task_input_object()
        if resolved.deletion_leaf == "local":
            governed_content = (
                "server_governance_context" in payload
                and payload.get("target_kind") in {"source_cas", "canonical_content", "evidence_content"}
            )
            finished_build = (payload.get("terminal_reason_code") == "successful_index_finalization"
                              and payload.get("target_kind") in {"build_workspace", "writer_credential"}
                              and "server_governance_context" not in payload and "server_cas_context" not in payload)
            if governed_content or finished_build:
                return self._observe_local_cleanup_v1(spec, instance)
        observer_ref = secrets.token_hex(16)
        request_directory = self._task_input_root / (f".qdrant-observe-{task_input.outbox_ref}-{observer_ref}")
        request_path = request_directory / "request.json"
        result_directory = self._task_result_root / (f".qdrant-observe-{task_input.outbox_ref}-{observer_ref}")
        result_path = result_directory / "authoritative-observation.json"
        action_value = task_input.task_input_object().get("action_code")
        action_code = action_value if isinstance(action_value, str) else ""
        owner_pid, owner_starttime_ticks = self._current_process_identity_v1()
        producer_labels = one_shot_server_labels_v1(
            task_input,
            profile=spec.profile,
            launcher_invocation_ref=instance.launcher_invocation_ref,
        )
        observer_labels = {
            **producer_labels,
            _records._AUTHORITATIVE_OBSERVER_LABEL_KEY_V1: observer_ref,
        }
        owner = _records.AuthoritativeObserverOwnerV1(
            observer_ref=observer_ref,
            outbox_ref=task_input.outbox_ref,
            operation_ref=task_input.operation_ref,
            attempt_count=task_input.attempt_count,
            launcher_invocation_ref=instance.launcher_invocation_ref,
            host_boot_id=task_input.host_boot_id,
            owner_pid=owner_pid,
            owner_starttime_ticks=owner_starttime_ticks,
            action_code=action_code,
            observer_uid=resolved.uid,
            observer_gid=resolved.gid,
            producer_container_id=instance.container_id,
            producer_image_reference=instance.image_reference,
            producer_labels=producer_labels,
            observer_image_reference=resolved.image_reference,
            observer_labels=observer_labels,
            network_addresses=resolved.network_addresses,
            application_owner=(resolved.uid, resolved.gid) if resolved.deletion_leaf == "application" else None,
            service_endpoints=self._deployment_paths.service_endpoints,
        )
        owner_path, sidecar_path, intent_path = self._authoritative_observer_paths_v1(observer_ref)
        owner_lock: _task_files.OwnedFileDescriptorV1 | None = None
        owner_published = False
        observation_bytes: bytes | None = None
        try:
            _task_files._mkdir_exact_v1(
                self._task_state_root,
                0o700,
                allow_existing=True,
                deployment_paths=self._deployment_paths,
            )
            owner_lock = _task_files._publish_locked_direct_recovery_record_v1(
                owner_path,
                owner.canonical_bytes,
                deployment_paths=self._deployment_paths,
            )
            owner_published = True
            _task_files._mkdir_exact_v1(
                request_directory,
                0o700,
                deployment_paths=self._deployment_paths,
            )
            request_bytes = canonical_json_bytes_v1(
                {
                    "schema_version": 1,
                    "broker_identity": dict(spec.broker_identity),
                    "result_field_names": list(spec.result_field_names),
                }
            )
            _task_files._write_create_new_v1(
                request_path,
                request_bytes,
                0o444,
                deployment_paths=self._deployment_paths,
            )
            _task_files._mkdir_exact_v1(
                result_directory,
                0o700,
                deployment_paths=self._deployment_paths,
            )
            os.chown(result_directory, resolved.uid, resolved.gid)
            observer_context_path = instance.producer_context_path or instance.input_directory / "producer-context.json"
            if is_access_change:
                observer_context_path = request_directory / "producer-context.json"
                observer_context = {
                    "schema_version": 1,
                    "producer_artifact_digest": spec.profile.producer_artifact_digest,
                    "producer_profile_digest": spec.profile.producer_profile_digest,
                    "task_result_profile_id": spec.profile.task_result_profile_id,
                    **_access_change_context_v1(
                        task_input,
                        resolved,
                        observer_deadline_ns=self._boottime_ns() + 900_000_000_000,
                    ),
                }
                _task_files._write_create_new_v1(
                    observer_context_path,
                    canonical_json_bytes_v1(observer_context),
                    0o444,
                    deployment_paths=self._deployment_paths,
                )
            mounts: list[tuple[Path, str, bool]] = [
                (instance.input_path, _INPUT_TARGET, False),
                (
                    observer_context_path,
                    _PRODUCER_CONTEXT_TARGET,
                    False,
                ),
                (result_directory, _ONE_SHOT_RESULT_DIRECTORY_TARGET, True),
                (request_path, str(KNOWLEDGE_AUTHORITATIVE_OBSERVATION_REQUEST_PATH), False),
            ]
            if instance.request_path is not None and resolved.request_mount is not None:
                mounts.append(
                    (
                        instance.request_path,
                        _resolve_mount_path_v1(
                            str(resolved.request_mount["container_target"]), _placeholder_values_v1(task_input)
                        ),
                        False,
                    )
                )
            if not is_deletion and not is_access_change:
                observer_secret_path = self._write_qdrant_observer_token_file_v1(
                    task_input,
                    resolved=resolved,
                )
                mounts.append(
                    (
                        observer_secret_path,
                        str(CONTAINER_SECRET_ROOT_PATH / "qdrant_authoritative_observer_jwt"),
                        False,
                    )
                )
                observer_probe_path: Path | None = None
                if action_code in {
                    QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value,
                    QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value,
                }:
                    observer_probe_path = self._copy_probe_secret_file_v1(
                        source=(self._task_secret_root / _writer_secret_operation_ref_v1(task_input)
                                / _profiles._QDRANT_WRITER_SECRET_ID),
                        source_uid=IMPORT_BUILD_WORKER_UID_V1,
                        source_gid=IMPORT_BUILD_WORKER_GID_V1,
                        target=request_directory / _profiles._QDRANT_WRITER_SECRET_ID,
                        producer_uid=resolved.uid,
                        producer_gid=resolved.gid,
                    )
                    mounts.append((observer_probe_path, str(CONTAINER_SECRET_ROOT_PATH / "qdrant_writer_jwt"), False))
                elif action_code == QdrantControlActionV1.SNAPSHOT_CREDENTIAL_ISSUE.value:
                    observer_probe_path = self._copy_probe_secret_file_v1(
                        source=self._task_secret_root / task_input.operation_ref / _profiles._QDRANT_SNAPSHOT_SECRET_ID,
                        source_uid=QDRANT_SNAPSHOT_TASK_UID_V1,
                        source_gid=QDRANT_SNAPSHOT_TASK_GID_V1,
                        target=request_directory / _profiles._QDRANT_SNAPSHOT_SECRET_ID,
                        producer_uid=resolved.uid,
                        producer_gid=resolved.gid,
                    )
                    mounts.append((observer_probe_path, str(CONTAINER_SECRET_ROOT_PATH / "qdrant_snapshot_jwt"), False))
                _require_qdrant_observer_mount_separation_v1(mounts)
            elif resolved.deletion_leaf == "local":
                binding = local_deletion_binding_v1(task_input)
                context = json.loads(
                    _task_files._read_root_file_v1(
                        instance.producer_context_path or instance.input_directory / "producer-context.json",
                        0o444,
                        65_536,
                        deployment_paths=self._deployment_paths,
                    )
                )
                if context.get("deletion_host_lifecycle") != self._local_deletion_host_lifecycle_v1(
                    task_input, binding
                ):
                    raise LocalLauncherFailure("local_deletion_host_lifecycle_changed")
                if binding.target_kind != "cache":
                    parent_path, _parent_fd, current = deletion_guard.enter_context(
                        open_local_deletion_target_v1(binding, deployment_paths=self._deployment_paths)
                    )
                    deletion_parent = parent_path
                    original = LocalDeletionTargetSnapshotV1.from_object(context.get("deletion_target"))
                    if (current.parent_device, current.parent_inode, current.leaf) != (
                        original.parent_device,
                        original.parent_inode,
                        original.leaf,
                    ):
                        raise LocalLauncherFailure("local_deletion_parent_changed")
                    mounts.append((parent_path, "/target-parent", False))
            elif resolved.deletion_leaf == "application":
                application = deletion_guard.enter_context(open_application_runtime_binding_v1(self._deployment_paths))
                context = json.loads(_task_files._read_root_file_v1(
                    observer_context_path, 0o444, 65_536, deployment_paths=self._deployment_paths,
                ))
                application_context = read_application_context_v1(context)
                result_raw = _task_files._read_owned_file_v1(
                    instance.result_directory / "result.json", owner_uid=resolved.uid, owner_gid=resolved.gid,
                    mode=0o400, maximum_bytes=1_048_576, deployment_paths=self._deployment_paths,
                )
                result_document = json.loads(result_raw)
                if (not isinstance(result_document, dict)
                        or canonical_json_bytes_v1(result_document) != result_raw
                        or result_document.get("outbox_ref") != task_input.outbox_ref
                        or result_document.get("operation_ref") != task_input.operation_ref
                        or result_document.get("input_digest") != task_input.input_digest
                        or result_document.get("producer_artifact_digest") != spec.profile.producer_artifact_digest
                        or result_document.get("record_digest") != "sha256:" + hashlib.sha256(canonical_json_bytes_v1(
                            {key: value for key, value in result_document.items() if key != "record_digest"}
                        )).hexdigest() or not isinstance(result_document.get("result"), Mapping)):
                    raise LocalLauncherFailure("application_producer_result_binding_invalid")
                external_path = request_directory / "application-host-observation.json"
                _task_files._write_create_new_v1(external_path, b"", 0o444, deployment_paths=self._deployment_paths)
                _capture_application_observation(
                    external_path, task_input, binding=application, original_context=application_context,
                    deployment_paths=self._deployment_paths, docker=execution_docker, observed_at=self._clock(),
                    producer_result=result_document["result"],
                    workbench_owner=self._workbench_data_owner,
                )
                producer_result_path = request_directory / "application-producer-result.json"
                _task_files._write_create_new_v1(
                    producer_result_path, canonical_json_bytes_v1(result_document["result"]),
                    0o444, deployment_paths=self._deployment_paths,
                )
                mounts.extend(_application_maintenance_mounts_v1(application, external_path))
                mounts.append((producer_result_path, str(KNOWLEDGE_APPLICATION_PRODUCER_RESULT_PATH), False))
            elif resolved.deletion_leaf == "postgres" or is_access_change:
                for secret in resolved.consumed_secret_profiles:
                    secret_path = self._task_secret_root / task_input.outbox_ref / secret.secret_id
                    _require_secret_file_v1(
                        secret_path,
                        owner_uid=resolved.uid,
                        owner_gid=resolved.gid,
                        mode=_secret_file_mode_v1(secret.secret_id),
                    )
                    mounts.append((secret_path, secret.container_path, False))
            for source, _target, _writable in mounts:
                if source == deletion_parent or (application is not None and source in {
                    application.volume_path, application.operation_lock_path,
                }):
                    # 同一精确父 FD 保持到 Docker 回读完成，observer 只读挂载。
                    continue
                _task_files._verify_root_anchored_mount_source_v1(
                    source,
                    deployment_paths=self._deployment_paths,
                )
            _require_result_mount_v1(result_directory, mounts)
            observer_docker_spec = self._authoritative_observer_docker_spec_v1(
                task_input=task_input,
                profile=spec.profile,
                launcher_invocation_ref=instance.launcher_invocation_ref,
                observer_ref=observer_ref,
                resolved=resolved,
                mounts=mounts,
            )
            try:
                execution_docker.require_image_volume_targets_covered(observer_docker_spec)
            except DockerExecutorFailure as error:
                raise _local_docker_failure_v1(error) from None
            intent_bytes = canonical_json_bytes_v1(
                {"schema_version": 1, "observer_ref": observer_ref, "phase": "create_intent"}
            )
            _task_files._publish_create_new_v1(
                intent_path,
                intent_bytes,
                0o400,
                deployment_paths=self._deployment_paths,
            )
            if not hmac.compare_digest(
                _task_files._read_root_file_v1(intent_path, 0o400, 512,
                    deployment_paths=self._deployment_paths), intent_bytes
            ):
                raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")
            try:
                observer_id = execution_docker.create(observer_docker_spec)
            except DockerExecutorFailure as error:
                raise _local_docker_failure_v1(error) from None
            self._publish_authoritative_observer_container_id_v1(owner, observer_id)
            try:
                execution_docker.verify_created(observer_id, observer_docker_spec)
            except DockerExecutorFailure as error:
                raise _local_docker_failure_v1(error) from None
            if resolved.network_addresses:
                for network_name, _address in owner.network_addresses:
                    execution_run(
                        (str(self._docker), "network", "disconnect", network_name, instance.container_id),
                        30,
                        True,
                    )
                _require_container_networks_v1(
                    execution_run,
                    docker=self._docker,
                    container_id=instance.container_id,
                    expected=(),
                    lifecycle=DockerContainerLifecycleV1.EXITED,
                )
                execution_run(
                    (str(self._docker), "network", "disconnect", "none", observer_id),
                    30,
                    True,
                )
                _require_container_networks_v1(
                    execution_run,
                    docker=self._docker,
                    container_id=observer_id,
                    expected=(),
                    lifecycle=DockerContainerLifecycleV1.CREATED,
                )
                self._connect_authoritative_observer_networks_v1(owner, observer_id)
                _require_container_networks_v1(
                    execution_run,
                    docker=self._docker,
                    container_id=observer_id,
                    expected=owner.network_addresses,
                    native_none=False,
                    lifecycle=DockerContainerLifecycleV1.CREATED,
                )
            self._verify_authoritative_observer_container_v1(
                owner, observer_id, allow_absent=False,
                **({"execution_docker": execution_docker} if resolved.deletion_leaf == "application" else {}),
            )
            deletion_guard.close()
            completed = execution_run(
                (str(self._docker), "start", "--attach", observer_id),
                resolved.maximum_runtime_seconds,
                False,
            )
            if completed.returncode != 0 or completed.stdout or completed.stderr:
                raise LocalLauncherFailure("task_authoritative_observation_failed")
            observed_lifecycle, _s, _c, observed_exit = self._inspect_lifecycle_v1(
                observer_id,
                **({"execution_docker": execution_docker} if resolved.deletion_leaf == "application" else {}),
            )
            if observed_lifecycle is not OneShotContainerLifecycleV1.EXITED or observed_exit != 0:
                raise LocalLauncherFailure("task_authoritative_observation_failed")
            _require_container_networks_v1(
                execution_run,
                docker=self._docker,
                container_id=observer_id,
                expected=owner.network_addresses,
                native_none=resolved.deletion_leaf in {"local", "application"},
                lifecycle=DockerContainerLifecycleV1.EXITED,
            )
            observation_bytes = _task_files._read_owned_file_v1(
                result_path,
                owner_uid=resolved.uid,
                owner_gid=resolved.gid,
                mode=0o400,
                maximum_bytes=1_048_576,
                deployment_paths=self._deployment_paths,
            )
            _require_result_directory_v1(
                result_directory,
                owner_pairs=frozenset({(resolved.uid, resolved.gid)}),
                result_name="authoritative-observation.json",
                deployment_paths=self._deployment_paths,
            )
            _require_container_networks_v1(
                execution_run,
                docker=self._docker,
                container_id=observer_id,
                expected=owner.network_addresses,
                native_none=resolved.deletion_leaf in {"local", "application"},
                lifecycle=DockerContainerLifecycleV1.EXITED,
            )
        finally:
            cleanup_failure = False
            try:
                deletion_guard.close()
            except BaseException:
                cleanup_failure = True
            if owner_published:
                try:
                    self._recover_authoritative_observer_v1(owner)
                except BaseException:
                    cleanup_failure = True
            else:
                try:
                    self._cleanup_authoritative_observer_runtime_v1(owner)
                except BaseException:
                    cleanup_failure = True
            if owner_lock is not None:
                owner_lock.close()
            if cleanup_failure:
                raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed") from None
        if observation_bytes is None:
            raise LocalLauncherFailure("task_authoritative_observation_failed")
        return OneShotAuthoritativeObservationResultV1(canonical_record_bytes=observation_bytes)

    def _read_adopted_cleanup_v1(self, outbox_ref: str) -> _records.AdoptedCleanupV1 | None:
        """严格读取 root 清理授权并重绑原 owner、输入及制品，拒绝名字或尝试换绑。"""
        if not _records._is_uuidv7_v1(outbox_ref):
            raise LocalLauncherFailure("broker_cleanup_identity_missing")
        try:
            raw = _task_files._read_root_file_v1(
                self._task_state_root / f"{outbox_ref}.cleanup.json", 0o400, 2_097_152,
                deployment_paths=self._deployment_paths,
            )
        except FileNotFoundError:
            return None
        try:
            receipt = _records.parse_adopted_cleanup_v1(raw, outbox_ref=outbox_ref)
            record, container_id = receipt.producer_record, receipt.container_id
            # 原 owner/sidecar 尚在时必须一致；退休一半不能把后继尝试解释为旧清理。
            for path, expected in (
                (self._task_state_root / f"{outbox_ref}.json", canonical_json_bytes_v1(record)),
                (self._task_state_root / (outbox_ref + _PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1),
                 container_id.encode("ascii") + b"\n"),
            ):
                try:
                    current = _task_files._read_root_file_v1(path, 0o400, 65_536,
                        deployment_paths=self._deployment_paths)
                except FileNotFoundError:
                    continue
                if current != expected:
                    raise ValueError("cleanup owner changed")
            return receipt
        except (KeyError, TypeError, ValueError):
            raise LocalLauncherFailure("broker_cleanup_identity_missing") from None

    def _observe_retired_build_v1(self, task: OneShotTaskInputV1) -> BuildRetirementObservationV1 | None:
        """在原撤权的已采用清理边界回读两个父目录；留有工作文件时交给原删除服务。"""
        payload = task.task_input_object()
        if (task.task_code != OutboxTaskTypeV1.QDRANT_CONTROL.value
                or payload.get("action_code") != QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value
                or payload.get("terminal_reason_code") != "successful_index_finalization"
                or payload.get("writer_operation_ref") != task.operation_ref
                or "server_governance_context" in payload or "obligation_ref" in payload):
            return None
        attempt, writer = payload.get("attempt_ref"), payload.get("writer_credential_ref")
        if (not isinstance(attempt, str) or not _records._is_uuidv7_v1(attempt)
                or not isinstance(writer, str) or not _records._is_uuidv7_v1(writer)
                or payload.get("target_ref") != writer or _read_boot_id_v1(self._boot_id_file) != task.host_boot_id):
            raise LocalLauncherFailure("build_retirement_identity_invalid")
        try:
            self._require_retired_build_parent_v1(task.operation_ref)
        except LocalLauncherFailure as error:
            if error.failure_code in {
                "local_deletion_direct_owner_not_retired", "local_deletion_direct_container_not_absent",
            }:
                return None
            raise
        paths = (self._deployment_paths.host_path(Path(KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH)) / attempt,
                 self._task_secret_root / task.operation_ref)
        digests = []
        for path in paths:
            with _task_files._open_runtime_cleanup_parent_v1(
                path, deployment_paths=self._deployment_paths,
            ) as (fd, leaf):
                for _ in range(2):
                    try:
                        os.stat(leaf, dir_fd=fd, follow_symlinks=False)
                    except FileNotFoundError:
                        os.fsync(fd)
                    else:
                        return None
                parent = os.fstat(fd)
                digests.append("sha256:" + hashlib.sha256(canonical_json_bytes_v1({
                    "input_digest": task.input_digest, "boot": task.host_boot_id, "leaf": leaf,
                    "parent_device": str(parent.st_dev), "parent_inode": str(parent.st_ino),
                })).hexdigest())
        self._deployment_paths.require_unchanged()
        return BuildRetirementObservationV1(task.operation_ref, attempt, task.outbox_ref, writer, *digests)

    def cleanup(
        self, query: OneShotHostObservationQueryV1, *, result_adopted: bool,
    ) -> BuildRetirementObservationV1 | None:
        """采用后先持久化清理授权，再逐步退休资源；任一步失败可沿同一记录继续。

        参数:
            query（OneShotHostObservationQueryV1）表示已绑定原任务、尝试、容器和启动器的宿主查询。
            result_adopted（bool）表示调用方已确认数据库采用终态；只有 True 允许清理，False 直接失败。
        """
        self._deployment_paths.require_unchanged()
        if result_adopted is not True:
            raise LocalLauncherFailure("broker_cleanup_failed")
        receipt = self._read_adopted_cleanup_v1(query.outbox_ref)
        instance = self._instances.get(query.outbox_ref)
        if receipt is not None:
            instance = self._instance_from_record_v1(receipt.producer_record, query, container_id=receipt.container_id)
        elif instance is None:
            try:
                instance = self._recover_instance_v1(query)
            except LocalLauncherFailure:
                if self._producer_cleanup_already_complete_v1(query):
                    return None
                raise
        if instance is None and self._producer_cleanup_already_complete_v1(query):
            return None
        if (
            instance is None or instance.task_identity.attempt_count != query.attempt_count
            or instance.profile.task_type is not query.profile.task_type
            or query.bound_container_id != instance.container_id
            or query.launcher_invocation_ref != instance.launcher_invocation_ref
        ):
            raise LocalLauncherFailure("broker_cleanup_identity_missing")
        if receipt is None:
            self._require_producer_recovery_owner_v1(instance, allow_absent=True)
            original = self._load_verified_instance_input_v1(query, instance)
            context = json.loads(_task_files._read_root_file_v1(
                instance.producer_context_path or instance.input_directory / "producer-context.json",
                0o444, 65_536, deployment_paths=self._deployment_paths,
            ))
            record = json.loads(_task_files._read_root_file_v1(
                self._task_state_root / f"{query.outbox_ref}.json", 0o400, 65_536,
                deployment_paths=self._deployment_paths,
            ))
            receipt = _records.AdoptedCleanupV1(original, context, record, instance.container_id)
            _task_files._publish_create_new_v1(
                self._task_state_root / f"{query.outbox_ref}.cleanup.json", receipt.canonical_bytes, 0o400,
                deployment_paths=self._deployment_paths,
            )
        resolved = self._resolve_task_profile_v1(query.profile, receipt.task_input)
        if instance.evaluation is not None:
            instance.evaluation.close()
        if resolved.deletion_leaf == "application":
            self._require_application_task_lock_v1(allowed_outbox_ref=query.outbox_ref)
        if not self._remove_container_and_require_absent_v1(instance.container_id):
            raise LocalLauncherFailure("broker_cleanup_failed")
        _remove_task_runtime_files_v1(
            instance.input_path, instance.producer_context_path or instance.input_directory / "producer-context.json",
            instance.input_directory, instance.request_path, instance.result_directory,
            task_input=receipt.task_input,
            secret_directory=self._task_secret_root / query.outbox_ref, secret_ids=instance.secret_ids,
            secret_owner_uid=resolved.uid, secret_owner_gid=resolved.gid,
            produced_secret_directory=None, produced_secret_ids=(), keep_result=False,
            deployment_paths=self._deployment_paths,
        )
        if instance.action_code == QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value:
            _remove_revoked_writer_secret_v1(
                self._task_secret_root / _writer_secret_operation_ref_v1(receipt.task_input),
                deployment_paths=self._deployment_paths,
            )
        if query.profile.task_type in {
            OutboxTaskTypeV1.DELETION, OutboxTaskTypeV1.QDRANT_CONTROL,
        }:
            payload = receipt.task_input.task_input_object()
            setup_terminal = (
                query.profile.task_type is OutboxTaskTypeV1.QDRANT_CONTROL
                and payload.get("action_code") in {
                    QdrantControlActionV1.BUILD_COLLECTION_CREATE.value,
                    QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value,
                }
            )
            if ("server_governance_context" not in payload and "attempt_ref" in payload
                    and (setup_terminal or "terminal_reason_code" in payload)):
                # 回执清理只记录耐久事件；整轮结束后由数据库判断可执行后续，
                # 控制槽释放后统一唤醒。遗失响应仍由原 deletion timer 恢复。
                held = self._application_maintenance_lock
                if held is not None:
                    require_application_maintenance_lock_v1(
                        held, self._task_state_root, self._deployment_paths,
                    )
                _build_wake._publish_build_wake_marker_v1(
                    receipt.task_input.operation_ref,
                    state_root=self._task_state_root,
                    deployment_paths=self._deployment_paths,
                    locked_parent_descriptor=held.value if held is not None else None,
                )
        self._cleanup_producer_recovery_owner_v1(query.outbox_ref)
        _task_files._unlink_deployment_file_v1(
            self._task_state_root / f"{query.outbox_ref}.cleanup.json", missing_ok=True,
            deployment_paths=self._deployment_paths, durable=True,
        )
        self._instances.pop(query.outbox_ref, None)
        return self._observe_retired_build_v1(receipt.task_input)

    def read_build_wake_generation(self, operation_ref: str) -> int | None:
        """冻结本次构建处理开始时可见的最新清理事件。"""

        return _build_wake.read_build_wake_generation_v1(
            operation_ref, state_root=self._task_state_root, deployment_paths=self._deployment_paths,
        )

    def ack_build_wake(self, operation_ref: str, *, expected_generation: int | None) -> None:
        """仅供已绑定该构建操作的 broker 在权威终态回读后退休唤醒标记。"""

        _build_wake.ack_build_wake_marker_v1(
            operation_ref,
            expected_generation=expected_generation,
            state_root=self._task_state_root,
            deployment_paths=self._deployment_paths,
        )

    def defer_build_wake(self, operation_ref: str, *, expected_generation: int | None) -> None:
        """权威只读快照仍在途时有界延后本次可见的标记代次。"""

        _build_wake.defer_build_wake_marker_v1(
            operation_ref,
            expected_generation=expected_generation,
            state_root=self._task_state_root,
            deployment_paths=self._deployment_paths,
        )

    def _producer_cleanup_already_complete_v1(self, query: OneShotHostObservationQueryV1) -> bool:
        """响应丢失重试只在容器、labels 和全部可派生 runtime 均为空时成功。"""

        container_id = query.bound_container_id
        if (
            container_id is None
            or not is_full_docker_container_id_v1(container_id)
            or not _records._is_uuidv7_v1(query.outbox_ref)
            or not _records._is_uuidv7_v1(query.launcher_invocation_ref)
            or type(query.attempt_count) is not int
            or query.attempt_count <= 0
        ):
            return False
        owner_path = self._task_state_root / f"{query.outbox_ref}.json"
        sidecar_path = self._task_state_root / (
            query.outbox_ref + _PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1
        )
        fixed_paths = [
            owner_path,
            self._task_state_root / f"{query.outbox_ref}.cleanup.json",
            sidecar_path,
            self._producer_create_intent_path_v1(query.outbox_ref),
            self._task_input_root / query.outbox_ref,
            self._task_result_root / query.outbox_ref,
            self._task_secret_root / query.outbox_ref,
        ]
        try:
            resolved = (None if query.profile.task_type is OutboxTaskTypeV1.DELETION
                        else self._profile_resolver.resolve(query.profile))
            if resolved is not None:
                request_path = self._producer_request_path_v1(
                    query.outbox_ref, resolved, task_code=query.profile.task_type.value,
                )
                if request_path is not None:
                    fixed_paths.append(request_path.parent)
            by_parent: dict[Path, list[Path]] = {}
            for path in fixed_paths:
                by_parent.setdefault(path.parent, []).append(path)
            for paths in by_parent.values():
                with _task_files._open_runtime_cleanup_parent_v1(
                    paths[0], deployment_paths=self._deployment_paths,
                ) as (parent, _leaf):
                    for path in paths:
                        try:
                            os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        return False
                    # 同一固定父目录只同步一次，将响应丢失前的删除事实耐久化。
                    os.fsync(parent)
            if not self._docker_executor.is_container_absent(container_id):
                return False
            listed = self._run(
                (
                    str(self._docker),
                    "ps",
                    "--all",
                    "--no-trunc",
                    "--filter",
                    f"label=outbox_ref={query.outbox_ref}",
                    "--filter",
                    f"label=attempt_count={query.attempt_count}",
                    "--format",
                    "{{.ID}}",
                ),
                30,
                False,
            )
            return listed.returncode == 0 and listed.stdout == "" and listed.stderr == ""
        except (DockerExecutorFailure, LocalLauncherFailure, OSError, TypeError, ValueError):
            return False

    def supervise_after_client_exit(self) -> None:
        """持应用领取互斥到原任务监督结束；未知上下文保持，关闭本次进程持有的目录锁。"""
        try:
            self._supervise_owned_instances_v1()
        finally:
            self._release_application_lock_v1()

    def _supervise_owned_instances_v1(self) -> None:
        """不接收新任务；仅等到任务结束或 deadline 后停止精确实例并保留对账材料。"""

        from knowledge_base.adapters.execution.runtime_log_forwarder import forward_task_logs_v1

        with ExitStack() as logs:
            follows = {
                ref: logs.enter_context(forward_task_logs_v1(self._docker, instance.container_id, ref))
                for ref, instance in tuple(self._direct_instances.items())
            }
            self._wait_owned_instances_v1(follows)

    def _wait_owned_instances_v1(self, follows: Mapping[str, Thread | None]) -> None:
        """等待并核对原 owner 的真实退出，日志跟随的健康状态不参与业务结果裁决。"""

        self._deployment_paths.require_unchanged()

        for outbox_ref, instance in tuple(self._instances.items()):
            application_input = self._application_instance_input_v1(instance)
            while True:
                if instance.evaluation is not None and not instance.evaluation.finished.is_set():
                    if self._instance_deadline_state_v1(instance) is OneShotDeadlineStateV1.BEFORE_DEADLINE:
                        time.sleep(0.2)
                        continue
                    instance.evaluation.close()
                if application_input is None:
                    lifecycle, _started, _completed, _exit = self._inspect_lifecycle_v1(instance.container_id)
                else:
                    try:
                        lifecycle, _started, _completed, _exit = self._inspect_lifecycle_v1(
                            instance.container_id,
                            execution_docker=self._application_execution_docker_v1(application_input),
                        )
                    except (ValueError, LocalLauncherFailure):
                        if self._instance_deadline_state_v1(instance) is OneShotDeadlineStateV1.BEFORE_DEADLINE:
                            raise
                        # 超窗后只终止原 full CID；随后失败对账使用保留的原身份，不再执行维护。
                        lifecycle, _started, _completed, _exit = self._inspect_lifecycle_v1(instance.container_id)
                if lifecycle in {OneShotContainerLifecycleV1.EXITED, OneShotContainerLifecycleV1.ABSENT}:
                    break
                if instance.evaluation is not None and instance.evaluation.failure_code is not None:
                    # 准备失败的 created 容器没有进程可等待；保留原身份供对账，不空等完整评测预算。
                    raise LocalLauncherFailure(instance.evaluation.failure_code)
                if self._instance_deadline_state_v1(instance) is not OneShotDeadlineStateV1.BEFORE_DEADLINE:
                    self._require_producer_recovery_owner_v1(instance, allow_absent=False)
                    if not self._remove_container_and_require_absent_v1(instance.container_id):
                        raise LocalLauncherFailure("broker_cleanup_failed")
                    break
                if lifecycle is OneShotContainerLifecycleV1.CREATED:
                    if application_input is not None:
                        # 应用叶持锁等原窗口结束，由上面的共同规则精确终止原 full ID。
                        time.sleep(1)
                        continue
                    # 其他任务仍保留原输入和 owner，交原任务身份对账。
                    break
                time.sleep(1)
            # result 尚未由数据库采纳；input/context/request/Secret 都是下一
            # launcher 重放校验与 authoritative observer 的必需证据。
            if instance.evaluation is not None:
                instance.evaluation.close()
            self._instances.pop(outbox_ref, None)
        direct_failure: LocalLauncherFailure | None = None
        for operation_ref, direct_instance in tuple(self._direct_instances.items()):
            follow = follows[operation_ref]
            failure_code: str | None = None
            broker_cleaned = True
            lifecycle = OneShotContainerLifecycleV1.AMBIGUOUS
            while True:
                try:
                    lifecycle, _started, _completed, exit_code = self._inspect_lifecycle_v1(
                        direct_instance.container_id
                    )
                except LocalLauncherFailure as observation_error:
                    failure_code = observation_error.failure_code
                    if direct_failure is None:
                        direct_failure = observation_error
                    break
                try:
                    deadline_reached = (
                        _read_boot_id_v1(self._boot_id_file) != direct_instance.task_input.host_boot_id
                        or _records._require_uint64_v1(self._boottime_ns())
                        >= direct_instance.task_input.operation_deadline_boottime_ns
                    )
                except (OSError, ValueError):
                    deadline_reached = True
                if lifecycle is OneShotContainerLifecycleV1.EXITED:
                    diagnostic_failure = self._read_direct_worker_failure_v1(direct_instance.container_id)
                    if exit_code != 0:
                        failure_code = diagnostic_failure
                    break
                if lifecycle is OneShotContainerLifecycleV1.ABSENT:
                    failure_code = "direct_worker_exit_unverified"
                    break
                if direct_instance.content_task_broker is not None:
                    try:
                        broker_running = direct_instance.content_task_broker.is_running()
                    except LocalLauncherFailure as observation_error:
                        failure_code = observation_error.failure_code
                        if direct_failure is None:
                            direct_failure = observation_error
                        break
                    if not broker_running:
                        failure_code = "content_task_broker_exited"
                        break
                if deadline_reached:
                    failure_code = "direct_worker_deadline_exceeded"
                    break
                # 复用同一 full CID 的日志跟随线程等待退出提示。提示只触发下一次真实 inspect。
                if follow is None:
                    time.sleep(1)
                else:
                    follow.join(1)
                    if not follow.is_alive():
                        follow = None
            container_removed = lifecycle is OneShotContainerLifecycleV1.ABSENT
            if not container_removed:
                try:
                    container_removed = self._remove_container_and_require_absent_v1(direct_instance.container_id)
                except LocalLauncherFailure as error:
                    if direct_failure is None:
                        direct_failure = error
                if not container_removed and direct_failure is None:
                    direct_failure = LocalLauncherFailure("broker_cleanup_failed")
            try:
                self._close_content_task_broker_v1(
                    direct_instance.content_task_broker,
                    require_clean_exit=failure_code is None,
                )
            except LocalLauncherFailure as error:
                broker_cleaned = False
                if direct_failure is None:
                    direct_failure = error
            runtime_cleaned = False
            publication_required = failure_code is None and isinstance(
                direct_instance.task_input.authority_binding, KnowledgeBuildIdentityContextBindingV1
            )
            publication_verified = not publication_required
            if (
                container_removed
                and failure_code is None
                and broker_cleaned
                and direct_failure is None
                and isinstance(direct_instance.task_input.authority_binding, KnowledgeBuildIdentityContextBindingV1)
            ):
                from knowledge_base.adapters.filesystem.canonical_evidence import publish_canonical_evidence_v1

                try:
                    resolved = self._profile_resolver.resolve(direct_instance.profile)
                    publish_canonical_evidence_v1(
                        binding=direct_instance.task_input.authority_binding,
                        worker_owner=(resolved.uid, resolved.gid),
                        deployment_paths=self._deployment_paths,
                    )
                    publication_verified = True
                except (OSError, RuntimeError, TypeError, ValueError) as error:
                    publication_verified = False
                    if direct_failure is None:
                        direct_failure = LocalLauncherFailure("canonical_publication_unverified")
                        direct_failure.__cause__ = error
            if container_removed and publication_verified:
                try:
                    self._cleanup_direct_runtime_v1(
                        direct_instance.runtime_directory,
                        direct_instance.runtime_files,
                        remove_directory=True,
                        deployment_paths=self._deployment_paths,
                    )
                    runtime_cleaned = True
                except LocalLauncherFailure as error:
                    if direct_failure is None:
                        direct_failure = error
            if runtime_cleaned and broker_cleaned:
                try:
                    self._cleanup_direct_recovery_record_v1(
                        direct_instance.recovery_record_path,
                        direct_instance.recovery_container_id_path,
                        deployment_paths=self._deployment_paths,
                    )
                except LocalLauncherFailure as error:
                    if isinstance(error, _DirectRecoveryRecordCleanupFailureV1) and error.record_retired:
                        self._retire_direct_instance_v1(operation_ref, direct_instance)
                    if direct_failure is None:
                        direct_failure = error
                else:
                    try:
                        binding = direct_instance.task_input.authority_binding
                        if (publication_required and publication_verified
                                and isinstance(binding, KnowledgeBuildIdentityContextBindingV1)):
                            self._retire_empty_build_workspace_v1(binding.attempt_ref)
                    finally:
                        self._retire_direct_instance_v1(operation_ref, direct_instance)
            if failure_code is not None and direct_failure is None:
                direct_failure = LocalLauncherFailure(failure_code)
        if direct_failure is not None:
            raise direct_failure

    def _read_direct_worker_failure_v1(self, container_id: str) -> str:
        """在精确容器清理前读取固定诊断；日志缺失不改变实际失败或阻碍资源释放。"""
        failure = "direct_worker_failed"
        try:
            result = self._run((str(self._docker), "logs", "--tail", "20", container_id), 5, False)
        except (LocalLauncherFailure, OSError):
            return failure
        if result.returncode or len(result.stdout) + len(result.stderr) > 65536:
            return failure
        for line in (result.stdout + "\n" + result.stderr).splitlines():
            try:
                value = loads_strict_json(line)
            except ValueError:
                continue
            if (is_task_failure_receipt_v1(value)
                    and re.fullmatch(r"[a-z][a-z0-9_]{0,127}", value["failure_code"])):
                failure = value["failure_code"]
            elif is_failure_location_record_v1(value):
                with suppress(Exception):
                    sys.stderr.write(json.dumps(value) + "\n")
        return failure

    def _retire_direct_instance_v1(
        self,
        operation_ref: str,
        instance: _DirectEngineInstanceV1,
    ) -> None:
        """先撤销内存 owner，再以 finally 释放同一幂等 FD guard。"""

        try:
            self._direct_instances.pop(operation_ref, None)
        finally:
            # 即使异步 BaseException 落在 dict.pop 边界，也只在实例确已
            # 脱离注册表时释放锁；仍在表中则由下一次监督继续负责。
            if (
                self._direct_instances.get(operation_ref) is not instance
                and instance.recovery_lock is not None
            ):
                instance.recovery_lock.close()
                instance.recovery_lock = None

    def _resolve_task_profile_v1(
        self, profile: OneShotProducerProfileV1, task_input: OneShotTaskInputV1,
    ) -> _profiles.ResolvedProducerV1:
        """以原任务选择已包含在父摘要中的清理叶；其他任务保留原唯一配置。"""
        if profile.task_type is OutboxTaskTypeV1.DELETION:
            return self._profile_resolver.resolve(profile, deletion_leaf=deletion_profile_leaf_v1(task_input))
        return self._profile_resolver.resolve(profile)

    def _application_identity_v1(self) -> tuple[int, int]:
        """账户只能取自当前已核对安装，业务载荷和恢复账本不能选择宿主 UID。"""
        with open_application_runtime_binding_v1(self._deployment_paths) as binding:
            return binding.execution_identity

    def _is_application_record_v1(self, record: Mapping[str, object]) -> bool:
        """非 root 空 Secret 删除账本均按应用债务保留；执行时再核安装账户，不能因改绑漏掉旧任务。"""
        uid, gid = record.get("producer_uid"), record.get("producer_gid")
        return type(uid) is int and uid > 0 and type(gid) is int and gid > 0 and record.get("secret_ids") == []

    def _resolve_instance_profile_v1(self, instance: _EngineInstanceV1) -> _profiles.ResolvedProducerV1:
        """清理原输入前复核其完整身份并选取原叶，不以相同空 Secret 集混用应用与本地权限。"""
        if instance.profile.task_type is OutboxTaskTypeV1.DELETION:
            original = _read_stored_task_input_v1(instance.input_path, deployment_paths=self._deployment_paths)
            if _records.EngineTaskIdentityV1.from_task_input(original) != instance.task_identity:
                raise LocalLauncherFailure("broker_task_input_identity_mismatch")
            leaf = deletion_profile_leaf_v1(original)
            resolved = self._profile_resolver.resolve(instance.profile, deletion_leaf=leaf)
        else:
            resolved = self._profile_resolver.resolve(instance.profile)
        # 实例只持有创建时或同合同恢复后已核验的 producer 实际镜像。
        return replace(resolved, image_reference=instance.image_reference)

    def _is_prior_project_image_v1(self, profile: OneShotProducerProfileV1, image_reference: str) -> bool:
        """只识别项目派生镜像升级，不改变固定组件原有的 create-intent 恢复路径。"""
        if image_reference == self._project_image_reference:
            return False
        identity = _profiles._mapping_v1(
            json.loads(profile.locked_profile_canonical_bytes), "producer_artifact_identity"
        )
        return (identity.get("identity_kind") == "derived_binding"
                and identity.get("identity_code") == "knowledge-project-service-image-digest")

    def _resolve_record_profile_v1(
        self, profile: OneShotProducerProfileV1, record: Mapping[str, object],
    ) -> _profiles.ResolvedProducerV1:
        """从已验证 root 恢复账本选择精确回收配置，并复核对应 UID/GID。"""
        if profile.task_type is not OutboxTaskTypeV1.DELETION:
            resolved = self._profile_resolver.resolve(profile)
        else:
            application_uid = (
                self._application_identity_v1()[0] if self._is_application_record_v1(record) else RUNTIME_UID
            )
            leaf = _deletion_leaf_from_secret_ids_v1(
                _records._recovery_identifier_tuple_v1(record, "secret_ids"), producer_uid=record.get("producer_uid"),
                application_uid=application_uid,
            )
            resolved = self._profile_resolver.resolve(profile, deletion_leaf=leaf)
            if (record.get("producer_uid"), record.get("producer_gid")) != (resolved.uid, resolved.gid):
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        original_image = _records._record_text_v1(record, "image_reference")
        if original_image != resolved.image_reference:
            if not self._is_prior_project_image_v1(profile, original_image):
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
            # 当前合同仍须逐项匹配原 owner；这里只分离实际 producer 镜像与新 observer 镜像。
            resolved = replace(resolved, image_reference=original_image)
        return resolved

    def _verify_observation_capability_v1(self, profile: OneShotProducerProfileV1) -> None:
        """核对读取旧运行及回收所需的 Docker、四个 runtime 根、tmpfs 和当前 boot_id。"""

        try:
            executable = os.lstat(self._docker)
            if (
                not stat.S_ISREG(executable.st_mode)
                or executable.st_uid != 0
                or executable.st_gid != 0
                or executable.st_mode & 0o022
                or not executable.st_mode & 0o111
            ):
                raise OSError("docker identity")
            for root in (
                self._task_input_root,
                self._task_result_root,
                self._task_state_root,
                self._task_secret_root,
            ):
                _task_files._require_root_directory_v1(root, mode=0o700)
            _require_root_tmpfs_mount_v1(
                self._task_secret_root,
                mountinfo_file=self._proc_root / "self" / "mountinfo",
            )
            _read_boot_id_v1(self._boot_id_file)
        except (OSError, ValueError) as error:
            raise LocalLauncherFailure(f"task_host_capability_unavailable:{profile.task_type.value}") from error

    def _verify_engine_capability_v1(self, profile: OneShotProducerProfileV1) -> None:
        """新生产者在共用宿主能力之外核启动凭据；独立观察器启动时仍执行自己的完整检查。"""
        self._verify_observation_capability_v1(profile)
        try:
            _task_files._require_root_directory_v1(self._static_secret_root, mode=0o700)
            if profile.task_type is OutboxTaskTypeV1.QDRANT_CONTROL:
                management_key = bytearray(
                    _task_files._read_root_file_v1(
                        self._static_secret_root / _profiles._QDRANT_MANAGEMENT_SECRET_ID,
                        0o400,
                        _MAXIMUM_QDRANT_SECRET_BYTES,
                        deployment_paths=self._deployment_paths,
                    )
                )
                try:
                    _require_ascii_secret_line_v1(management_key)
                finally:
                    management_key[:] = b"\x00" * len(management_key)
            elif profile.task_type is OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER:
                _task_files._read_root_file_v1(
                    self._static_secret_root / "postgres_import_build_service_credentials",
                    0o400,
                    65_536,
                    deployment_paths=self._deployment_paths,
                )
        except (OSError, ValueError) as error:
            raise LocalLauncherFailure(f"task_host_capability_unavailable:{profile.task_type.value}") from error

    def _verify_image_v1(self, image_reference: str) -> None:
        """只读核对本机 Image ID、OS、架构与锁定的精确 RepoDigest。"""

        result = self._run((str(self._docker), "image", "inspect", image_reference), 30, False)
        if result.returncode != 0:
            raise LocalLauncherFailure("task_producer_artifact_unavailable")
        try:
            lock = LocalLinuxAmd64ImageLockV1(
                immutable_reference=image_reference,
                linux_amd64_manifest_digest=image_reference.rpartition("@")[2],
            )
            verify_local_linux_amd64_image_v1(lock, result.stdout)
        except ContainerImageIdentityError:
            raise LocalLauncherFailure("task_producer_artifact_unavailable") from None

    def _write_task_input_file_v1(self, task_input: OneShotTaskInputV1) -> tuple[Path, Path]:
        """以 root create-new 0444 写入并重开核对 broker 已验证输入。"""

        directory = self._task_input_root / task_input.outbox_ref
        path = directory / "input.json"
        _task_files._mkdir_exact_v1(
            directory,
            0o700,
            deployment_paths=self._deployment_paths,
        )
        _task_files._write_create_new_v1(
            path,
            task_input.canonical_bytes,
            0o444,
            deployment_paths=self._deployment_paths,
        )
        if not hmac.compare_digest(
            _task_files._read_root_file_v1(path, 0o444, 1_048_576, deployment_paths=self._deployment_paths),
            task_input.canonical_bytes,
        ):
            raise LocalLauncherFailure("broker_runtime_file_identity_invalid")
        return path, directory

    def _write_producer_context_file_v1(
        self,
        task_input: OneShotTaskInputV1,
        profile: OneShotProducerProfileV1,
        resolved: _profiles.ResolvedProducerV1,
        *,
        deletion_target: Mapping[str, object] | None = None,
        deletion_lifecycle: Mapping[str, object] | None = None,
        application_context: Mapping[str, object] | None = None,
    ) -> Path:
        """由宿主写入 producer 结果所需制品身份，worker 不从标签、环境或镜像 tag 猜测。"""

        path = self._task_input_root / task_input.outbox_ref / "producer-context.json"
        payload = canonical_json_bytes_v1(
            {
                "schema_version": 1,
                "producer_artifact_digest": profile.producer_artifact_digest,
                "producer_profile_digest": profile.producer_profile_digest,
                "task_result_profile_id": profile.task_result_profile_id,
                **(
                    {"deletion_target": deletion_target, "deletion_host_lifecycle": deletion_lifecycle}
                    if resolved.deletion_leaf == "local"
                    else {"postgres_endpoints": _profiles._postgres_deletion_endpoints_v1(resolved).to_json_object()}
                    if resolved.deletion_leaf == "postgres"
                    else dict(application_context or {})
                    if resolved.deletion_leaf == "application"
                    else _access_change_context_v1(task_input, resolved)
                    if resolved.sftp_binding is not None
                    else {} if profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION
                    else {"qdrant_upstream": _qdrant_upstream_binding_v1(resolved)}
                ),
            }
        )
        _task_files._write_create_new_v1(
            path,
            payload,
            0o444,
            deployment_paths=self._deployment_paths,
        )
        if not hmac.compare_digest(
            _task_files._read_root_file_v1(path, 0o444, 65_536, deployment_paths=self._deployment_paths), payload
        ):
            raise LocalLauncherFailure("broker_runtime_file_identity_invalid")
        return path

    def _create_producer_result_directory_v1(
        self,
        task_input: OneShotTaskInputV1,
        resolved: _profiles.ResolvedProducerV1,
    ) -> Path:
        """创建唯一 producer 结果目录并只把该目录写权交给固定 producer UID/GID。"""

        directory = self._task_result_root / task_input.outbox_ref
        _task_files._mkdir_exact_v1(
            directory,
            0o700,
            deployment_paths=self._deployment_paths,
        )
        if task_input.task_code != OutboxTaskTypeV1.RELEASE_EVALUATION.value:
            os.chown(directory, resolved.uid, resolved.gid)
        return directory

    def _write_registered_request_file_v1(
        self,
        task_input: OneShotTaskInputV1,
        resolved: _profiles.ResolvedProducerV1,
    ) -> Path | None:
        """仅当冻结 profile 登记 request_mount 时写 nested task_input 的规范固定字段集。"""

        request = resolved.request_mount
        if request is None:
            return None
        values = _placeholder_values_v1(task_input)
        source_text = request.get("host_source")
        target_text = request.get("container_target")
        if (
            not isinstance(source_text, str)
            or not isinstance(target_text, str)
            or request.get("read_only") is not True
            or not target_text.startswith("/")
        ):
            raise LocalLauncherFailure("task_request_mount_invalid")
        source = self._deployment_paths.host_path(Path(_resolve_mount_path_v1(source_text, values)))
        _task_files._mkdir_exact_v1(
            source.parent,
            0o700,
            deployment_paths=self._deployment_paths,
        )
        payload = canonical_json_bytes_v1(task_input.task_input_object())
        _task_files._write_create_new_v1(
            source,
            payload,
            0o444,
            deployment_paths=self._deployment_paths,
        )
        if not hmac.compare_digest(
            _task_files._read_root_file_v1(source, 0o444, 1_048_576, deployment_paths=self._deployment_paths), payload
        ):
            raise LocalLauncherFailure("broker_runtime_file_identity_invalid")
        return source

    def _producer_request_path_v1(
        self,
        outbox_ref: str,
        resolved: _profiles.ResolvedProducerV1,
        *,
        task_code: str,
    ) -> Path | None:
        """把唯一冻结 request mount 收窄为可由 owner 身份重新派生的路径。"""

        request = resolved.request_mount
        if request is None:
            return None
        source = request.get("host_source")
        if not isinstance(source, str):
            raise LocalLauncherFailure("task_request_mount_invalid")
        expected = (
            self._task_input_root.parent
            / _request_directory_name_v1(task_code)
            / outbox_ref
            / "request.json"
        )
        try:
            actual = self._deployment_paths.host_path(
                Path(_resolve_mount_path_v1(source, MappingProxyType({"outbox_ref": outbox_ref})))
            )
        except LocalLauncherFailure:
            raise LocalLauncherFailure("task_request_mount_invalid") from None
        if actual != expected:
            raise LocalLauncherFailure("task_request_mount_invalid")
        return expected

    def _require_producer_runtime_absent_v1(
        self,
        task_identity: _records.EngineTaskIdentityV1,
        *,
        request_path: Path | None,
        produced_secret_directory: Path | None,
    ) -> None:
        """owner 发布前只读证明全部计划 create-new 名称尚不存在。"""

        paths = [
            self._task_input_root / task_identity.outbox_ref,
            self._task_result_root / task_identity.outbox_ref,
            self._task_secret_root / task_identity.outbox_ref,
        ]
        if request_path is not None:
            paths.append(request_path.parent)
        if produced_secret_directory is not None:
            paths.append(produced_secret_directory)
        for path in paths:
            try:
                os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError:
                raise LocalLauncherFailure("broker_runtime_file_identity_invalid") from None
            raise LocalLauncherFailure("broker_runtime_path_exists")

    def _copy_consumed_secret_files_v1(
        self,
        task_input: OneShotTaskInputV1 | TaskDiagnosticRequestV1,
        resolved: _profiles.ResolvedProducerV1,
        *,
        diagnostic_ref: str | None = None,
    ) -> tuple[Path, ...]:
        """从 root 静态源复制本任务私有 Secret，不把管理密钥交给 kbctl。"""

        if not resolved.consumed_secret_profiles:
            return ()
        if diagnostic_ref is not None and (
            not isinstance(task_input, TaskDiagnosticRequestV1)
            or _records._AUTHORITATIVE_OBSERVER_REF_V1.fullmatch(diagnostic_ref) is None
        ):
            raise LocalLauncherFailure("task_diagnostic_secret_identity_invalid")
        directory = self._task_secret_root / (
            task_input.outbox_ref
            if diagnostic_ref is None
            else f".qdrant-observe-{task_input.outbox_ref}-{diagnostic_ref}"
        )
        _task_files._mkdir_exact_v1(
            directory,
            0o700,
            deployment_paths=self._deployment_paths,
        )
        copied_secret_paths: list[Path] = []
        try:
            for profile in resolved.consumed_secret_profiles:
                raw = self._read_consumed_static_secret_v1(profile, resolved)
                target = directory / profile.secret_id
                try:
                    _task_files._write_create_new_v1(
                        target,
                        bytes(raw),
                        _secret_file_mode_v1(profile.secret_id),
                        deployment_paths=self._deployment_paths,
                    )
                    copied_secret_paths.append(target)
                    os.chown(target, resolved.uid, resolved.gid)
                    _require_secret_file_v1(
                        target,
                        owner_uid=resolved.uid,
                        owner_gid=resolved.gid,
                        mode=_secret_file_mode_v1(profile.secret_id),
                    )
                finally:
                    raw[:] = b"\x00" * len(raw)
            return tuple(copied_secret_paths)
        except BaseException:
            _cleanup_secret_directory_v1(
                directory,
                secret_ids=tuple(path.name for path in copied_secret_paths),
                owner_uid=resolved.uid,
                owner_gid=resolved.gid,
                deployment_paths=self._deployment_paths,
            )
            raise

    def _read_consumed_static_secret_v1(
        self, profile: _profiles.ResolvedSecretFileV1, resolved: _profiles.ResolvedProducerV1,
    ) -> bytearray:
        """预检和交付共用固定来源与文件身份；仅无认证模型允许空凭据。"""
        source = self._deployment_paths.host_path(Path(profile.host_path))
        if (profile.storage_class != "host_static" or source.parent != self._static_secret_root
                or source.name != profile.secret_id):
            raise LocalLauncherFailure("task_secret_capability_unavailable")
        _task_files._verify_root_anchored_mount_source_v1(source, deployment_paths=self._deployment_paths)
        raw = bytearray(_task_files._read_root_file_v1(
            source, _secret_file_mode_v1(profile.secret_id), _MAXIMUM_QDRANT_SECRET_BYTES,
            deployment_paths=self._deployment_paths,
            allow_empty=profile.secret_id == TASK_MODEL_CREDENTIAL_ID,
        ))
        try:
            _require_registered_secret_bytes_v1(raw, profile=profile, sftp_binding=resolved.sftp_binding)
            if profile.secret_id == APPLICATION_EVALUATION_POSTGRES_SECRET_ID:
                require_registered_evaluation_postgres_secret(self._deployment_paths, bytes(raw))
        except BaseException:
            raw[:] = b"\x00" * len(raw)
            raise
        return raw

    def _create_produced_secret_directory_v1(
        self,
        task_input: OneShotTaskInputV1,
        resolved: _profiles.ResolvedProducerV1,
    ) -> Path | None:
        """只为两个签发动作建立 UID10033 可 create-new 的精确 operation 目录。"""

        directory = _produced_secret_directory_v1(
            task_input,
            resolved,
            task_secret_root=self._task_secret_root,
        )
        if directory is None:
            return None
        _task_files._mkdir_exact_v1(
            directory,
            0o700,
            deployment_paths=self._deployment_paths,
        )
        os.chown(directory, resolved.uid, resolved.gid)
        _require_directory_v1(
            directory,
            owner_uid=resolved.uid,
            owner_gid=resolved.gid,
            mode=0o700,
        )
        return directory

    def _copy_probe_secret_file_v1(
        self,
        *,
        source: Path,
        source_uid: int,
        source_gid: int,
        target: Path,
        producer_uid: int,
        producer_gid: int,
    ) -> Path:
        """在 root tmpfs 内复制既有短期 token，仅供 UID10033 做一次真实权限探针。"""

        raw = bytearray(
            _task_files._read_owned_file_v1(
                source,
                owner_uid=source_uid,
                owner_gid=source_gid,
                mode=0o400,
                maximum_bytes=_MAXIMUM_QDRANT_SECRET_BYTES,
                deployment_paths=self._deployment_paths,
            )
        )
        created = False
        try:
            _require_ascii_secret_line_v1(raw)
            _task_files._write_create_new_v1(
                target,
                bytes(raw),
                0o400,
                deployment_paths=self._deployment_paths,
            )
            created = True
            os.chown(target, producer_uid, producer_gid)
            _require_secret_file_v1(
                target,
                owner_uid=producer_uid,
                owner_gid=producer_gid,
            )
            return target
        except BaseException:
            if created:
                _task_files._unlink_deployment_file_v1(target, missing_ok=True, deployment_paths=self._deployment_paths)
            raise
        finally:
            raw[:] = b"\x00" * len(raw)

    def _write_qdrant_observer_token_file_v1(
        self,
        task_input: OneShotTaskInputV1 | TaskDiagnosticRequestV1,
        *,
        resolved: _profiles.ResolvedProducerV1,
        diagnostic_ref: str | None = None,
    ) -> Path:
        """由宿主管理密钥签发 60 秒只读 JWT；observer 永不挂载管理密钥。"""

        payload = task_input.task_input_object()
        action_code = payload.get("action_code")
        collection_ref = payload.get("collection_ref")
        match = RETRIEVAL_COLLECTION.fullmatch(collection_ref) if isinstance(collection_ref, str) else None
        if action_code not in {action.value for action in QdrantControlActionV1} or match is None:
            raise LocalLauncherFailure("task_authoritative_observation_identity_mismatch")
        access = [{"collection": collection_ref, "access": "r"}]
        if action_code in {
            QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value,
            QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value,
        }:
            marker_collection = credential_collection_ref(match["space"])
            access.append({"collection": marker_collection, "access": "r"})
        management_key = bytearray(
            _task_files._read_root_file_v1(
                self._static_secret_root / _profiles._QDRANT_MANAGEMENT_SECRET_ID,
                0o400,
                _MAXIMUM_QDRANT_SECRET_BYTES,
                deployment_paths=self._deployment_paths,
            )
        )
        stem = task_input.outbox_ref
        if diagnostic_ref is not None:
            if not isinstance(task_input, TaskDiagnosticRequestV1) or _records._AUTHORITATIVE_OBSERVER_REF_V1.fullmatch(
                diagnostic_ref
            ) is None:
                raise LocalLauncherFailure("task_diagnostic_input_mismatch")
            stem = f".qdrant-observe-{task_input.outbox_ref}-{diagnostic_ref}"
        target = self._task_secret_root / stem / _QDRANT_OBSERVER_SECRET_ID
        created = False
        try:
            _require_ascii_secret_line_v1(management_key)
            header = _base64url_bytes_v1(canonical_json_bytes_v1({"alg": "HS256", "typ": "JWT"}))
            claims = _base64url_bytes_v1(
                canonical_json_bytes_v1(
                    {
                        "sub": "authoritative-observer:" + task_input.outbox_ref,
                        "exp": int(_records._require_utc_v1(self._clock()).timestamp()) + 60,
                        "access": access,
                    }
                )
            )
            signing_input = header + b"." + claims
            signature = base64.urlsafe_b64encode(
                hmac.new(bytes(management_key), signing_input, "sha256").digest()
            ).rstrip(b"=")
            token = signing_input + b"." + signature
            _task_files._write_create_new_v1(
                target,
                token,
                0o400,
                deployment_paths=self._deployment_paths,
            )
            created = True
            os.chown(target, resolved.uid, resolved.gid)
            _require_secret_file_v1(target, owner_uid=resolved.uid, owner_gid=resolved.gid)
            return target
        except BaseException:
            if created:
                _task_files._unlink_deployment_file_v1(target, missing_ok=True, deployment_paths=self._deployment_paths)
            raise
        finally:
            management_key[:] = b"\x00" * len(management_key)

    def _finalize_qdrant_secret_transition_v1(self, instance: _EngineInstanceV1) -> None:
        """容器结束后验证 JWT 与任务绑定，再交给冻结消费者或执行本地撤销。"""

        task_input = _read_stored_task_input_v1(instance.input_path, deployment_paths=self._deployment_paths)
        payload = task_input.task_input_object()
        action_value = payload.get("action_code")
        action_code = action_value if isinstance(action_value, str) else ""
        if action_code == QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value:
            # 旧 token 必须留到独立 observer 完成真实 negative probe；仅 producer
            # producer 结果或退出码不能授权宿主提前删除验证材料。
            return
        transition = {
            QdrantControlActionV1.SNAPSHOT_CREDENTIAL_ISSUE.value: (
                _profiles._QDRANT_SNAPSHOT_SECRET_ID,
                QDRANT_SNAPSHOT_TASK_UID_V1,
                QDRANT_SNAPSHOT_TASK_GID_V1,
            ),
            QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value: (
                _profiles._QDRANT_WRITER_SECRET_ID,
                IMPORT_BUILD_WORKER_UID_V1,
                IMPORT_BUILD_WORKER_GID_V1,
            ),
        }.get(action_code)
        if transition is None:
            return
        directory = instance.produced_secret_directory
        if directory is None:
            raise LocalLauncherFailure("task_produced_secret_invalid")
        secret_id, consumer_uid, consumer_gid = transition
        if instance.produced_secret_ids.count(secret_id) != 1:
            raise LocalLauncherFailure("task_produced_secret_invalid")
        resolved = self._resolve_instance_profile_v1(instance)
        producer_owner = (resolved.uid, resolved.gid)
        _require_directory_owner_pairs_v1(
            directory,
            owner_pairs=frozenset({(0, 0), producer_owner}),
            mode=0o700,
        )
        try:
            if os.listdir(directory) != [secret_id]:
                raise OSError("produced secret member set")
            management_key = bytearray(
                _task_files._read_root_file_v1(
                    self._static_secret_root / _profiles._QDRANT_MANAGEMENT_SECRET_ID,
                    0o400,
                    _MAXIMUM_QDRANT_SECRET_BYTES,
                    deployment_paths=self._deployment_paths,
                )
            )
            try:
                _require_ascii_secret_line_v1(management_key)
                _handoff_qdrant_secret_v1(
                    directory / secret_id,
                    producer_uid=resolved.uid,
                    producer_gid=resolved.gid,
                    consumer_uid=consumer_uid,
                    consumer_gid=consumer_gid,
                    management_key=management_key,
                    action_code=str(action_code),
                    payload=payload,
                )
            finally:
                management_key[:] = b"\x00" * len(management_key)
            os.chown(directory, 0, 0)
            _require_directory_v1(directory, owner_uid=0, owner_gid=0, mode=0o700)
        except (OSError, QdrantCredentialError, TypeError, ValueError):
            raise LocalLauncherFailure("task_produced_secret_invalid") from None

    def _docker_container_spec_v1(
        self,
        spec: OneShotHostLaunchSpecV1 | OneShotDirectHostLaunchSpecV1,
        resolved: _profiles.ResolvedProducerV1,
        mounts: Sequence[tuple[Path, str, bool]],
    ) -> DockerContainerSpecV1:
        """将业务 profile 收窄为不解释任务语义的 Docker 执行规格。"""

        label_fields = (
            DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1
            if isinstance(spec, OneShotDirectHostLaunchSpecV1)
            else ONE_SHOT_SERVER_LABEL_FIELDS_V1
        )
        if set(spec.server_labels) != label_fields:
            raise LocalLauncherFailure("broker_server_label_contract_invalid")
        try:
            docker_mounts = tuple(
                DockerBindMountV1(source=source, target=target, writable=writable)
                for source, target, writable in mounts
            )
        except (TypeError, ValueError):
            raise LocalLauncherFailure("task_mount_capability_invalid") from None
        try:
            return DockerContainerSpecV1(
                image_reference=resolved.image_reference,
                entrypoint=resolved.entrypoint,
                uid=resolved.uid,
                gid=resolved.gid,
                cpu_limit=resolved.cpu_limit,
                memory_limit=resolved.memory_limit,
                pids_limit=resolved.pids_limit,
                tmpfs_mounts=resolved.tmpfs_mounts,
                labels=spec.server_labels,
                managed_label_fields=label_fields,
                mounts=docker_mounts,
                environment=(("NVIDIA_VISIBLE_DEVICES", "void"), *resolved.environment),
                single_environment_keys=frozenset({"NVIDIA_VISIBLE_DEVICES"}),
                forbidden_environment_keys=(_profiles._RESERVED_GPU_ENVIRONMENT_KEYS - {"NVIDIA_VISIBLE_DEVICES"}),
                network_plan=_network_plan_for_spec_v1(spec, resolved),
                added_capabilities=resolved.added_capabilities,
            )
        except (TypeError, ValueError):
            raise LocalLauncherFailure("broker_container_profile_mismatch") from None

    def _create_command_v1(
        self,
        spec: OneShotHostLaunchSpecV1 | OneShotDirectHostLaunchSpecV1,
        resolved: _profiles.ResolvedProducerV1,
        mounts: Sequence[tuple[Path, str, bool]],
    ) -> tuple[str, ...]:
        """生成无名称、无端口、无 Docker socket 的固定 `docker create` argv。"""

        docker_spec = self._docker_container_spec_v1(spec, resolved, mounts)
        try:
            self._docker_executor.require_image_volume_targets_covered(docker_spec)
            if spec.profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION:
                return evaluation_create_command_v1(self._docker_executor, docker_spec)
            return self._docker_executor.create_command(docker_spec)
        except DockerExecutorFailure as error:
            raise _local_docker_failure_v1(error) from None

    def _connect_secondary_networks_v1(
        self,
        container_id: str,
        network_plan: DockerNetworkPlanV1,
    ) -> None:
        """沿 create 的同一网络计划附加后续网络；无网络任务不产生连接动作。"""

        try:
            self._docker_executor.connect_secondary_networks(
                container_id,
                network_plan,
            )
        except DockerExecutorFailure as error:
            raise _local_docker_failure_v1(error) from None
        except (TypeError, ValueError):
            raise LocalLauncherFailure("broker_container_profile_mismatch") from None

    def _start_container_v1(self, container_id: str) -> None:
        """启动一个已完成 profile 回读的完整容器 ID。"""

        try:
            self._docker_executor.start(container_id)
        except DockerExecutorFailure as error:
            raise _local_docker_failure_v1(error) from None

    def _verify_created_v1(
        self,
        container_id: str,
        spec: OneShotHostLaunchSpecV1 | OneShotDirectHostLaunchSpecV1,
        resolved: _profiles.ResolvedProducerV1,
        mounts: Sequence[tuple[Path, str, bool]],
        *,
        expected_network_addresses: Sequence[tuple[str, str]] | None = None,
        execution_docker: PosixBoundedDockerExecutorV1 | None = None,
    ) -> None:
        """启动前重新读取并核对完整 ID、profile、labels、挂载和首网络。"""

        docker_spec = self._docker_container_spec_v1(spec, resolved, mounts)
        try:
            selected_network_addresses = (
                _network_addresses_for_spec_v1(spec, resolved)
                if expected_network_addresses is None
                else tuple(expected_network_addresses)
            )
            (self._docker_executor if execution_docker is None else execution_docker).verify_created(
                container_id,
                docker_spec,
                expected_network_plan=_network_plan_for_spec_v1(spec, resolved, addresses=selected_network_addresses),
            )
        except DockerExecutorFailure as error:
            if error.failure_code != "container_profile_mismatch":
                raise _local_docker_failure_v1(error) from None
            raise LocalLauncherFailure("broker_container_profile_mismatch") from None
        except (TypeError, ValueError):
            raise LocalLauncherFailure("broker_container_profile_mismatch") from None

    def _remove_container_and_require_absent_v1(self, container_id: str) -> bool:
        """删除完整容器 ID 后以成功的精确清单读取证明资源确实不存在。"""

        try:
            return self._docker_executor.remove_and_require_absent(container_id)
        except DockerExecutorFailure as error:
            raise _local_docker_failure_v1(error) from None

    def _recover_nested_content_task_container_v1(
        self,
        owner: ContentTaskBrokerNestedContainerOwnerV1,
        bind_container_id: Callable[[str], ContentTaskBrokerNestedContainerOwnerV1],
    ) -> None:
        """只凭已接管 direct 主账本下的精确 nested owner 删除一个容器。"""

        if not isinstance(owner, ContentTaskBrokerNestedContainerOwnerV1):
            raise LocalLauncherFailure("content_task_broker_cleanup_failed")
        try:
            container_id = owner.container_id
            if container_id is None:
                candidates = self._docker_executor.find_owned_container_ids(
                    image_reference=owner.image_reference,
                    labels=owner.labels,
                )
                # create 调用可能已由 daemon 接收但尚未进入清单；空结果不能
                # 证明不存在，必须保留 owner/direct 主账本供后续精确重试。
                if len(candidates) != 1:
                    raise LocalLauncherFailure("content_task_broker_cleanup_failed")
                container_id = candidates[0]
                owner = bind_container_id(container_id)
                if owner.container_id != container_id:
                    raise LocalLauncherFailure("content_task_broker_cleanup_failed")
            try:
                self._docker_executor.verify_owned_container_identity(
                    container_id,
                    image_reference=owner.image_reference,
                    labels=owner.labels,
                    exclusive_label_namespaces=LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1,
                    inherited_image_label_fields=LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1,
                )
            except DockerExecutorFailure as error:
                # 上次已完成 rm、仅 owner 退休前崩溃时 inspect 必然 not-found；
                # 只有独立 full-ID 精确空清单可把该状态判为已恢复。
                if (
                    error.failure_code == "container_owner_lookup_unavailable"
                    and self._docker_executor.is_container_absent(container_id)
                ):
                    return
                raise
            if not self._docker_executor.remove_and_require_absent(container_id):
                raise LocalLauncherFailure("content_task_broker_cleanup_failed")
        except DockerExecutorFailure as error:
            raise LocalLauncherFailure("content_task_broker_cleanup_failed") from error

    def _write_recovery_record_v1(
        self,
        task: _records.EngineTaskIdentityV1,
        profile: OneShotProducerProfileV1,
        *,
        resolved: _profiles.ResolvedProducerV1,
        launcher_invocation_ref: str,
        action_code: str | None,
        secret_ids: tuple[str, ...],
        produced_secret_ids: tuple[str, ...],
        has_produced_secret_directory: bool,
        has_request_file: bool,
    ) -> None:
        """在 Docker create 前原子发布唯一 producer owner record。"""

        _task_files._mkdir_exact_v1(
            self._task_state_root,
            0o700,
            allow_existing=True,
            deployment_paths=self._deployment_paths,
        )
        _task_files._publish_create_new_v1(
            self._task_state_root / f"{task.outbox_ref}.json",
            _records.producer_recovery_record_bytes_v1(
                task,
                profile,
                image_reference=resolved.image_reference, producer_uid=resolved.uid, producer_gid=resolved.gid,
                launcher_invocation_ref=launcher_invocation_ref,
                action_code=action_code,
                secret_ids=secret_ids,
                produced_secret_ids=produced_secret_ids,
                has_produced_secret_directory=has_produced_secret_directory,
                has_request_file=has_request_file,
            ),
            0o400,
            deployment_paths=self._deployment_paths,
        )

    def _publish_producer_container_id_v1(self, outbox_ref: str, container_id: str) -> None:
        """把 producer full ID 以独立 sidecar 原子绑定到既有 owner。"""

        path = self._task_state_root / f"{outbox_ref}{_PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1}"
        _task_files._publish_create_new_v1(
            path,
            (container_id + "\n").encode("ascii"),
            0o400,
            deployment_paths=self._deployment_paths,
        )
        self._require_bound_direct_recovery_container_id_v1(path, container_id, deployment_paths=self._deployment_paths)

    def _producer_create_intent_path_v1(self, outbox_ref: str) -> Path:
        """由 outbox 身份派生唯一 create-intent 名称，不接受自由路径。"""

        if not _records._is_uuidv7_v1(outbox_ref):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        return self._task_state_root / f"{outbox_ref}{_PRODUCER_CREATE_INTENT_SUFFIX_V1}"

    @staticmethod
    def _producer_create_intent_bytes_v1(outbox_ref: str) -> bytes:
        """形成不含运行参数的最小 Docker create 调用意图。"""

        if not _records._is_uuidv7_v1(outbox_ref):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        return canonical_json_bytes_v1(
            {
                "schema_version": 1,
                "intent_kind": "regular_producer_docker_create",
                "outbox_ref": outbox_ref,
            }
        )

    def _publish_producer_create_intent_v1(self, outbox_ref: str) -> None:
        """在 Docker create 前原子发布并回读精确 intent。"""

        path = self._producer_create_intent_path_v1(outbox_ref)
        expected = self._producer_create_intent_bytes_v1(outbox_ref)
        _task_files._publish_create_new_v1(
            path,
            expected,
            0o400,
            deployment_paths=self._deployment_paths,
        )
        try:
            actual = _task_files._read_root_file_v1(path, 0o400, 1_024, deployment_paths=self._deployment_paths)
        except OSError:
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
        if not hmac.compare_digest(actual, expected):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")

    def _producer_create_intent_exists_v1(self, outbox_ref: str) -> bool:
        """只把规范最终 intent 视为 Docker create 可能已经发生。"""

        path = self._producer_create_intent_path_v1(outbox_ref)
        try:
            actual = _task_files._read_root_file_v1(path, 0o400, 1_024, deployment_paths=self._deployment_paths)
        except FileNotFoundError:
            return False
        except OSError:
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
        if not hmac.compare_digest(actual, self._producer_create_intent_bytes_v1(outbox_ref)):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        return True

    def _retire_producer_create_intent_v1(self, outbox_ref: str) -> None:
        """容器已证明不存在后，先退休 intent 并同步该事实。"""

        path = self._producer_create_intent_path_v1(outbox_ref)
        try:
            if self._producer_create_intent_exists_v1(outbox_ref):
                _task_files._unlink_deployment_file_v1(
                    path, deployment_paths=self._deployment_paths, durable=True,
                )
        except LocalLauncherFailure:
            raise
        except OSError:
            raise LocalLauncherFailure("broker_runtime_cleanup_failed") from None

    def _require_producer_recovery_owner_v1(
        self,
        instance: _EngineInstanceV1,
        *,
        allow_absent: bool,
        execution_docker: PosixBoundedDockerExecutorV1 | None = None,
    ) -> None:
        """任一 producer rm 前回读同一 owner bytes 与 full-ID sidecar。"""

        owner_path = self._task_state_root / f"{instance.task_identity.outbox_ref}.json"
        try:
            resolved = self._resolve_instance_profile_v1(instance)
            expected = _records.producer_recovery_record_bytes_v1(
                instance.task_identity,
                instance.profile,
                image_reference=resolved.image_reference, producer_uid=resolved.uid, producer_gid=resolved.gid,
                launcher_invocation_ref=instance.launcher_invocation_ref,
                action_code=instance.action_code,
                secret_ids=instance.secret_ids,
                produced_secret_ids=instance.produced_secret_ids,
                has_produced_secret_directory=instance.produced_secret_directory is not None,
                has_request_file=instance.request_path is not None,
            )
            actual = _task_files._read_root_file_v1(owner_path, 0o400, 65_536, deployment_paths=self._deployment_paths)
        except (OSError, ValueError):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
        if not hmac.compare_digest(actual, expected):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
        self._require_bound_direct_recovery_container_id_v1(
            self._task_state_root / f"{instance.task_identity.outbox_ref}{_PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1}",
            instance.container_id,
            deployment_paths=self._deployment_paths,
        )
        self._verify_recovered_labels_v1(
            instance.container_id,
            {
                **json.loads(expected),
                "producer_container_id": instance.container_id,
            },
            image_reference=resolved.image_reference,
            allow_absent=allow_absent,
            verify_original_image=self._is_prior_project_image_v1(instance.profile, resolved.image_reference),
            execution_docker=execution_docker,
        )

    def _cleanup_producer_recovery_owner_v1(self, outbox_ref: str) -> None:
        """runtime 清理成功后按 intent→owner→sidecar 顺序逐步退休。"""

        sidecar = self._task_state_root / f"{outbox_ref}{_PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1}"
        owner = self._task_state_root / f"{outbox_ref}.json"
        try:
            self._retire_producer_create_intent_v1(outbox_ref)
            _task_files._retire_owner_then_sidecar_v1(owner, sidecar, deployment_paths=self._deployment_paths)
        except LocalLauncherFailure:
            raise
        except _task_files.TwoFileOwnerRetirementFailureV1:
            raise LocalLauncherFailure("broker_runtime_cleanup_failed") from None

    def _recover_instance_v1(self, query: OneShotHostObservationQueryV1) -> _EngineInstanceV1 | None:
        """严格恢复 producer owner；任一 label fallback 都先落 full-ID sidecar。"""

        state_path = self._task_state_root / f"{query.outbox_ref}.json"
        sidecar_path = self._task_state_root / (
            query.outbox_ref + _PRODUCER_RECOVERY_CONTAINER_ID_SUFFIX_V1
        )
        try:
            raw_record = _task_files._read_root_file_v1(state_path, 0o400, 65_536,
                deployment_paths=self._deployment_paths)
        except FileNotFoundError:
            try:
                raw_tail = _task_files._read_root_file_v1(sidecar_path, 0o400, 128,
                    deployment_paths=self._deployment_paths)
            except FileNotFoundError:
                raw_tail = None
            except OSError:
                raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
            if raw_tail is not None:
                try:
                    _records._parse_container_id_sidecar_v1(raw_tail)
                    if self._producer_create_intent_exists_v1(query.outbox_ref):
                        # 缺失 owner 时 intent 仍表示 Docker create 可能已
                        # 发生；sidecar 是仅存的完整 ID 证据，必须保留并
                        # fail closed，不能按 owner-first 退休尾债处理。
                        raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
                    _task_files._unlink_deployment_file_v1(
                        sidecar_path, deployment_paths=self._deployment_paths, durable=True,
                    )
                except ValueError:
                    raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
                except OSError:
                    raise LocalLauncherFailure("broker_runtime_cleanup_failed") from None
                # owner-first 退休后的 sidecar 只是一项尾债，绝不能再据此
                # inspect/remove Docker 或重新建立 producer owner。
                return None
            # owner-before-runtime 是唯一活动协议。owner 缺失时，query/DB
            # 不能据 labels 重新授予本地 Docker 删除权。
            return None
        except OSError:
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
        try:
            record_object = json.loads(raw_record)
            if not isinstance(record_object, Mapping):
                raise ValueError("record")
            record = dict(record_object)
            if not hmac.compare_digest(raw_record, canonical_json_bytes_v1(record)):
                raise ValueError("record canonical bytes")
            self._require_producer_owner_record_v1(record, query)
            original_image = _records._record_text_v1(record, "image_reference")
            prior_project_image = self._is_prior_project_image_v1(query.profile, original_image)
            if prior_project_image:
                original_input = _read_stored_task_input_v1(
                    self._task_input_root / query.outbox_ref / "input.json", deployment_paths=self._deployment_paths,
                )
                if _records.EngineTaskIdentityV1.from_task_input(
                    original_input
                ) != _records._task_identity_from_record_v1(record):
                    raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")
            if query.profile.task_type is OutboxTaskTypeV1.DELETION and self._is_application_record_v1(record):
                self._require_application_task_lock_v1(allowed_outbox_ref=query.outbox_ref)
            intent_exists = self._producer_create_intent_exists_v1(query.outbox_ref)
            try:
                raw_container_id = _task_files._read_root_file_v1(sidecar_path, 0o400, 128,
                    deployment_paths=self._deployment_paths)
            except FileNotFoundError:
                if prior_project_image:
                    # 旧镜像恢复只承接原已登记 full ID，不以 labels 新建旧生产者身份。
                    raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
                if not intent_exists:
                    self._cleanup_producer_runtime_from_record_v1(record, keep_result=False)
                    self._cleanup_producer_recovery_owner_v1(query.outbox_ref)
                    return None
                labels = _records._producer_labels_from_recovery_record_v1(record)
                candidates = self._docker_executor.find_owned_container_ids(
                    image_reference=_records._record_text_v1(record, "image_reference"),
                    labels=labels,
                )
                if len(candidates) != 1:
                    raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None
                container_id = candidates[0]
                self._publish_producer_container_id_v1(query.outbox_ref, container_id)
            else:
                container_id = _records._parse_container_id_sidecar_v1(raw_container_id)
            instance = self._instance_from_record_v1(record, query, container_id=container_id)
            if prior_project_image:
                self._load_verified_instance_input_v1(
                    replace(query, launcher_invocation_ref=instance.launcher_invocation_ref,
                            bound_container_id=instance.container_id),
                    instance,
                )
            return instance
        except LocalLauncherFailure:
            raise
        except (DockerExecutorFailure, OSError, TypeError, ValueError):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None

    def _require_producer_owner_record_v1(
        self,
        record: Mapping[str, object],
        query: OneShotHostObservationQueryV1,
    ) -> None:
        """按原任务配置核对动作与身份；通用记录不套用 Qdrant 专用动作清单。"""

        try:
            _records.require_producer_owner_envelope_v1(record)
            resolved = self._resolve_record_profile_v1(query.profile, record)
            action_value = record.get("action_code")
            action_code = action_value if isinstance(action_value, str) else None
            secret_ids = _records._recovery_identifier_tuple_v1(record, "secret_ids")
            produced_secret_ids = _records._recovery_identifier_tuple_v1(record, "produced_secret_ids")
            expected_secret_ids = resolved.secret_ids
            if action_code == QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value:
                expected_secret_ids = (*expected_secret_ids, _QDRANT_WRITER_PROBE_SECRET_ID)
            expected_produced_secret_ids = tuple(
                profile.secret_id for profile in resolved.produced_secret_profiles
            )
            expected_produced_directory = action_code in {
                QdrantControlActionV1.SNAPSHOT_CREDENTIAL_ISSUE.value,
                QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value,
            }
            if (
                record.get("outbox_ref") != query.outbox_ref
                or record.get("attempt_count") not in {query.attempt_count, str(query.attempt_count)}
                or record.get("task_code") != query.profile.task_type.value
                or (query.dispatch_mode is not OneShotDispatchModeV1.RECONCILE_ONLY and (
                    record.get("candidate_lock_digest") != self._baseline.candidate_lock_digest
                    or record.get("version_manifest_digest") != self._baseline.version_manifest_digest
                ))
                or record.get("producer_artifact_digest") != query.profile.producer_artifact_digest
                or record.get("producer_profile_digest") != query.profile.producer_profile_digest
                or record.get("task_result_profile_id") != query.profile.task_result_profile_id
                or record.get("image_reference") != resolved.image_reference
                or record.get("producer_uid") != resolved.uid
                or record.get("producer_gid") != resolved.gid
                or record.get("has_request_file") is not (resolved.request_mount is not None)
                or action_value is not None
                and not isinstance(action_value, str)
                or not _records._is_uuidv7_v1(_records._record_text_v1(record, "launcher_invocation_ref"))
                or (
                    bool(resolved.allowed_action_codes)
                    and action_code not in resolved.allowed_action_codes
                )
                or secret_ids != expected_secret_ids
                or produced_secret_ids != expected_produced_secret_ids
                or record.get("has_produced_secret_directory") is not expected_produced_directory
            ):
                raise ValueError("producer owner identity")
            _records._task_identity_from_record_v1(record)
            _records._producer_labels_from_recovery_record_v1(record)
        except (KeyError, TypeError, ValueError):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None

    def _instance_from_record_v1(
        self,
        record: Mapping[str, object],
        query: OneShotHostObservationQueryV1,
        *,
        container_id: str,
    ) -> _EngineInstanceV1:
        """将记录/labels 重建为只供观察的严格实例。"""

        try:
            _records.require_producer_owner_envelope_v1(record)
            if (
                record.get("outbox_ref") != query.outbox_ref
                or record.get("attempt_count") not in {query.attempt_count, str(query.attempt_count)}
                or record.get("task_code") != query.profile.task_type.value
                or (query.dispatch_mode is not OneShotDispatchModeV1.RECONCILE_ONLY and (
                    record.get("candidate_lock_digest") != self._baseline.candidate_lock_digest
                    or record.get("version_manifest_digest") != self._baseline.version_manifest_digest
                ))
                or record.get("producer_artifact_digest") != query.profile.producer_artifact_digest
                or record.get("producer_profile_digest") != query.profile.producer_profile_digest
                or record.get("task_result_profile_id") != query.profile.task_result_profile_id
            ):
                raise ValueError("record identity")
            started_value = record.get("started_boottime_ns")
            task_identity = _records._task_identity_from_record_v1(record)
            launcher_ref = str(record["launcher_invocation_ref"])
            if not _records._is_uuidv7_v1(launcher_ref) or not is_full_docker_container_id_v1(container_id):
                raise ValueError("launcher ref")
            resolved = self._resolve_record_profile_v1(query.profile, record)
            if (
                record.get("image_reference") != resolved.image_reference
                or record.get("producer_uid") != resolved.uid
                or record.get("producer_gid") != resolved.gid
                or record.get("has_request_file") is not (resolved.request_mount is not None)
            ):
                raise ValueError("record profile identity")
            self._verify_recovered_labels_v1(
                container_id,
                record,
                image_reference=resolved.image_reference,
                allow_absent=True,
                verify_original_image=self._is_prior_project_image_v1(query.profile, resolved.image_reference),
            )
            recovered_secret_ids = _records._recovery_identifier_tuple_v1(record, "secret_ids")
            produced_secret_ids = _records._recovery_identifier_tuple_v1(record, "produced_secret_ids")
            action_value = record.get("action_code")
            action_code = action_value if isinstance(action_value, str) else None
            produced_secret_directory = (
                self._task_secret_root / task_identity.operation_ref
                if record.get("has_produced_secret_directory") is True
                else None
            )
            return _EngineInstanceV1(
                task_identity=task_identity,
                profile=query.profile,
                launcher_invocation_ref=launcher_ref,
                container_id=container_id,
                image_reference=resolved.image_reference,
                started_boottime_ns=(None if started_value is None else _records._decimal_uint64_v1(started_value)),
                started_at=None,
                input_path=self._task_input_root / query.outbox_ref / "input.json",
                producer_context_path=self._task_input_root / query.outbox_ref / "producer-context.json",
                input_directory=self._task_input_root / query.outbox_ref,
                result_directory=self._task_result_root / query.outbox_ref,
                request_path=(
                    self._task_input_root.parent
                    / _request_directory_name_v1(task_identity.task_code)
                    / task_identity.outbox_ref
                    / "request.json"
                    if record.get("has_request_file") is True
                    else None
                ),
                secret_ids=recovered_secret_ids,
                produced_secret_directory=produced_secret_directory,
                produced_secret_ids=produced_secret_ids,
                action_code=action_code,
            )
        except (KeyError, TypeError, ValueError):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None

    def _verify_recovered_labels_v1(
        self,
        container_id: str,
        record: Mapping[str, object],
        *,
        image_reference: str,
        allow_absent: bool,
        verify_original_image: bool = False,
        execution_docker: PosixBoundedDockerExecutorV1 | None = None,
    ) -> None:
        """核原 full ID 与服务器 labels；项目升级仅继承原已验证身份，不重验 OCI 全层字节。"""

        docker = self._docker_executor if execution_docker is None else execution_docker
        run = self._run if execution_docker is None else docker.run
        inspected = run((str(self._docker), "inspect", container_id), 30, False)
        try:
            if inspected.returncode != 0 or inspected.stderr:
                if allow_absent and docker.is_container_absent(container_id):
                    return
                raise ValueError("container identity unavailable")
            row = json.loads(inspected.stdout)[0]
            config = row["Config"]
            labels = config["Labels"]
            if verify_original_image:
                image_result = run((str(self._docker), "image", "inspect", image_reference), 30, False)
                if image_result.returncode != 0 or image_result.stderr:
                    raise ValueError("original image unavailable")
                verify_local_linux_amd64_image_v1(
                    LocalLinuxAmd64ImageLockV1(
                        immutable_reference=image_reference,
                        linux_amd64_manifest_digest=image_reference.rpartition("@")[2],
                    ),
                    image_result.stdout,
                )
                if row.get("Image") != json.loads(image_result.stdout)[0]["Id"]:
                    raise ValueError("original container config digest")
            if not isinstance(labels, Mapping):
                raise ValueError("labels")
            expected = {
                key: (str(record[key]) if key == "attempt_count" else _records._record_text_v1(record, key))
                for key in ONE_SHOT_SERVER_LABEL_FIELDS_V1
            }
            actual = {key: labels.get(key) for key in ONE_SHOT_SERVER_LABEL_FIELDS_V1}
            if (
                row.get("Id") != container_id
                or config.get("Image") != image_reference
                or actual != expected
            ):
                raise ValueError("labels")
        except (ContainerImageIdentityError, IndexError, KeyError, TypeError, ValueError):
            raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None

    def _inspect_lifecycle_v1(
        self,
        container_id: str,
        *, execution_docker: PosixBoundedDockerExecutorV1 | None = None,
    ) -> tuple[OneShotContainerLifecycleV1, datetime | None, datetime | None, int | None]:
        """把 Docker State 转换为冻结 lifecycle，不解释业务成功。"""

        try:
            docker = self._docker_executor if execution_docker is None else execution_docker
            observed = docker.inspect_lifecycle(container_id)
        except DockerExecutorFailure as error:
            if error.failure_code != "container_observation_unavailable":
                raise _local_docker_failure_v1(error) from None
            # inspect 失败可能是 daemon 不可读；仅精确 full-ID 空清单能证明原容器已消失。
            if docker.is_container_absent(container_id):
                return OneShotContainerLifecycleV1.ABSENT, None, None, None
            return OneShotContainerLifecycleV1.AMBIGUOUS, None, None, None
        lifecycle = {
            DockerContainerLifecycleV1.CREATED: OneShotContainerLifecycleV1.CREATED,
            DockerContainerLifecycleV1.RUNNING: OneShotContainerLifecycleV1.RUNNING,
            DockerContainerLifecycleV1.EXITED: OneShotContainerLifecycleV1.EXITED,
        }[observed.lifecycle]
        return lifecycle, observed.started_at, observed.completed_at, observed.exit_code

    def _application_execution_docker_v1(self, task_input: OneShotTaskInputV1) -> PosixBoundedDockerExecutorV1:
        """原执行器逐条消费应用原窗口余量；清理和恢复不使用这项业务执行期限。"""
        def run(arguments: Sequence[str], timeout: int, check: bool) -> subprocess.CompletedProcess[str]:
            """不为 create、日志回读或 observer 启动重开窗口，返回后再次核同一原截止。"""
            seconds = min(timeout, int(self._application_remaining_seconds_v1(task_input)))
            if seconds <= 0:
                raise LocalLauncherFailure("application_maintenance_original_deadline_exhausted")
            result = self._docker_executor.run(arguments, seconds, check)
            self._application_remaining_seconds_v1(task_input)
            return result

        return PosixBoundedDockerExecutorV1(docker_binary=self._docker, command_runner=run)

    def _application_remaining_seconds_v1(self, task_input: OneShotTaskInputV1) -> float:
        """按当前真实双时钟消费原应用窗口，不修改已密封 task input。"""
        return ApplicationMaintenanceWindowV1.from_task_input(task_input).remaining_seconds_at(
            self._clock(), self._boottime_ns(), _read_boot_id_v1(self._boot_id_file),
        )

    def _instance_deadline_state_v1(self, instance: _EngineInstanceV1) -> OneShotDeadlineStateV1:
        """仅应用叶使用派生五分钟窗口；返回对象继续保留原父 profile 密封字段。"""
        state = self._deadline_state_v1(instance.task_identity)
        if state is not OneShotDeadlineStateV1.BEFORE_DEADLINE:
            return state
        original = self._application_instance_input_v1(instance)
        if original is None:
            return state
        window = ApplicationMaintenanceWindowV1.from_task_input(original)
        try:
            window.remaining_seconds_at(self._clock(), self._boottime_ns(), _read_boot_id_v1(self._boot_id_file))
        except ValueError:
            return OneShotDeadlineStateV1.REACHED
        return OneShotDeadlineStateV1.BEFORE_DEADLINE

    def _application_instance_input_v1(self, instance: _EngineInstanceV1) -> OneShotTaskInputV1 | None:
        """只从原 sealed input 识别应用叶并绑定全文摘要，不根据 UID 或内存标记选择窗口。"""
        if instance.profile.task_type is not OutboxTaskTypeV1.DELETION:
            return None
        original = _read_stored_task_input_v1(instance.input_path, deployment_paths=self._deployment_paths)
        if _records.EngineTaskIdentityV1.from_task_input(original) != instance.task_identity:
            raise LocalLauncherFailure("broker_task_input_identity_mismatch")
        return original if deletion_profile_leaf_v1(original) == "application" else None

    def _deadline_state_v1(self, task_input: _records.EngineTaskIdentityV1) -> OneShotDeadlineStateV1:
        """只在同一 boot_id 下比较 CLOCK_BOOTTIME。"""

        try:
            if _read_boot_id_v1(self._boot_id_file) != task_input.host_boot_id:
                return OneShotDeadlineStateV1.CROSS_BOOT_UNVERIFIABLE
            return (
                OneShotDeadlineStateV1.REACHED
                if _records._require_uint64_v1(self._boottime_ns()) >= task_input.profile_deadline_boottime_ns
                else OneShotDeadlineStateV1.BEFORE_DEADLINE
            )
        except (OSError, ValueError):
            return OneShotDeadlineStateV1.CROSS_BOOT_UNVERIFIABLE

    def _run(
        self,
        arguments: Sequence[str],
        timeout_seconds: int,
        check: bool,
    ) -> subprocess.CompletedProcess[str]:
        """执行固定绝对 Docker argv；错误不泄露 stderr。"""

        try:
            return self._docker_executor.run(arguments, timeout_seconds, check)
        except DockerExecutorFailure as error:
            raise _local_docker_failure_v1(error) from None


def _local_docker_failure_v1(error: DockerExecutorFailure) -> LocalLauncherFailure:
    """把 provider-neutral Docker 失败收窄为既有启动器机器合同。"""

    failure_code = {
        "runtime_unavailable": "broker_engine_unavailable",
        "output_invalid": "broker_engine_output_invalid",
        "command_failed": "broker_engine_command_failed",
        "container_create_result_invalid": "broker_container_create_invalid",
        "container_identity_invalid": "broker_container_create_invalid",
        "container_spec_invalid": "broker_container_profile_mismatch",
        "container_profile_mismatch": "broker_container_profile_mismatch",
        "container_observation_unavailable": "broker_reconcile_identity_ambiguous",
    }.get(error.failure_code, "broker_engine_unavailable")
    return LocalLauncherFailure(failure_code)


def _all_network_addresses_v1(
    resolved: _profiles.ResolvedProducerV1,
) -> tuple[tuple[str, str], ...]:
    """合并公共网络与按任务追加网络，供启动前能力检查和端点身份解析。

    参数:
        resolved（_profiles.ResolvedProducerV1）表示已经从冻结任务配置解析出的容器运行约束。

    返回:
        tuple[tuple[str, str], ...]: 公共地址在前、按任务追加地址在后的完整网络能力集合。
    """

    combined = (
        *resolved.network_addresses,
        *(address for _task_code, address in resolved.network_addresses_by_task),
    )
    if not combined or len(set(combined)) != len(combined):
        raise LocalLauncherFailure("broker_container_profile_mismatch")
    try:
        DockerNetworkPlanV1.static_addresses_v1(combined)
    except (TypeError, ValueError):
        raise LocalLauncherFailure("broker_container_profile_mismatch") from None
    return combined


def _network_addresses_for_spec_v1(
    spec: OneShotHostLaunchSpecV1 | OneShotDirectHostLaunchSpecV1,
    resolved: _profiles.ResolvedProducerV1,
) -> tuple[tuple[str, str], ...]:
    """按密封操作种类选择本次容器真正得到的最小网络能力。

    参数:
        spec（OneShotHostLaunchSpecV1 | OneShotDirectHostLaunchSpecV1）表示包含密封任务输入的启动规格。
        resolved（_profiles.ResolvedProducerV1）表示冻结配置声明的公共网络和按任务追加网络。

    返回:
        tuple[tuple[str, str], ...]: Docker create、连接和 inspect 必须共同消费的精确地址集合。
    """

    if not isinstance(spec, OneShotDirectHostLaunchSpecV1):
        if resolved.network_addresses_by_task:
            raise LocalLauncherFailure("broker_container_profile_mismatch")
        return resolved.network_addresses

    additions = dict(resolved.network_addresses_by_task)
    build_code = ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD.value
    if set(additions) != {build_code}:
        raise LocalLauncherFailure("broker_container_profile_mismatch")
    selected = resolved.network_addresses
    if spec.task_input.operation_kind is ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD:
        selected = (*selected, additions[build_code])
    elif resolved.import_data_address is not None:
        selected = (resolved.import_data_address,)
    else:
        raise LocalLauncherFailure("launcher_import_slot_missing")
    try:
        DockerNetworkPlanV1.static_addresses_v1(selected)
    except (TypeError, ValueError):
        raise LocalLauncherFailure("broker_container_profile_mismatch") from None
    return selected


def _network_plan_for_spec_v1(
    spec: OneShotHostLaunchSpecV1 | OneShotDirectHostLaunchSpecV1,
    resolved: _profiles.ResolvedProducerV1,
    *,
    addresses: Sequence[tuple[str, str]] | None = None,
) -> DockerNetworkPlanV1:
    """为创建、附加连接和回读生成相同计划；仅已批准的本地与应用清理允许无网络。"""
    selected = _network_addresses_for_spec_v1(spec, resolved) if addresses is None else tuple(addresses)
    if resolved.deletion_leaf in {"local", "application"}:
        if selected:
            raise LocalLauncherFailure("broker_container_profile_mismatch")
        return DockerNetworkPlanV1.none_v1()
    return DockerNetworkPlanV1.static_addresses_v1(selected)


def _qdrant_upstream_binding_v1(resolved: _profiles.ResolvedProducerV1) -> Mapping[str, object]:
    """把两套获准数据网的 producer 固定地址映射为同网 Qdrant 精确上游。"""

    if len(resolved.network_addresses) != 1:
        raise LocalLauncherFailure("task_qdrant_upstream_binding_invalid")
    network_name, producer_address = resolved.network_addresses[0]
    try:
        endpoints = resolve_knowledge_service_endpoints_from_qdrant_control_network_v1(
            network=network_name,
            address=producer_address, expected=resolved.service_endpoints,
        )
    except ValueError:
        raise LocalLauncherFailure("task_qdrant_upstream_binding_invalid") from None
    return MappingProxyType(
        {
            "endpoints": endpoints.to_json_object(),
            "host": endpoints.qdrant_host,
            "port": endpoints.qdrant_port,
            "authority": endpoints.qdrant_authority,
        }
    )


def _deletion_leaf_from_secret_ids_v1(
    secret_ids: tuple[str, ...], *, producer_uid: object, application_uid: int = RUNTIME_UID,
) -> str:
    """按 root 原回收账本的 UID 和 Secret 精确选叶，两个无网叶不能互相冒充。"""
    if type(producer_uid) is not int:
        raise LocalLauncherFailure("deletion_secret_set_invalid")
    if secret_ids == () and producer_uid in {0, application_uid}:
        return "local" if producer_uid == 0 else "application"
    if secret_ids == ("postgres_control_service_credentials",) and producer_uid == KNOWLEDGE_KBCTL_UID_V1:
        return "postgres"
    raise LocalLauncherFailure("deletion_secret_set_invalid")


def _require_qdrant_observer_mount_separation_v1(
    mounts: Sequence[tuple[Path, str, bool]],
) -> None:
    """证明独立 observer 仅得到一个只读 observer JWT，绝不继承管理密钥挂载。"""

    observer_target = str(CONTAINER_SECRET_ROOT_PATH / _QDRANT_OBSERVER_SECRET_ID)
    management_target = str(CONTAINER_SECRET_ROOT_PATH / _profiles._QDRANT_MANAGEMENT_SECRET_ID)
    observer_rows = [(source, writable) for source, target, writable in mounts if target == observer_target]
    if (
        len(observer_rows) != 1
        or observer_rows[0][1]
        or any(
            source.name == _profiles._QDRANT_MANAGEMENT_SECRET_ID or target == management_target
            for source, target, _writable in mounts
        )
    ):
        raise LocalLauncherFailure("task_authoritative_observation_secret_separation_failed")


def _require_container_networks_v1(
    runner: Callable[[Sequence[str], int, bool], subprocess.CompletedProcess[str]],
    *,
    docker: Path,
    container_id: str,
    expected: Sequence[tuple[str, str]],
    lifecycle: DockerContainerLifecycleV1,
    native_none: bool = False,
) -> None:
    """按完整 ID 和生命周期核对全部网络的请求地址或运行态实际地址。"""

    result = runner((str(docker), "inspect", container_id), 30, True)
    try:
        row = json.loads(result.stdout)[0]
        networks = row["NetworkSettings"]["Networks"]
        state = row["State"]
        if (
            row.get("Id") != container_id
            or state.get("Status") != lifecycle.value
            or not isinstance(networks, Mapping)
        ):
            raise ValueError("container network identity")
        if expected:
            plan = DockerNetworkPlanV1.static_addresses_v1(expected)
            if not plan.matches_inspect_networks_v1(networks, lifecycle=lifecycle):
                raise ValueError("container network identity")
        elif native_none:
            if not DockerNetworkPlanV1.none_v1().matches_inspect_networks_v1(networks, lifecycle=lifecycle):
                raise ValueError("container native none identity")
        elif networks:
            raise ValueError("container network identity")
    except (IndexError, KeyError, TypeError, ValueError):
        raise LocalLauncherFailure("task_authoritative_observation_network_restore_failed") from None


def _read_container_networks_v1(
    runner: Callable[[Sequence[str], int, bool], subprocess.CompletedProcess[str]],
    *,
    docker: Path,
    container_id: str,
    lifecycle: DockerContainerLifecycleV1,
) -> dict[str, str]:
    """读取全部静态请求地址，且按生命周期拒绝请求态与实际态矛盾。"""

    result = runner((str(docker), "inspect", container_id), 30, False)
    try:
        documents = json.loads(result.stdout)
        if (
            result.returncode != 0
            or result.stderr
            or not isinstance(documents, list)
            or len(documents) != 1
        ):
            raise ValueError("container network inspect")
        row = documents[0]
        networks = row["NetworkSettings"]["Networks"]
        state = row["State"]
        if (
            row.get("Id") != container_id
            or state.get("Status") != lifecycle.value
            or not isinstance(networks, Mapping)
        ):
            raise ValueError("container network identity")
        requested: list[tuple[str, str]] = []
        for name, details in networks.items():
            if not isinstance(name, str) or not isinstance(details, Mapping):
                raise ValueError("container network identity")
            ipam = details.get("IPAMConfig")
            address = ipam.get("IPv4Address") if isinstance(ipam, Mapping) else None
            if not isinstance(address, str) or not address:
                raise ValueError("container network address")
            requested.append((name, address))
        if not requested:
            return {}
        plan = DockerNetworkPlanV1.static_addresses_v1(requested)
        if not plan.matches_inspect_networks_v1(networks, lifecycle=lifecycle):
            raise ValueError("container network identity")
        return dict(requested)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise LocalLauncherFailure("task_authoritative_observation_network_restore_failed") from None


def _unlink_exact_runtime_file_v1(
    path: Path,
    *,
    owner_pairs: frozenset[tuple[int, int]],
    mode: int,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """把通用精确叶删除映射为 observer 稳定失败码。"""

    try:
        _unlink_exact_owned_file_v1(path, owner_pairs=owner_pairs, mode=mode, deployment_paths=deployment_paths)
    except OSError:
        raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed") from None


def _unlink_exact_owned_file_v1(
    path: Path,
    *,
    owner_pairs: frozenset[tuple[int, int]],
    mode: int,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """幂等删除登记叶；存在时必须匹配闭集 owner、mode、类型与单链接。"""

    try:
        value = os.lstat(path)
    except FileNotFoundError:
        return
    if (
        not stat.S_ISREG(value.st_mode)
        or value.st_nlink != 1
        or (value.st_uid, value.st_gid) not in owner_pairs
        or not owner_pairs
        or any(
            type(uid) is not int or type(gid) is not int or uid < 0 or gid < 0
            for uid, gid in owner_pairs
        )
        or stat.S_IMODE(value.st_mode) != mode
    ):
        raise OSError("owned file identity")
    _task_files._unlink_deployment_file_v1(
        path, deployment_paths=deployment_paths, parent_owner_pairs=owner_pairs | frozenset({(0, 0)})
    )


def _task_additional_input_names_v1(task_input: OneShotTaskInputV1 | None) -> tuple[str, ...]:
    """按原任务职责列出随任务输入一起清理的宿主观察文件。"""
    if (task_input is not None and task_input.task_code == OutboxTaskTypeV1.DELETION.value
            and deletion_profile_leaf_v1(task_input) == "application"):
        return ("application-host-observation.json",)
    return ()


def _evaluation_receipt_result_v1(receipt: EvaluationExecutionReceiptV1) -> dict[str, object]:
    """原执行回执的四字段结果投影；宿主发布与独立核验共用，不携带正文或质量判断。"""
    return {"evaluation_definition_digest": receipt.definition_digest,
            "evaluation_target_identity_digest": receipt.target_identity_digest,
            "execution_receipt_digest": "sha256:" + hashlib.sha256(receipt.canonical_bytes()).hexdigest(),
            "run_ref": receipt.run_ref}


def _application_maintenance_mounts_v1(
    binding: BoundApplicationRuntimeV1, observation_path: Path,
) -> tuple[tuple[Path, str, bool], ...]:
    """固定同原代次活动卷、原锁和本次宿主观察，不挂原备份或其它应用路径。"""
    return (
        (binding.volume_path, str(CONTAINER_APPLICATION_ROOT / LOCAL_STATE_PATH), False),
        (binding.operation_lock_path, str(OPERATION_LOCK_RUNTIME_TARGET), False),
        (observation_path, str(KNOWLEDGE_APPLICATION_HOST_OBSERVATION_PATH), False),
    )


def _capture_application_observation(
    path: Path, task_input: OneShotTaskInputV1, *, binding: BoundApplicationRuntimeV1,
    original_context: Mapping[str, object], deployment_paths: DeploymentPathsV1, docker: PosixBoundedDockerExecutorV1,
    observed_at: datetime, producer_result: Mapping[str, object] | None = None,
    workbench_owner: WorkbenchDataOwnerV1 | None = None,
) -> None:
    """原生观察传递小型 JSON，容器观察传递同一密封文件中的元数据与完整两路日志。"""
    with TemporaryFile() as retained:
        document = observe_application_external_inventory_v1(
            task_input, binding=binding, original_context=original_context, deployment_paths=deployment_paths,
            docker=docker, observed_at=observed_at, producer_result=producer_result, retained_file=retained,
            workbench_owner=workbench_owner,
        )
        framed = "retained_lengths" in document
        header = observation_header(document) if framed else canonical_json_bytes_v1(document)
        retained.seek(0)
        _fill_root_empty_runtime_file_v1(path, header, retained if framed else None, deployment_paths=deployment_paths)


def _fill_root_empty_runtime_file_v1(
    path: Path, payload: bytes, tail: BinaryIO | None = None, *, deployment_paths: DeploymentPathsV1,
) -> None:
    """在已绑定的 root 空 inode 上分块写入、同步并回读全文件核对摘要。"""
    with deployment_paths.open_host_parent(path) as (parent, leaf):
        descriptor = os.open(leaf, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(descriptor, "r+b") as target:
            before = os.fstat(descriptor)
            if (not stat.S_ISREG(before.st_mode) or (before.st_uid, before.st_gid) != (0, 0)
                    or stat.S_IMODE(before.st_mode) != 0o444 or before.st_size != 0 or before.st_nlink != 1
                    or not 0 < len(payload) <= MAX_OBSERVATION_BYTES):
                raise LocalLauncherFailure("application_host_observation_inode_invalid")
            digest = hashlib.sha256()
            chunk = payload
            while chunk:
                if target.tell() + len(chunk) > MAX_OBSERVATION_BYTES or target.write(chunk) != len(chunk):
                    raise LocalLauncherFailure("application_host_observation_write_unverified")
                digest.update(chunk)
                chunk = tail.read(65_536) if tail is not None else b""
            target.flush()
            os.fsync(descriptor)
            target.seek(0)
            if hashlib.file_digest(target, "sha256").digest() != digest.digest():
                raise LocalLauncherFailure("application_host_observation_write_unverified")
            named = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
            if not os.path.samestat(before, named) or named.st_nlink != 1 or stat.S_IMODE(named.st_mode) != 0o444:
                raise LocalLauncherFailure("application_host_observation_inode_changed")
        os.fsync(parent)


def _read_retiring_task_input_v1(
    input_path: Path, task_identity: _records.EngineTaskIdentityV1, *, deployment_paths: DeploymentPathsV1,
) -> OneShotTaskInputV1 | None:
    """清理前核对原 owner 与完整输入；缺输入只表示此前清理已越过该文件。"""
    try:
        os.lstat(input_path)
    except FileNotFoundError:
        return None
    original = _read_stored_task_input_v1(input_path, deployment_paths=deployment_paths)
    if _records.EngineTaskIdentityV1.from_task_input(original) != task_identity:
        raise LocalLauncherFailure("broker_task_input_identity_mismatch")
    return original


def _require_result_mount_v1(
    directory: Path, mounts: Sequence[tuple[Path, str, bool]],
) -> None:
    """结果独占一个可写挂载；拒绝父目录覆盖或任何嵌套挂载，不扩展允许目录。"""
    result = PurePosixPath(_ONE_SHOT_RESULT_DIRECTORY_TARGET)
    matched = False
    for source, target, writable in mounts:
        selected = PurePosixPath(target)
        if selected == result:
            if source != directory or not writable or matched:
                raise ValueError("result root mount binding")
            matched = True
        elif selected.is_relative_to(result) or result.is_relative_to(selected):
            raise ValueError("result mount overlap")
    if not matched:
        raise ValueError("result mount missing")


def _require_result_directory_v1(
    directory: Path, *, owner_pairs: frozenset[tuple[int, int]], result_name: str | None,
    missing_ok: bool = False, deployment_paths: DeploymentPathsV1,
) -> None:
    """以稳定父链核验专用结果目录；只允许当前记录名，拒绝链接、额外成员和目录换绑。"""
    if result_name not in {None, "result.json", "authoritative-observation.json"}:
        raise ValueError("result record name")
    deployment_paths.require_unchanged()
    try:
        os.lstat(directory)
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    with open_trusted_root_parent_v1(directory, approved_root=deployment_paths.approved_root) as (parent, leaf):
        try:
            named = os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
        except FileNotFoundError:
            if missing_ok:
                return
            raise
        descriptor = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                             dir_fd=parent.descriptor)
        try:
            before = os.fstat(descriptor)
            if (not os.path.samestat(named, before) or (before.st_uid, before.st_gid) not in owner_pairs
                    or stat.S_IMODE(before.st_mode) != 0o700):
                raise OSError("result directory identity")
            names = set(os.listdir(descriptor))
            if names - (set() if result_name is None else {result_name}):
                raise OSError("unknown result runtime member")
            for name in names:
                info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or (info.st_uid, info.st_gid) not in owner_pairs or stat.S_IMODE(info.st_mode) != 0o400
                        or not 0 < info.st_size <= 1_048_576):
                    raise OSError("result record identity")
            named_after = os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
            if (not same_file_snapshot_v1(before, os.fstat(descriptor))
                    or not same_file_snapshot_v1(before, named_after)):
                raise OSError("result directory changed")
            deployment_paths.require_unchanged()
        finally:
            os.close(descriptor)


def _cleanup_exact_observer_directory_v1(
    directory: Path,
    *,
    owner_pairs: frozenset[tuple[int, int]],
    members: tuple[tuple[str, frozenset[tuple[int, int]], int], ...],
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """只删除 observer 固定成员；未知、链接或权限漂移均保留 owner 并失败。"""

    try:
        value = _task_files._read_runtime_directory_or_sync_absence_v1(
            directory, deployment_paths=deployment_paths,
        )
    except OSError:
        raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed") from None
    if value is None:
        return
    if (
        not stat.S_ISDIR(value.st_mode)
        or (value.st_uid, value.st_gid) not in owner_pairs
        or not owner_pairs
        or any(
            type(uid) is not int or type(gid) is not int or uid < 0 or gid < 0
            for uid, gid in owner_pairs
        )
        or stat.S_IMODE(value.st_mode) != 0o700
        or len({name for name, _owner_pairs, _mode in members}) != len(members)
        or any(_records._SAFE_ID.fullmatch(name) is None for name, _owner_pairs, _mode in members)
    ):
        raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed")
    for name, member_owner_pairs, member_mode in members:
        _unlink_exact_runtime_file_v1(
            directory / name, owner_pairs=member_owner_pairs, mode=member_mode, deployment_paths=deployment_paths
        )
    try:
        if os.listdir(directory):
            raise OSError("unknown observer runtime member")
        _task_files._rmdir_deployment_directory_v1(directory, deployment_paths=deployment_paths, durable=True)
    except OSError:
        raise LocalLauncherFailure("task_authoritative_observation_cleanup_failed") from None


@contextmanager
def _open_task_diagnostic_directory_v1(
    path: Path, *, owner_uid: int, owner_gid: int, deployment_paths: DeploymentPathsV1
) -> Iterator[int]:
    """保持诊断目录与 root 父链打开，创建期改属主和结果枚举均不跟随可换绑路径。

    参数:
        path（Path）表示诊断请求内部派生的唯一结果目录。
        owner_uid（int）表示创建期 root 或已验证任务配置的工作器账户。
        owner_gid（int）表示对应配置中的组身份，不能由 UID 推导。
        deployment_paths（DeploymentPathsV1）表示同一次冻结部署根能力。

    产出:
        int: 在上下文退出复核前有效的目录 FD。
    """
    if any(type(value) is not int or not 0 <= value <= (1 << 32) - 1 for value in (owner_uid, owner_gid)):
        raise ValueError("diagnostic directory owner")
    deployment_paths.require_unchanged()
    with open_trusted_root_parent_v1(path, approved_root=deployment_paths.approved_root) as (parent, leaf):
        named = os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
        descriptor = os.open(
            leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent.descriptor
        )
        try:
            actual = os.fstat(descriptor)
            if (
                not os.path.samestat(named, actual)
                or (actual.st_uid, actual.st_gid) != (owner_uid, owner_gid)
                or stat.S_IMODE(actual.st_mode) != 0o700
            ):
                raise OSError("diagnostic directory identity")
            yield descriptor
            if not os.path.samestat(actual, os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)):
                raise OSError("diagnostic directory changed")
            deployment_paths.require_unchanged()
        finally:
            os.close(descriptor)


def _require_task_diagnostic_profile_v1(profile: OneShotProducerProfileV1) -> None:
    """核对同一父 profile 的诊断七字段，禁止未登记入口或不同预算。

    参数:
        profile（OneShotProducerProfileV1）表示摘要已绑定本次 ticket 的不可变候选画像。
    """
    try:
        if not isinstance(profile.task_type, OutboxTaskTypeV1):
            raise ValueError("diagnostic task type")
        locked = json.loads(profile.locked_profile_canonical_bytes)
        task_profile = _profiles._mapping_v1(locked, "task_profile")
        actual = _profiles._mapping_v1(task_profile, "reconciliation_diagnostic")
        expected = task_diagnostic_profile_v1(profile.task_type)
        if canonical_json_bytes_v1(actual) != canonical_json_bytes_v1(expected):
            raise ValueError("diagnostic profile")
    except (KeyError, TypeError, ValueError):
        raise LocalLauncherFailure("task_diagnostic_profile_invalid") from None


def _request_directory_name_v1(task_code: str) -> str:
    """按已认证任务代码派生原根下的固定暂存目录，不接收自由路径。"""
    if task_code == OutboxTaskTypeV1.QDRANT_CONTROL.value:
        return KNOWLEDGE_QDRANT_TASK_ROOT_PATH.name
    if task_code == OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH.value:
        return KNOWLEDGE_ACCESS_CHANGE_TASK_ROOT_PATH.name
    raise LocalLauncherFailure("task_request_mount_invalid")


def _access_change_context_v1(
    task_input: OneShotTaskInputV1,
    resolved: _profiles.ResolvedProducerV1,
    *,
    observer_deadline_ns: int | None = None,
) -> dict[str, object]:
    """把批准的 SFTP 身份与业务截止写入宿主输入；不把 300 秒清理窗交给 Restic。"""
    if resolved.sftp_binding is None:
        raise ValueError("access change binding missing")
    deadline = (
        min(task_input.preclaim_boottime_ns + 900_000_000_000, task_input.profile_deadline_boottime_ns)
        if observer_deadline_ns is None
        else observer_deadline_ns
    )
    return {
        "sftp_binding": resolved.sftp_binding.to_json_object(),
        "execution_deadline_boottime_ns": str(deadline),
    }


def _require_access_change_host_memory_v1() -> None:
    """从当前宿主内核读取 MemAvailable，满足原十二 GiB 空闲内存前提才领取或观察。"""
    with Path("/proc/meminfo").open("rb") as stream:
        payload = stream.read(65_537)
    values = re.findall(rb"^MemAvailable:\s+([0-9]+) kB$", payload, flags=re.MULTILINE)
    if len(payload) > 65_536 or len(values) != 1 or int(values[0]) < 12 * 1024 * 1024:
        raise LocalLauncherFailure("access_change_host_memory_insufficient")


def _base64url_bytes_v1(value: bytes) -> bytes:
    """生成 JWT 规范无 padding base64url 段。"""

    return base64.urlsafe_b64encode(value).rstrip(b"=")


def _require_root_tmpfs_mount_v1(path: Path, *, mountinfo_file: Path) -> None:
    """证明 operation Secret 根自身是 root 0700、nodev/noexec/nosuid 的 tmpfs 挂载点。"""

    _task_files._require_root_directory_v1(path, mode=0o700)
    payload = _read_bounded_proc_file_v1(
        mountinfo_file,
        maximum_bytes=1_048_576,
    ).decode("utf-8", errors="strict")
    expected_target = os.fspath(path)
    identities: set[tuple[str, str]] = set()
    for line in payload.splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
        except ValueError:
            raise OSError("mountinfo separator") from None
        if separator < 6 or len(fields) <= separator + 3:
            raise OSError("mountinfo fields")
        target = _decode_mountinfo_path_v1(fields[4])
        if target != expected_target:
            continue
        # 递归 bind 会在父目录和显式子挂载处列出同一个 tmpfs。每层都须具备保护选项，
        # 设备号与文件系统内根目录须唯一，避免把另一个挂载覆盖在凭据根上。
        identities.add((fields[2], fields[3]))
        options = set(fields[5].split(","))
        if fields[separator + 1] != "tmpfs" or not {"nodev", "noexec", "nosuid"}.issubset(options):
            raise OSError("secret root is not hardened tmpfs")
    if len(identities) != 1:
        raise OSError("secret root mount identity")
    # 递归只读父挂载可显示同一 tmpfs 的只读副本。写入能力以实际打开的目录为准。
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flags = os.fstatvfs(fd).f_flag
        device = os.fstat(fd).st_dev
        if flags & os.ST_RDONLY or next(iter(identities))[0] != f"{os.major(device)}:{os.minor(device)}":
            raise OSError("secret root effective mount")
    finally:
        os.close(fd)


def _decode_mountinfo_path_v1(value: str) -> str:
    """只解码 Linux mountinfo 允许的四类八进制路径转义。"""

    replacements = {r"\040": " ", r"\011": "\t", r"\012": "\n", r"\134": "\\"}
    result = value
    for encoded, decoded in replacements.items():
        result = result.replace(encoded, decoded)
    if "\\" in result:
        raise OSError("mountinfo path escape")
    return result


def _placeholder_values_v1(task_input: OneShotTaskInputV1) -> Mapping[str, str]:
    """只从服务器 task_input 提取可安全替换的标量。"""

    values: dict[str, str] = {
        "outbox_ref": task_input.outbox_ref,
        "operation_ref": task_input.operation_ref,
    }
    for key, value in task_input.task_input_object().items():
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", value):
            values[key] = value
    if task_input.task_code == OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH.value:
        revision = task_input.task_input_object().get("access_revision")
        if type(revision) is not int or not 0 < revision <= (1 << 64) - 1:
            raise LocalLauncherFailure("task_request_mount_invalid")
        values["access_revision"] = str(revision)
    return MappingProxyType(values)


def _direct_runtime_file_names_v1(
    task_input: ImportBuildWorkerInputV1,
    resolved: _profiles.ResolvedProducerV1,
) -> tuple[str, ...]:
    """在任何子进程、目录或容器副作用前形成完整临时文件闭集。"""

    names = [
        Path(_DIRECT_INPUT_TARGET).name,
        "version-baseline.json",
        "knowledge-service-endpoints.json",
    ]
    import_package_processing = task_input.operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
    if import_package_processing:
        names.append("document-processing-runtime-binding.json")
    else:
        names.append(TOKENIZER_RUNTIME_BINDING_PATH_V1.name)
    names.extend(
        f"secret-{profile.secret_id}"
        for profile in resolved.consumed_secret_profiles
        if not (import_package_processing and profile.secret_id == _profiles._QDRANT_WRITER_SECRET_ID)
    )
    result = tuple(names)
    if len(result) != len(set(result)) or any(
        _records._DIRECT_RUNTIME_FILE_NAME_V1.fullmatch(name) is None for name in result
    ):
        raise LocalLauncherFailure("task_secret_capability_unavailable")
    return result


def _direct_placeholder_values_v1(
    task_input: ImportBuildWorkerInputV1,
    *,
    import_package_ref: str | None = None,
) -> Mapping[str, str]:
    """只暴露直接工作权威绑定中已验证的路径占位标量。"""

    binding = task_input.authority_binding
    values = {
        "operation_ref": binding.operation_ref,
        "space_ref": canonical_space_cas_leaf_v1(binding.space_ref),
    }
    if isinstance(binding, KnowledgeBuildIdentityContextBindingV1):
        values["attempt_ref"] = binding.attempt_ref
    if import_package_ref is not None:
        if not _records._is_uuidv7_v1(import_package_ref):
            raise LocalLauncherFailure("import_package_ref_invalid")
        values["import_package_ref"] = import_package_ref
    return MappingProxyType(values)


def _require_registered_action_v1(
    task_input: OneShotTaskInputV1,
    *,
    allowed_action_codes: frozenset[str],
) -> None:
    """在写请求文件和启动容器前收窄 action-bearing producer 的动作闭集。"""

    if not allowed_action_codes:
        return
    if not isinstance(task_input, OneShotTaskInputV1):
        raise LocalLauncherFailure("broker_task_input_identity_mismatch")
    action_value = task_input.task_input_object().get("action_code")
    action_code = action_value if isinstance(action_value, str) else ""
    if not isinstance(action_code, str) or action_code not in allowed_action_codes:
        raise LocalLauncherFailure(f"task_action_unregistered:{task_input.task_code}")


def _produced_secret_directory_v1(
    task_input: OneShotTaskInputV1,
    resolved: _profiles.ResolvedProducerV1,
    *,
    task_secret_root: Path,
) -> Path | None:
    """按签发动作选择唯一 operation 目录；其他动作不得得到写 Secret 挂载。"""

    action_value = task_input.task_input_object().get("action_code")
    action_code = action_value if isinstance(action_value, str) else ""
    expected_secret_id = {
        QdrantControlActionV1.SNAPSHOT_CREDENTIAL_ISSUE.value: _profiles._QDRANT_SNAPSHOT_SECRET_ID,
        QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value: _profiles._QDRANT_WRITER_SECRET_ID,
    }.get(action_code)
    if expected_secret_id is None:
        return None
    if [profile.secret_id for profile in resolved.produced_secret_profiles].count(expected_secret_id) != 1:
        raise LocalLauncherFailure("task_produced_secret_invalid")
    return task_secret_root / task_input.operation_ref


def _read_stored_task_input_v1(
    path: Path, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> OneShotTaskInputV1:
    """从 root 0444 已存储记录恢复完整领取输入，供重启后的 Secret 对账复用。"""

    try:
        return parse_one_shot_task_input_v1(
            _task_files._read_root_file_v1(path, 0o444, 1_048_576, deployment_paths=deployment_paths)
        )
    except (OSError, TypeError, ValueError):
        raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None


def _require_directory_v1(
    path: Path,
    *,
    owner_uid: int,
    owner_gid: int,
    mode: int,
) -> None:
    """核对精确目录类型、单一所有者与权限。"""

    _require_directory_owner_pairs_v1(
        path,
        owner_pairs=frozenset({(owner_uid, owner_gid)}),
        mode=mode,
    )


def _require_directory_owner_pairs_v1(
    path: Path,
    *,
    owner_pairs: frozenset[tuple[int, int]],
    mode: int,
) -> None:
    """核对目录的闭集 UID/GID 对，禁止独立集合产生交叉组合。"""

    value = os.lstat(path)
    if (
        not stat.S_ISDIR(value.st_mode)
        or not owner_pairs
        or (value.st_uid, value.st_gid) not in owner_pairs
        or any(
            type(uid) is not int or type(gid) is not int or uid < 0 or gid < 0
            for uid, gid in owner_pairs
        )
        or stat.S_IMODE(value.st_mode) != mode
    ):
        raise OSError("directory identity")


def _require_ascii_secret_line_v1(raw: bytearray) -> None:
    """Secret 只允许非空 ASCII 单行，避免换行或控制字符进入 header/日志。"""

    try:
        value = bytes(raw).decode("ascii", errors="strict")
    except UnicodeDecodeError:
        raise OSError("secret is not ASCII") from None
    if (
        not value
        or len(raw) > _MAXIMUM_QDRANT_SECRET_BYTES
        or any(ord(character) <= 0x20 or ord(character) == 0x7F for character in value)
    ):
        raise OSError("secret is not a controlled line")


def _secret_file_mode_v1(secret_id: str) -> int:
    """只有已登记的 SSH 主机公钥文件为公开只读，其余凭据保持服务独享。"""
    return 0o444 if secret_id == "sftp_known_hosts" else 0o400


def _require_registered_secret_bytes_v1(
    raw: bytearray, *, profile: _profiles.ResolvedSecretFileV1, sftp_binding: KnowledgeSftpBindingV1 | None
) -> None:
    """按登记格式核对凭据；空模型文件表示当前 provider 不使用认证。"""
    if profile.secret_id == APPLICATION_EVALUATION_POSTGRES_SECRET_ID:
        from agent_contracts.deployment.evaluation_postgres import require_evaluation_postgres_profile_bytes

        if profile.format_code != "application_postgres_profile_json":
            raise OSError("evaluation postgres credential profile invalid")
        require_evaluation_postgres_profile_bytes(bytes(raw))
    elif profile.secret_id == TASK_MODEL_CREDENTIAL_ID:
        if profile.format_code != "upstream_provider_credential_utf8":
            raise OSError("task model credential profile invalid")
        if raw:
            SensitiveCredential(bytes(raw).decode("utf-8"))
    elif profile.secret_id == "sftp_known_hosts":
        if profile.format_code != "openssh_known_hosts_exact_host_key" or sftp_binding is None:
            raise OSError("SFTP public key profile invalid")
        sftp_binding.require_known_hosts(bytes(raw))
    elif profile.secret_id == "access_change_sftp_private_key":
        lines = bytes(raw).splitlines()
        if (
            profile.format_code != "openssh_private_key_pem"
            or sftp_binding is None
            or len(lines) < 3
            or lines[0] != b"-----BEGIN OPENSSH PRIVATE KEY-----"
            or lines[-1] != b"-----END OPENSSH PRIVATE KEY-----"
        ):
            raise OSError("SFTP private key format invalid")
        try:
            decoded = base64.b64decode(b"".join(lines[1:-1]), validate=True)
        except ValueError:
            raise OSError("SFTP private key format invalid") from None
        if not decoded.startswith(b"openssh-key-v1\x00"):
            raise OSError("SFTP private key format invalid")
    else:
        _require_ascii_secret_line_v1(raw)


def _handoff_qdrant_secret_v1(
    path: Path,
    *,
    producer_uid: int,
    producer_gid: int,
    consumer_uid: int,
    consumer_gid: int,
    management_key: bytearray,
    action_code: str,
    payload: Mapping[str, object],
) -> None:
    """保持同一 inode 打开，验签和绑定后原地转交冻结消费者 UID。"""

    descriptor = os.open(path, os.O_RDONLY | int(getattr(os, "O_NOFOLLOW", 0)) | _task_files._O_CLOEXEC_V1)
    raw = bytearray()
    try:
        before = os.fstat(descriptor)
        named = os.lstat(path)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or (before.st_uid, before.st_gid)
            not in {(producer_uid, producer_gid), (consumer_uid, consumer_gid)}
            or stat.S_IMODE(before.st_mode) != 0o400
            or not 0 < before.st_size <= _MAXIMUM_QDRANT_SECRET_BYTES
            or not os.path.samestat(before, named)
        ):
            raise OSError("produced secret identity")
        offset = 0
        while offset < before.st_size:
            chunk = os.pread(descriptor, min(4096, before.st_size - offset), offset)
            if not chunk:
                raise OSError("produced secret short read")
            raw.extend(chunk)
            offset += len(chunk)
        _require_ascii_secret_line_v1(raw)
        _require_qdrant_hs256_signature_v1(raw, management_key=management_key)
        if action_code == QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value:
            _validate_writer_token_binding_v1(raw, payload=payload)
        elif action_code == QdrantControlActionV1.SNAPSHOT_CREDENTIAL_ISSUE.value:
            _validate_snapshot_token_binding_v1(raw, payload=payload)
        else:
            raise OSError("produced secret action")
        after_validation = os.fstat(descriptor)
        if not same_file_snapshot_v1(before, after_validation) or not os.path.samestat(
            after_validation,
            os.lstat(path),
        ):
            raise OSError("produced secret changed")
        if before.st_uid == producer_uid:
            os.fchown(descriptor, consumer_uid, consumer_gid)
            os.fchmod(descriptor, 0o400)
            os.fsync(descriptor)
        handed = os.fstat(descriptor)
        if (
            handed.st_uid != consumer_uid
            or handed.st_gid != consumer_gid
            or stat.S_IMODE(handed.st_mode) != 0o400
            or (handed.st_dev, handed.st_ino, handed.st_size) != (before.st_dev, before.st_ino, before.st_size)
            or not os.path.samestat(handed, os.lstat(path))
        ):
            raise OSError("produced secret handoff")
    finally:
        raw[:] = b"\x00" * len(raw)
        os.close(descriptor)


def _require_qdrant_hs256_signature_v1(raw: bytearray, *, management_key: bytearray) -> None:
    """用宿主独占的 Qdrant 管理密钥验证 JWT HS256 签名，不回显任何字节。"""

    segments = bytes(raw).split(b".")
    if len(segments) != 3 or any(not segment for segment in segments):
        raise QdrantCredentialError("Qdrant JWT 结构无效")
    expected = base64.urlsafe_b64encode(
        hmac.digest(bytes(management_key), segments[0] + b"." + segments[1], "sha256")
    ).rstrip(b"=")
    if not hmac.compare_digest(expected, segments[2]):
        raise QdrantCredentialError("Qdrant JWT HS256 签名无效")


def _validate_writer_token_binding_v1(raw: bytearray, *, payload: Mapping[str, object]) -> None:
    """复用 Qdrant 凭据协议的严格声明校验，把 writer JWT 绑定到领取任务。"""

    attempt_ref = payload.get("attempt_ref")
    collection_ref = payload.get("collection_ref")
    credential_ref = payload.get("writer_credential_ref")
    expires_at = payload.get("credential_expires_at")
    if not all(isinstance(value, str) and value for value in (attempt_ref, collection_ref, credential_ref, expires_at)):
        raise QdrantCredentialError("writer JWT 任务绑定缺失")
    matched = RETRIEVAL_COLLECTION.fullmatch(str(collection_ref))
    if matched is None:
        raise QdrantCredentialError("writer JWT collection 绑定无效")
    reuse_collection = payload.get("reuse_collection_ref")
    if reuse_collection is not None and not isinstance(reuse_collection, str):
        raise QdrantCredentialError("writer JWT 复用集合绑定无效")
    validation_copy = bytearray(raw)
    consume_qdrant_writer_jwt_handoff_v1(
        validation_copy,
        attempt_ref=str(attempt_ref),
        collection_ref=str(collection_ref),
        writer_credential_ref=str(credential_ref),
        credential_collection_ref=credential_collection_ref(matched["space"]),
        credential_expires_at=parse_outbox_utc_timestamp_v1(expires_at, field_name="credential_expires_at"),
        reuse_collection_ref=reuse_collection,
    )


def _validate_snapshot_token_binding_v1(raw: bytearray, *, payload: Mapping[str, object]) -> None:
    """把 snapshot JWT 的 header、subject、到期时刻和唯一只读 collection 全量绑定。"""

    backup_set_ref = payload.get("backup_set_ref")
    collection_ref = payload.get("collection_ref")
    expires_at = payload.get("credential_expires_at")
    if (
        not isinstance(backup_set_ref, str)
        or not _records._is_uuidv7_v1(backup_set_ref)
        or not isinstance(collection_ref, str)
        or RETRIEVAL_COLLECTION.fullmatch(collection_ref) is None
        or not isinstance(expires_at, str)
    ):
        raise QdrantCredentialError("snapshot JWT backup_set 绑定缺失")
    segments = bytes(raw).split(b".")
    try:
        header = decode_jwt_object(segments[0].decode("ascii"), field_name="header")
        claims = decode_jwt_object(segments[1].decode("ascii"), field_name="claims")
    except (UnicodeDecodeError, QdrantCredentialError):
        raise QdrantCredentialError("snapshot JWT JSON 无效") from None
    if header != {"alg": "HS256", "typ": "JWT"}:
        raise QdrantCredentialError("snapshot JWT header 无效")
    expected_claims = {
        "sub": backup_set_ref,
        "exp": int(parse_outbox_utc_timestamp_v1(expires_at, field_name="credential_expires_at").timestamp()) - 30,
        "access": [{"collection": collection_ref, "access": "r"}],
    }
    if type(claims.get("exp")) is not int or claims != expected_claims:
        raise QdrantCredentialError("snapshot JWT 任务绑定不一致")


def _writer_secret_operation_ref_v1(task_input: OneShotTaskInputV1) -> str:
    """撤权、独立负向验证及清理共用数据库绑定的原构建操作；取消操作不拥有原凭据。"""
    payload = task_input.task_input_object()
    if payload.get("action_code") == QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value:
        return task_input.operation_ref
    operation = payload.get("writer_operation_ref")
    if (payload.get("action_code") != QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value
            or not isinstance(operation, str) or not _records._is_uuidv7_v1(operation)):
        raise LocalLauncherFailure("writer_credential_operation_identity_invalid")
    return operation


def _remove_revoked_writer_secret_v1(
    directory: Path, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> None:
    """采纳撤销结果后幂等删除 operation writer JWT 与精确空目录。"""

    try:
        value = _task_files._read_runtime_directory_or_sync_absence_v1(directory, deployment_paths=deployment_paths)
        if value is None:
            return
        if (value.st_uid, value.st_gid, stat.S_IMODE(value.st_mode)) != (0, 0, 0o700):
            raise OSError("writer secret directory identity")
    except OSError:
        raise LocalLauncherFailure("task_produced_secret_invalid") from None
    try:
        members = sorted(os.listdir(directory))
    except OSError:
        raise LocalLauncherFailure("task_produced_secret_invalid") from None
    if members not in ([], [_profiles._QDRANT_WRITER_SECRET_ID]):
        raise LocalLauncherFailure("task_produced_secret_invalid")
    try:
        _unlink_exact_owned_file_v1(
            directory / _profiles._QDRANT_WRITER_SECRET_ID,
            owner_pairs=frozenset(
                {(IMPORT_BUILD_WORKER_UID_V1, IMPORT_BUILD_WORKER_GID_V1)}
            ),
            mode=0o400,
            deployment_paths=deployment_paths,
        )
        _task_files._fsync_directory_path_v1(directory)
        _task_files._rmdir_deployment_directory_v1(directory, deployment_paths=deployment_paths, durable=True)
    except OSError:
        raise LocalLauncherFailure("task_produced_secret_invalid") from None


def _resolve_mount_path_v1(template: str, values: Mapping[str, str]) -> str:
    """替换全部登记占位符并拒绝路径逃逸、相对路径或宽根。"""

    if not isinstance(template, str) or not template.startswith("/"):
        raise LocalLauncherFailure("task_mount_capability_invalid")

    def replace(match: re.Match[str]) -> str:
        value = values.get(match.group(1))
        if value is None or "/" in value or value in {".", ".."}:
            raise LocalLauncherFailure("task_mount_capability_unavailable")
        return value

    resolved = _profiles._PLACEHOLDER.sub(replace, template)
    if (
        "<" in resolved
        or ">" in resolved
        or "//" in resolved
        or any(part in {"", ".", ".."} for part in resolved.split("/")[1:])
    ):
        raise LocalLauncherFailure("task_mount_capability_invalid")
    return resolved


def _require_secret_file_v1(path: Path, *, owner_uid: int, owner_gid: int, mode: int = 0o400) -> None:
    """核对登记属主和权限；仅 SSH 公钥调用方明确要求 0444。"""

    value = os.lstat(path)
    if (
        not stat.S_ISREG(value.st_mode)
        or value.st_nlink != 1
        or value.st_uid != owner_uid
        or value.st_gid != owner_gid
        or stat.S_IMODE(value.st_mode) != mode
    ):
        raise LocalLauncherFailure("task_secret_capability_unavailable")


def _read_bounded_proc_file_v1(path: Path, *, maximum_bytes: int = 65_536) -> bytes:
    """有界读取 proc 文本；proc 文件允许 st_size 为零。"""

    descriptor = os.open(path, os.O_RDONLY | int(getattr(os, "O_NOFOLLOW", 0)) | _task_files._O_CLOEXEC_V1)
    try:
        chunks: list[bytes] = []
        total = 0
        while total <= maximum_bytes:
            chunk = os.read(descriptor, min(4096, maximum_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total == 0 or total > maximum_bytes:
            raise OSError("proc file size")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _read_process_starttime_ticks_v1(proc_root: Path, pid: int) -> int:
    """从受配根下的 proc stat 读取 PID 复用保护字段。"""

    if not isinstance(proc_root, Path) or not is_host_absolute_path_v1(proc_root) or type(pid) is not int or pid <= 1:
        raise ValueError("process identity")
    payload = _read_bounded_proc_file_v1(proc_root / str(pid) / "stat", maximum_bytes=16_384)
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


def _read_boot_id_v1(path: Path) -> str:
    """读取规范 UUID boot_id。"""

    value = _read_bounded_proc_file_v1(path).decode("ascii").strip()
    parsed = UUID(value)
    if str(parsed) != value:
        raise ValueError("boot id")
    return value


def _producer_result_state_v1(path: Path) -> OneShotProducerResultStateV1:
    """只观察唯一 result.json 的存在和基础文件合法性。"""

    try:
        value = os.lstat(path)
    except FileNotFoundError:
        return OneShotProducerResultStateV1.ABSENT
    if stat.S_ISREG(value.st_mode) and value.st_nlink == 1 and 0 < value.st_size <= 1_048_576:
        return OneShotProducerResultStateV1.PRESENT
    return OneShotProducerResultStateV1.INVALID


def _remove_task_runtime_files_v1(
    input_path: Path,
    producer_context_path: Path,
    input_directory: Path,
    request_path: Path | None,
    result_directory: Path,
    *,
    task_input: OneShotTaskInputV1 | None,
    secret_directory: Path,
    secret_ids: tuple[str, ...],
    secret_owner_uid: int,
    secret_owner_gid: int,
    produced_secret_directory: Path | None,
    produced_secret_ids: tuple[str, ...],
    keep_result: bool,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """仅清理记录的精确文件、Secret 与空目录；监督退出时保留 producer 结果。"""

    result_present = _task_files._read_runtime_directory_or_sync_absence_v1(
        result_directory, deployment_paths=deployment_paths,
    ) is not None
    _require_result_directory_v1(
        result_directory,
        owner_pairs=frozenset({(0, 0), (secret_owner_uid, secret_owner_gid)}),
        result_name="result.json", missing_ok=True, deployment_paths=deployment_paths,
    )
    if _task_files._read_runtime_directory_or_sync_absence_v1(
        input_directory, deployment_paths=deployment_paths,
    ) is not None:
        if _task_additional_input_names_v1(task_input):
            _task_files._unlink_deployment_file_v1(
                input_directory / "application-host-observation.json", missing_ok=True,
                deployment_paths=deployment_paths,
            )
        _task_files._unlink_deployment_file_v1(input_path, missing_ok=True, deployment_paths=deployment_paths)
        _task_files._unlink_deployment_file_v1(
            producer_context_path, missing_ok=True, deployment_paths=deployment_paths,
        )
        _remove_empty_runtime_directory_v1(input_directory, deployment_paths=deployment_paths)
    if request_path is not None and _task_files._read_runtime_directory_or_sync_absence_v1(
        request_path.parent, deployment_paths=deployment_paths,
    ) is not None:
        _task_files._unlink_deployment_file_v1(request_path, missing_ok=True, deployment_paths=deployment_paths)
        _remove_empty_runtime_directory_v1(request_path.parent, deployment_paths=deployment_paths)
    _cleanup_secret_directory_v1(
        secret_directory,
        secret_ids=secret_ids,
        owner_uid=secret_owner_uid,
        owner_gid=secret_owner_gid,
        deployment_paths=deployment_paths,
    )
    if produced_secret_directory is not None:
        _cleanup_produced_secret_directory_v1(
            produced_secret_directory,
            produced_secret_ids=produced_secret_ids,
            owner_uid=secret_owner_uid,
            owner_gid=secret_owner_gid,
            deployment_paths=deployment_paths,
        )
    if keep_result or not result_present:
        return
    producer_result = result_directory / "result.json"
    _task_files._unlink_deployment_file_v1(
        producer_result,
        missing_ok=True,
        deployment_paths=deployment_paths,
        parent_owner_pairs=frozenset({(0, 0), (secret_owner_uid, secret_owner_gid)}),
    )
    _remove_empty_runtime_directory_v1(result_directory, deployment_paths=deployment_paths)


def _remove_empty_runtime_directory_v1(
    directory: Path, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> None:
    """只接受目录已不存在或当前精确目录为空；未知成员必须失败关闭。"""

    try:
        _task_files._rmdir_deployment_directory_v1(directory, deployment_paths=deployment_paths, durable=True)
    except FileNotFoundError:
        return
    except OSError:
        raise LocalLauncherFailure("broker_cleanup_failed") from None


def _cleanup_secret_directory_v1(
    directory: Path,
    *,
    secret_ids: tuple[str, ...],
    owner_uid: int,
    owner_gid: int,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """只删除 profile 登记的 operation-scoped Secret，额外文件使清理失败。"""

    try:
        value = _task_files._read_runtime_directory_or_sync_absence_v1(directory, deployment_paths=deployment_paths)
    except OSError as error:
        raise LocalLauncherFailure("broker_cleanup_failed") from error
    if value is None:
        return
    if (
        not stat.S_ISDIR(value.st_mode)
        or value.st_uid != 0
        or value.st_gid != 0
        or stat.S_IMODE(value.st_mode) != 0o700
    ):
        raise LocalLauncherFailure("broker_cleanup_failed")
    if not secret_ids:
        _remove_empty_runtime_directory_v1(directory, deployment_paths=deployment_paths)
        return
    if (owner_uid, owner_gid) == (EVALUATION_EXECUTION_UID_V1, EVALUATION_EXECUTION_GID_V1):
        # 原容器已退出或精确删除；异常宿主留下的控制目录仍只包含这一已登记 socket。
        control = directory / "control"
        try:
            info = control.lstat()
        except FileNotFoundError:
            pass
        else:
            if (not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid) != (0, 0)
                    or stat.S_IMODE(info.st_mode) != 0o755 or not set(os.listdir(control)) <= {"control.sock"}):
                raise LocalLauncherFailure("evaluation_control_cleanup_unknown")
            socket_path = control / "control.sock"
            try:
                info = socket_path.lstat()
            except FileNotFoundError:
                pass
            else:
                if (
                    not stat.S_ISSOCK(info.st_mode)
                    or (info.st_uid, info.st_gid) != (EVALUATION_EXECUTION_UID_V1, EVALUATION_EXECUTION_GID_V1)
                    or stat.S_IMODE(info.st_mode) != 0o600
                ):
                    raise LocalLauncherFailure("evaluation_control_cleanup_unknown")
                _task_files._unlink_deployment_file_v1(socket_path, deployment_paths=deployment_paths)
            _remove_empty_runtime_directory_v1(control, deployment_paths=deployment_paths)
    for secret_id in secret_ids:
        path = directory / secret_id
        try:
            _unlink_exact_owned_file_v1(
                path,
                owner_pairs=frozenset({(0, 0), (owner_uid, owner_gid)}),
                mode=_secret_file_mode_v1(secret_id),
                deployment_paths=deployment_paths,
            )
        except OSError:
            raise LocalLauncherFailure("broker_cleanup_failed") from None
    _remove_empty_runtime_directory_v1(directory, deployment_paths=deployment_paths)


def _cleanup_produced_secret_directory_v1(
    directory: Path,
    *,
    produced_secret_ids: tuple[str, ...],
    owner_uid: int,
    owner_gid: int,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """容器已确认删除后，只移除登记叶并要求 operation 目录确实为空。"""

    try:
        value = _task_files._read_runtime_directory_or_sync_absence_v1(directory, deployment_paths=deployment_paths)
    except OSError as error:
        raise LocalLauncherFailure("broker_cleanup_failed") from error
    if value is None:
        return
    if (
        not stat.S_ISDIR(value.st_mode)
        or (value.st_uid, value.st_gid) not in {(0, 0), (owner_uid, owner_gid)}
        or stat.S_IMODE(value.st_mode) != 0o700
    ):
        raise LocalLauncherFailure("broker_cleanup_failed")
    for secret_id in produced_secret_ids:
        path = directory / secret_id
        try:
            member = os.lstat(path)
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISREG(member.st_mode)
            or member.st_nlink != 1
            or (member.st_uid, member.st_gid) != (owner_uid, owner_gid)
            or stat.S_IMODE(member.st_mode) != 0o400
        ):
            raise LocalLauncherFailure("broker_cleanup_failed")
        _task_files._unlink_deployment_file_v1(
            path, deployment_paths=deployment_paths, parent_owner_pairs=frozenset({(owner_uid, owner_gid)})
        )
    try:
        _task_files._rmdir_deployment_directory_v1(directory, deployment_paths=deployment_paths, durable=True)
    except OSError:
        raise LocalLauncherFailure("broker_cleanup_failed") from None


def _clock_boottime_ns_v1() -> int:
    """读取计入休眠的单调时钟。"""

    if os.name != "posix" or not hasattr(time, "CLOCK_BOOTTIME"):
        raise LocalLauncherFailure("broker_monotonic_clock_unavailable")
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


def _utc_now_v1() -> datetime:
    """返回 UTC 诊断墙钟。"""

    return datetime.now(UTC)


__all__ = [
    "PosixDockerOneShotHostTaskEngineV1",
]
