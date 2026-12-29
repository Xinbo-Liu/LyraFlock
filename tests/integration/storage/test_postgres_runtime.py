"""在 PostgreSQL 上验证连接身份、业务与迁移事务回滚、锁竞争和角色权限。"""

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from uuid import uuid4

import pytest

from agent_contracts.deployment.postgres_roles import application_domains, application_role_contracts
from app.infrastructure.postgres import (
    PostgresDatabase,
    PostgresError,
    PostgresTransaction,
    PostgresUnavailableError,
    migration,
)
from app.infrastructure.postgres.connection import open_installation_transaction
from app.infrastructure.postgres.migration import install_database
from scripts.operations.application_schema import application_schema_bundles
from scripts.operations.runtime.application_postgres import grant_application_roles
from tests.postgres_resources import PostgresTestResource
from tests.postgres_test_support import _postgres_event_loop_policy


def test_postgres_identity_and_domain_permissions(
    postgres_core_database: PostgresDatabase, postgres_identity_database: PostgresDatabase,
) -> None:
    """两个运行身份能读取自己的结构，不能修改另一个职责域。"""
    async def scenario() -> None:
        await postgres_core_database.astart()
        await postgres_identity_database.astart()
        try:
            async with postgres_core_database.transaction() as connection:
                row = await connection.fetch_one("SELECT count(*) AS count FROM app_core.conversations")
                assert row is not None and row["count"] == 0
            async with postgres_identity_database.transaction() as connection:
                assert await connection.fetch_one("SELECT count(*) AS n FROM wb_identity.account") == {"n": 0}
            with pytest.raises(PostgresError) as rejected:
                async with postgres_core_database.transaction() as connection:
                    await connection.execute("DELETE FROM wb_identity.account")
            assert rejected.value.sqlstate == "42501"
            with pytest.raises(PostgresError) as rejected:
                async with postgres_identity_database.transaction() as connection:
                    await connection.execute("DELETE FROM app_core.conversations")
            assert rejected.value.sqlstate == "42501"
            with pytest.raises(PostgresError) as rejected:
                async with postgres_core_database.transaction() as connection:
                    await connection.execute("CREATE TABLE app_core.forbidden_runtime_ddl (id INTEGER)")
            assert rejected.value.sqlstate == "42501"
        finally:
            await postgres_identity_database.aclose()
            await postgres_core_database.aclose()
    asyncio.run(scenario())


def test_real_transaction_rolls_back_all_writes(postgres_admin_database: PostgresDatabase) -> None:
    """中途业务异常不留下前一条写入，正常事务退出才可见提交结果。"""
    async def scenario() -> None:
        await postgres_admin_database.astart()
        try:
            with pytest.raises(ValueError, match="synthetic_business_failure"):
                async with postgres_admin_database.transaction() as connection:
                    await connection.execute("UPDATE app_ops.capacity_sample SET disk_free_bytes=0 WHERE singleton=1")
                    raise ValueError("synthetic_business_failure")
            async with postgres_admin_database.transaction() as connection:
                row = await connection.fetch_one(
                    "SELECT disk_free_bytes FROM app_ops.capacity_sample WHERE singleton=1"
                )
                assert row is not None and row["disk_free_bytes"] > 0
            assert not connection.in_transaction
            with pytest.raises(PostgresError, match="transaction_closed"):
                await connection.fetch_one("SELECT 1")
        finally:
            await postgres_admin_database.aclose()
    asyncio.run(scenario())


def test_database_roles_have_complete_schema_identities_without_physical_cluster_control(
    postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    """普通数据库能验证全部角色授权，但真实服务端不得向备份、迁移或维护角色开放集群控制。"""
    async def scenario() -> None:
        """只查询当前角色属性和成员关系，不尝试发起实际检查点或复制备份。"""
        profiles = {name: database.profile for name, database in postgres_test_databases.items()}
        async with open_installation_transaction(profiles["admin"]) as transaction:
            backup = await transaction.fetch_one(
                "SELECT rolreplication,rolsuper FROM pg_catalog.pg_roles WHERE rolname=%s",
                (profiles["backup"].user,),
            )
            assert backup == {"rolreplication": False, "rolsuper": False}
            for name in ("admin", "core_maintenance", "upload_maintenance"):
                assert await transaction.fetch_one(
                    "SELECT pg_has_role(%s,'pg_checkpoint','MEMBER') AS allowed", (profiles[name].user,),
                ) == {"allowed": False}
    asyncio.run(scenario())


def test_independent_connections_obey_lock_budget(postgres_core_database: PostgresDatabase) -> None:
    """第二个真实连接等待同键锁超时，其他键仍能完成；超时后连接可复用。"""
    async def scenario() -> None:
        database = postgres_core_database
        await database.astart()
        try:
            async with database.transaction() as held:
                await held.lock("provider_test", "same_key")
                async def contender() -> None:
                    with pytest.raises(PostgresUnavailableError) as rejected:
                        async with database.transaction() as other:
                            await other.lock("provider_test", "same_key")
                    assert rejected.value.sqlstate == "55P03"
                async def independent() -> None:
                    async with database.transaction() as other:
                        await other.lock("provider_test", "another_key")
                        row = await other.fetch_one("SELECT 42 AS answer")
                        assert row is not None and row["answer"] == 42
                await asyncio.gather(contender(), independent())
            async with database.transaction() as connection:
                await connection.lock("provider_test", "same_key")
                assert await connection.fetch_one("SELECT 1 AS healthy") == {"healthy": 1}
        finally:
            await database.aclose()
    asyncio.run(scenario())


def test_only_core_maintenance_can_upsert_governance_receipts(
    postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    """使用正式授权真实提交及覆盖治理高水位，其他身份不能代写，维护也不能改换实例身份。"""
    async def scenario() -> None:
        statement = (
            "INSERT INTO app_ops.governance_receipts(kind,revision,record_digest,observed_at_us) "
            "VALUES('knowledge_revocation',%s,%s,1) ON CONFLICT(kind) DO UPDATE SET "
            "revision=EXCLUDED.revision,record_digest=EXCLUDED.record_digest"
        )
        async with postgres_test_databases["core_maintenance"] as database:
            for revision in (1, 2):
                async with database.transaction() as connection:
                    await connection.execute(statement, (revision, "synthetic-receipt-" + str(revision)))
            async with database.transaction(read_only=True) as connection:
                assert await connection.fetch_one(
                    "SELECT revision,record_digest FROM app_ops.governance_receipts "
                    "WHERE kind='knowledge_revocation'"
                ) == {"revision": 2, "record_digest": "synthetic-receipt-2"}
            for forbidden in (
                "DELETE FROM app_ops.governance_receipts",
                "UPDATE app_ops.database_identity SET instance_id='forbidden-instance'",
            ):
                with pytest.raises(PostgresError) as rejected:
                    async with database.transaction() as connection:
                        await connection.execute(forbidden)
                assert rejected.value.sqlstate == "42501"
        for role in ("app_core", "upload_maintenance"):
            async with postgres_test_databases[role] as database:
                with pytest.raises(PostgresError) as rejected:
                    async with database.transaction() as connection:
                        await connection.execute(statement, (3, "forbidden-receipt"))
                assert rejected.value.sqlstate == "42501"
    asyncio.run(scenario())


@pytest.mark.parametrize(
    "occupied",
    (
        pytest.param("CREATE SCHEMA previous_data", id="unrelated-schema"),
        pytest.param("CREATE SCHEMA app_core", id="partial-installation"),
        pytest.param("CREATE TABLE public.ledger (id integer)", id="table"),
        pytest.param("CREATE FUNCTION public.marker() RETURNS integer LANGUAGE sql AS 'SELECT 1'", id="routine"),
        pytest.param("CREATE TYPE public.status AS ENUM ('new', 'done')", id="type"),
        pytest.param('CREATE COLLATION public.local_sort FROM pg_catalog."C"', id="collation"),
        pytest.param("CREATE TEXT SEARCH DICTIONARY public.words (TEMPLATE = pg_catalog.simple)", id="dictionary"),
        pytest.param("SELECT pg_catalog.lo_from_bytea(0, 'retained'::bytea)", id="large-object"),
        pytest.param("CREATE PUBLICATION existing_feed", id="publication"),
        pytest.param("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC", id="default-privilege"),
    ),
)
def test_installation_requires_empty_database(
    postgres_test_binding: PostgresTestResource, monkeypatch: pytest.MonkeyPatch, occupied: str,
) -> None:
    """在同一真实事务中隔离样本，验证首装在建表和初始化之前拒绝非空目标。"""
    async def scenario() -> None:
        profile = dict(postgres_test_binding.profiles)["admin"]
        schemas = ",".join(application_domains("workbench"))
        reached: list[str] = []

        async def mark_initialization(_transaction: PostgresTransaction) -> None:
            """记录是否已进入任何域的初始化。"""
            reached.append("initialize")

        bundles = tuple(
            replace(bundle, initialize=mark_initialization) for bundle in application_schema_bundles("workbench")
        )
        # 只替换事务的获取方式。用例结束时连同临时样本一起回滚，不给同一测试库的后续用例留下对象。
        with pytest.raises(PostgresError) as failure:
            async with open_installation_transaction(profile) as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {schemas} CASCADE")
                await connection.execute(occupied)
                monkeypatch.setattr(
                    migration, "open_installation_transaction", lambda _profile: nullcontext(connection),
                )
                await install_database(profile, deployment_kind="workbench", bundles=bundles)
                pytest.fail("非空数据库被允许首装")
        assert failure.value.code == "postgres_installation_already_exists"
        assert not reached

    with _postgres_event_loop_policy():
        asyncio.run(scenario())


@pytest.mark.parametrize("failure_phase", ("ddl", "initialization", "authorization"))
def test_migration_transaction_rolls_back_partial_ddl(
    postgres_test_binding: PostgresTestResource, failure_phase: str,
) -> None:
    """结构、初始化或授权失败时，Schema、初始数据与版本登记一并回滚。"""
    async def scenario() -> None:
        profile = dict(postgres_test_binding.profiles)["admin"]
        schemas = list(application_domains("workbench"))
        async with open_installation_transaction(profile) as connection:
            await connection.execute(f"DROP SCHEMA IF EXISTS {','.join(schemas)} CASCADE")
        bundles = application_schema_bundles("workbench")
        core = next(bundle for bundle in bundles if bundle.domain == "app_core")
        split = len(core.ddl) // 2

        async def reject_initialization(connection: PostgresTransaction) -> None:
            """在域结构完成后注入真实 SQL 失败，核验初始化仍属于同一安装事务。"""
            await connection.execute("SELECT 1/0")

        async def reject_authorization(connection: PostgresTransaction) -> None:
            """实际授权引用不存在的角色，结构和说明不能先于权限失败提交。"""
            profiles = dict(postgres_test_binding.profiles)
            roles = {name: profiles["admin" if name == "migration" else name].user
                     for name in application_role_contracts("workbench")}
            roles["backup"] = "missing_" + uuid4().hex
            await grant_application_roles(connection, deployment_kind="workbench", roles=roles)

        broken = (
            replace(core, ddl=core.ddl[:split] + ("SELECT 1/0",) + core.ddl[split:])
            if failure_phase == "ddl" else
            replace(core, initialize=reject_initialization) if failure_phase == "initialization" else core
        )
        with pytest.raises(PostgresError) as failure:
            await install_database(profile, deployment_kind="workbench",
                                   bundles=tuple(broken if bundle is core else bundle for bundle in bundles),
                                   finalize=reject_authorization if failure_phase == "authorization" else None)
        assert failure.value.sqlstate == ("42704" if failure_phase == "authorization" else "22012")
        async with open_installation_transaction(profile) as connection:
            assert await connection.fetch_one(
                "SELECT 1 FROM pg_namespace WHERE nspname=ANY(%s)", (schemas,),
            ) is None

    with _postgres_event_loop_policy():
        asyncio.run(scenario())
