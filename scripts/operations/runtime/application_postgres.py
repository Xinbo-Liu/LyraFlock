"""应用 PostgreSQL 的角色规划、安装后授权与备份容量核验；不输出 Secret。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from agent_contracts.deployment.configuration import DEPLOYMENT_SECRET_BINDINGS, DeploymentSecretBinding
from agent_contracts.deployment.postgres_roles import (
    ApplicationDeploymentKind,
    application_domains,
    application_role_contracts,
    application_runtime_domains,
)
from app.infrastructure.postgres import (
    PostgresDatabase,
    PostgresProfile,
    PostgresTransaction,
    load_postgres_profile,
)
from scripts.common.cli_arguments import OperationsArgumentParser

_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,62}")


def _identifier(value: str) -> str:
    """只允许安装器生成的非引号标识符，不能把外部文本拼进 SQL。"""
    if not _IDENTIFIER.fullmatch(value):
        raise ValueError("应用 PostgreSQL 标识符非法")
    return value


@dataclass(frozen=True, slots=True)
class ApplicationPostgresRolePlan:
    """私密规划只由宿主安装器持有；SQL 和 profile 均禁止进入日志。"""

    deployment_kind: Literal["production", "workbench"]
    database_name: str
    roles: Mapping[str, str]
    profiles: Mapping[str, PostgresProfile] = field(repr=False)
    cluster_statements: tuple[str, ...] = field(repr=False)


def database_access_statements(database_name: str, role_names: Iterable[str]) -> tuple[str, str]:
    """专属库只向登记的应用角色授予连接权限。"""
    database = _identifier(database_name)
    roles = ",".join(_identifier(name) for name in role_names)
    return f"REVOKE ALL ON DATABASE {database} FROM PUBLIC", f"GRANT CONNECT ON DATABASE {database} TO {roles}"


def plan_application_roles(
    *,
    deployment_kind: Literal["production", "workbench"],
    instance_id: str,
    database_id: str,
    storage_generation: str,
    database_name: str,
    host: str,
    hostaddr: str,
    port: int,
    sslmode: Literal["disable", "verify-full"],
    sslrootcert: str = "",
) -> ApplicationPostgresRolePlan:
    """为新的专属实例生成全部角色；连接端点和 TLS 选择必须由资源清单显式提供。"""
    _identifier(database_name)
    prefix = "app_" + hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:12]
    contracts = application_role_contracts(deployment_kind)
    roles: dict[str, str] = {}
    profiles: dict[str, PostgresProfile] = {}
    statements: list[str] = []
    for key, (domain, purpose) in contracts.items():
        role = _identifier(f"{prefix}_{key}")
        password = secrets.token_urlsafe(48)
        if re.fullmatch(r"[A-Za-z0-9_-]{64}", password) is None:
            raise ValueError("应用 PostgreSQL 随机凭据格式非法")
        profile = PostgresProfile(
            instance_id=instance_id,
            database_id=database_id,
            storage_generation=storage_generation,
            domain=domain,
            purpose=purpose,
            host=host,
            hostaddr=hostaddr,
            port=port,
            dbname=database_name,
            user=role,
            password=password,
            sslmode=sslmode,
            sslrootcert=sslrootcert,
        )
        roles[key], profiles[key] = role, profile
        statements.extend(
            (
                f"CREATE ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                f"{'REPLICATION' if purpose == 'backup' else 'NOREPLICATION'} NOBYPASSRLS "
                f"PASSWORD '{password}'",
                f"ALTER ROLE {role} SET statement_timeout = '5s'",
                f"ALTER ROLE {role} SET lock_timeout = '1s'",
                f"ALTER ROLE {role} SET idle_in_transaction_session_timeout = '10s'",
            )
        )
        if purpose == "read_only":
            statements.append(f"ALTER ROLE {role} SET default_transaction_read_only = on")
    statements.extend(
        (
            f"CREATE DATABASE {database_name} OWNER {roles['migration']}",
            *database_access_statements(database_name, roles.values()),
        )
    )
    for key, (_domain, purpose) in contracts.items():
        if purpose == "maintenance":
            statements.append(f"GRANT pg_checkpoint TO {roles[key]}")
    return ApplicationPostgresRolePlan(deployment_kind, database_name, roles, profiles, tuple(statements))


def application_grant_statements(
    deployment_kind: Literal["production", "workbench"],
    roles: Mapping[str, str],
) -> tuple[str, ...]:
    """仅对迁移器刚安装的闭集结构授权；运行角色不能修改物理清退义务状态。"""
    domains = application_runtime_domains(deployment_kind)
    contracts = application_role_contracts(deployment_kind)
    expected = set(contracts)
    if set(roles) != expected or len(set(roles.values())) != len(roles):
        raise ValueError("应用 PostgreSQL 职责角色闭集或唯一性非法")
    for role in roles.values():
        _identifier(role)
    statements = ["REVOKE ALL ON SCHEMA public FROM PUBLIC"]
    for domain in application_domains(deployment_kind):
        statements.extend(
            (
                f"REVOKE ALL ON SCHEMA {domain} FROM PUBLIC",
                f"REVOKE ALL ON ALL TABLES IN SCHEMA {domain} FROM PUBLIC",
                f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {domain} FROM PUBLIC",
                f"REVOKE ALL ON ALL FUNCTIONS IN SCHEMA {domain} FROM PUBLIC",
            )
        )
    for key, role in roles.items():
        if key == "migration":
            continue
        statements.extend(
            (
                f"GRANT USAGE ON SCHEMA app_ops TO {role}",
                f"GRANT SELECT ON app_ops.database_identity,app_ops.schema_versions,app_ops.schema_catalog,"
                f"app_ops.capacity_sample TO {role}",
            )
        )
    for domain in domains:
        runtime = roles[domain]
        statements.extend(
            (
                f"GRANT USAGE ON SCHEMA {domain} TO {runtime}",
                f"GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA {domain} TO {runtime}",
                f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA {domain} TO {runtime}",
                f"GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA {domain} TO {runtime}",
            )
        )
        reader_key = next(key for key, contract in contracts.items() if contract == (domain, "read_only"))
        for role in (roles[reader_key], roles["backup"]):
            statements.extend(
                (
                    f"GRANT USAGE ON SCHEMA {domain} TO {role}",
                    f"GRANT SELECT ON ALL TABLES IN SCHEMA {domain} TO {role}",
                    f"GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA {domain} TO {role}",
                )
            )
    statements.append(f"REVOKE UPDATE,DELETE ON app_core.physical_erasure_obligations FROM {roles['app_core']}")
    statements.extend(
        (
            f"REVOKE INSERT,UPDATE,DELETE ON wb_upload.upload_cleanup,wb_upload.upload_maintenance "
            f"FROM {roles['wb_upload']}",
            f"REVOKE UPDATE ON wb_identity.account_audit FROM {roles['wb_identity']}",
        )
    )
    for key, (domain, purpose) in contracts.items():
        if purpose != "maintenance":
            continue
        role = roles[key]
        statements.extend(
            (
                f"GRANT USAGE ON SCHEMA {domain} TO {role}",
                f"GRANT SELECT,INSERT,UPDATE,DELETE,MAINTAIN ON ALL TABLES IN SCHEMA {domain} TO {role}",
                f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA {domain} TO {role}",
                f"GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA {domain} TO {role}",
                f"GRANT SELECT,INSERT,UPDATE,DELETE ON app_ops.physical_erasure_runs,app_ops.capacity_sample TO {role}",
            )
        )
    # 在线撤权及恢复重放必须提交同一治理高水位；上传维护不持有核心治理账本。
    statements.append(
        f"GRANT SELECT,INSERT,UPDATE ON app_ops.governance_receipts TO {roles['core_maintenance']}"
    )
    # 恢复重放以 FOR UPDATE 锁住发布状态；只授状态列，不能改写实例或代次身份。
    statements.append(f"GRANT UPDATE(state) ON app_ops.database_identity TO {roles['core_maintenance']}")
    statements.append(f"GRANT SELECT ON ALL TABLES IN SCHEMA app_ops TO {roles['backup']}")
    return tuple(statements)


async def grant_application_roles(
    connection: PostgresTransaction,
    *,
    deployment_kind: Literal["production", "workbench"],
    roles: Mapping[str, str],
) -> None:
    """在显式迁移身份的调用方事务内建立权限；不提交、不自动修复既有实例。"""
    await connection.execute(";\n".join(application_grant_statements(deployment_kind, roles)))


def write_application_role_secrets(
    plan: ApplicationPostgresRolePlan,
    paths: Mapping[str, Path],
    *,
    runtime_uid: int,
    runtime_gid: int,
) -> None:
    """排他生成角色凭据；生产运行 Secret 的文件及父目录权限只从中央部署绑定投影。

    管理角色始终留在 root 私密目录。生产运行目录必须独立且初始为空，在文件写入并持久化后才发布
    中央合同要求的遍历权限；不复制第二份凭据，也不要求操作者在安装后手动修补权限。
    """
    from host_filesystem.durability import fsync_directory
    from host_filesystem.path_safety import has_redirect_path_component

    if (
        os.name != "posix"
        or os.geteuid() != 0
        or set(paths) != set(plan.profiles)
        or len(set(paths.values())) != len(paths)
        or min(runtime_uid, runtime_gid) < 1
    ):
        raise ValueError("postgres_role_secret_install_contract_invalid")
    runtime_bindings: dict[str, DeploymentSecretBinding] = {}
    runtime_parents: dict[Path, DeploymentSecretBinding] = {}
    workbench_runtime_parents: set[Path] = set()
    if plan.deployment_kind == "production":
        runtime_bindings = {
            binding.postgres_profile_role: binding for binding in DEPLOYMENT_SECRET_BINDINGS
            if binding.postgres_profile_role is not None
        }
        if set(runtime_bindings) != {key for key, profile in plan.profiles.items() if profile.purpose == "runtime"}:
            raise ValueError("postgres_runtime_secret_binding_incomplete")
        control_parents = {paths[key].parent for key in paths if key not in runtime_bindings}
        for key, binding in runtime_bindings.items():
            path = paths[key]
            if (path.name != binding.canonical_file_name or path.parent in control_parents
                    or (runtime_uid, runtime_gid) != (binding.owner_uid, binding.owner_gid)):
                raise ValueError("postgres_runtime_secret_binding_mismatch")
            previous = runtime_parents.get(path.parent)
            if previous is not None and (
                previous.parent_owner_uid, previous.parent_owner_gid, previous.parent_mode
            ) != (binding.parent_owner_uid, binding.parent_owner_gid, binding.parent_mode):
                raise ValueError("postgres_runtime_secret_parent_conflict")
            if any(path.parent.iterdir()):
                raise ValueError("postgres_runtime_secret_parent_not_new")
            runtime_parents[path.parent] = binding
    else:
        workbench_runtime_parents = {paths[key].parent for key, profile in plan.profiles.items()
                                     if profile.purpose == "runtime"}
        controls = {paths[key].parent for key, profile in plan.profiles.items() if profile.purpose != "runtime"}
        if workbench_runtime_parents & controls or any(any(parent.iterdir()) for parent in workbench_runtime_parents):
            raise ValueError("postgres_workbench_secret_parent_not_new")
    for path in paths.values():
        if not path.is_absolute() or has_redirect_path_component(path) or path.exists():
            raise ValueError("postgres_role_secret_path_collision")
        info = path.parent.stat()
        if info.st_uid != 0 or info.st_mode & 0o077:
            raise ValueError("postgres_role_secret_parent_not_private")
    for key, profile in plan.profiles.items():
        runtime_binding = runtime_bindings.get(key)
        mode = runtime_binding.mode if runtime_binding is not None else 0o600
        descriptor = os.open(paths[key], os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump({"format": "lyraflock-application-postgres-v1", **asdict(profile)}, stream, sort_keys=True)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            if profile.purpose == "runtime":
                os.fchown(stream.fileno(), runtime_uid, runtime_gid)
                os.fsync(stream.fileno())
        fsync_directory(paths[key].parent)
    for parent, binding in runtime_parents.items():
        descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchown(descriptor, binding.parent_owner_uid, binding.parent_owner_gid)
            os.fchmod(descriptor, binding.parent_mode)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    for parent in workbench_runtime_parents:
        descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # root 保持目录所有权；应用仅可穿越并读取属于自己的 0600 文件。
            os.fchmod(descriptor, 0o711)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def publish_application_governance_key(
    source: Path, *, instance_root: Path, deployment_kind: ApplicationDeploymentKind = "production",
    runtime_uid: int = 10001, runtime_gid: int = 10001, workbench_data_root: Path | None = None,
) -> Path:
    """将本实例 root 治理密钥发布为应用只读 Secret；不生成第二把密钥、不覆盖既有文件。

    管理职责保留 root 私密源，应用职责只获得中央合同指定的只读副本。运行目录须已由角色生成器
    发布；目标路径与部署环境使用同一归属投影，候选不能继承生产的治理密钥。
    """
    from agent_contracts.deployment.application_data import ApplicationDataLayout
    from app.filesystem.private_files import read_private_bytes
    from app.infrastructure.storage.keys import decode_backup_key_material
    from host_filesystem.durability import fsync_directory
    from host_filesystem.path_safety import has_redirect_path_component

    binding = next(item for item in DEPLOYMENT_SECRET_BINDINGS if item.content_kind == "backup_key")
    if deployment_kind == "production":
        if workbench_data_root is not None or (runtime_uid, runtime_gid) != (binding.owner_uid, binding.owner_gid):
            raise ValueError("postgres_governance_publication_identity_invalid")
        target = binding.host_path(instance_root=instance_root)
        parent_identity = (binding.parent_owner_uid, binding.parent_owner_gid, binding.parent_mode)
        mode = binding.mode
    elif deployment_kind == "workbench" and workbench_data_root is not None and min(runtime_uid, runtime_gid) > 0:
        target = ApplicationDataLayout.from_root(workbench_data_root).backup_key_file
        parent_identity, mode = (0, 0, 0o700), 0o600
    else:
        raise ValueError("postgres_governance_publication_identity_invalid")
    if os.name != "posix" or os.geteuid() != 0 or has_redirect_path_component(target):
        raise ValueError("postgres_governance_publication_identity_invalid")
    parent = target.parent.stat()
    if (parent.st_uid, parent.st_gid, stat.S_IMODE(parent.st_mode)) != parent_identity:
        raise ValueError("postgres_governance_publication_parent_invalid")
    content = read_private_bytes(source, purpose="实例治理密钥", max_bytes=4096, expected_owner_uid=0)
    decode_backup_key_material(content)
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fchmod(stream.fileno(), mode)
        os.fchown(stream.fileno(), runtime_uid, runtime_gid)
        os.fsync(stream.fileno())
    fsync_directory(target.parent)
    if deployment_kind == "workbench":
        os.chmod(target.parent, 0o711)
        fsync_directory(target.parent)
    return target


def _run_postgres_install_command(
    *,
    docker_executable: Path,
    operation: Literal["inspect", "version", "start", "cluster-sql", "maintenance-sql"],
    container_name: str = "",
    compose_file: Path | None = None,
    project_name: str = "",
    database_name: str = "postgres",
    sql: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """执行安装闭集 Docker 操作；固定参数、时间预算与 stdin，拒绝外部自由 argv。"""
    from deploy.host_file_security import validate_root_exclusive_directory_chain
    from host_filesystem.path_safety import has_redirect_path_component

    if not docker_executable.is_absolute() or has_redirect_path_component(docker_executable):
        raise ValueError("postgres_install_docker_invalid")
    validate_root_exclusive_directory_chain(docker_executable.parent, set())
    metadata = docker_executable.stat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o022:
        raise ValueError("postgres_install_docker_unprotected")
    command = [str(docker_executable)]
    timeout = 20
    if operation == "version":
        command.extend(("version", "--format", "{{.Server.Version}}"))
    elif operation == "start":
        if (
            compose_file is None
            or not compose_file.is_absolute()
            or has_redirect_path_component(compose_file)
            or re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,127}", project_name) is None
        ):
            raise ValueError("postgres_install_compose_command_invalid")
        command.extend(
            (
                "compose",
                "--file",
                str(compose_file),
                "--project-name",
                project_name,
                "up",
                "--detach",
                "--wait",
                "--wait-timeout",
                "45",
            )
        )
        timeout = 55
    elif operation in {"inspect", "cluster-sql", "maintenance-sql"}:
        if re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,127}", container_name) is None:
            raise ValueError("postgres_install_container_name_invalid")
        if operation == "inspect":
            command.extend(("container", "inspect", container_name))
        else:
            _identifier(database_name)
            if sql is None or len(sql.encode("utf-8")) > 1024 * 1024:
                raise ValueError("postgres_install_sql_input_invalid")
            command.extend(
                (
                    "exec",
                    "-i",
                    container_name,
                    "psql",
                    "-X",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-U",
                    "app_cluster_admin",
                    "-d",
                    database_name,
                )
            )
            timeout = 45 if operation == "cluster-sql" else 20
    else:
        raise ValueError("postgres_install_operation_invalid")
    if operation in {"inspect", "version", "start"} and sql is not None:
        raise ValueError("postgres_install_unexpected_stdin")
    return subprocess.run(command, input=sql, text=True, capture_output=True, timeout=timeout, check=False)


def provision_registered_roles(
    plan: ApplicationPostgresRolePlan,
    *,
    resources_manifest: Path,
    container_name: str,
    docker_executable: Path,
    profile_paths: Mapping[str, Path],
    runtime_uid: int,
    runtime_gid: int,
) -> None:
    """只给清单登记的新独立 PG 容器创建角色和库；Secret 通过 stdin，永不进入 argv 或异常。"""
    from app.filesystem.private_files import read_private_bytes

    if not docker_executable.is_absolute() or re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,127}", container_name) is None:
        raise ValueError("postgres_role_provision_command_invalid")
    registry = json.loads(read_private_bytes(resources_manifest, purpose="应用 PostgreSQL 资源清单"))
    instance_id = plan.profiles["migration"].instance_id
    if registry.get("instance_id") != instance_id or container_name not in registry.get("containers", ()):
        raise ValueError("postgres_role_provision_resource_unregistered")
    inspected = _run_postgres_install_command(
        docker_executable=docker_executable,
        operation="inspect",
        container_name=container_name,
    )
    try:
        items = json.loads(inspected.stdout)
        if (
            inspected.returncode != 0
            or not isinstance(items, list)
            or len(items) != 1
            or items[0]["Config"]["Labels"].get("lyraflock.application.instance") != instance_id
            or items[0]["Config"]["Labels"].get("lyraflock.application.database")
            != plan.profiles["migration"].database_id
        ):
            raise ValueError("postgres_role_provision_container_identity_mismatch")
    except (ValueError, KeyError, TypeError):
        raise ValueError("postgres_role_provision_container_identity_mismatch") from None
    write_application_role_secrets(plan, profile_paths, runtime_uid=runtime_uid, runtime_gid=runtime_gid)
    result = _run_postgres_install_command(
        docker_executable=docker_executable,
        operation="cluster-sql",
        container_name=container_name,
        sql=";\n".join(plan.cluster_statements) + ";\n",
    )
    if result.returncode:
        raise RuntimeError("postgres_role_provision_failed_secrets_preserved")
    maintenance = [plan.roles[key]
                   for key, (_domain, purpose) in application_role_contracts(plan.deployment_kind).items()
                   if purpose == "maintenance"]
    privileges = _run_postgres_install_command(
        docker_executable=docker_executable,
        operation="maintenance-sql",
        container_name=container_name,
        database_name=plan.database_name,
        sql="GRANT EXECUTE ON FUNCTION pg_catalog.pg_switch_wal() TO " + ",".join(maintenance) + ";\n",
    )
    if privileges.returncode:
        raise RuntimeError("postgres_role_maintenance_grant_failed_secrets_preserved")


async def inspect_backup_capacity(binding_file: Path) -> dict[str, object]:
    """核验真实数据库体积和已登记各卷；按有界备份上限预留。"""
    from deploy.application_postgres import load_application_postgres_binding
    from scripts.postgres_backup.config import load_binding

    application = load_application_postgres_binding(binding_file)
    if application.backup_binding is None:
        raise ValueError("postgres_backup_disabled")
    backup = load_binding(application.backup_binding)
    if backup.instance_id != application.instance_id:
        raise ValueError("postgres_backup_instance_mismatch")
    profile = load_postgres_profile(application.profiles["core_reader"])
    if (profile.purpose != "read_only" or profile.domain != "app_core"
            or profile.instance_id != application.instance_id or profile.database_id != application.database_id
            or profile.storage_generation != application.storage_generation):
        raise ValueError("postgres_backup_reader_identity_mismatch")
    async with PostgresDatabase(profile) as database, database.transaction(read_only=True) as connection:
        row = await connection.fetch_one("SELECT pg_database_size(current_database()) AS size")
        if row is None or type(row["size"]) is not int:
            raise ValueError("postgres_backup_database_size_unavailable")
        database_bytes = row["size"]
    budget = backup.maximum_plaintext_bytes
    if database_bytes > budget:
        raise ValueError("postgres_backup_plaintext_budget_insufficient")
    # 同卷同时占用必须求和；workspace 容纳明文与密文，恢复卷容纳恢复后的索引和 WAL。
    requirements: dict[int, tuple[Path, int]] = {}
    for root, required in (
        (backup.workspace_root, budget * 2),
        (backup.destination.root, budget),
        (backup.restore.root, budget * 2),
    ):
        device = root.stat().st_dev
        previous = requirements.get(device, (root, 0))[1]
        requirements[device] = (root, previous + required)
    if any(shutil.disk_usage(root).free < required for root, required in requirements.values()):
        raise ValueError("postgres_backup_capacity_insufficient")
    return {
        "schema": "lyraflockPostgresBackupCapacity/v1",
        "instance_id": application.instance_id,
        "database_id": application.database_id,
        "storage_generation": application.storage_generation,
        "database_bytes": database_bytes,
        "maximum_plaintext_bytes": budget,
        "sufficient": True,
    }


def main() -> int:
    """宿主显式资源配置只读容量入口；用法错误不回显输入，执行失败仅输出稳定分类。"""
    parser = OperationsArgumentParser()
    parser.add_argument("--binding", type=Path, required=True)
    parser.add_argument("command", choices=("inspect-capacity",))
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(inspect_backup_capacity(args.binding)), sort_keys=True))
        return 0
    except (OSError, ValueError, RuntimeError):
        print('{"error":"POSTGRES_BACKUP_CAPACITY_FAILED"}', file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
