"""共享应用安装记录与宿主存储布局构造器。"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from agent_contracts.deployment.container import APPLICATION_POSTGRES_IMAGE
from agent_contracts.deployment.container_application import ContainerApplicationRuntimeBindingV4
from agent_contracts.deployment.postgres_maintenance import ApplicationPostgresMaintenanceConfigurationV1
from agent_contracts.deployment.runtime_layout import (
    LOCAL_CONTROL_PATH,
    OPERATION_LOCK_FILE_NAME,
    STORAGE_GENERATION_CONTROL_PATH,
)
from agent_contracts.deployment.storage.generation import (
    STORAGE_GENERATION_STATE_FILE_NAME,
    STORAGE_GENERATION_STATE_FORMAT_VERSION,
    canonical_storage_generation_json_bytes,
)
from deploy.application_postgres import application_postgres_binding_path
from knowledge_base.adapters.execution.deployment_paths import (
    DeploymentPathsV1,
    bind_isolated_deployment_paths_v1,
)
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES

_RUN = "0193d344-9a10-7000-8000-000000000001"
_HELPER = b"#!/bin/sh\nexit 64\n"


def _state_bytes() -> bytes:
    """编码原存储带版本与摘要的状态 JSON 对象的最小有效活动状态，不替换生产解析器。"""
    schemas = {
        role: {
            "schema_version": 1,
            "schema_fingerprint": "a" * 64,
            "catalog_fingerprint": "b" * 64,
        }
        for role in ("app_core", "wb_identity", "wb_upload", "wb_ocr", "app_ops")
    }
    payload = {
        "format_version": STORAGE_GENERATION_STATE_FORMAT_VERSION,
        "revision": 3,
        "phase": "active",
        "preparation": None,
        "prepared": None,
        "active": {
            "generation_ref": "generation-test",
            "instance_ref": "instance-test",
            "source": "empty",
            "database_id": "database-test",
            "deployment_kind": "production",
            "source_digest": None,
            "schemas": schemas,
        },
    }
    return canonical_storage_generation_json_bytes(
        {
            "envelope_version": STORAGE_GENERATION_STATE_FORMAT_VERSION,
            "payload": payload,
            "payload_sha256": hashlib.sha256(canonical_storage_generation_json_bytes(payload)).hexdigest(),
        }
    )


def _installation(application_root: str = "/srv/test-application") -> ContainerApplicationRuntimeBindingV4:
    """用独立完整容器和当前状态字节形成固定安装记录。"""
    return ContainerApplicationRuntimeBindingV4(
        deployment_root="/srv/test-deployment",
        application_root=application_root,
        release_root="/srv/test-deployment/releases/current-test",
        backend_configuration_digest="sha256:" + "5" * 64,
        gateway_configuration_digest="sha256:" + "6" * 64,
        deployment_run_ref=_RUN,
        compose_project="lyraflock-kb-isolated-test",
        backend_container_id="1" * 64,
        gateway_container_id="2" * 64,
        backend_image_reference="registry.internal/project@sha256:" + "3" * 64,
        backend_image_id="sha256:" + "4" * 64,
        storage_state_digest="sha256:" + hashlib.sha256(_state_bytes()).hexdigest(),
        state_root=application_root + "/.local_state",
        control_helper=application_root + "/.local_control/maintain-application",
        control_helper_digest="sha256:" + hashlib.sha256(_HELPER).hexdigest(),
        maintenance_configuration_digest="sha256:" + "7" * 64,
    )


def _register_postgres(application: Path, record: Path, lock: Path, volume: Path) -> str:
    """登记真实私密配置与固定 helper；不连接数据库，也不借用宿主实例资源。"""
    control = application / LOCAL_CONTROL_PATH
    pgdata, code = application / "postgres", application / "host-code"
    for directory in (pgdata, code):
        directory.mkdir(mode=0o700)
    candidate = code / "docs/knowledge_base/contract/candidate-lock.json"
    candidate.parent.mkdir(parents=True)
    candidate.write_text(json.dumps({"fixed_policies": {"deployment": {"environment_paths": {"isolated_test": {
        "application_runtime_binding": {"schema_version": 4, "runtime_kind": "compose"},
    }}}}}), encoding="utf-8")
    helper = control / "maintain-application"
    helper.write_bytes(_HELPER)
    helper.chmod(0o750)
    python = code / "python"
    python.write_bytes(_HELPER)
    python.chmod(0o750)
    from agent_contracts.deployment.postgres_roles import application_role_contracts

    roles = application_role_contracts("production")
    profiles = {name: str(control / (name + ".json")) for name in roles}
    for name, filename in profiles.items():
        domain, purpose = roles[name]
        secret = Path(filename)
        secret.write_text(json.dumps({
            "format": "lyraflock-application-postgres-v1", "instance_id": "instance-test",
            "database_id": "database-test", "storage_generation": "generation-test",
            "domain": domain, "purpose": purpose, "user": "test_" + name, "dbname": "application_test",
            "host": "localhost", "hostaddr": "127.0.0.1", "port": 25435,
            "password": "synthetic-unused-password", "sslmode": "disable",
        }), encoding="utf-8")
        secret.chmod(0o600)
        if purpose == "runtime":
            os.chown(secret, 10001, 10001)
    maintenance = ApplicationPostgresMaintenanceConfigurationV1(
        application_instance_id="instance-test",
        database_id="database-test",
        storage_generation="generation-test",
        deployment_run_ref=_RUN,
        core_maintenance_profile=profiles["core_maintenance"],
        pgdata=str(pgdata),
        pgdata_device=pgdata.stat().st_dev,
        pgdata_inode=pgdata.stat().st_ino,
        state_root=str(volume),
        operation_lock=str(lock),
        lock_gid=10001,
        revocation_ledger=str(control / "revocations.json.enc"),
        governance_key_file=str(control / "governance.key"),
        installation_record_path=str(record),
    )
    maintenance_file = control / "maintenance.json"
    maintenance_file.write_bytes(maintenance.canonical_bytes())
    maintenance_file.chmod(0o600)
    maintenance_digest = hashlib.sha256(maintenance.canonical_bytes()).hexdigest()
    registry = control / "resources.json"
    hba = control / "application-postgres-hba.conf"
    hba.write_bytes(b"local all all reject\n")
    hba.chmod(0o600)
    binding_path = application_postgres_binding_path(application)
    value = {
        "format": "lyraflockApplicationPostgres/v2",
        "deployment_kind": "production", "runtime_uid": 10001, "runtime_gid": 10001,
        "upload_root": str(volume / "uploads"),
        "instance_id": "instance-test",
        "database_id": "database-test",
        "storage_generation": "generation-test",
        "resources_manifest": str(registry),
        "python_executable": str(python),
        "code_root": str(code),
        "generation_binding": str(control / "generation.json"),
        "backup_binding": None,
        "profiles": profiles,
        "pgdata": str(pgdata),
        "pgdata_device": pgdata.stat().st_dev,
        "pgdata_inode": pgdata.stat().st_ino,
        "state_root": str(volume),
        "postgres_image": APPLICATION_POSTGRES_IMAGE,
        "postgres_port": 25435,
        "postgres_bind_address": "127.0.0.1",
        "container_name": "instance-test-postgres",
        "cluster_password_file": str(control / "cluster-password"),
        "application_maintenance_binding": str(maintenance_file),
        "application_maintenance_helper": str(helper),
        "application_maintenance_binding_sha256": maintenance_digest,
        "application_maintenance_helper_sha256": hashlib.sha256(_HELPER).hexdigest(),
    }
    binding_path.write_bytes(json.dumps(value).encode())
    binding_path.chmod(0o600)
    registry.write_bytes(
        json.dumps(
            {
                "instance_id": "instance-test",
                "backup_binding": None,
                "application_postgres_binding": {
                    "path": str(binding_path),
                    "sha256": hashlib.sha256(binding_path.read_bytes()).hexdigest(),
                },
                "postgres_hba": {
                    "path": str(hba),
                    "sha256": hashlib.sha256(hba.read_bytes()).hexdigest(),
                },
            }
        ).encode()
    )
    registry.chmod(0o600)
    return "sha256:" + maintenance_digest


@contextmanager
def _actual_layout() -> Iterator[tuple[DeploymentPathsV1, Path, Path, Path, Path]]:
    """仅在登记的测试临时根中创建真实 root 记录、UID 10001 卷及原空锁。"""
    from dataclasses import replace

    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-application-", dir="/run") as temporary:
        approved = Path(temporary)
        run = approved / "runs" / _RUN
        application = approved / "independent-application"
        record = run / "config" / "lyraflock-kb" / "application-binding.json"
        state = application / STORAGE_GENERATION_CONTROL_PATH / STORAGE_GENERATION_STATE_FILE_NAME
        lock = application / LOCAL_CONTROL_PATH / OPERATION_LOCK_FILE_NAME
        volume = application / ".local_state"
        for directory in (record.parent, state.parent, lock.parent, volume):
            directory.mkdir(parents=True, exist_ok=True)
        for directory in approved.rglob("*"):
            if directory.is_dir():
                directory.chmod(0o700)
        os.chown(volume, 10001, 10001)
        maintenance_digest = _register_postgres(application, record, lock, volume)
        record.write_bytes(
            replace(
                _installation(application.as_posix()), maintenance_configuration_digest=maintenance_digest
            ).canonical_bytes()
        )
        record.chmod(0o444)
        state.write_bytes(_state_bytes())
        state.chmod(0o600)
        lock.touch(mode=0o640)
        os.chown(lock, 0, 10001)
        lock.chmod(0o640)
        with bind_isolated_deployment_paths_v1(
            approved_test_root=approved,
            run_ref=_RUN,
            instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            yield paths, record, state, lock, volume
