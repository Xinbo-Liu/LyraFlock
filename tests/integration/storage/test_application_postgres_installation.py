"""显式启用的 Linux 首装验收：独立临时集群通过正式入口生成工作台绑定和 Schema。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import psycopg
import pytest

from agent_contracts.deployment.container import APPLICATION_POSTGRES_DATA_DIRECTORY, APPLICATION_POSTGRES_IMAGE
from agent_contracts.deployment.postgres_roles import application_role_contracts
from agent_contracts.deployment.runtime_layout import STORAGE_GENERATION_CONTROL_PATH, STORAGE_TOMBSTONE_LEDGER_PATH
from agent_contracts.deployment.storage.generation import StorageGenerationCommand
from app.filesystem.private_files import read_private_bytes
from app.infrastructure.postgres.connection import _connection_kwargs
from app.infrastructure.postgres.credentials import parse_postgres_profile
from deploy.application_postgres import (
    ApplicationPostgresBinding,
    application_postgres_binding_path,
    load_application_postgres_binding,
    managed_generation_command,
)
from deploy.application_postgres_installation import installation_configuration_path
from scripts.operations.runtime.application_postgres_install import initialize_application_postgres

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_root,
    pytest.mark.requires_postgres_cluster,
    pytest.mark.skipif(
        sys.platform != "linux" or os.getenv("LYRAFLOCK_TEST_PG_INSTALL_PORT") is None,
        reason="需显式授权的 Linux root Docker、临时宿主端口和私有 pytest 基目录",
    ),
]


def _write(path: Path, value: object, *, mode: int = 0o600) -> str:
    """只生成本测试拥有的 JSON 输入，返回精确字节摘要。"""
    raw = json.dumps(value, sort_keys=True, default=str).encode()
    path.write_bytes(raw)
    path.chmod(mode)
    return hashlib.sha256(raw).hexdigest()


@pytest.mark.timeout(120)
def test_workbench_first_install_and_generation_use_registered_private_cluster(tmp_path: Path) -> None:
    """真实 Docker 首装、准备和发布最多各有独立命令预算，总验收预算为 120 秒。"""
    assert os.geteuid() == 0
    port = int(os.environ["LYRAFLOCK_TEST_PG_INSTALL_PORT"])
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", port))
    root = Path(__file__).resolve().parents[3]
    config, data, pgdata, governance = (tmp_path / name for name in ("config", "data", "pgdata", "governance"))
    control = config / ".local_control"
    for directory in (config, data, pgdata, governance, control, config / "postgres-runtime",
                      control / "profiles", config / STORAGE_GENERATION_CONTROL_PATH,
                      data / "state", data / "uploads", (data / STORAGE_TOMBSTONE_LEDGER_PATH).parent):
        directory.mkdir(mode=0o700)
    instance = "pg-acceptance-" + hashlib.sha256(str(tmp_path).encode()).hexdigest()[:10]
    container = instance + "-postgres"
    project = instance + "-project"
    docker = Path("/usr/bin/docker")
    absent = subprocess.run([str(docker), "container", "inspect", container], capture_output=True, timeout=15)
    assert absent.returncode != 0
    roles = application_role_contracts("workbench")
    profiles = {key: (config / "postgres-runtime" if purpose == "runtime" else control / "profiles") / (key + ".json")
                for key, (_domain, purpose) in roles.items()}
    metadata = pgdata.stat()
    binding = ApplicationPostgresBinding(path=application_postgres_binding_path(config), digest="0" * 64,
        instance_id=instance, database_id="database_acceptance", storage_generation="generation_acceptance",
        python_executable=Path(sys.executable), code_root=root, generation_binding=control / "generation.json",
        backup_binding=None, profiles=profiles, pgdata=pgdata, pgdata_device=metadata.st_dev,
        pgdata_inode=metadata.st_ino, state_root=data, postgres_image=APPLICATION_POSTGRES_IMAGE,
        postgres_port=port, postgres_bind_address="127.0.0.1", container_name=container,
        cluster_password_file=control / "cluster-password", application_maintenance_binding=None,
        application_maintenance_helper=None, application_maintenance_binding_sha256=None,
        application_maintenance_helper_sha256=None, deployment_kind="workbench", runtime_uid=10411,
        runtime_gid=10411, upload_root=data / "uploads")
    application = asdict(binding)
    for field in ("path", "digest", "application_maintenance_binding_sha256", "application_maintenance_helper_sha256"):
        application.pop(field)
    protection = tmp_path / "protected.json"
    preserved: dict[str, object] = {"instance_ref": "unrelated-preserved", "roots": ["/data/unrelated-preserved"],
                                   "command_names": [], "ports": [port], "networks": []}
    protected = {"schema": "lyraflockProtectedInstances/v1", "instances": [preserved]}
    protection_digest = _write(protection, protected, mode=0o644)
    request = {"format": "lyraflockApplicationPostgresInstall/v2", "instance_root": config, "application": application,
        "resources_manifest": control / "resources.json", "resources": {"instance_id": instance,
            "containers": [container]}, "connection": {"database_name": "application_acceptance",
            "host": "localhost", "hostaddr": "127.0.0.1", "port": port, "sslmode": "disable", "sslrootcert": ""},
        "governance": {"key_file": governance / "governance.key", "revocation_ledger": governance / "revocations",
            "deletion_ledger": data / STORAGE_TOMBSTONE_LEDGER_PATH}, "backup": None, "maintenance": None,
        "capacity": None, "operation_lock": governance / "operation.lock", "operation_lock_gid": 10411,
        "postgres_project_name": project, "docker_executable": docker, "protected_instances_file": protection,
        "protected_instances_sha256": protection_digest}
    configuration = installation_configuration_path(config)
    digest = _write(configuration, request)
    with pytest.raises(ValueError, match="protected_instance_port_conflict"):
        initialize_application_postgres(configuration, expected_digest=digest)
    assert not binding.cluster_password_file.exists() and not any(pgdata.iterdir())
    preserved["ports"] = [1]
    request["protected_instances_sha256"] = _write(protection, protected, mode=0o644)
    digest = _write(configuration, request)
    container_id: str | None = None
    try:
        initialize_application_postgres(configuration, expected_digest=digest)
        inspection = subprocess.run([str(docker), "inspect", container], capture_output=True, check=True, timeout=15)
        inspected = json.loads(inspection.stdout)[0]
        assert inspected["Config"]["Labels"]["lyraflock.application.instance"] == instance
        container_id = inspected["Id"]
        # 核验真实镜像的隐式 VOLUME 行为；PGDATA 之外不应产生未登记的匿名数据卷。
        assert all(mount["Type"] == "bind" for mount in inspected["Mounts"])
        assert next(mount["Destination"] for mount in inspected["Mounts"]
                    if mount["Source"] == str(pgdata)) == APPLICATION_POSTGRES_DATA_DIRECTORY
        loaded = load_application_postgres_binding(binding.path, expected_deployment_kind="workbench")
        cleanup_lock = governance / "upload-cleanup.lock"
        assert cleanup_lock.read_bytes() == b""
        check = cleanup_lock.stat()
        assert (check.st_uid, check.st_gid, check.st_mode & 0o777) == (0, 0, 0o640)
        assert loaded.runtime_uid == 10411 and set(loaded.profiles) == set(profiles)
        with pytest.raises(ValueError, match="deployment_kind_mismatch"):
            load_application_postgres_binding(binding.path)
        assert data.stat().st_uid == 10411
        assert control.stat().st_uid == 0 and control.stat().st_mode & 0o777 == 0o700
        revision = "0"
        for command in (StorageGenerationCommand.PREPARE_EMPTY, StorageGenerationCommand.PROMOTE):
            result = subprocess.run(managed_generation_command(loaded, command, ("--expected-revision", revision)),
                capture_output=True, timeout=25, check=False)
            assert result.returncode == 0, result.stderr.decode()
            revision = str(json.loads(result.stdout)["revision"])
        async def verify() -> None:
            for key, profile_file in profiles.items():
                profile = parse_postgres_profile(read_private_bytes(profile_file, purpose="首装验收角色",
                    expected_owner_uid=10411 if roles[key][1] == "runtime" else 0))
                async with await psycopg.AsyncConnection.connect(**_connection_kwargs(profile)) as connection:
                    cursor = await connection.execute("SELECT current_user AS role,current_database() AS database")
                    row = await cursor.fetchone()
                    assert row == {"role": profile.user, "database": profile.dbname}
                    if key == "wb_upload":
                        cursor = await connection.execute(
                            "SELECT has_table_privilege(current_user,'wb_upload.upload_cleanup','INSERT') AS allowed")
                        assert await cursor.fetchone() == {"allowed": False}
        asyncio.run(verify())
        with pytest.raises(ValueError, match="pgdata_not_new"):
            initialize_application_postgres(configuration, expected_digest=digest)
    finally:
        # 仅清理本次明确创建且标签一致的容器；失败材料保留在 pytest 私有目录供诊断。
        inspected = subprocess.run([str(docker), "inspect", container], capture_output=True, timeout=15)
        if inspected.returncode == 0:
            item = json.loads(inspected.stdout)[0]
            assert item["Config"]["Labels"]["lyraflock.application.instance"] == instance
            assert container_id is None or item["Id"] == container_id
            subprocess.run(
                [str(docker), "rm", "--force", "--volumes", item["Id"]], capture_output=True, check=True, timeout=20,
            )
            network = subprocess.run([str(docker), "network", "inspect", project + "_default"],
                                     capture_output=True, timeout=15)
            if network.returncode == 0:
                item = json.loads(network.stdout)[0]
                assert item["Labels"]["com.docker.compose.project"] == project and not item["Containers"]
                subprocess.run([str(docker), "network", "rm", item["Id"]], capture_output=True, check=True, timeout=20)
