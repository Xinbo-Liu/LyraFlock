"""核验私密备份目的登记；异机目的须匹配真实挂载，本机维护副本明确另标。"""

from __future__ import annotations

import json
import re
from pathlib import Path

from app.filesystem.private_files import read_private_bytes
from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupError, PostgresBackupSpec


def _unescape(value: str) -> str:
    """mountinfo只允许内核规定的八进制转义，不把任意反斜杠路径当作另一挂载。"""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def registered_destination(spec: PostgresBackupSpec) -> bool:
    """区分本机维护副本与异机挂载；后者必须匹配实际文件系统和挂载来源。"""
    target = spec.destination
    try:
        raw = read_private_bytes(target.registration_file, purpose="PostgreSQL备份目的登记", max_bytes=16_384)
        value = json.loads(raw)
    except (OSError, ValueError, TypeError):
        raise PostgresBackupError("postgres_backup_destination_registration_unavailable") from None
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "schema",
            "registration_ref",
            "source_host_id",
            "destination_host_id",
            "root",
            "transport",
            "filesystem_type",
            "mount_source",
        }
        or any(
            value.get(key) != expected
            for key, expected in {
                "schema": "lyraflockPostgresBackupDestination/v1",
                "registration_ref": target.registration_ref,
                "source_host_id": spec.source_host_id,
                "destination_host_id": target.host_id,
                "root": str(target.root),
                "transport": target.transport,
            }.items()
        )
    ):
        raise PostgresBackupError("postgres_backup_destination_registration_mismatch")
    if target.transport == "maintenance_local":
        if (
            target.host_id != spec.source_host_id
            or value["filesystem_type"] is not None
            or value["mount_source"] is not None
        ):
            raise PostgresBackupError("postgres_backup_local_maintenance_binding_invalid")
        return True
    if target.transport != "mounted_filesystem" or target.host_id == spec.source_host_id:
        raise PostgresBackupError("postgres_backup_independent_destination_required")
    filesystem, source = value["filesystem_type"], value["mount_source"]
    if filesystem not in {"nfs", "nfs4", "cifs", "fuse.sshfs"} or not isinstance(source, str) or not source:
        raise PostgresBackupError("postgres_backup_remote_mount_registration_invalid")
    selected: tuple[Path, str, str] | None = None
    try:
        for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
            before, after = line.split(" - ", 1)
            prefix, suffix = before.split(), after.split()
            mount = Path(_unescape(prefix[4]))
            if target.root.is_relative_to(mount) and (selected is None or len(mount.parts) > len(selected[0].parts)):
                selected = (mount, suffix[0], _unescape(suffix[1]))
    except (OSError, ValueError, IndexError):
        raise PostgresBackupError("postgres_backup_remote_mount_unobservable") from None
    if selected is None or selected[1:] != (filesystem, source):
        raise PostgresBackupError("postgres_backup_registered_remote_mount_missing")
    return False
