"""验证异机仓库的实际权限、远端账号及冷启动 Secret 关系。"""

from __future__ import annotations

from typing import Any

import pytest

from scripts.docs.knowledge_base.candidate.recovery_identity_contracts import (
    validate_recovery_identity_contracts,
)
from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError


def test_real_recovery_identities_close(candidate_document: dict[str, Any]) -> None:
    """真实候选只保留三个远端账号、可回读访问变化权限和四项冷启动 Secret。"""

    validate_recovery_identity_contracts(candidate_document, candidate_document["fixed_policies"])


@pytest.mark.parametrize(
    "mutation",
    (
        "access_task_append_only",
        "access_password_code",
        "backup_password_permission",
        "restore_access_password_permission",
        "restore_backup_password_permission",
        "remote_role_code",
        "wrong_remote_account",
        "extra_sftp_identity",
        "cold_binding_missing_known_hosts",
        "restore_task_missing_known_hosts",
        "cold_secret_consumer_missing",
    ),
)
def test_recovery_identity_mutations_fail(mutation: str, candidate_document: dict[str, Any]) -> None:
    """仓库权限、账户字段、额外身份或任一冷启动关系漂移均失败关闭。"""

    document = candidate_document
    policies = document["fixed_policies"]
    entries = policies["secret_files"]["entries"]
    access_task = policies["recovery"]["access_change_publish"]["task_profile"]
    offhost = document["derived_bindings"]["off-host-restic-sftp-repository"]["binding_contract"]
    restore_task = policies["recovery"]["restore_pipeline"]["task_profiles"]["kb-restic-restore-once"]
    if mutation == "access_task_append_only":
        access_task["repository_access_code"] = "access_change_repository_append_only"
    elif mutation == "access_password_code":
        entries["access_change_restic_repository_password"]["binding"]["access_code"] = "write_only"
    elif mutation == "backup_password_permission":
        entries["backup_restic_repository_password"]["binding"]["access_code"] = "read_only_backup"
    elif mutation == "restore_access_password_permission":
        entries["restore_access_change_restic_repository_password"]["binding"]["access_code"] = "write_only"
    elif mutation == "restore_backup_password_permission":
        entries["restore_backup_restic_repository_password"]["binding"]["access_code"] = "write_only"
    elif mutation == "remote_role_code":
        binding = entries["access_change_sftp_private_key"]["binding"]
        binding["remote_role_code"] = binding.pop("remote_account_code")
    elif mutation == "wrong_remote_account":
        entries["backup_sftp_private_key"]["binding"]["remote_account_code"] = "kb_restore_read_only"
    elif mutation == "extra_sftp_identity":
        entries["sftp_known_hosts"]["binding"] = {
            "kind": "sftp_identity",
            "remote_account_code": "kb_extra",
        }
    elif mutation == "cold_binding_missing_known_hosts":
        offhost["cold_start_required_secret_ids"].remove("sftp_known_hosts")
    elif mutation == "restore_task_missing_known_hosts":
        restore_task["file_secret_ids"].remove("sftp_known_hosts")
    else:
        entries["sftp_known_hosts"]["consumers"].remove("kb-restic-restore-once")

    with pytest.raises(KnowledgeContractError):
        validate_recovery_identity_contracts(document, policies)
