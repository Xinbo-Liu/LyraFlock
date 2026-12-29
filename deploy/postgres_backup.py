"""宿主备份命令边界：核对登记绑定并构造固定模块调用；不读取数据库 Secret。"""

import hashlib
import json
import stat
from pathlib import Path
from typing import Any

from agent_contracts.deployment.storage.backup import PostgresBackupCommand
from deploy.host_file_security import read_stable_bytes, validate_root_exclusive_directory_chain
from scripts.common.python_layout import repository_python_module_command


def read_managed_backup_binding(
    binding_file: Path | None,
    *,
    expected_instance_id: str | None = None,
    expected_profile_file: Path | None = None,
) -> dict[str, Any]:
    """只读核验备份配置、资源摘要与应用归属，供命令构造和网络诊断共同消费。"""
    if binding_file is None:
        raise ValueError("postgres_backup_disabled")
    validate_root_exclusive_directory_chain(binding_file.parent, set())
    info = binding_file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("postgres_backup_host_binding_not_private")
    raw = read_stable_bytes(binding_file, maximum_bytes=64 * 1024)
    value = json.loads(raw)
    if not isinstance(value, dict) or value.get("format") != "lyraflockManagedPostgresBackup/v1":
        raise ValueError("postgres_backup_host_binding_invalid")
    if (expected_instance_id is not None and value.get("instance_id") != expected_instance_id
            or expected_profile_file is not None and value.get("backup_profile_file") != str(expected_profile_file)):
        raise ValueError("postgres_backup_application_binding_mismatch")
    python = Path(value["python_executable"])
    root = Path(value["code_root"])
    manifest_path = Path(value["resources_manifest"])
    for path in (python, root, manifest_path):
        if not path.is_absolute() or path != python and path.resolve() != path:
            raise ValueError("postgres_backup_host_path_invalid")
        validate_root_exclusive_directory_chain(path if path == root else path.parent, set())
        metadata = path.stat() if path == python else path.lstat()
        if metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise ValueError("postgres_backup_host_resource_not_protected")
    resources = json.loads(read_stable_bytes(manifest_path, maximum_bytes=1024 * 1024))
    if not isinstance(resources, dict):
        raise ValueError("postgres_backup_host_registration_invalid")
    expected = {
        "path": str(binding_file),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "systemd_units": value["writers"]["systemd_units"],
        "containers": value["writers"]["containers"],
    }
    if resources.get("instance_id") != value["instance_id"] or resources.get("backup_binding") != expected:
        raise ValueError("postgres_backup_host_registration_mismatch")
    return value


def managed_backup_command(
    binding_file: Path | None,
    command: str,
    *,
    backup_set_ref: str | None = None,
    catalog_digest: str | None = None,
    expected_instance_id: str | None = None,
    expected_profile_file: Path | None = None,
) -> tuple[str, ...]:
    """核验备份配置及安装登记后构造固定命令；查询复用读取器而不执行本入口。"""
    operation = PostgresBackupCommand(command)
    value = read_managed_backup_binding(binding_file, expected_instance_id=expected_instance_id,
                                        expected_profile_file=expected_profile_file)
    python, root = Path(value["python_executable"]), Path(value["code_root"])
    arguments = list(repository_python_module_command(
        python, root, "scripts.postgres_backup", "--binding", str(binding_file), operation.value,
    ))
    if backup_set_ref is not None:
        if operation not in {PostgresBackupCommand.CREATE, PostgresBackupCommand.VERIFY}:
            raise ValueError("postgres_backup_reference_argument_invalid")
        arguments.extend(("--backup-set-ref", backup_set_ref))
    if catalog_digest is not None:
        if operation is not PostgresBackupCommand.PRUNE:
            raise ValueError("postgres_backup_catalog_argument_invalid")
        arguments.extend(("--catalog-digest", catalog_digest))
    return tuple(arguments)
