"""在宿主上执行冻结 Docling 与 ClamAV 子任务的唯一生产适配器。

该适配器只接受 broker 已形成的类型化任务；镜像、入口、资源、环境、挂载和
宿主固定路径全部来自当前发布基线。Docker 执行复用共用有界执行器，子容器只
登记完整 ID，并在返回前或异常清理时按该 ID 证明不存在。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import select
import stat
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Final

from agent_contracts.deployment.clamav import (
    CLAMAV_CHANNEL_TARGET_V1,
    CLAMAV_CLIENT_COMMAND_V1,
    CLAMAV_ENGINE_CONFIG_TARGET_V1,
    CLAMAV_GENERATION_ENV_V1,
    CLAMAV_PROTOCOL_V1,
    CLAMAV_SCANNER_GID_V1,
    CLAMAV_SCANNER_UID_V1,
    CLAMAV_SIGNATURE_MEMBER_NAMES_V1,
    CLAMAV_SOCKET_TARGET_V1,
    clamav_engine_config_v1,
    clamav_engine_paths_v1,
)
from agent_contracts.deployment.oci import (
    ContainerImageIdentityError,
    LocalLinuxAmd64ImageLockV1,
    immutable_reference_from_tag_v1,
    select_local_immutable_reference_v1,
    verify_local_linux_amd64_image_v1,
)
from agent_contracts.deployment.runtime_layout import (
    CONTAINER_SECRET_ROOT_PATH,
    HOST_DOCKER_EXECUTABLE_PATH,
    ISOLATED_KNOWLEDGE_RUN_LABEL,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_DOCLING_RUNTIME_VERIFICATION_RECORD_PATH,
    KNOWLEDGE_DOCUMENT_PARSER_SOCKET_ROOT_PATH,
)
from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from host_filesystem.file_identity import same_file_snapshot_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.document_processing._clamav_signature_source import (
    CLAMAV_SIGNATURE_SOURCE_PATH_V1,
    CLAMAV_VERIFICATION_RECORD_PATH_V1,
    observe_clamav_signature_source_v1,
)
from knowledge_base.adapters.execution._clamav_peer import ping_clamav_peer_v1
from knowledge_base.adapters.execution.content_task_broker_process import (
    ContentTaskBrokerNestedContainerOwnerV1,
    publish_content_task_broker_nested_container_id_v1,
    publish_content_task_broker_nested_owner_v1,
    retire_content_task_broker_nested_owner_v1,
)
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.adapters.execution.linux_launcher_proofs import CandidateLockedLauncherProofsV1
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
from knowledge_base.adapters.governance.binding_record_verifier import RegisteredBindingProofV1
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_GID_V1, IMPORT_BUILD_WORKER_UID_V1
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.foundation.wire_uint64 import encode_positive_uint64_decimal_v1
from knowledge_base.domain.governance.binding_identity import KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1
from knowledge_base.domain.import_processing.document_parser import (
    DOCUMENT_PARSER_GID_V1,
    DOCUMENT_PARSER_SOCKET_NAME_V1,
    DOCUMENT_PARSER_UID_V1,
    DocumentParserActionV1,
)
from knowledge_base.ports.content_task_broker_host import (
    ContentBrokerChildHandleV1,
    ContentBrokerLockedProfileV1,
    ContentBrokerMalwareExecutionV1,
    ContentBrokerMalwareLaunchV1,
    ContentBrokerMalwareOutcomeV1,
    ContentBrokerParentIdentityV1,
    ContentBrokerParserLaunchV1,
    ContentBrokerSignatureFileV1,
    ContentBrokerSignatureSnapshotV1,
)
from knowledge_base.ports.document_processing import MalwareScanStageV1
from runtime_control.container_identity import (
    broker_peer_container_id_v1,
    is_full_docker_container_id_v1,
    validate_broker_peer_cgroup_v1,
)
from runtime_control.docker import (
    DockerBindMountV1,
    DockerClientEnvironmentV1,
    DockerContainerLifecycleV1,
    DockerContainerSpecV1,
    DockerExecutionGuardV1,
    DockerExecutorFailure,
    DockerNetworkPlanV1,
    DockerTmpfsModeV1,
    DockerTmpfsMountV1,
    DockerTmpfsOptionV1,
    DockerTmpfsTargetV1,
    PosixBoundedDockerExecutorV1,
)

_DOCKER: Final[Path] = Path(HOST_DOCKER_EXECUTABLE_PATH)
_DOCKER_SOCKET: Final[Path] = DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET.daemon_socket_path_v1
_CANDIDATE_LOCK: Final[Path] = Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)
_DOCLING_RUNTIME_CHECK: Final[Path] = Path(KNOWLEDGE_DOCLING_RUNTIME_VERIFICATION_RECORD_PATH)
_PROC_ROOT: Final[Path] = Path("/proc")

_BROKER_ENTRYPOINT_CODE: Final[str] = "knowledge_base.workers.content_task_broker_once:run_broker_v1"
_SCANNER_BINDING_ID: Final[str] = "clamav-signature-bundle"
_SCANNER_PROCEDURE_ID: Final[str] = "bind:clamav-signature-bundle:v1"
_SCANNER_PROBE_FUNCTION: Final[str] = "compose_clamav_signature_bundle_record"
_PARENT_SERVICE_CODE: Final[str] = "kb-import-build-worker"
_PARSER_TASK_CODE: Final[str] = "kb-parser-once"
_SCANNER_TASK_CODE: Final[str] = "kb-clamav-once"
_PARSER_ENTRYPOINT: Final[tuple[str, ...]] = (
    "/usr/local/bin/python",
    "-m",
    "knowledge_base.workers.document_parser_once",
)
_HARDENED_TMPFS_OPTIONS: Final[tuple[DockerTmpfsOptionV1, ...]] = (
    DockerTmpfsOptionV1.NODEV,
    DockerTmpfsOptionV1.NOEXEC,
    DockerTmpfsOptionV1.NOSUID,
)
_PARSER_WORK_TMPFS: Final[DockerTmpfsMountV1] = DockerTmpfsMountV1(
    target=DockerTmpfsTargetV1.WORKSPACE,
    size_mib=2048,
    uid=DOCUMENT_PARSER_UID_V1,
    gid=DOCUMENT_PARSER_GID_V1,
    mode=DockerTmpfsModeV1.OWNER_ONLY,
    options=_HARDENED_TMPFS_OPTIONS,
)
_SCANNER_TMPFS: Final[DockerTmpfsMountV1] = DockerTmpfsMountV1(
    target=DockerTmpfsTargetV1.TEMPORARY,
    size_mib=1024,
    uid=CLAMAV_SCANNER_UID_V1,
    gid=CLAMAV_SCANNER_GID_V1,
    mode=DockerTmpfsModeV1.OWNER_ONLY,
    options=_HARDENED_TMPFS_OPTIONS,
)
_SHA256: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_UUIDV7: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_CONTAINER_ID: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_VERIFICATION_REF: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{32}")
_MAX_CANDIDATE_BYTES: Final[int] = 1_048_576
_MAX_RUNTIME_CHECK_BYTES: Final[int] = 65_536
_MAX_PROC_BYTES: Final[int] = 1_048_576
_MAX_SCANNER_INPUT_BYTES: Final[int] = 500 * (1 << 20)
_SCAN_STAGE_INPUT_BYTES: Final[Mapping[MalwareScanStageV1, int]] = MappingProxyType(
    {
        MalwareScanStageV1.RAW: 100 * (1 << 20),
        MalwareScanStageV1.CANONICAL: 500 * (1 << 20),
    }
)
_SCANNER_RUNTIME_SECONDS: Final[int] = 120
_PARSER_RUNTIME_SECONDS: Final[int] = 600
_SOCKET_READY_POLL_SECONDS: Final[float] = 0.05
_READ_CHUNK_BYTES: Final[int] = 65_536
_RESERVED_GPU_ENVIRONMENT_KEYS: Final[frozenset[str]] = frozenset(
    {"CUDA_VISIBLE_DEVICES", "NVIDIA_DRIVER_CAPABILITIES", "NVIDIA_VISIBLE_DEVICES"}
)
_CHILD_LABEL_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "com.lyraflock-kb.candidate-lock-digest",
        "com.lyraflock-kb.operation-ref",
        "com.lyraflock-kb.task-code",
        "com.lyraflock-kb.task-ref",
    }
)


class ContentTaskBrokerHostFailure(RuntimeError):
    """固定宿主能力、身份或子任务生命周期不满足冻结合同。"""

    def __init__(self, failure_code: str) -> None:
        """保存可稳定映射到父流程的宿主失败代码。

        参数:
            failure_code（str）表示冻结清单中的宿主失败代码。
        """

        super().__init__(failure_code)
        self.failure_code = failure_code


@dataclass(frozen=True, slots=True)
class ContentBrokerArtifactsV1:
    """当前部署核实的代理和运行制品。解析与扫描共用这些身份形成操作凭据。"""

    entrypoint: str
    launcher_digest: str
    project_manifest: str
    parser_manifest: str
    parser_policy: str
    parser_runtime_record: str

    def __post_init__(self) -> None:
        if not self.entrypoint or not all(_SHA256.fullmatch(value) for value in (
                self.launcher_digest, self.project_manifest, self.parser_manifest,
                self.parser_policy, self.parser_runtime_record)):
            raise ValueError("content_task_broker_artifacts_invalid")


@dataclass(frozen=True, slots=True)
class _LockedRuntimeV1:
    baseline: KnowledgeContractBaselineV1
    profile: ContentBrokerLockedProfileV1
    project_image_manifest_digest: str
    docling_image_reference: str
    scanner_image_reference: str
    scanner_image_manifest_digest: str


@dataclass(frozen=True, slots=True)
class _DockerSocketSnapshotV1:
    identity: os.stat_result


@dataclass(frozen=True, slots=True)
class _SignatureSnapshotStateV1:
    operation_ref: str
    path: Path
    directory: os.stat_result
    files: tuple[tuple[str, os.stat_result], ...]
    verification_digest: str
    result: ContentBrokerSignatureSnapshotV1


@dataclass(frozen=True, slots=True)
class _ActiveChildV1:
    handle: ContentBrokerChildHandleV1
    docker_socket: _DockerSocketSnapshotV1


@dataclass(frozen=True, slots=True)
class _PersistedNestedOwnerV1:
    owner: ContentTaskBrokerNestedContainerOwnerV1
    spec: DockerContainerSpecV1
    operation_root_descriptor: int


def _linux_boottime_ns_v1() -> int:
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


class PosixContentTaskBrokerHostV1:
    """以单一活动容器 ledger 实现固定 Docling/ClamAV 宿主动作。"""

    def __init__(
        self,
        *,
        docker_executor: PosixBoundedDockerExecutorV1 | None = None,
        baseline_resolver: KnowledgeContractBaselineResolverV1 | None = None,
        proofs: CandidateLockedLauncherProofsV1 | None = None,
        deployed_artifacts: ContentBrokerArtifactsV1 | None = None,
        boottime_ns: Callable[[], int] | None = None,
        deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    ) -> None:
        """组装一次操作独占的 Docker 子任务宿主及其身份解析依赖。

        参数:
            docker_executor（PosixBoundedDockerExecutorV1 | None）表示受限 Docker 执行器；为空时创建正式实现。
            baseline_resolver（KnowledgeContractBaselineResolverV1 | None）表示当前知识合同基线解析器；
                为空时创建正式实现。
            proofs（CandidateLockedLauncherProofsV1 | None）表示启动器与镜像证明读取器；为空时创建正式实现。
            boottime_ns（Callable[[], int] | None）表示单调启动时钟读取函数；为空时读取 Linux boottime。
            deployment_paths（DeploymentPathsV1）表示 selector 入口已绑定的部署根；生产默认保持固定路径。
        """

        if docker_executor is not None and (
            not isinstance(docker_executor, PosixBoundedDockerExecutorV1)
            or docker_executor.docker_binary_v1 != _DOCKER
            or docker_executor.client_environment_v1 is not DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET
        ):
            raise ValueError("content task broker Docker executor 无效")
        self._docker = docker_executor or PosixBoundedDockerExecutorV1(
            docker_binary=_DOCKER,
            client_environment=DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET,
        )
        self._deployment_paths = deployment_paths
        self._baseline = baseline_resolver or KnowledgeContractBaselineResolverV1(deployment_paths=deployment_paths)
        self._proofs = proofs or CandidateLockedLauncherProofsV1(deployment_paths=deployment_paths)
        self._deployed_artifacts = deployed_artifacts
        self._boottime_ns = boottime_ns or _linux_boottime_ns_v1
        self._locked: _LockedRuntimeV1 | None = None
        self._operation_ref: str | None = None
        self._parent: ContentBrokerParentIdentityV1 | None = None
        self._parent_connection_verified = False
        self._signature_snapshot: _SignatureSnapshotStateV1 | None = None
        self._active: _ActiveChildV1 | None = None
        self._persisted_owner: _PersistedNestedOwnerV1 | None = None
        self._ledger_lock = threading.Lock()

    def _read_deployment_record_v1(self, path: Path, *, mode: int, maximum_bytes: int) -> bytes:
        """按同一批准根稳定读取实际部署记录，内容身份仍由既有合同验证。"""

        if self._deployment_paths.approved_root is None:
            return read_trusted_root_regular_v1(path, mode=mode, maximum_bytes=maximum_bytes)
        return read_trusted_root_regular_v1(
            self._deployment_paths.host_path(path),
            mode=mode,
            maximum_bytes=maximum_bytes,
            approved_root=self._deployment_paths.approved_root,
        )

    def load_locked_profile(
        self,
        *,
        operation_ref: str,
        operation_root_descriptor: int,
        deadline_boottime_ns: int,
        lifecycle_control_descriptor: int,
    ) -> ContentBrokerLockedProfileV1:
        """直接重算当前发布、三个注册 proof 和两个锁定子镜像身份。

        参数:
            operation_ref（str）表示本次资料处理操作的 UUIDv7。
            operation_root_descriptor（int）表示已打开且身份稳定的操作根目录描述符。
            deadline_boottime_ns（int）表示按 Linux boottime 计量的操作绝对截止时刻。
            lifecycle_control_descriptor（int）表示父流程生命周期控制描述符。

        返回:
            ContentBrokerLockedProfileV1: 返回与当前冻结版本和本机镜像逐项一致的运行配置。
        """

        if self._locked is not None or self._operation_ref is not None:
            raise ContentTaskBrokerHostFailure("content_task_broker_profile_reused")
        _require_uuidv7_v1(operation_ref)
        _require_operation_root_v1(operation_root_descriptor, operation_ref=operation_ref)
        self._require_live_deadline_v1(deadline_boottime_ns, lifecycle_control_descriptor)
        # 后续安装事实读取失败时仍需用已核对的操作身份执行空清理，不覆盖最初的失败原因。
        self._operation_ref = operation_ref
        try:
            baseline = self._baseline.resolve()
            artifacts = self._deployed_artifacts or self._installed_artifacts(baseline)
            candidate_raw = self._read_deployment_record_v1(
                _CANDIDATE_LOCK,
                mode=0o444,
                maximum_bytes=_MAX_CANDIDATE_BYTES,
            )
            if not hmac.compare_digest(_digest_bytes_v1(candidate_raw), baseline.candidate_lock_digest):
                raise ValueError("candidate digest")
            candidate = _decode_unique_json_mapping_v1(candidate_raw)
            runtime_raw = self._read_deployment_record_v1(
                _DOCLING_RUNTIME_CHECK,
                mode=0o440,
                maximum_bytes=_MAX_RUNTIME_CHECK_BYTES,
            )
            runtime_check = _decode_unique_json_mapping_v1(runtime_raw)
            if not hmac.compare_digest(
                _digest_bytes_v1(runtime_raw),
                artifacts.parser_runtime_record,
            ) or not hmac.compare_digest(runtime_raw, canonical_json_bytes_v1(runtime_check)):
                raise ValueError("docling runtime proof")
            locked = _resolve_locked_runtime_v1(
                candidate,
                baseline=baseline,
                artifacts=artifacts,
                docling_runtime_check=runtime_check,
            )
            images = self._docker.run_guarded(
                (str(_DOCKER), "image", "ls", "--all", "--digests", "--no-trunc", "--format", "{{json .}}"),
                guard=_docker_guard_v1(deadline_boottime_ns, lifecycle_control_descriptor), check=True,
            )
            # 离线核验记录保留构建仓库位置。执行时按同一平台清单选择本机已有的仓库引用。
            locked = replace(
                locked,
                docling_image_reference=select_local_immutable_reference_v1(
                    locked.profile.docling_image_manifest_digest, images.stdout,
                ),
                scanner_image_reference=select_local_immutable_reference_v1(
                    locked.scanner_image_manifest_digest,
                    images.stdout,
                ),
            )
            self._verify_local_image_v1(
                locked.docling_image_reference,
                locked.profile.docling_image_manifest_digest,
                deadline_boottime_ns=deadline_boottime_ns,
                lifecycle_descriptors=(lifecycle_control_descriptor,),
            )
            self._verify_local_image_v1(
                locked.scanner_image_reference,
                locked.scanner_image_manifest_digest,
                deadline_boottime_ns=deadline_boottime_ns,
                lifecycle_descriptors=(lifecycle_control_descriptor,),
            )
        except ContentTaskBrokerHostFailure:
            raise
        except (ContainerImageIdentityError, DockerExecutorFailure, OSError, RuntimeError, TypeError, ValueError):
            raise ContentTaskBrokerHostFailure("content_task_broker_locked_profile_invalid") from None
        self._locked = locked
        return locked.profile

    def _installed_artifacts(self, baseline: KnowledgeContractBaselineV1) -> ContentBrokerArtifactsV1:
        observed = datetime.now(UTC)
        launcher = self._proofs.prove_launcher(baseline, observed)
        project = self._proofs.prove_project_image(baseline, observed)
        parser = self._proofs.prove_parser_image(baseline, observed)
        return ContentBrokerArtifactsV1(
            _BROKER_ENTRYPOINT_CODE, _proof_digest_v1(launcher, "launcher_digest"),
            _proof_digest_v1(project, "final_linux_amd64_manifest_digest"),
            _proof_digest_v1(parser, "final_linux_amd64_manifest_digest"),
            _proof_digest_v1(parser, "parser_policy_digest"), _proof_digest_v1(parser, "offline_build_proof_digest"),
        )

    def verify_parent_launch(
        self,
        identity: ContentBrokerParentIdentityV1,
        *,
        deadline_boottime_ns: int,
        lifecycle_control_descriptor: int,
    ) -> None:
        """在 ACK 前要求父容器仍处于 created 且标签、镜像和资源身份精确。

        参数:
            identity（ContentBrokerParentIdentityV1）表示待绑定的父容器完整身份。
            deadline_boottime_ns（int）表示按 Linux boottime 计量的操作绝对截止时刻。
            lifecycle_control_descriptor（int）表示父流程生命周期控制描述符。
        """

        self._require_live_deadline_v1(deadline_boottime_ns, lifecycle_control_descriptor)
        if self._parent is not None:
            raise ContentTaskBrokerHostFailure("content_task_broker_parent_identity_reused")
        locked = self._locked_runtime_v1()
        _require_parent_identity_v1(identity, operation_ref=self._operation_ref_v1())
        if identity.parent_service_code != _PARENT_SERVICE_CODE or not hmac.compare_digest(
            identity.parent_image_manifest_digest,
            locked.project_image_manifest_digest,
        ):
            raise ContentTaskBrokerHostFailure("content_task_broker_parent_identity_invalid")
        socket_before = _docker_socket_snapshot_v1()
        guard = _docker_guard_v1(deadline_boottime_ns, lifecycle_control_descriptor)
        row = self._inspect_parent_v1(identity, guard=guard)
        parent_image = _mapping_v1(row.get("Config")).get("Image")
        if not isinstance(parent_image, str):
            raise ContentTaskBrokerHostFailure("content_task_broker_parent_identity_invalid")
        self._verify_local_image_v1(
            parent_image,
            identity.parent_image_manifest_digest,
            deadline_boottime_ns=deadline_boottime_ns,
            lifecycle_descriptors=(lifecycle_control_descriptor,),
        )
        _require_parent_container_v1(
            row,
            identity=identity,
            locked=locked,
            required_status="created",
        )
        _require_docker_socket_unchanged_v1(socket_before)
        self._parent = identity

    def verify_parent_connection(
        self,
        identity: ContentBrokerParentIdentityV1,
        *,
        deadline_boottime_ns: int,
        host_pid: int,
        lifecycle_control_descriptor: int,
        parent_connection_descriptor: int,
    ) -> None:
        """把 SO_PEERCRED PID、cgroup 和 live inspect 绑定到 ACK 的完整父 ID。

        参数:
            identity（ContentBrokerParentIdentityV1）表示已在启动阶段登记的父容器身份。
            deadline_boottime_ns（int）表示按 Linux boottime 计量的操作绝对截止时刻。
            host_pid（int）表示 Unix socket 对端凭据给出的宿主 PID。
            lifecycle_control_descriptor（int）表示父流程生命周期控制描述符。
            parent_connection_descriptor（int）表示需要持续保持打开的父连接描述符。
        """

        self._require_live_deadline_v1(
            deadline_boottime_ns,
            lifecycle_control_descriptor,
            parent_connection_descriptor,
        )
        if identity != self._parent or self._parent_connection_verified or type(host_pid) is not int or host_pid <= 1:
            raise ContentTaskBrokerHostFailure("content_task_broker_parent_identity_invalid")
        locked = self._locked_runtime_v1()
        socket_before = _docker_socket_snapshot_v1()
        guard = _docker_guard_v1(
            deadline_boottime_ns,
            lifecycle_control_descriptor,
            parent_connection_descriptor,
        )
        row = self._inspect_parent_v1(identity, guard=guard)
        parent_image = _mapping_v1(row.get("Config")).get("Image")
        if not isinstance(parent_image, str):
            raise ContentTaskBrokerHostFailure("content_task_broker_parent_identity_invalid")
        self._verify_local_image_v1(
            parent_image,
            identity.parent_image_manifest_digest,
            deadline_boottime_ns=deadline_boottime_ns,
            lifecycle_descriptors=(
                lifecycle_control_descriptor,
                parent_connection_descriptor,
            ),
        )
        _require_parent_container_v1(
            row,
            identity=identity,
            locked=locked,
            required_status="running",
        )
        cgroup = _read_proc_regular_v1(
            _PROC_ROOT / str(host_pid) / "cgroup",
            maximum_bytes=_MAX_PROC_BYTES,
        ).decode("utf-8", errors="strict")
        try:
            validate_broker_peer_cgroup_v1(cgroup, container_id=identity.parent_container_id)
        except ValueError:
            raise ContentTaskBrokerHostFailure("content_task_broker_parent_cgroup_invalid") from None
        _require_docker_socket_unchanged_v1(socket_before)
        self._parent_connection_verified = True

    def initialize_signature_snapshot(
        self,
        *,
        operation_ref: str,
        operation_directory: Path,
        operation_root_descriptor: int,
        lifecycle_control_descriptor: int,
        parent_connection_descriptor: int,
        deadline_boottime_ns: int,
    ) -> ContentBrokerSignatureSnapshotV1:
        """核验安装凭据与当前只读特征库身份，供本操作的两道扫描使用。

        参数:
            operation_ref（str）表示本次资料处理操作的 UUIDv7。
            operation_directory（Path）表示经调用方解析的本次操作目录。
            operation_root_descriptor（int）表示已打开且身份稳定的操作根目录描述符。
            lifecycle_control_descriptor（int）表示父流程生命周期控制描述符。
            parent_connection_descriptor（int）表示需要持续保持打开的父连接描述符。
            deadline_boottime_ns（int）表示按 Linux boottime 计量的操作绝对截止时刻。

        返回:
            ContentBrokerSignatureSnapshotV1: 返回与安装验签凭据、目录身份绑定的特征库观察。
        """

        if self._signature_snapshot is not None:
            raise ContentTaskBrokerHostFailure("content_task_broker_signature_snapshot_reused")
        self._require_operation_v1(operation_ref)
        self._require_parent_connection_v1()
        root = _require_operation_root_v1(operation_root_descriptor, operation_ref=operation_ref)
        if operation_directory != root:
            raise ContentTaskBrokerHostFailure("content_task_broker_operation_root_invalid")
        lifecycle_check = partial(
            self._require_live_deadline_v1,
            deadline_boottime_ns,
            lifecycle_control_descriptor,
            parent_connection_descriptor,
        )
        lifecycle_check()
        locked = self._locked_runtime_v1()
        path = self._deployment_paths.host_path(CLAMAV_SIGNATURE_SOURCE_PATH_V1)
        try:
            source = observe_clamav_signature_source_v1(deployment_paths=self._deployment_paths)
            raw = self._read_deployment_record_v1(CLAMAV_VERIFICATION_RECORD_PATH_V1, mode=0o444, maximum_bytes=4096)
            digests = _mapping_v1(_decode_unique_json_mapping_v1(raw).get("sha256"))
            expected = source.verification_record(
                locked.profile.candidate_lock_digest, locked.scanner_image_manifest_digest, digests,
            )
            if canonical_json_bytes_v1(expected) != raw:
                raise ValueError("ClamAV installation changed")
            files = tuple(
                ContentBrokerSignatureFileV1(name, _required_sha256_v1(digests[name], label=name), info.st_size)
                for name, info in source.files
            )
            descriptor = os.open(path / "daily.cvd", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as daily:
                if not same_file_snapshot_v1(dict(source.files)["daily.cvd"], os.fstat(daily.fileno())):
                    raise ValueError("ClamAV daily signature changed")
                build_at = _parse_daily_build_time_v1(daily.read(512))
            inventory = [{"relative_path": item.relative_path, "sha256": item.sha256} for item in files]
            inventory_digest = _digest_bytes_v1(
                json.dumps(
                    inventory,
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
            snapshot_identity = _signature_root_identity_digest_v1(
                source.directory,
                signature_file_inventory_digest=inventory_digest,
            )
            result = ContentBrokerSignatureSnapshotV1(
                candidate_lock_digest=locked.profile.candidate_lock_digest,
                version_manifest_digest=locked.profile.version_manifest_digest,
                resolved_input_digest=locked.profile.resolved_input_digest,
                verifier_identity_digest=locked.profile.verifier_identity_digest,
                scanner_identity_digest=locked.profile.scanner_identity_digest,
                signature_snapshot_identity_digest=snapshot_identity,
                signature_build_at=build_at,
                signature_file_inventory_digest=inventory_digest,
                signature_files=files,
            )
            state = _SignatureSnapshotStateV1(
                operation_ref=operation_ref,
                path=path,
                directory=source.directory,
                files=source.files,
                verification_digest=_digest_bytes_v1(raw),
                result=result,
            )
            _require_snapshot_unchanged_v1(state)
            lifecycle_check()
        except (OSError, TypeError, ValueError) as error:
            raise ContentTaskBrokerHostFailure("content_task_broker_signature_verification_failed") from error
        self._signature_snapshot = state
        return result

    def launch_parser(self, launch: ContentBrokerParserLaunchV1) -> ContentBrokerChildHandleV1:
        """验证 broker 固定文件后创建 Docling 容器并等待唯一 parser.sock。

        参数:
            launch（ContentBrokerParserLaunchV1）表示已绑定操作、文件身份、截止时间和解析策略的启动请求。

        返回:
            ContentBrokerChildHandleV1: 返回经创建后检查且已提供解析 socket 的完整容器身份。
        """

        if not isinstance(launch, ContentBrokerParserLaunchV1):
            raise ContentTaskBrokerHostFailure("content_task_broker_parser_launch_invalid")
        self._require_operation_v1(launch.operation_ref)
        self._require_parent_connection_v1()
        _require_uuidv7_v1(launch.task_ref)
        self._require_live_deadline_v1(
            launch.launch_deadline_boottime_ns,
            launch.lifecycle_control_descriptor,
            launch.parent_connection_descriptor,
        )
        locked = self._locked_runtime_v1()
        if (
            not isinstance(launch.action, DocumentParserActionV1)
            or not hmac.compare_digest(
                launch.expected_image_manifest_digest,
                locked.profile.docling_image_manifest_digest,
            )
            or not hmac.compare_digest(
                launch.expected_parser_policy_digest,
                locked.profile.docling_parser_policy_digest,
            )
        ):
            raise ContentTaskBrokerHostFailure("content_task_broker_parser_launch_invalid")
        root = _require_operation_root_v1(
            launch.operation_root_descriptor,
            operation_ref=launch.operation_ref,
        )
        expected_task = root / "document-parser" / launch.task_ref
        if (
            launch.task_directory != expected_task
            or launch.socket_directory != expected_task / "socket"
            or launch.invocation_file != expected_task / "invocation.json"
            or launch.credential_file != expected_task / "credential"
            or launch.expected_socket != expected_task / "socket" / DOCUMENT_PARSER_SOCKET_NAME_V1
        ):
            raise ContentTaskBrokerHostFailure("content_task_broker_parser_path_invalid")
        source_snapshots = _require_parser_sources_v1(launch)
        labels = _child_labels_v1(
            candidate_lock_digest=locked.profile.candidate_lock_digest,
            operation_ref=launch.operation_ref,
            task_code=_PARSER_TASK_CODE,
            task_ref=launch.task_ref,
        )
        spec = _parser_spec_v1(
            image_reference=locked.docling_image_reference,
            labels=labels,
            socket_directory=launch.socket_directory,
            invocation_file=launch.invocation_file,
            credential_file=launch.credential_file,
        )
        socket_before = _docker_socket_snapshot_v1()
        guard = _docker_guard_v1(
            launch.launch_deadline_boottime_ns,
            launch.lifecycle_control_descriptor,
            launch.parent_connection_descriptor,
        )
        container_id: str | None = None
        try:
            self._require_no_active_v1()
            handle = self._create_managed_child_v1(
                spec,
                task_code=_PARSER_TASK_CODE,
                task_ref=launch.task_ref,
                docker_socket=socket_before,
                guard=guard,
                operation_root_descriptor=launch.operation_root_descriptor,
            )
            container_id = handle.container_id
            _require_parser_sources_unchanged_v1(source_snapshots)
            self._docker.start(container_id, guard=guard)
            self._wait_parser_socket_v1(launch, container_id=container_id, guard=guard)
            _require_parser_sources_unchanged_v1(source_snapshots)
            _require_docker_socket_unchanged_v1(socket_before)
            return handle
        except BaseException:
            if container_id is not None:
                self._remove_active_exact_v1(container_id)
            raise

    def finish_parser(
        self,
        child: ContentBrokerChildHandleV1,
        *,
        deadline_boottime_ns: int,
        lifecycle_control_descriptor: int,
        parent_connection_descriptor: int,
    ) -> int:
        """等待登记的 Docling 完整 ID，精确删除并清空 ledger。

        参数:
            child（ContentBrokerChildHandleV1）表示此前由本宿主返回的解析容器句柄。
            deadline_boottime_ns（int）表示按 Linux boottime 计量的操作绝对截止时刻。
            lifecycle_control_descriptor（int）表示父流程生命周期控制描述符。
            parent_connection_descriptor（int）表示需要持续保持打开的父连接描述符。

        返回:
            int: 返回解析容器的实际退出码；返回前已按完整 ID 删除容器。
        """

        active = self._require_active_v1(child, task_code=_PARSER_TASK_CODE)
        self._require_live_deadline_v1(
            deadline_boottime_ns,
            lifecycle_control_descriptor,
            parent_connection_descriptor,
        )
        timeout = self._remaining_seconds_v1(deadline_boottime_ns, _PARSER_RUNTIME_SECONDS)
        guard = _docker_guard_v1(
            deadline_boottime_ns,
            lifecycle_control_descriptor,
            parent_connection_descriptor,
        )
        try:
            exit_code = self._docker.wait_for_exit(
                child.container_id,
                timeout_seconds=timeout,
                guard=guard,
            )
        finally:
            self._remove_active_exact_v1(child.container_id)
        _require_docker_socket_unchanged_v1(active.docker_socket)
        return exit_code

    def scan_malware(
        self,
        launch: ContentBrokerMalwareLaunchV1,
    ) -> ContentBrokerMalwareExecutionV1:
        """向本阶段已验签的引擎传递本次输入，核对引擎与一次性客户端的执行身份。

        参数:
            launch（ContentBrokerMalwareLaunchV1）表示已绑定输入、特征库、阶段和截止时间的扫描请求。

        返回:
            ContentBrokerMalwareExecutionV1: 返回扫描判定、退出码及容器挂载执行身份组成的记录。
        """

        if not isinstance(launch, ContentBrokerMalwareLaunchV1):
            raise ContentTaskBrokerHostFailure("content_task_broker_scan_launch_invalid")
        self._require_operation_v1(launch.operation_ref)
        self._require_parent_connection_v1()
        _require_uuidv7_v1(launch.scan_ref)
        scan_deadline = min(launch.deadline_boottime_ns, self._boottime_ns() + _SCANNER_RUNTIME_SECONDS * 10**9)
        lifecycle_check = partial(
            self._require_live_deadline_v1,
            scan_deadline,
            launch.lifecycle_control_descriptor,
            launch.parent_connection_descriptor,
        )
        lifecycle_check()
        locked = self._locked_runtime_v1()
        snapshot = self._signature_snapshot_v1()
        if (
            not isinstance(launch.stage, MalwareScanStageV1)
            or not hmac.compare_digest(
                launch.expected_scanner_identity_digest,
                locked.profile.scanner_identity_digest,
            )
            or not hmac.compare_digest(
                launch.expected_signature_snapshot_identity_digest,
                snapshot.result.signature_snapshot_identity_digest,
            )
        ):
            raise ContentTaskBrokerHostFailure("content_task_broker_scan_launch_invalid")
        root = _require_operation_root_v1(
            launch.operation_root_descriptor,
            operation_ref=launch.operation_ref,
        )
        if launch.staged_input != root / "malware" / launch.scan_ref / "input":
            raise ContentTaskBrokerHostFailure("content_task_broker_scan_path_invalid")
        input_snapshot = _require_scan_input_v1(
            launch.staged_input,
            expected_digest=launch.expected_input_digest,
            expected_size=launch.expected_input_size_bytes,
            maximum_size=_SCAN_STAGE_INPUT_BYTES[launch.stage],
            lifecycle_check=lifecycle_check,
        )
        _require_snapshot_unchanged_v1(snapshot)
        labels = _child_labels_v1(
            candidate_lock_digest=locked.profile.candidate_lock_digest,
            operation_ref=launch.operation_ref,
            task_code=_SCANNER_TASK_CODE,
            task_ref=launch.scan_ref,
        )
        logical_config, logical_channel = clamav_engine_paths_v1(launch.stage.value)
        config = self._deployment_paths.host_path(Path(logical_config))
        channel = self._deployment_paths.host_path(Path(logical_channel))
        expected_config = clamav_engine_config_v1(launch.stage.value)
        if self._read_deployment_record_v1(Path(logical_config), mode=0o444, maximum_bytes=4096) != expected_config:
            raise ContentTaskBrokerHostFailure("content_task_broker_signature_verification_failed")
        spec = _clamav_spec_v1(
            image_reference=locked.scanner_image_reference,
            labels=labels,
            entrypoint=CLAMAV_CLIENT_COMMAND_V1,
            mounts=(
                DockerBindMountV1(snapshot.path, "/var/lib/clamav", False),
                DockerBindMountV1(config, CLAMAV_ENGINE_CONFIG_TARGET_V1, False),
                DockerBindMountV1(channel / "scan.sock", CLAMAV_SOCKET_TARGET_V1, False),
                DockerBindMountV1(launch.staged_input, "/scan/input", False),
            ),
        )
        socket_before = _docker_socket_snapshot_v1()
        guard = _docker_guard_v1(
            scan_deadline,
            launch.lifecycle_control_descriptor,
            launch.parent_connection_descriptor,
        )
        container_id: str | None = None
        container_mount_execution_digest: str | None = None
        try:
            self._require_no_active_v1()
            read_engine = partial(
                self._read_scan_engine_v1, stage=launch.stage, config=config, channel=channel,
                snapshot=snapshot, guard=guard, lifecycle_check=lifecycle_check,
            )
            engine_digest = read_engine(wait_ready=True)
            handle = self._create_managed_child_v1(
                spec,
                task_code=_SCANNER_TASK_CODE,
                task_ref=launch.scan_ref,
                docker_socket=socket_before,
                guard=guard,
                operation_root_descriptor=launch.operation_root_descriptor,
            )
            container_id = handle.container_id
            self._docker.start(container_id, guard=guard)
            timeout = self._remaining_seconds_v1(scan_deadline, _SCANNER_RUNTIME_SECONDS)
            exit_code = self._docker.wait_for_exit(
                container_id,
                timeout_seconds=timeout,
                guard=guard,
            )
            stdout, stderr = self._docker.read_output(container_id, maximum_stream_bytes=65_536, guard=guard)
            if (stderr.strip() or exit_code not in (0, 1) or (exit_code == 0 and stdout.strip() != "/scan/input: OK")
                    or (exit_code == 1 and not re.fullmatch(r"/scan/input: [^\r\n]+ FOUND", stdout.strip()))):
                raise ContentTaskBrokerHostFailure("content_task_broker_child_failed")
            if read_engine(wait_ready=False) != engine_digest:
                raise ContentTaskBrokerHostFailure("content_task_broker_signature_snapshot_changed")
            container_mount_execution_digest = self._read_container_mount_execution_digest_v1(
                container_id,
                spec=spec,
                expected_exit_code=exit_code,
                snapshot=snapshot,
                engine_digest=engine_digest,
                guard=guard,
            )
            _require_scan_input_unchanged_v1(
                launch.staged_input,
                input_snapshot,
                expected_digest=launch.expected_input_digest,
                lifecycle_check=lifecycle_check,
            )
            _require_snapshot_unchanged_v1(snapshot)
        finally:
            if container_id is not None:
                self._remove_active_exact_v1(container_id)
        _require_docker_socket_unchanged_v1(socket_before)
        if container_mount_execution_digest is None:
            raise ContentTaskBrokerHostFailure("content_task_broker_signature_mount_invalid")
        outcome = (
            ContentBrokerMalwareOutcomeV1.CLEAN if exit_code == 0 else ContentBrokerMalwareOutcomeV1.CONTENT_REJECTED
        )
        return ContentBrokerMalwareExecutionV1(
            child=ContentBrokerChildHandleV1(container_id, _SCANNER_TASK_CODE, launch.scan_ref),
            outcome=outcome,
            exit_code=exit_code,
            input_digest=launch.expected_input_digest,
            input_size_bytes=launch.expected_input_size_bytes,
            container_mount_execution_digest=container_mount_execution_digest,
            signature_root_identity_digest=snapshot.result.signature_snapshot_identity_digest,
        )

    def abort_active_child(
        self,
        *,
        expected: ContentBrokerChildHandleV1 | None,
    ) -> None:
        """只删除 ledger 中的一个完整容器 ID；不执行名称或标签模糊清理。

        参数:
            expected（ContentBrokerChildHandleV1 | None）表示调用方期望删除的精确子任务；为空时清理当前登记项。

        副作用:
            删除 ledger 唯一登记的容器或恢复记录，并验证 Docker socket 身份未变。
        """

        with self._ledger_lock:
            active = self._active
            persisted = self._persisted_owner
        if active is None:
            if expected is not None:
                raise ContentTaskBrokerHostFailure("content_task_broker_child_identity_invalid")
            if persisted is not None:
                self._remove_persisted_owner_v1()
            return
        if expected is not None and expected != active.handle:
            raise ContentTaskBrokerHostFailure("content_task_broker_child_identity_invalid")
        self._remove_active_exact_v1(active.handle.container_id)
        _require_docker_socket_unchanged_v1(active.docker_socket)

    def cleanup_operation(
        self,
        *,
        operation_ref: str,
        operation_directory: Path,
        operation_root_descriptor: int,
    ) -> None:
        """清理本操作的活动容器并释放内存中的特征库观察。

        参数:
            operation_ref（str）表示需要收尾的资料处理操作 UUIDv7。
            operation_directory（Path）表示经调用方解析的本次操作目录。
            operation_root_descriptor（int）表示已打开且身份稳定的操作根目录描述符。

        副作用:
            按 ledger 精确删除活动子容器和恢复记录。
        """

        self._require_operation_v1(operation_ref)
        root = _require_operation_root_v1(operation_root_descriptor, operation_ref=operation_ref)
        if operation_directory != root:
            raise ContentTaskBrokerHostFailure("content_task_broker_operation_root_invalid")
        try:
            self.abort_active_child(expected=None)
        except BaseException as error:
            # snapshot、凭据与运行目录都可能仍被该容器挂载；停止并证明
            # exact child absent 失败时，必须保留其后全部恢复输入。
            raise ContentTaskBrokerHostFailure("content_task_broker_child_cleanup_failed") from error
        self._signature_snapshot = None

    def _create_managed_child_v1(
        self,
        spec: DockerContainerSpecV1,
        *,
        task_code: str,
        task_ref: str,
        docker_socket: _DockerSocketSnapshotV1,
        guard: DockerExecutionGuardV1,
        operation_root_descriptor: int,
    ) -> ContentBrokerChildHandleV1:
        """先排除镜像匿名卷，再发布 owner；完整 ID 返回后原子绑定。"""

        parent = self._parent
        if parent is None:
            raise ContentTaskBrokerHostFailure("content_task_broker_parent_identity_invalid")
        owner = ContentTaskBrokerNestedContainerOwnerV1(
            operation_ref=self._operation_ref_v1(),
            operation_identity_digest=parent.operation_identity_digest,
            task_code=task_code,
            task_ref=task_ref,
            image_reference=spec.image_reference,
            labels=spec.labels,
        )
        self._docker.require_image_volume_targets_covered(spec, guard=guard)
        try:
            publish_content_task_broker_nested_owner_v1(operation_root_descriptor, owner)
        except LocalLauncherFailure:
            raise ContentTaskBrokerHostFailure("content_task_broker_child_cleanup_failed") from None
        persisted = _PersistedNestedOwnerV1(owner, spec, operation_root_descriptor)
        self._set_persisted_owner_v1(persisted)
        try:
            container_id = self._docker.create(spec, guard=guard)
        except BaseException:
            self._remove_persisted_owner_v1()
            raise
        try:
            bound_owner = publish_content_task_broker_nested_container_id_v1(
                operation_root_descriptor,
                owner,
                container_id,
            )
            self._replace_persisted_owner_v1(replace(persisted, owner=bound_owner))
            handle = ContentBrokerChildHandleV1(container_id, task_code, task_ref)
            self._set_active_v1(_ActiveChildV1(handle, docker_socket))
            self._docker.verify_created(container_id, spec, guard=guard)
        except BaseException:
            self._remove_persisted_owner_v1(known_container_id=container_id)
            raise
        return handle

    def _remove_persisted_owner_v1(self, *, known_container_id: str | None = None) -> None:
        with self._ledger_lock:
            persisted = self._persisted_owner
            active = self._active
        if persisted is None:
            raise ContentTaskBrokerHostFailure("content_task_broker_child_identity_invalid")
        known_id = known_container_id
        if known_id is None:
            known_id = active.handle.container_id if active is not None else persisted.owner.container_id
        try:
            if known_id is None:
                recovered = self._docker.find_owned_container_ids(
                    image_reference=persisted.owner.image_reference,
                    labels=persisted.owner.labels,
                )
                if len(recovered) != 1:
                    raise ContentTaskBrokerHostFailure("content_task_broker_child_cleanup_failed")
                known_id = recovered[0]
                self._docker.verify_created(known_id, persisted.spec)
            elif persisted.owner.container_id is None:
                # create 返回 ID 但 durable bind 尚未完成时，必须先回读同一
                # 冻结 spec，再把 full ID 落账；发布失败绝不能先 rm。
                self._docker.verify_created(known_id, persisted.spec)
            if persisted.owner.container_id not in (None, known_id):
                raise ContentTaskBrokerHostFailure("content_task_broker_child_identity_invalid")
            bound_owner = publish_content_task_broker_nested_container_id_v1(
                persisted.operation_root_descriptor,
                replace(persisted.owner, container_id=None),
                known_id,
            )
            bound_persisted = replace(persisted, owner=bound_owner)
            self._replace_persisted_owner_v1(bound_persisted)
            persisted = bound_persisted
            if not self._docker.remove_and_require_absent(known_id):
                raise ContentTaskBrokerHostFailure("content_task_broker_child_cleanup_failed")
            retire_content_task_broker_nested_owner_v1(
                persisted.operation_root_descriptor,
                bound_owner,
            )
        except DockerExecutorFailure:
            raise ContentTaskBrokerHostFailure("content_task_broker_child_cleanup_failed") from None
        except LocalLauncherFailure:
            raise ContentTaskBrokerHostFailure("content_task_broker_child_cleanup_failed") from None
        with self._ledger_lock:
            if self._persisted_owner != persisted:
                raise ContentTaskBrokerHostFailure("content_task_broker_child_identity_invalid")
            self._active = None
            self._persisted_owner = None

    def _wait_parser_socket_v1(
        self,
        launch: ContentBrokerParserLaunchV1,
        *,
        container_id: str,
        guard: DockerExecutionGuardV1,
    ) -> None:
        while True:
            self._require_live_deadline_v1(
                launch.launch_deadline_boottime_ns,
                launch.lifecycle_control_descriptor,
                launch.parent_connection_descriptor,
            )
            try:
                value = os.lstat(launch.expected_socket)
            except FileNotFoundError:
                observation = self._docker.inspect_lifecycle(container_id, guard=guard)
                if observation.lifecycle is DockerContainerLifecycleV1.EXITED:
                    raise ContentTaskBrokerHostFailure("content_task_broker_parser_exited_before_ready") from None
                time.sleep(_SOCKET_READY_POLL_SECONDS)
                continue
            if (
                not stat.S_ISSOCK(value.st_mode)
                or value.st_uid != DOCUMENT_PARSER_UID_V1
                or value.st_gid != IMPORT_BUILD_WORKER_GID_V1
                or stat.S_IMODE(value.st_mode) != 0o660
            ):
                raise ContentTaskBrokerHostFailure("content_task_broker_parser_socket_invalid")
            return

    def _read_scan_engine_v1(
        self, *, stage: MalwareScanStageV1, config: Path, channel: Path, snapshot: _SignatureSnapshotStateV1,
        guard: DockerExecutionGuardV1, lifecycle_check: Callable[[], None], wait_ready: bool,
    ) -> str:
        """将套接字的真实服务进程、阶段配置及只读库挂载绑定到本次扫描。"""
        # 隔离根的绝对路径可以长于 sockaddr_un。只经已打开的本阶段目录连接固定叶子。
        directory_fd = os.open(channel, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            directory = os.fstat(directory_fd)
            if ((directory.st_uid, directory.st_gid) != (CLAMAV_SCANNER_UID_V1, CLAMAV_SCANNER_GID_V1)
                    or stat.S_IMODE(directory.st_mode) != 0o700):
                raise ContentTaskBrokerHostFailure("content_task_broker_signature_mount_invalid")
            while True:
                lifecycle_check()
                try:
                    identity = ping_clamav_peer_v1(directory_fd)
                    if identity is None:
                        raise ContentTaskBrokerHostFailure("content_task_broker_child_failed")
                    pid, uid, gid = identity
                    break
                except (ConnectionRefusedError, FileNotFoundError, TimeoutError):
                    if not wait_ready:
                        raise ContentTaskBrokerHostFailure("content_task_broker_child_failed") from None
                    time.sleep(0.2)
            info = os.stat("scan.sock", dir_fd=directory_fd, follow_symlinks=False)
            if ((uid, gid) != (CLAMAV_SCANNER_UID_V1, CLAMAV_SCANNER_GID_V1) or pid <= 1
                    or not stat.S_ISSOCK(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                    or (info.st_uid, info.st_gid) != (uid, gid)):
                raise ContentTaskBrokerHostFailure("content_task_broker_signature_mount_invalid")
        finally:
            os.close(directory_fd)
        cgroup_path = _PROC_ROOT / str(pid) / "cgroup"
        try:
            engine_id = broker_peer_container_id_v1(
                _read_proc_regular_v1(cgroup_path, maximum_bytes=_MAX_PROC_BYTES).decode("utf-8")
            )
        except ValueError:
            raise ContentTaskBrokerHostFailure("content_task_broker_signature_mount_invalid") from None
        row = _decode_docker_inspect_v1(self._docker.run_guarded(
            (str(_DOCKER), "inspect", engine_id), guard=guard, check=True,
        ).stdout)
        state, cfg, host = (_mapping_v1(row.get(key)) for key in ("State", "Config", "HostConfig"))
        mounts, env = row.get("Mounts"), cfg.get("Env")
        expected_mounts = {
            (str(config), CLAMAV_ENGINE_CONFIG_TARGET_V1, False),
            (str(channel), CLAMAV_CHANNEL_TARGET_V1, True), (str(snapshot.path), "/var/lib/clamav", False),
        }
        started = state.get("StartedAt")
        if (row.get("Id") != engine_id or row.get("Path") != "/usr/sbin/clamd"
                or (self._deployment_paths.run_ref is not None and _mapping_v1(cfg.get("Labels")).get(
                    ISOLATED_KNOWLEDGE_RUN_LABEL) != self._deployment_paths.run_ref)
                or row.get("Args") != ["--config-file=" + CLAMAV_ENGINE_CONFIG_TARGET_V1]
                or cfg.get("Image") != self._locked_runtime_v1().scanner_image_reference
                or cfg.get("User") != f"{uid}:{gid}" or state.get("Status") != "running"
                or state.get("Running") is not True or state.get("OOMKilled") is not False or state.get("Error") != ""
                or not isinstance(started, str) or not started or host.get("NetworkMode") != "none"
                or host.get("ReadonlyRootfs") is not True or host.get("Privileged") is not False
                or host.get("Devices") or host.get("DeviceRequests") or host.get("PortBindings")
                or not isinstance(env, list) or [item for item in env if isinstance(item, str)
                    and item.startswith(CLAMAV_GENERATION_ENV_V1 + "=")] != [
                        CLAMAV_GENERATION_ENV_V1 + "=" + snapshot.verification_digest]
                or not isinstance(mounts, list) or len(mounts) != len(expected_mounts)
                or {(item.get("Source"), item.get("Destination"), item.get("RW")) for item in mounts
                    if isinstance(item, Mapping) and item.get("Type") == "bind"
                    and item.get("Propagation") == "rprivate"}
                != expected_mounts):
            raise ContentTaskBrokerHostFailure("content_task_broker_signature_mount_invalid")
        cgroup = _read_proc_regular_v1(cgroup_path, maximum_bytes=_MAX_PROC_BYTES)
        try:
            validate_broker_peer_cgroup_v1(cgroup.decode("utf-8"), container_id=engine_id)
        except ValueError:
            raise ContentTaskBrokerHostFailure("content_task_broker_signature_mount_invalid") from None
        return _digest_bytes_v1(canonical_json_bytes_v1({
            "stage": stage.value, "container_id": engine_id, "started_at": started, "peer_pid": pid,
            "socket_device": str(info.st_dev), "socket_inode": str(info.st_ino),
            "config_digest": _digest_bytes_v1(clamav_engine_config_v1(stage.value)),
            "verification_digest": snapshot.verification_digest, "signature_source": str(snapshot.path),
        }))

    def _read_container_mount_execution_digest_v1(
        self,
        container_id: str,
        *,
        spec: DockerContainerSpecV1,
        expected_exit_code: int,
        snapshot: _SignatureSnapshotStateV1,
        engine_digest: str,
        guard: DockerExecutionGuardV1,
    ) -> str:
        """从退出后的精确 Docker 事实形成一次不可跨容器复用的挂载执行摘要。"""

        row = _decode_docker_inspect_v1(
            self._docker.run_guarded(
                (str(_DOCKER), "inspect", container_id),
                guard=guard,
                check=True,
            ).stdout
        )
        config = _mapping_v1(row.get("Config"))
        state = _mapping_v1(row.get("State"))
        args = row.get("Args")
        mounts = row.get("Mounts")
        if not isinstance(args, list) or not isinstance(mounts, list):
            raise ContentTaskBrokerHostFailure("content_task_broker_signature_mount_invalid")
        signature_mounts = [
            item for item in mounts if isinstance(item, Mapping) and item.get("Destination") == "/var/lib/clamav"
        ]
        if len(signature_mounts) != 1:
            raise ContentTaskBrokerHostFailure("content_task_broker_signature_mount_invalid")
        signature_mount = signature_mounts[0]
        mounted = os.lstat(snapshot.path)
        if (
            not os.path.samestat(mounted, snapshot.directory)
            or row.get("Id") != container_id
            or config.get("Image") != spec.image_reference
            or row.get("Path") != spec.entrypoint[0]
            or args != list(spec.entrypoint[1:])
            or _SHA256.fullmatch(engine_digest) is None
            or type(expected_exit_code) is not int
            or expected_exit_code not in (0, 1)
            or state.get("Status") != "exited"
            or state.get("ExitCode") != expected_exit_code
            or state.get("OOMKilled") is not False
            or state.get("Error") != ""
            or signature_mount.get("Type") != "bind"
            or signature_mount.get("Source") != str(snapshot.path)
            or signature_mount.get("Destination") != "/var/lib/clamav"
            or signature_mount.get("RW") is not False
            or signature_mount.get("Propagation") != "rprivate"
        ):
            raise ContentTaskBrokerHostFailure("content_task_broker_signature_mount_invalid")
        root_identity = _signature_root_identity_digest_v1(
            mounted,
            signature_file_inventory_digest=snapshot.result.signature_file_inventory_digest,
        )
        if not hmac.compare_digest(
            root_identity,
            snapshot.result.signature_snapshot_identity_digest,
        ):
            raise ContentTaskBrokerHostFailure("content_task_broker_signature_mount_invalid")
        return _digest_bytes_v1(
            canonical_json_bytes_v1(
                {
                    "schema_version": 2,
                    "operation_code": "scan_malware",
                    "engine_digest": engine_digest,
                    "container_id": container_id,
                    "image_reference": spec.image_reference,
                    "path": spec.entrypoint[0],
                    "args": list(spec.entrypoint[1:]),
                    "signature_bind": {
                        "type": "bind",
                        "source": str(snapshot.path),
                        "destination": "/var/lib/clamav",
                        "rw": False,
                        "propagation": "rprivate",
                    },
                    "state": {
                        "status": "exited",
                        "exit_code": expected_exit_code,
                        "oom_killed": False,
                        "error": "",
                    },
                }
            )
        )

    def _inspect_parent_v1(
        self,
        identity: ContentBrokerParentIdentityV1,
        *,
        guard: DockerExecutionGuardV1,
    ) -> Mapping[str, object]:
        result = self._docker.run_guarded(
            (str(_DOCKER), "inspect", identity.parent_container_id),
            guard=guard,
            check=True,
        )
        return _decode_docker_inspect_v1(result.stdout)

    def _verify_local_image_v1(
        self,
        image_reference: str,
        manifest_digest: str,
        *,
        deadline_boottime_ns: int,
        lifecycle_descriptors: tuple[int, ...],
    ) -> None:
        result = self._docker.run_guarded(
            (str(_DOCKER), "image", "inspect", image_reference),
            guard=_docker_guard_v1(deadline_boottime_ns, *lifecycle_descriptors),
            check=False,
        )
        if result.returncode != 0:
            raise ContentTaskBrokerHostFailure("content_task_broker_child_image_unavailable")
        verify_local_linux_amd64_image_v1(
            LocalLinuxAmd64ImageLockV1(image_reference, manifest_digest),
            result.stdout,
        )

    def _require_live_deadline_v1(self, deadline: int, *descriptors: int) -> None:
        now = self._boottime_ns()
        if type(deadline) is not int or type(now) is not int or now < 1 or deadline <= now:
            raise ContentTaskBrokerHostFailure("content_task_broker_deadline_exhausted")
        _require_lifecycle_descriptors_open_v1(descriptors)

    def _remaining_seconds_v1(self, deadline: int, maximum: int) -> int:
        now = self._boottime_ns()
        if type(now) is not int or deadline <= now:
            raise ContentTaskBrokerHostFailure("content_task_broker_deadline_exhausted")
        remaining = (deadline - now) // 1_000_000_000
        if remaining <= 0:
            raise ContentTaskBrokerHostFailure("content_task_broker_deadline_exhausted")
        return min(maximum, remaining)

    def _locked_runtime_v1(self) -> _LockedRuntimeV1:
        if self._locked is None:
            raise ContentTaskBrokerHostFailure("content_task_broker_locked_profile_unavailable")
        return self._locked

    def _operation_ref_v1(self) -> str:
        if self._operation_ref is None:
            raise ContentTaskBrokerHostFailure("content_task_broker_operation_identity_invalid")
        return self._operation_ref

    def _require_operation_v1(self, operation_ref: str) -> None:
        if operation_ref != self._operation_ref_v1():
            raise ContentTaskBrokerHostFailure("content_task_broker_operation_identity_invalid")

    def _require_parent_connection_v1(self) -> None:
        if not self._parent_connection_verified:
            raise ContentTaskBrokerHostFailure("content_task_broker_parent_identity_invalid")

    def _signature_snapshot_v1(self) -> _SignatureSnapshotStateV1:
        if self._signature_snapshot is None:
            raise ContentTaskBrokerHostFailure("content_task_broker_signature_snapshot_unavailable")
        return self._signature_snapshot

    def _require_no_active_v1(self) -> None:
        with self._ledger_lock:
            if self._active is not None or self._persisted_owner is not None:
                raise ContentTaskBrokerHostFailure("content_task_broker_child_already_active")

    def _set_persisted_owner_v1(self, owner: _PersistedNestedOwnerV1) -> None:
        with self._ledger_lock:
            if self._active is not None or self._persisted_owner is not None:
                raise ContentTaskBrokerHostFailure("content_task_broker_child_already_active")
            self._persisted_owner = owner

    def _replace_persisted_owner_v1(self, owner: _PersistedNestedOwnerV1) -> None:
        with self._ledger_lock:
            current = self._persisted_owner
            if current is None or replace(current.owner, container_id=None) != replace(
                owner.owner,
                container_id=None,
            ):
                raise ContentTaskBrokerHostFailure("content_task_broker_child_identity_invalid")
            self._persisted_owner = owner

    def _set_active_v1(self, active: _ActiveChildV1) -> None:
        with self._ledger_lock:
            if self._active is not None or self._persisted_owner is None:
                raise ContentTaskBrokerHostFailure("content_task_broker_child_already_active")
            self._active = active

    def _require_active_v1(
        self,
        child: ContentBrokerChildHandleV1,
        *,
        task_code: str,
    ) -> _ActiveChildV1:
        with self._ledger_lock:
            active = self._active
        if (
            active is None
            or active.handle != child
            or child.task_code != task_code
            or not is_full_docker_container_id_v1(child.container_id)
        ):
            raise ContentTaskBrokerHostFailure("content_task_broker_child_identity_invalid")
        return active

    def _remove_active_exact_v1(self, container_id: str) -> None:
        with self._ledger_lock:
            active = self._active
        if active is None or active.handle.container_id != container_id:
            raise ContentTaskBrokerHostFailure("content_task_broker_child_identity_invalid")
        self._remove_persisted_owner_v1()

def _resolve_locked_runtime_v1(
    candidate: Mapping[str, object],
    *,
    baseline: KnowledgeContractBaselineV1,
    artifacts: ContentBrokerArtifactsV1,
    docling_runtime_check: Mapping[str, object],
) -> _LockedRuntimeV1:
    if candidate.get("document_version") != baseline.document_version:
        raise ValueError("document version")

    policies = _mapping_v1(candidate.get("fixed_policies"))
    deployment = _mapping_v1(policies.get("deployment"))
    profiles = _mapping_v1(deployment.get("operation_task_profiles"))
    scanner_task_profile = _require_frozen_task_profiles_v1(profiles)

    components = _mapping_v1(candidate.get("components"))
    scanner_component_id = _required_text_v1(
        scanner_task_profile.get("component_id"),
        label="scanner component id",
    )
    scanner = _mapping_v1(components.get(scanner_component_id))
    artifact = _mapping_v1(scanner.get("artifact"))
    fixed_parameters = _mapping_v1(scanner.get("fixed_parameters"))
    scanner_reference = _required_text_v1(artifact.get("reference"), label="scanner image reference")
    scanner_manifest = _required_sha256_v1(
        artifact.get("linux_amd64_manifest_digest"),
        label="scanner manifest digest",
    )
    _required_sha256_v1(artifact.get("oci_index_digest"), label="scanner OCI index digest")
    if (
        scanner.get("status") != "TARGET-LOCKED"
        or scanner.get("protocol_id") != CLAMAV_PROTOCOL_V1
        or artifact.get("kind") != "oci_image"
        or fixed_parameters
        != {
            "cpu_limit": "2",
            "memory_limit": "4GiB",
            "raw_maximum_scan_size": "1GiB",
            "raw_maximum_file_size": "100MiB",
            "raw_pcre_maximum_file_size": "100MiB",
            "canonical_maximum_scan_size": "512MiB",
            "canonical_maximum_file_size": "500MiB",
            "canonical_pcre_maximum_file_size": "500MiB",
            "maximum_recursion": 16,
            "maximum_files": 10000,
            "clamav_maximum_scan_time_milliseconds": 110000,
            "container_kill_time_seconds": 120,
            "alert_exceeds_max": True,
            "follow_file_symlinks": 0,
            "follow_directory_symlinks": 0,
            "cross_filesystems": False,
            "result_cache_enabled": False,
            "scan_threads_per_engine": 1,
            "raw_config_digest": _digest_bytes_v1(clamav_engine_config_v1("raw")),
            "canonical_config_digest": _digest_bytes_v1(clamav_engine_config_v1("canonical")),
        }
    ):
        raise ValueError("scanner component")

    bindings = _mapping_v1(candidate.get("derived_bindings"))
    parser_binding = _mapping_v1(bindings.get(KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1))
    parser_input_refs = parser_binding.get("input_identity_refs")
    if (
        parser_binding.get("binding_id") != KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1
        or type(parser_input_refs) is not list
        or not parser_input_refs
        or any(not isinstance(ref, str) for ref in parser_input_refs)
    ):
        raise ValueError("docling binding")
    docling_component_refs = [
        ref for ref in parser_input_refs
        if isinstance(ref, str) and ref.startswith("#/components/")
    ]
    if len(docling_component_refs) != 1:
        raise ValueError("docling component binding")
    docling = _mapping_v1(_resolve_pointer_v1(candidate, docling_component_refs[0]))
    docling_artifact = _mapping_v1(docling.get("artifact"))
    wheel_resolution = _mapping_v1(docling_artifact.get("wheel_resolution"))
    docling_version = _required_text_v1(docling_artifact.get("version"), label="docling version")
    pypdfium2_version = _locked_wheel_version_v1(wheel_resolution, package="pypdfium2")
    pikepdf_version = _locked_wheel_version_v1(wheel_resolution, package="pikepdf")

    scanner_binding = _mapping_v1(bindings.get(_SCANNER_BINDING_ID))
    input_refs = scanner_binding.get("input_identity_refs")
    expected_refs = [
        f"#/components/{scanner_component_id}",
        "#/official_sources/clamav-signature-contract",
    ]
    if (
        scanner_binding.get("binding_id") != _SCANNER_BINDING_ID
        or scanner_binding.get("procedure_id") != _SCANNER_PROCEDURE_ID
        or scanner_binding.get("kind") != "evidence_binding"
        or scanner_binding.get("verification_mode") != "live_probe"
        or scanner_binding.get("verification_record_ttl_seconds") != 900
        or input_refs != expected_refs
    ):
        raise ValueError("scanner binding")
    resolved_inputs = [{"identity_ref": ref, "value": _resolve_pointer_v1(candidate, ref)} for ref in expected_refs]
    resolved_input_digest = _canonical_digest_v1(
        {
            "binding_contract": dict(scanner_binding),
            "input_identity_refs": resolved_inputs,
        }
    )
    runner_identity = _canonical_digest_v1(
        {
            "broker_entrypoint_code": artifacts.entrypoint,
            "launcher_digest": artifacts.launcher_digest,
        }
    )
    verifier_identity_digest = _canonical_digest_v1(
        {
            "provider_entrypoint": artifacts.entrypoint,
            "procedure_id": _SCANNER_PROCEDURE_ID,
            "probe_function": _SCANNER_PROBE_FUNCTION,
            "runner_artifact_identity": runner_identity,
        }
    )
    scanner_identity_digest = _canonical_digest_v1(
        {
            "fixed_parameters": dict(fixed_parameters),
            "linux_amd64_manifest_digest": scanner_manifest,
            "protocol_id": scanner["protocol_id"],
        }
    )
    project_manifest = artifacts.project_manifest
    parser_manifest = artifacts.parser_manifest
    parser_policy = artifacts.parser_policy
    docling_reference = _runtime_image_reference_v1(
        docling_runtime_check,
        expected_manifest_digest=parser_manifest,
        expected_docling_version=docling_version,
        expected_pypdfium2_version=pypdfium2_version,
        expected_pikepdf_version=pikepdf_version,
    )
    profile = ContentBrokerLockedProfileV1(
        candidate_lock_digest=baseline.candidate_lock_digest,
        version_manifest_digest=baseline.version_manifest_digest,
        resolved_input_digest=resolved_input_digest,
        verifier_identity_digest=verifier_identity_digest,
        scanner_identity_digest=scanner_identity_digest,
        docling_image_manifest_digest=parser_manifest,
        docling_parser_policy_digest=parser_policy,
    )
    return _LockedRuntimeV1(
        baseline=baseline,
        profile=profile,
        project_image_manifest_digest=project_manifest,
        docling_image_reference=docling_reference,
        scanner_image_reference=immutable_reference_from_tag_v1(
            scanner_reference,
            manifest_digest=scanner_manifest,
        ),
        scanner_image_manifest_digest=scanner_manifest,
    )

def _require_frozen_task_profiles_v1(
    profiles: Mapping[str, object],
) -> Mapping[str, object]:
    parser = _mapping_v1(profiles.get(_PARSER_TASK_CODE))
    scanner = _mapping_v1(profiles.get(_SCANNER_TASK_CODE))
    broker = _mapping_v1(profiles.get("kb-content-task-broker-once"))
    scanner_component_id = scanner.get("component_id")
    scan_command = _mapping_v1(_mapping_v1(scanner.get("operation_contracts")).get("scan_malware"))
    if (
        parser.get("artifact_binding_id") != KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1
        or parser.get("entrypoint") != "python -m knowledge_base.workers.document_parser_once"
        or parser.get("network_addresses") != ["none"]
        or (parser.get("uid"), parser.get("gid")) != (DOCUMENT_PARSER_UID_V1, DOCUMENT_PARSER_GID_V1)
        or (parser.get("cpu_limit"), parser.get("memory_limit"), parser.get("pids_limit")) != ("2", "8GiB", 256)
        or parser.get("maximum_runtime_seconds") != 600
        or _mapping_v1(parser.get("temporary_storage")) != _tmpfs_profile_v1(_PARSER_WORK_TMPFS)
        or not isinstance(scanner_component_id, str)
        or not scanner_component_id
        or scanner_component_id != scanner_component_id.strip()
        or "/" in scanner_component_id
        or scanner.get("task_code") != _SCANNER_TASK_CODE
        or scan_command.get("entrypoint") != CLAMAV_CLIENT_COMMAND_V1[0]
        or scan_command.get("arguments") != list(CLAMAV_CLIENT_COMMAND_V1[1:])
        or scanner.get("network_addresses") != ["none"]
        or (scanner.get("uid"), scanner.get("gid")) != (CLAMAV_SCANNER_UID_V1, CLAMAV_SCANNER_GID_V1)
        or (scanner.get("cpu_limit"), scanner.get("memory_limit"), scanner.get("pids_limit")) != ("2", "4GiB", 128)
        or scanner.get("maximum_runtime_seconds") != 120
        or _mapping_v1(scanner.get("temporary_storage")) != _tmpfs_profile_v1(_SCANNER_TMPFS)
        or broker.get("task_code") != "kb-content-task-broker-once"
        or broker.get("entrypoint_code") != _BROKER_ENTRYPOINT_CODE
        or _mapping_v1(broker.get("signature_source")).get("path")
        != CLAMAV_SIGNATURE_SOURCE_PATH_V1.as_posix()
        or _mapping_v1(broker.get("docker_daemon_socket")).get("path")
        != _DOCKER_SOCKET.as_posix()
    ):
        raise ValueError("content child task profile")
    return scanner

def _tmpfs_profile_v1(mount: DockerTmpfsMountV1) -> dict[str, object]:
    """把类型化 tmpfs 规格转换为候选中的精确 profile 对象。"""

    return {
        "path": mount.target.value,
        "kind": "tmpfs",
        "size_mib": mount.size_mib,
        "uid": mount.uid,
        "gid": mount.gid,
        "mode": mount.mode.value,
        "mount_options": [option.value for option in mount.options],
    }


def _runtime_image_reference_v1(
    value: Mapping[str, object],
    *,
    expected_manifest_digest: str,
    expected_docling_version: str,
    expected_pypdfium2_version: str,
    expected_pikepdf_version: str,
) -> str:
    reference = value.get("image_reference")
    container_id = value.get("container_id")
    verification_ref = value.get("verification_ref")
    execution = _mapping_v1(value.get("execution_contract"))
    runtime = _mapping_v1(value.get("runtime_check"))
    if (
        set(value)
        != {
            "schema_version",
            "container_id",
            "verification_ref",
            "image_reference",
            "final_linux_amd64_manifest_digest",
            "execution_contract",
            "runtime_check",
        }
        or type(value.get("schema_version")) is not int or value.get("schema_version") != 1
        or not isinstance(container_id, str)
        or _CONTAINER_ID.fullmatch(container_id) is None
        or not isinstance(verification_ref, str)
        or _VERIFICATION_REF.fullmatch(verification_ref) is None
        or not isinstance(reference, str)
        or reference.count("@") != 1
        or reference.rpartition("@")[2] != expected_manifest_digest
        or value.get("final_linux_amd64_manifest_digest") != expected_manifest_digest
        or execution.get("entrypoint") != [*_PARSER_ENTRYPOINT, "--self-test", "parser"]
        or execution.get("network_mode") != "none"
        or execution.get("runtime") != "runc"
        or execution.get("user") != f"{DOCUMENT_PARSER_UID_V1}:{DOCUMENT_PARSER_GID_V1}"
        or set(runtime)
        != {
            "schema_version",
            "worker_kind",
            "docling_version",
            "pypdfium2_version",
            "pikepdf_version",
        }
        or type(runtime.get("schema_version")) is not int or runtime.get("schema_version") != 1
        or runtime.get("worker_kind") != "parser"
        or runtime.get("docling_version") != expected_docling_version
        or runtime.get("pypdfium2_version") != expected_pypdfium2_version
        or runtime.get("pikepdf_version") != expected_pikepdf_version
    ):
        raise ValueError("docling runtime check")
    return reference


def _locked_wheel_version_v1(value: Mapping[str, object], *, package: str) -> str:
    """从冻结 wheel 清单唯一解析一个包版本，不依赖运行环境元数据。"""

    wheels = value.get("wheels")
    if not isinstance(wheels, list) or not wheels:
        raise ValueError("docling wheel inventory")
    prefix = package + "-"
    versions: list[str] = []
    for raw in wheels:
        wheel = _mapping_v1(raw)
        filename = wheel.get("filename")
        if not isinstance(filename, str) or not filename.startswith(prefix):
            continue
        version, separator, suffix = filename.removeprefix(prefix).partition("-")
        if not version or separator != "-" or not suffix.endswith(".whl"):
            raise ValueError("docling wheel filename")
        versions.append(version)
    if len(versions) != 1:
        raise ValueError("docling wheel owner")
    return versions[0]


def _proof_digest_v1(proof: RegisteredBindingProofV1, field: str) -> str:
    if not isinstance(proof, RegisteredBindingProofV1):
        raise ValueError("binding proof")
    value = proof.evidence.get(field)
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise ValueError("binding proof evidence")
    return value


def _resolve_pointer_v1(document: Mapping[str, object], pointer: str) -> object:
    if not pointer.startswith("#/"):
        raise ValueError("identity pointer")
    current: object = document
    for raw in pointer[2:].split("/"):
        if "~" in raw.replace("~0", "").replace("~1", ""):
            raise ValueError("identity pointer")
        token = raw.replace("~1", "/").replace("~0", "~")
        current_mapping = _mapping_v1(current)
        if token not in current_mapping:
            raise ValueError("identity pointer")
        current = current_mapping[token]
    return current


def _parse_daily_build_time_v1(header: bytes) -> datetime:
    if len(header) != 512 or b"\x00" in header:
        raise OSError("daily signature header invalid")
    normalized = header.rstrip(b" \r\n")
    if not normalized.startswith(b"ClamAV-VDB:") or b"\r" in normalized or b"\n" in normalized:
        raise OSError("daily signature header invalid")
    fields = normalized.split(b":")
    if len(fields) != 9 or not fields[8].isascii() or not fields[8].isdigit():
        raise OSError("daily signature build time invalid")
    seconds = int(fields[8])
    if not 1 <= seconds <= (1 << 63) - 1:
        raise OSError("daily signature build time invalid")
    try:
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError):
        raise OSError("daily signature build time invalid") from None


def _require_snapshot_unchanged_v1(state: _SignatureSnapshotStateV1) -> None:
    current_directory = os.lstat(state.path)
    if (
        not _same_directory_v1(state.directory, current_directory)
        or state.directory.st_ctime_ns != current_directory.st_ctime_ns
        or tuple(sorted(os.listdir(state.path))) != CLAMAV_SIGNATURE_MEMBER_NAMES_V1
    ):
        raise ContentTaskBrokerHostFailure("content_task_broker_signature_snapshot_changed")
    for name, expected in state.files:
        current = os.lstat(state.path / name)
        if not same_file_snapshot_v1(expected, current):
            raise ContentTaskBrokerHostFailure("content_task_broker_signature_snapshot_changed")


def _clamav_spec_v1(
    *,
    image_reference: str,
    labels: Mapping[str, str],
    entrypoint: tuple[str, ...],
    mounts: tuple[DockerBindMountV1, ...],
) -> DockerContainerSpecV1:
    return DockerContainerSpecV1(
        image_reference=image_reference,
        entrypoint=entrypoint,
        uid=CLAMAV_SCANNER_UID_V1,
        gid=CLAMAV_SCANNER_GID_V1,
        cpu_limit="2",
        memory_limit="4GiB",
        pids_limit=128,
        tmpfs_mounts=(_SCANNER_TMPFS,),
        labels=labels,
        managed_label_fields=_CHILD_LABEL_FIELDS,
        mounts=mounts,
        environment=(("NVIDIA_VISIBLE_DEVICES", "void"),),
        single_environment_keys=frozenset({"NVIDIA_VISIBLE_DEVICES"}),
        forbidden_environment_keys=_RESERVED_GPU_ENVIRONMENT_KEYS - {"NVIDIA_VISIBLE_DEVICES"},
        network_plan=DockerNetworkPlanV1.none_v1(),
    )


def _parser_spec_v1(
    *,
    image_reference: str,
    labels: Mapping[str, str],
    socket_directory: Path,
    invocation_file: Path,
    credential_file: Path,
) -> DockerContainerSpecV1:
    """把已验证的当前 parser profile 转换为公共 Docker 规格。"""

    return DockerContainerSpecV1(
        image_reference=image_reference,
        entrypoint=_PARSER_ENTRYPOINT,
        uid=DOCUMENT_PARSER_UID_V1,
        gid=DOCUMENT_PARSER_GID_V1,
        cpu_limit="2",
        memory_limit="8GiB",
        pids_limit=256,
        tmpfs_mounts=(_PARSER_WORK_TMPFS,),
        labels=labels,
        managed_label_fields=_CHILD_LABEL_FIELDS,
        mounts=(
            DockerBindMountV1(socket_directory, str(KNOWLEDGE_DOCUMENT_PARSER_SOCKET_ROOT_PATH), True),
            DockerBindMountV1(
                invocation_file,
                str(CONTAINER_SECRET_ROOT_PATH / "document-parser-invocation"),
                False,
            ),
            DockerBindMountV1(
                credential_file,
                str(CONTAINER_SECRET_ROOT_PATH / "document-parser-credential"),
                False,
            ),
        ),
        environment=(("NVIDIA_VISIBLE_DEVICES", "void"),),
        single_environment_keys=frozenset({"NVIDIA_VISIBLE_DEVICES"}),
        forbidden_environment_keys=_RESERVED_GPU_ENVIRONMENT_KEYS - {"NVIDIA_VISIBLE_DEVICES"},
        network_plan=DockerNetworkPlanV1.none_v1(),
    )


def _require_parent_container_v1(
    row: Mapping[str, object],
    *,
    identity: ContentBrokerParentIdentityV1,
    locked: _LockedRuntimeV1,
    required_status: str,
) -> None:
    config = _mapping_v1(row.get("Config"))
    host = _mapping_v1(row.get("HostConfig"))
    state = _mapping_v1(row.get("State"))
    labels = _mapping_v1(config.get("Labels"))
    image = config.get("Image")
    mounts = row.get("Mounts")
    process_id = state.get("Pid")
    if not isinstance(image, str) or image.rpartition("@")[2] != identity.parent_image_manifest_digest:
        raise ContentTaskBrokerHostFailure("content_task_broker_parent_identity_invalid")
    if not isinstance(mounts, list):
        raise ContentTaskBrokerHostFailure("content_task_broker_parent_identity_invalid")
    mount_values = tuple((item.get("Source"), item.get("Destination")) for item in mounts if isinstance(item, Mapping))
    if (
        row.get("Id") != identity.parent_container_id
        or config.get("User") != f"{IMPORT_BUILD_WORKER_UID_V1}:{IMPORT_BUILD_WORKER_GID_V1}"
        or labels.get("operation_ref") != identity.operation_ref
        or labels.get("task_code") != _PARENT_SERVICE_CODE
        or labels.get("candidate_lock_digest") != locked.profile.candidate_lock_digest
        or labels.get("version_manifest_digest") != locked.profile.version_manifest_digest
        or state.get("Status") != required_status
        or required_status == "running"
        and (type(process_id) is not int or process_id <= 1)
        or host.get("Privileged") is not False
        or host.get("DeviceRequests")
        or host.get("Devices")
        or any(
            source in DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET.daemon_socket_paths_v1
            or target in DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET.daemon_socket_paths_v1
            for source, target in mount_values
        )
    ):
        raise ContentTaskBrokerHostFailure("content_task_broker_parent_identity_invalid")


def _require_parser_sources_v1(
    launch: ContentBrokerParserLaunchV1,
) -> tuple[tuple[Path, os.stat_result], ...]:
    expected = (
        (launch.task_directory, stat.S_IFDIR, 0, IMPORT_BUILD_WORKER_GID_V1, 0o710),
        (launch.socket_directory, stat.S_IFDIR, DOCUMENT_PARSER_UID_V1, IMPORT_BUILD_WORKER_GID_V1, 0o2710),
        (launch.invocation_file, stat.S_IFREG, DOCUMENT_PARSER_UID_V1, DOCUMENT_PARSER_GID_V1, 0o400),
        (launch.credential_file, stat.S_IFREG, DOCUMENT_PARSER_UID_V1, DOCUMENT_PARSER_GID_V1, 0o400),
    )
    result: list[tuple[Path, os.stat_result]] = []
    for path, kind, uid, gid, mode in expected:
        value = os.lstat(path)
        if (
            stat.S_IFMT(value.st_mode) != kind
            or value.st_uid != uid
            or value.st_gid != gid
            or stat.S_IMODE(value.st_mode) != mode
            or kind == stat.S_IFREG
            and value.st_nlink != 1
        ):
            raise ContentTaskBrokerHostFailure("content_task_broker_parser_source_invalid")
        result.append((path, value))
    try:
        os.lstat(launch.expected_socket)
    except FileNotFoundError:
        return tuple(result)
    raise ContentTaskBrokerHostFailure("content_task_broker_parser_socket_reused")


def _require_parser_sources_unchanged_v1(
    values: tuple[tuple[Path, os.stat_result], ...],
) -> None:
    for path, expected in values:
        current = os.lstat(path)
        same = (
            _same_directory_v1(expected, current)
            if stat.S_ISDIR(expected.st_mode)
            else same_file_snapshot_v1(expected, current)
        )
        if not same:
            raise ContentTaskBrokerHostFailure("content_task_broker_parser_source_changed")


def _require_scan_input_v1(
    path: Path,
    *,
    expected_digest: str,
    expected_size: int,
    maximum_size: int,
    lifecycle_check: Callable[[], None],
) -> os.stat_result:
    if (
        not isinstance(expected_digest, str)
        or _SHA256.fullmatch(expected_digest) is None
        or type(expected_size) is not int
        or type(maximum_size) is not int
        or not 1 <= maximum_size <= _MAX_SCANNER_INPUT_BYTES
        or not 1 <= expected_size <= maximum_size
    ):
        raise ContentTaskBrokerHostFailure("content_task_broker_scan_input_invalid")
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_uid != CLAMAV_SCANNER_UID_V1
            or before.st_gid != CLAMAV_SCANNER_GID_V1
            or stat.S_IMODE(before.st_mode) != 0o400
            or before.st_size != expected_size
            or not hmac.compare_digest(
                _digest_descriptor_v1(
                    descriptor,
                    expected_size,
                    lifecycle_check=lifecycle_check,
                ),
                expected_digest,
            )
            or not same_file_snapshot_v1(before, os.fstat(descriptor))
        ):
            raise ContentTaskBrokerHostFailure("content_task_broker_scan_input_invalid")
        return before
    finally:
        os.close(descriptor)


def _require_scan_input_unchanged_v1(
    path: Path,
    expected: os.stat_result,
    *,
    expected_digest: str,
    lifecycle_check: Callable[[], None],
) -> None:
    current = os.lstat(path)
    if not same_file_snapshot_v1(expected, current):
        raise ContentTaskBrokerHostFailure("content_task_broker_scan_input_changed")
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        if not hmac.compare_digest(
            _digest_descriptor_v1(
                descriptor,
                expected.st_size,
                lifecycle_check=lifecycle_check,
            ),
            expected_digest,
        ):
            raise ContentTaskBrokerHostFailure("content_task_broker_scan_input_changed")
    finally:
        os.close(descriptor)


def _signature_root_identity_digest_v1(
    root: os.stat_result,
    *,
    signature_file_inventory_digest: str,
) -> str:
    """按候选字段名绑定快照根设备、inode 和同一份文件清单摘要。"""

    if (
        not stat.S_ISDIR(root.st_mode)
        or not isinstance(signature_file_inventory_digest, str)
        or _SHA256.fullmatch(signature_file_inventory_digest) is None
    ):
        raise ContentTaskBrokerHostFailure("content_task_broker_signature_mount_invalid")
    try:
        directory_device = encode_positive_uint64_decimal_v1(root.st_dev)
        directory_inode = encode_positive_uint64_decimal_v1(root.st_ino)
    except ValueError:
        raise ContentTaskBrokerHostFailure("content_task_broker_signature_mount_invalid") from None
    return _canonical_digest_v1(
        {
            "directory_device": directory_device,
            "directory_inode": directory_inode,
            "signature_file_inventory_digest": signature_file_inventory_digest,
        }
    )


def _child_labels_v1(
    *,
    candidate_lock_digest: str,
    operation_ref: str,
    task_code: str,
    task_ref: str,
) -> Mapping[str, str]:
    labels = {
        "com.lyraflock-kb.candidate-lock-digest": candidate_lock_digest,
        "com.lyraflock-kb.operation-ref": operation_ref,
        "com.lyraflock-kb.task-code": task_code,
        "com.lyraflock-kb.task-ref": task_ref,
    }
    if set(labels) != _CHILD_LABEL_FIELDS:
        raise AssertionError("child labels")
    return MappingProxyType(labels)


def _require_parent_identity_v1(
    identity: object,
    *,
    operation_ref: str,
) -> None:
    if (
        not isinstance(identity, ContentBrokerParentIdentityV1)
        or identity.operation_ref != operation_ref
        or _SHA256.fullmatch(identity.operation_identity_digest) is None
        or _CONTAINER_ID.fullmatch(identity.parent_container_id) is None
        or _SHA256.fullmatch(identity.parent_image_manifest_digest) is None
    ):
        raise ContentTaskBrokerHostFailure("content_task_broker_parent_identity_invalid")


def _require_operation_root_v1(descriptor: int, *, operation_ref: str) -> Path:
    if type(descriptor) is not int or descriptor < 0:
        raise ContentTaskBrokerHostFailure("content_task_broker_operation_root_invalid")
    _require_uuidv7_v1(operation_ref)
    value = os.fstat(descriptor)
    try:
        resolved = Path(os.readlink(_PROC_ROOT / "self" / "fd" / str(descriptor)))
        named = os.lstat(resolved)
    except OSError:
        raise ContentTaskBrokerHostFailure("content_task_broker_operation_root_invalid") from None
    if (
        not resolved.is_absolute()
        or resolved.name != operation_ref
        or resolved != Path(os.path.normpath(resolved))
        or not stat.S_ISDIR(value.st_mode)
        or value.st_uid != 0
        or value.st_gid != IMPORT_BUILD_WORKER_GID_V1
        or stat.S_IMODE(value.st_mode) != 0o710
        or not os.path.samestat(value, named)
    ):
        raise ContentTaskBrokerHostFailure("content_task_broker_operation_root_invalid")
    return resolved


def _docker_socket_snapshot_v1() -> _DockerSocketSnapshotV1:
    value = os.lstat(_DOCKER_SOCKET)
    if not stat.S_ISSOCK(value.st_mode) or value.st_uid != 0 or stat.S_IMODE(value.st_mode) & 0o002:
        raise ContentTaskBrokerHostFailure("content_task_broker_docker_socket_invalid")
    return _DockerSocketSnapshotV1(value)


def _require_docker_socket_unchanged_v1(expected: _DockerSocketSnapshotV1) -> None:
    current = _docker_socket_snapshot_v1().identity
    if not same_file_snapshot_v1(expected.identity, current):
        raise ContentTaskBrokerHostFailure("content_task_broker_docker_socket_changed")


def _require_lifecycle_descriptors_open_v1(descriptors: Sequence[int]) -> None:
    poller = select.poll()
    for descriptor in descriptors:
        if type(descriptor) is not int or descriptor < 0:
            raise ContentTaskBrokerHostFailure("content_task_broker_lifecycle_invalid")
        try:
            os.fstat(descriptor)
            poller.register(descriptor, select.POLLHUP | select.POLLERR | select.POLLNVAL)
        except OSError:
            raise ContentTaskBrokerHostFailure("content_task_broker_lifecycle_invalid") from None
    if poller.poll(0):
        raise ContentTaskBrokerHostFailure("content_task_broker_parent_closed")


def _docker_guard_v1(deadline_boottime_ns: int, *descriptors: int) -> DockerExecutionGuardV1:
    try:
        return DockerExecutionGuardV1(deadline_boottime_ns, tuple(descriptors))
    except ValueError:
        raise ContentTaskBrokerHostFailure("content_task_broker_lifecycle_invalid") from None


def _read_proc_regular_v1(path: Path, *, maximum_bytes: int) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise OSError("proc identity")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, min(_READ_CHUNK_BYTES, maximum_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > maximum_bytes:
                raise OSError("proc output too large")
        after = os.fstat(descriptor)
        if not _same_directory_v1(before, after):
            raise OSError("proc identity changed")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _decode_docker_inspect_v1(raw: str) -> Mapping[str, object]:
    value = _decode_json_v1(raw.encode("utf-8"))
    if not isinstance(value, list) or len(value) != 1:
        raise ContentTaskBrokerHostFailure("content_task_broker_docker_inspect_invalid")
    return _mapping_v1(value[0])


def _decode_unique_json_mapping_v1(raw: bytes) -> Mapping[str, object]:
    return _mapping_v1(_decode_json_v1(raw))


def _decode_json_v1(raw: bytes) -> object:
    """在字节入口严格解码 UTF-8，并将严格 JSON 失败映射为本边界异常。"""

    try:
        return loads_strict_json(raw.decode("utf-8", errors="strict"))
    except (UnicodeError, StrictJsonError):
        raise ValueError("JSON invalid") from None


def _required_text_v1(value: object, *, label: str) -> str:
    """读取冻结候选中的非空文本身份，不做默认值或字符串转换。"""

    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(label)
    return value


def _required_sha256_v1(value: object, *, label: str) -> str:
    """读取冻结候选中的规范 SHA-256 文本。"""

    text = _required_text_v1(value, label=label)
    if _SHA256.fullmatch(text) is None:
        raise ValueError(label)
    return text


def _mapping_v1(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError("mapping invalid")
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError("mapping invalid")
        result[key] = item
    return result


def _digest_descriptor_v1(
    descriptor: int,
    expected_size: int,
    *,
    lifecycle_check: Callable[[], None],
) -> str:
    digest = hashlib.sha256()
    offset = 0
    lifecycle_check()
    while offset < expected_size:
        chunk = os.pread(descriptor, min(_READ_CHUNK_BYTES, expected_size - offset), offset)
        if not chunk:
            raise OSError("file truncated")
        digest.update(chunk)
        offset += len(chunk)
        lifecycle_check()
    if os.pread(descriptor, 1, expected_size):
        raise OSError("file grew")
    lifecycle_check()
    return "sha256:" + digest.hexdigest()


def _same_directory_v1(left: os.stat_result, right: os.stat_result) -> bool:
    return all(
        getattr(left, field) == getattr(right, field) for field in ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid")
    )


def _canonical_digest_v1(value: Mapping[str, object]) -> str:
    return _digest_bytes_v1(canonical_json_bytes_v1(value))


def _digest_bytes_v1(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _require_uuidv7_v1(value: object) -> str:
    if not isinstance(value, str) or _UUIDV7.fullmatch(value) is None:
        raise ContentTaskBrokerHostFailure("content_task_broker_operation_identity_invalid")
    return value


__all__ = [
    "ContentTaskBrokerHostFailure",
    "PosixContentTaskBrokerHostV1",
]
