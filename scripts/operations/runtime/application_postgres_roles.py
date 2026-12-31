"""从统一职责合同生成新集群的登录角色和授权语句，不依赖宿主工具或 Docker。"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from agent_contracts.deployment.postgres_roles import (
    application_domains,
    application_role_contracts,
    application_runtime_domains,
)
from app.infrastructure.postgres import PostgresProfile, PostgresTransaction

_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,62}")


def _identifier(value: str) -> str:
    """只允许安装器生成的非引号标识符，不能把外部文本拼进 SQL。"""
    if not _IDENTIFIER.fullmatch(value):
        raise ValueError("应用 PostgreSQL 标识符非法")
    return value


@dataclass(frozen=True, slots=True)
class ApplicationPostgresRolePlan:
    """私密规划只由安装作业持有；SQL 和 profile 均禁止进入日志。"""

    deployment_kind: Literal["production", "workbench"]
    database_name: str
    roles: Mapping[str, str]
    profiles: Mapping[str, PostgresProfile] = field(repr=False)
    role_statements: tuple[str, ...] = field(repr=False)

    @property
    def maintenance_roles(self) -> tuple[str, ...]:
        """检查点成员资格与切换 WAL 的权限使用同一组维护角色。"""
        return tuple(p.user for p in self.profiles.values() if p.purpose == "maintenance")

    @property
    def wal_switch_grant(self) -> str:
        """只在已建成的应用库中执行。"""
        return "GRANT EXECUTE ON FUNCTION pg_catalog.pg_switch_wal() TO " + ",".join(self.maintenance_roles)

    @property
    def database_grants(self) -> tuple[str, ...]:
        """建库成功后，授予专用库访问权限和维护职责。"""
        return (
            *database_access_statements(self.database_name, self.roles.values()),
            *(f"GRANT pg_checkpoint TO {role}" for role in self.maintenance_roles),
        )

    @property
    def cluster_statements(self) -> tuple[str, ...]:
        """宿主安装器沿用原执行顺序，分阶段安装器可单独提交建库前后的事务。"""
        return (
            *self.role_statements, f"CREATE DATABASE {self.database_name} OWNER {self.roles['migration']}",
            *self.database_grants,
        )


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
    saved_passwords: Mapping[str, str] | None = None,
) -> ApplicationPostgresRolePlan:
    """为专属实例生成全部角色；中断续作只接受原安装意图中完整且互异的随机口令。"""
    _identifier(database_name)
    prefix = "app_" + hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:12]
    contracts = application_role_contracts(deployment_kind)
    if saved_passwords is not None and (
        set(saved_passwords) != set(contracts)
        or any(not isinstance(value, str) for value in saved_passwords.values())
        or len(set(saved_passwords.values())) != len(contracts)
    ):
        raise ValueError("postgres_install_saved_passwords_invalid")
    roles: dict[str, str] = {}
    profiles: dict[str, PostgresProfile] = {}
    statements: list[str] = []
    for key, (domain, purpose) in contracts.items():
        role = _identifier(f"{prefix}_{key}")
        password = secrets.token_urlsafe(48) if saved_passwords is None else saved_passwords[key]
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
