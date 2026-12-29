"""Linux 安装预检核独立职责 Secret 的真实文件权限、实例绑定和端点闭集。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from typing import Literal

import pytest

from app.infrastructure.postgres import PostgresProfile
from app.infrastructure.postgres.contracts import PostgresDomain
from tests.unit.lyraflock_server.installation_support import installation_for

pytestmark = [
    pytest.mark.security,
    pytest.mark.skipif(
        sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
        reason="真实 Linux root 读取服务账户所有的独占 Secret",
    ),
]


@pytest.fixture
def private_root() -> Iterator[Path]:
    """以 root 控制的完整祖先链承载真实角色 Secret，退出时清理本用例目录。"""
    with tempfile.TemporaryDirectory(prefix="lyraflock-postgres-secrets-", dir="/run") as directory:
        yield Path(directory)


@pytest.mark.parametrize(
    "defect", (None, "owner", "mode", "duplicate", "domain", "purpose", "instance", "database", "endpoint",
               "shared_role", "parent")
)
@pytest.mark.requires_root
def test_postgres_install_preflight_requires_exact_private_role_binding(
    private_root: Path, defect: str | None,
) -> None:
    """实际普通文件经唯一解析器；任一职责错配都在安装写入或数据库连接前拒绝。"""
    from deploy.workbench_host.install_linux import _require_postgres_secrets

    installation = installation_for(private_root, storage_instance_id="workbench-restored")
    resources, secrets = installation.application_instance_resources, installation.application_postgres_secrets
    roles: tuple[tuple[str, PostgresDomain, Literal["runtime", "read_only", "maintenance"]], ...] = (
        ("app_core", "app_core", "runtime"),
        ("wb_identity", "wb_identity", "runtime"),
        ("wb_upload", "wb_upload", "runtime"),
        ("wb_ocr", "wb_ocr", "runtime"),
        ("ocr_reader", "wb_ocr", "read_only"),
        ("ocr_maintenance", "wb_ocr", "maintenance"),
        ("identity_reader", "wb_identity", "read_only"),
        ("upload_reader", "wb_upload", "read_only"),
        ("upload_maintenance", "wb_upload", "maintenance"),
        ("core_maintenance", "app_core", "maintenance"),
    )
    root = resources.config_root
    postgres_root = root / "postgres"
    postgres_root.mkdir(parents=True)
    for parent in (private_root, root.parent, root, postgres_root):
        parent.chmod(0o755)
    for name, domain, purpose in roles:
        profile = PostgresProfile(
            instance_id=installation.storage_instance_id,
            database_id=secrets.database_id,
            storage_generation=installation.storage_generation,
            domain=domain,
            host="localhost",
            hostaddr="127.0.0.1",
            port=25432,
            dbname="application_test",
            user=name + "_role",
            password="synthetic-private-test-value",
            sslmode="disable",
            purpose=purpose,
        )
        document = {"format": "lyraflock-application-postgres-v1", **asdict(profile)}
        if name == "wb_upload":
            if defect == "domain":
                document["domain"] = "wb_identity"
            elif defect == "purpose":
                document["purpose"] = "read_only"
            elif defect == "instance":
                document["instance_id"] = resources.instance_id
            elif defect == "database":
                document["database_id"] = "another-database"
            elif defect == "endpoint":
                document["port"] = 25433
            elif defect == "shared_role":
                document["user"] = "app_core_role"
        raw = json.dumps(document).encode()
        if name == "wb_upload" and defect == "duplicate":
            raw = raw[:-1] + b',"purpose":"runtime"}'
        path = getattr(secrets, name)
        path.write_bytes(raw)
        path.chmod(0o600)
        owner = (resources.backend_uid, resources.backend_gid) if purpose == "runtime" else (0, 0)
        os.chown(path, *owner)
    if defect == "owner":
        os.chown(secrets.identity_reader, resources.backend_uid, resources.backend_gid)
    elif defect == "mode":
        secrets.wb_upload.chmod(0o644)
    elif defect == "parent":
        secrets.wb_upload.parent.chmod(0o700)
    if defect is None:
        _require_postgres_secrets(installation)
    else:
        with pytest.raises(ValueError, match="workbench_postgres_"):
            _require_postgres_secrets(installation)
