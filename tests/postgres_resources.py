"""区分测试数据库与独占集群，核对拓扑、真实集群身份和物理数据目录。"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from agent_contracts.deployment.postgres_roles import application_role_contracts
from app.filesystem.private_files import read_private_text
from app.infrastructure.postgres import PostgresProfile, load_postgres_profile
from app.infrastructure.postgres.connection import open_installation_transaction

PostgresTestScope = Literal["database", "exclusive_cluster"]
TEST_CLUSTER_ADMIN = "app_cluster_admin"


def cluster_identity_grant(migration_role: str) -> str:
    """测试迁移角色读取控制文件标识所需的函数权限。"""
    return f"GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO {migration_role}"


@dataclass(frozen=True, slots=True)
class PostgresTestResource:
    """不可变职责绑定；普通数据库不交付 PGDATA，物理测试必须另选独占资源。"""

    scope: PostgresTestScope
    profiles: tuple[tuple[str, PostgresProfile], ...]
    profile_files: tuple[tuple[str, Path], ...]
    system_identifier: str
    pgdata: Path | None = None
    backup_tools_file: Path | None = None
    template_container: str | None = None


def run_postgres_docker(docker: str, *arguments: str, sql: str | None = None, timeout: int = 60) -> str:
    """执行测试资源的容器命令，错误不携带 SQL、连接材料或服务端回显。"""
    result = subprocess.run(
        (docker, *arguments), input=sql, text=True, encoding="utf-8", capture_output=True, timeout=timeout,
    )
    if result.returncode:
        state = re.search(r"^(?:ERROR|FATAL|PANIC):\s+([A-Z0-9]{5})\s*$", result.stderr, re.MULTILINE)
        detail = f"，SQLSTATE {state[1]}" if state else ""
        raise RuntimeError(f"CI PostgreSQL 命令失败：{arguments[0]}，退出码 {result.returncode}{detail}")
    return result.stdout.strip()


def _path(value: object) -> Path:
    """测试资源只能显式绑定已有规范绝对路径，不从运行实例自动发现。"""
    if not isinstance(value, str):
        raise ValueError("postgres_test_resource_path_invalid")
    path = Path(value)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("postgres_test_resource_path_invalid")
    return path


def _resource(value: object, scope: PostgresTestScope) -> PostgresTestResource:
    """解析单一用途的职责及路径，拒绝把普通数据库标成隐式集群资源。"""
    fields = {"profiles", "system_identifier"}
    container = None
    if scope == "exclusive_cluster":
        fields |= {"pgdata_volume", "backup_tools_file"}
    elif isinstance(value, dict) and "template_container" in value:
        fields.add("template_container")
        container = value["template_container"]
        if not isinstance(container, str) or not re.fullmatch(r"[0-9a-f]{64}", container):
            raise ValueError("postgres_test_template_container_invalid")
    if not isinstance(value, dict) or set(value) != fields or not isinstance(value["profiles"], dict):
        raise ValueError("postgres_test_resource_fields_invalid")
    system_identifier = value["system_identifier"]
    if not isinstance(system_identifier, str) or re.fullmatch(r"[1-9][0-9]{0,19}", system_identifier) is None:
        raise ValueError("postgres_test_cluster_identity_invalid")
    contracts = application_role_contracts("workbench")
    required = {"admin" if key == "migration" else key for key in contracts}
    if set(value["profiles"]) != required:
        raise ValueError("postgres_test_profiles_incomplete")
    paths = {name: _path(path) for name, path in value["profiles"].items()}
    profiles = {name: load_postgres_profile(path) for name, path in paths.items()}
    admin = profiles["admin"]
    if not admin.dbname.endswith("_test") or admin.storage_generation != "generation_postgres_test":
        raise ValueError("postgres_test_instance_identity_invalid")
    identities = {(p.instance_id, p.database_id, p.storage_generation, p.dbname,
                   p.host, p.hostaddr, p.port, p.sslmode) for p in profiles.values()}
    if len(identities) != 1:
        raise ValueError("postgres_test_profiles_identity_mismatch")
    if len({profile.user for profile in profiles.values()}) != len(profiles):
        raise ValueError("postgres_test_roles_not_unique")
    for key, contract in contracts.items():
        profile = profiles["admin" if key == "migration" else key]
        if (profile.domain, profile.purpose) != contract:
            raise ValueError("postgres_test_role_binding_invalid")
    pgdata = _path(value["pgdata_volume"]) if scope == "exclusive_cluster" else None
    if pgdata is not None and not pgdata.is_dir():
        raise ValueError("postgres_test_resource_directory_invalid")
    tools = value.get("backup_tools_file")
    return PostgresTestResource(scope, tuple(profiles.items()), tuple(paths.items()),
                                system_identifier, pgdata, None if tools is None else _path(tools), container)


def load_postgres_test_resources(path: Path) -> dict[tuple[PostgresTestScope, str], PostgresTestResource]:
    """一次读取私密 v2 绑定；数据库可共用集群，独占集群不得与任一 worker 或用途重叠。"""
    document = json.loads(read_private_text(path, purpose="PostgreSQL 测试资源清单"))
    if (not isinstance(document, dict) or set(document) != {"format", "resources"}
            or document["format"] != "lyraflock-postgres-tests-v2" or not isinstance(document["resources"], dict)
            or not document["resources"] or set(document["resources"]) - {"database", "exclusive_cluster"}):
        raise ValueError("postgres_test_resource_manifest_invalid")
    resources: dict[tuple[PostgresTestScope, str], PostgresTestResource] = {}
    for scope in ("database", "exclusive_cluster"):
        workers = document["resources"].get(scope, {})
        if not isinstance(workers, dict):
            raise ValueError("postgres_test_workers_invalid")
        for worker, value in workers.items():
            if not isinstance(worker, str) or re.fullmatch(r"main|gw[0-9]+", worker) is None:
                raise ValueError("postgres_test_worker_invalid")
            resources[(scope, worker)] = _resource(value, scope)
    validate_resource_topology(tuple(resources.values()))
    return resources


def validate_resource_topology(resources: tuple[PostgresTestResource, ...]) -> None:
    """按真实集群标识和端点双重拒绝共享独占资源；不同数据库允许共享普通测试集群。"""
    for index, current in enumerate(resources):
        current_admin = dict(current.profiles)["admin"]
        for previous in resources[:index]:
            previous_admin = dict(previous.profiles)["admin"]
            same_endpoint = ((current_admin.hostaddr or current_admin.host, current_admin.port)
                             == (previous_admin.hostaddr or previous_admin.host, previous_admin.port))
            same_cluster = current.system_identifier == previous.system_identifier
            if same_endpoint and not same_cluster:
                raise ValueError("postgres_test_endpoint_identity_conflict")
            if same_cluster and (
                current.scope == "exclusive_cluster" or previous.scope == "exclusive_cluster"
                or current_admin.dbname == previous_admin.dbname
            ):
                raise ValueError("postgres_test_resources_overlap")
            if current.pgdata is not None and current.pgdata == previous.pgdata:
                raise ValueError("postgres_test_resources_overlap")


async def preflight_postgres_test_resource(resource: PostgresTestResource) -> None:
    """仅查询元数据，在任何 Schema 重建前核实际集群；物理用例再核独占性及 PGDATA 原头。"""
    admin = dict(resource.profiles)["admin"]
    async with open_installation_transaction(admin) as transaction:
        system = await transaction.fetch_one(
            "SELECT system_identifier::text AS system_identifier, pg_control_version "
            "FROM pg_catalog.pg_control_system()"
        )
        if system is None or system["system_identifier"] != resource.system_identifier:
            raise ValueError("postgres_test_live_cluster_identity_mismatch")
        if resource.scope == "database":
            return
        databases = await transaction.fetch_all("SELECT datname FROM pg_catalog.pg_database WHERE NOT datistemplate")
        if {row["datname"] for row in databases} != {"postgres", admin.dbname}:
            raise ValueError("postgres_test_cluster_not_exclusive")
        sessions = await transaction.fetch_one(
            "SELECT count(*) AS count FROM pg_catalog.pg_stat_activity "
            "WHERE backend_type='client backend' AND pid<>pg_backend_pid()"
        )
        if sessions is None or sessions["count"]:
            raise ValueError("postgres_test_cluster_has_other_sessions")
    if resource.pgdata is None:
        raise ValueError("postgres_test_pgdata_required")
    control = resource.pgdata / "global/pg_control"
    if control.resolve(strict=True) != control:
        raise ValueError("postgres_test_pgdata_identity_mismatch")
    with control.open("rb") as stream:
        header = stream.read(12)
    # PostgreSQL 的 pg_control.h 固定前 8 字节为 uint64 system_identifier，随后为 uint32 控制格式版本。
    # 只读不随运行变化的头部；同时比较两项，错误目录和异字节序均不能通过。
    if (len(header) != 12 or str(int.from_bytes(header[:8], sys.byteorder)) != resource.system_identifier
            or int.from_bytes(header[8:], sys.byteorder) != system["pg_control_version"]):
        raise ValueError("postgres_test_pgdata_identity_mismatch")
