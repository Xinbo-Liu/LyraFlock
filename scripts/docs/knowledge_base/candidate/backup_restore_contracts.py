"""校验备份与隔离恢复一次性任务所需的网络、卷和任务结果记录。"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any, Final

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_CAS_ROOT_PATH,
    KNOWLEDGE_MODEL_ROOT_PATH,
    KNOWLEDGE_RESTORE_ROOT_PATH,
    KNOWLEDGE_SERVICE_GID_V1,
)
from knowledge_base.domain.governance.outbox import QDRANT_SNAPSHOT_TASK_GID_V1, QDRANT_SNAPSHOT_TASK_UID_V1
from scripts.docs.knowledge_base.candidate.access_change_contracts import validate_access_change_record
from scripts.docs.knowledge_base.candidate.backup_inventory_contracts import validate_global_backup_inventory
from scripts.docs.knowledge_base.candidate.backup_schedule_contracts import validate_backup_schedule_contracts
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    require_mapping,
    require_nonempty_string,
    require_positive_integer,
    require_sequence,
    require_unique_strings,
    resolve_json_pointer,
)

_BACKUP_SEQUENCE: Final = (
    "source_and_artifact_inventory_staging",
    "postgres_backup_staging",
    "qdrant_snapshot_staging",
    "space_inventory_finalize",
    "sealed_capture_release",
    "restic_offhost_transfer",
    "offhost_repository_verify",
)
_RESTORE_SEQUENCE: Final = (
    "restic_backup_and_access_change_restore_fetch",
    "postgres_restore_verify",
    "qdrant_restore_verify",
    "access_state_manifest_and_anti_resurrection_verify",
)
_BACKUP_TASKS: Final = frozenset(
    {"kb-postgres-backup-once", "kb-qdrant-snapshot-once", "kb-backup-once"}
)
_RESTORE_TASKS: Final = frozenset(
    {
        "kb-restic-restore-once",
        "kb-postgres-restore-verify-once",
        "kb-qdrant-restore-verify-once",
        "kb-recovery-verify-once",
    }
)
_BACKUP_ROOT: Final = "/srv/lyraflock-kb/snapshot-staging/backup/<backup_set_ref>"
_RESTORE_ROOT: Final = f"{KNOWLEDGE_RESTORE_ROOT_PATH}/<restore_operation_ref>"
_TASK_RUNTIME_IDENTITIES: Final[Mapping[str, tuple[object, ...]]] = {
    "kb-postgres-backup-once": (
        "postgresql-control-18.6",
        ("postgres_backup_reader_credentials",),
        999,
        999,
        7200,
        "1",
        "2GiB",
        None,
    ),
    "kb-qdrant-snapshot-once": (
        None,
        ("qdrant_snapshot_jwt",),
        QDRANT_SNAPSHOT_TASK_UID_V1,
        QDRANT_SNAPSHOT_TASK_GID_V1,
        7200,
        "1",
        "2GiB",
        None,
    ),
    "kb-backup-once": (
        "restic-backup-0.19.1",
        ("backup_restic_repository_password", "backup_sftp_private_key", "sftp_known_hosts"),
        10024,
        10024,
        14400,
        None,
        None,
        "#/fixed_policies/recovery/restic_task_resource_profiles/bulk",
    ),
    "kb-restic-restore-once": (
        "restic-backup-0.19.1",
        (
            "restore_access_change_restic_repository_password",
            "restore_backup_restic_repository_password",
            "restore_sftp_private_key",
            "sftp_known_hosts",
        ),
        10025,
        10025,
        14400,
        None,
        None,
        "#/fixed_policies/recovery/restic_task_resource_profiles/bulk",
    ),
    "kb-postgres-restore-verify-once": (
        "postgresql-control-18.6",
        ("postgres_restore_probe_credentials", "postgres_restore_server_bootstrap_password"),
        999,
        999,
        3600,
        "1",
        "4GiB",
        None,
    ),
    "kb-qdrant-restore-verify-once": (
        "qdrant-retrieval-1.20.0",
        ("qdrant_restore_probe_read_only_api_key", "qdrant_restore_server_management_api_key"),
        1000,
        1000,
        3600,
        "3",
        "12GiB",
        None,
    ),
    "kb-recovery-verify-once": (
        None,
        ("postgres_restore_probe_credentials", "qdrant_restore_probe_read_only_api_key"),
        10032,
        KNOWLEDGE_SERVICE_GID_V1,
        3600,
        "2",
        "4GiB",
        None,
    ),
}


def _fixed_root(fixed_policies: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """构造只用于解析候选锁内部固定策略指针的根对象。"""

    return {"fixed_policies": fixed_policies}


def _require_absolute_mounts(value: Any, *, label: str) -> tuple[str, ...]:
    """读取无父目录跳转的绝对 POSIX 挂载路径。"""

    paths = require_unique_strings(value, label=label, allow_empty=True)
    for path in paths:
        parsed = PurePosixPath(path)
        if not parsed.is_absolute() or ".." in parsed.parts:
            raise KnowledgeContractError(f"{label} 只能包含无父目录跳转的绝对 POSIX 路径")
    return paths


def _validate_runtime(
    fixed_policies: Mapping[str, Any],
    task_code: str,
    profile: Mapping[str, Any],
) -> None:
    """校验一次性任务硬化，并验证共享资源配置引用真实存在。"""

    runtime = require_mapping(profile.get("runtime"), label=f"{task_code}/runtime")
    required_flags = {
        "init": True,
        "read_only_rootfs": True,
        "no_new_privileges": True,
        "privileged": False,
        "host_port": False,
        "docker_socket": False,
    }
    if (
        any(runtime.get(field) is not expected for field, expected in required_flags.items())
        or runtime.get("restart_policy") != "no"
        or runtime.get("cap_drop") != ["ALL"]
    ):
        raise KnowledgeContractError(f"{task_code} 必须保持一次性容器最小权限硬化")
    require_positive_integer(runtime.get("maximum_runtime_seconds"), label=f"{task_code}/maximum_runtime_seconds")

    resource_ref = runtime.get("resource_profile_ref")
    if resource_ref is not None:
        pointer = require_nonempty_string(resource_ref, label=f"{task_code}/resource_profile_ref")
        require_mapping(
            resolve_json_pointer(_fixed_root(fixed_policies), pointer, label=f"{task_code}/resource_profile_ref"),
            label=f"{task_code}/resource_profile",
        )
    else:
        require_nonempty_string(runtime.get("cpu_limit"), label=f"{task_code}/cpu_limit")
        require_nonempty_string(runtime.get("memory_limit"), label=f"{task_code}/memory_limit")
        require_positive_integer(runtime.get("pids_limit"), label=f"{task_code}/pids_limit")
    tmpfs_mounts = require_sequence(runtime.get("tmpfs_mounts", []), label=f"{task_code}/tmpfs_mounts")
    for index, raw_mount in enumerate(tmpfs_mounts):
        mount = require_mapping(raw_mount, label=f"{task_code}/tmpfs_mounts/{index}")
        path = require_nonempty_string(mount.get("path"), label=f"{task_code}/tmpfs_mounts/{index}/path")
        if not PurePosixPath(path).is_absolute() or require_positive_integer(
            mount.get("size_mib"),
            label=f"{task_code}/tmpfs_mounts/{index}/size_mib",
        ) < 1 or mount.get("mount_options") != ["nodev", "noexec", "nosuid"]:
            raise KnowledgeContractError(f"{task_code} 的 tmpfs 必须使用固定绝对路径和最小权限挂载")

    expected = _TASK_RUNTIME_IDENTITIES[task_code]
    observed = (
        profile.get("component_id"),
        require_unique_strings(profile.get("file_secret_ids"), label=f"{task_code}/file_secret_ids", allow_empty=True),
        runtime.get("uid"),
        runtime.get("gid"),
        runtime.get("maximum_runtime_seconds"),
        runtime.get("cpu_limit"),
        runtime.get("memory_limit"),
        runtime.get("resource_profile_ref"),
    )
    if observed != expected:
        raise KnowledgeContractError(f"{task_code} 的镜像、身份、Secret 或资源基线与固定合同不一致")


def _validate_restic_resource_profiles(recovery: Mapping[str, Any]) -> None:
    """校验 Restic 元数据与批量任务的宿主余量、环境和临时目录边界。"""

    profiles = require_mapping(
        recovery.get("restic_task_resource_profiles"),
        label="recovery/restic_task_resource_profiles",
    )
    expected_limits = {
        "metadata": ("2", "4GiB", 128, 1024, 12),
        "bulk": ("4", "32GiB", 256, 16384, 40),
    }
    expected_environment = {
        "HOME": "/tmp/home",
        "XDG_CACHE_HOME": "/tmp/cache",
        "RESTIC_CACHE_DIR": "/tmp/restic-cache",
        "TMPDIR": "/tmp",
    }
    expected_setup = {
        "paths": ["/tmp/home", "/tmp/cache", "/tmp/restic-cache"],
        "created_by": "container_entrypoint_before_restic",
        "directory_owner_code": "task_uid:task_gid",
        "mode": "0700",
        "cleanup": "tmpfs_destroy_on_exit",
    }
    if set(profiles) != set(expected_limits):
        raise KnowledgeContractError("Restic 资源配置必须保持 metadata 与 bulk 固定闭集")
    for profile_id, expected in expected_limits.items():
        profile = require_mapping(profiles.get(profile_id), label=f"restic_task_resource_profiles/{profile_id}")
        tmpfs = require_sequence(profile.get("tmpfs_mounts"), label=f"{profile_id}/tmpfs_mounts")
        if len(tmpfs) != 1:
            raise KnowledgeContractError(f"{profile_id} 必须只使用一个受限 tmpfs")
        mount = require_mapping(tmpfs[0], label=f"{profile_id}/tmpfs_mounts/0")
        observed = (
            profile.get("cpu_limit"),
            profile.get("memory_limit"),
            profile.get("pids_limit"),
            mount.get("size_mib"),
            profile.get("minimum_host_free_memory_gib"),
        )
        if (
            observed != expected
            or mount.get("path") != "/tmp"
            or mount.get("mount_options") != ["nodev", "noexec", "nosuid"]
            or profile.get("environment") != expected_environment
            or profile.get("ephemeral_directory_setup") != expected_setup
        ):
            raise KnowledgeContractError(f"{profile_id} 的 Restic 资源、环境或临时目录基线不一致")


def _validate_task_result_reference(
    fixed_policies: Mapping[str, Any],
    task_code: str,
    profile: Mapping[str, Any],
) -> None:
    """让一次性任务只引用当前 task_result 注册表中的同名任务结果 profile。"""

    profile_id = require_nonempty_string(
        profile.get("task_result_profile_id"),
        label=f"{task_code}/task_result_profile_id",
    )
    task_result = require_mapping(fixed_policies.get("task_result"), label="fixed_policies/task_result")
    result_profiles = require_mapping(task_result.get("profiles"), label="task_result/profiles")
    result_profile = require_mapping(result_profiles.get(profile_id), label=f"task_result/profiles/{profile_id}")
    if result_profile.get("task_code") != task_code:
        raise KnowledgeContractError(f"{task_code} 的 task_result profile 与任务身份不一致")
    if "task_receipt_profile_id" in profile:
        raise KnowledgeContractError(f"{task_code} 包含未定义字段 task_receipt_profile_id")


def _validate_network_projection(
    fixed_policies: Mapping[str, Any],
    task_code: str,
    profile: Mapping[str, Any],
) -> None:
    """校验任务地址和允许流量直接投影到部署网络，不复制网络成员表。"""

    deployment = require_mapping(fixed_policies.get("deployment"), label="fixed_policies/deployment")
    networks = require_mapping(deployment.get("networks"), label="deployment/networks")
    addresses = require_unique_strings(profile.get("network_addresses"), label=f"{task_code}/network_addresses")
    selected_networks: list[Mapping[str, Any]] = []
    for address in addresses:
        if ":" not in address:
            raise KnowledgeContractError(f"{task_code} 的网络地址缺少 network:ip 结构")
        network_id, ip = address.split(":", 1)
        network = require_mapping(networks.get(network_id), label=f"deployment/networks/{network_id}")
        members = require_mapping(network.get("members"), label=f"deployment/networks/{network_id}/members")
        if members.get(task_code) != ip:
            raise KnowledgeContractError(f"{task_code} 的任务地址与 deployment 网络成员不一致")
        selected_networks.append(network)

    allowed_flows = require_unique_strings(
        profile.get("allowed_flow_codes"),
        label=f"{task_code}/allowed_flow_codes",
        allow_empty=True,
    )
    for flow in allowed_flows:
        if not any(
            flow in require_unique_strings(
                network.get("allowed_flow_codes"),
                label=f"{task_code}/network/allowed_flow_codes",
                allow_empty=True,
            )
            for network in selected_networks
        ):
            raise KnowledgeContractError(f"{task_code} 的允许流量没有对应 deployment 网络规则: {flow}")


def _validate_backup_mounts(task_code: str, profile: Mapping[str, Any]) -> None:
    """核对备份任务的暂存写入范围及 Restic 仓库权限与只读数据源。"""

    read_only = set(_require_absolute_mounts(profile.get("read_only_mounts"), label=f"{task_code}/read_only_mounts"))
    read_write = set(
        _require_absolute_mounts(profile.get("read_write_mounts"), label=f"{task_code}/read_write_mounts")
    )
    if task_code == "kb-backup-once":
        if (
            profile.get("repository_access_code")
            != "maintenance_full_repository_mutate_task_action_write_snapshot_only"
        ):
            raise KnowledgeContractError("Restic 备份必须使用备份维护账户，任务动作仅写入快照")
        required_sources = {
            str(KNOWLEDGE_CANDIDATE_LOCK_PATH),
            str(KNOWLEDGE_CANONICAL_ROOT_PATH),
            str(KNOWLEDGE_CAS_ROOT_PATH),
            str(KNOWLEDGE_MODEL_ROOT_PATH),
            "/srv/lyraflock-kb/signatures",
            _BACKUP_ROOT,
        }
        if not required_sources.issubset(read_only) or read_write:
            raise KnowledgeContractError("Restic 备份只能只读消费当前候选锁、内容、模型、特征库和已定稿暂存树")
        if profile.get("database_or_qdrant_access_forbidden") is not True:
            raise KnowledgeContractError("Restic 备份不得直接访问 PostgreSQL 或 Qdrant")
        return
    if not read_write or any(not path.startswith(_BACKUP_ROOT + "/") for path in read_write):
        raise KnowledgeContractError(f"{task_code} 只能写入当前 backup_set_ref 的备份暂存子树")


def _validate_restore_mounts(task_code: str, profile: Mapping[str, Any]) -> None:
    """核对恢复任务的隔离操作根及 Restic 下载的只读仓库权限。"""

    read_only = _require_absolute_mounts(profile.get("read_only_mounts"), label=f"{task_code}/read_only_mounts")
    read_write = _require_absolute_mounts(profile.get("read_write_mounts"), label=f"{task_code}/read_write_mounts")
    paths = read_only + read_write
    if not paths or any(path != _RESTORE_ROOT and not path.startswith(_RESTORE_ROOT + "/") for path in paths):
        raise KnowledgeContractError(f"{task_code} 的恢复挂载必须全部位于当前 restore_operation_ref 隔离根")
    expected_read_only = {
        "kb-restic-restore-once": (),
        "kb-postgres-restore-verify-once": (f"{_RESTORE_ROOT}/download/postgres",),
        "kb-qdrant-restore-verify-once": (f"{_RESTORE_ROOT}/download/qdrant",),
        "kb-recovery-verify-once": (
            f"{_RESTORE_ROOT}/download",
            f"{_RESTORE_ROOT}/postgres-work",
            f"{_RESTORE_ROOT}/qdrant-work",
        ),
    }
    if read_only != expected_read_only[task_code]:
        raise KnowledgeContractError(f"{task_code} 的恢复只读输入必须完整且保持固定顺序")
    if task_code == "kb-restic-restore-once":
        if profile.get("repository_access_code") != "read_only_backup_and_access_change_snapshots":
            raise KnowledgeContractError("Restic 恢复下载只能读取备份和访问变化快照")
        if profile.get("database_or_qdrant_access_forbidden") is not True:
            raise KnowledgeContractError("Restic 恢复下载不得直接访问 PostgreSQL 或 Qdrant")


def _validate_profile_group(
    fixed_policies: Mapping[str, Any],
    group_name: str,
    profiles: Mapping[str, Any],
    *,
    expected_tasks: frozenset[str],
) -> None:
    """校验一个流水线内的任务身份、结果、运行、网络和挂载关系。"""

    if set(profiles) != set(expected_tasks):
        raise KnowledgeContractError(f"{group_name} 的一次性任务集合不完整")
    for task_code, raw_profile in profiles.items():
        profile = require_mapping(raw_profile, label=f"{group_name}/task_profiles/{task_code}")
        _validate_runtime(fixed_policies, task_code, profile)
        _validate_task_result_reference(fixed_policies, task_code, profile)
        _validate_network_projection(fixed_policies, task_code, profile)
        if group_name == "backup_pipeline":
            _validate_backup_mounts(task_code, profile)
        else:
            _validate_restore_mounts(task_code, profile)


def _validate_pipeline_profiles(
    fixed_policies: Mapping[str, Any],
    recovery: Mapping[str, Any],
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """校验当前备份/恢复流水线拓扑和一次性任务关系，不复制完整批准配置。"""

    backup = require_mapping(recovery.get("backup_pipeline"), label="recovery/backup_pipeline")
    if require_unique_strings(backup.get("sequence_codes"), label="backup_pipeline/sequence_codes") != _BACKUP_SEQUENCE:
        raise KnowledgeContractError("备份清单、数据库、Qdrant、定稿、传输和异机核验顺序不一致")
    if backup.get("staging_root") != _BACKUP_ROOT:
        raise KnowledgeContractError("备份暂存根必须按 backup_set_ref 隔离")
    require_nonempty_string(backup.get("staging_finalization_code"), label="backup_pipeline/staging_finalization_code")
    require_nonempty_string(
        backup.get("space_inventory_finalize_code"),
        label="backup_pipeline/space_inventory_finalize_code",
    )
    inventory_ref = require_nonempty_string(
        backup.get("inventory_contract_ref"),
        label="backup_pipeline/inventory_contract_ref",
    )
    require_mapping(
        resolve_json_pointer(
            _fixed_root(fixed_policies),
            inventory_ref,
            label="backup_pipeline/inventory_contract_ref",
        ),
        label="backup_pipeline/inventory_contract",
    )
    consistency = require_mapping(backup.get("capture_consistency"), label="backup_pipeline/capture_consistency")
    if (
        consistency.get("import_build_activation_and_access_change_freeze_required") is not True
        or consistency.get("pin_must_not_delay_deletion_due_at") is not True
    ):
        raise KnowledgeContractError("备份必须冻结导入构建和访问变化，且内容 pin 不得延迟删除")
    require_positive_integer(
        consistency.get("maximum_mutation_freeze_seconds"),
        label="backup_pipeline/maximum_mutation_freeze_seconds",
    )
    require_nonempty_string(
        consistency.get("release_mutation_freeze_after_code"),
        label="backup_pipeline/release_mutation_freeze_after_code",
    )
    backup_profiles = require_mapping(backup.get("task_profiles"), label="backup_pipeline/task_profiles")
    _validate_profile_group(
        fixed_policies,
        "backup_pipeline",
        backup_profiles,
        expected_tasks=_BACKUP_TASKS,
    )

    restore = require_mapping(recovery.get("restore_pipeline"), label="recovery/restore_pipeline")
    if require_unique_strings(
        restore.get("sequence_codes"), label="restore_pipeline/sequence_codes"
    ) != _RESTORE_SEQUENCE:
        raise KnowledgeContractError("恢复下载、PostgreSQL/Qdrant 隔离核验和最终恢复核验顺序不一致")
    if restore.get("staging_root") != _RESTORE_ROOT:
        raise KnowledgeContractError("恢复暂存根必须按 restore_operation_ref 隔离")
    if (
        restore.get("single_space_restore_forbidden") is not True
        or restore.get("access_state_recovery_required") is not True
        or restore.get("missing_required_data_mode") != "verification_only"
    ):
        raise KnowledgeContractError("恢复必须面向整个实例，重放访问状态；资料缺失时只能离线验证")
    require_nonempty_string(
        restore.get("access_change_source_code"),
        label="restore_pipeline/access_change_source_code",
    )
    restore_profiles = require_mapping(restore.get("task_profiles"), label="restore_pipeline/task_profiles")
    _validate_profile_group(
        fixed_policies,
        "restore_pipeline",
        restore_profiles,
        expected_tasks=_RESTORE_TASKS,
    )
    return backup_profiles, restore_profiles


def _validate_deployment_projection(
    fixed_policies: Mapping[str, Any],
    backup_profiles: Mapping[str, Any],
    restore_profiles: Mapping[str, Any],
) -> None:
    """验证部署服务只保存任务真源指针，并保持一次性生命周期。"""

    deployment = require_mapping(fixed_policies.get("deployment"), label="fixed_policies/deployment")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    for pipeline_id, profiles in (("backup_pipeline", backup_profiles), ("restore_pipeline", restore_profiles)):
        for task_code in profiles:
            pointer = f"#/fixed_policies/recovery/{pipeline_id}/task_profiles/{task_code}"
            if require_mapping(services.get(task_code), label=f"deployment/services/{task_code}") != {
                "task_profile_ref": pointer
            }:
                raise KnowledgeContractError(f"部署服务 {task_code} 必须只引用唯一恢复策略任务配置")

    task_codes = set(backup_profiles) | set(restore_profiles)
    scoped = set(
        require_unique_strings(
            deployment.get("operation_scoped_service_codes"),
            label="deployment/operation_scoped_service_codes",
        )
    )
    if not task_codes.issubset(scoped):
        raise KnowledgeContractError("备份与恢复任务必须全部属于操作范围一次性服务")
    long_lived = set(
        require_unique_strings(
            deployment.get("long_lived_service_codes"),
            label="deployment/long_lived_service_codes",
        )
    )
    if task_codes & long_lived:
        raise KnowledgeContractError("备份与恢复任务不得成为常驻服务")
    approved_networks = set(
        require_unique_strings(deployment.get("approved_network_ids"), label="deployment/approved_network_ids")
    )
    if "knowledge_restore" not in approved_networks:
        raise KnowledgeContractError("knowledge_restore 必须属于批准的知识网络")


def validate_backup_restore_contracts(fixed_policies: Mapping[str, Any]) -> None:
    """检查备份与隔离恢复的当前任务关系和部署投影。

    参数:
        fixed_policies（Mapping[str, Any]）表示候选锁中的固定策略对象。
    """

    recovery = require_mapping(fixed_policies.get("recovery"), label="fixed_policies/recovery")
    _validate_restic_resource_profiles(recovery)
    global_backup = require_mapping(recovery.get("global_backup"), label="recovery/global_backup")
    if (
        global_backup.get("scope_code") != "entire_knowledge_base_instance"
        or global_backup.get("single_space_backup_forbidden") is not True
        or global_backup.get("single_space_restore_forbidden") is not True
    ):
        raise KnowledgeContractError("备份与恢复必须以完整知识库实例为唯一范围")

    validate_access_change_record(recovery)
    validate_global_backup_inventory(fixed_policies, recovery)
    backup_profiles, restore_profiles = _validate_pipeline_profiles(fixed_policies, recovery)
    _validate_deployment_projection(fixed_policies, backup_profiles, restore_profiles)
    validate_backup_schedule_contracts(fixed_policies)
