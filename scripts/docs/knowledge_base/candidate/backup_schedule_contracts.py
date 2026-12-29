"""校验备份调度命令到既有一次性任务的确定路由。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    iter_nodes,
    require_mapping,
    require_nonempty_string,
    require_sequence,
    require_unique_strings,
    resolve_json_pointer,
)

_ROOT_PREFIX: Final = "#/fixed_policies/recovery"
_RETENTION_SECRET_IDS: Final = frozenset(
    {"backup_restic_repository_password", "backup_sftp_private_key", "sftp_known_hosts"}
)
_ROUTE_TASK_REFS: Final[Mapping[str, tuple[str, ...]]] = {
    "access_change_publish_due": (
        f"{_ROOT_PREFIX}/access_change_publish/task_profile",
    ),
    "backup_due": (
        f"{_ROOT_PREFIX}/backup_pipeline/task_profiles/kb-postgres-backup-once",
        f"{_ROOT_PREFIX}/backup_pipeline/task_profiles/kb-qdrant-snapshot-once",
        f"{_ROOT_PREFIX}/backup_pipeline/task_profiles/kb-backup-once",
    ),
    "backup_retention_due": (
        f"{_ROOT_PREFIX}/repository_maintenance_task_profiles/kb-backup-retention-once",
    ),
    "backup_verify_due": (
        f"{_ROOT_PREFIX}/restore_pipeline/task_profiles/kb-restic-restore-once",
        f"{_ROOT_PREFIX}/restore_pipeline/task_profiles/kb-postgres-restore-verify-once",
        f"{_ROOT_PREFIX}/restore_pipeline/task_profiles/kb-qdrant-restore-verify-once",
        f"{_ROOT_PREFIX}/restore_pipeline/task_profiles/kb-recovery-verify-once",
    ),
}


def _fixed_root(fixed_policies: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """构造仅用于解析候选锁固定策略指针的根对象。"""

    return {"fixed_policies": fixed_policies}


def _validate_routes(
    fixed_policies: Mapping[str, Any],
    recovery: Mapping[str, Any],
) -> tuple[tuple[str, Mapping[str, Any]], ...]:
    """验证四类仓库调度事实命中唯一有序任务链。"""

    routes = require_mapping(
        recovery.get("scheduled_repository_operations"),
        label="recovery/scheduled_repository_operations",
    )
    if set(routes) != set(_ROUTE_TASK_REFS):
        raise KnowledgeContractError("备份创建、完整验证、到期删除和访问变化发布必须各有唯一调度路由")

    root = _fixed_root(fixed_policies)
    profiles: list[tuple[str, Mapping[str, Any]]] = []
    commands: set[str] = set()
    actions: set[str] = set()
    for route_code, expected_refs in _ROUTE_TASK_REFS.items():
        route = require_mapping(routes.get(route_code), label=f"scheduled_repository_operations/{route_code}")
        command = require_nonempty_string(route.get("trigger_command"), label=f"{route_code}/trigger_command")
        action = require_nonempty_string(route.get("action_code"), label=f"{route_code}/action_code")
        require_nonempty_string(route.get("execution_code"), label=f"{route_code}/execution_code")
        if command in commands or action in actions:
            raise KnowledgeContractError("备份调度命令和动作码必须逐路由唯一")
        commands.add(command)
        actions.add(action)

        refs = require_unique_strings(route.get("task_profile_refs"), label=f"{route_code}/task_profile_refs")
        if refs != expected_refs:
            raise KnowledgeContractError(f"{route_code} 的一次性任务顺序与当前恢复流水线不一致")
        for ref in refs:
            profile = require_mapping(
                resolve_json_pointer(root, ref, label=f"{route_code}/task_profile_refs"),
                label=ref,
            )
            require_unique_strings(profile.get("file_secret_ids"), label=f"{ref}/file_secret_ids")
            require_mapping(profile.get("runtime"), label=f"{ref}/runtime")
            if ref.endswith("/task_profile"):
                task_code = require_nonempty_string(profile.get("task_code"), label=f"{ref}/task_code")
            else:
                task_code = ref.rsplit("/", 1)[-1]
            profiles.append((task_code, profile))

        if route_code == "access_change_publish_due":
            require_nonempty_string(route.get("trigger_code"), label=f"{route_code}/trigger_code")
        elif "trigger_code" in route:
            raise KnowledgeContractError(f"{route_code} 不得保存无实际调度语义的 trigger_code")

        if route_code == "backup_verify_due":
            forbidden = set(
                require_unique_strings(
                    route.get("source_recapture_task_codes_forbidden"),
                    label="backup_verify_due/source_recapture_task_codes_forbidden",
                )
            )
            if forbidden != {"kb-postgres-backup-once", "kb-qdrant-snapshot-once"}:
                raise KnowledgeContractError("完整恢复验证不得重新采集当前 PostgreSQL 或 Qdrant 数据")
        elif "source_recapture_task_codes_forbidden" in route:
            raise KnowledgeContractError(f"{route_code} 不得保存恢复验证专用的重采集禁用表")
    return tuple(profiles)


def _validate_retention_profile(
    fixed_policies: Mapping[str, Any],
    recovery: Mapping[str, Any],
) -> None:
    """验证到期删除只操作异机仓库并引用当前 task_result。"""

    profiles = require_mapping(
        recovery.get("repository_maintenance_task_profiles"),
        label="recovery/repository_maintenance_task_profiles",
    )
    if set(profiles) != {"kb-backup-retention-once"}:
        raise KnowledgeContractError("异机仓库维护只能登记 kb-backup-retention-once")
    profile = require_mapping(profiles["kb-backup-retention-once"], label="kb-backup-retention-once")
    if (
        profile.get("component_id") != "restic-backup-0.19.1"
        or profile.get("action_code") != "inventory_forget_expired_prune_and_reinventory"
        or profile.get("database_or_qdrant_access_forbidden") is not True
        or profile.get("read_only_mounts") != []
        or profile.get("read_write_mounts") != []
    ):
        raise KnowledgeContractError("异机备份到期删除只能通过 Restic 仓库维护任务执行")
    if profile.get("repository_access_code") != "maintenance_full_read_write_delete_lock_for_forget_and_prune":
        raise KnowledgeContractError("备份保留任务必须具备仓库读写、删除与 forget/prune 锁权限")
    require_nonempty_string(profile.get("expiry_selection_code"), label="retention/expiry_selection_code")
    if frozenset(require_unique_strings(profile.get("file_secret_ids"), label="retention/file_secret_ids")) != (
        _RETENTION_SECRET_IDS
    ):
        raise KnowledgeContractError("异机备份到期删除的仓库文件身份不一致")

    if "task_receipt_profile_id" in profile:
        raise KnowledgeContractError("备份到期删除包含未定义字段 task_receipt_profile_id")
    result_profile_id = require_nonempty_string(
        profile.get("task_result_profile_id"),
        label="retention/task_result_profile_id",
    )
    task_result = require_mapping(fixed_policies.get("task_result"), label="fixed_policies/task_result")
    result_profiles = require_mapping(task_result.get("profiles"), label="task_result/profiles")
    result_profile = require_mapping(
        result_profiles.get(result_profile_id),
        label=f"task_result/profiles/{result_profile_id}",
    )
    if result_profile.get("task_code") != "kb-backup-retention-once":
        raise KnowledgeContractError("备份到期删除的 task_result profile 与任务身份不一致")

    runtime = require_mapping(profile.get("runtime"), label="retention/runtime")
    if (runtime.get("uid"), runtime.get("gid")) != (10024, 10024):
        raise KnowledgeContractError("备份到期任务必须与备份任务共用 10024:10024 数值身份")
    if runtime.get("resource_profile_ref") != f"{_ROOT_PREFIX}/restic_task_resource_profiles/metadata":
        raise KnowledgeContractError("异机备份到期删除必须消费 metadata 资源配置")
    if any(
        runtime.get(field) is not expected
        for field, expected in {
            "init": True,
            "read_only_rootfs": True,
            "no_new_privileges": True,
            "privileged": False,
            "host_port": False,
            "docker_socket": False,
        }.items()
    ) or runtime.get("restart_policy") != "no" or runtime.get("cap_drop") != ["ALL"]:
        raise KnowledgeContractError("异机备份到期删除任务必须保持一次性容器最小权限硬化")

    root = _fixed_root(fixed_policies)
    retention_days_ref = require_nonempty_string(
        profile.get("retention_days_ref"),
        label="retention/retention_days_ref",
    )
    retention_days = resolve_json_pointer(root, retention_days_ref, label="retention_days_ref")
    if retention_days != require_mapping(recovery.get("offhost"), label="recovery/offhost").get("retention_days"):
        raise KnowledgeContractError("异机备份到期删除必须直接使用 recovery.offhost.retention_days")


def _validate_resource_consumers(recovery: Mapping[str, Any]) -> None:
    """要求 Restic 资源配置都被真实任务引用且不存在悬空引用。"""

    resources = require_mapping(recovery.get("restic_task_resource_profiles"), label="restic_task_resource_profiles")
    if set(resources) != {"metadata", "bulk"}:
        raise KnowledgeContractError("Restic 资源配置只允许 metadata 与 bulk 两类实际负载")
    declared = {f"{_ROOT_PREFIX}/restic_task_resource_profiles/{profile_id}" for profile_id in resources}
    consumed = {
        value
        for _, value in iter_nodes(recovery)
        if isinstance(value, str) and value.startswith(f"{_ROOT_PREFIX}/restic_task_resource_profiles/")
    }
    if consumed != declared:
        raise KnowledgeContractError(
            f"Restic 资源配置消费不一致：未消费 {sorted(declared - consumed)}；未登记 {sorted(consumed - declared)}"
        )


def _validate_restic_secret_separation(recovery: Mapping[str, Any]) -> None:
    """要求访问变化、备份维护与恢复三种真实仓库身份不混用。"""

    expected = {
        "access_change": {
            "access_change_restic_repository_password",
            "access_change_sftp_private_key",
            "sftp_known_hosts",
        },
        "backup": {"backup_restic_repository_password", "backup_sftp_private_key", "sftp_known_hosts"},
        "restore": {
            "restore_access_change_restic_repository_password",
            "restore_backup_restic_repository_password",
            "restore_sftp_private_key",
            "sftp_known_hosts",
        },
        "retention": set(_RETENTION_SECRET_IDS),
    }
    profiles = {
        "access_change": require_mapping(
            require_mapping(recovery.get("access_change_publish"), label="access_change_publish").get("task_profile"),
            label="access_change_publish/task_profile",
        ),
        "backup": require_mapping(
            require_mapping(recovery.get("backup_pipeline"), label="backup_pipeline")
            .get("task_profiles", {})
            .get("kb-backup-once"),
            label="backup_pipeline/kb-backup-once",
        ),
        "restore": require_mapping(
            require_mapping(recovery.get("restore_pipeline"), label="restore_pipeline")
            .get("task_profiles", {})
            .get("kb-restic-restore-once"),
            label="restore_pipeline/kb-restic-restore-once",
        ),
        "retention": require_mapping(
            require_mapping(recovery.get("repository_maintenance_task_profiles"), label="maintenance").get(
                "kb-backup-retention-once"
            ),
            label="maintenance/kb-backup-retention-once",
        ),
    }
    for purpose, profile in profiles.items():
        actual = set(require_unique_strings(profile.get("file_secret_ids"), label=f"{purpose}/file_secret_ids"))
        if actual != expected[purpose]:
            raise KnowledgeContractError(f"{purpose} 的 SFTP 与 Restic 文件身份不一致")

    private_sets = [
        expected[purpose] - {"sftp_known_hosts"}
        for purpose in ("access_change", "backup", "restore")
    ]
    if any(left & right for index, left in enumerate(private_sets) for right in private_sets[index + 1 :]):
        raise KnowledgeContractError("访问变化、备份维护和恢复三种仓库身份不得复用私钥或密码文件")


def _validate_deployment_projection(
    fixed_policies: Mapping[str, Any],
    routed_profiles: tuple[tuple[str, Mapping[str, Any]], ...],
) -> None:
    """验证 kbctl 路由、维护服务和备份网络直接投影当前任务配置。"""

    deployment = require_mapping(fixed_policies.get("deployment"), label="fixed_policies/deployment")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    kbctl = require_mapping(services.get("kbctl"), label="deployment/services/kbctl")
    mount_profiles = require_mapping(kbctl.get("mount_profiles"), label="deployment/services/kbctl/mount_profiles")
    backup_control = require_mapping(mount_profiles.get("internal_backup_control"), label="internal_backup_control")
    if backup_control.get("route_registry_ref") != f"{_ROOT_PREFIX}/scheduled_repository_operations":
        raise KnowledgeContractError("internal_backup_control 必须只引用唯一备份调度路由注册表")
    if "exact_commands" in backup_control or "launched_task_codes" in backup_control:
        raise KnowledgeContractError("internal_backup_control 不得保存可由路由注册表推导的命令或任务并集")

    retention_pointer = f"{_ROOT_PREFIX}/repository_maintenance_task_profiles/kb-backup-retention-once"
    if require_mapping(services.get("kb-backup-retention-once"), label="kb-backup-retention-once service") != {
        "task_profile_ref": retention_pointer
    }:
        raise KnowledgeContractError("备份到期删除部署服务必须直接引用唯一任务配置")

    expected_members: dict[str, str] = {}
    expected_flows: list[str] = []
    for task_code, profile in routed_profiles:
        for address in require_unique_strings(profile.get("network_addresses"), label=f"{task_code}/network_addresses"):
            if not address.startswith("knowledge_backup:"):
                continue
            expected_members[task_code] = address.split(":", 1)[1]
            expected_flows.extend(
                require_unique_strings(
                    profile.get("allowed_flow_codes"),
                    label=f"{task_code}/allowed_flow_codes",
                    allow_empty=True,
                )
            )
    networks = require_mapping(deployment.get("networks"), label="deployment/networks")
    network = require_mapping(networks.get("knowledge_backup"), label="knowledge_backup")
    if (
        network.get("internal") is not False
        or require_mapping(network.get("members"), label="knowledge_backup/members") != expected_members
        or set(require_sequence(network.get("allowed_flow_codes"), label="knowledge_backup/allowed_flow_codes"))
        != set(expected_flows)
    ):
        raise KnowledgeContractError("备份网络成员和出站流必须由当前一次性任务完整投影")

    scoped = set(
        require_unique_strings(
            deployment.get("operation_scoped_service_codes"),
            label="deployment/operation_scoped_service_codes",
        )
    )
    if "kb-backup-retention-once" not in scoped:
        raise KnowledgeContractError("备份到期删除任务必须属于操作范围一次性服务")


def validate_backup_schedule_contracts(fixed_policies: Mapping[str, Any]) -> None:
    """执行调度路由、Restic 资源使用关系与部署投影检查。

    参数:
        fixed_policies（Mapping[str, Any]）表示候选锁中已经解析的固定策略对象。
    """

    recovery = require_mapping(fixed_policies.get("recovery"), label="fixed_policies/recovery")
    routed_profiles = _validate_routes(fixed_policies, recovery)
    _validate_retention_profile(fixed_policies, recovery)
    _validate_resource_consumers(recovery)
    _validate_restic_secret_separation(recovery)
    _validate_deployment_projection(fixed_policies, routed_profiles)
