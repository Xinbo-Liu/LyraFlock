"""校验异机仓库身份、权限码与冷启动 Secret 的唯一关系。"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final

from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    require_mapping,
    require_sequence,
)

_ACCESS_CHANGE_ACCESS_CODE: Final = "access_change_repository_read_write_and_readback"
_SFTP_PRIVATE_KEY_ACCOUNTS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "access_change_sftp_private_key": "kb_access_change_repository_writer",
        "backup_sftp_private_key": "kb_backup_maintenance_full_repository_mutate",
        "restore_sftp_private_key": "kb_restore_read_only",
    }
)
_COLD_START_SECRET_IDS: Final[tuple[str, ...]] = (
    "restore_access_change_restic_repository_password",
    "restore_backup_restic_repository_password",
    "restore_sftp_private_key",
    "sftp_known_hosts",
)


def _ordered_strings(value: Any, *, label: str) -> tuple[str, ...]:
    """读取保持顺序的非空无重复字符串数组。"""

    items = require_sequence(value, label=label)
    if not items or any(not isinstance(item, str) or not item for item in items):
        raise KnowledgeContractError(f"{label} 必须是非空字符串数组")
    if len(items) != len(set(items)):
        raise KnowledgeContractError(f"{label} 不得包含重复值")
    return tuple(items)


def _secret_entries(fixed_policies: Mapping[str, Any]) -> Mapping[str, Any]:
    """读取唯一文件 Secret 注册表。"""

    registry = require_mapping(fixed_policies.get("secret_files"), label="fixed_policies/secret_files")
    return require_mapping(registry.get("entries"), label="secret_files/entries")


def _validate_repository_permissions(fixed_policies: Mapping[str, Any], entries: Mapping[str, Any]) -> None:
    """核对访问变化的可回读权限，以及备份维护和恢复密码各自的仓库权限。"""

    recovery = require_mapping(fixed_policies.get("recovery"), label="fixed_policies/recovery")
    publish = require_mapping(recovery.get("access_change_publish"), label="recovery/access_change_publish")
    task = require_mapping(publish.get("task_profile"), label="access_change_publish/task_profile")
    password = require_mapping(
        entries.get("access_change_restic_repository_password"),
        label="secret_files/entries/access_change_restic_repository_password",
    )
    binding = require_mapping(password.get("binding"), label="access change repository password binding")
    if task.get("repository_access_code") != _ACCESS_CHANGE_ACCESS_CODE or binding != {
        "kind": "restic_repository",
        "access_code": _ACCESS_CHANGE_ACCESS_CODE,
    }:
        raise KnowledgeContractError("访问变化任务与仓库密码必须共用唯一读写并回读权限码")
    for secret_id, access_code in (
        ("backup_restic_repository_password", "backup_write_and_retention_maintenance"),
        ("restore_access_change_restic_repository_password", "read_only_access_change"),
        ("restore_backup_restic_repository_password", "read_only_backup"),
    ):
        entry = require_mapping(entries.get(secret_id), label=f"secret_files/entries/{secret_id}")
        if entry.get("binding") != {"kind": "restic_repository", "access_code": access_code}:
            raise KnowledgeContractError(f"{secret_id} 必须精确绑定其备份维护或只读恢复仓库权限")


def _validate_sftp_accounts(entries: Mapping[str, Any]) -> None:
    """要求三把 SFTP 私钥逐一绑定三个不同的远端账号。"""

    actual: dict[str, str] = {}
    for secret_id, raw_entry in entries.items():
        entry = require_mapping(raw_entry, label=f"secret_files/entries/{secret_id}")
        binding = require_mapping(entry.get("binding"), label=f"{secret_id}/binding")
        if binding.get("kind") != "sftp_identity":
            continue
        if set(binding) != {"kind", "remote_account_code"}:
            raise KnowledgeContractError(f"{secret_id} 的 SFTP 身份只能声明 remote_account_code")
        account = binding.get("remote_account_code")
        if not isinstance(account, str) or not account:
            raise KnowledgeContractError(f"{secret_id} 缺少远端账号机器码")
        actual[secret_id] = account
    if actual != dict(_SFTP_PRIVATE_KEY_ACCOUNTS):
        raise KnowledgeContractError("三把 SFTP 私钥必须逐一绑定访问变化、备份维护和只读恢复账号")
    if len(set(actual.values())) != 3:
        raise KnowledgeContractError("三个 SFTP 远端账号不得复用")


def _validate_cold_start_secrets(
    root: Mapping[str, Any],
    fixed_policies: Mapping[str, Any],
    entries: Mapping[str, Any],
) -> None:
    """让异机绑定、恢复任务和 Secret 消费者共享同一四项冷启动输入。"""

    bindings = require_mapping(root.get("derived_bindings"), label="derived_bindings")
    offhost = require_mapping(
        bindings.get("off-host-restic-sftp-repository"),
        label="derived_bindings/off-host-restic-sftp-repository",
    )
    contract = require_mapping(offhost.get("binding_contract"), label="off-host binding_contract")
    if contract.get("runtime_binding_file") != {
        "host_path": "/etc/lyraflock-kb/sftp-binding.json",
        "host_uid": 0,
        "host_gid": 0,
        "host_mode": "0444",
        "schema_version": 2,
        "canonicalization_code": "rfc8785_json",
        "field_names": [
            "schema_version",
            "network_plan",
            "backup_network",
            "backup_subnet",
            "remote_host",
            "remote_ip",
            "port",
            "host_key_sha256_fingerprint",
            "access_change_account_code",
            "access_change_repository_path",
            "backup_maintenance_account_code",
            "backup_maintenance_repository_path",
            "restore_reader_account_code",
        ],
        "account_repository_values_code": "exact_parent_binding_contract_values",
        "host_key_identity_code": "independent_known_hosts_exact_host_ip_and_ed25519_key_sha256",
        "network_binding_code": (
            "same_installation_network_plan_and_separate_private_24_bit_backup_subnet_with_role_offset_5"
        ),
        "isolated_path_derivation_code": "frozen_approved_root_run_ref_config_mapping",
        "integration_offhost_evidence_forbidden": True,
        "cli_or_environment_endpoint_override_forbidden": True,
    }:
        raise KnowledgeContractError("SFTP 固定宿主绑定、原账户和有限隔离映射必须完整一致")
    binding_ids = _ordered_strings(
        contract.get("cold_start_required_secret_ids"),
        label="off-host cold_start_required_secret_ids",
    )

    recovery = require_mapping(fixed_policies.get("recovery"), label="fixed_policies/recovery")
    restore = require_mapping(recovery.get("restore_pipeline"), label="recovery/restore_pipeline")
    profiles = require_mapping(restore.get("task_profiles"), label="restore_pipeline/task_profiles")
    task = require_mapping(profiles.get("kb-restic-restore-once"), label="kb-restic-restore-once")
    task_ids = _ordered_strings(task.get("file_secret_ids"), label="kb-restic-restore-once/file_secret_ids")
    if binding_ids != _COLD_START_SECRET_IDS or task_ids != _COLD_START_SECRET_IDS:
        raise KnowledgeContractError("冷启动绑定与恢复任务必须逐项共用固定四个文件 Secret")

    for secret_id in _COLD_START_SECRET_IDS:
        entry = require_mapping(entries.get(secret_id), label=f"secret_files/entries/{secret_id}")
        consumers = _ordered_strings(entry.get("consumers"), label=f"{secret_id}/consumers")
        if "kb-restic-restore-once" not in consumers:
            raise KnowledgeContractError(f"冷启动 Secret {secret_id} 未投影到恢复任务")


def validate_recovery_identity_contracts(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """执行异机仓库权限、远端账号和冷启动 Secret 关系检查。

    参数:
        root（Mapping[str, Any]）表示完整候选锁。
        fixed_policies（Mapping[str, Any]）表示候选锁固定策略对象。
    """

    entries = _secret_entries(fixed_policies)
    _validate_repository_permissions(fixed_policies, entries)
    _validate_sftp_accounts(entries)
    _validate_cold_start_secrets(root, fixed_policies, entries)
