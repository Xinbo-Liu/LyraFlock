"""安装器单向渲染应用 PG 的私密资源登记；不连接数据库、不启动或接管既有容器。"""

from __future__ import annotations

import hashlib
import ipaddress
import os
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    LOCAL_CONTROL_PATH,
    LOCAL_STATE_PATH,
    STORAGE_GENERATION_CONTROL_PATH,
    STORAGE_TOMBSTONE_LEDGER_PATH,
)
from agent_contracts.foundation.strict_json import canonical_json_bytes
from deploy.application_postgres import (
    ApplicationPostgresBinding,
    application_postgres_binding_path,
    application_postgres_compose,
)


def render_replication_hba(backup_role: str | None, clients: object) -> bytes:
    """关闭备份时不开放复制连接；启用时只接受固定角色和显式私网来源。"""
    lines = ["local all all trust", "host all all 0.0.0.0/0 scram-sha-256"]
    if backup_role is None:
        if clients is not None:
            raise ValueError("postgres_replication_disabled_clients_present")
        return ("\n".join(lines) + "\n").encode("ascii")
    if (
        not backup_role.isidentifier()
        or not backup_role.isascii()
        or not isinstance(clients, list)
        or not 1 <= len(clients) <= 16
        or any(not isinstance(item, str) for item in clients)
    ):
        raise ValueError("postgres_replication_network_binding_invalid")
    for client in clients:
        network = ipaddress.IPv4Network(client, strict=True)
        if not network.is_private or network.is_multicast or network.is_unspecified or str(network) != client:
            raise ValueError("postgres_replication_network_binding_invalid")
        lines.append(f"host replication {backup_role} {network} scram-sha-256")
    return ("\n".join(lines) + "\n").encode("ascii")


def render_application_postgres_assets(
    binding: ApplicationPostgresBinding,
    *,
    instance_root: Path,
    resources_manifest: Path,
    resources: Mapping[str, object],
    roles: Mapping[str, str],
    operation_lock: Path,
    operation_lock_gid: int,
    governance: Mapping[str, Path],
    backup_document: Mapping[str, object] | None,
    maintenance_document: Mapping[str, object] | None,
    postgres_project_name: str,
) -> dict[Path, bytes]:
    """同一输入生成 Compose、固定维护 wrapper、generation/backup配置及最后发布的资源清单。"""
    from scripts.operations.runtime.application_postgres import application_grant_statements

    application_grant_statements(binding.deployment_kind, roles)
    if (binding.backup_binding is None) != (backup_document is None):
        raise ValueError("postgres_application_backup_asset_mismatch")
    if (
        binding.path != application_postgres_binding_path(instance_root)
        or (binding.deployment_kind == "production" and binding.state_root != instance_root / LOCAL_STATE_PATH)
        or resources.get("instance_id") != binding.instance_id
        or operation_lock_gid < 1
        or set(governance) != {"deletion_ledger", "revocation_ledger", "key_file"}
        or governance["deletion_ledger"] != (instance_root if binding.deployment_kind == "production" else
                                             binding.state_root) / STORAGE_TOMBSTONE_LEDGER_PATH
    ):
        raise ValueError("postgres_application_asset_binding_invalid")
    if backup_document is not None and (
        backup_document.get("instance_id") != binding.instance_id
        or backup_document.get("resources_manifest") != str(resources_manifest)
        or backup_document.get("backup_profile_file") != str(binding.profiles["backup"])
    ):
        raise ValueError("postgres_application_backup_asset_mismatch")
    maintenance_expected = (
        ("application_instance_id", binding.instance_id),
        ("database_id", binding.database_id),
        ("storage_generation", binding.storage_generation),
        ("state_root", str(binding.state_root)),
        ("core_maintenance_profile", str(binding.profiles["core_maintenance"])),
        ("governance_key_file", str(governance["key_file"])),
    )
    wrapper: bytes | None = None
    maintenance_bytes: bytes | None = None
    if binding.deployment_kind == "production":
        if (
            maintenance_document is None
            or binding.application_maintenance_binding is None
            or binding.application_maintenance_helper is None
            or binding.upload_root != binding.state_root / "uploads"
        ):
            raise ValueError("postgres_application_maintenance_asset_mismatch")
        for field, expected in maintenance_expected:
            if maintenance_document.get(field) != expected:
                raise ValueError("postgres_application_maintenance_asset_mismatch")
        from scripts.operations.application_maintenance import render_application_maintenance_wrapper
        wrapper = render_application_maintenance_wrapper(python=binding.python_executable,
            code_root=binding.code_root, binding=binding.application_maintenance_binding)
        maintenance_bytes = canonical_json_bytes(dict(maintenance_document))
    elif (maintenance_document is not None or binding.application_maintenance_binding is not None
            or binding.application_maintenance_helper is not None
            or binding.upload_root != binding.state_root / "uploads"
            or binding.state_root.is_relative_to(instance_root) or instance_root.is_relative_to(binding.state_root)):
        raise ValueError("postgres_workbench_production_maintenance_forbidden")
    generation = {
        "format": "lyraflockPostgresGeneration/v2",
        "instance_id": binding.instance_id,
        "resources_manifest": str(resources_manifest),
        "profile_file": str(binding.profiles["migration"]),
        "control_root": str(instance_root / STORAGE_GENERATION_CONTROL_PATH),
        "operation_lock": str(operation_lock),
        "operation_lock_gid": operation_lock_gid,
        "governance": {key: str(value) for key, value in governance.items()},
        "deployment_kind": binding.deployment_kind,
        "upload_root": None if binding.upload_root is None else str(binding.upload_root),
        "roles": dict(roles),
    }
    hba_path = instance_root / LOCAL_CONTROL_PATH / "application-postgres-hba.conf"
    hba_bytes = render_replication_hba(
        roles["backup"] if backup_document is not None else None, resources.get("replication_client_cidrs")
    )
    compose = application_postgres_compose(binding, project_name=postgres_project_name)
    services = compose["services"]
    assert isinstance(services, dict)
    postgres = services["application-postgres"]
    assert isinstance(postgres, dict)
    postgres["volumes"].append(
        {
            "type": "bind",
            "source": str(hba_path),
            "target": "/etc/postgresql/pg_hba.conf",
            "read_only": True,
            "bind": {"create_host_path": False},
        }
    )
    postgres["command"].extend(["-c", "hba_file=/etc/postgresql/pg_hba.conf"])
    application = asdict(binding)
    for field in ("path", "digest"):
        application.pop(field)
    for field, value in tuple(application.items()):
        if isinstance(value, Path):
            application[field] = str(value)
    application["profiles"] = {key: str(value) for key, value in binding.profiles.items()}
    application.update(
        {
            "format": "lyraflockApplicationPostgres/v2",
            "resources_manifest": str(resources_manifest),
            "application_maintenance_binding_sha256": None if maintenance_bytes is None else
                hashlib.sha256(maintenance_bytes).hexdigest(),
            "application_maintenance_helper_sha256": None if wrapper is None else hashlib.sha256(wrapper).hexdigest(),
        }
    )
    members = [
        (binding.path, canonical_json_bytes(application)),
        (binding.generation_binding, canonical_json_bytes(generation)),
        (hba_path, hba_bytes),
        (instance_root / LOCAL_CONTROL_PATH / "application-postgres.compose.json",
         canonical_json_bytes(compose)),
    ]
    if (binding.application_maintenance_binding is not None and binding.application_maintenance_helper is not None
            and maintenance_bytes is not None and wrapper is not None):
        members.extend(((binding.application_maintenance_binding, maintenance_bytes),
                        (binding.application_maintenance_helper, wrapper)))
    if backup_document is not None:
        assert binding.backup_binding is not None
        members.append((binding.backup_binding, canonical_json_bytes(dict(backup_document))))
    artifacts = dict(members)
    if len(artifacts) != len(members) or resources_manifest in artifacts:
        raise ValueError("postgres_application_asset_path_reused")
    registry = dict(resources)
    registry["postgres_hba"] = {"path": str(hba_path), "sha256": hashlib.sha256(hba_bytes).hexdigest()}
    for field, path in (
        ("application_postgres_binding", binding.path),
        ("storage_generation_binding", binding.generation_binding),
    ):
        registry[field] = {"path": str(path), "sha256": hashlib.sha256(artifacts[path]).hexdigest()}
    if backup_document is None:
        registry["backup_binding"] = None
    else:
        assert binding.backup_binding is not None
        writers = backup_document.get("writers")
        if not isinstance(writers, dict) or set(writers) != {"containers", "systemd_units"}:
            raise ValueError("postgres_application_writer_inventory_invalid")
        registry["backup_binding"] = {
            "path": str(binding.backup_binding),
            "sha256": hashlib.sha256(artifacts[binding.backup_binding]).hexdigest(),
            **writers,
        }
    # 清单必须最后物化：中断留下的部分材料不能通过独立登记校验。
    artifacts[resources_manifest] = canonical_json_bytes(registry)
    return artifacts


def materialize_application_postgres_assets(
    artifacts: Mapping[Path, bytes], *, maintenance_helper: Path | None,
) -> None:
    """显式安装阶段排他写新文件；不覆写既有登记，也不触碰活动应用资源。"""
    from host_filesystem.durability import fsync_directory
    from host_filesystem.path_safety import has_redirect_path_component

    if os.name != "posix" or os.geteuid() != 0:
        raise ValueError("postgres_application_assets_require_root_linux")
    for path in artifacts:
        if not path.is_absolute() or has_redirect_path_component(path) or path.exists():
            raise ValueError("postgres_application_asset_collision")
        metadata = path.parent.stat()
        if metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise ValueError("postgres_application_asset_parent_unprotected")
    for path, content in artifacts.items():
        mode = 0o750 if path == maintenance_helper else 0o600
        descriptor = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode
        )
        with os.fdopen(descriptor, "wb") as stream:
            os.fchown(stream.fileno(), 0, 0)
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        fsync_directory(path.parent)
