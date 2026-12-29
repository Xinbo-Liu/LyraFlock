"""冻结任务 profile 的解析与核验；只消费已核验端点及受限当前身份读取器。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from agent_contracts.deployment.oci import (
    immutable_reference_from_tag_v1,
)
from agent_contracts.deployment.runtime_layout import (
    CONTAINER_SECRET_ROOT_PATH,
    EVALUATION_EXECUTION_GID_V1,
    EVALUATION_EXECUTION_UID_V1,
    KNOWLEDGE_BUILD_STAGING_ROOT_PATH,
    KNOWLEDGE_CAS_ROOT_PATH,
    KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH,
    KNOWLEDGE_DOCUMENT_PARSER_SOCKET_ROOT_PATH,
    KNOWLEDGE_INBOX_ROOT_PATH,
    KNOWLEDGE_KBCTL_UID_V1,
    KNOWLEDGE_MODEL_ROOT_PATH,
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    KNOWLEDGE_SERVICE_GID_V1,
    KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH,
    KNOWLEDGE_STATIC_SECRET_ROOT_PATH,
    RUNTIME_GID,
    RUNTIME_UID,
)
from knowledge_base.adapters.execution import task_records as _records
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
from knowledge_base.adapters.execution.one_shot_docker_drivers import (
    OneShotDockerProducerDriverV1,
)
from knowledge_base.adapters.filesystem.deletion_target import (
    CAS_PUBLICATION_TARGET_BINDINGS_V1,
    GOVERNED_CONTENT_TARGET_BINDINGS_V1,
    LOCAL_DELETION_TARGET_BINDINGS_V1,
)
from knowledge_base.domain.build.build_broker import (
    IMPORT_BUILD_WORKER_GID_V1,
    IMPORT_BUILD_WORKER_UID_V1,
    ImportBuildOperationKindV1,
)
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherFailure,
    OneShotDirectTaskTypeV1,
    OneShotProducerTaskTypeV1,
)
from knowledge_base.domain.execution.service_endpoints import (
    ImportProcessingSlotV1,
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
    resolve_knowledge_service_endpoints_from_postgres_deletion_network_v1,
    resolve_knowledge_service_endpoints_from_qdrant_control_network_v1,
    resolve_knowledge_service_endpoints_v1,
)
from knowledge_base.domain.governance.access_change import (
    ACCESS_CHANGE_PUBLISH_TASK_GID_V1,
    ACCESS_CHANGE_PUBLISH_TASK_UID_V1,
)
from knowledge_base.domain.governance.deletion import (
    POSTGRES_DELETION_TARGET_KINDS_V1,
)
from knowledge_base.domain.governance.outbox import (
    QDRANT_SNAPSHOT_TASK_GID_V1,
    QDRANT_SNAPSHOT_TASK_UID_V1,
    OutboxTaskTypeV1,
)
from knowledge_base.domain.governance.sftp_binding import (
    KnowledgeSftpBindingV1,
    access_change_network_address_v1,
)
from knowledge_base.ports.local_launcher import (
    OneShotProducerProfileV1,
)
from runtime_control.docker import (
    DockerTmpfsModeV1,
    DockerTmpfsMountV1,
    DockerTmpfsOptionV1,
    DockerTmpfsTargetV1,
    docker_cpu_nano_v1,
    docker_memory_bytes_v1,
)

_QDRANT_MANAGEMENT_SECRET_ID: Final[str] = "qdrant_management_api_key"


_QDRANT_SNAPSHOT_SECRET_ID: Final[str] = "qdrant_snapshot_jwt"


_QDRANT_WRITER_SECRET_ID: Final[str] = "qdrant_writer_jwt"


_PLACEHOLDER: Final[re.Pattern[str]] = re.compile(r"<([a-z][a-z0-9_]*)>")


_ENVIRONMENT_KEY: Final[re.Pattern[str]] = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")


_RESERVED_GPU_ENVIRONMENT_KEYS: Final[frozenset[str]] = frozenset(
    {"CUDA_VISIBLE_DEVICES", "NVIDIA_DRIVER_CAPABILITIES", "NVIDIA_VISIBLE_DEVICES"}
)


_CONTENT_TASK_BROKER_ROOT_REF: Final[str] = (
    "#/fixed_policies/import_package_processing/content_task_broker_protocol/host_path_resolution_contract"
)


@dataclass(frozen=True, slots=True)
class ResolvedDirectMountV1:
    """把 direct profile 的闭集挂载保存为一次解析后的类型化值。"""

    mount_code: str
    host_source: str | None
    host_source_root_ref: str | None
    host_source_relative_path: str | None
    container_target: str
    read_only: bool
    allowed_subtree: str


_DIRECT_MOUNT_CONTRACTS_V1: Final[tuple[ResolvedDirectMountV1, ...]] = (
    ResolvedDirectMountV1(
        mount_code="build_attempt_staging",
        host_source=f"{KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH}/<attempt_ref>",
        host_source_root_ref=None,
        host_source_relative_path=None,
        container_target=f"{KNOWLEDGE_BUILD_STAGING_ROOT_PATH}/<attempt_ref>",
        read_only=False,
        allowed_subtree="current_attempt_only",
    ),
    ResolvedDirectMountV1(
        mount_code="content_task_broker_socket",
        host_source=None,
        host_source_root_ref=_CONTENT_TASK_BROKER_ROOT_REF,
        host_source_relative_path="broker.sock",
        container_target=f"{KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH}/broker.sock",
        read_only=True,
        allowed_subtree="exact_current_operation_broker_socket",
    ),
    ResolvedDirectMountV1(
        mount_code="document_parser_socket_root",
        host_source=None,
        host_source_root_ref=_CONTENT_TASK_BROKER_ROOT_REF,
        host_source_relative_path="document-parser",
        container_target=str(KNOWLEDGE_DOCUMENT_PARSER_SOCKET_ROOT_PATH),
        read_only=True,
        allowed_subtree="exact_current_operation_parser_socket_root",
    ),
    ResolvedDirectMountV1(
        mount_code="import_operation_identity",
        host_source=None,
        host_source_root_ref=_CONTENT_TASK_BROKER_ROOT_REF,
        host_source_relative_path="operation-identity.json",
        container_target=str(CONTAINER_SECRET_ROOT_PATH / "lyraflock-kb-import-operation-identity"),
        read_only=True,
        allowed_subtree="exact_current_operation_identity_file",
    ),
    ResolvedDirectMountV1(
        mount_code="import_package_inbox",
        host_source=f"{KNOWLEDGE_INBOX_ROOT_PATH}/<import_package_ref>",
        host_source_root_ref=None,
        host_source_relative_path=None,
        container_target=f"{KNOWLEDGE_INBOX_ROOT_PATH}/<import_package_ref>",
        read_only=True,
        allowed_subtree="current_import_package_only",
    ),
    ResolvedDirectMountV1(
        mount_code="space_cas",
        host_source=f"{KNOWLEDGE_CAS_ROOT_PATH}/<space_ref>",
        host_source_root_ref=None,
        host_source_relative_path=None,
        container_target=f"{KNOWLEDGE_CAS_ROOT_PATH}/<space_ref>",
        read_only=False,
        allowed_subtree="current_space_only",
    ),
)


@dataclass(frozen=True, slots=True)
class ResolvedProducerV1:
    """由冻结 profile 与 driver 共同解析出的 Docker 固定输入。"""

    image_reference: str
    entrypoint: tuple[str, ...]
    uid: int
    gid: int
    cpu_limit: str
    memory_limit: str
    pids_limit: int
    maximum_runtime_seconds: int
    network_addresses: tuple[tuple[str, str], ...]
    read_only_mounts: tuple[str, ...]
    read_write_mounts: tuple[str, ...]
    secret_ids: tuple[str, ...]
    request_mount: Mapping[str, object] | None
    tmpfs_mounts: tuple[DockerTmpfsMountV1, ...]
    environment: tuple[tuple[str, str], ...]
    allowed_action_codes: frozenset[str] = frozenset()
    consumed_secret_profiles: tuple[ResolvedSecretFileV1, ...] = ()
    produced_secret_profiles: tuple[ResolvedSecretFileV1, ...] = ()
    direct_mounts: tuple[ResolvedDirectMountV1, ...] = ()
    network_addresses_by_task: tuple[tuple[str, tuple[str, str]], ...] = ()
    added_capabilities: tuple[str, ...] = ()
    deletion_leaf: str | None = None
    sftp_binding: KnowledgeSftpBindingV1 | None = None
    tokenizer_model_mount: ResolvedDirectMountV1 | None = None
    evaluation_mount_sources: Mapping[str, object] | None = None
    service_endpoints: KnowledgeServiceEndpointsV1 | None = None
    import_data_address: tuple[str, str] | None = None


@dataclass(frozen=True, slots=True)
class ResolvedSecretFileV1:
    """从 candidate Secret registry 解析出的单个精确文件交接合同。"""

    secret_id: str
    storage_class: str
    host_path: str
    container_path: str
    format_code: str
    scope_field: str | None


def _postgres_deletion_endpoints_v1(resolved: ResolvedProducerV1) -> KnowledgeServiceEndpointsV1:
    """从已冻结数据库清理叶的唯一网络绑定生成闭集服务端点。"""
    if resolved.deletion_leaf != "postgres" or len(resolved.network_addresses) != 1:
        raise LocalLauncherFailure("deletion_postgres_network_invalid")
    network, address = resolved.network_addresses[0]
    return resolve_knowledge_service_endpoints_from_postgres_deletion_network_v1(
        network=network,
        address=address, expected=resolved.service_endpoints,
    )


def _mapping_v1(document: Mapping[str, object], field_name: str) -> Mapping[str, object]:
    """读取 JSON 对象字段。"""

    value = document.get(field_name)
    if not isinstance(value, Mapping):
        raise ValueError(field_name)
    return value


def _access_change_tmpfs_v1(resources: Mapping[str, object]) -> tuple[DockerTmpfsMountV1, ...]:
    """核验元数据发布资源配置，将 Restic 缓存限定于任务私有 /tmp tmpfs。"""
    if resources != {
        "cpu_limit": "2",
        "memory_limit": "4GiB",
        "pids_limit": 128,
        "tmpfs_mounts": [{"path": "/tmp", "size_mib": 1024, "mount_options": ["nodev", "noexec", "nosuid"]}],
        "minimum_host_free_memory_gib": 12,
        "environment": {
            "HOME": "/tmp/home",
            "XDG_CACHE_HOME": "/tmp/cache",
            "RESTIC_CACHE_DIR": "/tmp/restic-cache",
            "TMPDIR": "/tmp",
        },
        "ephemeral_directory_setup": {
            "paths": ["/tmp/home", "/tmp/cache", "/tmp/restic-cache"],
            "created_by": "container_entrypoint_before_restic",
            "directory_owner_code": "task_uid:task_gid",
            "mode": "0700",
            "cleanup": "tmpfs_destroy_on_exit",
        },
    }:
        raise ValueError("access change metadata resource profile")
    return _locked_tmpfs_mounts_v1(
        [
            {
                "path": "/tmp",
                "size_mib": 1024,
                "mount_options": ["nodev", "noexec", "nosuid"],
                "uid": ACCESS_CHANGE_PUBLISH_TASK_UID_V1,
                "gid": ACCESS_CHANGE_PUBLISH_TASK_GID_V1,
                "mode": "0700",
            }
        ],
        expected_uid=ACCESS_CHANGE_PUBLISH_TASK_UID_V1,
        expected_gid=ACCESS_CHANGE_PUBLISH_TASK_GID_V1,
    )


def _locked_tmpfs_mounts_v1(
    value: object,
    *,
    expected_uid: int,
    expected_gid: int,
) -> tuple[DockerTmpfsMountV1, ...]:
    """把锁定 profile 的一个完整 tmpfs 对象解析为公共执行器闭集类型。"""

    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], Mapping):
        raise ValueError("tmpfs mounts")
    raw = value[0]
    if set(raw) != {"path", "size_mib", "uid", "gid", "mode", "mount_options"}:
        raise ValueError("tmpfs mount fields")
    raw_options = raw.get("mount_options")
    if (
        type(raw.get("uid")) is not int
        or raw.get("uid") != expected_uid
        or type(raw.get("gid")) is not int
        or raw.get("gid") != expected_gid
        or not isinstance(raw_options, list)
        or any(not isinstance(option, str) for option in raw_options)
    ):
        raise ValueError("tmpfs mount identity")
    return (
        DockerTmpfsMountV1(
            target=DockerTmpfsTargetV1(_strict_text_v1(raw.get("path"), "tmpfs path")),
            size_mib=_records._strict_int_v1(raw.get("size_mib"), "tmpfs size"),
            uid=expected_uid,
            gid=expected_gid,
            mode=DockerTmpfsModeV1(_strict_text_v1(raw.get("mode"), "tmpfs mode")),
            options=tuple(DockerTmpfsOptionV1(option) for option in raw_options),
        ),
    )


def _parse_direct_mount_contracts_v1(
    value: Sequence[object],
) -> tuple[ResolvedDirectMountV1, ...]:
    """严格读取 direct worker 既有六项操作数据挂载；模型挂载单独解析。"""

    if len(value) != len(_DIRECT_MOUNT_CONTRACTS_V1):
        raise ValueError("direct mount count")
    for raw, expected in zip(value, _DIRECT_MOUNT_CONTRACTS_V1, strict=True):
        if not isinstance(raw, Mapping) or dict(raw) != _direct_mount_profile_object_v1(expected):
            raise ValueError("direct mount contract")
    return _DIRECT_MOUNT_CONTRACTS_V1


def _parse_tokenizer_model_mount_v1(value: Mapping[str, object]) -> ResolvedDirectMountV1:
    """读取已密封候选的单个模型挂载；路径身份由同候选解析器与 TEI 交叉核定。"""

    source = _strict_text_v1(value.get("host_source"), "tokenizer host source")
    target = _strict_text_v1(value.get("container_target"), "tokenizer target")
    mount = ResolvedDirectMountV1(
        mount_code="embedding_tokenizer_model",
        host_source=source,
        host_source_root_ref=None,
        host_source_relative_path=None,
        container_target=target,
        read_only=True,
        allowed_subtree="exact_embedding_revision_only",
    )
    if (
        dict(value) != _direct_mount_profile_object_v1(mount)
        or not source.startswith(str(KNOWLEDGE_MODEL_ROOT_PATH) + "/")
        or not target.startswith("/data/")
        or any(part in {"", ".", ".."} for path in (source, target) for part in path.split("/")[1:])
        or _PLACEHOLDER.search(source + target)
    ):
        raise ValueError("tokenizer model mount invalid")
    return mount


def _direct_mount_profile_object_v1(value: ResolvedDirectMountV1) -> dict[str, object]:
    """把类型化 direct mount 转换为候选 profile 的精确 JSON 对象。"""

    result: dict[str, object] = {
        "mount_code": value.mount_code,
        "container_target": value.container_target,
        "read_only": value.read_only,
        "allowed_subtree": value.allowed_subtree,
        "recursive": False,
        "propagation": "rprivate",
    }
    if value.host_source is not None:
        result["host_source"] = value.host_source
    else:
        result["host_source_root_ref"] = value.host_source_root_ref
        result["host_source_relative_path"] = value.host_source_relative_path
    return result


def _string_list_v1(value: object, field_name: str) -> tuple[str, ...]:
    """读取无重复稳定标识列表。"""

    if (
        not isinstance(value, list)
        or any(not isinstance(item, str) or not item for item in value)
        or len(value) != len(set(value))
    ):
        raise ValueError(field_name)
    return tuple(value)


def _secret_profiles_v1(
    value: object,
    *,
    expected_ids: tuple[str, ...],
) -> tuple[ResolvedSecretFileV1, ...]:
    """读取 resolver 已选定的 Secret 条目，并保持任务声明顺序。"""

    if not isinstance(value, Mapping) or set(value) != set(expected_ids):
        raise ValueError("secret profile identity")
    selected: list[ResolvedSecretFileV1] = []
    for secret_id in expected_ids:
        raw = value.get(secret_id)
        if not isinstance(raw, Mapping):
            raise ValueError("secret profile")
        host_path = raw.get("host_path")
        container_path = raw.get("container_path")
        format_code = raw.get("format_code")
        storage_class = raw.get("storage_class")
        scope_field = raw.get("scope_field")
        if (
            _records._SAFE_ID.fullmatch(secret_id) is None
            or not isinstance(host_path, str)
            or not host_path.startswith("/")
            or not isinstance(container_path, str)
            or not container_path.startswith("/")
            or not isinstance(format_code, str)
            or _records._SAFE_ID.fullmatch(format_code) is None
            or storage_class not in {"host_static", "operation_scoped_tmpfs"}
            or (scope_field is not None and not isinstance(scope_field, str))
        ):
            raise ValueError("secret profile fields")
        selected.append(
            ResolvedSecretFileV1(
                secret_id=secret_id,
                storage_class=storage_class,
                host_path=host_path,
                container_path=container_path,
                format_code=format_code,
                scope_field=scope_field,
            )
        )
    return tuple(selected)


def _validate_qdrant_secret_contract_v1(
    *,
    task_type: OutboxTaskTypeV1,
    consumed: tuple[ResolvedSecretFileV1, ...],
    produced: tuple[ResolvedSecretFileV1, ...],
    secret_registry: Mapping[str, object],
) -> None:
    """把 Qdrant 管理密钥与 writer JWT 固定在宿主静态源和 operation tmpfs。"""

    if task_type is not OutboxTaskTypeV1.QDRANT_CONTROL:
        return
    if len(consumed) != 1 or len(produced) != 2:
        raise ValueError("qdrant secret count")
    management = consumed[0]
    produced_by_id = {profile.secret_id: profile for profile in produced}
    snapshot = produced_by_id.get(_QDRANT_SNAPSHOT_SECRET_ID)
    writer = produced_by_id.get(_QDRANT_WRITER_SECRET_ID)
    tmpfs = secret_registry.get("operation_scoped_tmpfs")
    handoff = secret_registry.get("runtime_token_handoff")
    consumers = secret_registry.get("consumer_profiles")
    if (
        management
        != ResolvedSecretFileV1(
            secret_id=_QDRANT_MANAGEMENT_SECRET_ID,
            storage_class="host_static",
            host_path=str(KNOWLEDGE_STATIC_SECRET_ROOT_PATH / _QDRANT_MANAGEMENT_SECRET_ID),
            container_path=str(CONTAINER_SECRET_ROOT_PATH / "qdrant_management_api_key"),
            format_code="qdrant_api_key_utf8_single_line",
            scope_field=None,
        )
        or snapshot
        != ResolvedSecretFileV1(
            secret_id=_QDRANT_SNAPSHOT_SECRET_ID,
            storage_class="operation_scoped_tmpfs",
            host_path=str(KNOWLEDGE_SECRET_TMPFS_ROOT_PATH / "<operation_ref>" / _QDRANT_SNAPSHOT_SECRET_ID),
            container_path=str(CONTAINER_SECRET_ROOT_PATH / "qdrant_snapshot_jwt"),
            format_code="qdrant_hs256_jwt_utf8_single_line",
            scope_field="backup_set_ref",
        )
        or writer
        != ResolvedSecretFileV1(
            secret_id=_QDRANT_WRITER_SECRET_ID,
            storage_class="operation_scoped_tmpfs",
            host_path=str(KNOWLEDGE_SECRET_TMPFS_ROOT_PATH / "<operation_ref>" / _QDRANT_WRITER_SECRET_ID),
            container_path=str(CONTAINER_SECRET_ROOT_PATH / "qdrant_writer_jwt"),
            format_code="qdrant_hs256_jwt_utf8_single_line",
            scope_field="attempt_ref",
        )
        or not isinstance(tmpfs, Mapping)
        or tmpfs.get("root_path") != str(KNOWLEDGE_SECRET_TMPFS_ROOT_PATH)
        or tmpfs.get("filesystem_code") != "root_owned_tmpfs"
        or tmpfs.get("mount_options") != ["nodev", "noexec", "nosuid"]
        or not isinstance(handoff, Mapping)
        or handoff.get("producer_delivery_code") != "private_file_create_new_then_root_validate_and_move"
        or handoff.get("environment_variable_forbidden") is not True
        or handoff.get("stdout_stderr_forbidden") is not True
        or handoff.get("persistent_copy_forbidden") is not True
        or not isinstance(consumers, Mapping)
        or consumers.get(OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER.value)
        != {
            "container_secret_root": str(CONTAINER_SECRET_ROOT_PATH),
            "uid": IMPORT_BUILD_WORKER_UID_V1,
            "gid": IMPORT_BUILD_WORKER_GID_V1,
        }
        or consumers.get("kb-qdrant-snapshot-once")
        != {
            "container_secret_root": str(CONTAINER_SECRET_ROOT_PATH),
            "uid": QDRANT_SNAPSHOT_TASK_UID_V1,
            "gid": QDRANT_SNAPSHOT_TASK_GID_V1,
        }
    ):
        raise ValueError("qdrant secret handoff contract")


def _strict_text_v1(value: object, field_name: str) -> str:
    """读取非空无控制字符文本。"""

    if not isinstance(value, str) or not value or any(ord(character) < 0x20 for character in value):
        raise ValueError(field_name)
    return value


def _strict_exact_positive_int_v1(value: object, *, expected: int, field_name: str) -> int:
    """只接受与冻结 profile 声明值完全相等的正整数。"""

    if type(value) is not int or type(expected) is not int or value <= 0 or value != expected:
        raise ValueError(field_name)
    return value


def _environment_v1(value: object) -> tuple[tuple[str, str], ...]:
    """读取冻结资源 profile 的无秘密固定环境，并按 UTF-8 key 排序。"""

    if not isinstance(value, Mapping):
        raise ValueError("environment")
    selected: list[tuple[str, str]] = []
    for key, item in value.items():
        if (
            not isinstance(key, str)
            or _ENVIRONMENT_KEY.fullmatch(key) is None
            or not isinstance(item, str)
            or not item
            or any(ord(character) < 0x20 or ord(character) == 0x7F for character in item)
            or key in _RESERVED_GPU_ENVIRONMENT_KEYS
        ):
            raise ValueError("environment")
        selected.append((key, item))
    selected.sort(key=lambda pair: pair[0].encode("utf-8"))
    return tuple(selected)


def _parse_network_address_v1(value: str) -> tuple[str, str]:
    """解析冻结 `network:IPv4`；不接受 count 或默认地址。"""

    parts = value.split(":")
    if len(parts) != 2 or _records._SAFE_ID.fullmatch(parts[0]) is None:
        raise ValueError("network address")
    octets = parts[1].split(".")
    if len(octets) != 4 or any(
        not item.isascii() or not item.isdecimal() or not 0 <= int(item) <= 255 for item in octets
    ):
        raise ValueError("network address")
    return parts[0], parts[1]


class TaskProfileResolverV1:
    """解析器不持有引擎或部署根；当前账户和 SFTP 绑定通过受限 reader 按调用读取。"""

    def __init__(
        self,
        *,
        project_image_reference: str,
        drivers: Mapping[OneShotProducerTaskTypeV1, OneShotDockerProducerDriverV1],
        service_endpoints: KnowledgeServiceEndpointsV1,
        read_application_identity: Callable[[], tuple[int, int]],
        read_sftp_binding: Callable[[], KnowledgeSftpBindingV1],
        import_slot: ImportProcessingSlotV1 | None = None,
    ) -> None:
        """输入来自引擎已核验配置；reader 沿原受信绑定读取，不重新选择运行根或端点。"""
        self._project_image_reference = project_image_reference
        self._drivers = drivers
        self._service_endpoints = service_endpoints
        self._import_slot = import_slot
        self._read_application_identity = read_application_identity
        self._read_sftp_binding = read_sftp_binding

    def resolve(
        self,
        profile: OneShotProducerProfileV1,
        *,
        deletion_leaf: str | None = None,
    ) -> ResolvedProducerV1:
        """解析锁定 profile，并在 driver 缺失时给出 task-specific 领取前失败码。"""

        if not isinstance(profile, OneShotProducerProfileV1):
            raise LocalLauncherFailure("task_profile_unavailable")
        driver = self._drivers.get(profile.task_type)
        if driver is None:
            raise LocalLauncherFailure(f"task_producer_driver_unregistered:{profile.task_type.value}")
        if profile.task_type is OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER:
            return self._resolve_direct_profile_v1(profile, driver=driver)
        try:
            locked = json.loads(profile.locked_profile_canonical_bytes)
            task_profile = _mapping_v1(locked, "task_profile")
            secret_profiles = _mapping_v1(locked, "secret_file_profiles")
            if profile.task_type is OutboxTaskTypeV1.DELETION:
                leaves = _mapping_v1(task_profile, "target_profiles")
                secret_leaves = _mapping_v1(secret_profiles, "target_profiles")
                if (
                    set(leaves) != {"local", "postgres", "application"}
                    or set(secret_leaves) != {"local", "postgres", "application"}
                    or not isinstance(deletion_leaf, str)
                    or deletion_leaf not in leaves
                ):
                    raise ValueError("deletion profile leaf selection")
                leaf_profile = _mapping_v1(leaves, deletion_leaf)
                expected_kinds = (
                    set(LOCAL_DELETION_TARGET_BINDINGS_V1)
                    | set(GOVERNED_CONTENT_TARGET_BINDINGS_V1)
                    | set(CAS_PUBLICATION_TARGET_BINDINGS_V1)
                    if deletion_leaf == "local"
                    else {"cache", "grounded_answer"}
                    if deletion_leaf == "application"
                    else set(POSTGRES_DELETION_TARGET_KINDS_V1)
                )
                if set(_string_list_v1(leaf_profile.get("target_kinds"), "target_kinds")) != expected_kinds:
                    raise ValueError("deletion leaf target kind set")
                task_profile = {**task_profile, **leaf_profile}
                secret_profiles = _mapping_v1(secret_leaves, deletion_leaf)
            elif deletion_leaf is not None:
                raise ValueError("unexpected deletion profile selection")
            artifact_identity = _mapping_v1(locked, "producer_artifact_identity")
            runtime = task_profile.get("runtime", task_profile)
            if not isinstance(runtime, Mapping):
                raise ValueError("runtime")
            resource_profile = locked.get("runtime_resource_profile")
            if resource_profile is None:
                resources: Mapping[str, object] = runtime
            elif isinstance(resource_profile, Mapping):
                resources = resource_profile
            else:
                raise ValueError("resource profile")
            registry_entry = _mapping_v1(locked, "producer_registry_entry")
            declared_entrypoint = registry_entry.get("absolute_entrypoint_argv")
            if (
                not isinstance(declared_entrypoint, list)
                or tuple(declared_entrypoint) != driver.entrypoint
                or any(not isinstance(item, str) for item in declared_entrypoint)
            ):
                raise LocalLauncherFailure(f"task_producer_driver_unregistered:{profile.task_type.value}")
            declared_actions = task_profile.get("allowed_task_codes", [])
            if (
                not isinstance(declared_actions, list)
                or any(not isinstance(item, str) for item in declared_actions)
                or driver.allowed_action_codes != frozenset(declared_actions)
            ):
                raise LocalLauncherFailure(f"task_producer_driver_unregistered:{profile.task_type.value}")
            image_reference = self._resolve_image_reference_v1(artifact_identity)
            networks = _string_list_v1(task_profile.get("network_addresses", []), "network_addresses")
            evaluation_sources = None
            if profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION:
                evaluation_configuration = _mapping_v1(locked, "evaluation_configuration")
                networks = _string_list_v1(evaluation_configuration.get("network_addresses"), "network_addresses")
                evaluation_sources = _mapping_v1(evaluation_configuration, "read_only_sources")
            network_addresses = tuple(_parse_network_address_v1(item) for item in networks)
            sftp_binding = None
            if profile.task_type is OutboxTaskTypeV1.QDRANT_CONTROL:
                declared = (
                    resolve_knowledge_service_endpoints_from_qdrant_control_network_v1(
                        network=network_addresses[0][0],
                        address=network_addresses[0][1],
                    )
                    if len(network_addresses) == 1
                    else None
                )
                if declared != PRODUCTION_DEPLOYMENT_PATHS_V1.service_endpoints:
                    raise ValueError("qdrant production network identity")
                network_addresses = (self._service_endpoints.qdrant_control_network_address,)
            elif deletion_leaf == "postgres":
                declared = (
                    resolve_knowledge_service_endpoints_from_postgres_deletion_network_v1(
                        network=network_addresses[0][0],
                        address=network_addresses[0][1],
                    )
                    if len(network_addresses) == 1
                    else None
                )
                if declared != PRODUCTION_DEPLOYMENT_PATHS_V1.service_endpoints:
                    raise ValueError("postgres deletion production network identity")
                network_addresses = (self._service_endpoints.postgres_deletion_network_address,)
            if profile.task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH:
                if network_addresses != (
                    access_change_network_address_v1(KnowledgeServiceEndpointProfileV1.PRODUCTION),
                ):
                    raise ValueError("access change production network identity")
                sftp_binding = self._read_sftp_binding()
                network_addresses = (sftp_binding.access_change_network_address,)
            if not network_addresses and profile.task_type is not OutboxTaskTypeV1.DELETION:
                raise ValueError("network_addresses")
            read_only = _string_list_v1(task_profile.get("read_only_mounts", []), "read_only_mounts")
            if evaluation_sources is not None:
                # 评测部署投影已经包含隔离端点；不能再拿通用 profile 删掉其实际所需挂载。
                read_only = tuple(evaluation_sources)
            read_write = _string_list_v1(task_profile.get("read_write_mounts", []), "read_write_mounts")
            if set(read_only) & set(read_write):
                raise ValueError("mount mode overlap")
            secrets = _string_list_v1(task_profile.get("file_secret_ids", []), "file_secret_ids")
            produced_secret_ids = _string_list_v1(
                task_profile.get("produced_secret_ids", []),
                "produced_secret_ids",
            )
            consumed_secret_profiles = _secret_profiles_v1(
                secret_profiles.get("consumed"),
                expected_ids=secrets,
            )
            all_produced_secret_profiles = _secret_profiles_v1(
                secret_profiles.get("produced"),
                expected_ids=produced_secret_ids,
            )
            produced_secret_profiles = all_produced_secret_profiles
            _validate_qdrant_secret_contract_v1(
                task_type=profile.task_type,
                consumed=consumed_secret_profiles,
                produced=produced_secret_profiles,
                secret_registry=secret_profiles,
            )
            request_mount = task_profile.get("request_mount")
            if request_mount is not None and not isinstance(request_mount, Mapping):
                raise ValueError("request_mount")
            tmpfs_mounts: tuple[DockerTmpfsMountV1, ...] = ()
            if profile.task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH:
                tmpfs_mounts = _access_change_tmpfs_v1(resources)
            elif profile.task_type is OutboxTaskTypeV1.RELEASE_EVALUATION:
                temporary = _mapping_v1(task_profile, "temporary_storage")
                if temporary.get("kind") != "tmpfs":
                    raise ValueError("evaluation temporary storage invalid")
                tmpfs_mounts = _locked_tmpfs_mounts_v1(
                    [
                        {key: value for key, value in temporary.items() if key != "kind"}
                        | {"uid": runtime.get("uid"), "gid": runtime.get("gid")},
                    ],
                    expected_uid=EVALUATION_EXECUTION_UID_V1,
                    expected_gid=EVALUATION_EXECUTION_GID_V1,
                )
            elif task_profile.get("temporary_storage") is not None or resources.get("tmpfs_mounts") is not None:
                raise ValueError("unregistered tmpfs profile")
            uid = _records._strict_int_v1(runtime.get("uid"), "uid", allow_zero=deletion_leaf == "local")
            gid = _records._strict_int_v1(runtime.get("gid"), "gid", allow_zero=deletion_leaf == "local")
            added_capabilities = tuple(_string_list_v1(runtime.get("cap_add", []), "cap_add"))
            if deletion_leaf == "local":
                if (
                    (uid, gid) != (0, 0)
                    or added_capabilities != ("DAC_OVERRIDE",)
                    or network_addresses
                    or secrets
                    or read_only
                    or read_write
                ):
                    raise ValueError("local deletion capability profile")
                if task_profile.get("target_bindings") != dict(LOCAL_DELETION_TARGET_BINDINGS_V1):
                    raise ValueError("local deletion target binding profile")
                if task_profile.get("cas_publication_target_bindings") != dict(CAS_PUBLICATION_TARGET_BINDINGS_V1):
                    raise ValueError("CAS publication target binding profile")
                if task_profile.get("governed_target_bindings") != dict(GOVERNED_CONTENT_TARGET_BINDINGS_V1):
                    raise ValueError("governed deletion target binding profile")
                if task_profile.get("governed_cas_owner") != {
                    "uid": IMPORT_BUILD_WORKER_UID_V1,
                    "gid": IMPORT_BUILD_WORKER_GID_V1,
                    "directory_mode": "0700",
                    "file_mode": "0400",
                }:
                    raise ValueError("governed deletion CAS ownership profile")
            elif deletion_leaf == "postgres":
                if (
                    (uid, gid) != (KNOWLEDGE_KBCTL_UID_V1, KNOWLEDGE_SERVICE_GID_V1)
                    or added_capabilities
                    or secrets != ("postgres_control_service_credentials",)
                    or read_only
                    or read_write
                ):
                    raise ValueError("postgres deletion capability profile")
            elif deletion_leaf == "application":
                if (
                    (uid, gid) != (RUNTIME_UID, RUNTIME_GID)
                    or added_capabilities
                    or network_addresses
                    or secrets
                    or read_only
                    or read_write
                    or task_profile.get("required_server_context") != "server_governance_context"
                    or task_profile.get("maximum_runtime_seconds") != 300
                ):
                    raise ValueError("application deletion capability profile")
                if task_profile.get("runtime_owner_source") != "application_binding":
                    raise ValueError("application deletion owner binding profile")
                try:
                    uid, gid = self._read_application_identity()
                except (OSError, ValueError):
                    # 原生应用配置漂移属于当前安装失效，不能误报为冻结任务 profile 损坏。
                    raise LocalLauncherFailure("task_application_binding_invalid") from None
            elif added_capabilities:
                raise ValueError("unregistered additional capability")
            if sftp_binding is not None and (
                (uid, gid) != (ACCESS_CHANGE_PUBLISH_TASK_UID_V1, ACCESS_CHANGE_PUBLISH_TASK_GID_V1)
                or read_only
                or read_write
                or secrets
                != ("access_change_restic_repository_password", "access_change_sftp_private_key", "sftp_known_hosts")
            ):
                raise ValueError("access change capability profile")
            resolved = ResolvedProducerV1(
                service_endpoints=self._service_endpoints,
                image_reference=image_reference,
                entrypoint=driver.entrypoint,
                uid=uid,
                gid=gid,
                cpu_limit=_strict_text_v1(resources.get("cpu_limit", "1"), "cpu_limit"),
                memory_limit=_strict_text_v1(
                    resources.get("memory_limit", "1GiB"),
                    "memory_limit",
                ),
                pids_limit=_records._strict_int_v1(resources.get("pids_limit"), "pids_limit"),
                maximum_runtime_seconds=_strict_exact_positive_int_v1(
                    runtime.get("maximum_runtime_seconds"),
                    expected=300 if deletion_leaf == "application" else profile.maximum_runtime_seconds,
                    field_name="maximum_runtime_seconds",
                ),
                network_addresses=network_addresses,
                read_only_mounts=read_only,
                read_write_mounts=read_write,
                secret_ids=secrets,
                request_mount=None if request_mount is None else dict(request_mount),
                tmpfs_mounts=tmpfs_mounts,
                environment=_environment_v1(resources.get("environment", {})),
                allowed_action_codes=driver.allowed_action_codes,
                consumed_secret_profiles=consumed_secret_profiles,
                produced_secret_profiles=produced_secret_profiles,
                added_capabilities=added_capabilities,
                deletion_leaf=deletion_leaf,
                evaluation_mount_sources=evaluation_sources,
                sftp_binding=sftp_binding,
            )
            if deletion_leaf == "postgres":
                _postgres_deletion_endpoints_v1(resolved)
            if resolved.maximum_runtime_seconds != profile.maximum_runtime_seconds and not (
                deletion_leaf == "application" and profile.maximum_runtime_seconds >= 300
            ):
                raise ValueError("runtime configuration mismatch")
            docker_cpu_nano_v1(resolved.cpu_limit)
            docker_memory_bytes_v1(resolved.memory_limit)
            return resolved
        except LocalLauncherFailure:
            raise
        except (KeyError, TypeError, ValueError):
            raise LocalLauncherFailure(f"task_profile_invalid:{profile.task_type.value}") from None

    def _resolve_direct_profile_v1(
        self,
        profile: OneShotProducerProfileV1,
        *,
        driver: OneShotDockerProducerDriverV1,
    ) -> ResolvedProducerV1:
        """解析 service 型直接 worker profile，不把它伪装成 outbox task profile。"""

        try:
            locked = json.loads(profile.locked_profile_canonical_bytes)
            service = _mapping_v1(locked, "task_profile")
            runtime = _mapping_v1(locked, "runtime")
            resources = _mapping_v1(locked, "runtime_resource_profile")
            artifact_identity = _mapping_v1(locked, "producer_artifact_identity")
            registry_entry = _mapping_v1(locked, "producer_registry_entry")
            declared_entrypoint = registry_entry.get("absolute_entrypoint_argv")
            declared_actions = registry_entry.get("allowed_action_codes")
            if (
                registry_entry.get("driver_code") != driver.driver_code
                or not isinstance(declared_entrypoint, list)
                or tuple(declared_entrypoint) != driver.entrypoint
                or not isinstance(declared_actions, list)
                or declared_actions != sorted(driver.allowed_action_codes)
            ):
                raise ValueError("entrypoint")
            networks = _string_list_v1(service.get("network_addresses", []), "network_addresses")
            network_addresses = tuple(_parse_network_address_v1(item) for item in networks)
            if not network_addresses:
                raise ValueError("network_addresses")
            raw_network_addresses_by_task = _mapping_v1(service, "network_addresses_by_task")
            if set(raw_network_addresses_by_task) != {ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD.value}:
                raise ValueError("network_addresses_by_task")
            network_addresses_by_task = tuple(
                (
                    task_code,
                    _parse_network_address_v1(_strict_text_v1(raw_address, f"network_addresses_by_task/{task_code}")),
                )
                for task_code, raw_address in raw_network_addresses_by_task.items()
            )
            all_network_addresses = (
                *network_addresses,
                *(address for _task_code, address in network_addresses_by_task),
            )
            if len(set(all_network_addresses)) != len(all_network_addresses):
                raise ValueError("network_addresses_by_task")
            declared_endpoints = resolve_knowledge_service_endpoints_v1(
                tuple(f"{network}:{address}" for network, address in all_network_addresses)
            )
            if declared_endpoints != PRODUCTION_DEPLOYMENT_PATHS_V1.service_endpoints:
                raise ValueError("direct production network identity")
            import_addresses = [declared_endpoints.import_network_addresses(slot)[1] for slot in ImportProcessingSlotV1]
            if service.get("import_slot_addresses") != [f"{net}:{address}" for net, address in import_addresses]:
                raise ValueError("import_slot_addresses")
            network_addresses = self._service_endpoints.parent_network_addresses[:1]
            network_addresses_by_task = (
                (
                    ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD.value,
                    self._service_endpoints.parent_network_addresses[1],
                ),
            )
            mounts = service.get("mounts")
            if not isinstance(mounts, list):
                raise ValueError("mounts")
            tokenizer_mounts = [
                item
                for item in mounts
                if isinstance(item, Mapping) and item.get("mount_code") == "embedding_tokenizer_model"
            ]
            if len(tokenizer_mounts) != 1:
                raise ValueError("tokenizer model mount count")
            tokenizer_model_mount = _parse_tokenizer_model_mount_v1(tokenizer_mounts[0])
            direct_mounts = _parse_direct_mount_contracts_v1(
                [item for item in mounts if item is not tokenizer_mounts[0]]
            )
            secrets = _string_list_v1(service.get("file_secret_ids", []), "file_secret_ids")
            secret_profiles = _mapping_v1(locked, "secret_file_profiles")
            consumed = _secret_profiles_v1(secret_profiles.get("consumed"), expected_ids=secrets)
            uid = _records._strict_int_v1(runtime.get("uid"), "uid")
            gid = _records._strict_int_v1(runtime.get("gid"), "gid")
            tmpfs_mounts = _locked_tmpfs_mounts_v1(
                resources.get("tmpfs_mounts"),
                expected_uid=uid,
                expected_gid=gid,
            )
            resolved = ResolvedProducerV1(
                service_endpoints=self._service_endpoints,
                image_reference=self._resolve_image_reference_v1(artifact_identity),
                entrypoint=driver.entrypoint,
                uid=uid,
                gid=gid,
                cpu_limit=_strict_text_v1(resources.get("cpu_limit"), "cpu_limit"),
                memory_limit=_strict_text_v1(resources.get("memory_limit"), "memory_limit"),
                pids_limit=_records._strict_int_v1(resources.get("pids_limit"), "pids_limit"),
                maximum_runtime_seconds=_strict_exact_positive_int_v1(
                    runtime.get("maximum_runtime_seconds"),
                    expected=profile.maximum_runtime_seconds,
                    field_name="maximum_runtime_seconds",
                ),
                network_addresses=network_addresses,
                read_only_mounts=(),
                read_write_mounts=(),
                secret_ids=secrets,
                request_mount=None,
                tmpfs_mounts=tmpfs_mounts,
                environment=(),
                allowed_action_codes=driver.allowed_action_codes,
                consumed_secret_profiles=consumed,
                direct_mounts=direct_mounts,
                network_addresses_by_task=network_addresses_by_task,
                import_data_address=(self._service_endpoints.import_network_addresses(self._import_slot)[1]
                                     if self._import_slot is not None else None),
                tokenizer_model_mount=tokenizer_model_mount,
            )
            if resolved.maximum_runtime_seconds != profile.maximum_runtime_seconds:
                raise ValueError("runtime configuration mismatch")
            docker_cpu_nano_v1(resolved.cpu_limit)
            docker_memory_bytes_v1(resolved.memory_limit)
            return resolved
        except (KeyError, TypeError, ValueError):
            raise LocalLauncherFailure(f"task_profile_invalid:{profile.task_type.value}") from None

    def _resolve_image_reference_v1(self, identity: Mapping[str, object]) -> str:
        """component 使用候选 manifest；项目 binding 只能使用 launcher 已验证镜像。"""

        kind = identity.get("identity_kind")
        code = identity.get("identity_code")
        if kind == "derived_binding" and code == "knowledge-project-service-image-digest":
            return self._project_image_reference
        if kind == "component":
            artifact = identity.get("artifact")
            if not isinstance(artifact, Mapping):
                raise ValueError("artifact")
            reference = artifact.get("reference")
            digest = artifact.get("linux_amd64_manifest_digest")
            if (
                not isinstance(reference, str)
                or not isinstance(digest, str)
                or _records._SHA256.fullmatch(digest) is None
            ):
                raise ValueError("artifact")
            return immutable_reference_from_tag_v1(reference, manifest_digest=digest)
        raise ValueError("artifact identity")
