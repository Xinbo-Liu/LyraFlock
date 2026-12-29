"""从显式登记的 PGDATA 卷采集容量；固定实例 timer 不接受请求方选择路径或 SQL。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import shlex
import shutil
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

from agent_contracts.foundation.strict_json import loads_strict_json
from app.filesystem.private_files import read_private_bytes
from app.infrastructure.postgres import PostgresDatabase, load_postgres_profile, utc_microseconds
from host_filesystem.path_safety import has_redirect_path_component
from scripts.common.python_layout import (
    repository_layout_declarations,
    repository_python_import_paths,
)


async def sample_capacity(binding_file: Path, *, expected_digest: str) -> None:
    """同一维护事务核验数据库身份并记录真实宿主卷采样；过期样本由运行时拒绝。"""
    raw = read_private_bytes(binding_file, purpose="应用 PostgreSQL 容量采样配置")
    if hashlib.sha256(raw).hexdigest() != expected_digest:
        raise ValueError("postgres_capacity_binding_drift")
    value = loads_strict_json(raw.decode("utf-8"))
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "format",
            "instance_id",
            "database_id",
            "storage_generation",
            "profile_file",
            "pgdata",
            "device",
            "inode",
        }
        or value["format"] != "lyraflockPostgresCapacity/v1"
    ):
        raise ValueError("postgres_capacity_binding_invalid")
    pgdata = Path(value["pgdata"])
    if not pgdata.is_absolute() or has_redirect_path_component(pgdata):
        raise ValueError("postgres_capacity_pgdata_path_invalid")
    before = pgdata.stat()
    if (before.st_dev, before.st_ino) != (value["device"], value["inode"]):
        raise ValueError("postgres_capacity_pgdata_identity_drift")
    usage = shutil.disk_usage(pgdata)
    after = pgdata.stat()
    if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
        raise ValueError("postgres_capacity_pgdata_identity_drift")
    profile = load_postgres_profile(Path(value["profile_file"]))
    if (profile.domain, profile.purpose) != ("app_core", "maintenance") or any(
        getattr(profile, key) != value[key] for key in ("instance_id", "database_id", "storage_generation")
    ):
        raise ValueError("postgres_capacity_profile_identity_mismatch")
    async with PostgresDatabase(profile) as database, database.transaction() as connection:
        await connection.execute(
            "INSERT INTO app_ops.capacity_sample"
            "(singleton,instance_id,disk_total_bytes,disk_free_bytes,observed_at_us) "
            "VALUES (1,%s,%s,%s,%s) ON CONFLICT(singleton) DO UPDATE SET "
            "instance_id=EXCLUDED.instance_id,disk_total_bytes=EXCLUDED.disk_total_bytes,"
            "disk_free_bytes=EXCLUDED.disk_free_bytes,observed_at_us=EXCLUDED.observed_at_us",
            (profile.instance_id, usage.total, usage.free, utc_microseconds(datetime.now(UTC))),
        )


def render_capacity_sampling_assets(
    configuration: Mapping[str, object],
    *,
    binding_file: Path,
    helper_file: Path,
    service_file: Path,
    timer_file: Path,
    python: Path,
    code_root: Path,
    import_roots: tuple[Path, ...] | None = None,
    workbench_instance_id: str | None = None,
) -> dict[Path, bytes]:
    """按生产源码布局或显式工作台导入根生成固定采样器和 30 秒 root timer；安装器登记资产与权限。"""
    instance = configuration.get("instance_id")
    if (
        not isinstance(instance, str)
        or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", instance) is None
        or timer_file.stem != service_file.stem
        or service_file.suffix != ".service"
        or timer_file.suffix != ".timer"
    ):
        raise ValueError("postgres_capacity_unit_identity_invalid")
    if workbench_instance_id is None:
        if instance not in service_file.stem:
            raise ValueError("postgres_capacity_unit_identity_invalid")
    elif (re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", workbench_instance_id) is None
          or service_file.stem != f"lyraflock-{workbench_instance_id}-postgres-capacity"):
        raise ValueError("postgres_capacity_unit_identity_invalid")
    roots = import_roots
    if roots is None:
        packages = repository_layout_declarations(code_root / "pyproject.toml", repository_root=code_root)
        roots = tuple(code_root / root for root in repository_python_import_paths(packages, include_devtools=False))
    if not roots:
        raise ValueError("postgres_capacity_import_roots_invalid")
    for path in (binding_file, helper_file, service_file, timer_file, python, code_root, *roots):
        if not path.is_absolute() or any(character in str(path) for character in "\n\r\x00%"):
            raise ValueError("postgres_capacity_asset_path_invalid")
    raw = json.dumps(dict(configuration), sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    program = (
        f"import sys\nsys.path[:0] = {[str(path) for path in roots]!r}\n"
        "from scripts.operations.runtime.application_postgres_capacity import main\n"
        "if len(sys.argv) != 1: raise SystemExit(2)\n"
        f"raise SystemExit(main(['--binding', {str(binding_file)!r}, '--expected-digest', {digest!r}]))\n"
    )
    wrapper = ("#!/bin/sh\nexec " + shlex.quote(str(python)) + " -I -B -c " + shlex.quote(program) + ' "$@"\n').encode()
    quoted_helper = json.dumps(str(helper_file))
    service = (
        "[Unit]\nDescription=Application PostgreSQL capacity sample\nAfter=network.target\n"
        f"[Service]\nType=oneshot\nUser=root\nGroup=root\nExecStart={quoted_helper}\nTimeoutStartSec=20\n"
        "UMask=0077\nNoNewPrivileges=yes\nProtectSystem=strict\nProtectHome=read-only\nPrivateTmp=yes\n"
        "PrivateDevices=yes\nProtectKernelTunables=yes\nProtectKernelModules=yes\nProtectControlGroups=yes\n"
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6\nCapabilityBoundingSet=CAP_DAC_READ_SEARCH\n"
    ).encode()
    timer = (
        f"[Unit]\nDescription=Application PostgreSQL capacity schedule\n[Timer]\nUnit={service_file.name}\n"
        "OnBootSec=5s\nOnUnitActiveSec=30s\nAccuracySec=1s\n[Install]\nWantedBy=timers.target\n"
    ).encode()
    members = ((binding_file, raw), (helper_file, wrapper), (service_file, service), (timer_file, timer))
    artifacts = dict(members)
    if len(artifacts) != len(members):
        raise ValueError("postgres_capacity_asset_path_reused")
    return artifacts


def main(argv: Sequence[str] | None = None) -> int:
    """受管 wrapper 的固定入口；失败只返回通用错误，保持过期采样失败关闭。"""
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--binding", required=True, type=Path)
    parser.add_argument("--expected-digest", required=True)
    args = parser.parse_args(argv)
    try:
        asyncio.run(sample_capacity(args.binding, expected_digest=args.expected_digest))
    except (OSError, RuntimeError, TypeError, ValueError):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
