"""验证文件 Secret 注册表拒绝遗漏、越权共享和持久化短期令牌。"""

from __future__ import annotations

from typing import Any

import pytest

from scripts.docs.knowledge_base.candidate.secret_files import validate_secret_file_contracts
from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError


def _validate(document: dict[str, Any]) -> None:
    validate_secret_file_contracts(document, document["fixed_policies"])


def test_real_secret_file_registry_closes_from_service_references(candidate_document: dict[str, Any]) -> None:
    """真实注册表必须由部署服务引用、角色和运行身份完整反向证明。"""

    _validate(candidate_document)


@pytest.mark.parametrize(
    "failure_kind",
    (
        "missing_entry",
        "consumer_drift",
        "host_path_drift",
        "private_mode_too_open",
        "operation_token_persisted",
        "producer_undeclared",
        "migrator_uses_control_secret",
        "init_entrypoint_drift",
        "bootstrap_reaches_network_service",
        "restore_management_leaks_to_probe",
        "mtls_client_certificate",
    ),
)
def test_secret_registry_mutations_fail(failure_kind: str, candidate_document: dict[str, Any]) -> None:
    """每次只破坏一个引用或隔离边界，必须失败关闭。"""

    document = candidate_document
    fixed = document["fixed_policies"]
    registry = fixed["secret_files"]
    entries = registry["entries"]
    services = fixed["deployment"]["services"]

    if failure_kind == "missing_entry":
        del entries["postgres_query_reader_credentials"]
    elif failure_kind == "consumer_drift":
        entries["qdrant_read_only_api_key"]["consumers"].remove("backend")
    elif failure_kind == "host_path_drift":
        entries["backup_sftp_private_key"]["host_path"] = "/tmp/backup_sftp_private_key"
    elif failure_kind == "private_mode_too_open":
        entries["postgres_control_service_credentials"]["container_mode"] = "0444"
    elif failure_kind == "operation_token_persisted":
        entries["qdrant_writer_jwt"]["persistence_forbidden"] = False
    elif failure_kind == "producer_undeclared":
        control = fixed["deployment"]["operation_task_profiles"]["kb-qdrant-control-once"]
        control["produced_secret_ids"].remove("qdrant_writer_jwt")
    elif failure_kind == "migrator_uses_control_secret":
        services["kbctl"]["mount_profiles"]["database_migration"]["file_secret_ids"] = [
            "postgres_control_service_credentials"
        ]
    elif failure_kind == "init_entrypoint_drift":
        fixed["deployment"]["operation_task_profiles"]["kb-postgres-init-once"]["entrypoint"] = "unregistered-init"
    elif failure_kind == "bootstrap_reaches_network_service":
        services["kb-postgres"]["file_secret_ids"] = ["postgres_bootstrap_superuser_password"]
        entries["postgres_bootstrap_superuser_password"]["consumers"].append("kb-postgres")
    elif failure_kind == "restore_management_leaks_to_probe":
        profile = fixed["recovery"]["restore_pipeline"]["task_profiles"]["kb-recovery-verify-once"]
        profile["file_secret_ids"].append("qdrant_restore_server_management_api_key")
        profile["file_secret_ids"].sort()
        entries["qdrant_restore_server_management_api_key"]["consumers"].append("kb-recovery-verify-once")
        entries["qdrant_restore_server_management_api_key"]["consumers"].sort()
    else:
        services["backend"]["file_secret_ids"].append("x509_client_certificate")
        services["backend"]["file_secret_ids"].sort()
        entries["x509_client_certificate"] = {
            "storage_class": "host_static",
            "host_path": "/etc/lyraflock-kb/secrets/x509_client_certificate",
            "host_mode": "0400",
            "container_path": "/run/secrets/x509_client_certificate",
            "container_mode": "0400",
            "format_code": "x509_pem",
            "consumers": ["backend"],
            "binding": {"kind": "mtls_client_certificate"},
            "rotation_code": "atomic_replace",
            "destroy_code": "remove_and_verify_absent",
        }

    with pytest.raises(KnowledgeContractError):
        _validate(document)
