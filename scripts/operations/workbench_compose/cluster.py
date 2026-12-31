"""单机容器独立集群的首次登记、分权及中断对账。只接受既有安装器生成的角色计划。"""

from __future__ import annotations

import os
import secrets
from dataclasses import asdict, replace
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from agent_contracts.deployment.postgres_roles import application_runtime_domains
from agent_contracts.deployment.runtime_layout import RUNTIME_UID
from agent_contracts.deployment.storage.generation import canonical_storage_generation_json_bytes
from agent_contracts.foundation.strict_json import loads_strict_json
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.filesystem.atomic_publish import publish_file_no_replace
from app.infrastructure.postgres import PostgresTransaction, parse_postgres_profile
from app.infrastructure.postgres.connection import open_installation_transaction, open_workbench_cluster
from host_filesystem.file_identity import read_exact_regular_file_v1
from safe_upstream.compose_database import resolve_database_address
from scripts.operations.runtime.application_postgres_roles import ApplicationPostgresRolePlan, plan_application_roles

CONTROL = Path("/control")
SECRETS = Path("/run/lyraflock/secrets")
WEB_UID = RUNTIME_UID
_PLAN = CONTROL / "roles.json"
_CLUSTER = CONTROL / "cluster.json"


def read_secret(path: Path, *, owner: int = 0) -> bytes:
    """从已核验的控制目录或运行目录读取指定身份独占的普通文件。"""
    return read_exact_regular_file_v1(path, owner_uid=owner, owner_gid=owner, mode=0o600, maximum_bytes=65536)


def _require_guard_binding(system_id: str) -> None:
    """首次写入和恢复时都比对入口用 pg_controldata 从实际数据库卷取得的物理标识。"""
    observed = read_exact_regular_file_v1(
        Path("/run/lyfk-locks/cluster"), owner_uid=0, owner_gid=0, mode=0o444, maximum_bytes=21,
    )
    if observed != (system_id + "\n").encode("ascii"):
        raise ValueError("standalone_guard_cluster_mismatch")


def publish(path: Path, data: bytes, *, owner: int = 0, mode: int = 0o600) -> None:
    """先完成权限和持久化，再发布新文件；中断后不覆盖已提交的凭据或回执。"""
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(12)}.partial")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchown(stream.fileno(), owner, owner)
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        publish_file_no_replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class ClusterIntent(BaseModel):
    """在首次写入集群前冻结身份和独立口令。绝不从外部文件装载 SQL。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    instance_id: str
    database_id: str
    storage_generation: str
    system_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    reference: str = Field(pattern=r"^[a-f0-9]{64}$")
    initial_address: str
    passwords: dict[str, str] = Field(repr=False)

    def proof(self, phase: str) -> bytes:
        """回执只标识所属安装、物理库和逻辑代次，不能反推出数据库角色口令。"""
        return canonical_storage_generation_json_bytes({
            "phase": phase, **self.model_dump(exclude={"passwords", "initial_address"}),
        })


def role_plan(
    config: OciWorkbenchConfiguration, address: str, intent: ClusterIntent | None,
) -> ApplicationPostgresRolePlan:
    """每次使用新解析的地址和相同 TLS 身份。只在全新登记时生成职责口令。"""
    if intent is not None and (intent.instance_id, intent.database_id, intent.storage_generation) != (
        config.storage_instance_id, config.database_id, config.storage_generation,
    ):
        raise ValueError("standalone_cluster_binding_mismatch")
    return plan_application_roles(
        deployment_kind="workbench", instance_id=config.storage_instance_id,
        database_id=config.database_id, storage_generation=config.storage_generation,
        host="db", hostaddr=address, port=5432, database_name="lyraflock", sslmode="verify-full",
        sslrootcert="/run/lyraflock/db-ca.crt", saved_passwords=intent.passwords if intent else None,
    )


def runtime_profiles(plan: ApplicationPostgresRolePlan, intent: ClusterIntent, *, initializing: bool) -> None:
    """只投影运行角色；换址只影响内存连接，既有文件仍须与首装计划逐项相符。"""
    for domain in application_runtime_domains("workbench"):
        profile = replace(plan.profiles[domain], hostaddr=intent.initial_address)
        path = SECRETS / (domain + "_postgres")
        if initializing and not path.exists():
            raw = canonical_storage_generation_json_bytes({"format": "lyraflock-application-postgres-v1",
                                                           **asdict(profile)})
            publish(path, raw, owner=WEB_UID)
        if parse_postgres_profile(read_secret(path, owner=WEB_UID)) != profile:
            raise ValueError("standalone_runtime_profile_mismatch")


async def _inventory(
    tx: PostgresTransaction, plan: ApplicationPostgresRolePlan, reference: str | None,
) -> tuple[bool, bool]:
    """确认集群为空或只含本次事务的整组角色与其专属库，返回角色、数据库是否存在。"""
    roles = await tx.fetch_all(
        "SELECT rolname, shobj_description(oid,'pg_authid') AS marker, rolreplication, "
        "(rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR NOT rolcanlogin) AS invalid "
        "FROM pg_roles WHERE rolname !~ '^pg_' AND rolname <> 'postgres'"
    )
    databases = await tx.fetch_all(
        "SELECT datname, pg_get_userbyid(datdba) AS owner FROM pg_database "
        "WHERE datname NOT IN ('postgres','template0','template1')"
    )
    if not roles and not databases:
        return False, False
    if (
        reference is None or {row["rolname"] for row in roles} != set(plan.roles.values())
        or any(row["invalid"] or row["rolreplication"] != (row["rolname"] == plan.roles["backup"])
               or row["marker"] != reference for row in roles)
        or databases and databases != [{"datname": plan.database_name, "owner": plan.roles["migration"]}]
    ):
        raise ValueError("standalone_cluster_not_owned")
    return True, bool(databases)


async def _provision(plan: ApplicationPostgresRolePlan, intent: ClusterIntent, password: str) -> None:
    """建角色和归属注记同事务提交。建库须单独提交，结果未知时仅按重读的系统目录续作。"""
    profile = plan.profiles["migration"]
    commands = plan.cluster_statements
    split = commands.index(f"CREATE DATABASE {plan.database_name} OWNER {profile.user}")
    async with open_workbench_cluster(profile, owner_password=password, system_id=intent.system_id) as (_, tx):
        roles, database = await _inventory(tx, plan, intent.reference)
        if not roles:
            for statement in commands[:split]:
                await tx.execute(statement)
            # 角色名由白名单规划器生成，注记是安装意图的随机十六进制标识。
            for role in plan.roles.values():
                await tx.execute(f"COMMENT ON ROLE {role} IS '{intent.reference}'")
    async with open_workbench_cluster(
        profile, owner_password=password, system_id=intent.system_id, create_database=not database,
    ) as (_, tx):
        if await _inventory(tx, plan, intent.reference) != (True, True):
            raise ValueError("standalone_cluster_incomplete")
        for statement in commands[split + 1:]:
            await tx.execute(statement)
    async with open_workbench_cluster(
        profile, owner_password=password, system_id=intent.system_id, application_database=True,
    ) as (_, tx):
        maintenance = ",".join(p.user for p in plan.profiles.values() if p.purpose == "maintenance")
        await tx.execute(f"GRANT EXECUTE ON FUNCTION pg_catalog.pg_switch_wal() TO {maintenance}")
        await tx.execute(f"GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO {profile.user}")


async def _verify_cluster(plan: ApplicationPostgresRolePlan, intent: ClusterIntent) -> None:
    """收回引导连接后用迁移角色核对物理标识、数据库归属和职责集合。"""
    async with open_installation_transaction(plan.profiles["migration"]) as tx:
        row = await tx.fetch_one("SELECT system_identifier::text AS id FROM pg_catalog.pg_control_system()")
        if row is None or row["id"] != intent.system_id:
            raise ValueError("standalone_database_system_changed")
        if await _inventory(tx, plan, intent.reference) != (True, True):
            raise ValueError("standalone_cluster_incomplete")
        memberships = await tx.fetch_all(
            "SELECT r.rolname, pg_get_userbyid(m.roleid) AS member_of FROM pg_roles r "
            "JOIN pg_auth_members m ON m.member=r.oid WHERE r.rolname=ANY(%s)", (list(plan.roles.values()),),
        )
        expected = {(p.user, "pg_checkpoint") for p in plan.profiles.values() if p.purpose == "maintenance"}
        if {(r["rolname"], r["member_of"]) for r in memberships} != expected:
            raise ValueError("standalone_cluster_membership_mismatch")


async def cluster(
    config: OciWorkbenchConfiguration, *, initializing: bool,
) -> tuple[ClusterIntent, ApplicationPostgresRolePlan]:
    """按物理身份登记本次集群；只读核验和已完成的重试均不接触超级用户凭据。"""
    address = resolve_database_address()
    if initializing and not _PLAN.exists():
        if _CLUSTER.exists() or (CONTROL / "generation").exists():
            raise ValueError("standalone_cluster_plan_missing")
        plan = role_plan(config, address, None)
        password = read_secret(Path("/db-access/owner")).decode("ascii")
        async with open_workbench_cluster(plan.profiles["migration"], owner_password=password) as (system_id, tx):
            _require_guard_binding(system_id)
            await _inventory(tx, plan, None)
        intent = ClusterIntent(
            instance_id=config.storage_instance_id, database_id=config.database_id,
            storage_generation=config.storage_generation, system_id=system_id, reference=secrets.token_hex(32),
            initial_address=address, passwords={name: p.password for name, p in plan.profiles.items()},
        )
        publish(_PLAN, intent.model_dump_json().encode())
    intent = ClusterIntent.model_validate(loads_strict_json(read_secret(_PLAN).decode("utf-8")))
    _require_guard_binding(intent.system_id)
    plan = role_plan(config, address, intent)
    pending = initializing and not _CLUSTER.exists()
    if pending:
        if (CONTROL / "generation").exists():
            raise ValueError("standalone_cluster_receipt_missing")
        await _provision(plan, intent, read_secret(Path("/db-access/owner")).decode("ascii"))
    await _verify_cluster(plan, intent)
    if pending:
        publish(_CLUSTER, intent.proof("cluster"))
    if read_secret(_CLUSTER) != intent.proof("cluster"):
        raise ValueError("standalone_cluster_receipt_mismatch")
    runtime_profiles(plan, intent, initializing=initializing)
    return intent, plan


async def _owner_login(plan: ApplicationPostgresRolePlan, intent: ClusterIntent) -> bool:
    """在迁移连接重读超级用户登录状态，遇到身份变化时不能推断为已收回权限。"""
    async with open_installation_transaction(plan.profiles["migration"]) as tx:
        row = await tx.fetch_one(
            "SELECT r.rolcanlogin, p.system_identifier::text AS id FROM pg_catalog.pg_roles r "
            "CROSS JOIN pg_catalog.pg_control_system() p WHERE r.rolname='postgres' AND r.rolsuper"
        )
    if row is None or row["id"] != intent.system_id or type(row["rolcanlogin"]) is not bool:
        raise ValueError("standalone_cluster_owner_unproven")
    return bool(row["rolcanlogin"])


async def seal_owner() -> None:
    """只在工作台安装回执已核实后封闭集群引导身份；中断重试优先回读，不重复请求已禁用的登录。"""
    intent, plan = await cluster(OciWorkbenchConfiguration.load(), initializing=False)
    if read_secret(CONTROL / "database.json") != intent.proof("database"):
        raise ValueError("standalone_database_receipt_mismatch")
    if not await _owner_login(plan, intent):
        return
    async with open_workbench_cluster(
        plan.profiles["migration"], owner_password=read_secret(Path("/db-access/owner")).decode("ascii"),
        system_id=intent.system_id,
    ) as (_, tx):
        await tx.execute("ALTER ROLE postgres NOLOGIN")
    if await _owner_login(plan, intent):
        raise ValueError("standalone_cluster_owner_still_enabled")
