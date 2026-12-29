"""使用专用迁移身份原子安装应用 Schema；运行账号没有此入口的权限。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from agent_contracts.deployment.postgres_catalog import UNMANAGED_DATABASE_OBJECTS_SQL
from agent_contracts.deployment.postgres_roles import application_domains
from app.infrastructure.postgres.catalog import catalog_fingerprint
from app.infrastructure.postgres.connection import PostgresTransaction, open_installation_transaction
from app.infrastructure.postgres.contracts import PostgresDomain, PostgresError, PostgresProfile, utc_microseconds
from app.infrastructure.postgres.descriptions import sync_application_descriptions


@dataclass(frozen=True, slots=True)
class PostgresSchemaBundle:
    """一个职责域的精确结构与初始化控制行，不承载业务历史数据。

    初始化回调的持久语义属于该域版本，结构原文由 fingerprint 独立绑定。
    """

    domain: PostgresDomain
    version: int
    fingerprint: str
    ddl: tuple[str, ...]
    initialize: Callable[[PostgresTransaction], Awaitable[None]] | None = None


async def install_database(
    profile: PostgresProfile,
    *,
    deployment_kind: Literal["production", "workbench"],
    bundles: Sequence[PostgresSchemaBundle],
    finalize: Callable[[PostgresTransaction], Awaitable[None]] | None = None,
) -> None:
    """在同一事务内建立结构、说明及调用方授权；非空目标在执行任何安装 DDL 之前拒绝。"""
    expected = set(application_domains(deployment_kind))
    if {bundle.domain for bundle in bundles} != expected or len(bundles) != len(expected):
        raise ValueError("应用数据库职责域不完整或重复")
    now = utc_microseconds(datetime.now(UTC))
    async with open_installation_transaction(profile) as connection:
        await connection.lock("app_ops_installation", profile.database_id)
        # 目标数据库不得带入其他模式或旧的默认授权。所有检查都在安装锁内、首次写入之前完成。
        existing = await connection.fetch_one(
            """
            SELECT 'schema' WHERE EXISTS (
                SELECT FROM pg_catalog.pg_namespace
                WHERE nspname NOT IN ('information_schema', 'public') AND nspname !~ '^pg_'
            )
            UNION ALL SELECT 'default_acl' WHERE EXISTS (SELECT FROM pg_catalog.pg_default_acl)
            UNION ALL
            """ + UNMANAGED_DATABASE_OBJECTS_SQL
        )
        if existing is not None:
            raise PostgresError("postgres_installation_already_exists")
        for domain in sorted(expected):
            # domain 仅来自上面的固定闭集，不接受用户 SQL 或自由标识符。
            await connection.execute(f"CREATE SCHEMA {domain}")
            await connection.execute(f"REVOKE ALL ON SCHEMA {domain} FROM PUBLIC")
        for bundle in bundles:
            await connection.execute(f"SET LOCAL search_path = {bundle.domain}, app_ops, pg_catalog")
            if bundle.ddl:
                await connection.execute(";\n".join(bundle.ddl))
            if bundle.initialize is not None:
                await bundle.initialize(connection)
            if bundle.domain == "app_ops":
                await connection.execute(
                    "INSERT INTO app_ops.database_identity "
                    "(singleton,instance_id,database_id,storage_generation,deployment_kind,state,created_at_us) "
                    "VALUES (1,%s,%s,%s,%s,'unpublished',%s)",
                    (profile.instance_id, profile.database_id, profile.storage_generation, deployment_kind, now),
                )
            await connection.execute(
                "INSERT INTO app_ops.schema_versions VALUES (%s,%s,%s,%s,%s)",
                (bundle.domain, bundle.version, bundle.fingerprint, profile.storage_generation, now),
            )
        if finalize is not None:
            await finalize(connection)
        for bundle in bundles:
            await connection.execute(f"SET LOCAL search_path = {bundle.domain}, app_ops, pg_catalog")
            await connection.execute(
                "INSERT INTO app_ops.schema_catalog VALUES (%s,%s)",
                (bundle.domain, await catalog_fingerprint(connection, bundle.domain)),
            )
        for bundle in bundles:
            await sync_application_descriptions(
                connection, profile=profile, domain=bundle.domain, version=bundle.version,
                fingerprint=bundle.fingerprint, apply=True,
            )
