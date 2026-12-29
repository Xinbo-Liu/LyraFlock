"""首次安装的显式 PG 消费者：登记新资源、启动专属集群并创建职责角色，不接管既有对象。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import secrets
import stat
from collections.abc import Sequence
from pathlib import Path

from agent_contracts.deployment.application_data import ApplicationDataLayout
from agent_contracts.deployment.configuration import DEPLOYMENT_SECRET_BINDINGS
from agent_contracts.deployment.runtime_layout import (
    LOCAL_CONTROL_PATH,
    LOCAL_STATE_PATH,
    STORAGE_UPLOAD_CLEANUP_LOCK_NAME,
)
from app.filesystem.runtime_volume_locks import validate_runtime_lock_descriptor
from app.infrastructure.postgres.connection import open_installation_transaction
from deploy.application_postgres import ApplicationPostgresBinding
from deploy.application_postgres_installation import (
    installation_resource_path,
    load_installation_configuration,
    planned_application_postgres_binding,
)
from deploy.host_file_security import validate_root_exclusive_directory_chain
from deploy.protected_instances import check_protected_instances
from host_filesystem.durability import fsync_directory
from scripts.operations.runtime.application_postgres import (
    _run_postgres_install_command,
    plan_application_roles,
    provision_registered_roles,
    publish_application_governance_key,
)
from scripts.operations.runtime.application_postgres_assets import (
    materialize_application_postgres_assets,
    render_application_postgres_assets,
)
from scripts.operations.runtime.application_postgres_capacity import render_capacity_sampling_assets


def _new_private_file(path: Path, content: bytes, *, mode: int = 0o600, gid: int = 0) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(descriptor, "wb") as stream:
        os.fchown(stream.fileno(), 0, gid)
        os.fchmod(stream.fileno(), mode)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    fsync_directory(path.parent)


def _new_workbench_state_directories(binding: ApplicationPostgresBinding, ledger: Path) -> tuple[Path, ...]:
    """只发布本次空工作台状态骨架；不接管已有文件、额外子树或服务身份目录。"""
    if binding.deployment_kind != "workbench":
        return ()
    assert binding.upload_root is not None
    layout = ApplicationDataLayout.from_root(binding.state_root)
    expected = {binding.state_root, layout.durable_state_root, binding.upload_root, ledger.parent}
    if any(path != binding.state_root and path.parent != binding.state_root for path in expected):
        raise ValueError("postgres_install_workbench_state_shape_invalid")
    if set(binding.state_root.iterdir()) != expected - {binding.state_root}:
        raise ValueError("postgres_install_workbench_state_not_new")
    for path in expected:
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (0, 0, 0o700)
                or path != binding.state_root and any(path.iterdir())):
            raise ValueError("postgres_install_workbench_state_not_new")
    return tuple(sorted(expected, key=lambda path: -len(path.parts)))


def initialize_application_postgres(configuration: Path, *, expected_digest: str) -> None:
    """只创建全新实例；中断保留对象和秘密供对账，重试不覆盖、不自动删除。"""
    if os.name != "posix" or os.geteuid() != 0:
        raise ValueError("postgres_install_requires_root_linux")
    value, digest = load_installation_configuration(configuration)
    if digest != expected_digest:
        raise ValueError("postgres_install_configuration_drift")
    instance_root = installation_resource_path(value["instance_root"])
    binding = planned_application_postgres_binding(value["application"], instance_root)
    docker = installation_resource_path(value["docker_executable"])
    validate_root_exclusive_directory_chain(docker.parent, set())
    if not stat.S_ISREG(docker.stat().st_mode) or docker.stat().st_uid != 0 or docker.stat().st_mode & 0o022:
        raise ValueError("postgres_install_docker_unprotected")
    resources_path = installation_resource_path(value["resources_manifest"])
    resources = dict(value["resources"])
    if (
        resources.get("instance_id") != binding.instance_id
        or binding.container_name not in resources.get("containers", ())
        or (binding.deployment_kind == "production" and binding.state_root != instance_root / LOCAL_STATE_PATH)
    ):
        raise ValueError("postgres_install_resource_identity_mismatch")
    pgdata_stat = binding.pgdata.stat()
    if (pgdata_stat.st_dev, pgdata_stat.st_ino) != (binding.pgdata_device, binding.pgdata_inode) or any(
        binding.pgdata.iterdir()
    ):
        raise ValueError("postgres_install_pgdata_not_new")
    connection = value["connection"]
    if set(connection) != {"database_name", "host", "hostaddr", "port", "sslmode", "sslrootcert"}:
        raise ValueError("postgres_install_connection_invalid")
    if (connection["port"], connection["hostaddr"]) != (binding.postgres_port, binding.postgres_bind_address):
        raise ValueError("postgres_install_connection_binding_mismatch")
    if (not isinstance(value["postgres_project_name"], str)
            or binding.instance_id not in value["postgres_project_name"]):
        raise ValueError("postgres_install_project_identity_mismatch")
    plan = plan_application_roles(
        deployment_kind=binding.deployment_kind,
        instance_id=binding.instance_id,
        database_id=binding.database_id,
        storage_generation=binding.storage_generation,
        **connection,
    )
    governance = {key: installation_resource_path(member) for key, member in value["governance"].items()}
    if set(governance) != {"deletion_ledger", "revocation_ledger", "key_file"}:
        raise ValueError("postgres_install_governance_invalid")
    runtime_key_binding = next(item for item in DEPLOYMENT_SECRET_BINDINGS if item.content_kind == "backup_key")
    runtime_key = (runtime_key_binding.host_path(instance_root=instance_root)
                   if binding.deployment_kind == "production" else
                   ApplicationDataLayout.from_root(binding.state_root).backup_key_file)
    workbench_state = _new_workbench_state_directories(binding, governance["deletion_ledger"])
    if binding.deployment_kind == "production":
        for secret in DEPLOYMENT_SECRET_BINDINGS:
            if secret.postgres_profile_role is not None and binding.profiles[secret.postgres_profile_role] != (
                secret.host_path(instance_root=instance_root)
            ):
                raise ValueError("postgres_install_runtime_secret_binding_mismatch")
    lock = installation_resource_path(value["operation_lock"])
    capacity = value["capacity"]
    if capacity is not None and set(capacity) != {"binding_file", "helper_file", "service_file", "timer_file"}:
        raise ValueError("postgres_install_capacity_assets_invalid")
    capacity_paths = {} if capacity is None else {
        key: installation_resource_path(member) for key, member in capacity.items()
    }
    sampling = {} if capacity is None else render_capacity_sampling_assets(
        {
            "format": "lyraflockPostgresCapacity/v1",
            "instance_id": binding.instance_id,
            "database_id": binding.database_id,
            "storage_generation": binding.storage_generation,
            "profile_file": str(binding.profiles["core_maintenance"]),
            "pgdata": str(binding.pgdata),
            "device": binding.pgdata_device,
            "inode": binding.pgdata_inode,
        },
        python=binding.python_executable,
        code_root=binding.code_root,
        binding_file=capacity_paths["binding_file"],
        helper_file=capacity_paths["helper_file"],
        service_file=capacity_paths["service_file"],
        timer_file=capacity_paths["timer_file"],
    )
    if capacity is not None:
        resources["capacity_sampling"] = {
            key: {"path": str(path), "sha256": hashlib.sha256(sampling[path]).hexdigest()}
            for key, path in capacity_paths.items()
        }
    artifacts = render_application_postgres_assets(
        binding,
        instance_root=instance_root,
        resources_manifest=resources_path,
        resources=resources,
        roles=plan.roles,
        operation_lock=lock,
        operation_lock_gid=value["operation_lock_gid"],
        governance=governance,
        backup_document=value["backup"],
        maintenance_document=value["maintenance"],
        postgres_project_name=value["postgres_project_name"],
    )
    if artifacts.keys() & sampling.keys():
        raise ValueError("postgres_install_artifact_path_reused")
    registry = artifacts.pop(resources_path)
    artifacts.update(sampling)
    artifacts[resources_path] = registry
    # 输出路径在发布凭据、创建容器或数据库角色前必须唯一。
    # 两种工作台宿主都在首次数据库登记时创建空锁。服务发布和预检只核验，不补造。
    cleanup_lock = (
        governance["revocation_ledger"].with_name(STORAGE_UPLOAD_CLEANUP_LOCK_NAME)
        if binding.deployment_kind == "workbench" else None
    )
    new_files = (*artifacts, *binding.profiles.values(), binding.cluster_password_file,
                 governance["key_file"], runtime_key, *((cleanup_lock,) if cleanup_lock else ()))
    ledgers = (governance["deletion_ledger"], governance["revocation_ledger"])
    output_paths = (*new_files, lock, *ledgers)
    if len(set(output_paths)) != len(output_paths):
        raise ValueError("postgres_install_artifact_path_reused")
    check_protected_instances(
        installation_resource_path(value["protected_instances_file"]),
        roots=tuple(str(path) for path in {
            instance_root, binding.pgdata, binding.state_root, lock,
            *new_files, *governance.values(),
        }),
        ports=(binding.postgres_port,), expected_digest=value["protected_instances_sha256"],
    )
    validated_directories: set[Path] = set()
    for path in (*new_files, lock):
        validate_root_exclusive_directory_chain(path.parent, validated_directories)
    for path in new_files:
        if path.exists() or path.is_symlink():
            raise ValueError("postgres_install_artifact_collision")
    for ledger in ledgers:
        if ledger.exists():
            raise ValueError("postgres_install_governance_not_new")
    try:
        descriptor = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        lock_exists = False
    else:
        lock_exists = True
        try:
            validate_runtime_lock_descriptor(descriptor, owner_uid=0, owner_gid=value["operation_lock_gid"])
        finally:
            os.close(descriptor)
    existing = _run_postgres_install_command(
        docker_executable=docker,
        operation="inspect",
        container_name=binding.container_name,
    )
    engine = _run_postgres_install_command(
        docker_executable=docker,
        operation="version",
    )
    if existing.returncode == 0 or engine.returncode != 0:
        raise ValueError("postgres_install_container_not_proven_absent")
    _new_private_file(binding.cluster_password_file, secrets.token_urlsafe(48).encode("ascii"))
    _new_private_file(governance["key_file"], secrets.token_bytes(32))
    if cleanup_lock is not None:
        _new_private_file(cleanup_lock, b"", mode=0o640)
    if not lock_exists:
        _new_private_file(lock, b"", mode=0o640, gid=value["operation_lock_gid"])
    materialize_application_postgres_assets(artifacts, maintenance_helper=binding.application_maintenance_helper)
    os.chmod(instance_root / LOCAL_CONTROL_PATH / "application-postgres-hba.conf", 0o644)
    if capacity is not None:
        os.chmod(capacity_paths["helper_file"], 0o750)
        for key in ("service_file", "timer_file"):
            os.chmod(capacity_paths[key], 0o644)
    compose = instance_root / LOCAL_CONTROL_PATH / "application-postgres.compose.json"
    created = _run_postgres_install_command(
        docker_executable=docker,
        operation="start",
        compose_file=compose,
        project_name=value["postgres_project_name"],
    )
    if created.returncode:
        raise RuntimeError("postgres_install_cluster_start_failed_resources_preserved")
    provision_registered_roles(
        plan,
        resources_manifest=resources_path,
        container_name=binding.container_name,
        docker_executable=docker,
        profile_paths=binding.profiles,
        runtime_uid=binding.runtime_uid,
        runtime_gid=binding.runtime_gid,
    )
    publish_application_governance_key(governance["key_file"], instance_root=instance_root,
        deployment_kind=binding.deployment_kind, runtime_uid=binding.runtime_uid, runtime_gid=binding.runtime_gid,
        workbench_data_root=None if binding.deployment_kind == "production" else binding.state_root)

    async def verify_migration_identity() -> None:
        async with open_installation_transaction(plan.profiles["migration"]):
            pass

    asyncio.run(verify_migration_identity())
    for directory in workbench_state:
        # 迁移账号与数据库端点核验通过后才交付空状态卷；控制登记和管理凭据始终留在 root 配置根。
        descriptor = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            os.fchown(descriptor, binding.runtime_uid, binding.runtime_gid)
            os.fchmod(descriptor, 0o700)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def main(argv: Sequence[str] | None = None) -> int:
    """固定宿主入口；完成集群与角色后由控制面的 generation 流程安装并发布 schema。"""
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--configuration", type=Path, required=True)
    parser.add_argument("--expected-digest", required=True)
    args = parser.parse_args(argv)
    try:
        initialize_application_postgres(args.configuration, expected_digest=args.expected_digest)
    except (OSError, RuntimeError, TypeError, ValueError):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
